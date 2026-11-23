"""Authentication with the existing MG Operation Ticket, for the RCL routes.

The browser sends `Authorization: Ticket <ticketId>`, exactly as it does to the Operation backend. This module checks
that Ticket against its Dataverse record, the way the backend does (apps/backend/src/modules/security/auth/auth.service.ts
and guards/auth.guard.ts), and then applies the RCL role policy:

1. Format: the scheme is `Ticket` and the id is a GUID. Bearer tokens are refused, so a service or application token
   can never act as a person.
2. Ticket record: it exists, its state is active (statecode 0, statuscode 1), and it has not expired. Expiry is the
   record's `createdon` plus TICKET_EXPIRY_SECONDS, the backend's expiry rule. The backend's TICKET_EXPIRY must have the
   same value. This module never writes to the record. The backend deactivates expired tickets when it sees them.
3. User: the ticket's `createdby` system user exists and is not disabled. The user's live security roles are read from
   systemuserroles_association, as the backend does.
4. Policy: the user must hold a role named in RCL_ALLOWED_ROLES (extraction) or RCL_SUBMIT_ALLOWED_ROLES (submission).
   When the list is empty, nothing is allowed. No role is assumed.

A verified result is cached for at most CACHE_SECONDS and never beyond the ticket's own expiry, so a revoked or disabled
user loses access within that window. Only the verified user id and role names are cached.
"""

from __future__ import annotations

import hashlib
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from app.core.config import settings
from app.infrastructure.dataverse.mg_ticket_store import TicketStoreUnavailable

TICKET_SCHEME = "Ticket"
CACHE_SECONDS = 60
CACHE_ENTRIES = 1024
_GUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


class AuthRejected(Exception):
    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(code)
        self.status_code = status_code
        self.code = code
        self.message = message


class AuthUnavailable(Exception):
    def __init__(self, message: str, code: str = "AUTH_UNAVAILABLE") -> None:
        super().__init__(code)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Principal:
    user_id: str
    roles: frozenset[str]
    ticket_id: str
    expires_at: float  # wall-clock time (epoch seconds) when this verification stops being valid


def parse_ticket_header(authorization: str | None) -> str:
    text = (authorization or "").strip()
    if not text:
        raise AuthRejected(401, "AUTHORIZATION_REQUIRED",
                           "Send the MG Operation Ticket as Authorization: Ticket <ticketId>.")
    scheme, _, value = text.partition(" ")
    if scheme == "Bearer":
        raise AuthRejected(401, "BEARER_NOT_ACCEPTED",
                           "Bearer tokens are not accepted here. Send the MG Operation Ticket.")
    if scheme != TICKET_SCHEME:
        raise AuthRejected(401, "UNSUPPORTED_SCHEME",
                           "Use the MG Operation Ticket scheme: Authorization: Ticket <ticketId>.")
    ticket = value.strip().strip("{}")
    if not _GUID.match(ticket):
        raise AuthRejected(401, "INVALID_TICKET", "The Ticket is not a valid id.")
    return ticket.lower()


def _created_on(record: dict[str, Any]) -> float:
    raw = record.get("createdon")
    if not isinstance(raw, str):
        raise AuthRejected(401, "INVALID_TICKET", "The Ticket has no creation time.")
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError as exc:
        raise AuthRejected(401, "INVALID_TICKET", "The Ticket has an unreadable creation time.") from exc


def check_ticket(ticket_record: dict[str, Any] | None, now: float, expiry_seconds: int) -> tuple[str, float]:
    """Check the Ticket record. Returns (user id, expiry in epoch seconds). Raises AuthRejected."""
    if ticket_record is None:
        raise AuthRejected(401, "INVALID_TICKET", "The Ticket does not exist.")
    if ticket_record.get("statecode") != 0 or ticket_record.get("statuscode") not in (None, 1):
        raise AuthRejected(401, "TICKET_INACTIVE", "The Ticket is no longer active. Sign in to MG Operation again.")
    expires_at = _created_on(ticket_record) + expiry_seconds
    if expires_at <= now:
        raise AuthRejected(401, "TICKET_EXPIRED", "The Ticket has expired. Sign in to MG Operation again.")
    creator = ticket_record.get("createdby") or {}
    user_id = str(creator.get("systemuserid") or "").lower()
    if not _GUID.match(user_id):
        raise AuthRejected(401, "TICKET_USER_MISSING", "The Ticket does not name a Dynamics user.")
    return user_id, expires_at


def check_user(user_record: dict[str, Any] | None) -> frozenset[str]:
    """Check the Dynamics user. Returns the user's live security role names. Raises AuthRejected."""
    if user_record is None:
        raise AuthRejected(403, "USER_NOT_FOUND", "The Ticket's user is not a Dynamics system user.")
    if user_record.get("isdisabled") is True:
        raise AuthRejected(403, "USER_DISABLED", "The Dynamics user is disabled.")
    return frozenset(
        str(role["name"]) for role in user_record.get("systemuserroles_association") or [] if role.get("name")
    )


def require_any_role(principal: Principal, allowed: list[str], *, action: str) -> None:
    """The policy check. An empty policy denies everyone, so no role is assumed."""
    if not allowed:
        raise AuthRejected(403, "ROLE_POLICY_NOT_CONFIGURED",
                           f"No Dynamics role is configured for {action}. Access is denied until the policy is set.")
    wanted = {name.strip().casefold() for name in allowed if name.strip()}
    held = {role.casefold() for role in principal.roles}
    if not wanted & held:
        raise AuthRejected(403, "FORBIDDEN", f"The Dynamics user does not hold a role permitted for {action}.")


class TicketVerifier:
    def __init__(
        self,
        store: Any | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        expiry_seconds: Callable[[], int] | None = None,
        cache_seconds: Callable[[], int] | None = None,
    ) -> None:
        self._store = store
        self._clock = clock
        self._wall = wall
        self._expiry_seconds = expiry_seconds or (lambda: settings.ticket_expiry_seconds)
        self._cache_seconds = cache_seconds or (lambda: min(CACHE_SECONDS, settings.rcl_auth_cache_seconds))
        self._lock = threading.Lock()
        self._cache: OrderedDict[str, tuple[Principal, float]] = OrderedDict()

    def _dataverse(self):
        if self._store is not None:
            return self._store
        from app.infrastructure.dataverse import mg_ticket_store

        return mg_ticket_store

    def verify(self, authorization: str | None) -> Principal:
        ticket_id = parse_ticket_header(authorization)
        key = hashlib.sha256(ticket_id.encode("utf-8")).hexdigest()
        now_mono = self._clock()
        with self._lock:
            cached = self._cache.get(key)
            if cached is not None and cached[1] > now_mono:
                self._cache.move_to_end(key)
                return cached[0]

        store = self._dataverse()
        try:
            ticket_record = store.fetch_ticket(ticket_id)
        except TicketStoreUnavailable as exc:
            raise AuthUnavailable("Dynamics could not be asked to verify the Ticket.") from exc
        now = self._wall()
        user_id, ticket_expires = check_ticket(ticket_record, now, self._expiry_seconds())

        try:
            user_record = store.fetch_user_with_roles(user_id)
        except TicketStoreUnavailable as exc:
            raise AuthUnavailable("Dynamics could not be asked for the Ticket's user.") from exc
        roles = check_user(user_record)

        principal = Principal(user_id=user_id, roles=roles, ticket_id=ticket_id,
                              expires_at=ticket_expires)
        lifetime = min(float(self._cache_seconds()), max(0.0, ticket_expires - now))
        with self._lock:
            self._cache[key] = (principal, now_mono + lifetime)
            self._cache.move_to_end(key)
            while len(self._cache) > CACHE_ENTRIES:
                self._cache.popitem(last=False)
        return principal


VERIFIER = TicketVerifier()

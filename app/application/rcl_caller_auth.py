"""Verified caller identity for the RCL routes.

A caller presents a Dynamics 365 delegated access token (Bearer). Accepting it requires all of the following:

1. The token is a JWT, is not expired, and is an access token of a signed-in user (not an application token,
   identified by idtyp=app). The audience must be this Dynamics organisation, and the tenant must be the
   configured tenant. These are checked on the token's claims before any network call, so a wrong token costs
   nothing. Missing tenant configuration fails closed.
2. Dynamics WhoAmI accepts the token. Dynamics verifies the signature, the audience and the user's status, and
   returns the system user id. A token Dynamics rejects gets 401. Dynamics being unreachable, or answering with
   anything other than 200/401/403, gets 503 (fail closed).

The claim checks read an unverified payload. They can only reject, never accept: WhoAmI is what proves the token.

WhoAmI establishes identity, not permission. This module does not check Dynamics security roles, and the RCL
routes do not yet enforce any role (see docs/api.md).

Verified tokens are cached for a short time. The cache key includes the organisation URL. An entry expires after
RCL_AUTH_CACHE_SECONDS, or earlier when the token itself expires. A user disabled in Dynamics keeps access for at
most that window.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable

import requests

from app.core.config import settings

CACHE_ENTRIES = 1024
WHOAMI_TIMEOUT_SECONDS = 10
DEFAULT_RESOURCE_URL = "https://mgc.crm4.dynamics.com"

_GUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


class CallerRejected(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(code)
        self.code = code
        self.message = message


class CallerUnavailable(Exception):
    def __init__(self, message: str, code: str = "AUTH_UNAVAILABLE") -> None:
        super().__init__(code)
        self.code = code
        self.message = message


def resource_url() -> str:
    return os.getenv("BASE_URL", DEFAULT_RESOURCE_URL).rstrip("/")


def _origin_key(url: str) -> str:
    return url.strip().rstrip("/").lower()


def decode_claims(token: str) -> dict | None:
    """The payload of a JWT, without verifying it. None when the token is not a JWT."""
    parts = token.split(".")
    if len(parts) != 3 or not parts[1]:
        return None
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(payload.encode("ascii")).decode("utf-8"))
    except (ValueError, binascii.Error, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def whoami_user(resource: str, token: str, get: Callable[..., requests.Response] = requests.get) -> str:
    """The Dynamics system user id that the token belongs to. Raises CallerRejected or CallerUnavailable."""
    try:
        response = get(
            f"{resource.rstrip('/')}/api/data/v9.2/WhoAmI",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            timeout=WHOAMI_TIMEOUT_SECONDS,
        )
    except requests.RequestException as exc:
        raise CallerUnavailable("Dynamics could not be reached to verify the caller.") from exc
    if response.status_code in (401, 403):
        raise CallerRejected("INVALID_CREDENTIALS", "Dynamics rejected the Bearer token.")
    if response.status_code != 200:
        raise CallerUnavailable(f"Dynamics answered HTTP {response.status_code} while verifying the caller.")
    try:
        user_id = str((response.json() or {}).get("UserId") or "")
    except ValueError as exc:
        raise CallerUnavailable("Dynamics returned an unreadable answer while verifying the caller.") from exc
    if not _GUID.match(user_id):
        raise CallerRejected("INVALID_CREDENTIALS", "Dynamics did not return a user id for this token.")
    return user_id.lower()


def bearer_token(authorization: str | None) -> str:
    text = (authorization or "").strip()
    if not text:
        raise CallerRejected("AUTHORIZATION_REQUIRED", "Send a Dynamics Bearer token.")
    scheme, _, token = text.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise CallerRejected(
            "INVALID_CREDENTIALS",
            "Send a Dynamics Bearer token. Ticket and other credentials are not accepted here.",
        )
    return token.strip()


def check_claims(claims: dict | None, resource: str, tenant: str, now_wall: float) -> None:
    """Reject a token whose claims show it is not a valid delegated token for this organisation and tenant."""
    if claims is None:
        raise CallerRejected("INVALID_CREDENTIALS", "The Bearer token is not a Dynamics access token.")
    expires = claims.get("exp")
    if isinstance(expires, (int, float)) and expires <= now_wall:
        raise CallerRejected("TOKEN_EXPIRED", "The Bearer token has expired. Sign in again.")
    if claims.get("idtyp") == "app":
        raise CallerRejected(
            "APPLICATION_TOKEN_NOT_ACCEPTED",
            "An application token is not accepted. Send the delegated token of a signed-in Dynamics user.",
        )
    audience = claims.get("aud")
    if not isinstance(audience, str) or _origin_key(audience) != _origin_key(resource):
        raise CallerRejected("WRONG_AUDIENCE", "The Bearer token was issued for another Dynamics organisation.")
    if str(claims.get("tid") or "").lower() != tenant.lower():
        raise CallerRejected("WRONG_TENANT", "The Bearer token was issued by another tenant.")


class CallerVerifier:
    def __init__(
        self,
        whoami: Callable[[str, str], str] = whoami_user,
        resource: Callable[[], str] = resource_url,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        tenant: Callable[[], str] | None = None,
        cache_seconds: Callable[[], int] | None = None,
        require_dynamics_claims: bool = True,
    ) -> None:
        self._whoami = whoami
        self._resource = resource
        self._clock = clock
        self._wall = wall
        self._tenant = tenant or (lambda: settings.dynamics_tenant_id)
        self._cache_seconds = cache_seconds or (lambda: settings.rcl_auth_cache_seconds)
        self._require_claims = require_dynamics_claims
        self._lock = threading.Lock()
        self._cache: OrderedDict[str, tuple[str, float]] = OrderedDict()

    def verify(self, authorization: str | None) -> str:
        token = bearer_token(authorization)
        resource = self._resource()
        if self._require_claims:
            tenant = (self._tenant() or "").strip()
            if not tenant:
                raise CallerUnavailable(
                    "Caller verification is not configured: DYNAMICS_TENANT_ID is not set.",
                    code="AUTH_NOT_CONFIGURED",
                )
            check_claims(decode_claims(token), resource, tenant, self._wall())
        key = hashlib.sha256(f"{_origin_key(resource)}\n{token}".encode("utf-8")).hexdigest()
        now = self._clock()
        with self._lock:
            cached = self._cache.get(key)
            if cached is not None and cached[1] > now:
                self._cache.move_to_end(key)
                return cached[0]
        user_id = self._whoami(resource, token)  # the network call happens outside the lock
        lifetime = float(self._cache_seconds())
        claims = decode_claims(token) if self._require_claims else None
        if claims is not None and isinstance(claims.get("exp"), (int, float)):
            lifetime = min(lifetime, max(0.0, claims["exp"] - self._wall()))
        with self._lock:
            self._cache[key] = (user_id, now + lifetime)
            self._cache.move_to_end(key)
            while len(self._cache) > CACHE_ENTRIES:
                self._cache.popitem(last=False)
        return user_id


CALLERS = CallerVerifier()

"""Verified caller identity for the RCL upload routes.

A caller is a Dynamics user. The caller sends a delegated Dynamics Bearer token, and Dynamics checks it with
WhoAmI, which answers only for a valid token of this organization. This is the check that
app/infrastructure/dataverse/caller.py already uses. The outcomes are kept apart here:

- no token, a token of another scheme (for example "Ticket"), or a token Dynamics rejects: refused with 401.
- Dynamics unreachable, or answering with anything other than 200/401/403: refused with 503 (fail closed).

A verified token is cached by its SHA-256 hash for CACHE_SECONDS, so each token is checked at most once in that
window. A revoked token therefore keeps working for up to CACHE_SECONDS. Tokens are never stored as given.

Ticket and client-credential tokens are not accepted: this service cannot verify them, and the platform's
backend verifies them only with its own database and keys.
"""

from __future__ import annotations

import hashlib
import os
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable

import requests

CACHE_SECONDS = 300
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
    def __init__(self, message: str) -> None:
        super().__init__("AUTH_UNAVAILABLE")
        self.message = message


def resource_url() -> str:
    return os.getenv("BASE_URL", DEFAULT_RESOURCE_URL).rstrip("/")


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


class CallerVerifier:
    def __init__(
        self,
        whoami: Callable[[str, str], str] = whoami_user,
        resource: Callable[[], str] = resource_url,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._whoami = whoami
        self._resource = resource
        self._clock = clock
        self._lock = threading.Lock()
        self._cache: OrderedDict[str, tuple[str, float]] = OrderedDict()

    def verify(self, authorization: str | None) -> str:
        token = bearer_token(authorization)
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        now = self._clock()
        with self._lock:
            cached = self._cache.get(digest)
            if cached is not None and cached[1] > now:
                self._cache.move_to_end(digest)
                return cached[0]
        user_id = self._whoami(self._resource(), token)  # the network call happens outside the lock
        with self._lock:
            self._cache[digest] = (user_id, now + CACHE_SECONDS)
            self._cache.move_to_end(digest)
            while len(self._cache) > CACHE_ENTRIES:
                self._cache.popitem(last=False)
        return user_id


CALLERS = CallerVerifier()

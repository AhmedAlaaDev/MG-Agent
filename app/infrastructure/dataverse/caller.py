"""Acting as the signed-in Dynamics user for Dataverse writes.

A caller's delegated Dataverse token is checked with WhoAmI, which only answers
for a valid token of this organization. The verified system user id is then
sent as MSCRMCallerID on the writes made for that request, so records are
created as that user. Dynamics refuses this unless the app user holds the
"act on behalf of another user" privilege.

Mode, from DATAVERSE_CALLER_MODE:
  off       no check and no impersonation (the default, the previous behaviour)
  optional  a token, when sent, is verified and used; without one the app writes
  required  every covered request must carry a valid token
"""

from __future__ import annotations

import logging
import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Callable, Dict, Iterator, Optional

import requests

logger = logging.getLogger(__name__)

MODES = ("off", "optional", "required")
_GUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_acting_user: ContextVar[Optional[str]] = ContextVar("dataverse_acting_user", default=None)


class CallerVerificationError(Exception):
    """The token is missing, not for this organization, or not a Dynamics user."""


def caller_mode() -> str:
    value = os.getenv("DATAVERSE_CALLER_MODE", "off").strip().lower()
    if value not in MODES:
        logger.warning("DATAVERSE_CALLER_MODE=%r is not valid; caller checks are off", value)
        return "off"
    return value


def verify_caller(
    resource_url: str,
    bearer_token: str,
    get: Callable[..., requests.Response] = requests.get,
) -> str:
    """Return the Dynamics system user id that the token belongs to."""
    if not bearer_token:
        raise CallerVerificationError("No token was sent.")
    response = get(
        f"{resource_url.rstrip('/')}/api/data/v9.2/WhoAmI",
        headers={"Authorization": f"Bearer {bearer_token}", "Accept": "application/json"},
        timeout=15,
    )
    if response.status_code != 200:
        raise CallerVerificationError(f"Dynamics rejected the token (HTTP {response.status_code}).")
    user_id = str((response.json() or {}).get("UserId") or "")
    if not _GUID.match(user_id):
        raise CallerVerificationError("Dynamics did not return a user id for this token.")
    return user_id


@contextmanager
def acting_as(user_id: Optional[str]) -> Iterator[None]:
    token = _acting_user.set(user_id)
    try:
        yield
    finally:
        _acting_user.reset(token)


def caller_headers() -> Dict[str, str]:
    """Headers that make the current request's Dataverse writes run as its caller."""
    user_id = _acting_user.get()
    return {"MSCRMCallerID": user_id} if user_id else {}

"""Test path bootstrap, and a fake of the Dataverse records behind MG Operation Tickets.

The fake stands in for Dataverse only. Its ticket and user records follow the field names and semantics of the real
mesco_apiticket record and the systemuser record, as the Operation backend reads them (see the module docstring of
app/application/mg_operation_auth.py). Nothing here proves the live Dataverse behaviour.
"""

import re
import sys
from datetime import datetime, timedelta, timezone

import pytest

from paths import PROJECT_ROOT

if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.application import mg_operation_auth  # noqa: E402
from app.core.config import settings  # noqa: E402

ROLE = "RCL Test Role"
SUBMIT_ROLE = "RCL Test Submit Role"
USER_ONE = "7f3c2a10-1b2c-4d5e-8f90-a1b2c3d4e5f6"
USER_A = "aaaaaaaa-0000-4000-8000-00000000000a"
USER_B = "bbbbbbbb-0000-4000-8000-00000000000b"
TICKET_ONE = "a0000000-0000-4000-8000-000000000001"
TICKET_A = "a0000000-0000-4000-8000-00000000000a"
TICKET_A_SECOND = "a0000000-0000-4000-8000-00000000000c"  # a second ticket of the same user A
TICKET_B = "a0000000-0000-4000-8000-00000000000b"
_NUMBERED = re.compile(r"^a0000000-0000-4000-8000-([0-9a-f]{12})$")


def _now() -> datetime:
    return datetime.now(timezone.utc)


class FakeTicketStore:
    """The Dataverse records a ticket check reads. Records are created as the signed-in user's own ticket would be."""

    def __init__(self) -> None:
        self.calls = 0
        self.unavailable = False
        self.ticket_user = {TICKET_ONE: USER_ONE, TICKET_A: USER_A, TICKET_A_SECOND: USER_A, TICKET_B: USER_B}
        self.created_on = {}  # ticket id -> datetime; the default is two minutes ago
        self.statecode = {}  # ticket id -> 0 active, 1 inactive
        self.users = {
            USER_ONE: {"isdisabled": False, "roles": [ROLE, SUBMIT_ROLE]},
            USER_A: {"isdisabled": False, "roles": [ROLE, SUBMIT_ROLE]},
            USER_B: {"isdisabled": False, "roles": [ROLE]},
        }

    def _user_of(self, ticket_id: str):
        if ticket_id in self.ticket_user:
            return self.ticket_user[ticket_id]
        match = _NUMBERED.match(ticket_id)
        if match:
            number = int(match.group(1), 16)
            user = f"{number:08x}-0000-4000-8000-{number:012x}"
            self.users.setdefault(user, {"isdisabled": False, "roles": [ROLE, SUBMIT_ROLE]})
            return user
        return None

    def fetch_ticket(self, ticket_id: str):
        self.calls += 1
        if self.unavailable:
            raise mg_operation_auth.TicketStoreUnavailable("Dataverse is down (test).")
        user = self._user_of(ticket_id)
        if user is None:
            return None
        created = self.created_on.get(ticket_id, _now() - timedelta(minutes=2))
        state = self.statecode.get(ticket_id, 0)
        return {
            "mesco_apiticketid": ticket_id,
            "createdon": created.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "statecode": state,
            "statuscode": 1 if state == 0 else 2,
            "createdby": {"systemuserid": user, "domainname": "test@example.invalid", "isdisabled": False},
        }

    def fetch_user_with_roles(self, user_id: str):
        self.calls += 1
        if self.unavailable:
            raise mg_operation_auth.TicketStoreUnavailable("Dataverse is down (test).")
        record = self.users.get(user_id)
        if record is None:
            return None
        return {
            "systemuserid": user_id,
            "isdisabled": record["isdisabled"],
            "systemuserroles_association": [{"name": name, "roleid": name} for name in record["roles"]],
        }


@pytest.fixture(autouse=True)
def verified_ticket_store(monkeypatch):
    """Every test runs with the fake store and an explicit role policy. The policy names are test names only."""
    store = FakeTicketStore()
    monkeypatch.setattr(mg_operation_auth, "VERIFIER", mg_operation_auth.TicketVerifier(store=store))
    monkeypatch.setattr(settings, "rcl_allowed_roles", ROLE)
    monkeypatch.setattr(settings, "rcl_submit_allowed_roles", SUBMIT_ROLE)
    return store

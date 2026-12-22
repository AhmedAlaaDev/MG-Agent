"""Test path bootstrap, and a fake of the Dataverse records behind MG Operation Tickets.

The fake stands in for Dataverse only. Its Ticket, systemuser, role and team records follow the field names the
Operation backend reads (apps/backend/src/modules/security/auth and dataverse/user). The live field names were checked
read-only against the configured organisation (see the handover). Nothing here proves the live behaviour of a real
session.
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
from app.infrastructure.dataverse.mg_ticket_store import TicketStoreUnavailable  # noqa: E402

ROLE = "RCL Test Role"
SUBMIT_ROLE = "RCL Test Submit Role"
TEAM_ROLE = "RCL Test Team Role"
USER_ONE = "7f3c2a10-1b2c-4d5e-8f90-a1b2c3d4e5f6"
USER_A = "aaaaaaaa-0000-4000-8000-00000000000a"
USER_B = "bbbbbbbb-0000-4000-8000-00000000000b"
USER_TEAM = "cccccccc-0000-4000-8000-00000000000d"
USER_APP = "dddddddd-0000-4000-8000-00000000000e"
TICKET_ONE = "a0000000-0000-4000-8000-000000000001"
TICKET_A = "a0000000-0000-4000-8000-00000000000a"
TICKET_A_SECOND = "a0000000-0000-4000-8000-00000000000c"  # a second ticket of the same user A
TICKET_B = "a0000000-0000-4000-8000-00000000000b"
TICKET_TEAM = "a0000000-0000-4000-8000-00000000000d"
TICKET_APP = "a0000000-0000-4000-8000-00000000000e"
_NUMBERED = re.compile(r"^a0000000-0000-4000-8000-([0-9a-f]{12})$")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def person(direct=(), teams=None, **overrides) -> dict:
    """A fake systemuser: an active person with a directory identity. `teams` maps team name to its role names."""
    record = {
        "isdisabled": False,
        "applicationid": None,
        "isintegrationuser": False,
        "azureactivedirectoryobjectid": None,  # set to the user id by the store when not overridden
        "direct": list(direct),
        "teams": dict(teams or {}),
    }
    record.update(overrides)
    return record


class FakeTicketStore:
    """The Dataverse records a Ticket check reads. Tickets are created as the signed-in person's own ticket would be."""

    def __init__(self) -> None:
        self.calls = 0
        self.unavailable = False
        self.effective_unavailable = False
        self.ticket_user = {
            TICKET_ONE: USER_ONE,
            TICKET_A: USER_A,
            TICKET_A_SECOND: USER_A,
            TICKET_B: USER_B,
            TICKET_TEAM: USER_TEAM,
            TICKET_APP: USER_APP,
        }
        self.created_on = {}  # ticket id -> datetime; the default is two minutes ago
        self.statecode = {}  # ticket id -> 0 active, 1 inactive
        self.users = {
            USER_ONE: self._with_directory_id(USER_ONE, person([ROLE, SUBMIT_ROLE])),
            USER_A: self._with_directory_id(USER_A, person([ROLE, SUBMIT_ROLE])),
            USER_B: self._with_directory_id(USER_B, person([ROLE])),
            USER_TEAM: self._with_directory_id(USER_TEAM, person(teams={"RCL Team": [TEAM_ROLE]})),
            USER_APP: self._with_directory_id(
                USER_APP, person(applicationid="eeeeeeee-0000-4000-8000-00000000000e", isintegrationuser=True)
            ),
        }

    @staticmethod
    def _with_directory_id(user_id: str, record: dict) -> dict:
        record["azureactivedirectoryobjectid"] = user_id  # the test may set it to None to model a missing identity
        return record

    def _user_of(self, ticket_id: str):
        if ticket_id in self.ticket_user:
            return self.ticket_user[ticket_id]
        match = _NUMBERED.match(ticket_id)
        if match:
            number = int(match.group(1), 16)
            user = f"{number:08x}-0000-4000-8000-{number:012x}"
            self.users.setdefault(user, self._with_directory_id(user, person([ROLE, SUBMIT_ROLE])))
            return user
        return None

    def fetch_ticket(self, ticket_id: str):
        self.calls += 1
        if self.unavailable:
            raise TicketStoreUnavailable("Dataverse is down (test).")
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
            "createdby": {"systemuserid": user},
        }

    def fetch_user_with_roles(self, user_id: str):
        self.calls += 1
        if self.unavailable:
            raise TicketStoreUnavailable("Dataverse is down (test).")
        record = self.users.get(user_id)
        if record is None:
            return None
        return {
            "systemuserid": user_id,
            "isdisabled": record["isdisabled"],
            "applicationid": record["applicationid"],
            "isintegrationuser": record["isintegrationuser"],
            "azureactivedirectoryobjectid": record["azureactivedirectoryobjectid"],
            "systemuserroles_association": [{"roleid": name, "name": name} for name in record["direct"]],
            "teammembership_association": [
                {
                    "teamid": team,
                    "name": team,
                    "teamroles_association": [{"roleid": name, "name": name} for name in roles],
                }
                for team, roles in record["teams"].items()
            ],
        }

    def fetch_effective_roles(self, directory_object_id: str):
        self.calls += 1
        if self.unavailable or self.effective_unavailable:
            raise TicketStoreUnavailable("Dataverse is down (test).")
        for record in self.users.values():
            if record.get("azureactivedirectoryobjectid") == directory_object_id:
                names = list(record["direct"])
                for roles in record["teams"].values():
                    names.extend(roles)
                return [{"roleid": name, "name": name} for name in dict.fromkeys(names)]
        return []


@pytest.fixture(autouse=True)
def verified_ticket_store(monkeypatch):
    """Every test runs with the fake store. The role names are test names only, and extraction has no extra role."""
    store = FakeTicketStore()
    monkeypatch.setattr(mg_operation_auth, "VERIFIER", mg_operation_auth.TicketVerifier(store=store))
    monkeypatch.setattr(settings, "rcl_allowed_roles", "")
    monkeypatch.setattr(settings, "rcl_submit_allowed_roles", SUBMIT_ROLE)
    return store

"""MG Operation Ticket authentication for the RCL routes (see app/application/mg_operation_auth.py).

The Dataverse records are the fake in tests/conftest.py. These tests prove the rules in this code. The live Dataverse
field names and relationships were checked read-only (see the handover). A real session was not exercised here.
"""

import threading
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.application.mg_operation_auth import (
    AuthRejected,
    AuthUnavailable,
    Principal,
    TicketVerifier,
    check_person,
    check_ticket,
    merge_roles,
    parse_ticket_header,
    require_extraction_access,
    require_submission_access,
)
from app.core.config import settings
from app.main import app

USER_A = "aaaaaaaa-0000-4000-8000-00000000000a"
USER_B = "bbbbbbbb-0000-4000-8000-00000000000b"
USER_TEAM = "cccccccc-0000-4000-8000-00000000000d"
TICKET_A = "a0000000-0000-4000-8000-00000000000a"
TICKET_A_SECOND = "a0000000-0000-4000-8000-00000000000c"
TICKET_B = "a0000000-0000-4000-8000-00000000000b"
TICKET_TEAM = "a0000000-0000-4000-8000-00000000000d"
TICKET_APP = "a0000000-0000-4000-8000-00000000000e"
UNKNOWN_TICKET = "deadbeef-dead-4ead-8ead-deadbeefdead"
ROLE = "RCL Test Role"
SUBMIT_ROLE = "RCL Test Submit Role"
TEAM_ROLE = "RCL Test Team Role"
EXTRACT = "/api/rcl-sales/extract"
SUBMIT = "/api/rcl-sales/submit"
NOW = 1_800_000_000


class Clock:
    """A test clock for both the monotonic and the wall-clock readings of the verifier."""

    def __init__(self, now: float = NOW) -> None:
        self.now = float(now)

    def __call__(self) -> float:
        return self.now


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ticket_record(created: float = NOW, state: int = 0, user: str | None = USER_A) -> dict:
    return {
        "mesco_apiticketid": TICKET_A,
        "createdon": _iso(created),
        "statecode": state,
        "statuscode": 1 if state == 0 else 2,
        "createdby": {"systemuserid": user} if user is not None else None,
    }


def verifier_for(store, clock: Clock, cache_seconds: int = 60) -> TicketVerifier:
    return TicketVerifier(
        store=store,
        clock=clock,
        wall=clock,
        expiry_seconds=lambda: 600,
        cache_seconds=lambda: cache_seconds,
    )


def principal(*roles: str) -> Principal:
    return Principal(user_id=USER_A, roles=frozenset(roles), ticket_id=TICKET_A, expires_at=NOW + 600)


def at(store, ticket: str, epoch: float = NOW) -> None:
    store.created_on[ticket] = datetime.fromtimestamp(epoch, timezone.utc)


# Header and record checks (pure functions) ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "header, code",
    [
        (None, "AUTHORIZATION_REQUIRED"),
        ("", "AUTHORIZATION_REQUIRED"),
        ("Bearer eyJhbGciOiJub25lIn0.e30.sig", "BEARER_NOT_ACCEPTED"),
        ("Basic dXNlcjpwYXNz", "UNSUPPORTED_SCHEME"),
        ("Ticket not-a-guid", "INVALID_TICKET"),
        ("Ticket", "INVALID_TICKET"),
    ],
)
def test_refused_header_shapes_are_401(header, code):
    with pytest.raises(AuthRejected) as refused:
        parse_ticket_header(header)
    assert (refused.value.status_code, refused.value.code) == (401, code)


def test_a_ticket_id_is_read_in_lower_case_and_braces_are_dropped():
    assert parse_ticket_header("Ticket {A0000000-0000-4000-8000-00000000000A}") == TICKET_A


def test_a_missing_ticket_record_is_invalid():
    with pytest.raises(AuthRejected) as refused:
        check_ticket(None, NOW, 600)
    assert (refused.value.status_code, refused.value.code) == (401, "INVALID_TICKET")


def test_an_inactive_ticket_is_refused():
    with pytest.raises(AuthRejected) as refused:
        check_ticket(ticket_record(state=1), NOW, 600)
    assert refused.value.code == "TICKET_INACTIVE"


def test_a_ticket_with_an_inactive_status_reason_is_refused():
    record = ticket_record()
    record["statuscode"] = 2
    with pytest.raises(AuthRejected) as refused:
        check_ticket(record, NOW, 600)
    assert refused.value.code == "TICKET_INACTIVE"


def test_a_ticket_expires_exactly_at_its_expiry_and_not_a_second_before():
    with pytest.raises(AuthRejected) as refused:
        check_ticket(ticket_record(created=NOW - 600), NOW, 600)
    assert refused.value.code == "TICKET_EXPIRED"

    user, expires_at = check_ticket(ticket_record(created=NOW - 599), NOW, 600)
    assert user == USER_A
    assert expires_at == NOW + 1


def test_a_ticket_without_a_creator_is_refused():
    with pytest.raises(AuthRejected) as refused:
        check_ticket(ticket_record(user=None), NOW, 600)
    assert refused.value.code == "TICKET_USER_MISSING"


def test_a_ticket_with_an_unreadable_creation_time_is_refused():
    record = ticket_record()
    record["createdon"] = "not a date"
    with pytest.raises(AuthRejected) as refused:
        check_ticket(record, NOW, 600)
    assert refused.value.code == "INVALID_TICKET"


def test_a_missing_or_disabled_dynamics_user_is_403():
    with pytest.raises(AuthRejected) as missing:
        check_person(None)
    assert (missing.value.status_code, missing.value.code) == (403, "USER_NOT_FOUND")

    with pytest.raises(AuthRejected) as disabled:
        check_person({"isdisabled": True, "azureactivedirectoryobjectid": USER_A})
    assert (disabled.value.status_code, disabled.value.code) == (403, "USER_DISABLED")


def test_an_application_or_integration_identity_is_not_a_person():
    with pytest.raises(AuthRejected) as app_user:
        check_person({"applicationid": "eeeeeeee-0000-4000-8000-00000000000e", "azureactivedirectoryobjectid": USER_A})
    assert (app_user.value.status_code, app_user.value.code) == (403, "NOT_A_PERSON")

    with pytest.raises(AuthRejected) as integration:
        check_person({"isintegrationuser": True, "azureactivedirectoryobjectid": USER_A})
    assert integration.value.code == "NOT_A_PERSON"


def test_a_user_without_a_directory_identity_is_refused():
    with pytest.raises(AuthRejected) as refused:
        check_person({"isdisabled": False, "azureactivedirectoryobjectid": None})
    assert (refused.value.status_code, refused.value.code) == (403, "USER_NO_DIRECTORY_IDENTITY")


def test_effective_roles_include_team_inherited_and_direct_roles_by_name():
    user = {"systemuserroles_association": [{"roleid": "x", "name": ROLE}]}
    roles = merge_roles(user, [{"roleid": "y", "name": TEAM_ROLE}, {"roleid": "z"}])
    assert roles == frozenset({ROLE, TEAM_ROLE})


def test_role_names_match_regardless_of_case():
    require_extraction_access(principal("rcl test role"), ["RCL Test Role"])


def test_extraction_has_no_extra_role_unless_one_is_configured():
    require_extraction_access(principal(), [])  # any verified person may extract
    with pytest.raises(AuthRejected) as refused:
        require_extraction_access(principal("Some Other Role"), ["RCL Test Role"])
    assert (refused.value.status_code, refused.value.code) == (403, "FORBIDDEN")


def test_submission_with_no_configured_role_is_denied():
    with pytest.raises(AuthRejected) as refused:
        require_submission_access(principal(ROLE, SUBMIT_ROLE), [])
    assert (refused.value.status_code, refused.value.code) == (403, "ROLE_POLICY_NOT_CONFIGURED")


def test_submission_needs_the_configured_submission_role():
    with pytest.raises(AuthRejected) as refused:
        require_submission_access(principal(ROLE), [SUBMIT_ROLE])
    assert (refused.value.status_code, refused.value.code) == (403, "FORBIDDEN")
    require_submission_access(principal(SUBMIT_ROLE), [SUBMIT_ROLE])


# Verification against the store -------------------------------------------------------------------------------------


def test_a_verified_ticket_yields_the_creating_person_and_their_roles(verified_ticket_store):
    at(verified_ticket_store, TICKET_A)
    result = verifier_for(verified_ticket_store, Clock()).verify(f"Ticket {TICKET_A}")
    assert result.user_id == USER_A
    assert result.ticket_id == TICKET_A
    assert ROLE in result.roles


def test_two_tickets_of_one_user_resolve_to_the_same_user(verified_ticket_store):
    for ticket in (TICKET_A, TICKET_A_SECOND):
        at(verified_ticket_store, ticket)
    verifier = verifier_for(verified_ticket_store, Clock())
    first = verifier.verify(f"Ticket {TICKET_A}")
    second = verifier.verify(f"Ticket {TICKET_A_SECOND}")
    assert first.user_id == second.user_id == USER_A


def test_team_inherited_roles_are_part_of_the_verified_person(verified_ticket_store):
    at(verified_ticket_store, TICKET_TEAM)
    result = verifier_for(verified_ticket_store, Clock()).verify(f"Ticket {TICKET_TEAM}")
    assert result.user_id == USER_TEAM
    assert TEAM_ROLE in result.roles  # held only through the team


def test_a_ticket_belonging_to_an_application_identity_is_refused(verified_ticket_store):
    at(verified_ticket_store, TICKET_APP)
    with pytest.raises(AuthRejected) as refused:
        verifier_for(verified_ticket_store, Clock()).verify(f"Ticket {TICKET_APP}")
    assert (refused.value.status_code, refused.value.code) == (403, "NOT_A_PERSON")


def test_a_ticket_dataverse_does_not_hold_is_invalid(verified_ticket_store):
    with pytest.raises(AuthRejected) as refused:
        verifier_for(verified_ticket_store, Clock()).verify(f"Ticket {UNKNOWN_TICKET}")
    assert (refused.value.status_code, refused.value.code) == (401, "INVALID_TICKET")


def test_an_inactive_ticket_is_refused_before_its_expiry(verified_ticket_store):
    at(verified_ticket_store, TICKET_A)
    verified_ticket_store.statecode[TICKET_A] = 1
    with pytest.raises(AuthRejected) as refused:
        verifier_for(verified_ticket_store, Clock()).verify(f"Ticket {TICKET_A}")
    assert refused.value.code == "TICKET_INACTIVE"


def test_a_disabled_dynamics_user_is_refused(verified_ticket_store):
    at(verified_ticket_store, TICKET_A)
    verified_ticket_store.users[USER_A]["isdisabled"] = True
    with pytest.raises(AuthRejected) as refused:
        verifier_for(verified_ticket_store, Clock()).verify(f"Ticket {TICKET_A}")
    assert (refused.value.status_code, refused.value.code) == (403, "USER_DISABLED")


def test_a_person_without_a_directory_identity_is_refused(verified_ticket_store):
    at(verified_ticket_store, TICKET_A)
    verified_ticket_store.users[USER_A]["azureactivedirectoryobjectid"] = None
    with pytest.raises(AuthRejected) as refused:
        verifier_for(verified_ticket_store, Clock()).verify(f"Ticket {TICKET_A}")
    assert refused.value.code == "USER_NO_DIRECTORY_IDENTITY"


def test_a_verified_result_is_reused_within_the_cache_window_only(verified_ticket_store):
    at(verified_ticket_store, TICKET_A)
    clock = Clock()
    verifier = verifier_for(verified_ticket_store, clock, cache_seconds=60)
    verifier.verify(f"Ticket {TICKET_A}")
    calls_after_first = verified_ticket_store.calls

    verifier.verify(f"Ticket {TICKET_A}")
    assert verified_ticket_store.calls == calls_after_first

    clock.now = NOW + 61
    verifier.verify(f"Ticket {TICKET_A}")
    assert verified_ticket_store.calls > calls_after_first


def test_a_cached_result_never_outlives_its_ticket(verified_ticket_store):
    at(verified_ticket_store, TICKET_A, NOW - 580)
    clock = Clock()
    verifier = verifier_for(verified_ticket_store, clock, cache_seconds=60)
    verifier.verify(f"Ticket {TICKET_A}")

    clock.now = NOW + 21  # the ticket expired at NOW + 20, so the 60-second cache must not still answer
    with pytest.raises(AuthRejected) as refused:
        verifier.verify(f"Ticket {TICKET_A}")
    assert refused.value.code == "TICKET_EXPIRED"


def test_a_user_disabled_after_verification_loses_access_when_the_cache_window_ends(verified_ticket_store):
    at(verified_ticket_store, TICKET_A)
    clock = Clock()
    verifier = verifier_for(verified_ticket_store, clock, cache_seconds=60)
    verifier.verify(f"Ticket {TICKET_A}")

    verified_ticket_store.users[USER_A]["isdisabled"] = True
    assert verifier.verify(f"Ticket {TICKET_A}").user_id == USER_A  # still inside the window: the bounded delay

    clock.now = NOW + 61
    with pytest.raises(AuthRejected) as refused:
        verifier.verify(f"Ticket {TICKET_A}")
    assert refused.value.code == "USER_DISABLED"


def test_dynamics_unavailable_is_reported_as_unavailable_not_refused(verified_ticket_store):
    verified_ticket_store.unavailable = True
    with pytest.raises(AuthUnavailable) as unavailable:
        verifier_for(verified_ticket_store, Clock()).verify(f"Ticket {TICKET_A}")
    assert unavailable.value.code == "AUTH_UNAVAILABLE"


def test_effective_role_lookup_unavailable_fails_closed(verified_ticket_store):
    at(verified_ticket_store, TICKET_A)
    verified_ticket_store.effective_unavailable = True
    with pytest.raises(AuthUnavailable):
        verifier_for(verified_ticket_store, Clock()).verify(f"Ticket {TICKET_A}")


def test_concurrent_verified_users_each_get_their_own_identity(verified_ticket_store):
    for ticket in (TICKET_A, TICKET_B, TICKET_TEAM):
        at(verified_ticket_store, ticket)
    verifier = verifier_for(verified_ticket_store, Clock(), cache_seconds=0)
    results = {}

    def verify(ticket):
        results[ticket] = verifier.verify(f"Ticket {ticket}").user_id

    threads = [threading.Thread(target=verify, args=(ticket,)) for ticket in (TICKET_A, TICKET_B, TICKET_TEAM) * 3]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results == {TICKET_A: USER_A, TICKET_B: USER_B, TICKET_TEAM: USER_TEAM}


# Endpoints ----------------------------------------------------------------------------------------------------------

client = TestClient(app)


def test_a_request_without_a_ticket_is_401_with_the_ticket_challenge():
    response = client.post(EXTRACT, content=b"x")
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == 'Ticket realm="mg-operation"'
    assert response.json()["error"]["code"] == "AUTHORIZATION_REQUIRED"


def test_an_application_bearer_token_is_refused_before_any_dataverse_call(verified_ticket_store):
    response = client.post(EXTRACT, content=b"x", headers={"Authorization": "Bearer eyJhbGciOiJub25lIn0.e30.sig"})
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "BEARER_NOT_ACCEPTED"
    assert verified_ticket_store.calls == 0


def test_an_expired_ticket_is_401(verified_ticket_store):
    verified_ticket_store.created_on[TICKET_A] = datetime.now(timezone.utc) - timedelta(minutes=11)
    response = client.post(EXTRACT, content=b"x", headers={"Authorization": f"Ticket {TICKET_A}"})
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "TICKET_EXPIRED"


def test_an_inactive_ticket_is_401(verified_ticket_store):
    verified_ticket_store.statecode[TICKET_A] = 1
    response = client.post(EXTRACT, content=b"x", headers={"Authorization": f"Ticket {TICKET_A}"})
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "TICKET_INACTIVE"


def test_a_disabled_user_is_403(verified_ticket_store):
    verified_ticket_store.users[USER_A]["isdisabled"] = True
    response = client.post(EXTRACT, content=b"x", headers={"Authorization": f"Ticket {TICKET_A}"})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "USER_DISABLED"


def test_a_service_principal_ticket_is_403_on_every_rcl_route(verified_ticket_store):
    for path in (EXTRACT, SUBMIT):
        response = client.post(path, content=b"x", headers={"Authorization": f"Ticket {TICKET_APP}"})
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "NOT_A_PERSON"


def test_extraction_is_open_to_any_verified_person_when_no_role_is_configured(monkeypatch, verified_ticket_store):
    monkeypatch.setattr(settings, "rcl_allowed_roles", "")
    response = client.post(EXTRACT, content=b"x", headers={"Authorization": f"Ticket {TICKET_B}"})
    assert response.status_code not in (401, 403)


def test_a_configured_extraction_role_narrows_access_including_team_roles(monkeypatch, verified_ticket_store):
    monkeypatch.setattr(settings, "rcl_allowed_roles", ROLE)
    denied = client.post(EXTRACT, content=b"x", headers={"Authorization": f"Ticket {TICKET_TEAM}"})
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "FORBIDDEN"  # team holds TEAM_ROLE only, not ROLE

    allowed = client.post(EXTRACT, content=b"x", headers={"Authorization": f"Ticket {TICKET_B}"})
    assert allowed.status_code not in (401, 403)


def test_submission_needs_the_submission_role_as_well(verified_ticket_store):
    refused = client.post(SUBMIT, content=b"x", headers={"Authorization": f"Ticket {TICKET_B}"})
    assert refused.status_code == 403
    assert refused.json()["error"]["code"] == "FORBIDDEN"

    allowed = client.post(SUBMIT, content=b"x", headers={"Authorization": f"Ticket {TICKET_A}"})
    assert allowed.status_code not in (401, 403)


def test_submission_is_denied_when_no_submission_policy_is_configured(monkeypatch, verified_ticket_store):
    monkeypatch.setattr(settings, "rcl_submit_allowed_roles", "")
    response = client.post(SUBMIT, content=b"x", headers={"Authorization": f"Ticket {TICKET_A}"})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "ROLE_POLICY_NOT_CONFIGURED"


def test_dynamics_unavailable_is_503_with_retry_after(verified_ticket_store):
    verified_ticket_store.unavailable = True
    response = client.post(EXTRACT, content=b"x", headers={"Authorization": f"Ticket {TICKET_A}"})
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "AUTH_UNAVAILABLE"
    assert response.headers["retry-after"] == str(settings.rcl_retry_after_seconds)

"""MG Operation Ticket authentication for the RCL routes (see app/application/mg_operation_auth.py).

The Dataverse records are the fake in tests/conftest.py. These tests prove the rules in this code. They do not prove
the live Dataverse behaviour, which needs the real-user check described in the handover.
"""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.application.mg_operation_auth import (
    AuthRejected,
    AuthUnavailable,
    Principal,
    TicketVerifier,
    check_ticket,
    check_user,
    parse_ticket_header,
    require_any_role,
)
from app.core.config import settings
from app.main import app

USER_A = "aaaaaaaa-0000-4000-8000-00000000000a"
USER_B = "bbbbbbbb-0000-4000-8000-00000000000b"
TICKET_A = "a0000000-0000-4000-8000-00000000000a"
TICKET_A_SECOND = "a0000000-0000-4000-8000-00000000000c"
TICKET_B = "a0000000-0000-4000-8000-00000000000b"
UNKNOWN_TICKET = "deadbeef-dead-4ead-8ead-deadbeefdead"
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


@pytest.mark.parametrize("state", [1])
def test_an_inactive_ticket_is_refused(state):
    with pytest.raises(AuthRejected) as refused:
        check_ticket(ticket_record(state=state), NOW, 600)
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
        check_user(None)
    assert (missing.value.status_code, missing.value.code) == (403, "USER_NOT_FOUND")

    with pytest.raises(AuthRejected) as disabled:
        check_user({"isdisabled": True, "systemuserroles_association": []})
    assert (disabled.value.status_code, disabled.value.code) == (403, "USER_DISABLED")


def test_a_user_gets_the_names_of_their_live_roles_only():
    roles = check_user(
        {"isdisabled": False, "systemuserroles_association": [{"name": "RCL Test Role"}, {"name": ""}, {}]}
    )
    assert roles == frozenset({"RCL Test Role"})


def test_an_empty_role_policy_denies_everyone():
    with pytest.raises(AuthRejected) as refused:
        require_any_role(principal("RCL Test Role"), [], action="RCL extraction")
    assert (refused.value.status_code, refused.value.code) == (403, "ROLE_POLICY_NOT_CONFIGURED")


def test_a_user_without_a_permitted_role_is_forbidden():
    with pytest.raises(AuthRejected) as refused:
        require_any_role(principal("Some Other Role"), ["RCL Test Role"], action="RCL extraction")
    assert (refused.value.status_code, refused.value.code) == (403, "FORBIDDEN")


def test_role_names_match_regardless_of_case():
    require_any_role(principal("rcl test role"), ["RCL Test Role"], action="RCL extraction")


# Verification against the store -------------------------------------------------------------------------------------


def test_a_verified_ticket_yields_the_creating_user_and_their_roles(verified_ticket_store):
    verified_ticket_store.created_on[TICKET_A] = datetime.fromtimestamp(NOW, timezone.utc)
    result = verifier_for(verified_ticket_store, Clock()).verify(f"Ticket {TICKET_A}")
    assert result.user_id == USER_A
    assert result.ticket_id == TICKET_A
    assert "RCL Test Role" in result.roles


def test_two_tickets_of_one_user_resolve_to_the_same_user(verified_ticket_store):
    for ticket in (TICKET_A, TICKET_A_SECOND):
        verified_ticket_store.created_on[ticket] = datetime.fromtimestamp(NOW, timezone.utc)
    verifier = verifier_for(verified_ticket_store, Clock())
    first = verifier.verify(f"Ticket {TICKET_A}")
    second = verifier.verify(f"Ticket {TICKET_A_SECOND}")
    assert first.user_id == second.user_id == USER_A


def test_a_ticket_dataverse_does_not_hold_is_invalid(verified_ticket_store):
    with pytest.raises(AuthRejected) as refused:
        verifier_for(verified_ticket_store, Clock()).verify(f"Ticket {UNKNOWN_TICKET}")
    assert (refused.value.status_code, refused.value.code) == (401, "INVALID_TICKET")


def test_an_inactive_ticket_is_refused_before_its_expiry(verified_ticket_store):
    verified_ticket_store.created_on[TICKET_A] = datetime.fromtimestamp(NOW, timezone.utc)
    verified_ticket_store.statecode[TICKET_A] = 1
    with pytest.raises(AuthRejected) as refused:
        verifier_for(verified_ticket_store, Clock()).verify(f"Ticket {TICKET_A}")
    assert refused.value.code == "TICKET_INACTIVE"


def test_a_disabled_dynamics_user_is_refused(verified_ticket_store):
    verified_ticket_store.created_on[TICKET_A] = datetime.fromtimestamp(NOW, timezone.utc)
    verified_ticket_store.users[USER_A]["isdisabled"] = True
    with pytest.raises(AuthRejected) as refused:
        verifier_for(verified_ticket_store, Clock()).verify(f"Ticket {TICKET_A}")
    assert (refused.value.status_code, refused.value.code) == (403, "USER_DISABLED")


def test_a_verified_result_is_reused_within_the_cache_window_only(verified_ticket_store):
    verified_ticket_store.created_on[TICKET_A] = datetime.fromtimestamp(NOW, timezone.utc)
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
    verified_ticket_store.created_on[TICKET_A] = datetime.fromtimestamp(NOW - 580, timezone.utc)
    clock = Clock()
    verifier = verifier_for(verified_ticket_store, clock, cache_seconds=60)
    verifier.verify(f"Ticket {TICKET_A}")

    clock.now = NOW + 21  # the ticket expired at NOW + 20, so the 60-second cache must not still answer
    with pytest.raises(AuthRejected) as refused:
        verifier.verify(f"Ticket {TICKET_A}")
    assert refused.value.code == "TICKET_EXPIRED"


def test_a_user_disabled_after_verification_loses_access_when_the_cache_window_ends(verified_ticket_store):
    verified_ticket_store.created_on[TICKET_A] = datetime.fromtimestamp(NOW, timezone.utc)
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


def test_a_user_without_the_extraction_role_is_403(verified_ticket_store):
    verified_ticket_store.users[USER_B]["roles"] = []
    response = client.post(EXTRACT, content=b"x", headers={"Authorization": f"Ticket {TICKET_B}"})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "FORBIDDEN"


def test_submission_needs_the_submission_role_as_well(verified_ticket_store):
    # USER_B holds the extraction role only: submission is refused, extraction is not refused for authorization.
    refused = client.post(SUBMIT, content=b"x", headers={"Authorization": f"Ticket {TICKET_B}"})
    assert refused.status_code == 403
    assert refused.json()["error"]["code"] == "FORBIDDEN"

    allowed = client.post(EXTRACT, content=b"x", headers={"Authorization": f"Ticket {TICKET_B}"})
    assert allowed.status_code not in (401, 403)


def test_an_empty_policy_denies_every_user(verified_ticket_store, monkeypatch):
    monkeypatch.setattr(settings, "rcl_allowed_roles", "")
    response = client.post(EXTRACT, content=b"x", headers={"Authorization": f"Ticket {TICKET_A}"})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "ROLE_POLICY_NOT_CONFIGURED"


def test_dynamics_unavailable_is_503_with_retry_after(verified_ticket_store):
    verified_ticket_store.unavailable = True
    response = client.post(EXTRACT, content=b"x", headers={"Authorization": f"Ticket {TICKET_A}"})
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "AUTH_UNAVAILABLE"
    assert response.headers["retry-after"] == str(settings.rcl_retry_after_seconds)

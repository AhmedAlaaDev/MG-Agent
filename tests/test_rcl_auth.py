"""Who may call the RCL upload routes: anonymous, invalid, unavailable, cached, multi-token and multi-user callers,
plus browser CORS behaviour of the refusals. Dynamics is replaced by the fake in conftest.py."""

import pytest
import requests
from fastapi.testclient import TestClient

from app.api.rcl_upload_guard import EXTRACT_PATH, LEGACY_PARSE_PATH, LEGACY_SUBMIT_PATH, SUBMIT_PATH
from app.application import rcl_admission, rcl_caller_auth
from app.application.rcl_admission import Admission, user_key
from app.application.rcl_caller_auth import CallerRejected, CallerUnavailable, CallerVerifier, whoami_user
from app.core.config import settings
from app.main import app

client = TestClient(app)
USER_A = "aaaaaaaa-0000-4000-8000-00000000000a"
USER_ONE = "7f3c2a10-1b2c-4d5e-8f90-a1b2c3d4e5f6"
PDF = b"%PDF-1.4 not really a pdf"
UPLOAD = {"file": ("invoice.pdf", PDF, "application/pdf")}


class FakeResponse:
    def __init__(self, status_code=200, body=None, raises=None):
        self.status_code = status_code
        self._body = body
        self._raises = raises

    def json(self):
        if self._raises:
            raise self._raises
        return self._body


def _post(path, headers=None, **kwargs):
    return client.post(path, headers=headers or {}, **kwargs)


# --- anonymous, invalid and unverifiable callers, on every protected path -------------------------------------------


@pytest.mark.parametrize("path", [EXTRACT_PATH, SUBMIT_PATH, LEGACY_PARSE_PATH, LEGACY_SUBMIT_PATH, "/api/rcl-costs/extract"])
def test_an_anonymous_upload_is_refused_on_every_rcl_path(path):
    response = _post(path, headers={"Authorization": ""}, files=UPLOAD)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "AUTHORIZATION_REQUIRED"
    assert response.headers["www-authenticate"].startswith("Bearer")


@pytest.mark.parametrize("path", [EXTRACT_PATH, SUBMIT_PATH, LEGACY_PARSE_PATH, LEGACY_SUBMIT_PATH, "/api/rcl-costs/extract"])
def test_a_ticket_credential_is_refused_because_fastapi_cannot_verify_it(path):
    response = _post(path, headers={"Authorization": "Ticket some-ticket"}, files=UPLOAD)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "INVALID_CREDENTIALS"


def test_an_unverified_user_id_header_is_not_an_identity():
    response = _post(
        EXTRACT_PATH,
        headers={"Authorization": "", "X-MG-User-Id": USER_ONE},
        files=UPLOAD,
    )
    assert response.status_code == 401


def test_a_bearer_token_that_dynamics_rejects_is_refused():
    response = _post(EXTRACT_PATH, headers={"Authorization": "Bearer forged-token"}, files=UPLOAD)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "INVALID_CREDENTIALS"


def test_a_refused_upload_is_not_read_and_takes_no_admission_slot(monkeypatch):
    admission = Admission(max_requests=8, max_user_requests=2, max_documents=64, retry_after_seconds=5)
    monkeypatch.setattr(rcl_admission, "ADMISSION", admission)
    _post(EXTRACT_PATH, headers={"Authorization": ""}, files=UPLOAD)
    assert admission.snapshot() == {"activeRequests": 0, "activeDocuments": 0, "activeCallers": 0}


def test_when_dynamics_cannot_be_asked_the_upload_fails_closed_with_503(monkeypatch):
    def down(resource, token):
        raise CallerUnavailable("Dynamics could not be reached to verify the caller.")

    monkeypatch.setattr(rcl_caller_auth, "CALLERS", CallerVerifier(whoami=down, resource=lambda: "https://org.test", require_dynamics_claims=False))
    response = _post(EXTRACT_PATH, headers={"Authorization": "Bearer test-user-token"}, files=UPLOAD)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "AUTH_UNAVAILABLE"
    assert int(response.headers["retry-after"]) == settings.rcl_retry_after_seconds


# --- a verified caller ----------------------------------------------------------------------------------------------


def test_a_verified_caller_reaches_the_route():
    response = _post(EXTRACT_PATH, headers={"Authorization": "Bearer test-user-token"}, files=UPLOAD)
    # The fixture is not a real invoice, so the route answers with an extraction error, not an authorization one.
    assert response.status_code != 401
    assert response.json()["error"]["code"] not in ("AUTHORIZATION_REQUIRED", "INVALID_CREDENTIALS")


def test_the_verified_user_is_cached_so_each_token_is_checked_once_per_window(verified_dynamics_callers):
    for _ in range(5):
        _post(EXTRACT_PATH, headers={"Authorization": "Bearer test-user-token"}, files=UPLOAD)
    assert verified_dynamics_callers.calls == 1


def test_a_cached_token_is_checked_again_after_the_window(monkeypatch, verified_dynamics_callers):
    now = [1000.0]
    verifier = CallerVerifier(
        whoami=verified_dynamics_callers, resource=lambda: "https://org.test", clock=lambda: now[0], require_dynamics_claims=False
    )
    monkeypatch.setattr(rcl_caller_auth, "CALLERS", verifier)
    assert verifier.verify("Bearer test-user-token") == USER_ONE
    now[0] += settings.rcl_auth_cache_seconds - 1
    verifier.verify("Bearer test-user-token")
    assert verified_dynamics_callers.calls == 1
    now[0] += 2
    verifier.verify("Bearer test-user-token")
    assert verified_dynamics_callers.calls == 2


def test_the_cache_is_bounded(monkeypatch, verified_dynamics_callers):
    monkeypatch.setattr(rcl_caller_auth, "CACHE_ENTRIES", 3)
    verifier = CallerVerifier(whoami=verified_dynamics_callers, resource=lambda: "https://org.test", require_dynamics_claims=False)
    for number in range(10):
        verifier.verify(f"Bearer user-{number}-token")
    assert len(verifier._cache) == 3


def test_several_tokens_of_one_user_share_one_admission_bucket(monkeypatch):
    admission = Admission(max_requests=8, max_user_requests=1, max_documents=64, retry_after_seconds=5)
    monkeypatch.setattr(rcl_admission, "ADMISSION", admission)
    held = admission.begin(user_key(USER_A))
    try:
        second_token = _post(EXTRACT_PATH, headers={"Authorization": "Bearer user-a-second-token"}, files=UPLOAD)
    finally:
        held.close()
    assert second_token.status_code == 429
    assert second_token.json()["error"]["code"] == "USER_CONCURRENCY_LIMIT"


def test_two_verified_users_have_independent_buckets(monkeypatch):
    admission = Admission(max_requests=8, max_user_requests=1, max_documents=64, retry_after_seconds=5)
    monkeypatch.setattr(rcl_admission, "ADMISSION", admission)
    held = admission.begin(user_key(USER_A))
    try:
        other = _post(EXTRACT_PATH, headers={"Authorization": "Bearer user-b-token"}, files=UPLOAD)
    finally:
        held.close()
    assert other.status_code != 429  # a different user is admitted; the fixture PDF then fails extraction


# --- submit, legacy aliases and unrelated routes -------------------------------------------------------------------


def test_submit_requires_a_verified_caller_before_it_does_anything(monkeypatch):
    monkeypatch.setattr(settings, "rcl_backend_base_url", "")
    anonymous = _post(SUBMIT_PATH, headers={"Authorization": ""}, files=UPLOAD)
    assert anonymous.status_code == 401
    verified = _post(SUBMIT_PATH, headers={"Authorization": "Bearer test-user-token"}, files=UPLOAD)
    # With a verified caller, the existing gates run: the backend is not configured, so nothing is sent.
    assert verified.status_code == 503
    assert verified.json()["detail"]["code"] == "RCL_BACKEND_NOT_CONFIGURED"


def test_the_legacy_submit_alias_follows_the_same_rule(monkeypatch):
    monkeypatch.setattr(settings, "rcl_backend_base_url", "")
    assert _post(LEGACY_SUBMIT_PATH, headers={"Authorization": ""}, files=UPLOAD).status_code == 401
    verified = _post(LEGACY_SUBMIT_PATH, headers={"Authorization": "Bearer test-user-token"}, files=UPLOAD)
    assert verified.status_code == 503


def test_routes_outside_rcl_are_not_changed_by_this_guard():
    assert client.get("/health").status_code == 200


# --- browser behaviour ---------------------------------------------------------------------------------------------


def test_a_browser_preflight_for_an_authorized_upload_is_answered_with_the_headers_it_needs():
    response = client.options(
        EXTRACT_PATH,
        headers={
            "Origin": "https://mgc.crm4.dynamics.com",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization,content-type",
        },
    )
    assert response.status_code == 200
    # The origin is on the allowlist, so CORS echoes it. Credentials are not allowed.
    assert response.headers["access-control-allow-origin"] == "https://mgc.crm4.dynamics.com"
    assert "access-control-allow-credentials" not in response.headers
    assert "authorization" in response.headers["access-control-allow-headers"].lower()


def test_a_browser_can_read_the_401_refusal():
    response = _post(
        EXTRACT_PATH,
        headers={"Authorization": "", "Origin": "https://mgc.crm4.dynamics.com"},
        files=UPLOAD,
    )
    assert response.status_code == 401
    assert response.headers["access-control-allow-origin"] == "https://mgc.crm4.dynamics.com"


# --- the Dynamics call itself ---------------------------------------------------------------------------------------


def test_whoami_is_asked_with_the_bearer_token_and_returns_the_lowercase_user_id():
    seen = {}

    def get(url, headers, timeout):
        seen.update(url=url, auth=headers["Authorization"], timeout=timeout)
        return FakeResponse(200, {"UserId": USER_ONE.upper()})

    assert whoami_user("https://org.crm4.dynamics.com/", "tok", get=get) == USER_ONE
    assert seen["url"] == "https://org.crm4.dynamics.com/api/data/v9.2/WhoAmI"
    assert seen["auth"] == "Bearer tok"


@pytest.mark.parametrize("status", [401, 403])
def test_a_token_dynamics_rejects_is_a_rejection(status):
    with pytest.raises(CallerRejected):
        whoami_user("https://org", "tok", get=lambda *a, **k: FakeResponse(status))


@pytest.mark.parametrize("status", [500, 502, 429])
def test_an_unexpected_dynamics_answer_fails_closed(status):
    with pytest.raises(CallerUnavailable):
        whoami_user("https://org", "tok", get=lambda *a, **k: FakeResponse(status))


def test_a_network_failure_fails_closed():
    def unreachable(*args, **kwargs):
        raise requests.ConnectionError("no route")

    with pytest.raises(CallerUnavailable):
        whoami_user("https://org", "tok", get=unreachable)


def test_an_answer_without_a_valid_user_id_is_a_rejection():
    with pytest.raises(CallerRejected):
        whoami_user("https://org", "tok", get=lambda *a, **k: FakeResponse(200, {"UserId": "not-a-guid"}))


def test_an_unreadable_answer_fails_closed():
    with pytest.raises(CallerUnavailable):
        whoami_user("https://org", "tok", get=lambda *a, **k: FakeResponse(200, raises=ValueError("bad json")))


@pytest.mark.parametrize("header", [None, "", "   ", "Ticket abc", "Basic abc", "Bearer   "])
def test_only_a_non_empty_bearer_token_is_accepted_as_a_credential(header):
    verifier = CallerVerifier(whoami=lambda resource, token: USER_ONE, resource=lambda: "https://org")
    with pytest.raises(CallerRejected):
        verifier.verify(header)

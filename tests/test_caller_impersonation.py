"""Dataverse writes run as the signed-in caller, verified through WhoAmI."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.caller_identity import DataverseCallerMiddleware
from app.infrastructure.dataverse import client_service
from app.infrastructure.dataverse.caller import (
    CallerVerificationError,
    acting_as,
    caller_headers,
    verify_caller,
)

USER_ID = "7f3c2a10-1b2c-4d5e-8f90-a1b2c3d4e5f6"


class FakeResponse:
    def __init__(self, status_code=200, body=None):
        self.status_code = status_code
        self._body = body or {}

    def json(self):
        return self._body


def test_whoami_returns_the_token_owner():
    seen = {}

    def fake_get(url, headers, timeout):
        seen["url"] = url
        seen["auth"] = headers["Authorization"]
        return FakeResponse(200, {"UserId": USER_ID})

    assert verify_caller("https://org.crm4.dynamics.com/", "tok", get=fake_get) == USER_ID
    assert seen == {"url": "https://org.crm4.dynamics.com/api/data/v9.2/WhoAmI", "auth": "Bearer tok"}


def test_a_rejected_token_is_refused():
    with pytest.raises(CallerVerificationError):
        verify_caller("https://org", "tok", get=lambda *a, **k: FakeResponse(401))


def test_a_missing_or_malformed_user_id_is_refused():
    with pytest.raises(CallerVerificationError):
        verify_caller("https://org", "", get=lambda *a, **k: FakeResponse(200, {"UserId": USER_ID}))
    with pytest.raises(CallerVerificationError):
        verify_caller("https://org", "tok", get=lambda *a, **k: FakeResponse(200, {"UserId": "not-a-guid"}))


def test_caller_headers_only_inside_the_acting_scope():
    assert caller_headers() == {}
    with acting_as(USER_ID):
        assert caller_headers() == {"MSCRMCallerID": USER_ID}
    assert caller_headers() == {}


def test_client_requests_carry_the_caller_header(monkeypatch):
    sent = {}

    class FakeSession:
        def request(self, method, url, **kwargs):
            sent.update(kwargs)
            return FakeResponse(200)

    class Retry:
        max_retries = 0
        delay = 0
        use_exponential_backoff = False

    client = object.__new__(client_service.DataverseClientService)
    client._session = FakeSession()
    client.base_url = "https://org/api/data/v9.2"
    client._retry_config = Retry()
    client._ensure_auth = lambda: None

    with acting_as(USER_ID):
        client.get("accounts", headers={"X-Test": "1"})
    assert sent["headers"] == {"X-Test": "1", "MSCRMCallerID": USER_ID}

    sent.clear()
    client.get("accounts")
    assert "MSCRMCallerID" not in (sent.get("headers") or {})


def _app(mode, monkeypatch):
    monkeypatch.setenv("DATAVERSE_CALLER_MODE", mode)

    def verify(_url, token):
        if token == "good":
            return USER_ID
        raise CallerVerificationError("Dynamics rejected the token (HTTP 401).")

    app = FastAPI()
    app.add_middleware(DataverseCallerMiddleware, verify=verify, resource=lambda: "https://org")

    @app.post("/extract/pdf")
    def upload():
        return caller_headers()

    @app.post("/other")
    def other():
        return caller_headers()

    return TestClient(app)


def test_off_mode_leaves_requests_alone(monkeypatch):
    client = _app("off", monkeypatch)
    assert client.post("/extract/pdf").json() == {}


def test_optional_mode_uses_a_verified_token(monkeypatch):
    client = _app("optional", monkeypatch)
    assert client.post("/extract/pdf").json() == {}
    assert client.post("/extract/pdf", headers={"Authorization": "Bearer good"}).json() == {"MSCRMCallerID": USER_ID}


def test_a_bad_token_is_refused_in_optional_mode(monkeypatch):
    client = _app("optional", monkeypatch)
    response = client.post("/extract/pdf", headers={"Authorization": "Bearer nope"})
    assert response.status_code == 401


def test_required_mode_needs_a_token_on_covered_routes_only(monkeypatch):
    client = _app("required", monkeypatch)
    assert client.post("/extract/pdf").status_code == 401
    assert client.post("/extract/pdf", headers={"Authorization": "Bearer good"}).status_code == 200
    assert client.post("/other").status_code == 200


def test_an_unknown_mode_falls_back_to_off(monkeypatch):
    monkeypatch.setenv("DATAVERSE_CALLER_MODE", "strict-ish")
    client = _app("strict-ish", monkeypatch)
    assert client.post("/extract/pdf").status_code == 200


# --- Stopgap: the page user becomes the Owner of records a request creates ---

from app.infrastructure.dataverse.caller import owner_bind_for, page_owner, valid_user_id  # noqa: E402

PAGE_USER = "11111111-2222-3333-4444-555555555555"


class RecordingSession:
    """Answers 403 to any create that carries an owner, like an app user without Assign."""

    def __init__(self, refuse_owner=False):
        self.calls = []
        self.refuse_owner = refuse_owner

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, dict(kwargs.get("json") or {})))
        if self.refuse_owner and "ownerid@odata.bind" in (kwargs.get("json") or {}):
            return FakeResponse(403)
        return FakeResponse(201, {"mesco_operationid": "new"})


def _client_with(session):
    class Retry:
        max_retries = 0
        delay = 0
        use_exponential_backoff = False

    client = object.__new__(client_service.DataverseClientService)
    client._session = session
    client.base_url = "https://org/api/data/v9.2"
    client._retry_config = Retry()
    client._ensure_auth = lambda: None
    return client


def test_a_page_user_owns_the_operations_it_creates():
    session = RecordingSession()
    with page_owner(PAGE_USER):
        _client_with(session).post("mesco_operations", json={"mesco_masterblno": "X1"})
    assert session.calls[0][2]["ownerid@odata.bind"] == f"/systemusers({PAGE_USER})"


def test_updates_never_change_an_existing_owner():
    session = RecordingSession()
    with page_owner(PAGE_USER):
        _client_with(session).patch("mesco_operations(abc)", json={"mesco_masterblno": "X1"})
    assert "ownerid@odata.bind" not in session.calls[0][2]


def test_other_entities_are_left_alone():
    with page_owner(PAGE_USER):
        assert owner_bind_for("mesco_vendorinvoices") == {}
        assert owner_bind_for("mesco_operations") == {"ownerid@odata.bind": f"/systemusers({PAGE_USER})"}


def test_a_refused_owner_is_retried_without_it():
    session = RecordingSession(refuse_owner=True)
    with page_owner(PAGE_USER):
        response = _client_with(session).post("mesco_operations", json={"mesco_masterblno": "X1"})
    assert response.status_code == 201
    assert [("ownerid@odata.bind" in call[2]) for call in session.calls] == [True, False]


def test_an_invalid_page_user_is_ignored():
    assert valid_user_id("not-a-guid") is None
    assert valid_user_id("{11111111-2222-3333-4444-555555555555}") == PAGE_USER


def test_the_owner_switch_turns_the_stopgap_off(monkeypatch):
    monkeypatch.setenv("DATAVERSE_PAGE_OWNER", "off")
    with page_owner(PAGE_USER):
        assert owner_bind_for("mesco_operations") == {}


def test_the_upload_header_sets_the_owner_for_covered_routes(monkeypatch):
    monkeypatch.setenv("DATAVERSE_CALLER_MODE", "off")

    app = FastAPI()
    app.add_middleware(DataverseCallerMiddleware, verify=lambda *a: USER_ID, resource=lambda: "https://org")

    @app.post("/extract/pdf")
    def upload():
        return owner_bind_for("mesco_operations")

    @app.post("/upload/dataverse/json")
    def review_upload():
        return owner_bind_for("mesco_operations")

    @app.post("/other")
    def other():
        return owner_bind_for("mesco_operations")

    client = TestClient(app)
    expected = {"ownerid@odata.bind": f"/systemusers({PAGE_USER})"}
    assert client.post("/extract/pdf", headers={"X-MG-User-Id": PAGE_USER}).json() == expected
    # The review page creates the records through /upload/dataverse/json.
    assert client.post("/upload/dataverse/json", headers={"X-MG-User-Id": PAGE_USER}).json() == expected
    assert client.post("/other", headers={"X-MG-User-Id": PAGE_USER}).json() == {}

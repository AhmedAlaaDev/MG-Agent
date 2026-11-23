"""Token policy for the RCL routes: claim checks before any network call, WhoAmI as the proof, the verification cache,
and the browser origin allowlist. These tests use real JWT-shaped tokens and do not use the endpoint stand-in."""

import base64
import json

import pytest
from fastapi.testclient import TestClient

from app.application import rcl_caller_auth
from app.application.rcl_caller_auth import CallerRejected, CallerUnavailable, CallerVerifier, check_claims, decode_claims
from app.core.config import settings
from app.main import app, cors_origins

ORG = "https://mgc.crm4.dynamics.com"
TENANT = "11111111-2222-3333-4444-555555555555"
USER = "7f3c2a10-1b2c-4d5e-8f90-a1b2c3d4e5f6"
NOW = 1_800_000_000.0


def make_jwt(**claims) -> str:
    def part(data: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")

    payload = {"aud": ORG + "/", "tid": TENANT, "idtyp": "user", "exp": NOW + 3600}
    payload.update(claims)
    return f"{part({'alg': 'none', 'typ': 'JWT'})}.{part(payload)}.signature"


class Dynamics:
    def __init__(self, user=USER):
        self.calls = 0
        self.user = user

    def __call__(self, resource, token):
        self.calls += 1
        if self.user is None:
            raise CallerRejected("INVALID_CREDENTIALS", "Dynamics rejected the Bearer token.")
        return self.user


def verifier(dynamics, *, now=NOW, tenant=TENANT, cache=60):
    return CallerVerifier(
        whoami=dynamics,
        resource=lambda: ORG,
        clock=lambda: 0.0,
        wall=lambda: now,
        tenant=lambda: tenant,
        cache_seconds=lambda: cache,
    )


# --- claims ----------------------------------------------------------------------------------------------------------


def test_a_jwt_payload_is_read_and_a_non_jwt_is_not():
    assert decode_claims(make_jwt())["tid"] == TENANT
    assert decode_claims("not-a-jwt") is None
    assert decode_claims("a.b.c") is None


def test_a_valid_delegated_claim_set_passes():
    check_claims(decode_claims(make_jwt()), ORG, TENANT, NOW)


@pytest.mark.parametrize(
    "claims, code",
    [
        ({"exp": NOW - 1}, "TOKEN_EXPIRED"),
        ({"idtyp": "app"}, "APPLICATION_TOKEN_NOT_ACCEPTED"),
        ({"aud": "https://another.crm.dynamics.com"}, "WRONG_AUDIENCE"),
        ({"aud": None}, "WRONG_AUDIENCE"),
        ({"tid": "99999999-0000-0000-0000-000000000000"}, "WRONG_TENANT"),
        ({"tid": None}, "WRONG_TENANT"),
    ],
)
def test_each_wrong_claim_is_refused_with_its_own_code(claims, code):
    with pytest.raises(CallerRejected) as refused:
        check_claims(decode_claims(make_jwt(**claims)), ORG, TENANT, NOW)
    assert refused.value.code == code


def test_a_token_that_is_not_a_jwt_is_refused():
    with pytest.raises(CallerRejected) as refused:
        check_claims(None, ORG, TENANT, NOW)
    assert refused.value.code == "INVALID_CREDENTIALS"


# --- verifier: refusals never reach Dynamics -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "token, code",
    [
        ("opaque-token", "INVALID_CREDENTIALS"),
        (make_jwt(exp=NOW - 5), "TOKEN_EXPIRED"),
        (make_jwt(idtyp="app"), "APPLICATION_TOKEN_NOT_ACCEPTED"),
        (make_jwt(aud="https://other.crm.dynamics.com"), "WRONG_AUDIENCE"),
        (make_jwt(tid="99999999-0000-0000-0000-000000000000"), "WRONG_TENANT"),
    ],
)
def test_a_refused_claim_set_is_refused_without_asking_dynamics(token, code):
    dynamics = Dynamics()
    with pytest.raises(CallerRejected) as refused:
        verifier(dynamics).verify(f"Bearer {token}")
    assert refused.value.code == code
    assert dynamics.calls == 0


def test_without_a_configured_tenant_every_request_is_refused_fail_closed():
    dynamics = Dynamics()
    with pytest.raises(CallerUnavailable) as refused:
        verifier(dynamics, tenant="").verify(f"Bearer {make_jwt()}")
    assert refused.value.code == "AUTH_NOT_CONFIGURED"
    assert dynamics.calls == 0


def test_a_valid_token_is_proved_by_dynamics_once_and_then_cached():
    dynamics = Dynamics()
    v = verifier(dynamics)
    token = f"Bearer {make_jwt()}"
    assert v.verify(token) == USER
    assert v.verify(token) == USER
    assert dynamics.calls == 1


def test_a_token_dynamics_rejects_is_refused_even_though_its_claims_are_fine():
    dynamics = Dynamics(user=None)
    with pytest.raises(CallerRejected) as refused:
        verifier(dynamics).verify(f"Bearer {make_jwt()}")
    assert refused.value.code == "INVALID_CREDENTIALS"
    assert dynamics.calls == 1


# --- cache: scope and lifetime -------------------------------------------------------------------------------------


def test_the_cache_is_scoped_to_the_organisation():
    dynamics = Dynamics()
    token = f"Bearer {make_jwt()}"
    verifier(dynamics).verify(token)
    other_org = CallerVerifier(
        whoami=dynamics, resource=lambda: "https://other.crm4.dynamics.com", clock=lambda: 0.0, wall=lambda: NOW,
        tenant=lambda: TENANT, cache_seconds=lambda: 60,
    )
    # The token's audience differs from the other organisation, so it is refused by the claim check first.
    with pytest.raises(CallerRejected):
        other_org.verify(token)
    assert dynamics.calls == 1


def test_a_cached_entry_is_not_trusted_after_the_cache_window():
    dynamics = Dynamics()
    clock = [0.0]
    v = CallerVerifier(whoami=dynamics, resource=lambda: ORG, clock=lambda: clock[0], wall=lambda: NOW,
                       tenant=lambda: TENANT, cache_seconds=lambda: 60)
    token = f"Bearer {make_jwt()}"
    v.verify(token)
    clock[0] = 59.0
    v.verify(token)
    assert dynamics.calls == 1
    clock[0] = 61.0
    v.verify(token)
    assert dynamics.calls == 2


def test_a_cache_entry_never_outlives_the_token_itself():
    dynamics = Dynamics()
    clock = [0.0]
    v = CallerVerifier(whoami=dynamics, resource=lambda: ORG, clock=lambda: clock[0], wall=lambda: NOW + clock[0],
                       tenant=lambda: TENANT, cache_seconds=lambda: 900)
    token = f"Bearer {make_jwt(exp=NOW + 10)}"
    v.verify(token)
    clock[0] = 11.0  # the token expires 10 seconds after it was verified
    with pytest.raises(CallerRejected):
        v.verify(token)  # the claim check now refuses it, without the cache
    assert dynamics.calls == 1


def test_a_zero_cache_window_asks_dynamics_every_time():
    dynamics = Dynamics()
    v = verifier(dynamics, cache=0)
    token = f"Bearer {make_jwt()}"
    v.verify(token)
    v.verify(token)
    assert dynamics.calls == 2


def test_the_default_cache_window_is_one_minute():
    assert settings.rcl_auth_cache_seconds == 60


# --- through the real application ----------------------------------------------------------------------------------


def test_the_endpoint_refuses_an_application_token_before_any_pdf_is_read(monkeypatch):
    monkeypatch.setattr(rcl_caller_auth, "CALLERS", verifier(Dynamics()))
    client = TestClient(app)
    response = client.post(
        "/api/rcl-sales/extract",
        files=[("file", ("x.pdf", b"%PDF-1.4 x", "application/pdf"))],
        headers={"Authorization": f"Bearer {make_jwt(idtyp='app')}"},
    )
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "APPLICATION_TOKEN_NOT_ACCEPTED"


def test_the_endpoint_fails_closed_when_the_tenant_is_not_configured(monkeypatch):
    monkeypatch.setattr(rcl_caller_auth, "CALLERS", verifier(Dynamics(), tenant=""))
    client = TestClient(app)
    response = client.post(
        "/api/rcl-costs/extract",
        files=[("file", ("x.pdf", b"%PDF-1.4 x", "application/pdf"))],
        headers={"Authorization": f"Bearer {make_jwt()}"},
    )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "AUTH_NOT_CONFIGURED"


def test_the_endpoint_admits_a_valid_delegated_token(monkeypatch):
    monkeypatch.setattr(rcl_caller_auth, "CALLERS", verifier(Dynamics()))
    client = TestClient(app)
    response = client.post(
        "/api/rcl-costs/extract",
        files=[("file", ("x.pdf", b"%PDF-1.4 x", "application/pdf"))],
        headers={"Authorization": f"Bearer {make_jwt()}"},
    )
    assert response.status_code == 200  # admitted; the fixture is not a DP World invoice, so the file itself fails


# --- browser origin allowlist --------------------------------------------------------------------------------------


def test_the_default_allowlist_is_the_dynamics_organisation_and_the_extractor_host(monkeypatch):
    monkeypatch.setattr(settings, "cors_allowed_origins", "")
    monkeypatch.delenv("BASE_URL", raising=False)
    assert cors_origins() == ["https://mgc.crm4.dynamics.com", "https://crmtools.corporate-mg.com"]


def test_a_configured_allowlist_replaces_the_default(monkeypatch):
    monkeypatch.setattr(settings, "cors_allowed_origins", "https://a.example, https://b.example/")
    assert cors_origins() == ["https://a.example", "https://b.example"]


def test_an_allowed_origin_is_answered_with_its_own_origin_and_no_credentials():
    client = TestClient(app)
    response = client.options("/api/rcl-costs/extract", headers={
        "Origin": "https://mgc.crm4.dynamics.com",
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "authorization",
    })
    assert response.headers["access-control-allow-origin"] == "https://mgc.crm4.dynamics.com"
    assert "access-control-allow-credentials" not in response.headers


def test_an_unlisted_origin_gets_no_allow_origin_header():
    client = TestClient(app)
    response = client.options("/api/rcl-costs/extract", headers={
        "Origin": "https://evil.example",
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "authorization",
    })
    assert "access-control-allow-origin" not in response.headers


def test_a_refusal_is_readable_only_by_a_listed_origin():
    client = TestClient(app)
    allowed = client.post("/api/rcl-costs/extract", files=[("file", ("x.pdf", b"%PDF-1.4 x", "application/pdf"))],
                          headers={"Origin": "https://mgc.crm4.dynamics.com"})
    unlisted = client.post("/api/rcl-costs/extract", files=[("file", ("x.pdf", b"%PDF-1.4 x", "application/pdf"))],
                           headers={"Origin": "https://evil.example"})
    assert allowed.status_code == 401 and allowed.headers["access-control-allow-origin"] == "https://mgc.crm4.dynamics.com"
    assert unlisted.status_code == 401 and "access-control-allow-origin" not in unlisted.headers

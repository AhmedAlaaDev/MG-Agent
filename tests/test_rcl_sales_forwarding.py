"""HTTP forwarding from FastAPI to the existing NestJS staging route. Only the HTTP boundary is mocked.

What each test proves about the outbound call:
- which URL, method-equivalent (POST), header, timeout and body were used;
- that every backend status is returned as-is, so nothing non-2xx is reported as success;
- that a failed or timed-out call is not retried, so no duplicate request is sent by FastAPI.
"""

import hashlib

import pytest
import requests
from fastapi.testclient import TestClient

from app.api.routers import rcl_invoices as forwarding
from app.application.rcl_nestjs_contract import build_stage_request
from app.core.config import settings
from app.infrastructure.pdf.parsers.pdf_rcl_import_invoice import parse_rcl_import_invoice_pdf
from app.main import app
from paths import PROJECT_ROOT
from rcl_pdf_builder import build_far137_pdf, make_charge, reference_charges, reference_pdf

client = TestClient(app, headers={"Authorization": "Ticket a0000000-0000-4000-8000-000000000001"})
SUBMIT = "/api/rcl-sales/submit"
REAL = PROJECT_ROOT / "tests" / "test_fixtures" / "rcl" / "real"
BASE = "https://backend.example/api/v1"


@pytest.fixture(autouse=True)
def forwarding_mechanics_without_known_gaps(monkeypatch):
    """Tests the HTTP mechanics only. Known backend gaps are tested in test_rcl_sales_gaps.py."""
    from app.api.routers import rcl_sales as sales_router

    monkeypatch.setattr(sales_router, "backend_gaps", lambda extraction: [])


class _Backend:
    """A recorded HTTP response. `calls` lists every outbound request made."""

    def __init__(self, status=201, body=None, text=None, raises=None):
        self.status, self.body, self.text, self.raises = status, body, text, raises
        self.calls: list[dict] = []

    def __call__(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        if self.raises is not None:
            raise self.raises
        return _Response(self.status, self.body, self.text)


class _Response:
    def __init__(self, status, body, text):
        self.status_code = status
        self._body = body
        self.text = text if text is not None else str(body)

    def json(self):
        if self._body is None:
            raise ValueError("not JSON")
        return self._body


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setattr(settings, "rcl_backend_base_url", BASE + "/")
    return BASE


def _install(monkeypatch, backend: _Backend) -> _Backend:
    monkeypatch.setattr(forwarding.requests, "post", backend)
    return backend


def _submit(pdf: bytes, auth: str | None = "Ticket a0000000-0000-4000-8000-000000000001"):
    headers = {"Authorization": auth} if auth is not None else {"Authorization": ""}
    return client.post(SUBMIT, files={"file": ("invoice.pdf", pdf, "application/pdf")}, headers=headers)


def _reconciled_pdf() -> bytes:
    # Synthetic, consistent single-row EGP invoice used only to reach the forwarding path.
    charges = [make_charge(1, "30490", "LIFT OFF CHARGE", size_type="20 GP", rate="250.00")]
    return build_far137_pdf(charges, totals={"total_vat": "35.00", "total_amount": "285.00", "total_payable": "285.00"})


def test_the_request_goes_to_the_existing_route_with_the_caller_credentials_unchanged(monkeypatch, configured):
    backend = _install(monkeypatch, _Backend(201, {"stagingStatus": "STAGED"}))
    pdf = _reconciled_pdf()
    response = _submit(pdf, auth="Ticket a0000000-0000-4000-8000-000000000001")
    assert response.status_code == 201
    [call] = backend.calls
    assert call["url"] == BASE + "/rcl-invoice-imports"
    assert call["headers"] == {"Authorization": "Ticket a0000000-0000-4000-8000-000000000001"}
    assert call["timeout"] == forwarding.BACKEND_TIMEOUT_SECONDS


def test_the_body_is_exactly_the_adapter_output_and_carries_the_file_hash(monkeypatch, configured):
    backend = _install(monkeypatch, _Backend(201, {"stagingStatus": "STAGED"}))
    pdf = _reconciled_pdf()
    _submit(pdf)
    expected = build_stage_request(parse_rcl_import_invoice_pdf(pdf), file_sha256=hashlib.sha256(pdf).hexdigest())
    assert backend.calls[0]["json"] == expected


@pytest.mark.parametrize(
    "status, body",
    [
        (201, {"stagingStatus": "STAGED"}),
        (200, {"stagingStatus": "ALREADY_STAGED"}),
        (401, {"message": "Unauthorized"}),
        (403, {"message": "Forbidden"}),
        (409, {"message": "different content"}),
        (422, {"code": "FINANCIAL_RECONCILIATION_FAILED"}),
        (500, {"message": "Internal error"}),
    ],
)
def test_every_backend_status_is_passed_through_so_no_failure_is_reported_as_success(monkeypatch, configured, status, body):
    backend = _install(monkeypatch, _Backend(status, body))
    response = _submit(_reconciled_pdf())
    assert response.status_code == status
    assert response.json() == body
    assert len(backend.calls) == 1


def test_a_backend_response_that_is_not_json_is_reported_as_invalid_not_as_success(monkeypatch, configured):
    _install(monkeypatch, _Backend(502, body=None, text="<html>bad gateway</html>"))
    response = _submit(_reconciled_pdf())
    assert response.status_code == 502
    assert response.json()["code"] == "RCL_BACKEND_INVALID_RESPONSE"


@pytest.mark.parametrize("error", [requests.Timeout("timed out"), requests.ConnectionError("no route")])
def test_a_timeout_or_connection_failure_is_502_and_is_not_retried(monkeypatch, configured, error):
    backend = _install(monkeypatch, _Backend(raises=error))
    response = _submit(_reconciled_pdf())
    assert response.status_code == 502
    assert response.json()["detail"]["code"] == "RCL_BACKEND_UNREACHABLE"
    assert len(backend.calls) == 1, "FastAPI must not retry: the caller decides whether to send again"


def test_a_submission_that_is_refused_locally_sends_no_request(monkeypatch, configured):
    backend = _install(monkeypatch, _Backend(201, {}))
    mismatched = build_far137_pdf(reference_charges(), totals={"total_vat": "99.00"})
    response = _submit(mismatched)
    assert response.status_code == 422
    assert backend.calls == []


def test_an_unverifiable_submission_sends_no_request(monkeypatch, configured):
    backend = _install(monkeypatch, _Backend(201, {}))
    blank_vat = build_far137_pdf([make_charge(1, "30490", "LIFT OFF CHARGE", size_type="20 GP", vat_amount="")])
    response = _submit(blank_vat)
    assert response.status_code == 422
    assert backend.calls == []


def test_missing_credentials_are_refused_before_anything_is_sent(monkeypatch, configured):
    backend = _install(monkeypatch, _Backend(201, {}))
    response = _submit(_reconciled_pdf(), auth=None)
    assert response.status_code == 401
    assert backend.calls == []


def test_an_unconfigured_backend_is_refused_before_anything_is_sent(monkeypatch):
    monkeypatch.setattr(settings, "rcl_backend_base_url", "")
    backend = _install(monkeypatch, _Backend(201, {}))
    response = _submit(_reconciled_pdf())
    assert response.status_code == 503
    assert backend.calls == []


def test_the_forwarded_body_for_a_real_invoice_contains_no_exchange_rate(monkeypatch, configured):
    backend = _install(monkeypatch, _Backend(422, {"code": "FINANCIAL_RECONCILIATION_UNVERIFIABLE"}))
    # A real invoice is refused by FastAPI's own gate, so nothing is sent for it. The adapter output is
    # checked directly for the same real PDF, which is the body that would be sent if it were reconciled.
    data = (REAL / "import_SHACB26002949_copy3.pdf").read_bytes()
    body = build_stage_request(parse_rcl_import_invoice_pdf(data), file_sha256=hashlib.sha256(data).hexdigest())
    assert "exchangeRate" not in str(body)
    assert backend.calls == []

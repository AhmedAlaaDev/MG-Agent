"""Submit gate for RCL import invoices: only a RECONCILED invoice may reach the staging backend.

The submit endpoint accepts a PDF only. The financial payload is derived here from the PDF, so
client-supplied JSON, booleans or totals cannot change the decision. Every blocked request must
return 422 before any outbound call.
"""

from unittest import mock

import pytest
import requests
from fastapi.testclient import TestClient

from app.api.routers import rcl_invoices as rcl_router
from app.api.routers import rcl_sales as sales_router
from app.core.config import settings
from app.main import app
from rcl_pdf_builder import build_far137_pdf, make_charge, reference_charges, reference_pdf


@pytest.fixture(autouse=True)
def forwarding_mechanics_without_known_gaps(monkeypatch):
    """These tests cover the forwarding path. The known backend gaps block it by design; see test_rcl_sales_gaps.py."""
    monkeypatch.setattr(sales_router, "backend_gaps", lambda extraction: [])

client = TestClient(app, headers={"Authorization": "Ticket a0000000-0000-4000-8000-000000000001"})
SUBMIT = "/extract/invoice/rcl-import/submit"
AUTH = {"Authorization": "Ticket a0000000-0000-4000-8000-000000000001"}


@pytest.fixture
def backend(monkeypatch):
    """A configured backend whose calls are recorded. Each test asserts whether any call happened."""
    monkeypatch.setattr(settings, "rcl_backend_base_url", "https://backend.example")
    calls: list[dict] = []

    class _Response:
        status_code = 201
        text = "{}"

        def json(self):
            return {"stagingStatus": "STAGED"}

    def record(url, **kwargs):
        calls.append({"url": url, **kwargs})
        return _Response()

    monkeypatch.setattr(rcl_router.requests, "post", record)
    return calls


def _submit(pdf: bytes, data: dict | None = None):
    return client.post(
        SUBMIT,
        files={"file": ("invoice.pdf", pdf, "application/pdf")},
        data=data or {},
        headers=AUTH,
    )


def _mismatch_pdf() -> bytes:
    # Printed VAT total 99.00 does not match the row VAT (35.00): MISMATCH.
    return build_far137_pdf(reference_charges(), totals={"total_vat": "99.00"})


def _unverifiable_pdf() -> bytes:
    # The row's VAT cells are blank: UNVERIFIABLE, and a blank VAT is never zero.
    return build_far137_pdf([make_charge(1, "30490", "LIFT OFF CHARGE", size_type="20 GP", vat_amount="")])


def _extraction_failed_pdf() -> bytes:
    # An unreadable amount is an extraction error, so reconciliation is not the reason for refusal.
    return build_far137_pdf([make_charge(1, "30490", "LIFT OFF CHARGE", size_type="20 GP", vat_amount="2O.80")])


def test_a_reconciled_invoice_is_forwarded_with_its_file_hash(backend):
    response = _submit(reference_pdf())
    assert response.status_code == 201
    assert len(backend) == 1
    body = backend[0]["json"]
    # The body is the backend's own DTO. Reconciliation is recomputed there and is not forwarded as a flag.
    assert set(body) == {"payload", "fileSha256"}
    assert "financialReconciliation" not in body["payload"]
    assert len(body["fileSha256"]) == 64


@pytest.mark.parametrize(
    "pdf, expected_code, expected_status",
    [
        (_mismatch_pdf(), "FINANCIAL_RECONCILIATION_FAILED", "MISMATCH"),
        (_unverifiable_pdf(), "FINANCIAL_RECONCILIATION_UNVERIFIABLE", "UNVERIFIABLE"),
    ],
    ids=["mismatch", "unverifiable"],
)
def test_a_blocked_invoice_returns_422_with_its_reason_and_no_backend_call(backend, pdf, expected_code, expected_status):
    response = _submit(pdf)
    assert response.status_code == 422
    body = response.json()
    assert body["error"]["code"] == expected_code
    assert body["error"]["financialStatus"] == expected_status
    assert body["issues"], "the response must name each unresolved check"
    assert backend == []


def test_an_extraction_failure_is_refused_with_its_extraction_error_and_no_backend_call(backend):
    response = _submit(_extraction_failed_pdf())
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "INVALID_CHARGE_TABLE"
    assert backend == []


def test_client_supplied_reconciliation_flags_cannot_override_the_decision(backend):
    response = _submit(
        _mismatch_pdf(),
        data={"financialReconciled": "true", "financialReconciliation": "RECONCILED", "status": "RECONCILED"},
    )
    assert response.status_code == 422
    assert response.json()["error"]["financialStatus"] == "MISMATCH"
    assert backend == []


def test_client_supplied_json_is_not_read_by_the_submit_endpoint(backend):
    # The endpoint takes a PDF only. A JSON payload with a RECONCILED status and wrong totals is ignored.
    response = client.post(
        SUBMIT,
        files={"file": ("invoice.pdf", _mismatch_pdf(), "application/pdf")},
        data={"payload": '{"financialReconciliation": {"status": "RECONCILED"}, "totals": {"totalPayable": "1.00"}}'},
        headers=AUTH,
    )
    assert response.status_code == 422
    assert backend == []


def test_a_blocked_invoice_makes_no_outbound_request_even_when_the_backend_is_configured(backend):
    with mock.patch.object(requests, "get", side_effect=AssertionError("no outbound GET")):
        assert _submit(_mismatch_pdf()).status_code == 422
    assert backend == []


def test_the_gate_is_the_decision_point_not_the_status_text(monkeypatch, backend):
    # If the gate were removed, a mismatch would be forwarded. This test fails then, proving the gate is load-bearing.
    monkeypatch.setattr(sales_router, "STATUS_RECONCILED", "MISMATCH")
    _submit(_mismatch_pdf())
    assert len(backend) == 1

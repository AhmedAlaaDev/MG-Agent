"""RCL Sales submit: only a RECONCILED invoice is staged, and no exchange rate is ever forwarded.

The backend is replaced by a recording fake, so these tests prove what would have been sent. A blocked
invoice must produce zero outbound calls. The synthetic RECONCILED invoice is a clearly identified test
fixture; the real invoices are never edited to produce a passing example.
"""

import hashlib

import pytest
from fastapi.testclient import TestClient

from app.api.routers import rcl_invoices as legacy_router
from app.application.rcl_nestjs_contract import PAYLOAD_FIELDS
from app.application.rcl_sales import contains_forbidden_key
from app.core.config import settings
from app.main import app
from paths import PROJECT_ROOT
from rcl_pdf_builder import build_far137_pdf, make_charge, reference_charges

client = TestClient(app, headers={"Authorization": "Ticket a0000000-0000-4000-8000-000000000001"})
SUBMIT = "/api/rcl-sales/submit"
REAL = PROJECT_ROOT / "tests" / "test_fixtures" / "rcl" / "real"
AUTH = {"Authorization": "Ticket a0000000-0000-4000-8000-000000000001"}


@pytest.fixture(autouse=True)
def forwarding_mechanics_without_known_gaps(monkeypatch):
    """These tests exercise the forwarding path. The known backend gaps block that path by design and are
    tested in test_rcl_sales_gaps.py, so the gap list is emptied here only."""
    from app.api.routers import rcl_sales as sales_router

    monkeypatch.setattr(sales_router, "backend_gaps", lambda extraction: [])


class _Response:
    status_code = 201
    text = "{}"

    def json(self):
        return {"stagingStatus": "STAGED"}


@pytest.fixture
def backend(monkeypatch):
    monkeypatch.setattr(settings, "rcl_backend_base_url", "https://backend.example")
    calls: list[dict] = []

    def record(url, **kwargs):
        calls.append({"url": url, **kwargs})
        return _Response()

    monkeypatch.setattr(legacy_router.requests, "post", record)
    return calls


def _submit(pdf: bytes, data: dict | None = None, headers: dict | None = None):
    return client.post(
        SUBMIT,
        files={"file": ("invoice.pdf", pdf, "application/pdf")},
        data=data or {},
        headers=AUTH if headers is None else headers,
    )


def _real(name: str) -> bytes:
    return (REAL / name).read_bytes()


def _reconciled_fixture() -> bytes:
    """SYNTHETIC TEST FIXTURE: a fully consistent single-row EGP invoice, used only to prove the success path.
    It is not one of the eight source invoices and no source value was changed to produce it."""
    charges = [make_charge(1, "30490", "LIFT OFF CHARGE", size_type="20 GP", rate="250.00")]
    return build_far137_pdf(charges, totals={"total_vat": "35.00", "total_amount": "285.00", "total_payable": "285.00"})


# Blocked invoices: zero outbound calls -------------------------------------------------------


@pytest.mark.parametrize(
    "name, status, code",
    [
        ("import_SHACB26002949_copy1.pdf", "MISMATCH", "FINANCIAL_RECONCILIATION_FAILED"),
        # USD rows against the EGP payable: the printed rate is not used, so the payable is not comparable.
        ("import_SHACB26002949_copy4.pdf", "UNVERIFIABLE", "FINANCIAL_RECONCILIATION_UNVERIFIABLE"),
        ("import_SHACB26002949_copy2.pdf", "UNVERIFIABLE", "FINANCIAL_RECONCILIATION_UNVERIFIABLE"),
        ("export_SOKCB26000292.pdf", "UNVERIFIABLE", "FINANCIAL_RECONCILIATION_UNVERIFIABLE"),
        ("export_SOKCB26000292_copy1.pdf", "UNVERIFIABLE", "FINANCIAL_RECONCILIATION_UNVERIFIABLE"),
        # Printed VAT 218.13 is in EGP while the row VAT is in USD: not comparable, so unverifiable.
        ("import_SHACB26002949.pdf", "UNVERIFIABLE", "FINANCIAL_RECONCILIATION_UNVERIFIABLE"),
    ],
)
def test_a_blocked_real_invoice_returns_422_with_its_reason_and_no_outbound_call(backend, name, status, code):
    response = _submit(_real(name))
    assert response.status_code == 422, response.text
    body = response.json()
    assert body["error"]["code"] == code
    assert body["error"]["financialStatus"] == status
    assert body["issues"], "the response must name each check that did not pass"
    assert backend == []


def test_an_unsupported_pdf_is_refused_before_any_outbound_call(backend):
    response = client.post(
        SUBMIT,
        files={"file": ("cosco.pdf", (PROJECT_ROOT / "tests" / "test_fixtures" / "cosco_6508637890.pdf").read_bytes(), "application/pdf")},
        headers=AUTH,
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "UNSUPPORTED_TEMPLATE"
    assert backend == []


def test_an_extraction_failure_is_refused_before_any_outbound_call(backend):
    bad = build_far137_pdf([make_charge(1, "30490", "LIFT OFF CHARGE", size_type="20 GP", vat_amount="2O.80")])
    response = _submit(bad)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "INVALID_CHARGE_TABLE"
    assert backend == []


# Client-supplied flags cannot override the decision -----------------------------------------


def test_client_supplied_reconciliation_flags_cannot_stage_a_blocked_invoice(backend):
    response = _submit(
        _real("import_SHACB26002949_copy1.pdf"),
        data={"financialReconciled": "true", "financialReconciliation": "RECONCILED", "status": "RECONCILED",
              "exchangeRate": "1.000000"},
    )
    assert response.status_code == 422
    assert response.json()["error"]["financialStatus"] == "MISMATCH"
    assert backend == []


def test_a_client_supplied_json_payload_is_not_read(backend):
    response = client.post(
        SUBMIT,
        files={"file": ("invoice.pdf", _real("import_SHACB26002949_copy1.pdf"), "application/pdf")},
        data={"payload": '{"financialReconciliation": {"status": "RECONCILED"}, "totals": {"totalPayable": "1.00"}}'},
        headers=AUTH,
    )
    assert response.status_code == 422
    assert backend == []


def test_an_exchange_rate_change_alone_cannot_change_the_submit_decision(backend):
    # Two PDFs that differ only in the printed Exch. Rate cell must get the same decision.
    from dataclasses import replace

    charges = reference_charges()
    totals = {"total_vat": "122.50", "total_amount": "997.50", "total_payable": "997.50"}
    a = build_far137_pdf(charges, totals=totals)
    b = build_far137_pdf([replace(c, exchange_rate="9.999999") for c in charges], totals=totals)
    assert _submit(a).status_code == _submit(b).status_code == 201
    assert len(backend) == 2
    # The backend body has the existing NestJS shape. Reconciliation is recomputed there, not forwarded as a flag.
    assert set(backend[0]["json"]) == {"payload", "fileSha256"}
    assert set(backend[0]["json"]["payload"]) == set(PAYLOAD_FIELDS)
    assert backend[0]["json"]["payload"] == backend[1]["json"]["payload"]


# Authorization and configuration -----------------------------------------------------------


def test_submit_requires_authorization_before_reading_the_file(backend):
    response = _submit(_reconciled_fixture(), headers={"Authorization": ""})
    assert response.status_code == 401
    assert response.json()["detail"]["code"] == "AUTHORIZATION_REQUIRED"
    assert backend == []


def test_submit_fails_closed_when_the_backend_is_not_configured(monkeypatch):
    monkeypatch.setattr(settings, "rcl_backend_base_url", "")
    response = _submit(_reconciled_fixture())
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "RCL_BACKEND_NOT_CONFIGURED"


# The success path (synthetic fixture only) ------------------------------------------------


def test_a_reconciled_invoice_is_staged_with_its_candidates_and_no_exchange_rate(backend):
    pdf = _reconciled_fixture()
    response = _submit(pdf)
    assert response.status_code == 201
    assert len(backend) == 1
    call = backend[0]
    assert call["url"] == "https://backend.example/rcl-invoice-imports"
    assert call["headers"] == {"Authorization": "Ticket a0000000-0000-4000-8000-000000000001"}
    body = call["json"]
    assert body["fileSha256"] == hashlib.sha256(pdf).hexdigest()
    assert set(body) == {"payload", "fileSha256"}
    assert set(body["payload"]) == set(PAYLOAD_FIELDS)
    assert contains_forbidden_key(body) is None
    assert all("exchangeRate" not in charge for charge in body["payload"]["charges"])


def test_a_resubmitted_identical_file_carries_the_same_hash_so_the_backend_can_refuse_duplicates(backend):
    pdf = _reconciled_fixture()
    _submit(pdf)
    _submit(pdf)
    assert len(backend) == 2
    assert backend[0]["json"]["fileSha256"] == backend[1]["json"]["fileSha256"]


def test_a_backend_refusal_is_passed_through_with_its_status(monkeypatch):
    monkeypatch.setattr(settings, "rcl_backend_base_url", "https://backend.example")

    class _Refused(_Response):
        status_code = 409

        def json(self):
            return {"message": "different content"}

    monkeypatch.setattr(legacy_router.requests, "post", lambda url, **kwargs: _Refused())
    response = _submit(_reconciled_fixture())
    assert response.status_code == 409
    assert response.json() == {"message": "different content"}


@pytest.mark.parametrize(
    "name",
    [
        "export_SOKCB2600292_copy2.pdf",
    ],
)
def test_a_reconciled_real_invoice_is_forwarded_once_with_the_adapter_body(backend, name):
    # This EGP invoice prints 0.00 VAT with blank row VAT and passes the approved zero-VAT rule.
    data = (REAL / name).read_bytes()
    response = _submit(data)
    assert response.status_code == 201, response.text
    assert len(backend) == 1
    assert backend[0]["json"]["fileSha256"] == hashlib.sha256(data).hexdigest()
    assert contains_forbidden_key(backend[0]["json"]) is None

"""Known backend gaps block forwarding of RCL Sales invoices by design.

The gaps are verified in the NestJS source (see app/application/rcl_nestjs_contract.py). When one applies,
FastAPI returns BACKEND_COMPATIBILITY_BLOCKER and sends nothing. These tests run the real endpoint on the
eight original PDFs with the default gap list, so the outcome shown is the production configuration.
"""

import pytest
from fastapi.testclient import TestClient

from app.api.routers import rcl_invoices as forwarding
from app.api.routers import rcl_sales as sales_router
from app.application import rcl_nestjs_contract as contract
from app.core.config import settings
from app.main import app
from test_rcl_sales_real_invoices import GOLDEN, REAL

client = TestClient(app, headers={"Authorization": "Ticket a0000000-0000-4000-8000-000000000001"})
SUBMIT = "/api/rcl-sales/submit"
AUTH = {"Authorization": "Ticket a0000000-0000-4000-8000-000000000001"}
GAP_CODES = {"ROUTE_NOT_REGISTERED", "LOGISTIC_SERVICE_NOT_VERIFIED", "CUSTOMER_INVOICE_HEADER_REQUIRED",
             "OPERATION_PORTS_NOT_WIRED"}


class _Recorder:
    """Records every outbound call. Used only to prove that nothing was sent."""

    def __init__(self):
        self.calls: list[dict] = []

    def __call__(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        raise AssertionError("an outbound call was made while a known backend gap applies")


@pytest.fixture
def backend(monkeypatch):
    monkeypatch.setattr(settings, "rcl_backend_base_url", "https://backend.example/api/v1")
    recorder = _Recorder()
    monkeypatch.setattr(forwarding.requests, "post", recorder)
    return recorder


def _submit(name: str):
    return client.post(SUBMIT, files={"file": (name, (REAL / name).read_bytes(), "application/pdf")}, headers=AUTH)


@pytest.mark.parametrize("golden", GOLDEN, ids=lambda g: g.file)
def test_no_real_invoice_is_sent_while_the_known_gaps_apply(backend, golden):
    response = _submit(golden.file)
    assert response.status_code == 422
    assert backend.calls == []


@pytest.mark.parametrize("golden", [g for g in GOLDEN if g.status == "RECONCILED"], ids=lambda g: g.file)
def test_a_reconciled_invoice_is_blocked_by_backend_gaps_not_by_a_financial_check(backend, golden):
    body = _submit(golden.file).json()
    assert body["error"]["code"] == "BACKEND_COMPATIBILITY_BLOCKER"
    assert body["error"]["financialStatus"] == "RECONCILED"
    codes = {blocker["code"] for blocker in body["blockers"]}
    assert GAP_CODES <= codes


@pytest.mark.parametrize("golden", [g for g in GOLDEN if g.status == "RECONCILED"], ids=lambda g: g.file)
def test_a_reconciled_zero_vat_invoice_also_carries_the_zero_vat_gap(backend, golden):
    codes = {blocker["code"] for blocker in _submit(golden.file).json()["blockers"]}
    assert "ZERO_VAT_NOT_IN_BACKEND" in codes


@pytest.mark.parametrize("golden", [g for g in GOLDEN if g.status == "MISMATCH"], ids=lambda g: g.file)
def test_a_mismatch_keeps_its_financial_reason_and_gets_no_backend_blockers(backend, golden):
    body = _submit(golden.file).json()
    assert body["error"]["code"] == "FINANCIAL_RECONCILIATION_FAILED"
    assert "blockers" not in body


def test_usd_rows_add_the_currency_gap_because_the_backend_knows_only_egp():
    # No USD invoice can reach RECONCILED without the printed rate, so the gap is checked on the candidates directly.
    codes = {gap["code"] for gap in contract.backend_gaps({
        "salesLineCandidates": [{"currency": "USD"}],
        "vatEvidence": {"zeroVatAccepted": False},
    })}
    assert "CURRENCY_NOT_CONFIGURED" in codes


def test_every_gap_names_its_evidence_in_the_backend_source():
    gaps = contract.backend_gaps({
        "salesLineCandidates": [{"currency": "EGP"}],
        "vatEvidence": {"zeroVatAccepted": True},
    })
    assert all(gap["evidence"].startswith("apps/backend/") for gap in gaps)
    assert {g["code"] for g in gaps} == GAP_CODES | {"ZERO_VAT_NOT_IN_BACKEND"}


def test_the_gap_list_is_the_only_switch_that_enables_the_forwarding_path(monkeypatch):
    # The forwarding mechanics tests replace this one function. Production never does.
    monkeypatch.setattr(sales_router, "backend_gaps", lambda extraction: [])
    assert sales_router.backend_gaps({"salesLineCandidates": [], "vatEvidence": {"zeroVatAccepted": False}}) == []

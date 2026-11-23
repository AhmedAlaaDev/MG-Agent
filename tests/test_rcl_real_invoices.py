"""Regression tests on the eight real RCL import invoices (Export and Import folders).

Every invoice must stay extractable. None may pass the submission gate: four have printed VAT
totals that disagree with their rows (MISMATCH), and four have VAT cells that are blank, so VAT
cannot be verified (UNVERIFIABLE). The printed values are asserted exactly as printed.
"""

from dataclasses import dataclass, field
from decimal import Decimal as D
from typing import Optional

import pytest
from fastapi.testclient import TestClient

from app.main import app
from paths import PROJECT_ROOT

client = TestClient(app, headers={"Authorization": "Ticket a0000000-0000-4000-8000-000000000001"})
REAL = PROJECT_ROOT / "tests" / "test_fixtures" / "rcl" / "real"
ENDPOINT = "/extract/invoice/rcl-import/parse"
# The submit alias applies the canonical RCL Sales gates, so its status is the canonical status.
from test_rcl_sales_real_invoices import GOLDEN as CANONICAL_GOLDEN  # noqa: E402

CANONICAL_STATUS = {g.file: g.status for g in CANONICAL_GOLDEN}


@dataclass(frozen=True)
class RealInvoice:
    file: str
    invoice_number: str
    bl_number: str
    status: str
    charge_codes: tuple[str, ...]
    charge_egp: tuple[str, ...]
    # (check code, expected, printed, difference) for every FAILED check, in report order.
    mismatches: tuple[tuple[str, str, str, str], ...] = ()
    unverifiable_codes: tuple[str, ...] = field(default=())


REAL_INVOICES = [
    RealInvoice(
        "export_SOKCB26000292_copy1.pdf", "ISOKA2026006838", "SOKCB26000292", "UNVERIFIABLE",
        ("10790",), ("13346.14",), unverifiable_codes=("VAT_NOT_VERIFIABLE",),
    ),
    RealInvoice(
        "export_SOKCB26000292.pdf", "ISOKP2026000694", "SOKCB26000292", "UNVERIFIABLE",
        ("001F2",), ("3401.96",), unverifiable_codes=("VAT_NOT_VERIFIABLE",),
    ),
    RealInvoice(
        "export_SOKCB2600292_copy2.pdf", "ISOKA2026006839", "SOKCB26000292", "UNVERIFIABLE",
        ("30390",), ("350.00",), unverifiable_codes=("VAT_NOT_VERIFIABLE",),
    ),
    RealInvoice(
        "import_SHACB26002949.pdf", "ISOKA2026006151", "SHACB26002949", "MISMATCH",
        ("30190",), ("1184.13",),
        mismatches=(("TOTAL_VAT_MISMATCH", "145.42", "218.13", "72.71"),),
    ),
    RealInvoice(
        "import_SHACB26002949_copy1.pdf", "ISOKA2026006150", "SHACB26002949", "MISMATCH",
        ("30490", "40090"), ("399.00", "712.50"),
        mismatches=(("TOTAL_VAT_MISMATCH", "136.50", "204.75", "68.25"),),
    ),
    RealInvoice(
        "import_SHACB26002949_copy2.pdf", "ISOKP2026000687", "SHACB26002949", "UNVERIFIABLE",
        ("15400", "15400"), ("25967.70", "398604.20"), unverifiable_codes=("VAT_NOT_VERIFIABLE",),
    ),
    RealInvoice(
        "import_SHACB26002949_copy3.pdf", "ISOKA2026006149", "SHACB26002949", "MISMATCH",
        ("22890",), ("1470.60",),
        mismatches=(("TOTAL_VAT_MISMATCH", "180.60", "270.90", "90.30"),),
    ),
    RealInvoice(
        "import_SHACB26002949_copy4.pdf", "ISOKA2026006148", "SHACB26002949", "MISMATCH",
        ("10690",), ("32622.70",),
        mismatches=(
            ("TOTAL_VAT_MISMATCH", "4006.30", "6009.45", "2003.15"),
            ("TOTAL_PAYABLE_MISMATCH", "32622.70", "32622.71", "0.01"),
        ),
    ),
]


def _parse(name: str):
    return client.post(ENDPOINT, files={"file": (name, (REAL / name).read_bytes(), "application/pdf")})


@pytest.mark.parametrize("invoice", REAL_INVOICES, ids=lambda i: i.file)
def test_real_invoice_is_extracted_with_its_printed_values(invoice: RealInvoice):
    response = _parse(invoice.file)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["validation"]["ok"] is True
    assert data["invoice"]["number"] == invoice.invoice_number
    assert data["shipment"]["blNumber"] == invoice.bl_number
    assert tuple(c["chargeCode"] for c in data["charges"]) == invoice.charge_codes
    assert tuple(c["invoiceAmountEGP"] for c in data["charges"]) == invoice.charge_egp


@pytest.mark.parametrize("invoice", REAL_INVOICES, ids=lambda i: i.file)
def test_real_invoice_reconciliation_status_and_submission_eligibility(invoice: RealInvoice):
    data = _parse(invoice.file).json()["data"]
    reconciliation = data["financialReconciliation"]
    assert reconciliation["status"] == invoice.status
    assert reconciliation["financialReconciled"] is False
    assert data["submission"]["eligible"] is False
    expected_reason = {
        "MISMATCH": "FINANCIAL_RECONCILIATION_FAILED",
        "UNVERIFIABLE": "FINANCIAL_RECONCILIATION_UNVERIFIABLE",
    }[invoice.status]
    assert data["submission"]["reasonCodes"] == [expected_reason]


@pytest.mark.parametrize("invoice", REAL_INVOICES, ids=lambda i: i.file)
def test_real_invoice_mismatches_report_expected_actual_and_difference(invoice: RealInvoice):
    checks = _parse(invoice.file).json()["data"]["financialReconciliation"]["checks"]
    failed = [(c["code"], c["expected"], c["actual"], c["difference"]) for c in checks if c["status"] == "FAILED"]
    assert failed == list(invoice.mismatches)


@pytest.mark.parametrize("invoice", REAL_INVOICES, ids=lambda i: i.file)
def test_real_invoice_unverifiable_checks_name_the_missing_value(invoice: RealInvoice):
    checks = _parse(invoice.file).json()["data"]["financialReconciliation"]["checks"]
    unverifiable = tuple(c["code"] for c in checks if c["status"] == "UNVERIFIABLE")
    assert set(invoice.unverifiable_codes) <= set(unverifiable)
    if invoice.status == "UNVERIFIABLE":
        assert not any(c["status"] == "FAILED" for c in checks), "nothing may fail where a value is only missing"


def test_import_invoices_printed_vat_total_is_one_and_a_half_times_the_row_vat_sum():
    # Evidence only. The printed totals are NOT corrected. The payable equals net + row VAT, so the row VAT is
    # supported by the printed payable and the header VAT total is the outlier. The cause is not provable here.
    cases = {
        "import_SHACB26002949_copy1.pdf": ("136.50", "204.75"),
        "import_SHACB26002949_copy3.pdf": ("180.60", "270.90"),
        "import_SHACB26002949_copy4.pdf": ("4006.30", "6009.45"),
        "import_SHACB26002949.pdf": ("145.42", "218.13"),
    }
    for name, (row_vat, printed_vat) in cases.items():
        assert D(printed_vat) == D(row_vat) * D("1.5"), name


def test_copy1_payable_equals_net_plus_row_vat_so_the_row_vat_is_supported():
    data = _parse("import_SHACB26002949_copy1.pdf").json()["data"]
    assert data["totals"]["totalPayable"] == "1111.50"
    assert D("975.00") + D("136.50") == D(data["totals"]["totalPayable"])


def test_one_cent_payable_difference_on_copy4_is_kept_as_a_mismatch_not_rounded_away():
    # 628.14 x 51.9354 = 32622.702156 -> 32622.70 (half-up). The printed payable is 32622.71.
    data = _parse("import_SHACB26002949_copy4.pdf").json()["data"]
    assert data["totals"]["totalPayable"] == "32622.71"
    assert data["charges"][0]["invoiceAmountEGP"] == "32622.70"
    assert any(c["code"] == "TOTAL_PAYABLE_MISMATCH" for c in data["financialReconciliation"]["checks"])


@pytest.mark.parametrize("invoice", REAL_INVOICES, ids=lambda i: i.file)
def test_real_invoice_submission_is_refused_before_any_backend_call(invoice: RealInvoice, monkeypatch):
    from app.api.routers import rcl_invoices as rcl_router
    from app.core.config import settings

    monkeypatch.setattr(settings, "rcl_backend_base_url", "https://backend.example")
    monkeypatch.setattr(
        rcl_router.requests,
        "post",
        lambda url, **kwargs: pytest.fail("a blocked invoice must not reach the staging backend"),
    )
    response = client.post(
        "/extract/invoice/rcl-import/submit",
        files={"file": (invoice.file, (REAL / invoice.file).read_bytes(), "application/pdf")},
        headers={"Authorization": "Ticket a0000000-0000-4000-8000-000000000001"},
    )
    assert response.status_code == 422
    body = response.json()
    assert body["error"]["financialStatus"] == CANONICAL_STATUS[invoice.file]
    assert body["error"]["invoiceNumber"] == invoice.invoice_number
    assert body.get("issues") or body.get("blockers"), "the response must say what is wrong"


def test_one_cent_mismatch_is_reported_with_its_currency():
    checks = _parse("import_SHACB26002949_copy4.pdf").json()["data"]["financialReconciliation"]["checks"]
    [payable] = [c for c in checks if c["code"] == "TOTAL_PAYABLE_MISMATCH"]
    assert (payable["expected"], payable["actual"], payable["difference"]) == ("32622.70", "32622.71", "0.01")
    assert payable["currency"] == "EGP"

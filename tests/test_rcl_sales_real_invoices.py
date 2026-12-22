"""RCL Sales regression on the eight real FAR137 V1.2 invoices.

Golden values come from the printed text of each PDF (its text layer, read without the parser),
not from the implementation. Every charge row must produce exactly one Sales Line Candidate.
The printed Exch. Rate column and the EGP amounts derived from it are never golden values and are not checked by any test here.
"""

from dataclasses import dataclass
from typing import Optional

import pytest
from fastapi.testclient import TestClient

from app.main import app
from paths import PROJECT_ROOT

client = TestClient(app, headers={"Authorization": "Ticket a0000000-0000-4000-8000-000000000001"})
REAL = PROJECT_ROOT / "tests" / "test_fixtures" / "rcl" / "real"
EXTRACT = "/api/rcl-sales/extract"

MESCO = "MESCO-MARINE & ENGINEERING SERVICE COMPANY (MESCO)"
RCL = "RCL FEEDER PTE LTD"
TANTA = "TANTA FLAX TRADE FOR IMP & EXP"
ALLAM = "ALLAM FOR COTTON TRADE IMPORT AND EXPORT"


@dataclass(frozen=True)
class Line:
    row: int
    code: str
    description: str
    suffix: Optional[str]
    size: str
    quantity: str
    currency: str
    rate: str
    net: str
    vat_percentage: Optional[str]
    vat: Optional[str]
    gross: str


@dataclass(frozen=True)
class Golden:
    file: str
    invoice: str
    invoice_date: str
    print_date: str
    bl: str
    customer: str
    debtor: str
    payee: str
    lines: tuple[Line, ...]
    payable: str
    transaction: Optional[tuple[str, str]]
    printed_vat: str
    status: str
    failed_checks: tuple[str, ...] = ()


GOLDEN = [
    Golden(
        "export_SOKCB26000292.pdf", "ISOKP2026000694", "2026-10-17", "2026-10-18", "SOKCB26000292",
        TANTA, "TANFLT0001", RCL,
        (Line(1, "001F2", "OCEAN FREIGHT CYCY FCL40", None, "40 HC", "1", "USD", "65.00", "65.00", None, None, "65.00"),),
        "3401.96", ("USD", "65.00"), "0.00", "UNVERIFIABLE",
    ),
    Golden(
        "export_SOKCB26000292_copy1.pdf", "ISOKA2026006838", "2026-10-17", "2026-10-18", "SOKCB26000292",
        TANTA, "TANFLT0001", MESCO,
        (Line(1, "10790", "ORG TML HANDLING CYCY", "A", "40 HC", "1", "USD", "255.00", "255.00", None, None, "255.00"),),
        "13346.14", ("USD", "255.00"), "0.00", "UNVERIFIABLE",
    ),
    Golden(
        "export_SOKCB2600292_copy2.pdf", "ISOKA2026006839", "2026-10-17", "2026-10-18", "SOKCB26000292",
        TANTA, "TANFLT0001", MESCO,
        (Line(1, "30390", "LIFT ON CHARGE", "A", "40 HC", "1", "EGP", "350.00", "350.00", None, None, "350.00"),),
        "350.00", None, "0.00", "RECONCILED",
    ),
    Golden(
        "import_SHACB26002949.pdf", "ISOKA2026006151", "2026-10-08", "2026-10-07", "SHACB26002949",
        ALLAM, "ALLFOC0002", MESCO,
        (Line(1, "30190", "EQ MANAGEMENT RECOVERY", "A", "40 HC", "1", "USD", "20.00", "20.00", "14.00", "2.80", "22.80"),),
        "1184.13", ("USD", "22.80"), "218.13", "UNVERIFIABLE",
    ),
    Golden(
        "import_SHACB26002949_copy1.pdf", "ISOKA2026006150", "2026-10-08", "2026-10-07", "SHACB26002949",
        ALLAM, "ALLFOC0002", MESCO,
        (
            Line(1, "30490", "LIFT OFF CHARGE", "A", "40 HC", "1", "EGP", "350.00", "350.00", "14.00", "49.00", "399.00"),
            Line(2, "40090", "D/O FEE (PER B/L)", "A", "0 **", "1", "EGP", "625.00", "625.00", "14.00", "87.50", "712.50"),
        ),
        "1111.50", None, "204.75", "MISMATCH", ("total.vat",),
    ),
    Golden(
        "import_SHACB26002949_copy2.pdf", "ISOKP2026000687", "2026-10-08", "2026-10-07", "SHACB26002949",
        ALLAM, "ALLFOC0002", RCL,
        (
            Line(1, "15400", "ADDITIONAL OCEAN FREIGHT", None, "40 HC", "1", "USD", "500.00", "500.00", None, None, "500.00"),
            Line(2, "15400", "ADDITIONAL OCEAN FREIGHT", None, "40 HC", "1", "USD", "7675.00", "7675.00", None, None, "7675.00"),
        ),
        "424571.90", ("USD", "8175.00"), "0.00", "UNVERIFIABLE",
    ),
    Golden(
        "import_SHACB26002949_copy3.pdf", "ISOKA2026006149", "2026-10-08", "2026-10-07", "SHACB26002949",
        ALLAM, "ALLFOC0002", MESCO,
        (Line(1, "22890", "CONTAINER SERVICE CHRG", "A", "40 HC", "1", "EGP", "1290.00", "1290.00", "14.00", "180.60", "1470.60"),),
        "1470.60", None, "270.90", "MISMATCH", ("total.vat",),
    ),
    Golden(
        "import_SHACB26002949_copy4.pdf", "ISOKA2026006148", "2026-10-08", "2026-10-07", "SHACB26002949",
        ALLAM, "ALLFOC0002", MESCO,
        (Line(1, "10690", "DEST TML HANDLING CYCY", "A", "40 HC", "1", "USD", "551.00", "551.00", "14.00", "77.14", "628.14"),),
        "32622.71", ("USD", "628.14"), "6009.45", "UNVERIFIABLE",
    ),
]

EXPECTED_LINES_PER_INVOICE = {g.invoice: len(g.lines) for g in GOLDEN}


def _extract(name: str):
    return client.post(EXTRACT, files={"file": (name, (REAL / name).read_bytes(), "application/pdf")})


@pytest.mark.parametrize("golden", GOLDEN, ids=lambda g: g.file)
def test_invoice_identity_and_parties_match_the_printed_text(golden: Golden):
    response = _extract(golden.file)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["templateId"] == "RCL_FAR137_V1_2"
    assert data["documentType"] == "RCL_SALES_INVOICE"
    assert data["invoice"]["number"] == golden.invoice
    assert data["invoice"]["date"] == golden.invoice_date
    assert data["invoice"]["printDate"] == golden.print_date
    assert data["invoice"]["payee"] == golden.payee
    assert data["shipment"]["blNumber"] == golden.bl
    assert data["customer"]["name"] == golden.customer
    assert data["customer"]["debtorCode"] == golden.debtor


@pytest.mark.parametrize("golden", GOLDEN, ids=lambda g: g.file)
def test_every_physical_charge_row_is_one_sales_line_candidate_with_its_printed_values(golden: Golden):
    data = _extract(golden.file).json()["data"]
    candidates = data["salesLineCandidates"]
    assert len(candidates) == len(golden.lines) == EXPECTED_LINES_PER_INVOICE[golden.invoice]
    for candidate, line in zip(candidates, golden.lines):
        assert candidate["rowNumber"] == line.row
        assert candidate["sourceInvoiceNumber"] == golden.invoice
        assert candidate["blNumber"] == golden.bl
        assert candidate["chargeCode"] == line.code
        assert candidate["logisticsServiceDescription"] == line.description
        assert candidate["chargeSuffix"] == line.suffix
        assert candidate["sizeType"] == line.size
        assert candidate["quantity"] == line.quantity
        assert candidate["currency"] == line.currency
        assert candidate["unitPrice"] == line.rate
        assert candidate["netAmount"] == line.net
        assert candidate["vatPercentage"] == line.vat_percentage
        assert candidate["vatAmount"] == line.vat
        assert candidate["grossAmount"] == line.gross


@pytest.mark.parametrize("golden", GOLDEN, ids=lambda g: g.file)
def test_printed_totals_are_kept_as_printed(golden: Golden):
    totals = _extract(golden.file).json()["data"]["totals"]
    assert totals["payableCurrency"] == "EGP"
    assert totals["totalPayable"] == golden.payable
    assert totals["vatCurrency"] == "EGP"
    assert totals["printedVatTotal"] == golden.printed_vat
    if golden.transaction:
        assert (totals["transactionCurrency"], totals["transactionTotal"]) == golden.transaction
    else:
        assert totals["transactionCurrency"] is None


@pytest.mark.parametrize("golden", GOLDEN, ids=lambda g: g.file)
def test_exchange_free_reconciliation_status_and_eligibility(golden: Golden):
    data = _extract(golden.file).json()["data"]
    reconciliation = data["financialReconciliation"]
    assert reconciliation["status"] == golden.status
    # Eligibility follows the status alone. Zero VAT is accepted only through the approved invoice-level rule.
    assert data["submission"]["eligible"] is (golden.status == "RECONCILED")
    failed = tuple(c["checkId"] for c in reconciliation["checks"] if c["status"] == "FAILED")
    assert failed == golden.failed_checks


def test_the_known_cross_currency_vat_totals_are_not_compared_or_called_mismatches():
    # The printed VAT total is in EGP while the rows are in USD. The check must say NOT_COMPARABLE_CURRENCY.
    for name in ("import_SHACB26002949.pdf", "import_SHACB26002949_copy4.pdf"):
        checks = _extract(name).json()["data"]["financialReconciliation"]["checks"]
        vat = next(c for c in checks if c["checkId"] == "total.vat")
        assert vat["status"] == "NOT_COMPARABLE_CURRENCY", name
        assert vat["expected"] is None and vat["difference"] is None, name


def test_usd_rows_are_not_compared_with_the_egp_payable_because_the_printed_rate_is_not_used():
    # The payable is in EGP and the rows are in USD. Only the printed rate could bridge them, so none is used:
    # the check is NOT_COMPARABLE_CURRENCY, with no expected or actual amount and no EGP value derived.
    checks = _extract("import_SHACB26002949_copy4.pdf").json()["data"]["financialReconciliation"]["checks"]
    payable = next(c for c in checks if c["checkId"] == "total.payable")
    assert payable["status"] == "NOT_COMPARABLE_CURRENCY"
    assert payable["expected"] is None and payable["actual"] is None and payable["difference"] is None
    assert payable["currency"] == "EGP"


def test_the_eight_invoices_produce_exactly_ten_sales_line_candidates():
    counts = [len(_extract(g.file).json()["data"]["salesLineCandidates"]) for g in GOLDEN]
    assert len(GOLDEN) == 8
    assert sum(counts) == 10
    assert sorted(counts) == [1, 1, 1, 1, 1, 1, 2, 2]


def test_import_and_export_invoices_share_one_extraction_path_without_direction_guessing():
    for golden in GOLDEN:
        shipment = _extract(golden.file).json()["data"]["shipment"]
        assert shipment["direction"] is None, golden.file
        assert shipment["operationLink"] == {"status": "PENDING_BACKEND_MATCH"}, golden.file

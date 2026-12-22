"""RCL Costs: DP World Sokhna cost invoices. Golden values from the supplied PDFs, template and negative cases,
arithmetic rules, duplicate detection, the endpoint, authentication and zero financial writes.

The real PDFs are customer documents. They live in tests/test_fixtures/rcl_costs, which .gitignore excludes, so the
golden tests run only where those files are present, and they are skipped otherwise.
"""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path

import fitz
import pytest
import requests
from fastapi.testclient import TestClient

from app.api.routers import rcl_costs as costs_router
from app.core.config import settings
from app.domain.rules import rcl_cost_financials as financials
from app.infrastructure.pdf.parsers.dp_world_cost_parser import (
    CostParseError,
    Word,
    parse_dp_world_pdf,
    parse_invoice_page,
)
from app.main import app
from paths import PROJECT_ROOT

REAL = PROJECT_ROOT / "tests" / "test_fixtures" / "rcl_costs"
FIVE_PAGE = REAL / "invoice_LOPC0002_REGU(1).pdf"
STANDALONE = {n: REAL / f"invoice_LOPC0002_REGU({n}).pdf" for n in (2, 3, 4, 5)}
SIXTH = REAL / "invoices_LOPC0002_REGU.pdf"
FIVE_FILES = [FIVE_PAGE] + [STANDALONE[n] for n in (2, 3, 4, 5)]
needs_real = pytest.mark.skipif(not FIVE_PAGE.exists(), reason="supplied DP World PDFs are not in tests/test_fixtures/rcl_costs")
AUTH = {"Authorization": "Ticket a0000000-0000-4000-8000-000000000001"}
client = TestClient(app, headers=AUTH)

# Independently transcribed golden values (the spec's table, checked against the printed text).
GOLDEN = {
    "I3356414": {
        "currency": "USD", "rows": 9, "total": "102509.20", "subtotal": None, "vat": None,
        "descriptions": ["DISC/LOAD TSHIP F 20'", "DISC/LOAD TSHIP F 40'", "LOAD EXP F 20'",
                         "HANDLING EXPORT FULL TRUCK UNLOAD 20'", "LOAD EXP E 40'",
                         "DISC / LOAD HATCH COVER PER HATCH", "DISC IMP F 20'", "DISC IMP F 40'", "DISC/LOAD GEAR BOX"],
        "rates": ["140.0000", "210.0000", "86.5000", "25.0000", "165.0000", "220.0000", "190.6000", "289.0000", "220.0000"],
        "quantities": ["13.00", "6.00", "38.00", "38.00", "188.00", "28.00", "17.00", "188.00", "2.00"],
        "amounts": ["1,820.00", "1,260.00", "3,287.00", "950.00", "31,020.00", "6,160.00", "3,240.20", "54,332.00", "440.00"],
    },
    "I3356460": {
        "currency": "EGP", "rows": 1, "total": "38139.32", "subtotal": "33455.54", "vat": "4683.78",
        "descriptions": ["CARGO TONNAGE FEES"], "rates": ["9.1923"], "quantities": ["3,639.52"],
        "amounts": ["33,455.54"],
    },
    "I3356439": {
        "currency": "USD", "rows": 1, "total": "2882.00", "subtotal": None, "vat": None,
        "descriptions": ["Security Fees For Containers"], "rates": ["11.0000"], "quantities": ["262.00"],
        "amounts": ["2,882.00"],
    },
    "I3356423": {
        "currency": "USD", "rows": 1, "total": "96.00", "subtotal": None, "vat": None,
        "descriptions": ["GROUND RENT EXP F 20' BY DAYS (1 - 3 DAYS)"], "rates": ["12.0000"], "quantities": ["8.00"],
        "amounts": ["96.00"],
    },
    "I3356470": {
        "currency": "USD", "rows": 2, "total": "114.17", "subtotal": None, "vat": None,
        "descriptions": ["TRANSSHIPMENT HANDLING FEES FOR 40' CONT", "TRANSSHIPMENT HANDLING FEES FOR 20' CONT"],
        "rates": ["9.1334", "4.5668"], "quantities": ["6.00", "13.00"], "amounts": ["54.80", "59.37"],
    },
}


def _invoices_by_number(path: Path) -> dict[str, object]:
    return {invoice.invoiceNumber: invoice for invoice in parse_dp_world_pdf(path.read_bytes())}


def _dec(printed: str | None) -> Decimal | None:
    """A printed amount as a decimal. The printed text keeps its thousands separators."""
    return None if printed is None else Decimal(printed.replace(",", ""))


def _post(files: list, headers=None):
    return client.post(
        "/api/rcl-costs/extract",
        files=[("file", (path.name, path.read_bytes(), "application/pdf")) for path in files],
        headers=headers if headers is not None else AUTH,
    )


def test_a_batch_over_the_total_byte_limit_is_refused_for_the_whole_request(monkeypatch):
    monkeypatch.setattr(settings, "rcl_batch_max_total_bytes", 5)
    response = client.post(
        "/api/rcl-costs/extract",
        files=[("file", ("x.pdf", b"%PDF-1.4 x", "application/pdf"))] * 2,
        headers=AUTH,
    )
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "BATCH_TOO_LARGE"


# --- financial rules (pure) ---------------------------------------------------------------------------------------


def test_a_row_matches_when_rate_times_quantity_rounds_to_the_printed_amount():
    check = financials.row_check(1, Decimal("190.6000"), Decimal("17.00"), Decimal("3240.20"))
    assert check["status"] == "PASSED"


def test_a_difference_of_two_cents_is_a_mismatch_with_its_exact_size_and_the_printed_value_is_kept():
    check = financials.row_check(1, Decimal("9.1923"), Decimal("3639.52"), Decimal("33455.54"))
    assert check["status"] == "MISMATCH"
    assert check["expected"] == "33,455.56"
    assert check["printed"] == "33,455.54"
    assert check["difference"] == "-0.02"


def test_there_is_no_tolerance_a_single_cent_is_a_mismatch():
    check = financials.row_check(1, Decimal("1.0000"), Decimal("1.00"), Decimal("1.01"))
    assert check["status"] == "MISMATCH"


def test_rounding_is_half_up_to_cents():
    check = financials.row_check(1, Decimal("0.1"), Decimal("0.05"), Decimal("0.01"))  # 0.005 -> 0.01
    assert check["status"] == "PASSED"


def test_no_printed_vat_is_unverifiable_and_is_not_assumed_to_be_zero():
    result = financials.reconcile(
        [Decimal("10.00")], [financials.row_check(1, Decimal("5"), Decimal("2"), Decimal("10.00"))],
        header_currency="EGP", table_currency="EGP", subtotal=Decimal("10.00"), vat=None, total=Decimal("10.00"),
    )
    vat = next(check for check in result["checks"] if check["code"] == "VAT_PRINTED")
    assert vat["status"] == "UNVERIFIABLE"
    assert result["status"] == "UNVERIFIABLE"


def test_a_mismatch_on_one_check_makes_the_invoice_mismatch_while_the_totals_can_still_pass():
    result = financials.reconcile(
        [Decimal("33455.54")],
        [financials.row_check(1, Decimal("9.1923"), Decimal("3639.52"), Decimal("33455.54"))],
        header_currency="EGP", table_currency="EGP", subtotal=Decimal("33455.54"), vat=Decimal("4683.78"),
        total=Decimal("38139.32"),
    )
    statuses = {check["code"]: check["status"] for check in result["checks"]}
    assert statuses["ROW_1_RATE_X_QUANTITY"] == "MISMATCH"
    assert statuses["CHARGES_VS_SUBTOTAL"] == "PASSED"
    assert statuses["SUBTOTAL_PLUS_VAT_VS_TOTAL"] == "PASSED"
    assert result["status"] == "MISMATCH"


# --- template and negative cases, from the real word positions -----------------------------------------------------


def _real_words(path: Path, page_index: int = 0) -> tuple[list[Word], str]:
    document = fitz.open(path)
    page = document[page_index]
    words = [Word(x0=w[0], y0=w[1], text=w[4]) for w in page.get_text("words")]
    text = page.get_text("text")
    document.close()
    return words, text


@needs_real
def test_a_page_without_the_sales_invoice_heading_is_refused():
    words, text = _real_words(STANDALONE[2])
    words = [w for w in words if w.text not in {"SALES", "INVOICE"}]
    with pytest.raises(CostParseError) as refused:
        parse_invoice_page(words, 1, text.replace("SALES - INVOICE", ""))
    assert refused.value.code == "UNSUPPORTED_TEMPLATE"


@needs_real
def test_a_page_without_dp_world_evidence_is_refused():
    words, text = _real_words(STANDALONE[2])
    with pytest.raises(CostParseError) as refused:
        parse_invoice_page(words, 1, text.replace("DP World", "Other"))
    assert refused.value.code == "UNSUPPORTED_TEMPLATE"


@needs_real
def test_a_table_without_the_currency_heading_is_refused():
    words, text = _real_words(STANDALONE[2])
    words = [w for w in words if w.text not in {"(USD)", "(EGP)"}]
    with pytest.raises(CostParseError) as refused:
        parse_invoice_page(words, 1, text)
    assert refused.value.code == "UNSUPPORTED_TEMPLATE"


@needs_real
def test_a_row_without_exactly_three_printed_numbers_is_refused_not_guessed():
    words, text = _real_words(STANDALONE[3])  # invoice I3356439, quantity 262.00
    words = [w for w in words if not (w.text == "262.00")]  # the quantity of the only row disappears
    with pytest.raises(CostParseError) as refused:
        parse_invoice_page(words, 1, text)
    assert refused.value.code == "INVALID_CHARGE_ROW"


@needs_real
def test_an_invoice_without_an_invoice_number_is_refused():
    words, text = _real_words(STANDALONE[3])  # invoice I3356439
    words = [w for w in words if w.text != "I3356439"]
    with pytest.raises(CostParseError) as refused:
        parse_invoice_page(words, 1, text)
    assert refused.value.code == "MISSING_INVOICE_NUMBER"


def test_a_file_that_is_not_a_pdf_is_refused_as_invalid():
    with pytest.raises(CostParseError) as refused:
        parse_dp_world_pdf(b"not a pdf at all")
    assert refused.value.code == "INVALID_PDF"


def test_an_empty_file_is_refused():
    with pytest.raises(CostParseError) as refused:
        parse_dp_world_pdf(b"")
    assert refused.value.code == "EMPTY_FILE"


def test_an_encrypted_pdf_is_refused():
    document = fitz.open()
    document.new_page()
    protected = document.tobytes(encryption=fitz.PDF_ENCRYPT_AES_256, owner_pw="owner", user_pw="user")
    with pytest.raises(CostParseError) as refused:
        parse_dp_world_pdf(protected)
    assert refused.value.code == "ENCRYPTED_PDF"


# --- golden documents -------------------------------------------------------------------------------------------


@needs_real
@pytest.mark.parametrize("number", sorted(GOLDEN))
def test_every_supplied_invoice_matches_the_golden_values(number):
    invoices = _invoices_by_number(FIVE_PAGE)
    invoice = invoices[number]
    golden = GOLDEN[number]
    assert invoice.currency == golden["currency"]
    assert invoice.tableCurrency == golden["currency"]
    assert [row.rawDescription for row in invoice.rows] == golden["descriptions"]
    assert [row.rawRate for row in invoice.rows] == golden["rates"]
    assert [row.rawQuantity for row in invoice.rows] == golden["quantities"]
    assert [row.rawAmount for row in invoice.rows] == golden["amounts"]
    assert _dec(invoice.rawTotal) == Decimal(golden["total"])
    assert _dec(invoice.rawSubtotal) == (None if golden["subtotal"] is None else Decimal(golden["subtotal"]))
    assert _dec(invoice.rawVat) == (None if golden["vat"] is None else Decimal(golden["vat"]))


@needs_real
def test_the_five_page_file_yields_exactly_five_invoices_in_page_order():
    invoices = parse_dp_world_pdf(FIVE_PAGE.read_bytes())
    assert [invoice.invoiceNumber for invoice in invoices] == ["I3356414", "I3356460", "I3356439", "I3356423", "I3356470"]
    assert [invoice.physicalPage for invoice in invoices] == [1, 2, 3, 4, 5]
    assert [invoice.printedPage for invoice in invoices] == [1, 2, 3, 4, 5]
    assert [invoice.printedPageCount for invoice in invoices] == [5, 5, 5, 5, 5]


@needs_real
def test_a_standalone_copy_of_a_page_prints_its_own_page_number_of_the_larger_document():
    invoice = parse_dp_world_pdf(STANDALONE[3].read_bytes())[0]
    assert invoice.invoiceNumber == "I3356439"
    assert invoice.physicalPage == 1
    assert invoice.printedPage == 3
    assert invoice.printedPageCount == 5


@needs_real
def test_the_billed_party_keeps_its_trailing_digit_on_invoice_i3356460():
    invoices = _invoices_by_number(FIVE_PAGE)
    assert invoices["I3356460"].fields["billedPartyRaw"] == "MESCO AS AGENT FOR RCL FEEDER1"
    assert invoices["I3356414"].fields["billedPartyRaw"] == "MESCO AS AGENT FOR RCL FEEDER"


@needs_real
def test_the_egp_invoice_keeps_the_printed_amount_and_the_source_rate_and_quantity_exactly():
    invoice = _invoices_by_number(FIVE_PAGE)["I3356460"]
    row = invoice.rows[0]
    assert (row.rawRate, row.rawQuantity, row.rawAmount) == ("9.1923", "3,639.52", "33,455.54")
    assert invoice.rawTotal == "38,139.32"


# --- endpoint: real PDFs -----------------------------------------------------------------------------------------


@needs_real
def test_the_five_files_give_the_required_source_and_unique_counts():
    body = _post(FIVE_FILES).json()
    summary = body["summary"]
    assert summary["filesReceived"] == 5
    assert summary["invoiceOccurrences"] == 9
    assert summary["uniqueInvoices"] == 5
    assert summary["costLineOccurrences"] == 19
    assert summary["uniqueCostLineCandidates"] == 14
    assert summary["duplicateInvoiceOccurrences"] == 4
    assert summary["conflictingInvoices"] == 0
    assert body["success"] is True


@needs_real
def test_the_endpoint_returns_every_golden_invoice_with_its_charge_rows_and_reconciliation():
    body = _post(FIVE_FILES).json()
    seen = {}
    for item in body["files"]:
        for invoice in item["invoices"]:
            seen.setdefault(invoice["invoice"]["number"], invoice)
    assert set(seen) == set(GOLDEN)
    for number, golden in GOLDEN.items():
        invoice = seen[number]
        assert invoice["invoice"]["currency"] == golden["currency"]
        assert _dec(invoice["invoice"]["total"]) == Decimal(golden["total"])
        assert [c["sourceRowNumber"] for c in invoice["costLineCandidates"]] == list(range(1, golden["rows"] + 1))
        assert [c["rawDescription"] for c in invoice["costLineCandidates"]] == golden["descriptions"]
        assert [c["printedAmount"] for c in invoice["costLineCandidates"]] == golden["amounts"]


@needs_real
def test_the_egp_discrepancy_is_reported_and_not_corrected_through_the_endpoint():
    body = _post([FIVE_PAGE]).json()
    invoice = next(i for item in body["files"] for i in item["invoices"] if i["invoice"]["number"] == "I3356460")
    assert invoice["invoice"]["total"] == "38,139.32"
    assert invoice["financialReconciliation"]["status"] == "MISMATCH"
    row = next(c for c in invoice["financialReconciliation"]["checks"] if c["code"] == "ROW_1_RATE_X_QUANTITY")
    assert (row["status"], row["expected"], row["printed"], row["difference"]) == ("MISMATCH", "33,455.56", "33,455.54", "-0.02")
    assert invoice["costLineCandidates"][0]["printedAmount"] == "33,455.54"
    totals = {c["code"]: c["status"] for c in invoice["financialReconciliation"]["checks"]}
    assert totals["SUBTOTAL_PLUS_VAT_VS_TOTAL"] == "PASSED"


@needs_real
def test_the_standalone_copies_are_recognised_as_duplicates_of_the_five_page_file():
    body = _post(FIVE_FILES).json()
    occurrences = [i for item in body["files"] for i in item["invoices"]]
    for invoice in occurrences:
        status = invoice["duplicate"]["status"]
        if invoice["ref"].startswith("0."):
            assert status == "UNIQUE"
        else:
            assert status == "DUPLICATE_OCCURRENCE"


@needs_real
def test_the_same_invoice_from_a_page_and_from_a_standalone_file_has_the_same_source_keys():
    body = _post([FIVE_PAGE, STANDALONE[2]]).json()
    keys = [[c["sourceKey"] for c in i["costLineCandidates"]] for item in body["files"] for i in item["invoices"]
            if i["invoice"]["number"] == "I3356460"]
    assert len(keys) == 2 and keys[0] == keys[1]


@needs_real
def test_the_sixth_file_is_classified_against_the_primary_reference_by_content():
    body = _post([FIVE_PAGE, SIXTH]).json()
    summary = body["summary"]
    # The sixth file has five invoices. Its content is compared with the primary file, not its hash.
    assert summary["invoiceOccurrences"] == 10
    assert summary["uniqueInvoices"] == 5
    assert summary["conflictingInvoices"] == 0
    assert summary["duplicateInvoiceOccurrences"] == 5
    assert summary["uniqueCostLineCandidates"] == 14


@needs_real
def test_a_bad_file_in_a_batch_does_not_stop_the_valid_ones():
    junk = client.post("/api/rcl-costs/extract", files=[
        ("file", ("ok.pdf", FIVE_PAGE.read_bytes(), "application/pdf")),
        ("file", ("notes.pdf", b"this is not a pdf", "application/pdf")),
        ("file", ("again.pdf", STANDALONE[4].read_bytes(), "application/pdf")),
    ], headers=AUTH).json()
    assert [item["success"] for item in junk["files"]] == [True, False, True]
    assert junk["files"][1]["error"]["code"] == "NOT_A_PDF"
    assert junk["summary"]["filesSucceeded"] == 2
    assert junk["summary"]["filesFailed"] == 1
    assert junk["success"] is False


@needs_real
def test_a_repeated_upload_of_the_same_file_is_a_duplicate_not_a_new_invoice():
    body = _post([STANDALONE[4], STANDALONE[4]]).json()
    assert body["summary"]["uniqueInvoices"] == 1
    assert body["summary"]["duplicateInvoiceOccurrences"] == 1
    assert [i["duplicate"]["status"] for item in body["files"] for i in item["invoices"]] == ["UNIQUE", "DUPLICATE_OCCURRENCE"]


def test_the_same_invoice_number_with_changed_content_is_a_conflict_with_the_differing_fields(monkeypatch):
    from app.application import rcl_costs

    first = next(iter(parse_dp_world_pdf(STANDALONE[4].read_bytes()))) if STANDALONE[4].exists() else None
    if first is None:
        pytest.skip("supplied DP World PDFs are not in tests/test_fixtures/rcl_costs")
    changed = type(first).__new__(type(first))
    changed.__dict__.update(first.__dict__)
    changed.rawTotal = "115.17"
    occurrences = [
        {"ref": "0.0", "identity": rcl_costs.identity_key(first), "fingerprint": rcl_costs.fingerprint(rcl_costs.invoice_content(first)),
         "content": rcl_costs.invoice_content(first), "candidates": [], "duplicate": {}},
        {"ref": "1.0", "identity": rcl_costs.identity_key(changed), "fingerprint": rcl_costs.fingerprint(rcl_costs.invoice_content(changed)),
         "content": rcl_costs.invoice_content(changed), "candidates": [], "duplicate": {}},
    ]
    rcl_costs.classify_occurrences(occurrences)
    assert [o["duplicate"]["status"] for o in occurrences] == ["CONFLICT", "CONFLICT"]
    fields = {d["field"] for d in occurrences[1]["duplicate"]["differences"]}
    assert "total" in fields


# --- authentication, authorisation and zero financial writes -------------------------------------------------------


@pytest.mark.parametrize("headers", [{"Authorization": ""}, {"Authorization": "Ticket abc"}, {"Authorization": "Bearer forged"}])
def test_anonymous_and_unverified_callers_are_refused_before_any_pdf_is_parsed(monkeypatch, headers):
    reached = []

    async def should_not_run(data):
        reached.append(True)
        return {"ok": False, "code": "SHOULD_NOT_RUN", "message": ""}

    monkeypatch.setattr(costs_router, "extract_cost_in_pool", should_not_run)
    response = client.post("/api/rcl-costs/extract", files=[("file", ("x.pdf", b"%PDF-1.4 x", "application/pdf"))],
                           headers=headers)
    assert response.status_code == 401
    assert reached == []


def test_a_user_id_header_is_not_an_identity_for_costs_either():
    response = client.post("/api/rcl-costs/extract", files=[("file", ("x.pdf", b"%PDF-1.4 x", "application/pdf"))],
                           headers={"Authorization": "", "X-MG-User-Id": "7f3c2a10-1b2c-4d5e-8f90-a1b2c3d4e5f6"})
    assert response.status_code == 401


def test_extraction_makes_no_outbound_write_request(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("RCL Costs extraction must not write to any system")

    for name in ("post", "put", "patch", "delete"):
        monkeypatch.setattr(requests, name, refuse)
    if FIVE_PAGE.exists():
        assert _post([FIVE_PAGE]).status_code == 200


@needs_real
def test_simultaneous_authenticated_users_each_get_their_own_results():
    tickets = [f"Ticket a0000000-0000-4000-8000-{n:012x}" for n in range(4)]

    def send(ticket):
        response = _post(FIVE_FILES, headers={"Authorization": ticket})
        return response.status_code, response.json()["summary"]

    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(send, tickets))
    assert all(status == 200 for status, _ in outcomes)
    assert all(summary["uniqueCostLineCandidates"] == 14 for _, summary in outcomes)

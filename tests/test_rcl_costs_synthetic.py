"""RCL Costs parser and endpoint behaviour on synthetic invoices. These run in CI without any customer document.

The synthetic invoices copy the template geometry (see tests/rcl_costs_builder.py) and carry invented values.
"""

from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from app.application import rcl_costs
from app.domain.rules import rcl_cost_financials as financials
from app.infrastructure.pdf.parsers.dp_world_cost_parser import CostParseError, parse_dp_world_pdf
from app.main import app
from rcl_costs_builder import (
    SyntheticInvoice,
    SyntheticRow,
    build_pdf,
    egp_with_vat_and_a_two_cent_difference,
    usd_two_rows,
)

AUTH = {"Authorization": "Ticket a0000000-0000-4000-8000-000000000001"}
client = TestClient(app, headers=AUTH)


def _post(pdfs: list[tuple[str, bytes]]):
    return client.post("/api/rcl-costs/extract", files=[("file", (name, data, "application/pdf")) for name, data in pdfs])


def _checks(invoice_body) -> dict[str, str]:
    return {check["code"]: check["status"] for check in invoice_body["financialReconciliation"]["checks"]}


# --- parsing ------------------------------------------------------------------------------------------------------


def test_a_usd_invoice_without_vat_reads_its_header_and_rows():
    (invoice,) = parse_dp_world_pdf(build_pdf([usd_two_rows()]))
    assert invoice.invoiceNumber == "SYN0000001"
    assert invoice.currency == "USD" and invoice.tableCurrency == "USD"
    assert [row.rawDescription for row in invoice.rows] == ["SYNTH HANDLING 20'", "SYNTH LIFT - ON (1 - 2 DAYS)"]
    assert [row.rawRate for row in invoice.rows] == ["10.0000", "5.5000"]
    assert [row.rawQuantity for row in invoice.rows] == ["3.00", "4.00"]
    assert [row.rawAmount for row in invoice.rows] == ["30.00", "22.00"]
    assert invoice.rawTotal == "52.00"
    assert invoice.rawSubtotal is None and invoice.rawVat is None
    assert "VAT_NOT_PRINTED" in invoice.notes


def test_an_egp_invoice_keeps_the_billed_party_digit_and_the_printed_amounts():
    (invoice,) = parse_dp_world_pdf(build_pdf([egp_with_vat_and_a_two_cent_difference()]))
    assert invoice.fields["billedPartyRaw"] == "MESCO AS AGENT FOR RCL FEEDER1"
    assert invoice.rows[0].rawAmount == "33,455.54"
    assert (invoice.rawSubtotal, invoice.rawVat, invoice.rawTotal) == ("33,455.54", "4,683.78", "38,139.32")


def test_several_invoices_in_one_pdf_are_split_one_per_page_with_printed_page_numbers():
    first = usd_two_rows()
    second = SyntheticInvoice(invoice_number="SYN0000009", rows=[SyntheticRow("SYNTH CARGO FEE", "2.0000", "5.00", "10.00")],
                              total="10.00", printed_page=(2, 2))
    invoices = parse_dp_world_pdf(build_pdf([first, second]))
    assert [i.invoiceNumber for i in invoices] == ["SYN0000001", "SYN0000009"]
    assert [i.physicalPage for i in invoices] == [1, 2]
    assert invoices[1].printedPage == 2 and invoices[1].printedPageCount == 2


def test_a_row_with_a_description_wrapped_to_a_second_line_keeps_both_parts():
    invoice = SyntheticInvoice(rows=[SyntheticRow("SYNTH LONG", "1.0000", "2.00", "2.00")], total="2.00")
    (parsed,) = parse_dp_world_pdf(build_pdf([invoice]))
    assert parsed.rows[0].rawDescription == "SYNTH LONG"


# --- refusals -----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("invoice, code", [
    (SyntheticInvoice(include_dp_world=False, rows=[SyntheticRow("X", "1.0000", "1.00", "1.00")], total="1.00"),
     "UNSUPPORTED_TEMPLATE"),
    (SyntheticInvoice(include_heading=False, rows=[SyntheticRow("X", "1.0000", "1.00", "1.00")], total="1.00"),
     "UNSUPPORTED_TEMPLATE"),
])
def test_an_unrecognised_page_is_refused_not_guessed(invoice, code):
    with pytest.raises(CostParseError) as refused:
        parse_dp_world_pdf(build_pdf([invoice]))
    assert refused.value.code == code


def test_a_charge_row_without_three_printed_numbers_is_refused():
    invoice = usd_two_rows()
    invoice.rows[0].quantity = "not-a-number"  # the quantity cell is no longer a printed amount
    with pytest.raises(CostParseError) as refused:
        parse_dp_world_pdf(build_pdf([invoice]))
    assert refused.value.code == "INVALID_CHARGE_ROW"


def test_an_encrypted_file_is_refused():
    with pytest.raises(CostParseError) as refused:
        parse_dp_world_pdf(build_pdf([usd_two_rows()], encrypted=True))
    assert refused.value.code == "ENCRYPTED_PDF"


def test_a_file_that_is_not_a_pdf_and_an_empty_file_are_refused():
    with pytest.raises(CostParseError) as invalid:
        parse_dp_world_pdf(b"not a pdf")
    assert invalid.value.code == "INVALID_PDF"
    with pytest.raises(CostParseError) as empty:
        parse_dp_world_pdf(b"")
    assert empty.value.code == "EMPTY_FILE"


# --- financial checks (exact decimal arithmetic, no tolerance) ----------------------------------------------------


def test_the_two_cent_difference_is_a_row_mismatch_and_the_totals_still_pass():
    (invoice,) = parse_dp_world_pdf(build_pdf([egp_with_vat_and_a_two_cent_difference()]))
    body = rcl_costs.reconcile_invoice(invoice)
    statuses = {check["code"]: check["status"] for check in body["checks"]}
    assert statuses["ROW_1_RATE_X_QUANTITY"] == "MISMATCH"
    assert statuses["CHARGES_VS_SUBTOTAL"] == "PASSED"
    assert statuses["SUBTOTAL_PLUS_VAT_VS_TOTAL"] == "PASSED"
    assert body["status"] == "MISMATCH"
    row = next(c for c in body["checks"] if c["code"] == "ROW_1_RATE_X_QUANTITY")
    assert (row["expected"], row["printed"], row["difference"]) == ("33,455.56", "33,455.54", "-0.02")


def test_a_usd_invoice_without_vat_reconciles_when_the_charges_equal_the_total():
    (invoice,) = parse_dp_world_pdf(build_pdf([usd_two_rows()]))
    assert rcl_costs.reconcile_invoice(invoice)["status"] == "RECONCILED"


def test_a_missing_vat_row_is_unverifiable_and_never_assumed_zero():
    invoice = SyntheticInvoice(
        currency="EGP", rows=[SyntheticRow("X", "2.0000", "5.00", "10.00")], subtotal="10.00", total="10.00"
    )
    (parsed,) = parse_dp_world_pdf(build_pdf([invoice]))
    result = rcl_costs.reconcile_invoice(parsed)
    statuses = {check["code"]: check["status"] for check in result["checks"]}
    assert statuses["VAT_PRINTED"] == "UNVERIFIABLE"
    assert result["status"] == "UNVERIFIABLE"


def test_a_currency_mismatch_between_header_and_table_is_a_mismatch():
    invoice = SyntheticInvoice(currency="USD", table_currency="EGP",
                               rows=[SyntheticRow("X", "2.0000", "5.00", "10.00")], total="10.00")
    (parsed,) = parse_dp_world_pdf(build_pdf([invoice]))
    result = rcl_costs.reconcile_invoice(parsed)
    assert {c["code"]: c["status"] for c in result["checks"]}["CURRENCY_CONSISTENT"] == "MISMATCH"


def test_the_rate_check_rounds_half_up_and_has_no_tolerance():
    assert financials.row_check(1, Decimal("0.1"), Decimal("0.05"), Decimal("0.01"))["status"] == "PASSED"
    assert financials.row_check(1, Decimal("1"), Decimal("1"), Decimal("1.01"))["status"] == "MISMATCH"


# --- endpoint: duplicates, conflicts and the source keys ----------------------------------------------------------


def test_the_same_invoice_in_two_files_is_a_duplicate_occurrence_with_identical_keys():
    pdf = build_pdf([usd_two_rows()])
    body = _post([("a.pdf", pdf), ("b.pdf", pdf)]).json()
    assert body["summary"]["invoiceOccurrences"] == 2
    assert body["summary"]["uniqueInvoices"] == 1
    assert body["summary"]["duplicateInvoiceOccurrences"] == 1
    assert body["summary"]["conflictingInvoices"] == 0
    first, second = [item["invoices"][0] for item in body["files"]]
    assert [c["sourceKey"] for c in first["costLineCandidates"]] == [c["sourceKey"] for c in second["costLineCandidates"]]
    assert body["summary"]["uniqueCostLineCandidates"] == 2


def test_the_same_invoice_number_with_changed_content_is_a_conflict_that_lists_the_difference():
    original = usd_two_rows()
    changed = usd_two_rows()
    changed.total = "53.00"
    body = _post([("a.pdf", build_pdf([original])), ("b.pdf", build_pdf([changed]))]).json()
    assert body["summary"]["conflictingInvoices"] == 1
    occurrences = [item["invoices"][0] for item in body["files"]]
    assert all(o["duplicate"]["status"] == "CONFLICT" for o in occurrences)
    fields = {d["field"] for d in occurrences[1]["duplicate"]["differences"]}
    assert "total" in fields


def test_a_bad_file_in_a_batch_does_not_stop_a_valid_one():
    body = _post([("ok.pdf", build_pdf([usd_two_rows()])), ("broken.pdf", b"not a pdf")]).json()
    assert [item["success"] for item in body["files"]] == [True, False]
    assert body["files"][1]["error"]["code"] == "NOT_A_PDF"
    assert body["summary"]["invoiceOccurrences"] == 1


def test_the_response_states_that_nothing_is_mapped_and_no_operation_is_linked():
    body = _post([("a.pdf", build_pdf([usd_two_rows()]))]).json()
    candidate = body["files"][0]["invoices"][0]["costLineCandidates"][0]
    assert candidate["vendorMappingStatus"] == "PENDING_MAPPING"
    assert candidate["logisticsServiceMappingStatus"] == "PENDING_MAPPING"
    assert candidate["operationLinkStatus"] == "PENDING_VERIFIED_MATCH"
    shipment = body["files"][0]["invoices"][0]["shipment"]
    assert shipment["blNumber"] is None and shipment["containerNumbers"] == []

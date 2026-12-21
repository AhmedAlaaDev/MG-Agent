"""Shipment references: the B/L and the container are independent, and a container read is never a B/L.

The line fixtures follow the printed INV-2026-36897 layout in the production screenshots: the vessel, port and
B/L share one printed row, and the voyage, arrival date and container share the next. Values are synthetic
reproductions of that layout, not the original PDF.
"""

from app.api.routers.invoices import _merge_financial_ai_result, _replace_container_read_as_bill_of_lading
from app.application.financial_documents import _is_saco_container_token, _saco_bill_of_lading, _saco_identity, same_reference_read
from app.application.shipment_references import (
    BILL_OF_LADING_LABELS,
    is_container_reference,
    labelled_bill_of_lading,
    labelled_container,
    reject_container_bill_of_lading,
)

CONTAINER = "OOCU6908510"


def _printed_lines(bill_of_lading: str) -> list:
    return [
        "SACO SHIPPING EGYPT",
        "بيان مطالبه نولون وارد INV-2026-36897",
        "Alexandria 02-12-2026 297923900 : الرقم الضريبي",
        f"CMA CGM ANTIGONE : الباخرة Koper : ميناء الشحن {bill_of_lading} : رقم البوليصة",
        f"IM26110496 : رقم الرحلة 30-11-2026 : تاريخ الوصول {CONTAINER} : رقم الحاوية",
        "PSLSZXALE02145 : رقم الحجز",
    ]


def test_numeric_bl_is_read_from_its_label_and_the_container_is_kept_separate():
    for bill_of_lading in ("34400691", "3440691"):
        identity = _saco_identity({"lines": _printed_lines(bill_of_lading)}, "\n".join(_printed_lines(bill_of_lading)))
        assert identity["bill_of_lading"] == bill_of_lading
        assert identity["container_number"] == CONTAINER


def test_a_truncated_container_read_is_never_the_bl():
    assert is_container_reference("OOCU690851", [CONTAINER])
    assert _is_saco_container_token("OOCU690851")
    assert _saco_bill_of_lading("OOCU690851 and nothing else", CONTAINER) is None

    document = {"container_number": CONTAINER, "bill_of_lading": "OOCU690851", "warnings": []}
    assert reject_container_bill_of_lading(document) is True
    assert document["bill_of_lading"] is None and document["warnings"]

    document = {"container_number": CONTAINER, "bill_of_lading": "OOCU690851", "warnings": []}
    reject_container_bill_of_lading(document, _printed_lines("34400691"))
    assert document["bill_of_lading"] == "34400691"


def test_the_exact_container_repeated_as_bl_is_rejected():
    document = {"container_number": CONTAINER, "bill_of_lading": CONTAINER, "warnings": []}
    reject_container_bill_of_lading(document)
    assert document["bill_of_lading"] is None


def test_ocr_equivalent_container_reads_are_rejected():
    for read in ("00CU6908510", "OOCU690851O", "OOCU69O8510", "OOCU-6908510", "OOCU 6908510"):
        assert is_container_reference(read, [CONTAINER]), read


def test_a_valid_alphanumeric_bl_is_kept():
    assert not is_container_reference("PSLSZXALE02145", [CONTAINER])
    document = {"container_number": CONTAINER, "bill_of_lading": "PSLSZXALE02145", "warnings": []}
    assert reject_container_bill_of_lading(document) is False
    assert document["bill_of_lading"] == "PSLSZXALE02145"


def test_leading_zeros_are_preserved():
    lines = _printed_lines("0034400691")
    assert labelled_bill_of_lading(lines, [CONTAINER]) == "0034400691"


def test_a_missing_bl_with_a_valid_container_stays_empty():
    lines = ["SACO SHIPPING EGYPT", f"Koper 30-11-2026 {CONTAINER} : رقم الحاوية"]
    identity = _saco_identity({"lines": lines}, "\n".join(lines))
    assert identity["container_number"] == CONTAINER
    assert identity["bill_of_lading"] is None


def test_a_valid_bl_without_a_container_is_kept():
    document = {"container_number": None, "bill_of_lading": "34400691", "warnings": []}
    assert reject_container_bill_of_lading(document) is False
    assert document["bill_of_lading"] == "34400691"


def test_multiple_containers_on_one_document_all_block_their_reads():
    second = "CSNU8291582"
    document = {"container_number": CONTAINER, "bill_of_lading": "CSNU829158", "warnings": []}
    reject_container_bill_of_lading(document, extra_containers=[second])
    assert document["bill_of_lading"] is None


def test_arabic_labels_are_read_in_either_order():
    before = ["34400691 : رقم البوليصة", f"{CONTAINER} : رقم الحاوية"]
    after = ["رقم البوليصة 34400691", f"رقم الحاوية {CONTAINER}"]
    for lines in (before, after):
        assert labelled_bill_of_lading(lines, [CONTAINER]) == "34400691"
        assert labelled_container(lines) == CONTAINER


def test_english_labels_and_reversed_positions_are_read():
    for line in ("Bill of Lading: 34400691", "B/L No. 34400691", "34400691 Bill of Lading", "HBL 34400691"):
        assert labelled_bill_of_lading([line], [CONTAINER]) == "34400691", line
    assert BILL_OF_LADING_LABELS.search("B/L NO. 34400691")


def test_voyage_and_booking_references_are_never_the_bl():
    lines = ["IM26110496 : رقم الرحلة", "PSLSZXALE02145 : رقم الحجز", "Booking PSLSZXALE02145"]
    assert labelled_bill_of_lading(lines, [CONTAINER]) is None


def test_an_ai_bl_that_reads_as_the_container_is_never_used():
    document = {"container_number": CONTAINER, "bill_of_lading": "OOCU690851", "warnings": []}
    _replace_container_read_as_bill_of_lading(document, {"bill_of_lading": "OOCU690851"})
    assert document["bill_of_lading"] is None and len(document["warnings"]) == 1

    document = {"container_number": CONTAINER, "bill_of_lading": "OOCU690851", "warnings": []}
    _replace_container_read_as_bill_of_lading(document, {"bill_of_lading": "34400691"})
    assert document["bill_of_lading"] == "34400691"


def test_the_ai_merge_never_fills_a_bl_with_a_container_read():
    document = {"container_number": None, "bill_of_lading": None, "warnings": [], "subtotal": None, "tax_amount": None}
    ai = {"bill_of_lading": "OOCU690851", "container_number": CONTAINER, "warnings": [], "source_pages": [1], "charges": None}
    _merge_financial_ai_result(document, ai)
    assert document["bill_of_lading"] is None


def test_same_reference_read_covers_truncation_and_ocr_lookalikes():
    assert same_reference_read("OOCU690851", CONTAINER)
    assert same_reference_read("00CU6908510", CONTAINER)
    assert not same_reference_read("PSLSZXALE02145", CONTAINER)
    assert not same_reference_read("34400691", CONTAINER)



# --- Exact printed arrangement, as reported on commit 99fd4db (two rows, VALUE : LABEL repeated) -------------

_CHARGE_AND_TOTALS = ["Ocean Freight 70.00 USD", "70.00 0.00", "70.00"]
_VOYAGE_ROW = "IM26110496 : رقم الرحلة Koper : ميناء الشحن CMA CGM ANTIGONE : الباخرة"
_BOOKING_ROW = "PSLSZXALE02145 : رقم الحجز"


def _saco_lines(*rows: str) -> list:
    """The page as printed: header lines, the reference rows, the booking line and the charges."""
    return [
        "SACO SHIPPING EGYPT",
        "بيان مطالبه نولون وارد INV-2026-36897",
        "Alexandria 02-12-2026 297923900 : الرقم الضريبي",
        _VOYAGE_ROW,
        *rows,
        _BOOKING_ROW,
        *_CHARGE_AND_TOTALS,
    ]


def _pipeline(lines: list) -> dict:
    from app.application.financial_documents import extract_financial_documents

    documents = extract_financial_documents("--- PAGE 1 ---\n" + "\n".join(lines))
    assert len(documents) == 1
    return documents[0]


def _assert_references(lines: list, bill_of_lading, container=CONTAINER) -> None:
    identity = _saco_identity({"lines": lines}, "\n".join(lines))
    assert identity["bill_of_lading"] == bill_of_lading
    assert identity["container_number"] == container
    document = _pipeline(lines)
    assert document["bill_of_lading"] == bill_of_lading
    assert document["container_number"] == container


def test_exact_screenshot_layout_with_3440691_reads_the_bl_and_the_container():
    _assert_references(
        _saco_lines("OOCU6908510 : رقم الحاوية 30-11-2026 : تاريخ الوصول 3440691 : رقم البوليصة"),
        "3440691",
    )


def test_exact_screenshot_layout_with_34400691_reads_the_bl_and_the_container():
    _assert_references(
        _saco_lines("OOCU6908510 : رقم الحاوية 30-11-2026 : تاريخ الوصول 34400691 : رقم البوليصة"),
        "34400691",
    )


def test_reversed_label_then_value_order_reads_the_bl():
    _assert_references(
        _saco_lines("رقم الحاوية : OOCU6908510 تاريخ الوصول : 30-11-2026 رقم البوليصة : 34400691"),
        "34400691",
    )


def test_container_and_bl_on_the_same_row_without_a_date_between_them():
    _assert_references(_saco_lines("OOCU6908510 : رقم الحاوية 3440691 : رقم البوليصة"), "3440691")


def test_truncated_container_labelled_as_bl_is_never_the_bl():
    lines = _saco_lines("OOCU6908510 : رقم الحاوية 30-11-2026 : تاريخ الوصول OOCU690851 : رقم البوليصة")
    identity = _saco_identity({"lines": lines}, "\n".join(lines))
    assert identity["bill_of_lading"] is None
    assert identity["container_number"] == CONTAINER


def test_numeric_bl_with_leading_zeros_is_preserved_exactly():
    _assert_references(
        _saco_lines("OOCU6908510 : رقم الحاوية 30-11-2026 : تاريخ الوصول 0034400691 : رقم البوليصة"),
        "0034400691",
    )


def test_missing_bl_stays_empty_and_the_booking_number_is_not_used():
    _assert_references(_saco_lines("OOCU6908510 : رقم الحاوية 30-11-2026 : تاريخ الوصول"), None)


def test_a_booking_number_long_enough_to_look_like_a_bl_is_still_never_the_bl():
    lines = _saco_lines("OOCU6908510 : رقم الحاوية 30-11-2026 : تاريخ الوصول")
    lines = [line.replace("PSLSZXALE02145 : رقم الحجز", "PSLSZXALE021450 : رقم الحجز") for line in lines]
    _assert_references(lines, None)


# --- Field ownership across every B/L source (commit 261b257 reproductions and their neighbours) -------------

def _row_only(row: str) -> list:
    """The page with the arrival-date row given exactly as printed, and no other reference row."""
    return [
        "SACO SHIPPING EGYPT",
        "بيان مطالبه نولون وارد INV-2026-36897",
        "Alexandria 02-12-2026 297923900 : الرقم الضريبي",
        row,
        *_CHARGE_AND_TOTALS,
    ]


def test_exact_case_a_booking_number_on_the_arrival_row_is_not_the_bl():
    row = "OOCU6908510 : رقم الحاوية 30-11-2026 : تاريخ الوصول PSLSZXALE02145 : رقم الحجز"
    _assert_references(_row_only(row), None)


def test_exact_case_a_voyage_number_on_the_arrival_row_is_not_the_bl():
    row = "OOCU6908510 : رقم الحاوية 30-11-2026 : تاريخ الوصول IM26110496 : رقم الرحلة"
    _assert_references(_row_only(row), None)


def test_a_genuine_bl_and_a_booking_on_the_same_row_keep_their_own_fields():
    row = "OOCU6908510 : رقم الحاوية 30-11-2026 : تاريخ الوصول 3440691 : رقم البوليصة PSLSZXALE02145 : رقم الحجز"
    _assert_references(_row_only(row), "3440691")


def test_a_genuine_bl_and_a_voyage_on_the_same_row_keep_their_own_fields():
    row = "OOCU6908510 : رقم الحاوية 30-11-2026 : تاريخ الوصول 3440691 : رقم البوليصة IM26110496 : رقم الرحلة"
    _assert_references(_row_only(row), "3440691")


def test_a_missing_bl_with_container_booking_and_voyage_on_the_arrival_row_stays_empty():
    row = "OOCU6908510 : رقم الحاوية 30-11-2026 : تاريخ الوصول PSLSZXALE02145 : رقم الحجز IM26110496 : رقم الرحلة"
    _assert_references(_row_only(row), None)


def test_reversed_arabic_order_with_booking_and_voyage_keeps_the_genuine_bl():
    row = "رقم الحجز : PSLSZXALE02145 رقم الرحلة : IM26110496 رقم الحاوية : OOCU6908510 تاريخ الوصول : 30-11-2026 رقم البوليصة : 3440691"
    _assert_references(_row_only(row), "3440691")


def test_multiple_containers_without_a_genuine_bl_return_no_bl():
    row = "OOCU6908510 : رقم الحاوية CSNU8291582 : رقم الحاوية 30-11-2026 : تاريخ الوصول"
    _assert_references(_row_only(row), None)


def test_an_alphanumeric_labelled_bl_is_still_read():
    row = "OOCU6908510 : رقم الحاوية 30-11-2026 : تاريخ الوصول PSLSHAALE02244 : رقم البوليصة"
    _assert_references(_row_only(row), "PSLSHAALE02244")


# --- Full post-enrichment sequence: extract, AI merge, final validation, operation key, payload ---------------

def _page(invoice: str, *rows: str) -> list:
    return [
        "SACO SHIPPING EGYPT",
        f"بيان مطالبه نولون وارد {invoice}",
        "Alexandria 02-12-2026 297923900 : الرقم الضريبي",
        _VOYAGE_ROW,
        *rows,
        _BOOKING_ROW,
        *_CHARGE_AND_TOTALS,
    ]


def _run_sequence(lines: list, ai_bill_of_lading, ai_container=None, pages: list = None):
    """Runs the reviewed sequence on controlled AI output (no API call) and returns the final document, the
    operation-match key and the invoice payload."""
    from app.api.routers.invoices import _operation_match_key, _merge_financial_ai_result
    from app.application.financial_documents import extract_financial_documents, to_invoice_payload
    from app.application.shipment_references import reject_container_bill_of_lading

    raw = pages if pages is not None else "--- PAGE 1 ---\n" + "\n".join(lines)
    documents = extract_financial_documents(raw)
    document = documents[0]
    ai = {
        "bill_of_lading": ai_bill_of_lading,
        "container_number": ai_container,
        "warnings": [],
        "source_pages": document["source_pages"],
        "payable_amount": None,
        "payable_currency": None,
        "subtotal": None,
        "tax_amount": None,
        "charges": None,
    }
    _merge_financial_ai_result(document, ai)
    reject_container_bill_of_lading(document)
    return document, _operation_match_key(document), to_invoice_payload(document)


def test_sequence_ai_booking_number_is_never_the_bl_in_the_final_payload():
    lines = _saco_lines("OOCU6908510 : رقم الحاوية 30-11-2026 : تاريخ الوصول")
    document, key, payload = _run_sequence(lines, "PSLSZXALE02145")
    assert document["bill_of_lading"] is None
    assert key[0] == ""
    assert payload["master_bl_number"] is None


def test_sequence_ai_voyage_number_is_never_the_bl_in_the_final_payload():
    lines = _saco_lines("OOCU6908510 : رقم الحاوية 30-11-2026 : تاريخ الوصول")
    document, key, payload = _run_sequence(lines, "IM26110496")
    assert document["bill_of_lading"] is None
    assert payload["master_bl_number"] is None


def test_sequence_ai_second_container_is_never_the_bl_in_the_final_payload():
    lines = _saco_lines("OOCU6908510 : رقم الحاوية CSNU8291582 : رقم الحاوية 30-11-2026 : تاريخ الوصول")
    document, key, payload = _run_sequence(lines, "CSNU8291582")
    assert document["bill_of_lading"] is None
    assert document["container_number"] == CONTAINER
    assert payload["master_bl_number"] is None


def test_sequence_recovers_a_missing_bl_only_when_the_ai_reading_is_printed_in_the_document():
    lines = _saco_lines("OOCU6908510 : رقم الحاوية 30-11-2026 : تاريخ الوصول", "Ref 3440691")
    document, key, payload = _run_sequence(lines, "3440691")
    assert document["bill_of_lading"] == "3440691"
    assert payload["master_bl_number"] == "3440691"


def test_sequence_an_unprinted_ai_bl_is_not_accepted():
    lines = _saco_lines("OOCU6908510 : رقم الحاوية 30-11-2026 : تاريخ الوصول")
    document, key, payload = _run_sequence(lines, "7777777")
    assert document["bill_of_lading"] is None
    assert payload["master_bl_number"] is None


def test_sequence_a_correct_printed_bl_survives_conflicting_ai_output():
    for printed in ("3440691", "34400691"):
        lines = _saco_lines(f"OOCU6908510 : رقم الحاوية 30-11-2026 : تاريخ الوصول {printed} : رقم البوليصة")
        document, key, payload = _run_sequence(lines, "PSLSHAALE02244")
        assert document["bill_of_lading"] == printed
        assert payload["master_bl_number"] == printed


def test_sequence_multiple_invoices_in_one_pdf_do_not_contaminate_each_other():
    page_one = _page("INV-2026-36897", "OOCU6908510 : رقم الحاوية 30-11-2026 : تاريخ الوصول 3440691 : رقم البوليصة")
    page_two = _page("INV-2026-36898", "CSNU8291582 : رقم الحاوية 30-11-2026 : تاريخ الوصول 34400691 : رقم البوليصة")
    raw = "--- PAGE 1 ---\n" + "\n".join(page_one) + "\n--- PAGE 2 ---\n" + "\n".join(page_two)
    from app.api.routers.invoices import _merge_financial_ai_result, _operation_match_key
    from app.application.financial_documents import extract_financial_documents, to_invoice_payload
    from app.application.shipment_references import reject_container_bill_of_lading

    documents = {doc["document_reference"]: doc for doc in extract_financial_documents(raw)}
    assert documents["INV-2026-36897"]["bill_of_lading"] == "3440691"
    assert documents["INV-2026-36898"]["bill_of_lading"] == "34400691"
    # The AI reading of the first invoice offers the second invoice's B/L: it is not printed in the first.
    first = documents["INV-2026-36897"]
    _merge_financial_ai_result(first, {"bill_of_lading": "34400691", "container_number": None, "warnings": [],
                                       "source_pages": [1], "charges": None})
    reject_container_bill_of_lading(first)
    assert to_invoice_payload(first)["master_bl_number"] == "3440691"
    assert _operation_match_key(first)[0] == "3440691"
    second = documents["INV-2026-36898"]
    reject_container_bill_of_lading(second)
    assert to_invoice_payload(second)["master_bl_number"] == "34400691"


def test_the_internal_evidence_is_removed_before_the_response_is_built():
    from app.application.shipment_references import EVIDENCE_KEY, finalize_shipment_references
    from app.application.financial_documents import extract_financial_documents

    document = extract_financial_documents("--- PAGE 1 ---\n" + "\n".join(_saco_lines("OOCU6908510 : رقم الحاوية 30-11-2026 : تاريخ الوصول 3440691 : رقم البوليصة")))[0]
    assert EVIDENCE_KEY in document
    finalize_shipment_references(document)
    assert EVIDENCE_KEY not in document
    assert document["bill_of_lading"] == "3440691"

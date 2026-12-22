import pytest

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


# --- The real review endpoint: deterministic path and the AI boundary fallback, with controlled dependencies -----

class _Upload:
    filename = "controlled.csv"  # not a PDF: no per-document AI enrichment, so the only AI call is the fallback

    async def read(self) -> bytes:
        return b"controlled"


@pytest.fixture
def review(monkeypatch):
    """Stubs only the OCR, the AI call and Dynamics. Everything else is the real review orchestration."""
    from app.api.routers import invoices
    from app.infrastructure.ai import ai_extractor

    state = {"text": "", "ai": None, "searched": [], "ai_calls": 0}

    def fake_ocr(*_args, **_kwargs):
        return {"text": state["text"], "method": "native", "page_count": 1}

    def fake_ai(*_args, **_kwargs):
        state["ai_calls"] += 1
        return dict(state["ai"])

    def fake_find(_client, reference, container_number=None):
        state["searched"].append((reference, container_number))
        return {"status": "not_found", "extracted_reference": reference, "selected_operation_id": None, "candidates": []}

    # The review reads the text layer first; a text PDF yields the same printed text, so the controlled text is
    # served there too. OCR is still stubbed for the scanned fallback.
    monkeypatch.setattr(invoices, "extract_document_text_layer", lambda *_a, **_k: {"text": state["text"], "method": "native", "page_count": 1})
    monkeypatch.setattr(invoices, "extract_document_text_professionally", fake_ocr)
    monkeypatch.setattr(ai_extractor, "extract_invoice_with_llm", fake_ai)
    monkeypatch.setattr(ai_extractor, "normalize_invoice_result", lambda result, *_a, **_k: result)
    monkeypatch.setattr(invoices.DataverseClientService, "get_instance", staticmethod(lambda: object()))
    monkeypatch.setattr(invoices, "fetch_single_invoice_reference_data", lambda _client: ({}, []))
    monkeypatch.setattr(invoices, "find_operation_candidates", fake_find)
    monkeypatch.setattr(invoices, "build_single_invoice_lookup_plan", lambda *_args: {})
    return state


def _review_run(review, text: str, ai: dict = None):
    import asyncio
    from app.api.routers import invoices

    review["text"] = text
    review["ai"] = ai
    response = asyncio.run(invoices.extract_invoice_documents(_Upload()))
    dumped = response.model_dump() if hasattr(response, "model_dump") else response.dict()
    return response, dumped


def _ai(bill_of_lading: str = None, container: str = CONTAINER, reference: str = "INV-2026-36897") -> dict:
    """A controlled AI result. It supplies the B/L as the AI would, regardless of what the document prints."""
    return {
        "vendor_invoice_number": reference,
        "vendor_name": "SACO SHIPPING EGYPT",
        "vendor_vat_number": "297923900",
        "invoice_date": "02-12-2026",
        "master_bl_number": bill_of_lading,
        "container_number": container,
        "total_amount": "70.00",
        "subtotal_amount": "70.00",
        "tax_amount": "0.00",
        "currency": "USD",
        "document_type": "Invoice",
        "line_items": [],
    }


_BOUNDARY_LESS_TEXT = "Shipment details\n" + "OOCU6908510 : رقم الحاوية 30-11-2026 : تاريخ الوصول {row}"


def test_deterministic_path_a_labelled_container_shaped_bl_is_kept(review):
    for bill in ("ONEY12345678", "ABCD1234567", "MSCU1234567"):
        lines = _saco_lines(f"OOCU6908510 : رقم الحاوية 30-11-2026 : تاريخ الوصول {bill} : رقم البوليصة")
        _, dumped = _review_run(review, "--- PAGE 1 ---\n" + "\n".join(lines))
        document = dumped["documents"][0]
        assert document["bill_of_lading"] == bill, bill
        assert document["container_number"] == CONTAINER
        assert document["invoice_payload"]["master_bl_number"] == bill


def test_deterministic_path_a_container_duplicated_as_bl_is_still_rejected(review):
    lines = _saco_lines(f"OOCU6908510 : رقم الحاوية 30-11-2026 : تاريخ الوصول OOCU6908510 : رقم البوليصة")
    _, dumped = _review_run(review, "--- PAGE 1 ---\n" + "\n".join(lines))
    assert dumped["documents"][0]["bill_of_lading"] is None
    assert dumped["documents"][0]["invoice_payload"]["master_bl_number"] is None


def test_ai_boundary_fallback_booking_returned_as_bl_never_reaches_match_or_payload(review):
    text = _BOUNDARY_LESS_TEXT.format(row="PSLSZXALE02145 : رقم الحجز")
    _, dumped = _review_run(review, text, _ai("PSLSZXALE02145"))
    document = dumped["documents"][0]
    assert review["ai_calls"] == 1
    assert document["bill_of_lading"] is None
    assert document["invoice_payload"]["master_bl_number"] is None
    assert all(reference != "PSLSZXALE02145" for reference, _ in review["searched"])


def test_ai_boundary_fallback_voyage_returned_as_bl_never_reaches_match_or_payload(review):
    text = _BOUNDARY_LESS_TEXT.format(row="IM26110496 : رقم الرحلة")
    _, dumped = _review_run(review, text, _ai("IM26110496"))
    assert dumped["documents"][0]["bill_of_lading"] is None
    assert dumped["documents"][0]["invoice_payload"]["master_bl_number"] is None
    assert all(reference != "IM26110496" for reference, _ in review["searched"])


def test_ai_boundary_fallback_second_container_returned_as_bl_never_reaches_match_or_payload(review):
    text = _BOUNDARY_LESS_TEXT.format(row="CSNU8291582 : رقم الحاوية")
    _, dumped = _review_run(review, text, _ai("CSNU8291582"))
    assert dumped["documents"][0]["bill_of_lading"] is None
    assert dumped["documents"][0]["invoice_payload"]["master_bl_number"] is None


def test_ai_boundary_fallback_without_trustworthy_text_is_an_unverified_reading_not_a_reference(review):
    _, dumped = _review_run(review, "", _ai("PSLSZXALE02145"))
    document = dumped["documents"][0]
    assert review["ai_calls"] == 1
    assert document["bill_of_lading"] is None
    assert document["invoice_payload"]["master_bl_number"] is None
    assert all(reference != "PSLSZXALE02145" for reference, _ in review["searched"])
    assert any("could not be checked" in warning for warning in document["warnings"])


def test_ai_boundary_fallback_correct_numeric_and_alphanumeric_bl_are_kept(review):
    for bill in ("3440691", "PSLSHAALE02244"):
        text = _BOUNDARY_LESS_TEXT.format(row=f"{bill} : رقم البوليصة")
        _, dumped = _review_run(review, text, _ai(bill))
        assert dumped["documents"][0]["bill_of_lading"] == bill
        assert dumped["documents"][0]["invoice_payload"]["master_bl_number"] == bill


def test_multiple_invoices_in_one_pdf_keep_independent_references_through_the_endpoint(review):
    page_one = _page("INV-2026-36897", "OOCU6908510 : رقم الحاوية 30-11-2026 : تاريخ الوصول 3440691 : رقم البوليصة")
    page_two = _page("INV-2026-36898", "CSNU8291582 : رقم الحاوية 30-11-2026 : تاريخ الوصول 34400691 : رقم البوليصة")
    text = "--- PAGE 1 ---\n" + "\n".join(page_one) + "\n--- PAGE 2 ---\n" + "\n".join(page_two)
    _, dumped = _review_run(review, text)
    by_reference = {document["document_reference"]: document for document in dumped["documents"]}
    assert by_reference["INV-2026-36897"]["invoice_payload"]["master_bl_number"] == "3440691"
    assert by_reference["INV-2026-36898"]["invoice_payload"]["master_bl_number"] == "34400691"
    assert ("3440691", "OOCU6908510") in review["searched"] and ("34400691", "CSNU8291582") in review["searched"]


def test_internal_evidence_never_appears_in_the_review_response(review):
    lines = _saco_lines("OOCU6908510 : رقم الحاوية 30-11-2026 : تاريخ الوصول 3440691 : رقم البوليصة")
    response, dumped = _review_run(review, "--- PAGE 1 ---\n" + "\n".join(lines))
    assert "_shipment_evidence" not in str(dumped)
    text = _BOUNDARY_LESS_TEXT.format(row="IM26110496 : رقم الرحلة")
    _, boundary = _review_run(review, text, _ai("IM26110496"))
    assert "_shipment_evidence" not in str(boundary)


@pytest.mark.parametrize("ai_bill, printed, expected", [
    ("PSLSZXALE02145", "PSLSZXALE02145 : رقم الحجز", None),        # booking returned by AI
    ("IM26110496", "IM26110496 : رقم الرحلة", None),                # voyage returned by AI
    ("CSNU8291582", "CSNU8291582 : رقم الحاوية", None),             # second container returned by AI
    ("3440691", "3440691 : رقم البوليصة", "3440691"),              # correct numeric B/L, printed and labelled
    ("PSLSHAALE02244", "PSLSHAALE02244 : رقم البوليصة", "PSLSHAALE02244"),  # correct alphanumeric B/L
])
def test_cross_path_matrix_boundary_fallback_and_deterministic_enrichment_agree(review, ai_bill, printed, expected):
    from app.api.routers.invoices import _merge_financial_ai_result, _operation_match_key
    from app.application.financial_documents import extract_financial_documents, to_invoice_payload
    from app.application.shipment_references import finalize_shipment_references

    # Path A: AI boundary fallback (no deterministic document; the text has no invoice reference).
    _, boundary = _review_run(review, _BOUNDARY_LESS_TEXT.format(row=printed), _ai(ai_bill))
    boundary_doc = boundary["documents"][0]
    assert boundary_doc["bill_of_lading"] == expected
    assert boundary_doc["invoice_payload"]["master_bl_number"] == expected

    # Path B: deterministic extraction, then the AI enrichment merge, then the same final validation.
    lines = _saco_lines(f"OOCU6908510 : رقم الحاوية 30-11-2026 : تاريخ الوصول {printed}")
    document = extract_financial_documents("--- PAGE 1 ---\n" + "\n".join(lines))[0]
    ai = _ai(ai_bill)
    ai.update({"payable_amount": None, "payable_currency": None, "subtotal": None, "tax_amount": None, "charges": None,
               "source_pages": [1], "warnings": []})
    _merge_financial_ai_result(document, ai)
    finalize_shipment_references(document)
    assert document["bill_of_lading"] == expected
    assert to_invoice_payload(document)["master_bl_number"] == expected
    assert _operation_match_key(document)[0] == (expected or "")
    assert "_shipment_evidence" not in document


# --- Bidirectional reference separation: a verified B/L is never a container, and a container never a B/L -------

def _assert_pair_with_final_validation(lines, bill_of_lading, container):
    """Identity and the full extraction path, after the final validation step."""
    from app.application.shipment_references import finalize_shipment_references

    identity = _saco_identity({"lines": lines}, "\n".join(lines))
    assert (identity["bill_of_lading"], identity["container_number"]) == (bill_of_lading, container)
    document = _pipeline(lines)
    finalize_shipment_references(document)
    assert (document["bill_of_lading"], document["container_number"]) == (bill_of_lading, container)


def test_a_labelled_container_shaped_bl_with_no_container_is_never_a_container():
    for bill in ("ABCD1234567", "MSCU1234567"):
        _assert_pair_with_final_validation(_row_only(f"{bill} : رقم البوليصة"), bill, None)


def test_a_labelled_bl_and_a_separate_container_keep_their_own_fields():
    _assert_pair_with_final_validation(
        _saco_lines("OOCU6908510 : رقم الحاوية 30-11-2026 : تاريخ الوصول ABCD1234567 : رقم البوليصة"),
        "ABCD1234567", CONTAINER,
    )


def test_a_container_without_a_bl_keeps_the_container_and_no_bl():
    _assert_pair_with_final_validation(_saco_lines("OOCU6908510 : رقم الحاوية 30-11-2026 : تاريخ الوصول"), None, CONTAINER)


def test_multiple_containers_with_a_labelled_bl_keep_the_bl_and_the_first_container():
    _assert_pair_with_final_validation(
        _saco_lines("OOCU6908510 : رقم الحاوية CSNU8291582 : رقم الحاوية 30-11-2026 : تاريخ الوصول ABCD1234567 : رقم البوليصة"),
        "ABCD1234567", CONTAINER,
    )


def test_both_references_absent_stay_absent():
    _assert_pair_with_final_validation(_row_only("No shipment references are printed on this row."), None, None)


def test_an_ai_container_that_is_a_printed_bl_is_rejected_and_the_printed_bl_kept():
    from app.application.shipment_references import finalize_shipment_references  # noqa: F401

    lines = _row_only("ABCD1234567 : رقم البوليصة")
    document, key, payload = _run_sequence(lines, None, ai_container="ABCD1234567")
    assert (document["bill_of_lading"], document["container_number"]) == ("ABCD1234567", None)
    assert payload["master_bl_number"] == "ABCD1234567"


def test_an_ai_bl_that_is_a_printed_container_is_rejected_and_the_printed_container_kept():
    lines = _saco_lines("OOCU6908510 : رقم الحاوية 30-11-2026 : تاريخ الوصول")
    document, key, payload = _run_sequence(lines, "OOCU6908510", ai_container=CONTAINER)
    assert (document["bill_of_lading"], document["container_number"]) == (None, CONTAINER)
    assert payload["master_bl_number"] is None


def test_a_printed_bl_survives_a_conflicting_ai_bl_and_an_ai_container_fills_only_a_missing_container():
    lines = _row_only("ABCD1234567 : رقم البوليصة")
    document, key, payload = _run_sequence(lines, "OOCU6908510", ai_container=CONTAINER)
    assert document["bill_of_lading"] == "ABCD1234567"
    assert document["container_number"] == CONTAINER


def test_the_boundary_fallback_keeps_a_labelled_bl_without_turning_it_into_a_container(review):
    text = "Shipment details\nABCD1234567 : رقم البوليصة"
    _, dumped = _review_run(review, text, _ai("ABCD1234567", container=None))
    document = dumped["documents"][0]
    assert document["bill_of_lading"] == "ABCD1234567"
    assert document["container_number"] is None
    assert document["invoice_payload"]["master_bl_number"] == "ABCD1234567"


def test_shipment_warnings_carry_stable_codes_and_never_ask_for_typing_into_the_read_only_bl(review):
    text = "Shipment details\nOOCU6908510 : رقم الحاوية"
    _, dumped = _review_run(review, text, _ai("PSLSZXALE02145", container=CONTAINER))
    document = dumped["documents"][0]
    codes = {item["code"] for item in document["reference_warnings"]}
    assert "bl_unverified" in codes
    for item in document["reference_warnings"]:
        assert "enter" not in item["message"].lower()
        assert item["message"] in document["warnings"]


# --- The review contract: every document carries warnings and reference_warnings as arrays -----------------------

_SACO_PAGE = "--- PAGE 1 ---\n"


@pytest.mark.parametrize("bill_of_lading", ["3440691", "34400691", "ABCD1234567"])
def test_a_fully_valid_saco_invoice_returns_empty_warning_arrays(review, bill_of_lading):
    lines = _saco_lines(f"OOCU6908510 : رقم الحاوية 30-11-2026 : تاريخ الوصول {bill_of_lading} : رقم البوليصة")
    _, dumped = _review_run(review, _SACO_PAGE + "\n".join(lines), _ai(bill_of_lading, container=CONTAINER))
    document = dumped["documents"][0]
    assert document["bill_of_lading"] == bill_of_lading
    assert document["container_number"] == CONTAINER
    assert document["warnings"] == []
    assert document["reference_warnings"] == []


def test_shipment_warnings_only_are_returned_as_structured_codes(review):
    lines = _saco_lines("OOCU6908510 : رقم الحاوية 30-11-2026 : تاريخ الوصول")
    _, dumped = _review_run(review, _SACO_PAGE + "\n".join(lines), _ai(None, container=CONTAINER))
    document = dumped["documents"][0]
    assert document["warnings"] == ["Confirm the shipment references before submission."]
    assert [item["code"] for item in document["reference_warnings"]] == ["shipment_references_to_confirm"]


def test_financial_warnings_only_keep_their_message_and_no_reference_warning(review):
    lines = [
        "SACO SHIPPING EGYPT",
        "بيان مطالبه نولون وارد INV-2026-36897",
        "Alexandria 02-12-2026 297923900 : الرقم الضريبي",
        _VOYAGE_ROW,
        "OOCU6908510 : رقم الحاوية 30-11-2026 : تاريخ الوصول 3440691 : رقم البوليصة",
        _BOOKING_ROW,
        "Ocean Freight 70.00 USD",
        "Storage 10.00 EUR",
        "70.00 0.00",
        "70.00",
    ]
    _, dumped = _review_run(review, _SACO_PAGE + "\n".join(lines), _ai("3440691", container=CONTAINER))
    document = dumped["documents"][0]
    assert "Charge currencies differ; confirm the payable currency." in document["warnings"]
    assert document["reference_warnings"] == []


def test_both_warning_categories_are_returned_together(review):
    lines = [
        "SACO SHIPPING EGYPT",
        "بيان مطالبه نولون وارد INV-2026-36897",
        "Alexandria 02-12-2026 297923900 : الرقم الضريبي",
        _VOYAGE_ROW,
        "OOCU6908510 : رقم الحاوية 30-11-2026 : تاريخ الوصول",
        _BOOKING_ROW,
        "Ocean Freight 70.00 USD",
        "Storage 10.00 EUR",
        "70.00 0.00",
        "70.00",
    ]
    _, dumped = _review_run(review, _SACO_PAGE + "\n".join(lines), _ai(None, container=CONTAINER))
    document = dumped["documents"][0]
    assert "Charge currencies differ; confirm the payable currency." in document["warnings"]
    assert "Confirm the shipment references before submission." in document["warnings"]
    assert [item["code"] for item in document["reference_warnings"]] == ["shipment_references_to_confirm"]


def test_a_legacy_document_without_warning_keys_is_normalized_to_arrays():
    from app.application.shipment_references import ensure_warning_lists

    document = ensure_warning_lists({"bill_of_lading": "3440691"})
    assert document["warnings"] == []
    assert document["reference_warnings"] == []


def test_null_warning_values_are_normalized_to_arrays():
    from app.application.shipment_references import ensure_warning_lists

    document = ensure_warning_lists({"warnings": None, "reference_warnings": None})
    assert document["warnings"] == []
    assert document["reference_warnings"] == []


def test_existing_warnings_are_preserved_by_the_normalizer():
    from app.application.shipment_references import ensure_warning_lists

    references = [{"code": "shipment_references_to_confirm", "message": "Confirm the shipment references before submission."}]
    document = ensure_warning_lists({"warnings": ["Vendor tax registration number was not recognized."], "reference_warnings": references})
    assert document["warnings"] == ["Vendor tax registration number was not recognized."]
    assert document["reference_warnings"] == references

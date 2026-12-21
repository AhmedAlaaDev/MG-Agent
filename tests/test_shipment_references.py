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

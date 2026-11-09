"""Plausibility gates for direct master B/L parsing and validator fallbacks.

Regression cases from a combined-transport B/L whose clause panel sits beside
the party blocks: carrier label followed by "Prepaid", voyage taken from the
clause text, booking number read as a container, and clause text read as a
vessel or consignee.
"""

from app.application.pdf_bl_enrichment import _is_plausible_consignee_name, sanitize_party_address
from app.domain.rules.validator import extract_containers_regex, extract_vessel_voyage_port_regex, normalize_numeric
from app.infrastructure.pdf.parsers.pdf_standard_master_bl import (
    _extract_booking_number,
    _extract_shipping_line,
    _extract_voyage,
    _gate_party,
    _parse_float,
    standard_master_bl_gaps,
)


CLAUSE_PANEL_TEXT = """
B/L No. MEDMRPALY12907
BKG No. MBKG2615710
"CLEANING / RESTITUTION AND GESTION CHARGES OF THE CONTAINERS ON RECEIVERS ACCOUNT
DEMURRAGE AND DETENTION SHALL BE CHARGED ACCORDING TO THE TARIFF
OCEAN VESSEL
MOLIVA
VOYAGE NO
TES36S26
FREIGHT PAYABLE AT
Prepaid
As Carrier:
"""


def test_voyage_read_from_label_not_clause_text() -> None:
    assert _extract_voyage(CLAUSE_PANEL_TEXT, "MEDMRPALY12907") == "TES36S26"


def test_slash_fallback_ignores_words_without_digits() -> None:
    assert _extract_voyage("CLEANING / RESTITUTION AND GESTION", None) is None


def test_carrier_label_does_not_capture_payment_term_on_next_line() -> None:
    assert _extract_shipping_line(CLAUSE_PANEL_TEXT) is None


def test_booking_number_comes_from_bkg_label() -> None:
    assert _extract_booking_number(CLAUSE_PANEL_TEXT) == "MBKG2615710"


def test_party_with_street_words_is_dropped() -> None:
    name, address, contact = _gate_party(
        "MAMSHA STREET BULIDING NR 267/8",
        "(ELSULTAN TOWER) FLOOR NR 5 DEMURRAGE AND DETENTION SHALL BE CHARGED",
        "TEL: +2 (066) 3206804 - 3206807 RESERVATION THIS BILL OF OFFER LADING",
    )
    assert (name, address, contact) == (None, None, None)


def test_plausible_party_keeps_name_and_drops_clause_noise_from_address() -> None:
    name, address, contact = _gate_party(
        "MESCO MARINE & ENGINEERING SERVICE CO.",
        "PORT SAID - EGYPT AND BACK HEREOF AND IN THE CARRIERS APPLICABLE DEMURRAGE TARIFF",
        "TEL: +2 (066) 3206804 - 3206807",
    )
    assert name == "MESCO MARINE & ENGINEERING SERVICE CO."
    assert address is None
    assert contact == "TEL: +2 (066) 3206804 - 3206807"


def test_gaps_report_missing_core_fields() -> None:
    record = {"mesco_masterblno": "MEDMRPALY12907", "mesco_vessel": "MOLIVA", "mesco_origin": "MARPORT"}
    assert standard_master_bl_gaps(record) == ["mesco_shipper", "mesco_consignee", "mesco_destination"]


def test_comma_grouped_weight_is_not_scaled_down() -> None:
    assert _parse_float("7.616,000") == 7616.0
    assert normalize_numeric("7.616,000 KGS/GROSS") == "7616.000"
    assert normalize_numeric("7616.000 KGS") == "7616.000"


def test_booking_number_is_not_a_container() -> None:
    assert extract_containers_regex("BKG No. MBKG2615710") == []


def test_plain_container_with_valid_check_digit_is_found() -> None:
    containers = extract_containers_regex("CONTAINER CMAU5184230 SEAL 717093")
    assert [c["container_number"] for c in containers] == ["CMAU518423-0"]


def test_clause_text_is_not_a_vessel() -> None:
    vessel, _voyage, _port = extract_vessel_voyage_port_regex(
        "FREE TIME STARTING FROM BERTHING DAY OF VESSEL INCLUDING WEEKENDS AND HOLIDAYS"
    )
    assert vessel is None


def test_clause_consignee_and_address_are_rejected() -> None:
    assert _is_plausible_consignee_name("MAMSHA STREET BULIDING NR 267/8") is False
    assert sanitize_party_address("(ELSULTAN TOWER) FLOOR NR 5 DEMURRAGE AND DETENTION") is None

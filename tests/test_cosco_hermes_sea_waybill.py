"""COSCO sea waybill with a summary line (CMA CGM HERMES, 6502517160).

The first goods line carries an HS code glued to its weight ("853650 36.000KGS"),
and the vessel name contains a word without digits ("HERMES"). The direct parse must
read the totals from the container summary line, keep the vessel name, and hand an
incomplete parse to the LLM path instead of returning it.
"""

from pathlib import Path

from fastapi.testclient import TestClient

import app.api.routers.extract as extract_router
from app.infrastructure.pdf.parsers.pdf_sea_waybill import (
    parse_consolidation_sea_waybill,
    sea_waybill_gaps,
)
from main import app

HERMES_TEXT = (Path(__file__).parent / "test_fixtures" / "cosco_hermes_sea_waybill.txt").read_text(encoding="utf-8")


def test_totals_come_from_the_container_summary_line_not_the_first_goods_line():
    rec = parse_consolidation_sea_waybill(HERMES_TEXT)
    assert rec["cr401_totalpackages"] == 362
    assert rec["cr401_totalgrossweight"] == 25246.2
    assert rec["cr401_totalvolume"] == 63.708


def test_vessel_keeps_its_name_and_the_voyage_is_the_code_with_digits():
    rec = parse_consolidation_sea_waybill(HERMES_TEXT)
    assert rec["mesco_vessel"] == "CMA CGM HERMES"
    assert rec["mesco_voytruckno"] == "0BENXW1MA"


def test_parties_codes_dates_and_seal_are_read():
    rec = parse_consolidation_sea_waybill(HERMES_TEXT)
    assert rec["mesco_consignee"] == "MARINE AND ENGINEERING SERVICES CO. MESCO"
    assert rec["mesco_consigneeaddress"].startswith("8 PATRICE LUMUMBA ST")
    assert rec["mesco_notify1"] == "SAME AS CONSIGNEE"
    assert rec["mesco_shipperaddress"].endswith("SHANGHAI CHINA.")
    assert rec["mesco_hscode"] == "853650, 292419, 294190, 731814, 848180, 392690, 741980, 841231"
    assert rec["mesco_importerstaxno"] == "297923900"
    assert rec["mesco_dateofissue"] == "12.06.2026"
    assert rec["mesco_placeofissue"] == "SHANGHAI"
    assert rec["mesco_shippedonboarddate"] == "12.06.2026"
    assert rec["mesco_nooforgbls"] == "1"
    assert rec["containers"] == [
        {"container_number": "FFAU8133358", "seal_number": "CU090772", "container_type": "40HC"}
    ]
    assert "mesco_telexrelease" not in rec  # the document does not state a telex release


def test_complete_parse_has_no_gaps():
    assert sea_waybill_gaps(parse_consolidation_sea_waybill(HERMES_TEXT)) == []


def test_missing_consignee_is_reported_as_a_gap():
    without_consignee = HERMES_TEXT.replace("2. Consignee", "2. Shipper-ish")
    gaps = sea_waybill_gaps(parse_consolidation_sea_waybill(without_consignee))
    assert "mesco_consignee" in gaps


def test_extract_file_hands_an_incomplete_sea_waybill_to_the_llm_path(monkeypatch):
    without_consignee = HERMES_TEXT.replace("2. Consignee", "2. Shipper-ish")

    def fake_extract_text(file_bytes, filename):
        return {
            "method": "native",
            "text": without_consignee,
            "quality": {"native_char_count": len(without_consignee), "page_count": 2, "warnings": []},
        }

    def llm_path_reached(*args, **kwargs):
        raise RuntimeError("llm path reached")

    monkeypatch.setattr(extract_router, "extract_document_text_professionally", fake_extract_text)
    monkeypatch.setattr(extract_router, "parse_document_intelligently", llm_path_reached)
    monkeypatch.setattr(extract_router.audit_store, "start_upload", lambda **kwargs: None)
    monkeypatch.setattr(extract_router.audit_store, "finish_upload", lambda *a, **k: None)
    monkeypatch.setattr(extract_router.audit_store, "fail_upload", lambda *a, **k: None)

    body = TestClient(app).post(
        "/extract/file?post_to_dataverse=false",
        files={"file": ("cosco.pdf", b"%PDF-1.7\n", "application/pdf")},
    ).json()
    assert body["success"] is False
    assert "llm path reached" in body["error"]

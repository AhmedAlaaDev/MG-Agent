"""/extract/file must not return a direct master B/L parse that is missing core fields.

A combined-transport B/L whose party blocks sit beside a clause panel parses to a
partial record (no shipper, consignee, vessel or origin). The route has to hand
such a document to the LLM path instead of returning the stripped record.
"""

from fastapi.testclient import TestClient

import app.api.routers.extract as extract_router
from app.infrastructure.pdf.parsers.pdf_standard_master_bl import _extract_hs_codes
from main import app

PARTIAL_MASTER_TEXT = """
--- PAGE 1 ---
[VISUAL WORD ORDER]
BILL OF LADING FOR COMBINED TRANSPORT OR PORT TO PORT SHIPMENT
B/L No.
MEDMRPALY12907
BKG No. MBKG2615710
"CLEANING / RESTITUTION AND GESTION CHARGES OF THE CONTAINERS ON RECEIVERS ACCOUNT
DEMURRAGE AND DETENTION SHALL BE CHARGED ACCORDING TO THE TARIFF
OCEAN VESSEL
MOLIVA
VOYAGE NO
TES36S26
"""

GOODS_HS_TEXT = (
    "3 PALLETS - 2700 KG PROTECTIVE FILM HS CODE: 391990803019 NON STACKABLE "
    "PAPERBOARD TAG HS CODE: 4821.10.10.0000 / 5807.10.90.0000 / 8523.52.00.0000 / "
    "4821.10.90.0000 / 3926.90.97.9029 S/ CHECKPOINT "
    "6 PALLETS PARTS HS CODE 8474.90.90 NON STACKABLE "
    "Laboratory Cabinet HS CODE: 841989100000 PO#IT030-2026"
)


def test_extract_file_hands_partial_master_parse_to_the_llm_path(monkeypatch) -> None:
    def fake_extract_text(file_bytes, filename):
        return {
            "method": "native",
            "text": PARTIAL_MASTER_TEXT,
            "quality": {"native_char_count": len(PARTIAL_MASTER_TEXT), "page_count": 1, "warnings": []},
        }

    def llm_path_reached(*args, **kwargs):
        raise RuntimeError("llm path reached")

    monkeypatch.setattr(extract_router, "extract_document_text_professionally", fake_extract_text)
    monkeypatch.setattr(extract_router, "parse_document_intelligently", llm_path_reached)
    monkeypatch.setattr(extract_router.audit_store, "start_upload", lambda **kwargs: None)
    monkeypatch.setattr(extract_router.audit_store, "finish_upload", lambda *a, **k: None)
    monkeypatch.setattr(extract_router.audit_store, "fail_upload", lambda *a, **k: None)

    response = TestClient(app).post(
        "/extract/file?post_to_dataverse=false",
        files={"file": ("MBL.pdf", b"%PDF-1.7\n", "application/pdf")},
    )

    body = response.json()
    assert body["success"] is False
    assert "llm path reached" in body["error"]


def test_hs_codes_read_dotted_and_slash_separated_lists() -> None:
    assert _extract_hs_codes(GOODS_HS_TEXT) == (
        "391990803019, 482110100000, 580710900000, 852352000000, "
        "482110900000, 392690979029, 84749090, 841989100000"
    )


def test_hs_codes_still_read_a_plain_code() -> None:
    assert _extract_hs_codes("Gloves HS CODE: 401519000000 packed") == "401519000000"

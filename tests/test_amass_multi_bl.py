"""AMASS-style multi-B/L PDFs: grouping, parallel per-B/L reading, and the consignee read on their two-column form."""

import threading
import time

from app.application import amass_multi_bl
from app.application.amass_multi_bl import extract_amass_multi_bl_records
from app.application.pdf_bl_enrichment import _same_party, extract_consignee_block
from app.infrastructure.pdf.parsers.pdf_amass_multi_bl import detect_amass_multi_bl
from app.infrastructure.pdf.parsers.pdf_standard_master_bl import is_standard_master_bl

FACE = "Combined Transport Bill Of Lading\nAMASS FREIGHT INTERNATIONAL CO.,LTD.SHANGHAI\nLicense No.SMTC-NV01535\nB/L No. {bl}\n"


def _pdf(*pages: str) -> str:
    return "\n".join(f"--- PAGE {i} ---\n{text}" for i, text in enumerate(pages, start=1))


def test_groups_pages_by_bl_number_and_keeps_continuation_sheets_together():
    text = _pdf(
        FACE.format(bl="AMIGL260486829A"),
        FACE.format(bl="AMIGL260489488A"),
        "SEE ATTACHMENT\n" + FACE.format(bl="AMIGL260503623A"),
        "AMIGL260503623A\nB/L No.\nlist of goods",
        "108 DRUMS\nOTPU6657565/CX880591/40RH\nSHGF261002532F\n",
        "a sheet with no number at all",
    )
    groups = detect_amass_multi_bl(text)
    assert [(g.bl_number, g.pages) for g in groups] == [
        ("AMIGL260486829A", [1]),
        ("AMIGL260489488A", [2]),
        ("AMIGL260503623A", [3, 4]),
        ("SHGF261002532F", [5, 6]),
    ]


def test_a_container_number_is_not_a_bl_number():
    text = _pdf(FACE.format(bl="AMIGL260486829A") + "OTPU6657565", FACE.format(bl="AMIGL260489488A") + "OTPU6657565")
    assert [g.bl_number for g in detect_amass_multi_bl(text)] == ["AMIGL260486829A", "AMIGL260489488A"]


def test_not_detected_for_one_bl_or_other_layouts():
    assert detect_amass_multi_bl(_pdf(FACE.format(bl="AMIGL260486829A"), "continued sheet")) is None
    other = _pdf("Bill of Lading\nB/L No. MEDU1234567890\n", "Bill of Lading\nB/L No. MEDU9876543210\n")
    assert detect_amass_multi_bl(other) is None


def test_such_a_file_is_not_read_as_one_standard_master_bl():
    text = _pdf(FACE.format(bl="AMIGL260486829A"), FACE.format(bl="AMIGL260489488A"))
    assert is_standard_master_bl(text) is False


def test_each_bl_is_read_in_parallel_in_file_order_and_a_failure_keeps_the_others(monkeypatch):
    running, peak, lock = 0, 0, threading.Lock()

    def fake_llm(scoped_text, page_scope=False):
        nonlocal running, peak
        assert page_scope is True
        with lock:
            running += 1
            peak = max(peak, running)
        time.sleep(0.05)
        with lock:
            running -= 1
        if "AMIGL260489488A" in scoped_text:
            raise RuntimeError("model unavailable")
        number = "AMIGL260486829A" if "AMIGL260486829A" in scoped_text else "AMIGL260503446A"
        return {"records": [{"mesco_masterblno": number, "mesco_consigneenamecontactno": "X"}], "_llm_usage": {"total_tokens": 10, "calls": 1}}

    monkeypatch.setattr(amass_multi_bl, "extract_records_with_azure_openai", fake_llm)
    text = _pdf(
        FACE.format(bl="AMIGL260486829A"),
        FACE.format(bl="AMIGL260489488A"),
        FACE.format(bl="AMIGL260503446A"),
    )
    quality: dict = {}
    records, warnings = extract_amass_multi_bl_records(detect_amass_multi_bl(text), text, quality)

    assert peak > 1
    assert [r["mesco_masterblno"] for r in records] == ["AMIGL260486829A", "AMIGL260489488A", "AMIGL260503446A"]
    assert [r["source_page"] for r in records] == [1, 2, 3]
    assert records[1].get("mesco_consigneenamecontactno") is None
    assert len(warnings) == 1 and "AMIGL260489488A" in warnings[0]
    assert quality["amass_bl_count"] == 3 and quality["amass_unread_bl_count"] == 1


def test_number_of_originals_is_stored_as_digits(monkeypatch):
    answers = iter(["THREE", "ZERO (0)", "2", None])
    monkeypatch.setattr(
        amass_multi_bl,
        "extract_records_with_azure_openai",
        lambda text, page_scope=False: {"records": [{"mesco_nooforgbls": next(answers)}]},
    )
    text = _pdf(*(FACE.format(bl=f"AMIGL26048000{i}A") for i in range(4)))
    # The calls run in parallel, so the answers are not tied to a page; only the set of results matters.
    records, _ = extract_amass_multi_bl_records(detect_amass_multi_bl(text), text, {})
    assert sorted(str(r.get("mesco_nooforgbls")) for r in records) == ["0", "2", "3", "None"]


def test_the_models_bl_number_wins_only_when_it_is_printed_on_the_pages(monkeypatch):
    monkeypatch.setattr(
        amass_multi_bl,
        "extract_records_with_azure_openai",
        lambda text, page_scope=False: {"records": [{"mesco_masterblno": "WRONG000000"}]},
    )
    text = _pdf(FACE.format(bl="AMIGL260486829A"), FACE.format(bl="AMIGL260489488A"))
    records, _ = extract_amass_multi_bl_records(detect_amass_multi_bl(text), text, {})
    assert [r["mesco_masterblno"] for r in records] == ["AMIGL260486829A", "AMIGL260489488A"]


TWO_COLUMN_FORM = """[VISUAL WORD ORDER]
License No.SMTC-NV01535 B/L No. AMIGL260503446A
Shipper Export Reference
SHANGHAI STEP BY STEP TRADING CO.,LTD
ROOM 203,5TH BUILDING,NO.1158 ZHONGXIN
VAT:91310117MADGKPLM6M
Consignee(if'to Order' so indicate) Delivery Agent
AL TERIA FOR INDUSTRIAL AND AGRICULTURAL INVESTMENT MARINE AND ENGINEERING SERVICES COMPANY (MESCO)
ADD:25A ISMAIL MOHAMED ZAMALEK - CAIRO , EGYPT. ADDRESS 8 PATRICE LUMUMBA ST.BAB SHARQ-ALEXANDRIA-
Notify Party(No claim shall attach for failure to notify) Vessel and Voyage
SAME AS CONSIGNEE CMA CGM ARGON/PHX040W19
"""


def test_consignee_is_the_name_beside_the_delivery_agent_not_the_shipper():
    block = extract_consignee_block(TWO_COLUMN_FORM)
    assert block["name"] == "AL TERIA FOR INDUSTRIAL AND AGRICULTURAL INVESTMENT"


def test_same_party_ignores_case_and_punctuation():
    assert _same_party("Shanghai Step by Step Trading Co.,Ltd", "SHANGHAI STEP BY STEP TRADING CO., LTD")
    assert not _same_party("GHATWARY MEDICAL", "CHANGZHOU TEAMLONG MEDICAL POLYMER CO., LTD")
    assert not _same_party(None, None)

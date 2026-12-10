"""An LCL manifest with several House B/Ls under one Master must come out of /extract/file as ONE Master.

The review screen's per-Master switches (Hide Consignee, the MESCO/EURO alternation) only work when
every House of the manifest sits on the same Master card.
"""

import pytest
from fastapi.testclient import TestClient

import app.api.routers.extract as extract_router
from app.application.document_parser import IntelligentParseResult
from app.infrastructure.pdf.parsers.pdf_house_bl import is_standard_house_bl
from main import app

MASTER_BL = "MS121001"
HOUSE_BLS = ["TSTHBL1210011", "TSTHBL1210012", "TSTHBL1210013"]
HOUSE_LIST_KEY = "mesco_Operation_mesco_Operation_mesco_Operation"

CSV_MANIFEST = f"""CONSOLIDATED LCL CARGO MANIFEST,,,
MASTER B/L NO: {MASTER_BL},,,
HBL NO.,SHIPPER,CONSIGNEE,PKGS
{HOUSE_BLS[0]},ALPHA TRADING,BETA IMPORTS,10
{HOUSE_BLS[1]},GAMMA TRADING,DELTA FOODS,5
{HOUSE_BLS[2]},EPSILON TRADING,ZETA ENGINEERING,8
""".encode()


def _block_manifest(house_bls):
    blocks = "\n".join(
        f"HBL : {number}\nCNEE: Consignee {index}\n{index} PALLETS\nSTC\nSPARE PARTS\n"
        f"{index}00.5\nKGM\n{index}.5 CBM\nTSTU1234567\nPOL: Ningbo\nSeal No: 1234{index}\n"
        for index, number in enumerate(house_bls, start=1)
    )
    return (
        "--- PAGE 1 ---\n[BLOCK ORDER]\nCONSOLIDATED LCL CONTAINER MANIFEST\n"
        f"MASTER B/L\n{MASTER_BL}\nAlexandria, Egypt\n{blocks}"
    )


def _table_manifest(house_bls):
    rows = "\n".join(f"{number} REF{index} ALEXANDRIA 5 PLTS 900 4.5" for index, number in enumerate(house_bls))
    return (
        "--- PAGE 1 ---\n[VISUAL WORD ORDER]\nCARGO MANIFEST\n"
        f"M/BL NO.: {MASTER_BL} POD: ALEXANDRIA\nHBL R/O NO. DESTINATION PKG G.W. VOL\n{rows}\n"
    )


def _house_row(number, master=MASTER_BL):
    return {"mesco_houseblno": number, "mesco_masterblno": master, "cr401_totalpackages": 5}


def _no_audit(monkeypatch):
    monkeypatch.setattr(extract_router.audit_store, "start_upload", lambda **kwargs: None)
    monkeypatch.setattr(extract_router.audit_store, "finish_upload", lambda *a, **k: None)
    monkeypatch.setattr(extract_router.audit_store, "fail_upload", lambda *a, **k: None)


def _model_reads(monkeypatch, records, layout):
    def fake_parse(*args, **kwargs):
        return IntelligentParseResult(records=[dict(r) for r in records], document_layout=layout)

    monkeypatch.setattr(extract_router, "parse_document_intelligently", fake_parse)


def _upload(filename, content):
    response = TestClient(app).post(
        "/extract/file?post_to_dataverse=false",
        files={"file": (filename, content, "application/octet-stream")},
    )
    body = response.json()
    assert body["success"] is True, body.get("error")
    return body


def _master_cards(body):
    """(Master B/L, House B/Ls) of every Master card the review screen would show."""
    masters = body.get("records") or [body["data"]]
    return [
        (master.get("mesco_masterblno"), [house["mesco_masterblno"] for house in master.get(HOUSE_LIST_KEY) or []])
        for master in masters
    ]


@pytest.mark.parametrize("layout", ["manifest", "multi_bl_pages", "unknown"])
def test_csv_rows_under_one_master_become_one_master(monkeypatch, layout) -> None:
    _no_audit(monkeypatch)
    _model_reads(monkeypatch, [_house_row(number) for number in HOUSE_BLS], layout)

    body = _upload("lcl.csv", CSV_MANIFEST)

    assert _master_cards(body) == [(MASTER_BL, HOUSE_BLS)]


def test_master_row_beside_the_houses_is_not_a_second_card(monkeypatch) -> None:
    _no_audit(monkeypatch)
    records = [{"mesco_masterblno": MASTER_BL}] + [_house_row(number) for number in HOUSE_BLS]
    _model_reads(monkeypatch, records, "manifest")

    body = _upload("lcl.csv", CSV_MANIFEST)

    assert _master_cards(body) == [(MASTER_BL, HOUSE_BLS)]


def test_workbook_read_whole_keeps_one_master(monkeypatch) -> None:
    _no_audit(monkeypatch)
    monkeypatch.setattr(
        extract_router,
        "extract_document_text_professionally",
        lambda file_bytes, filename: {"text": "SHEET", "quality": {}, "records": [{}]},
    )
    monkeypatch.setattr(extract_router, "_should_use_gemini_workbook_llm", lambda records, raw_text: True)
    _model_reads(monkeypatch, [_house_row(number) for number in HOUSE_BLS], "multi_bl_pages")

    body = _upload("lcl.xlsx", b"PK")

    assert _master_cards(body) == [(MASTER_BL, HOUSE_BLS)]


def test_separate_master_bls_stay_separate(monkeypatch) -> None:
    _no_audit(monkeypatch)
    records = [_house_row(HOUSE_BLS[0], "MS121001"), _house_row(HOUSE_BLS[1], "MS121002")]
    _model_reads(monkeypatch, records, "multi_bl_pages")

    body = _upload("two.csv", CSV_MANIFEST)

    assert _master_cards(body) == [("MS121001", [HOUSE_BLS[0]]), ("MS121002", [HOUSE_BLS[1]])]


def test_rows_with_no_house_number_are_not_swallowed(monkeypatch) -> None:
    _no_audit(monkeypatch)
    records = [_house_row(HOUSE_BLS[0]), _house_row(HOUSE_BLS[1]), _house_row(None), _house_row(None)]
    _model_reads(monkeypatch, records, "unknown")

    body = _upload("lcl.csv", CSV_MANIFEST)

    assert len(_master_cards(body)) == 4


def _pdf_reads_as(monkeypatch, text):
    monkeypatch.setattr(
        extract_router,
        "extract_document_text_professionally",
        lambda file_bytes, filename: {"method": "native", "text": text, "quality": {}},
    )


def test_pdf_hbl_blocks_are_read_as_one_master(monkeypatch) -> None:
    _no_audit(monkeypatch)
    numbers = ["NAV26MU0001", "NAV26MU0002", "NAV26MU0003"]
    _pdf_reads_as(monkeypatch, _block_manifest(numbers))

    body = _upload("manifest.pdf", b"%PDF-1.7\n")

    assert _master_cards(body) == [(MASTER_BL, numbers)]
    assert body["extraction_quality"]["record_routing"]["policy"] == "pdf_cargo_manifest_hbl_blocks"


@pytest.mark.parametrize(
    "text",
    [_block_manifest(HOUSE_BLS), _table_manifest(HOUSE_BLS)],
    ids=["hbl_blocks_the_parser_cannot_read", "house_table"],
)
def test_pdf_manifest_of_several_houses_is_not_one_house_bl(monkeypatch, text) -> None:
    _no_audit(monkeypatch)
    _pdf_reads_as(monkeypatch, text)
    _model_reads(monkeypatch, [_house_row(number) for number in HOUSE_BLS], "manifest")

    body = _upload("manifest.pdf", b"%PDF-1.7\n")

    assert _master_cards(body) == [(MASTER_BL, HOUSE_BLS)]


def test_single_house_bl_stays_a_house_bl() -> None:
    text = (
        "HOUSE B/L\nHBL : TSTHBL1210011\nSAID TO CONTAIN: 5 PACKAGES\n"
        "The carrier files the cargo manifest. Ref TSTHBL1210011\n"
    )

    assert is_standard_house_bl(text) is True

"""Gemini reads the document first; OCR runs only when its evidence is needed, and its failure never blocks Gemini."""
import asyncio
import io

import fitz
import pytesseract
import pytest
from fastapi import UploadFile

from app.api.routers import extract as extract_router
from app.api.routers import invoices
from app.domain import ocr_cargo_fields
from app.infrastructure.observability.extraction_diagnostics import count_gemini_request, track_extraction
from app.infrastructure.pdf import ocr_extractor, pdf_extractor

INVOICE_TEXT = "INVOICE No. INV-1001\nVAT 297923900\nOcean freight USD 100.00\nTotal USD 100.00"


def _pdf(pages: list[str | None]) -> bytes:
    """A page with text gets a text layer; None makes a scanned page: an image and no text."""
    pdf = fitz.open()
    for text in pages:
        page = pdf.new_page(width=300, height=400)
        if text is None:
            pixmap = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 60, 80), False)
            pixmap.clear_with(200)
            page.insert_image(page.rect, pixmap=pixmap)
        else:
            page.insert_text((20, 40), text, fontsize=8)
    return pdf.tobytes()


def _upload(data: bytes, name: str = "invoices.pdf") -> UploadFile:
    return UploadFile(file=io.BytesIO(data), filename=name)


def _no_ocr(*_args, **_kwargs):
    raise AssertionError("OCR must not run")


def _invoice_read(reference, total="100.00", currency="USD"):
    return {
        "vendor_invoice_number": reference,
        "total_amount": total,
        "subtotal_amount": total,
        "tax_amount": "0.00",
        "currency": currency,
        "line_items": [{"service_description": "Ocean freight", "total_amount": total, "currency": currency}],
    }


@pytest.fixture
def review(monkeypatch):
    """Runs the review with Gemini page reads scripted per page and Dynamics stubbed out."""
    calls = {"page_reads": [], "ocr_reasons": []}

    async def no_references():
        return invoices._ReviewReferences(None, {}, [], None)

    async def no_matches(_client, documents):
        return {invoices._operation_match_key(document): {"status": "not_searched"} for document in documents}

    monkeypatch.setattr(invoices, "_load_review_references", no_references)
    monkeypatch.setattr(invoices, "_match_review_operations", no_matches)

    def run(data: bytes, reads: dict, ocr=_no_ocr):
        def read_pages(_file_bytes, pages, _filename):
            calls["page_reads"].append(pages)
            count_gemini_request()
            return dict(reads[tuple(pages)])

        monkeypatch.setattr(invoices, "_read_scanned_pages", read_pages)
        monkeypatch.setattr(invoices, "extract_document_text_professionally", ocr)
        response = asyncio.run(invoices.extract_invoice_documents(_upload(data)))
        return response, calls

    return run


# --- Text layer: no OCR when every page has one ---------------------------------------------------------------

def test_a_pdf_with_text_on_every_page_is_read_without_ocr(monkeypatch):
    monkeypatch.setattr(ocr_extractor, "ocr_pdf", _no_ocr)

    result = pdf_extractor.extract_pdf_text_layer(_pdf([INVOICE_TEXT, INVOICE_TEXT]))

    assert result["method"] == "native"
    assert result["quality"]["pages_without_text"] == []
    assert "INV-1001" in result["text"]


def test_scanned_pages_are_listed_not_ocred(monkeypatch):
    monkeypatch.setattr(ocr_extractor, "ocr_pdf", _no_ocr)

    partial = pdf_extractor.extract_pdf_text_layer(_pdf([INVOICE_TEXT, None]))
    scanned = pdf_extractor.extract_pdf_text_layer(_pdf([None, None]))

    assert (partial["method"], partial["quality"]["pages_without_text"]) == ("native_partial", [2])
    assert (scanned["method"], scanned["quality"]["pages_without_text"]) == ("no_text_layer", [1, 2])


# --- OCR failures never block Gemini ----------------------------------------------------------------------------

@pytest.mark.parametrize("failure", [
    pytesseract.TesseractNotFoundError(),
    RuntimeError("Tesseract process timeout"),
    pytesseract.TesseractError(1, "crash"),
])
def test_ocr_failure_on_a_scan_returns_no_text_instead_of_raising(monkeypatch, failure):
    def failing_ocr(*_args, **_kwargs):
        raise failure

    monkeypatch.setattr(ocr_extractor, "ocr_pdf", failing_ocr)

    result = pdf_extractor.extract_pdf_text_professionally(_pdf([None]))

    assert result["method"] == "native_no_ocr"
    assert result["text"] == ""
    assert result["quality"]["ocr_error"].startswith(type(failure).__name__)


def test_explicit_force_ocr_still_reports_an_ocr_failure(monkeypatch):
    def failing_ocr(*_args, **_kwargs):
        raise pytesseract.TesseractNotFoundError()

    monkeypatch.setattr(ocr_extractor, "ocr_pdf", failing_ocr)

    with pytest.raises(pytesseract.TesseractNotFoundError):
        pdf_extractor.extract_pdf_text_professionally(_pdf([None]), force_ocr=True)


def test_tesseract_calls_carry_a_timeout(monkeypatch):
    seen = {}

    def fake_image_to_string(_image, **kwargs):
        seen.update(kwargs)
        return ""

    monkeypatch.setattr(ocr_extractor.pytesseract, "image_to_string", fake_image_to_string)
    ocr_extractor._ocr_text(object(), psm=6)

    assert seen["timeout"] == ocr_extractor.TESSERACT_TIMEOUT_SECONDS > 0


def test_a_scanned_bl_reaches_gemini_when_ocr_is_unavailable(monkeypatch):
    def failing_ocr(*_args, **_kwargs):
        raise pytesseract.TesseractNotFoundError()

    seen = {}

    def fake_parse(raw_text, extracted, file_bytes=None, filename=None):
        seen.update(raw_text=raw_text, file_bytes=file_bytes)
        raise RuntimeError("stop after the hand-over to Gemini")

    monkeypatch.setattr(ocr_extractor, "ocr_pdf", failing_ocr)
    monkeypatch.setattr(extract_router, "parse_document_intelligently", fake_parse)
    data = _pdf([None])

    response = asyncio.run(extract_router._extract_file_inner_impl(
        _upload(data, "bl.pdf"), bl_type=extract_router.BlTypeQuery.master, post_to_dataverse=False, download=False,
    ))

    assert response.error != "No text extracted from file."
    assert seen == {"raw_text": pdf_extractor.PDF_WITHOUT_TEXT_PLACEHOLDER, "file_bytes": data}


def test_missing_tesseract_leaves_gross_weight_empty_and_renders_one_page(monkeypatch):
    rendered = []
    real_page_image = ocr_extractor._page_image

    def counting_page_image(page, dpi):
        rendered.append(page.number + 1)
        return real_page_image(page, 20)

    def missing_tesseract(*_args, **_kwargs):
        raise pytesseract.TesseractNotFoundError()

    monkeypatch.setattr(ocr_extractor, "_page_image", counting_page_image)
    monkeypatch.setattr(ocr_extractor, "_ocr_text", missing_tesseract)

    weight = ocr_cargo_fields.extract_gross_weight_from_page_pdf(_pdf([None, None, None]), 2, "no weight here")

    assert weight is None
    assert rendered == [2]


# --- Invoice review: Gemini-first boundaries ----------------------------------------------------------------------

def _ocr_of_pages(pages):
    """Fake OCR of a scan: one printed invoice per page, with the VAT and B/L the printed text gives."""
    def fake_ocr(*_args, **_kwargs):
        text = "\n\n".join(f"--- PAGE {page} ---\nPRINTED {page}" for page in pages)
        return {"method": "ocr", "text": text, "quality": {"page_count": len(pages), "ocr_summary": {"rotated_pages": []}}}
    return fake_ocr


def _printed_documents(text):
    """Deterministic rules on fake OCR text: the stable fields printed on each page."""
    pages = [int(page) for page in __import__("re").findall(r"--- PAGE (\d+) ---", text)]
    return [{
        "document_reference": f"PRINTED-{pages[0]}", "source_pages": pages, "vendor_vat_number": "297923900",
        "bill_of_lading": "GCHAM26070744", "container_number": "TEMU5391541", "payable_amount": "1.00",
        "payable_currency": None, "subtotal": None, "tax_amount": None, "charges": [], "warnings": [],
        "document_type": "vendor_invoice",
    }]


def test_a_scan_is_split_by_gemini_and_takes_printed_vat_and_bl_from_ocr(review, monkeypatch):
    reads = {
        (1,): {**_invoice_read("INV-1"), "vendor_vat_number": "533-537-096", "master_bl_number": "IM26080349"},
        (2,): _invoice_read("INV-2", "250.00", "EUR"),
        (3,): _invoice_read("INV-3"),
    }
    monkeypatch.setattr(invoices, "extract_financial_documents", _printed_documents)

    response, calls = review(_pdf([None, None, None]), reads, ocr=_ocr_of_pages([1, 2, 3]))

    assert response.success and response.extraction_method == "ocr+ai"
    assert [d["source_pages"] for d in response.documents] == [[1], [2], [3]]
    # Printed stable fields win over Gemini's; Gemini's amounts win over the printed text's.
    assert {d["vendor_vat_number"] for d in response.documents} == {"297923900"}
    assert {d["bill_of_lading"] for d in response.documents} == {"GCHAM26070744"}
    assert [d["payable_amount"] for d in response.documents] == ["100.00", "250.00", "100.00"]
    assert sorted(calls["page_reads"]) == [[1], [2], [3]]


def test_a_scan_without_ocr_keeps_gemini_documents_and_says_what_to_check(review, monkeypatch):
    def unavailable_ocr(*_args, **_kwargs):
        return {"method": "native_no_ocr", "text": "", "quality": {"ocr_error": "TesseractNotFoundError: missing"}}

    reads = {(1,): _invoice_read("INV-1"), (2,): _invoice_read("INV-2")}

    response, _calls = review(_pdf([None, None]), reads, ocr=unavailable_ocr)

    assert response.extraction_method == "ai"
    assert [d["document_reference"] for d in response.documents] == ["INV-1", "INV-2"]
    assert all(any("read by AI only" in w for w in d["warnings"]) for d in response.documents)


def test_pages_printing_one_reference_become_one_document_read_together(review, monkeypatch):
    reads = {(1,): _invoice_read("INV-7"), (2,): _invoice_read("INV 7"), (1, 2): _invoice_read("INV-7", "180.00")}
    monkeypatch.setattr(invoices, "extract_financial_documents", _printed_documents)

    response, calls = review(_pdf([None, None]), reads, ocr=_ocr_of_pages([1, 2]))

    assert [(d["source_pages"], d["payable_amount"]) for d in response.documents] == [([1, 2], "180.00")]
    assert sorted(calls["page_reads"]) == [[1], [1, 2], [2]]


def test_printed_text_reading_as_several_documents_is_flagged_not_merged(review, monkeypatch):
    reads = {(1,): _invoice_read("INV-1")}
    monkeypatch.setattr(invoices, "extract_financial_documents", lambda text: _printed_documents(text) * 2)

    response, _calls = review(_pdf([None]), reads, ocr=_ocr_of_pages([1]))

    assert [d["document_reference"] for d in response.documents] == ["INV-1"]
    assert any("several documents" in w for w in response.documents[0]["warnings"])


@pytest.mark.parametrize("reads, reason", [
    ({(1,): _invoice_read("INV-1"), (2,): _invoice_read(None)}, "document_boundaries_ambiguous"),
    ({(1,): _invoice_read("A"), (2,): _invoice_read("B"), (3,): _invoice_read("A")}, "document_boundaries_ambiguous"),
    ({(1,): {**_invoice_read("INV-1"), "total_amount": "999.00"}}, "required_fields_missing"),
])
def test_uncertain_gemini_boundaries_fall_back_to_ocr_reusing_the_page_reads(review, monkeypatch, reads, reason):
    pages = sorted(page for key in reads for page in key)
    reasons = []

    def fake_ocr(*_args, **_kwargs):
        return {"method": "ocr", "text": "OCR TEXT", "quality": {"page_count": len(pages)}}

    def ocr_documents(text):
        assert text == "OCR TEXT"
        return [{"document_reference": f"OCR-{page}", "source_pages": [page], "charges": [], "warnings": []} for page in pages]

    monkeypatch.setattr(invoices, "note_ocr_reason", reasons.append)
    monkeypatch.setattr(invoices, "extract_financial_documents", ocr_documents)

    response, calls = review(_pdf([None] * len(pages)), reads, ocr=fake_ocr)

    assert reasons == [reason]
    assert [d["source_pages"] for d in response.documents] == [[page] for page in pages]
    # Gemini read each page once; the OCR path reused those reads instead of calling again.
    assert sorted(calls["page_reads"]) == [[page] for page in pages]


def test_review_of_a_text_pdf_runs_no_ocr(review, monkeypatch):
    monkeypatch.setattr(ocr_extractor, "ocr_pdf", _no_ocr)
    monkeypatch.setattr(invoices, "extract_financial_documents", lambda text: [{
        "document_reference": "INV-1001", "source_pages": [1], "charges": [], "warnings": [],
        "vendor_vat_number": "297923900", "payable_currency": "USD", "subtotal": "100.00", "tax_amount": "0.00",
        "payable_amount": "100.00",
    }] if "INV-1001" in text else [])
    monkeypatch.setattr(invoices, "_financial_document_needs_ai", lambda _document: False)

    response, _calls = review(_pdf([INVOICE_TEXT]), {})

    assert [d["document_reference"] for d in response.documents] == ["INV-1001"]


# --- Diagnostics ----------------------------------------------------------------------------------------------

def test_diagnostics_count_gemini_requests_made_in_pool_threads():
    from concurrent.futures import ThreadPoolExecutor

    from app.infrastructure.observability.extraction_diagnostics import note_ocr_reason, submit_in_context

    with track_extraction() as diagnostics, ThreadPoolExecutor(2) as pool:
        for future in [submit_in_context(pool, count_gemini_request) for _ in range(3)]:
            future.result()
        note_ocr_reason("required_field_missing:total_amount")

    snapshot = diagnostics.snapshot()
    assert snapshot["gemini_requests"] == 3
    assert snapshot["ocr_used"] is False
    assert snapshot["ocr_fallback_reason"] == "required_field_missing:total_amount"
    assert set(snapshot) == {"method", "ocr_used", "ocr_runs", "ocr_fallback_reason", "gemini_requests", "duration_ms"}


# --- Single and multi-invoice routes: OCR only for scanned pages ---------------------------------------------------

def test_invoice_text_ocrs_only_a_pdf_with_scanned_pages(monkeypatch):
    ocr_calls = []

    def fake_ocr(*_args, **_kwargs):
        ocr_calls.append(1)
        return {"method": "ocr", "text": "OCR TEXT"}

    monkeypatch.setattr(invoices, "extract_document_text_professionally", fake_ocr)

    assert invoices._invoice_text(_pdf([INVOICE_TEXT]), "a.pdf")["method"] == "native"
    assert ocr_calls == []
    assert invoices._invoice_text(_pdf([INVOICE_TEXT, None]), "a.pdf")["text"] == "OCR TEXT"
    assert invoices._invoice_text(_pdf([None]), "a.pdf")["text"] == "OCR TEXT"
    assert ocr_calls == [1, 1]


def test_a_text_pdf_without_known_boundaries_goes_to_gemini_whole_not_to_ocr(review, monkeypatch):
    monkeypatch.setattr(ocr_extractor, "ocr_pdf", _no_ocr)
    monkeypatch.setattr(invoices, "extract_financial_documents", lambda _text: [])
    seen = {}

    def whole_document_read(text, file_bytes=None, filename=None):
        seen["text"] = text
        return _invoice_read("INV-1001")

    from app.infrastructure.ai import ai_extractor

    monkeypatch.setattr(ai_extractor, "extract_invoice_with_llm", whole_document_read)

    response, _calls = review(_pdf([INVOICE_TEXT]), {})

    assert "INV-1001" in seen["text"]
    assert response.extraction_method == "ai"
    assert [d["document_reference"] for d in response.documents] == ["INV-1001"]
    assert response.warnings == ["Document boundaries were not detected; the AI result is shown as one document."]


def test_a_receipt_with_the_invoices_vendor_and_total_is_kept_and_flagged(review, monkeypatch):
    receipt = {**_invoice_read("P/ALEX/4238", "342.00", "EGP"), "vendor_vat_number": "297923900"}
    invoice = {**_invoice_read("15441", "342.00", "EGP"), "vendor_vat_number": "297-923-900"}
    other = {**_invoice_read("WRH 08345", "342.00", "EGP"), "vendor_vat_number": "331548763"}

    response, _calls = review(_pdf([None, None, None]), {(1,): receipt, (2,): invoice, (3,): other}, ocr=lambda *_a, **_k: {
        "method": "native_no_ocr", "text": "", "quality": {}})

    assert [d["document_reference"] for d in response.documents] == ["P/ALEX/4238", "15441", "WRH 08345"]
    flagged = [d["document_reference"] for d in response.documents if any("Post only one" in w for w in d["warnings"])]
    assert flagged == ["15441"]


@pytest.mark.parametrize("line, currency", [
    ("Only (eight thousand four hundred seventeen) LE 8416.79", "EGP"),
    ("Only (three hundred forty two) L.E", "EGP"),
    ("Only two hundred twenty Euros", "EUR"),
    ("Only the sale of goods", None),
])
def test_amount_in_words_reads_the_printed_egyptian_pound_abbreviation(line, currency):
    assert invoices._printed_amount_words_currency(f"--- PAGE 1 ---\n{line}", [1]) == currency

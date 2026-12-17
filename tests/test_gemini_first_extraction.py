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

def test_a_scan_of_three_invoices_is_split_by_gemini_without_ocr(review):
    reads = {(1,): _invoice_read("INV-1"), (2,): _invoice_read("INV-2", "250.00", "EUR"), (3,): _invoice_read("INV-3")}

    response, calls = review(_pdf([None, None, None]), reads)

    assert response.success and response.extraction_method == "ai"
    assert [(d["document_reference"], d["source_pages"]) for d in response.documents] == [
        ("INV-1", [1]), ("INV-2", [2]), ("INV-3", [3]),
    ]
    assert [d["payable_amount"] for d in response.documents] == ["100.00", "250.00", "100.00"]
    assert [d["payable_currency"] for d in response.documents] == ["USD", "EUR", "USD"]
    assert sorted(calls["page_reads"]) == [[1], [2], [3]]


def test_pages_printing_one_reference_become_one_document_read_together(review):
    reads = {(1,): _invoice_read("INV-7"), (2,): _invoice_read("INV 7"), (1, 2): _invoice_read("INV-7", "180.00")}

    response, calls = review(_pdf([None, None]), reads)

    assert [(d["document_reference"], d["source_pages"], d["payable_amount"]) for d in response.documents] == [
        ("INV-7", [1, 2], "180.00"),
    ]
    assert sorted(calls["page_reads"]) == [[1], [1, 2], [2]]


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


# --- Single and multi-invoice routes: OCR only for a scan Gemini could not complete ------------------------------

def test_invoice_ocr_runs_only_for_scanned_pages_with_a_missing_field(monkeypatch):
    ocr_calls = []
    monkeypatch.setattr(invoices, "extract_document_text_professionally", lambda *_a, **_k: ocr_calls.append(1) or {"text": "OCR TEXT"})
    complete = _invoice_read("INV-1")

    text_pdf = {"method": "native"}
    scanned = {"method": "no_text_layer"}

    assert invoices._ocr_text_for_missing_fields(b"%PDF", "a.pdf", text_pdf, invoices._missing_invoice_field({})) is None
    assert invoices._ocr_text_for_missing_fields(b"%PDF", "a.pdf", scanned, invoices._missing_invoice_field(complete)) is None
    assert ocr_calls == []
    missing_total = {**complete, "total_amount": None}
    assert invoices._ocr_text_for_missing_fields(b"%PDF", "a.pdf", scanned, invoices._missing_invoice_field(missing_total)) == "OCR TEXT"
    assert ocr_calls == [1]


def test_multi_invoice_needs_an_invoice_number_and_grouped_lines():
    assert invoices._missing_multi_invoice_field({"vendor_invoice_number": "D 1", "groups": [{"line_items": [{}]}]}) is None
    assert invoices._missing_multi_invoice_field({"vendor_invoice_number": "D 1", "groups": [{"line_items": []}]}) == "line_items"
    assert invoices._missing_multi_invoice_field({"groups": [{"line_items": [{}]}]}) == "invoice_number"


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

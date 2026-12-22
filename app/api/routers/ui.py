"""Static HTML explorer pages."""

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

from app.core.paths import read_web_page

router = APIRouter()

@router.get("/", response_class=HTMLResponse)
async def root() -> str:
    return """
    <!doctype html>
    <html>
    <head>
      <meta charset="utf-8">
      <title>B/L Extractor</title>
      <style>
        body{font-family:Arial,sans-serif;margin:40px;max-width:900px}
        input,button{font-size:16px;padding:8px;margin:6px 0}
        pre{white-space:pre-wrap;background:#f7f7f7;padding:16px;border-radius:8px}
      </style>
    </head>
    <body>
      <h1>B/L Extractor v4.0</h1>
      <p>FastAPI service for extracting Bill of Lading data from PDF and Excel files.</p>
      <h2>Gemini AI Extractor</h2>
      <p>Server-side Gemini API extraction is used for all uploaded documents.</p>
      <form action="/docs" method="get">
        <button type="submit">Open API Docs</button>
      </form>
      <h2>Quick Test</h2>
      <form action="/extract/file" method="post" enctype="multipart/form-data">
        <input type="file" name="file" accept=".pdf,.xlsx,.xls,.csv" required>
        <button type="submit">Extract B/L</button>
      </form>
      <h2>Invoice Review</h2>
      <p><a href="/invoice">Open invoice upload and review</a> (dry-run extraction, editable results, and explicit Dynamics posting).</p>
      <p><a href="/invoices/storage">Open SACO / Globelink storage invoices</a> (choose the vendor; Arabic and English PDFs).</p>
      <h2>Tariff Calculator</h2>
      <p><a href="/tariffs/test">Open tariff calculator</a> (editable SACO and GLOBELINK rates, inputs, and charge breakdown).</p>
      <h2>Batch PDF Test</h2>
      <p><a href="/test/pdf">Open batch upload page</a> (multipart form, multiple PDFs, no Dataverse).</p>
      <h2>Audit</h2>
      <p><a href="/audit">Open upload audit dashboard</a> (live upload log, saved files, and responses).</p>
    </body>
    </html>
    """


@router.get("/invoice", response_class=HTMLResponse, include_in_schema=False)
async def invoice_review_page() -> str:
    """Serve the invoice upload, dry-run review, and posting page."""
    try:
        return read_web_page("invoice_review.html")
    except FileNotFoundError:
        return """
        <!doctype html>
        <html><body>
          <h1>Invoice review is not available</h1>
          <p>The invoice_review.html file was not found on this deployment.</p>
        </body></html>
        """


@router.get("/invoices/storage", response_class=HTMLResponse, include_in_schema=False)
async def storage_invoice_page() -> str:
    """Serve the SACO / Globelink storage-invoice chooser."""
    try:
        return read_web_page("vendor_storage_invoice.html")
    except FileNotFoundError:
        return """
        <!doctype html>
        <html><body>
          <h1>Storage invoice upload is not available</h1>
          <p>The vendor_storage_invoice.html file was not found on this deployment.</p>
        </body></html>
        """


@router.get("/tariffs/test", response_class=HTMLResponse, include_in_schema=False)
async def tariff_test_page() -> str:
    """Serve the interactive SACO and GLOBELINK tariff calculator."""
    try:
        return read_web_page("tariff_test.html")
    except FileNotFoundError:
        return """
        <!doctype html>
        <html><body>
          <h1>Tariff calculator is not available</h1>
          <p>The tariff_test.html file was not found on this deployment.</p>
        </body></html>
        """


@router.get("/audit", response_class=HTMLResponse, include_in_schema=False)
async def upload_audit_page() -> str:
    """Serve the realtime upload audit dashboard."""
    try:
        return read_web_page("audit_view.html")
    except FileNotFoundError:
        return """
        <!doctype html>
        <html>
        <body>
          <h1>Upload audit dashboard is not available</h1>
          <p>The audit_view.html file was not found on this deployment.</p>
        </body>
        </html>
        """


@router.get("/observability", response_class=HTMLResponse, include_in_schema=False)
async def observability_page() -> str:
    """Serve the live runtime status dashboard."""
    try:
        return read_web_page("observability.html")
    except FileNotFoundError:
        return "<h1>observability.html not found</h1>"


@router.get("/test/pdf", response_class=HTMLResponse, include_in_schema=False)
async def test_pdf_upload_page() -> str:
    """Batch PDF review page: every extracted B/L field is editable before export."""
    try:
        return read_web_page("pdf_batch_test.html")
    except FileNotFoundError:
        return "<h1>pdf_batch_test.html not found</h1>"


@router.get("/operation", response_class=HTMLResponse, include_in_schema=False)
async def operation_view_page() -> str:
    """Serve the operation review page that mirrors the Dynamics operation form."""
    try:
        return read_web_page("operation_view.html")
    except FileNotFoundError:
        return "<h1>operation_view.html not found</h1>"

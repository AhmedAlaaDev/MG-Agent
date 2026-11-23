"""RCL Sales: the canonical public API for FAR137 extraction and submission.

POST /api/rcl-sales/extract  Extract one or more RCL FAR137 invoices and generate all Sales Line Candidates.
                             Nothing is written. One PDF returns the single-invoice response. Several PDFs
                             return a batch response with one ordered result per file. With review=true, a
                             document that is read but does not validate is returned for review only.
POST /api/rcl-sales/submit   Validate and forward an eligible RCL invoice using the existing backend contract.

The legacy path /extract/invoice/rcl-import/submit is a hidden alias of the same submit workflow. It is
not shown in OpenAPI. Its earlier exchange-based gate and its forwarding of the PDF exchange rate are gone:
it now applies the same gates as the canonical route.

Both routes accept PDFs only. The printed Exch. Rate is ignored for every RCL Sales amount.
"""

from __future__ import annotations

import asyncio
import hashlib

from fastapi import APIRouter, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse

from app.api.rcl_upload_guard import TICKET_SCOPE_KEY
from app.api.routers.rcl_invoices import forward_stage_request
from app.application.rcl_admission import AdmissionRejected
from app.application.rcl_invoice_contract import build_failure_envelope, build_submission_rejection
from app.application.rcl_nestjs_contract import backend_gaps, build_stage_request
from app.application.rcl_sales import build_rcl_sales_extraction
from app.core.config import settings
from app.domain.rules.rcl_sales_financials import STATUS_RECONCILED
from app.infrastructure.pdf.parsers.pdf_rcl_import_invoice import (
    MAX_PDF_BYTES,
    RclInvoiceParseError,
    parse_rcl_import_invoice_pdf,
)
from app.infrastructure.pdf.rcl_extraction_worker import extract_in_pool

router = APIRouter(prefix="/api/rcl-sales", tags=["RCL Sales"])
# Hidden alias routes for existing callers. Excluded from OpenAPI.
legacy_router = APIRouter()

_UNSUPPORTED_TEMPLATE_CODES = frozenset({"UNSUPPORTED_RCL_INVOICE_TEMPLATE", "UNSUPPORTED_PAGE_COUNT"})
_OPERATIONAL_STATUS = {"DOCUMENT_TIMEOUT": 504, "EXTRACTION_UNAVAILABLE": 503}
AUTHORIZATION_REQUIRED = "AUTHORIZATION_REQUIRED"


class _Rejected(Exception):
    """A file or request refused before extraction. Carries the HTTP status and JSON body to send."""

    def __init__(self, status: int, body: dict) -> None:
        super().__init__(status)
        self.status = status
        self.body = body


def _plain(status: int, code: str, message: str) -> _Rejected:
    body = {"success": False, "error": {"code": code, "message": message}, "errors": [], "warnings": []}
    return _Rejected(status, body)


def _rejection(code: str, message: str) -> _Rejected:
    status, body = build_failure_envelope([{"code": code, "message": message}])
    return _Rejected(status, body)


def _unsupported_template() -> _Rejected:
    return _plain(
        422,
        "UNSUPPORTED_TEMPLATE",
        "The PDF is not an RCL FAR137 INVOICE REPORT V.1.2 invoice.",
    )


def _parse_rejection(code: str, message: str) -> _Rejected:
    if code in _UNSUPPORTED_TEMPLATE_CODES:
        return _unsupported_template()
    return _rejection(code, message)


async def _read_pdf_bytes(file: UploadFile) -> bytes:
    """Read one upload and check its name, size and signature. Raises _Rejected."""
    if not str(file.filename or "").lower().endswith(".pdf"):
        raise _rejection("NOT_A_PDF", "RCL invoices must be PDF files.")
    data = await file.read(MAX_PDF_BYTES + 1)
    if not data:
        raise _rejection("EMPTY_FILE", "The uploaded file is empty.")
    if len(data) > MAX_PDF_BYTES:
        raise _rejection("FILE_TOO_LARGE", "The PDF exceeds the maximum upload size.")
    if not data.startswith(b"%PDF-"):
        raise _rejection("NOT_A_PDF", "The file is not a PDF.")
    return data


def _parse_bytes(data: bytes) -> dict:
    """Parse in the calling process. Used only by the submit workflow."""
    try:
        return parse_rcl_import_invoice_pdf(data)
    except RclInvoiceParseError as exc:
        raise _parse_rejection(exc.code, exc.message) from None
    except Exception:  # malformed input must never expose a stack trace
        raise _rejection("MALFORMED_PDF", "The PDF could not be read.") from None


async def _read_invoice(file: UploadFile) -> tuple[bytes, dict] | JSONResponse:
    """Read and parse one upload for submission. Returns (bytes, parsed payload), or the JSON error to send."""
    try:
        data = await _read_pdf_bytes(file)
        return data, _parse_bytes(data)
    except _Rejected as rejected:
        return JSONResponse(status_code=rejected.status, content=rejected.body)


def _extraction_body(result: dict, review: bool) -> tuple[int, dict]:
    if result["validation"]["ok"]:
        return 200, {"success": True, "data": result}
    if review:
        return 200, _review_body(result)
    return build_failure_envelope(result["validation"]["errors"], result["validation"]["warnings"])


def _review_body(result: dict) -> dict:
    """A read document that does not validate. Returned for review only: nothing is ready for creation."""
    review = {
        **result,
        "readyForSalesLines": False,
        "reviewOnly": True,
        "salesLineCandidates": [{**candidate, "validated": False} for candidate in result["salesLineCandidates"]],
    }
    return {
        "success": False,
        "reviewMode": True,
        "error": {
            "code": "VALIDATION_FAILED_REVIEW_ONLY",
            "message": "The invoice was read but does not validate. Do not create records from this response.",
        },
        "data": review,
    }


def _worker_failure(outcome: dict) -> tuple[int, dict]:
    code = outcome["code"]
    if code in _OPERATIONAL_STATUS:
        return _OPERATIONAL_STATUS[code], _plain(_OPERATIONAL_STATUS[code], code, outcome["message"]).body
    rejected = _parse_rejection(code, outcome["message"])
    return rejected.status, rejected.body


async def _outcome(data: bytes | None, rejection: _Rejected | None, review: bool) -> tuple[int, dict]:
    """The response for one file. Each file is isolated: a failure here does not affect the others."""
    if rejection is not None:
        return rejection.status, rejection.body
    extracted = await extract_in_pool(data)
    if not extracted["ok"]:
        return _worker_failure(extracted)
    result = build_rcl_sales_extraction(extracted["payload"], file_sha256=hashlib.sha256(data).hexdigest())
    return _extraction_body(result, review)


async def _read_documents(uploads: list[UploadFile]) -> list[tuple[bytes | None, _Rejected | None]]:
    """Read every upload in order. A bad file is recorded for that file; a batch over the byte limit is refused."""
    slots: list[tuple[bytes | None, _Rejected | None]] = []
    total = 0
    for upload in uploads:
        try:
            data = await _read_pdf_bytes(upload)
        except _Rejected as rejected:
            slots.append((None, rejected))
            continue
        total += len(data)
        if total > settings.rcl_batch_max_total_bytes:
            raise _plain(
                413,
                "BATCH_TOO_LARGE",
                f"The PDFs in one request may total at most {settings.rcl_batch_max_total_bytes} bytes.",
            )
        slots.append((data, None))
    return slots


def _batch_body(uploads: list[UploadFile], outcomes: list[tuple[int, dict]]) -> dict:
    results = []
    for index, (upload, (status, body)) in enumerate(zip(uploads, outcomes)):
        results.append(
            {
                "index": index,
                "filename": upload.filename,
                "success": bool(body.get("success")),
                "status": status,
                "data": body.get("data"),
                "error": body.get("error"),
            }
        )
    succeeded = sum(1 for item in results if item["success"])
    return {
        "success": succeeded == len(results),
        "mode": "batch",
        "summary": {
            "filesReceived": len(results),
            "filesSucceeded": succeeded,
            "filesFailed": len(results) - succeeded,
            "invoicesExtracted": succeeded,
            "salesLineCandidates": sum(
                len(item["data"]["salesLineCandidates"]) for item in results if item["success"]
            ),
        },
        "results": results,
    }


def _request_width() -> int:
    """Documents one request may have in the parse pool at once. Bounded by the worker count."""
    return max(1, settings.rcl_extract_workers)


async def _run_extraction(uploads: list[UploadFile], review: bool) -> JSONResponse:
    slots = await _read_documents(uploads)
    # At most _request_width() documents of this request are in the pool at once. A large batch therefore cannot
    # queue ahead of every other request, and the document budget reserved for it stays small.
    gate = asyncio.Semaphore(_request_width())

    async def one(data: bytes | None, rejection: _Rejected | None) -> tuple[int, dict]:
        if rejection is not None:
            return rejection.status, rejection.body
        async with gate:
            return await _outcome(data, None, review)

    outcomes = await asyncio.gather(*(one(data, rejection) for data, rejection in slots))
    if len(uploads) == 1:
        status, body = outcomes[0]
        return JSONResponse(status_code=status, content=body)
    return JSONResponse(status_code=200, content=_batch_body(uploads, outcomes))


def _unverified() -> JSONResponse:
    body = {
        "success": False,
        "error": {"code": AUTHORIZATION_REQUIRED, "message": "Send a Dynamics Bearer token."},
        "errors": [],
        "warnings": [],
    }
    return JSONResponse(status_code=401, content=body, headers={"WWW-Authenticate": 'Bearer realm="rcl-sales"'})


def _admission_response(rejected: AdmissionRejected) -> JSONResponse:
    body = {
        "success": False,
        "error": {"code": rejected.code, "message": rejected.message},
        "errors": [],
        "warnings": [],
    }
    return JSONResponse(
        status_code=rejected.status_code,
        content=body,
        headers={"Retry-After": str(rejected.retry_after)},
    )


async def _submit(file: UploadFile, authorization: str | None) -> JSONResponse:
    """The one submission workflow. Every gate runs here, in this order, before anything is sent."""
    if not authorization or not authorization.strip():
        raise HTTPException(
            status_code=401,
            detail={"code": AUTHORIZATION_REQUIRED, "message": "Send Ticket or Bearer credentials."},
        )
    base_url = (settings.rcl_backend_base_url or "").strip().rstrip("/")
    if not base_url:
        raise HTTPException(
            status_code=503,
            detail={"code": "RCL_BACKEND_NOT_CONFIGURED", "message": "RCL_BACKEND_BASE_URL is not set."},
        )
    read = await _read_invoice(file)
    if isinstance(read, JSONResponse):
        return read
    data, payload = read
    result = build_rcl_sales_extraction(payload, file_sha256=hashlib.sha256(data).hexdigest())
    if not result["validation"]["ok"]:
        status, body = build_failure_envelope(result["validation"]["errors"], result["validation"]["warnings"])
        return JSONResponse(status_code=status, content=body)
    if result["financialReconciliation"]["status"] != STATUS_RECONCILED:
        status, body = build_submission_rejection(
            {"invoiceNumber": result["invoice"]["number"], "financialReconciliation": result["financialReconciliation"]}
        )
        return JSONResponse(status_code=status, content=body)
    gaps = backend_gaps(result)
    if gaps:
        # A known backend limit makes safe creation impossible. Nothing is sent, and no value is invented.
        return JSONResponse(
            status_code=422,
            content={
                "success": False,
                "error": {
                    "code": "BACKEND_COMPATIBILITY_BLOCKER",
                    "message": "The staging backend cannot safely accept this invoice. Nothing was sent.",
                    "invoiceNumber": result["invoice"]["number"],
                    "financialStatus": result["financialReconciliation"]["status"],
                },
                "blockers": gaps,
            },
        )
    body = build_stage_request(payload, file_sha256=result["source"]["fileSha256"])
    return await forward_stage_request(base_url, body, authorization)


@router.post(
    "/extract",
    summary="Extract RCL Sales Invoice",
    description="Extract an RCL FAR137 invoice and generate all Sales Line Candidates without financial writes.",
)
async def extract_rcl_sales(
    request: Request,
    file: list[UploadFile] = File(
        ...,
        description="One or more RCL FAR137 INVOICE REPORT V.1.2 PDFs. Repeat the field to send several files.",
    ),
    review: bool = Form(
        False,
        description="true: when an invoice is read but does not validate, return it for review only (200, reviewMode).",
    ),
) -> JSONResponse:
    uploads = list(file)
    if len(uploads) > settings.rcl_batch_max_files:
        rejected = _plain(
            422,
            "TOO_MANY_FILES",
            f"A request may contain at most {settings.rcl_batch_max_files} PDFs.",
        )
        return JSONResponse(status_code=rejected.status, content=rejected.body)
    # The upload guard verifies the caller and takes the ticket before the body is read. Without a ticket the
    # request is not verified, so it is refused.
    ticket = request.scope.get(TICKET_SCOPE_KEY)
    if ticket is None:
        return _unverified()
    try:
        ticket.reserve_documents(min(len(uploads), _request_width()))
        return await _run_extraction(uploads, review)
    except AdmissionRejected as rejected:
        return _admission_response(rejected)
    except _Rejected as rejected:
        return JSONResponse(status_code=rejected.status, content=rejected.body)


@router.post(
    "/submit",
    summary="Submit RCL Sales Invoice",
    description="Validate and forward an eligible RCL invoice using the existing backend contract.",
)
async def submit_rcl_sales(
    file: UploadFile = File(..., description="RCL FAR137 INVOICE REPORT V.1.2 PDF"),
    authorization: str | None = Header(default=None),
) -> JSONResponse:
    return await _submit(file, authorization)


@legacy_router.post("/extract/invoice/rcl-import/submit", include_in_schema=False)
async def submit_rcl_import_legacy(
    file: UploadFile = File(..., description="RCL FAR137 INVOICE REPORT V.1.2 PDF"),
    authorization: str | None = Header(default=None),
) -> JSONResponse:
    """Hidden alias of the canonical submit workflow, kept for existing callers."""
    return await _submit(file, authorization)

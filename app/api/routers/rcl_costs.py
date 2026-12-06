"""RCL Costs: POST /api/rcl-costs/extract for DP World Sokhna cost invoices.

Extraction only. Nothing is written to Dynamics or to any other system. Caller verification, the size limit and
per-user admission are done before this route runs, by app/api/rcl_upload_guard.py, with the same Dynamics check as
the RCL Sales routes. This route refuses a request that reached it without that ticket.
"""

from __future__ import annotations

import asyncio
import hashlib
from typing import Any

from fastapi import APIRouter, File, Request, UploadFile
from fastapi.responses import JSONResponse

from app.api.rcl_upload_guard import TICKET_SCOPE_KEY
from app.application import rcl_costs
from app.application.rcl_admission import AdmissionRejected
from app.core.config import settings
from app.infrastructure.pdf.parsers.pdf_rcl_import_invoice import MAX_PDF_BYTES
from app.infrastructure.pdf.rcl_extraction_worker import extract_cost_in_pool

router = APIRouter(prefix="/api/rcl-costs", tags=["RCL Costs"])


def _error(code: str, message: str) -> dict[str, Any]:
    return {"code": code, "message": message}


def _request_width() -> int:
    return max(1, settings.rcl_extract_workers)


async def _read(upload: UploadFile) -> tuple[bytes | None, dict[str, Any] | None]:
    if not str(upload.filename or "").lower().endswith(".pdf"):
        return None, _error("NOT_A_PDF", "DP World cost invoices must be PDF files.")
    data = await upload.read(MAX_PDF_BYTES + 1)
    if not data:
        return None, _error("EMPTY_FILE", "The uploaded file is empty.")
    if len(data) > MAX_PDF_BYTES:
        return None, _error("FILE_TOO_LARGE", "The PDF exceeds the maximum upload size.")
    if not data.startswith(b"%PDF-"):
        return None, _error("NOT_A_PDF", "The file is not a PDF.")
    return data, None


def _file_entry(index: int, filename: str | None, file_sha256: str | None,
                invoices: list[dict[str, Any]], error: dict[str, Any] | None) -> dict[str, Any]:
    return {
        "index": index,
        "filename": filename,
        "success": error is None,
        "fileSha256": file_sha256,
        "invoices": invoices,
        "error": error,
    }


@router.post(
    "/extract",
    summary="Extract DP World RCL Cost Invoices",
    description=(
        "Extract DP World Sokhna cost invoices as Cost Line Candidates. One PDF may hold several invoices, and "
        "several PDFs may be sent in one request. Nothing is written to Dynamics."
    ),
)
async def extract_rcl_costs(
    request: Request,
    file: list[UploadFile] = File(
        ...,
        description="One or more DP World Sokhna cost invoice PDFs. Repeat the field to send several files.",
    ),
) -> JSONResponse:
    uploads = list(file)
    if len(uploads) > settings.rcl_batch_max_files:
        return JSONResponse(
            status_code=422,
            content={"success": False, "error": _error("TOO_MANY_FILES", f"At most {settings.rcl_batch_max_files} PDFs.")},
        )
    ticket = request.scope.get(TICKET_SCOPE_KEY)
    if ticket is None:
        return JSONResponse(
            status_code=401,
            content={"success": False, "error": _error("AUTHORIZATION_REQUIRED", "Send the MG Operation Ticket.")},
            headers={"WWW-Authenticate": 'Ticket realm="mg-operation"'},
        )
    try:
        ticket.reserve_documents(min(len(uploads), _request_width()))
    except AdmissionRejected as rejected:
        return JSONResponse(
            status_code=rejected.status_code,
            content={"success": False, "error": _error(rejected.code, rejected.message)},
            headers={"Retry-After": str(rejected.retry_after)},
        )

    gate = asyncio.Semaphore(_request_width())

    async def parse(data: bytes) -> dict[str, Any]:
        async with gate:
            return await extract_cost_in_pool(data)

    reads = [await _read(upload) for upload in uploads]
    total = sum(len(data) for data, _ in reads if data is not None)
    if total > settings.rcl_batch_max_total_bytes:
        # The same whole-request refusal as RCL Sales. Nothing is parsed.
        return JSONResponse(
            status_code=413,
            content={"success": False, "error": _error(
                "BATCH_TOO_LARGE",
                f"The PDFs in one request may total at most {settings.rcl_batch_max_total_bytes} bytes.",
            )},
        )
    outcomes =await asyncio.gather(*(parse(data) if data is not None else _none() for data, _ in reads))

    files: list[dict[str, Any]] = []
    occurrences: list[dict[str, Any]] = []
    for index, (upload, (data, read_error), outcome) in enumerate(zip(uploads, reads, outcomes)):
        if read_error is not None:
            files.append(_file_entry(index, upload.filename, None, [], read_error))
            continue
        file_sha256 = hashlib.sha256(data).hexdigest()
        if not outcome["ok"]:
            files.append(_file_entry(index, upload.filename, file_sha256, [],
                                     _error(outcome["code"], outcome["message"])))
            continue
        invoices = []
        for invoice_index, invoice in enumerate(outcome["payload"]):
            occurrence = {
                "ref": f"{index}.{invoice_index}",
                "fileIndex": index,
                "filename": upload.filename,
                "identity": rcl_costs.identity_key(invoice),
                "fingerprint": rcl_costs.fingerprint(rcl_costs.invoice_content(invoice)),
                "content": rcl_costs.invoice_content(invoice),
                "candidates": rcl_costs.build_candidates(invoice),
                "reconciliation": rcl_costs.reconcile_invoice(invoice),
                "body": rcl_costs.invoice_body(invoice),
            }
            occurrences.append(occurrence)
            invoices.append(occurrence)
        files.append(_file_entry(index, upload.filename, file_sha256, invoices, None))

    rcl_costs.classify_occurrences(occurrences)
    return JSONResponse(status_code=200, content=_body(files, occurrences))


async def _none() -> dict[str, Any]:
    return {"ok": False, "code": "NOT_PARSED", "message": "The file was not parsed."}


def _body(files: list[dict[str, Any]], occurrences: list[dict[str, Any]]) -> dict[str, Any]:
    rendered_files = []
    for item in files:
        rendered_files.append({
            "index": item["index"],
            "filename": item["filename"],
            "success": item["success"],
            "fileSha256": item["fileSha256"],
            "invoices": [_occurrence(occurrence) for occurrence in item["invoices"]],
            "error": item["error"],
        })

    seen: set[str] = set()
    unique_candidates = []
    for occurrence in occurrences:
        if occurrence["duplicate"]["status"] == rcl_costs.CONFLICT:
            continue
        for candidate in occurrence["candidates"]:
            if candidate["sourceKey"] not in seen:
                seen.add(candidate["sourceKey"])
                unique_candidates.append(candidate)

    by_identity: dict[str, dict[str, Any]] = {}
    for occurrence in occurrences:
        entry = by_identity.setdefault(occurrence["identity"], {
            "identity": occurrence["identity"],
            "invoiceNumber": occurrence["body"]["invoice"]["number"],
            "reconciliationStatus": occurrence["reconciliation"]["status"],
            "occurrences": [],
            "duplicateStatus": occurrence["duplicate"]["status"],
        })
        entry["occurrences"].append(occurrence["ref"])
        if occurrence["duplicate"]["status"] == rcl_costs.CONFLICT:
            entry["duplicateStatus"] = rcl_costs.CONFLICT

    return {
        "success": all(item["success"] for item in files),
        "documentType": "RCL_COST_INVOICE",
        "templateId": "DP_WORLD_SOKHNA_COST_INVOICE_V1",
        "summary": rcl_costs.summarise(files, occurrences),
        "files": rendered_files,
        "uniqueInvoices": list(by_identity.values()),
        "uniqueCostLineCandidates": unique_candidates,
    }


def _occurrence(occurrence: dict[str, Any]) -> dict[str, Any]:
    return {
        "ref": occurrence["ref"],
        "identity": occurrence["identity"],
        "duplicate": occurrence["duplicate"],
        **occurrence["body"],
        "financialReconciliation": occurrence["reconciliation"],
        "costLineCandidates": occurrence["candidates"],
    }

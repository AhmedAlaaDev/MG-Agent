"""Legacy RCL import parse route, hidden from OpenAPI.

`/extract/invoice/rcl-import/parse` is kept for existing callers. It uses the same FAR137 parser as the
canonical RCL Sales API, but its response keeps the legacy contract (exchange-based reconciliation status and
`exchangeRate` fields). The canonical API is `/api/rcl-sales/*` in rcl_sales.py. This module also holds the
shared stage-request forwarder used by RCL Sales.
"""

from __future__ import annotations

from typing import Any

import requests
from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from app.application.rcl_invoice_contract import (
    build_extraction_data,
    build_failure_envelope,
    build_review_data,
)
from app.infrastructure.pdf.parsers.pdf_rcl_import_invoice import (
    MAX_PDF_BYTES,
    RclInvoiceParseError,
    parse_rcl_import_invoice_pdf,
)

router = APIRouter()
BACKEND_TIMEOUT_SECONDS = 30


def _reject(parser_code: str, message: str) -> JSONResponse:
    status, body = build_failure_envelope([{"code": parser_code, "message": message}])
    return JSONResponse(status_code=status, content=body)


@router.post(
    "/extract/invoice/rcl-import/parse",
    include_in_schema=False,
    summary="Extract an RCL import tax invoice (deterministic; no writes, no Dataverse, no database)",
)
async def parse_rcl_import_invoice(
    file: UploadFile = File(..., description="RCL Feeder FAR137 import tax invoice PDF"),
    review: bool = Form(
        False,
        description="true: when validation fails but the invoice was read, return the extraction marked as not validated (200). Use for human review only.",
    ),
) -> JSONResponse:
    filename = str(file.filename or "")
    if not filename.lower().endswith(".pdf"):
        return _reject("NOT_A_PDF", "RCL import invoices must be PDF files.")
    data = await file.read(MAX_PDF_BYTES + 1)
    if not data:
        return _reject("EMPTY_FILE", "The uploaded file is empty.")
    if len(data) > MAX_PDF_BYTES:
        return _reject("FILE_TOO_LARGE", "The PDF exceeds the maximum upload size.")
    if not data.startswith(b"%PDF-"):
        return _reject("NOT_A_PDF", "The file is not a PDF.")
    try:
        payload = parse_rcl_import_invoice_pdf(data)
    except RclInvoiceParseError as exc:
        return _reject(exc.code, exc.message)
    except Exception:  # malformed input must never expose a stack trace
        return _reject("MALFORMED_PDF", "The PDF could not be read.")
    validation = payload["validation"]
    if not validation["ok"]:
        if review:
            return JSONResponse(
                status_code=200,
                content={
                    "success": False,
                    "reviewMode": True,
                    "error": {"code": "VALIDATION_FAILED_REVIEW_ONLY", "message": "The invoice was read but does not validate. Do not create records from this response."},
                    "data": build_review_data(payload),
                },
            )
        status, body = build_failure_envelope(validation["errors"], validation["warnings"])
        return JSONResponse(status_code=status, content=body)
    return JSONResponse(
        status_code=200,
        content={"success": True, "data": build_extraction_data(payload)},
    )


async def forward_stage_request(base_url: str, body: dict[str, Any], authorization: str) -> JSONResponse:
    """Send a stage request to the NestJS backend with the caller's credentials. Shared with RCL Sales."""
    try:
        response = await run_in_threadpool(
            lambda: requests.post(
                f"{base_url}/rcl-invoice-imports",
                json=body,
                headers={"Authorization": authorization.strip()},
                timeout=BACKEND_TIMEOUT_SECONDS,
            )
        )
    except requests.RequestException as exc:
        raise HTTPException(
            status_code=502,
            detail={"code": "RCL_BACKEND_UNREACHABLE", "message": type(exc).__name__},
        ) from exc
    try:
        content: Any = response.json()
    except ValueError:
        content = {"code": "RCL_BACKEND_INVALID_RESPONSE", "message": response.text[:300]}
    return JSONResponse(status_code=response.status_code, content=content)

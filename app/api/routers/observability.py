"""Observability data for the dashboard at /observability, modelled on the D365FO middleware's dashboard.

Every route here needs X-API-Key (OBSERVABILITY_API_KEY). The status carries technical state only; events carry
messages, paths, and errors, never request or response bodies.
"""

import os
import time
from typing import Literal, Optional

from fastapi import APIRouter, Depends, Query

from app.api.observability_auth import require_observability_key
from app.api.routers.invoices import review_jobs_snapshot
from app.application.rcl_admission import ADMISSION
from app.core.config import settings
from app.infrastructure.ai.ai_extractor import GEMINI_TIMEOUT_MS
from app.infrastructure.observability.event_log import EVENTS, EventQuery
from app.infrastructure.pdf.rcl_extraction_worker import pool_snapshot
from app.infrastructure.process_metrics import process_snapshot

router = APIRouter(
    prefix="/observability",
    tags=["Observability"],
    dependencies=[Depends(require_observability_key)],
)


def _dataverse_configured() -> bool:
    return all(os.environ.get(name) for name in ("AZURE_APP_API_URL", "TENANT_ID", "CLIENT_ID", "CLIENT_SECRET"))


@router.get("/status")
async def observability_status() -> dict:
    return {
        "generatedAt": time.time(),
        "process": process_snapshot(),
        "invoiceReview": review_jobs_snapshot(),
        "rcl": {
            "admission": ADMISSION.snapshot(),
            "limits": {
                "requests": settings.rcl_max_concurrent_requests,
                "requestsPerUser": settings.rcl_user_max_concurrent_requests,
                "documents": settings.rcl_max_pending_documents,
            },
            "workers": pool_snapshot(),
            "configuredWorkers": settings.rcl_extract_workers,
        },
        "dependencies": {
            "gemini": {
                "configured": bool(settings.gemini_api_key),
                "model": settings.gemini_model,
                "timeoutSeconds": GEMINI_TIMEOUT_MS // 1000,
            },
            "dataverse": {"configured": _dataverse_configured()},
        },
    }


@router.get("/events")
async def list_events(
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=200),
    level: Optional[Literal["info", "warn", "error"]] = None,
    search: Optional[str] = Query(None, max_length=200),
    eventType: Optional[str] = Query(None, max_length=100),
    status: Optional[str] = Query(None, max_length=40),
    route: Optional[str] = Query(None, max_length=200),
    jobId: Optional[str] = Query(None, max_length=32),
    requestId: Optional[str] = Query(None, max_length=64),
    since: Optional[str] = Query(None, alias="from", max_length=40),
    until: Optional[str] = Query(None, alias="to", max_length=40),
    sortDirection: Literal["asc", "desc"] = "desc",
) -> dict:
    """Newest first by default. `from` and `to` are ISO-8601 UTC timestamps."""
    return EVENTS.query(EventQuery(
        page=page,
        limit=limit,
        level=level,
        search=search,
        event_type=eventType,
        status=status,
        route=route,
        job_id=jobId,
        request_id=requestId,
        since=since,
        until=until,
        ascending=sortDirection == "asc",
    ))


@router.delete("/events")
async def clear_events() -> dict:
    return {"removed": EVENTS.clear()}

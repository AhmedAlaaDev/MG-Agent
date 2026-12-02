"""Live runtime status for the observability dashboard (/observability).

Technical state only: counts, stages, timings, and resource use. No file names, users, document contents, or
secrets, because the route is open like /health.
"""

import time

from fastapi import APIRouter

from app.api.routers.invoices import review_jobs_snapshot
from app.application.rcl_admission import ADMISSION
from app.core.config import settings
from app.infrastructure.ai.ai_extractor import GEMINI_TIMEOUT_MS
from app.infrastructure.pdf.rcl_extraction_worker import pool_snapshot
from app.infrastructure.process_metrics import process_snapshot

router = APIRouter()


@router.get("/observability/status", tags=["Observability"])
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
        "gemini": {
            "configured": bool(settings.gemini_api_key),
            "model": settings.gemini_model,
            "timeoutSeconds": GEMINI_TIMEOUT_MS // 1000,
        },
    }

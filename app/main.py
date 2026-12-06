"""FastAPI application factory and ASGI app."""

from urllib.parse import urlsplit

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.caller_identity import DataverseCallerMiddleware
from app.api.rcl_openapi import install_rcl_openapi
from app.api.rcl_upload_guard import RclUploadGuard
from app.api.request_logging import RequestLoggingMiddleware
from app.api.routers import audit, dynamics, extract, health, invoices, observability, rcl_costs, rcl_invoices, rcl_sales, tariffs, ui, vendor_invoices
from app.core.config import settings
from app.infrastructure.observability.event_log import install_log_capture

# The extractor host itself. Pages served from it are same-origin, so this only matters for other callers of the host.
EXTRACTOR_ORIGIN = "https://crmtools.corporate-mg.com"


def cors_origins() -> list[str]:
    """The origins allowed to call this API from a browser.

    CORS_ALLOWED_ORIGINS (comma-separated) replaces the default. "*" allows any origin, for development only.
    The default is the Dynamics organisation (the BASE_URL origin, where the platform's web resources run) and the
    extractor host.
    """
    configured = [origin.strip().rstrip("/") for origin in settings.cors_allowed_origins.split(",") if origin.strip()]
    if configured:
        return configured
    organisation = urlsplit((settings.base_url or "https://mgc.crm4.dynamics.com").rstrip("/"))
    return [f"{organisation.scheme}://{organisation.netloc}", EXTRACTOR_ORIGIN]


app = FastAPI(
    title="Professional PDF + OCR + Excel Bill of Lading Extractor",
    version="4.0.0",
    description="Extracts native/OCR PDF text or Excel sheet data, then extracts structured B/L JSON.",
)

# Middleware is added innermost first: Starlette makes the last one added the outermost.
# Caller identity (Dataverse WhoAmI) covers /extract/ and /test/pdf/ only.
app.add_middleware(DataverseCallerMiddleware)

# Refuses oversized or over-limit RCL uploads before FastAPI buffers the body. It sits inside CORS, so
# its refusals (401, 413, 429, 503) also carry the CORS headers a browser needs to read them.
app.add_middleware(RclUploadGuard)

# Records every request (including the guard's refusals) in the observability event log under a request id.
app.add_middleware(RequestLoggingMiddleware)
install_log_capture()

# CORS stays outermost and answers preflight requests. Credentials are not allowed: the API authenticates with a
# Bearer header and no cookies, and no caller sends credentials (checked in the frontend sources).
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins(),
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(ui.router)
app.include_router(health.router)
app.include_router(observability.router)
app.include_router(audit.router)
app.include_router(extract.router)
app.include_router(dynamics.router)
app.include_router(invoices.router)
app.include_router(vendor_invoices.router)
app.include_router(rcl_invoices.router)
app.include_router(rcl_sales.router)
app.include_router(rcl_sales.legacy_router)
app.include_router(rcl_costs.router)
app.include_router(tariffs.router)

install_rcl_openapi(app)

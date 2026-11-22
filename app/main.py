"""FastAPI application factory and ASGI app."""

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.rcl_upload_guard import RclUploadGuard
from app.api.routers import audit, dynamics, extract, health, invoices, rcl_invoices, rcl_sales, tariffs, ui, vendor_invoices

app = FastAPI(
    title="Professional PDF + OCR + Excel Bill of Lading Extractor",
    version="4.0.0",
    description="Extracts native/OCR PDF text or Excel sheet data, then extracts structured B/L JSON.",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(ui.router)
app.include_router(health.router)
app.include_router(audit.router)
app.include_router(extract.router)
app.include_router(dynamics.router)
app.include_router(invoices.router)
app.include_router(vendor_invoices.router)
app.include_router(rcl_invoices.router)
app.include_router(rcl_sales.router)
app.include_router(rcl_sales.legacy_router)
# Refuses oversized or over-limit RCL uploads before FastAPI buffers the body.
app.add_middleware(RclUploadGuard)
app.include_router(tariffs.router)

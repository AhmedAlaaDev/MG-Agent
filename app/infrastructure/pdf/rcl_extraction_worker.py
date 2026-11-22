"""Process-pool FAR137 parsing for RCL Sales.

PyMuPDF and the parser are CPU-bound. Threads do not run them in parallel here (see the benchmark notes),
so documents are parsed in a bounded process pool and awaited, which keeps the event loop free.

`extract_document` runs in worker processes. It returns plain values only and never logs document content.
The pool is created lazily and shut down at interpreter exit.
"""

from __future__ import annotations

import asyncio
import atexit
import threading
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from typing import Any

from app.core.config import settings
from app.infrastructure.pdf.parsers.pdf_rcl_import_invoice import (
    RclInvoiceParseError,
    parse_rcl_import_invoice_pdf,
)


def extract_document(pdf: bytes) -> dict[str, Any]:
    """Parse one PDF. Returns {"ok": True, "payload": ...} or {"ok": False, "code", "message"}."""
    try:
        return {"ok": True, "payload": parse_rcl_import_invoice_pdf(pdf)}
    except RclInvoiceParseError as exc:
        return {"ok": False, "code": exc.code, "message": exc.message}
    except Exception:  # malformed input must never expose a stack trace or content
        return {"ok": False, "code": "MALFORMED_PDF", "message": "The PDF could not be read."}


_pool_lock = threading.Lock()
_pool: ProcessPoolExecutor | None = None


def _get_pool() -> ProcessPoolExecutor:
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = ProcessPoolExecutor(max_workers=settings.rcl_extract_workers)
        return _pool


def _discard_pool(broken: ProcessPoolExecutor) -> None:
    """Replace a broken pool. A newer pool created by another request is left in place."""
    global _pool
    with _pool_lock:
        if _pool is not broken:
            return
        _pool = None
    broken.shutdown(wait=False, cancel_futures=True)


def shutdown_pool() -> None:
    global _pool
    with _pool_lock:
        pool, _pool = _pool, None
    if pool is not None:
        pool.shutdown(wait=False, cancel_futures=True)


atexit.register(shutdown_pool)


async def extract_in_pool(pdf: bytes) -> dict[str, Any]:
    """Parse one PDF in the worker pool. Never raises; failures come back as {"ok": False, ...}.

    A timed-out document is no longer awaited, but a worker that is already running it cannot be stopped
    from here, so it keeps its slot until the parse finishes.
    """
    loop = asyncio.get_running_loop()
    pool = None
    try:
        pool = _get_pool()
        future = loop.run_in_executor(pool, extract_document, pdf)
        return await asyncio.wait_for(future, timeout=settings.rcl_document_timeout_seconds)
    except TimeoutError:
        return {"ok": False, "code": "DOCUMENT_TIMEOUT", "message": "The PDF took too long to read."}
    except BrokenProcessPool:
        if pool is not None:
            _discard_pool(pool)
        return {"ok": False, "code": "EXTRACTION_UNAVAILABLE", "message": "Extraction is temporarily unavailable."}

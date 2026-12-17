"""Per-request extraction diagnostics: method, OCR use and reason, Gemini requests, duration. No document data.

A request opens a tracker with `track_extraction()`. Gemini and OCR code report into whichever tracker the current
context holds; work handed to a thread pool keeps the tracker only when submitted with `submit_in_context`.
"""

from __future__ import annotations

import contextvars
import threading
import time
from concurrent.futures import Executor, Future
from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterator, Optional


class ExtractionDiagnostics:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._started = time.perf_counter()
        self.method: Optional[str] = None
        self.gemini_requests = 0
        self.ocr_runs = 0
        self.ocr_fallback_reasons: list[str] = []

    def count_gemini_request(self) -> None:
        with self._lock:
            self.gemini_requests += 1

    def count_ocr_run(self) -> None:
        with self._lock:
            self.ocr_runs += 1

    def note_ocr_reason(self, reason: str) -> None:
        with self._lock:
            if reason not in self.ocr_fallback_reasons:
                self.ocr_fallback_reasons.append(reason)

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "method": self.method,
                "ocr_used": self.ocr_runs > 0,
                "ocr_runs": self.ocr_runs,
                "ocr_fallback_reason": ", ".join(self.ocr_fallback_reasons) or None,
                "gemini_requests": self.gemini_requests,
                "duration_ms": round((time.perf_counter() - self._started) * 1000),
            }


_CURRENT: contextvars.ContextVar[Optional[ExtractionDiagnostics]] = contextvars.ContextVar(
    "extraction_diagnostics", default=None
)


@contextmanager
def track_extraction() -> Iterator[ExtractionDiagnostics]:
    diagnostics = ExtractionDiagnostics()
    token = _CURRENT.set(diagnostics)
    try:
        yield diagnostics
    finally:
        _CURRENT.reset(token)


def current_diagnostics() -> Optional[ExtractionDiagnostics]:
    return _CURRENT.get()


def count_gemini_request() -> None:
    diagnostics = _CURRENT.get()
    if diagnostics is not None:
        diagnostics.count_gemini_request()


def note_extraction_method(method: Optional[str]) -> None:
    diagnostics = _CURRENT.get()
    if diagnostics is not None:
        diagnostics.method = method


def count_ocr_run() -> None:
    diagnostics = _CURRENT.get()
    if diagnostics is not None:
        diagnostics.count_ocr_run()


def note_ocr_reason(reason: str) -> None:
    """Why OCR was needed; the run itself is counted where Tesseract runs."""
    diagnostics = _CURRENT.get()
    if diagnostics is not None:
        diagnostics.note_ocr_reason(reason)


def submit_in_context(executor: Executor, fn: Callable[..., Any], *args: Any) -> Future:
    """ThreadPoolExecutor does not carry context variables into its threads; this does."""
    return executor.submit(contextvars.copy_context().run, fn, *args)

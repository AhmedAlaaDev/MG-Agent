"""Process-isolated FAR137 parsing for RCL Sales.

Each worker is a separate process that parses one document at a time. A document that exceeds its timeout,
a worker that crashes, and a request that is cancelled all end the same way: that worker process is killed
and replaced. No other document is affected.

A process pool cannot do this. Its task keeps the worker until the task finishes, so a stuck parse holds a
slot for the life of the server. `tests/test_rcl_worker_pool.py` demonstrates the isolation.

`extract_document` runs in worker processes. It returns plain values and never logs document content.
"""

from __future__ import annotations

import asyncio
import atexit
import multiprocessing
import os
import queue
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from app.core.config import settings
from app.infrastructure.pdf.parsers.dp_world_cost_parser import CostParseError, parse_dp_world_pdf
from app.infrastructure.pdf.parsers.pdf_rcl_import_invoice import (
    RclInvoiceParseError,
    parse_rcl_import_invoice_pdf,
)

# spawn behaves the same on Windows and in the Linux container; fork would copy the server's state.
_SPAWN = multiprocessing.get_context("spawn")
# How often a waiting dispatch thread checks for cancellation. A finished parse is returned at once.
_CHECK_SECONDS = 0.05
# A worker that has not reported ready within this time is treated as failed.
_STARTUP_SECONDS = 30.0
# An idle worker checks that its server process still exists this often.
_WATCH_SECONDS = 1.0


def extract_document(pdf: bytes) -> dict[str, Any]:
    """Parse one PDF. Returns {"ok": True, "payload": ...} or {"ok": False, "code", "message"}."""
    try:
        return {"ok": True, "payload": parse_rcl_import_invoice_pdf(pdf)}
    except RclInvoiceParseError as exc:
        return {"ok": False, "code": exc.code, "message": exc.message}
    except Exception:  # malformed input must never expose a stack trace or content
        return {"ok": False, "code": "MALFORMED_PDF", "message": "The PDF could not be read."}


def extract_cost_document(pdf: bytes) -> dict[str, Any]:
    """Parse every DP World cost invoice in one PDF. Returns {"ok": True, "payload": [InvoicePage, ...]}."""
    try:
        return {"ok": True, "payload": parse_dp_world_pdf(pdf)}
    except CostParseError as exc:
        return {"ok": False, "code": exc.code, "message": exc.message}
    except Exception:  # malformed input must never expose a stack trace or content
        return {"ok": False, "code": "MALFORMED_PDF", "message": "The PDF could not be read."}


def dispatch_job(job: tuple[str, bytes]) -> dict[str, Any]:
    """Run one job of the shared pool. The kind says which parser to use; the Sales path is unchanged."""
    kind, pdf = job
    if kind == "costs":
        return extract_cost_document(pdf)
    return extract_document(pdf)


_SYNCHRONIZE = 0x00100000
_WAIT_OBJECT_0 = 0x00000000


def _parent_alive(parent_pid: int) -> bool:
    """Whether the server process that owns this worker still exists.

    Measured on Windows: when the server is killed, an idle worker stays blocked in recv and does not see the
    pipe close, so it lives on with its memory. This check lets the worker exit by itself.
    """
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(_SYNCHRONIZE, False, parent_pid)
        if not handle:
            return False  # the process no longer exists
        try:
            return kernel32.WaitForSingleObject(handle, 0) != _WAIT_OBJECT_0
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(parent_pid, 0)  # POSIX: signal 0 only checks that the process exists
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _serve(connection, target: Callable[[bytes], dict[str, Any]], parent_pid: int) -> None:
    """Child-process loop: one job at a time until the parent closes the pipe or dies.

    The worker sends "ready" once its imports are done. The parent starts a document's timeout only after that,
    so a cold start cannot use up the time that belongs to the document.
    """
    try:
        connection.send("ready")
    except (EOFError, OSError):
        return
    while True:
        try:
            while not connection.poll(_WATCH_SECONDS):
                if not _parent_alive(parent_pid):
                    return
            job = connection.recv()
        except (EOFError, OSError):
            return
        try:
            result = target(job)
        except Exception:
            result = {"ok": False, "code": "WORKER_ERROR", "message": "The PDF could not be processed."}
        try:
            connection.send(result)
        except (EOFError, OSError):
            return


def _unavailable() -> dict[str, Any]:
    return {"ok": False, "code": "EXTRACTION_UNAVAILABLE", "message": "Extraction is temporarily unavailable."}


class _Slot:
    """One worker process and its pipe. Only the dispatch thread that owns the slot uses it."""

    def __init__(self, target: Callable[[bytes], dict[str, Any]]) -> None:
        self._target = target
        self._process = None
        self._connection = None
        self.restarts = 0

    def ensure_running(self):
        """Start a worker if none is running, and wait until it reports ready. Raises OSError if it does not."""
        if self._process is None or not self._process.is_alive():
            self.kill(counted=False)
            parent, child = _SPAWN.Pipe()
            process = _SPAWN.Process(target=_serve, args=(child, self._target, os.getpid()), daemon=True)
            process.start()
            child.close()
            self._process, self._connection = process, parent
            if not parent.poll(_STARTUP_SECONDS) or parent.recv() != "ready":
                raise OSError("worker did not start")
        return self._connection, self._process

    def kill(self, counted: bool = True) -> None:
        if self._process is not None:
            if self._process.is_alive():
                self._process.kill()
            self._process.join(timeout=5)
            self._process = None
            if counted:
                self.restarts += 1
        if self._connection is not None:
            self._connection.close()
            self._connection = None


class WorkerPool:
    """Bounded parsing: at most `size` documents run at once, each in its own process."""

    def __init__(self, size: int, target: Callable[[Any], dict[str, Any]] = dispatch_job) -> None:
        self._slots = [_Slot(target) for _ in range(size)]
        self._free: queue.Queue[_Slot] = queue.Queue()
        for slot in self._slots:
            self._free.put(slot)
        self._executor = ThreadPoolExecutor(max_workers=size, thread_name_prefix="rcl-parse")

    async def run(self, pdf: bytes, timeout_seconds: float) -> dict[str, Any]:
        """Parse one PDF. Never raises for a document failure; cancellation kills the worker that is parsing."""
        cancelled = threading.Event()
        future = self._executor.submit(self._dispatch, pdf, timeout_seconds, cancelled)
        try:
            return await asyncio.wrap_future(future)
        except asyncio.CancelledError:
            cancelled.set()
            future.cancel()
            raise

    def _dispatch(self, pdf: bytes, timeout_seconds: float, cancelled: threading.Event) -> dict[str, Any]:
        slot = self._free.get()
        try:
            return self._parse_on(slot, pdf, timeout_seconds, cancelled)
        finally:
            self._free.put(slot)

    @staticmethod
    def _parse_on(slot: _Slot, pdf: bytes, timeout_seconds: float, cancelled: threading.Event) -> dict[str, Any]:
        try:
            connection, process = slot.ensure_running()
            connection.send(pdf)
        except (EOFError, OSError, ValueError):
            slot.kill()
            return _unavailable()
        deadline = time.monotonic() + timeout_seconds
        while True:
            if cancelled.is_set():
                slot.kill()
                return {"ok": False, "code": "CANCELLED", "message": "The request was cancelled."}
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                slot.kill()
                return {"ok": False, "code": "DOCUMENT_TIMEOUT", "message": "The PDF took too long to read."}
            try:
                if connection.poll(min(_CHECK_SECONDS, remaining)):
                    return connection.recv()
            except (EOFError, OSError):
                slot.kill()
                return _unavailable()
            if not process.is_alive():
                slot.kill()
                return _unavailable()

    def snapshot(self) -> dict[str, int]:
        return {
            "workers": len(self._slots),
            "idle": self._free.qsize(),
            "restarts": sum(slot.restarts for slot in self._slots),
        }

    def shutdown(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)
        for slot in self._slots:
            slot.kill(counted=False)


_pool_lock = threading.Lock()
_pool: WorkerPool | None = None


def get_pool() -> WorkerPool:
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = WorkerPool(settings.rcl_extract_workers)
        return _pool


def pool_snapshot() -> dict[str, int] | None:
    """The pool's state, or None before the first RCL extraction starts it. Never starts the pool."""
    with _pool_lock:
        pool = _pool
    return pool.snapshot() if pool is not None else None


def shutdown_pool() -> None:
    global _pool
    with _pool_lock:
        pool, _pool = _pool, None
    if pool is not None:
        pool.shutdown()


atexit.register(shutdown_pool)


async def extract_in_pool(pdf: bytes) -> dict[str, Any]:
    """Parse one FAR137 PDF in an isolated worker. The timeout is read per call, so a change takes effect at once."""
    return await get_pool().run(("sales", pdf), settings.rcl_document_timeout_seconds)


async def extract_cost_in_pool(pdf: bytes) -> dict[str, Any]:
    """Parse one DP World cost PDF in an isolated worker, in the same bounded pool as the Sales parser."""
    return await get_pool().run(("costs", pdf), settings.rcl_document_timeout_seconds)

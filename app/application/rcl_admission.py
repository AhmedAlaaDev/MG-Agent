"""Admission control for RCL Sales extraction.

A request takes a ticket before its body is read (see app/api/rcl_upload_guard.py). The ticket reserves
documents after the upload is parsed. Nothing waits in a queue: a refused request gets 429 (this caller is
over its own limit) or 503 (the process is over its global limit), both with Retry-After.

Counters are in memory and belong to one process. Run one uvicorn process per instance, as the Dockerfile
does; each extra process would add its own limits.

Callers are keyed by a SHA-256 hash of the Authorization header, so the credential is never stored or
logged. A request without that header is keyed by client address. FastAPI cannot verify a Ticket or Bearer
token, so the key identifies a token, not a verified user: a caller with several valid tokens gets one slot
per token. The global limits hold regardless.
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading

from app.core.config import settings

logger = logging.getLogger(__name__)


class AdmissionRejected(Exception):
    def __init__(self, status_code: int, code: str, message: str, retry_after: int) -> None:
        super().__init__(code)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.retry_after = retry_after


def caller_key(authorization: str | None, client_host: str | None) -> str:
    """A stable, non-reversible key for one caller. The credential is hashed; it is not stored as given."""
    token = (authorization or "").strip()
    if token:
        return "auth:" + hashlib.sha256(token.encode("utf-8")).hexdigest()
    return "client:" + (client_host or "unknown")


class Ticket:
    """One admitted request. It holds a request slot until closed, and the documents reserved for it."""

    def __init__(self, admission: "Admission", key: str) -> None:
        self._admission = admission
        self.key = key
        self.documents = 0
        self._closed = False

    def reserve_documents(self, count: int) -> None:
        self._admission._reserve(self, count)

    def close(self) -> None:
        """Release everything this ticket holds. Safe to call more than once."""
        self._admission._release(self)


class Admission:
    def __init__(
        self,
        *,
        max_requests: int,
        max_user_requests: int,
        max_documents: int,
        retry_after_seconds: int,
    ) -> None:
        self._max_requests = max_requests
        self._max_user_requests = max_user_requests
        self._max_documents = max_documents
        self._retry_after = retry_after_seconds
        self._lock = threading.Lock()
        self._active_requests = 0
        self._active_documents = 0
        self._user_requests: dict[str, int] = {}

    def begin(self, key: str) -> Ticket:
        with self._lock:
            user_active = self._user_requests.get(key, 0)
            if user_active >= self._max_user_requests:
                raise AdmissionRejected(
                    429,
                    "USER_CONCURRENCY_LIMIT",
                    "Too many RCL extraction requests are already running for this caller.",
                    self._retry_after,
                )
            if self._active_requests >= self._max_requests:
                raise AdmissionRejected(
                    503,
                    "SERVICE_BUSY",
                    "The RCL extraction service is at capacity. Retry shortly.",
                    self._retry_after,
                )
            self._active_requests += 1
            self._user_requests[key] = user_active + 1
        return Ticket(self, key)

    def _reserve(self, ticket: Ticket, count: int) -> None:
        with self._lock:
            if ticket._closed:
                raise RuntimeError("reserve_documents on a closed ticket")
            if self._active_documents + count > self._max_documents:
                raise AdmissionRejected(
                    503,
                    "SERVICE_BUSY",
                    "The RCL extraction service is at capacity. Retry shortly.",
                    self._retry_after,
                )
            self._active_documents += count
            ticket.documents += count

    def _release(self, ticket: Ticket) -> None:
        with self._lock:
            if ticket._closed:
                return
            ticket._closed = True
            self._active_requests -= 1
            self._active_documents -= ticket.documents
            remaining = self._user_requests[ticket.key] - 1
            if remaining:
                self._user_requests[ticket.key] = remaining
            else:
                del self._user_requests[ticket.key]

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return {
                "activeRequests": self._active_requests,
                "activeDocuments": self._active_documents,
                "activeCallers": len(self._user_requests),
            }


ADMISSION = Admission(
    max_requests=settings.rcl_max_concurrent_requests,
    max_user_requests=settings.rcl_user_max_concurrent_requests,
    max_documents=settings.rcl_max_pending_documents,
    retry_after_seconds=settings.rcl_retry_after_seconds,
)


def warn_if_several_processes() -> None:
    """Limits are per process. Warn when the environment asks for several worker processes."""
    raw = os.environ.get("WEB_CONCURRENCY", "").strip()
    if raw.isdigit() and int(raw) > 1:
        logger.warning(
            "WEB_CONCURRENCY=%s: RCL admission limits and the parse pool are per process, so the limits multiply.",
            raw,
        )

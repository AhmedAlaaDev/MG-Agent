"""Admission control for RCL Sales extraction.

Requests are admitted or refused immediately; nothing waits in an unbounded queue. A refused request gets
429 (this caller is over its own concurrency limit) or 503 (the service is at its global limit), with
Retry-After. Limits apply to one uvicorn process. Counters are in memory and are not shared across instances.

The caller key is a SHA-256 hash of the Authorization header, so the credential itself is never stored or
logged. Requests without an Authorization header fall back to the client address.
"""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Iterator
from contextlib import contextmanager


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

    @contextmanager
    def admit(self, user_key: str, documents: int) -> Iterator[None]:
        with self._lock:
            user_active = self._user_requests.get(user_key, 0)
            if user_active >= self._max_user_requests:
                raise AdmissionRejected(
                    429,
                    "USER_CONCURRENCY_LIMIT",
                    "Too many RCL extraction requests are already running for this caller.",
                    self._retry_after,
                )
            if (
                self._active_requests >= self._max_requests
                or self._active_documents + documents > self._max_documents
            ):
                raise AdmissionRejected(
                    503,
                    "SERVICE_BUSY",
                    "The RCL extraction service is at capacity. Retry shortly.",
                    self._retry_after,
                )
            self._active_requests += 1
            self._active_documents += documents
            self._user_requests[user_key] = user_active + 1
        try:
            yield
        finally:
            with self._lock:
                self._active_requests -= 1
                self._active_documents -= documents
                remaining = self._user_requests[user_key] - 1
                if remaining:
                    self._user_requests[user_key] = remaining
                else:
                    del self._user_requests[user_key]

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return {
                "activeRequests": self._active_requests,
                "activeDocuments": self._active_documents,
                "activeCallers": len(self._user_requests),
            }

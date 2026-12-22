"""ASGI middleware that records each HTTP request in the observability event log.

Like the D365FO middleware's RequestLoggingInterceptor it records method, path, status, and duration, under a
request id that the response returns as X-Request-Id. Unlike it, no body is captured: uploads are documents.
The query string is dropped. Dashboard and health polling, browser favicon requests, and successful polls of an
invoice review job are not recorded, so they do not bury the real traffic.
"""

from __future__ import annotations

import re
import time
from uuid import uuid4

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.infrastructure.observability.event_log import EVENTS, request_scope

_UNRECORDED_PREFIXES = ("/observability", "/health", "/favicon.ico")
_JOB_POLL = re.compile(r"^/extract/invoice/documents/jobs/[^/]+$")
_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def _incoming_request_id(scope: Scope) -> str:
    for name, value in scope.get("headers", []):
        if name == b"x-request-id":
            candidate = value.decode("latin-1").strip()
            if _REQUEST_ID.match(candidate):
                return candidate
    return uuid4().hex[:16]


def _recorded(method: str, path: str, status: int) -> bool:
    if path.startswith(_UNRECORDED_PREFIXES):
        return False
    return not (method == "GET" and status < 400 and _JOB_POLL.match(path))


def _level(status: int) -> str:
    return "error" if status >= 500 else "warn" if status >= 400 else "info"


class RequestLoggingMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = _incoming_request_id(scope)
        started = time.perf_counter()
        status = 500

        async def send_with_request_id(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                message["headers"] = [*message.get("headers", []), (b"x-request-id", request_id.encode())]
            await send(message)

        with request_scope(request_id):
            try:
                await self.app(scope, receive, send_with_request_id)
            finally:
                method, path = scope.get("method", ""), scope.get("path", "")
                if _recorded(method, path, status):
                    EVENTS.emit(
                        _level(status),
                        f"{method} {path}",
                        context="HttpRequest",
                        event_type="http.request.completed",
                        status=str(status),
                        durationMs=round((time.perf_counter() - started) * 1000),
                        metadata={"method": method, "path": path},
                    )

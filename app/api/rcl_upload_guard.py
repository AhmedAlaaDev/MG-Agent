"""ASGI guard for POST /api/rcl-sales/extract.

It runs before FastAPI parses the multipart body, so a request that is too large or over its caller's limit
is refused without being buffered:

- Content-Length above the request limit: 413 FILE_TOO_LARGE. No body byte is read.
- No Content-Length: the bytes are counted as they arrive, and the request is refused at the first byte
  past the limit.
- Per-caller and global request admission run before any body byte is read: 429 or 503 with Retry-After.

The admission ticket is put in the ASGI scope for the route to reserve documents against, and it is closed
when the request ends, including when it is refused, fails or is cancelled. Other paths pass through unchanged.
"""

from __future__ import annotations

import json

from starlette.datastructures import Headers

from app.application import rcl_admission
from app.application.rcl_admission import AdmissionRejected, caller_key
from app.core.config import settings

EXTRACT_PATH = "/api/rcl-sales/extract"
TICKET_SCOPE_KEY = "rcl.admission_ticket"


class _BodyTooLarge(Exception):
    pass


def request_limit_bytes() -> int:
    return settings.rcl_batch_max_total_bytes + settings.rcl_request_overhead_bytes


async def _send_json(send, status: int, code: str, message: str, headers: dict[str, str] | None = None) -> None:
    body = json.dumps(
        {"success": False, "error": {"code": code, "message": message}, "errors": [], "warnings": []}
    ).encode("utf-8")
    response_headers = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]
    for name, value in (headers or {}).items():
        # ASGI header names are lowercase.
        response_headers.append((name.lower().encode("latin-1"), value.encode("latin-1")))
    await send({"type": "http.response.start", "status": status, "headers": response_headers})
    await send({"type": "http.response.body", "body": body})


async def _send_too_large(send) -> None:
    await _send_json(
        send,
        413,
        "FILE_TOO_LARGE",
        "The upload exceeds the maximum request size. Send fewer or smaller PDFs.",
    )


class RclUploadGuard:
    def __init__(self, app) -> None:
        self.app = app
        rcl_admission.warn_if_several_processes()

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST" or scope["path"] != EXTRACT_PATH:
            await self.app(scope, receive, send)
            return

        limit = request_limit_bytes()
        headers = Headers(scope=scope)
        declared = headers.get("content-length", "")
        if declared.isdigit() and int(declared) > limit:
            await _send_too_large(send)
            return

        client = scope.get("client")
        try:
            ticket = rcl_admission.ADMISSION.begin(
                caller_key(headers.get("authorization"), client[0] if client else None)
            )
        except AdmissionRejected as rejected:
            await _send_json(
                send,
                rejected.status_code,
                rejected.code,
                rejected.message,
                {"Retry-After": str(rejected.retry_after)},
            )
            return

        scope[TICKET_SCOPE_KEY] = ticket
        state = {"received": 0, "too_large": False, "started": False}

        async def limited_receive():
            message = await receive()
            if message["type"] == "http.request":
                state["received"] += len(message.get("body", b""))
                if state["received"] > limit:
                    state["too_large"] = True
                    raise _BodyTooLarge()
            return message

        async def watched_send(message) -> None:
            # Once the body is over the limit, the application's own error (for example a multipart parse
            # error) is dropped, and the guard sends the 413 instead.
            if state["too_large"]:
                return
            if message["type"] == "http.response.start":
                state["started"] = True
            await send(message)

        try:
            await self.app(scope, limited_receive, watched_send)
        except _BodyTooLarge:
            pass
        finally:
            ticket.close()
        if state["too_large"] and not state["started"]:
            await _send_too_large(send)

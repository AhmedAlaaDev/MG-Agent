"""ASGI guard for the RCL upload routes.

It runs before FastAPI parses the multipart body. For each protected POST, in this order, before any byte of the
body is read:

1. Size: a Content-Length above the request limit is refused with 413 FILE_TOO_LARGE. Without a declared
   length, the bytes are counted as they arrive and the request is refused at the first byte past the limit.
2. Identity: the caller must send the MG Operation Ticket (`Authorization: Ticket <id>`). The Ticket is checked against
   its Dataverse record, and the creating Dynamics user is checked too (401 for a missing, invalid, inactive or
   expired Ticket; 503 when Dynamics cannot be asked). See app/application/mg_operation_auth.py.
3. Permission: the user must hold a configured security role. Extraction needs RCL_ALLOWED_ROLES. Financial submission
   needs RCL_ALLOWED_ROLES and RCL_SUBMIT_ALLOWED_ROLES (403 when not). An empty policy denies everyone.
4. Admission: per-user and global request limits, keyed by the verified Dynamics user id. 429 or 503 with Retry-After.

The admission ticket is put in the ASGI scope for the route to reserve documents against, and it is closed when
the request ends, including when it is refused, fails or is cancelled. Other paths pass through unchanged.
The guard sits inside CORS (see app/main.py), so every refusal carries the CORS headers a browser needs.
"""

from __future__ import annotations

import json

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers

from app.application import mg_operation_auth, rcl_admission
from app.application.mg_operation_auth import AuthRejected, AuthUnavailable, require_any_role
from app.application.rcl_admission import AdmissionRejected, user_key
from app.core.config import settings

EXTRACT_PATH = "/api/rcl-sales/extract"
SUBMIT_PATH = "/api/rcl-sales/submit"
LEGACY_PARSE_PATH = "/extract/invoice/rcl-import/parse"
LEGACY_SUBMIT_PATH = "/extract/invoice/rcl-import/submit"
COSTS_EXTRACT_PATH = "/api/rcl-costs/extract"
SUBMIT_PATHS = frozenset({SUBMIT_PATH, LEGACY_SUBMIT_PATH})
PROTECTED_PATHS = frozenset({EXTRACT_PATH, SUBMIT_PATH, LEGACY_PARSE_PATH, LEGACY_SUBMIT_PATH, COSTS_EXTRACT_PATH})
TICKET_SCOPE_KEY = "rcl.admission_ticket"
PRINCIPAL_SCOPE_KEY = "rcl.principal"


class _BodyTooLarge(Exception):
    pass


def request_limit_bytes() -> int:
    return settings.rcl_batch_max_total_bytes + settings.rcl_request_overhead_bytes


def configured_roles(value: str) -> list[str]:
    return [role.strip() for role in value.split(",") if role.strip()]


async def _send_json(
    send, status: int, code: str, message: str, headers: dict[str, str] | None = None
) -> None:
    # Both shapes: "error" for the extraction envelope, and "detail" for the submit contract that existing RCL
    # clients already read (FastAPI's HTTPException shape).
    detail = {"code": code, "message": message}
    body = json.dumps(
        {"success": False, "error": detail, "detail": detail, "errors": [], "warnings": []}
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
        if scope["type"] != "http" or scope["method"] != "POST" or scope["path"] not in PROTECTED_PATHS:
            await self.app(scope, receive, send)
            return

        limit = request_limit_bytes()
        headers = Headers(scope=scope)
        declared = headers.get("content-length", "")
        if declared.isdigit() and int(declared) > limit:
            await _send_too_large(send)
            return

        try:
            principal = await run_in_threadpool(mg_operation_auth.VERIFIER.verify, headers.get("authorization"))
            require_any_role(principal, configured_roles(settings.rcl_allowed_roles), action="RCL extraction")
            if scope["path"] in SUBMIT_PATHS:
                require_any_role(
                    principal,
                    configured_roles(settings.rcl_submit_allowed_roles),
                    action="RCL financial submission",
                )
        except AuthRejected as rejected:
            extra = {"WWW-Authenticate": 'Ticket realm="mg-operation"'} if rejected.status_code == 401 else {}
            await _send_json(send, rejected.status_code, rejected.code, rejected.message, extra)
            return
        except AuthUnavailable as unavailable:
            await _send_json(
                send,
                503,
                unavailable.code,
                unavailable.message,
                {"Retry-After": str(settings.rcl_retry_after_seconds)},
            )
            return

        try:
            ticket = rcl_admission.ADMISSION.begin(user_key(principal.user_id))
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
        scope[PRINCIPAL_SCOPE_KEY] = principal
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

"""ASGI middleware that checks the caller on the routes that write to Dynamics.

Only the prefixes below are covered. Preflight (OPTIONS) requests pass through so
CORS can answer them. The caller check itself is in
app/infrastructure/dataverse/caller.py and is off unless DATAVERSE_CALLER_MODE is set.
"""

from __future__ import annotations

import json
import os
from typing import Callable, Optional

from starlette.concurrency import run_in_threadpool
from starlette.types import ASGIApp, Receive, Scope, Send

from app.infrastructure.dataverse.caller import (
    CallerVerificationError,
    acting_as,
    caller_mode,
    owner_enabled,
    page_owner,
    valid_user_id,
    verify_caller,
)

COVERED_PREFIXES = ("/extract/", "/test/pdf/", "/upload/")
DEFAULT_RESOURCE_URL = "https://mgc.crm4.dynamics.com"


def resource_url() -> str:
    return os.getenv("BASE_URL", DEFAULT_RESOURCE_URL).rstrip("/")


def _header(scope: Scope, name: bytes) -> Optional[str]:
    for key, value in scope.get("headers", []):
        if key == name:
            return value.decode("latin-1")
    return None


def _bearer_token(scope: Scope) -> str:
    for name, value in scope.get("headers", []):
        if name == b"authorization":
            text = value.decode("latin-1").strip()
            if text.lower().startswith("bearer "):
                return text[7:].strip()
    return ""


async def _reject(send: Send, detail: str) -> None:
    body = json.dumps({"detail": detail}).encode()
    await send({
        "type": "http.response.start",
        "status": 401,
        "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())],
    })
    await send({"type": "http.response.body", "body": body})


class DataverseCallerMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        *,
        prefixes: tuple = COVERED_PREFIXES,
        verify: Callable[[str, str], str] = verify_caller,
        resource: Callable[[], str] = resource_url,
    ) -> None:
        self.app = app
        self.prefixes = prefixes
        self.verify = verify
        self.resource = resource

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        mode = caller_mode()
        covered = (
            scope["type"] == "http"
            and scope.get("method") != "OPTIONS"
            and str(scope.get("path", "")).startswith(self.prefixes)
        )
        if not covered:
            await self.app(scope, receive, send)
            return

        page_user = valid_user_id(_header(scope, b"x-mg-user-id")) if owner_enabled() else None
        with page_owner(page_user):
            await self._check_caller(mode, scope, receive, send)

    async def _check_caller(self, mode: str, scope: Scope, receive: Receive, send: Send) -> None:
        if mode == "off":
            await self.app(scope, receive, send)
            return

        token: Optional[str] = _bearer_token(scope) or None
        if token is None:
            if mode == "required":
                await _reject(send, "Sign in to Dynamics before uploading.")
                return
            await self.app(scope, receive, send)
            return

        try:
            user_id = await run_in_threadpool(self.verify, self.resource(), token)
        except CallerVerificationError as exc:
            await _reject(send, str(exc))
            return
        with acting_as(user_id):
            await self.app(scope, receive, send)

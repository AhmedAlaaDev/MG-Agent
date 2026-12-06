"""OpenAPI documentation for the RCL upload routes. Documentation only: nothing here changes a request or a response.

FastAPI describes an uploaded file as a string with contentMediaType, not format: binary, so Swagger UI shows a text
editor instead of a file picker. The Ticket is read from the Authorization header by the upload guard, which the
generated schema does not declare, so Swagger sends no Ticket. This module adjusts the generated schema for the RCL
routes only and documents the refusals the guard and the routes return.
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI

EXTRACT_PATHS = ("/api/rcl-sales/extract", "/api/rcl-costs/extract")
UPLOAD_PATHS = (*EXTRACT_PATHS, "/api/rcl-sales/submit")
TICKET_SCHEME = "MGOperationTicket"
# The submit route already declares its Authorization header, so it does not get the Ticket scheme as well.
TICKET_SCHEME_DESCRIPTION = (
    "The MG Operation Ticket of the signed-in Dynamics user. Enter the value as `Ticket <ticketId>`, "
    "for example `Ticket a1b2c3d4-...`. It is sent as the Authorization header."
)
REFUSALS = {
    "401": "AUTHORIZATION_REQUIRED, INVALID_TICKET, TICKET_INACTIVE, TICKET_EXPIRED, TICKET_USER_MISSING or "
    "BEARER_NOT_ACCEPTED. Send a valid `Authorization: Ticket <ticketId>`.",
    "403": "USER_NOT_FOUND, USER_DISABLED, NOT_A_PERSON, USER_NO_DIRECTORY_IDENTITY, FORBIDDEN or "
    "ROLE_POLICY_NOT_CONFIGURED. The person is not allowed to use this route.",
    "413": "FILE_TOO_LARGE or BATCH_TOO_LARGE. The request is over the size limit. Send fewer or smaller PDFs.",
    "429": "USER_CONCURRENCY_LIMIT. Too many of your requests are running. Retry after the Retry-After seconds.",
    "503": "SERVICE_BUSY when the service is at its limit, or AUTH_UNAVAILABLE when Dynamics cannot be asked. "
    "Retry after the Retry-After seconds.",
}


def _binary_file_field(body: dict[str, Any]) -> None:
    """Mark the uploaded file field as binary, whether it is one file or a list of files."""
    file_field = body["properties"]["file"]
    target = file_field["items"] if file_field.get("type") == "array" else file_field
    target.pop("contentMediaType", None)
    target["format"] = "binary"


def _document_rcl_uploads(schema: dict[str, Any]) -> None:
    for path in UPLOAD_PATHS:
        operation = schema["paths"][path]["post"]
        body_ref = operation["requestBody"]["content"]["multipart/form-data"]["schema"]["$ref"]
        _binary_file_field(schema["components"]["schemas"][body_ref.rsplit("/", 1)[-1]])
        for status, meaning in REFUSALS.items():
            operation["responses"].setdefault(status, {"description": meaning})
        if path in EXTRACT_PATHS:
            operation["security"] = [{TICKET_SCHEME: []}]
    schema["components"]["securitySchemes"] = {
        TICKET_SCHEME: {"type": "apiKey", "in": "header", "name": "Authorization", "description": TICKET_SCHEME_DESCRIPTION}
    }


def install_rcl_openapi(application: FastAPI) -> None:
    """Wrap the application's schema generator. The served /openapi.json and app.openapi() both use the result."""
    generate = application.openapi

    def openapi() -> dict[str, Any]:
        schema = generate()
        _document_rcl_uploads(schema)
        return schema

    application.openapi = openapi

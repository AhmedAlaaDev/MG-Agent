"""Read-only lookups for MG Operation Tickets, using the existing server-side Dataverse client.

A Ticket is the record mesco_apiticket. The browser sends its id as `Authorization: Ticket <id>`. The Operation
backend (NestJS, apps/backend/src/modules/security/auth) validates it by reading this record, and resolves the user as
the record's `createdby` lookup (the signed-in Dynamics user who created it). This module does the same reads, with
the application's server-side credentials. Only GET requests are made here. Nothing is created, updated or deactivated.

Both functions raise TicketStoreUnavailable when Dataverse cannot answer. A missing record is returned as None.
"""

from __future__ import annotations

from typing import Any

TICKET_SELECT = "mesco_apiticketid,createdon,statecode,statuscode"
TICKET_EXPAND = "createdby($select=systemuserid,domainname,isdisabled,_businessunitid_value)"
USER_SELECT = "systemuserid,isdisabled,domainname"
USER_EXPAND = "systemuserroles_association($select=name,roleid)"
REQUEST_TIMEOUT_SECONDS = 15


class TicketStoreUnavailable(Exception):
    """Dataverse could not be asked, or answered with an error. The caller must fail closed."""


def _client():
    from app.infrastructure.dataverse.client_service import DataverseClientService

    return DataverseClientService.get_instance()


def _get_json(path: str) -> dict[str, Any] | None:
    try:
        response = _client().get(path, timeout=REQUEST_TIMEOUT_SECONDS)
    except Exception as exc:  # network, configuration or credential failure
        raise TicketStoreUnavailable("Dataverse could not be asked.") from exc
    if response.status_code == 404:
        return None
    if response.status_code >= 400:
        raise TicketStoreUnavailable(f"Dataverse answered HTTP {response.status_code}.")
    try:
        return response.json()
    except ValueError as exc:
        raise TicketStoreUnavailable("Dataverse returned an unreadable answer.") from exc


def fetch_ticket(ticket_id: str) -> dict[str, Any] | None:
    """The Ticket record and its creating user (`createdby`), or None when no such record exists."""
    return _get_json(f"mesco_apitickets({ticket_id})?$select={TICKET_SELECT}&$expand={TICKET_EXPAND}")


def fetch_user_with_roles(user_id: str) -> dict[str, Any] | None:
    """The system user with their direct security roles, or None when no such system user exists."""
    return _get_json(f"systemusers({user_id})?$select={USER_SELECT}&$expand={USER_EXPAND}")

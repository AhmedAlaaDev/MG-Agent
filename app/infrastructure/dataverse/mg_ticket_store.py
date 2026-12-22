"""Read-only lookups for MG Operation Tickets, using the existing server-side Dataverse client.

A Ticket is the record mesco_apiticket. The browser sends its id as `Authorization: Ticket <id>`. The Operation backend
(NestJS, apps/backend/src/modules/security/auth) validates it by reading this record, and resolves the user as the
record's `createdby` lookup. The browser creates Tickets through its own Dynamics session (the Dataverse client does not
attach the client-credentials token in the browser), so `createdby` is the signed-in person. Live checks confirmed this
for recent Tickets (see the handover). The application still checks the user record, because a service or integration
user must never count as a person.

Effective security roles follow the backend: the Dataverse action RetrieveAadUserRoles(DirectoryObjectId), which returns
direct and team-inherited roles. Direct roles are read as well, and the two sets are merged.

Only GET requests are made here. Nothing is created, updated or deactivated.

Each function raises TicketStoreUnavailable when Dataverse cannot answer. A missing record is returned as None.
"""

from __future__ import annotations

from typing import Any

import requests

TICKET_SELECT = "mesco_apiticketid,createdon,statecode,statuscode"
TICKET_EXPAND = "createdby($select=systemuserid,applicationid,isintegrationuser,isdisabled,azureactivedirectoryobjectid)"
USER_SELECT = "systemuserid,isdisabled,applicationid,isintegrationuser,azureactivedirectoryobjectid,domainname"
USER_EXPAND = (
    "systemuserroles_association($select=roleid,name),"
    "teammembership_association($select=teamid,name;$expand=teamroles_association($select=roleid,name))"
)
REQUEST_TIMEOUT_SECONDS = 15


class TicketStoreUnavailable(Exception):
    """Dataverse could not be asked, or answered with an error. The caller must fail closed."""


def _client():
    from app.infrastructure.dataverse.client_service import DataverseClientService

    return DataverseClientService.get_instance()


def _get_json(path: str) -> dict[str, Any] | None:
    try:
        response = _client().get(path, timeout=REQUEST_TIMEOUT_SECONDS)
    except requests.HTTPError as exc:
        # The Dataverse client raises for a 4xx answer. A 404 is a missing record, not an outage.
        if exc.response is not None and exc.response.status_code == 404:
            return None
        raise TicketStoreUnavailable("Dataverse refused the lookup.") from exc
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
    """The system user with identity fields and direct and team roles, or None when no such system user exists."""
    return _get_json(f"systemusers({user_id})?$select={USER_SELECT}&$expand={USER_EXPAND}")


def fetch_effective_roles(directory_object_id: str) -> list[dict[str, Any]]:
    """The user's effective roles (direct and team-inherited), as the Operation backend reads them."""
    record = _get_json(f"RetrieveAadUserRoles(DirectoryObjectId={directory_object_id})?$select=roleid,name")
    if record is None:
        raise TicketStoreUnavailable("Dataverse did not answer the effective-role query.")
    rows = record.get("value")
    if not isinstance(rows, list):
        raise TicketStoreUnavailable("Dataverse returned no role list.")
    return [row for row in rows if isinstance(row, dict)]

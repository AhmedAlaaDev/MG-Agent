"""LCL Hide Consignee default taken from the uploader's Dynamics team.

Alexandria team -> ON, Port Said team -> OFF, neither or both -> OFF. Only LCL Houses get a default.
Mirrors apps/frontend/src/views/OperationContainers/hooks/lcl-reporting-default.ts (manual House form).
"""

from __future__ import annotations

import logging
import random
from typing import Any, Iterable, Optional

logger = logging.getLogger(__name__)

ALEXANDRIA_TEAM = "MESCO CC Alex"
PORT_SAID_TEAM = "Mesco LCL PSD Sales"
LOAD_LCL = 300000001


def hide_consignee_default(load_type: Any, team_names: Iterable[str]) -> Optional[bool]:
    """True/False for an LCL House, None when the load type is not LCL."""
    try:
        if int(load_type) != LOAD_LCL:
            return None
    except (TypeError, ValueError):
        return None
    names = {str(name).strip().lower() for name in team_names}
    return ALEXANDRIA_TEAM.lower() in names and PORT_SAID_TEAM.lower() not in names


ALTERNATIVE_MESCO = 886150000
ALTERNATIVE_EURO = 886150001


def alternative_consignees(count: int, start: Optional[int] = None) -> list[int]:
    """`count` alternatives that alternate MESCO/EURO, starting at a random one unless `start` is given."""
    first = start if start in (ALTERNATIVE_MESCO, ALTERNATIVE_EURO) else random.choice((ALTERNATIVE_MESCO, ALTERNATIVE_EURO))
    other = ALTERNATIVE_EURO if first == ALTERNATIVE_MESCO else ALTERNATIVE_MESCO
    return [first if i % 2 == 0 else other for i in range(count)]


def take_reporting_choice(record: dict) -> bool:
    """Remove the review marker and say whether the reviewer chose this operation's reporting consignee.

    Without a choice the reporting fields leave the payload too: the extractor always reads them as
    "not hidden", which would reset what a re-uploaded operation already has.
    """
    reviewed = record.pop("_reporting_reviewed", None) is True
    if not reviewed:
        record.pop("mesco_hideconsignee", None)
        record.pop("mesco_alternativeconsignee", None)
    return reviewed


def uploader_team_names(client: Any, user_id: Optional[str]) -> list[str]:
    """Names of the teams the uploader belongs to. Empty when there is no uploader or the lookup fails."""
    if not user_id:
        return []
    try:
        response = client.get(f"systemusers({user_id})/teammembership_association?$select=name")
        data = response.json() if response.content else {}
        rows = data.get("value") if isinstance(data, dict) else None
        return [str(row.get("name") or "") for row in rows or []]
    except Exception as exc:  # the default is a convenience; never block the upload
        logger.warning("Uploader teams could not be read: %s", exc)
        return []

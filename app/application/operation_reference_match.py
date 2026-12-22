"""Extractor-only operation matching on B/L and operation references.

Matches only whole reference tokens: ``6508637890`` matches ``COSCO 6508637890``
or ``COSCO:6508637890`` but never ``65086378901`` and never a trailing-digit
fragment. A letters-only carrier prefix glued to the number is accepted
(``COSU6508637890`` and ``6508637890`` match each other) as ``carrier-prefix-token``;
extra digits never are. ``find_operation_by_bl`` in the invoice router is left unchanged.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

MASTER_BL = 886150001
HOUSE_BL = 886150002
MIN_REFERENCE_LENGTH = 6
_MATCH_FIELDS = ("mesco_masterblno", "mesco_code")


def normalize_reference(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().upper()


def reference_tokens(value: Any) -> List[str]:
    return [token for token in re.split(r"[^A-Z0-9]+", normalize_reference(value)) if token]


def compact_reference(value: Any) -> str:
    return "".join(reference_tokens(value))


_CARRIER_PREFIXED = re.compile(r"([A-Z]+)(\d[A-Z0-9]*)")


def strip_carrier_prefix(token: str) -> Optional[str]:
    """``COSU6508637890`` -> ``6508637890``; ``None`` when the token has no letters-only prefix."""
    found = _CARRIER_PREFIXED.fullmatch(token)
    return found.group(2) if found else None


def _usable(reference: Any) -> bool:
    compact = compact_reference(reference)
    return len(compact) >= MIN_REFERENCE_LENGTH and bool(re.search(r"\d", compact))


def match_method(extracted: Any, stored: Any) -> Optional[str]:
    """How ``extracted`` matches ``stored``, or ``None``. Never a partial token."""
    if not _usable(extracted) or not str(stored or "").strip():
        return None
    if str(extracted).strip() == str(stored).strip():
        return "exact"
    if normalize_reference(extracted) == normalize_reference(stored) or compact_reference(extracted) == compact_reference(stored):
        return "normalized-exact"
    wanted = reference_tokens(extracted)
    have = reference_tokens(stored)
    if len(wanted) == 1 and wanted[0] in have:
        return "normalized-reference-token"
    for start in range(len(have) - len(wanted) + 1):
        if have[start:start + len(wanted)] == wanted:
            return "contains-token"
    if len(wanted) == 1:
        if any(strip_carrier_prefix(token) == wanted[0] for token in have):
            return "carrier-prefix-token"
        core = strip_carrier_prefix(wanted[0])
        if core and _usable(core) and core in have:
            return "carrier-prefix-token"
    return None


def references_match(a: Any, b: Any) -> bool:
    """Symmetric whole-token comparison, used for the ``is_bl_matched`` flag."""
    return bool(match_method(a, b) or match_method(b, a))


def _odata_literal(value: str) -> str:
    return value.replace("'", "''")


def _search_term(reference: str) -> str:
    tokens = reference_tokens(reference)
    if not tokens:
        return ""
    longest = max(tokens, key=len)
    core = strip_carrier_prefix(longest)
    # The bare number also finds rows stored with or without the carrier prefix.
    return core if core and _usable(core) else longest


def match_operations(rows: List[Dict[str, Any]], reference: Any) -> Dict[str, Any]:
    """Classify Dataverse operation rows against one extracted reference."""
    candidates = []
    seen = set()
    for row in rows:
        operation_id = row.get("mesco_operationid")
        if not operation_id or operation_id in seen:
            continue
        for field in _MATCH_FIELDS:
            method = match_method(reference, row.get(field))
            if method:
                seen.add(operation_id)
                bl_type = row.get("mesco_bltype")
                candidates.append({
                    "operation_id": operation_id,
                    "operation_code": row.get("mesco_code"),
                    "matched_field": field,
                    "matched_value": row.get(field),
                    "match_method": method,
                    "confidence": "high" if method in ("exact", "normalized-exact", "normalized-reference-token") else "medium",
                    "bl_type": "master" if bl_type == MASTER_BL else "house" if bl_type == HOUSE_BL else None,
                    "parent_operation_id": row.get("_mesco_operation_value"),
                })
                break
    status = "not_found" if not candidates else "matched" if len(candidates) == 1 else "ambiguous"
    return {
        "extracted_reference": reference,
        "normalized_reference": compact_reference(reference) or None,
        "status": status,
        "selected_operation_id": candidates[0]["operation_id"] if status == "matched" else None,
        "candidates": candidates,
    }


def find_operation_candidates(
    client: Any,
    reference: Any,
    top: int = 50,
    container_number: Optional[str] = None,
) -> Dict[str, Any]:
    """Query whole B/L matches and verify a supplied container against the master."""
    if not client or not _usable(reference):
        return match_operations([], reference)
    rows, error = _find_operation_rows(client, str(reference), top)
    result = match_operations(rows, reference)
    if error:
        result["error"] = error
    elif container_number:
        _verify_container_match(client, result, container_number)
    return result


def _find_operation_rows(client: Any, reference: str, top: int) -> tuple[List[Dict[str, Any]], Optional[str]]:
    term = _odata_literal(_search_term(str(reference)))
    filter_str = " or ".join(f"contains({field},'{term}')" for field in _MATCH_FIELDS)
    url = (
        "mesco_operations?$select=mesco_operationid,mesco_code,mesco_bltype,mesco_masterblno,_mesco_operation_value"
        f"&$filter=statecode eq 0 and ({filter_str})&$top={int(top)}"
    )
    response = client.get(url)
    if getattr(response, "status_code", None) != 200:
        return [], f"Operation search failed ({getattr(response, 'status_code', 'n/a')})."
    return response.json().get("value", []), None


def _verify_container_match(client: Any, result: Dict[str, Any], container_number: str) -> None:
    container_rows = _find_container_master_operations(client, container_number)
    if container_rows is None:
        result["container_reference"] = container_number
        result["container_match_status"] = "error"
        result["error"] = "The container could not be verified against the operation candidates."
        result["selected_operation_id"] = None
        return
    master_ids = _container_master_ids(container_rows)
    for candidate in result["candidates"]:
        owner_id = candidate.get("parent_operation_id") or candidate["operation_id"]
        candidate["container_match"] = str(owner_id).lower() in master_ids
    matching = [candidate for candidate in result["candidates"] if candidate["container_match"]]
    result["container_reference"] = container_number
    result["container_match_status"] = "matched" if matching else "not_linked" if container_rows else "not_found"
    if len(matching) == 1:
        result["selected_operation_id"] = matching[0]["operation_id"]
    else:
        result["selected_operation_id"] = None


def _container_master_ids(rows: List[Dict[str, Any]]) -> set[str]:
    return {
        str(row["_mesco_masteroperation_value"]).lower()
        for row in rows
        if row.get("_mesco_masteroperation_value")
    }


def _find_container_master_operations(client: Any, container_number: str) -> Optional[List[Dict[str, Any]]]:
    safe_number = _odata_literal(container_number.strip())
    if not safe_number:
        return []
    url = (
        "mesco_containers?$select=_mesco_masteroperation_value,mesco_containernumber"
        f"&$filter=statecode eq 0 and mesco_containernumber eq '{safe_number}'&$top=10"
    )
    response = client.get(url)
    if getattr(response, "status_code", None) != 200:
        return None
    return response.json().get("value", [])

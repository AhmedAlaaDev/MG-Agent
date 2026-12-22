"""RCL Costs: DP World Sokhna cost invoices as Cost Line Candidates, with invoice identity and duplicate detection.

Nothing here writes to Dynamics or to any other system. The result is extraction evidence for a later, separately
approved posting step.

Identity: an invoice is identified by its supplier and printed invoice number. Two occurrences of one identity are
the same invoice when their normalized content is identical (the header and every charge row, with printed values
as printed). File hashes and page positions are not part of the identity, so a standalone page and the same page
inside a larger PDF are one invoice. When the normalized content differs, the occurrences are CONFLICT, and the
differing fields are reported.

A Cost Line Candidate's source key is a SHA-256 over the invoice number, row number, normalized description and the
printed rate, quantity, amount and currency. It does not depend on the file or page, so it is stable across
occurrences.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from app.domain.rules import rcl_cost_financials as financials
from app.infrastructure.pdf.parsers.dp_world_cost_parser import DOCUMENT_TYPE, TEMPLATE_ID, InvoicePage

SUPPLIER_KEY = "DP_WORLD_SOKHNA"
UNIQUE = "UNIQUE"
DUPLICATE_OCCURRENCE = "DUPLICATE_OCCURRENCE"
CONFLICT = "CONFLICT"


def _normalize(text: str | None) -> str | None:
    if text is None:
        return None
    return re.sub(r"\s+", " ", text).strip() or None


def fingerprint(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def invoice_content(invoice: InvoicePage) -> dict[str, Any]:
    """The normalized, printed content of one invoice. Used for identity, duplicates and conflicts."""
    return {
        "invoiceNumber": invoice.invoiceNumber,
        "invoiceDateTime": _normalize(invoice.fields.get("invoiceDateTime")),
        "documentDate": _normalize(invoice.fields.get("documentDate")),
        "billedPartyRaw": _normalize(invoice.fields.get("billedPartyRaw")),
        "vesselName": _normalize(invoice.fields.get("vesselName")),
        "voyageReference": _normalize(invoice.fields.get("voyageReference")),
        "arrivalDateTime": _normalize(invoice.fields.get("arrivalDateTime")),
        "berthDateTime": _normalize(invoice.fields.get("berthDateTime")),
        "departureDateTime": _normalize(invoice.fields.get("departureDateTime")),
        "currency": invoice.currency,
        "subtotal": invoice.rawSubtotal,
        "vat": invoice.rawVat,
        "total": invoice.rawTotal,
        "rows": [
            {
                "rowNumber": row.rowNumber,
                "description": _normalize(row.rawDescription),
                "rate": row.rawRate,
                "quantity": row.rawQuantity,
                "amount": row.rawAmount,
            }
            for row in invoice.rows
        ],
    }


def identity_key(invoice: InvoicePage) -> str:
    return f"{SUPPLIER_KEY}|{invoice.invoiceNumber}"


def source_key(invoice: InvoicePage, row) -> str:
    parts = [
        invoice.invoiceNumber,
        str(row.rowNumber),
        _normalize(row.rawDescription) or "",
        row.rawRate,
        row.rawQuantity,
        row.rawAmount,
        invoice.currency or "",
    ]
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def _differences(first: Any, other: Any, path: str = "") -> list[dict[str, Any]]:
    if isinstance(first, dict) and isinstance(other, dict):
        found: list[dict[str, Any]] = []
        for key in sorted(set(first) | set(other)):
            found.extend(_differences(first.get(key), other.get(key), f"{path}.{key}" if path else key))
        return found
    if isinstance(first, list) and isinstance(other, list) and len(first) == len(other):
        found = []
        for position, (a, b) in enumerate(zip(first, other)):
            found.extend(_differences(a, b, f"{path}[{position}]"))
        return found
    if first != other:
        return [{"field": path or "content", "first": first, "other": other}]
    if isinstance(first, list) and isinstance(other, list) and len(first) != len(other):
        return [{"field": f"{path}.count", "first": len(first), "other": len(other)}]
    return []


def build_candidates(invoice: InvoicePage) -> list[dict[str, Any]]:
    candidates = []
    for row in invoice.rows:
        candidates.append(
            {
                "sourceKey": source_key(invoice, row),
                "source": TEMPLATE_ID,
                "sourceInvoiceNumber": invoice.invoiceNumber,
                "sourceInvoiceDate": (invoice.fields.get("documentDate") or None),
                "sourceRowNumber": row.rowNumber,
                "rawDescription": row.rawDescription,
                "normalizedDescription": _normalize(row.rawDescription),
                "unitRate": row.rawRate,
                "quantity": row.rawQuantity,
                "printedAmount": row.rawAmount,
                "currency": invoice.currency,
                "vesselName": invoice.fields.get("vesselName"),
                "voyageReference": invoice.fields.get("voyageReference"),
                "sourcePage": invoice.physicalPage,
                "vendorMappingStatus": "PENDING_MAPPING",
                "logisticsServiceMappingStatus": "PENDING_MAPPING",
                "operationLinkStatus": "PENDING_VERIFIED_MATCH",
                "rowChecks": [
                    financials.row_check(row.rowNumber, row.rate, row.quantity, row.amount)
                ],
            }
        )
    return candidates


def reconcile_invoice(invoice: InvoicePage) -> dict[str, Any]:
    row_checks = [
        financials.row_check(row.rowNumber, row.rate, row.quantity, row.amount)
        for row in invoice.rows
    ]
    amounts = [row.amount for row in invoice.rows]
    return financials.reconcile(
        amounts,
        row_checks,
        header_currency=invoice.currency,
        table_currency=invoice.tableCurrency,
        subtotal=invoice.subtotal,
        vat=invoice.vat,
        total=invoice.total,
    )


def invoice_body(invoice: InvoicePage) -> dict[str, Any]:
    """The printed invoice as returned to the caller. Printed values only; nothing is calculated into them."""
    return {
        "invoice": {
            "number": invoice.invoiceNumber,
            "date": invoice.fields.get("documentDate"),
            "dateTime": invoice.fields.get("invoiceDateTime"),
            "currency": invoice.currency,
            "subtotal": invoice.rawSubtotal,
            "vat": invoice.rawVat,
            "total": invoice.rawTotal,
            "totalInWords": invoice.totalInWords,
            "billedPartyRaw": invoice.fields.get("billedPartyRaw"),
            "supplierEvidence": invoice.supplierEvidence,
            "printedNotes": list(invoice.notes),
        },
        "shipment": {
            "vesselName": invoice.fields.get("vesselName"),
            "voyageReference": invoice.fields.get("voyageReference"),
            "vesselType": invoice.fields.get("vesselType"),
            "arrivalDateTime": invoice.fields.get("arrivalDateTime"),
            "berthDateTime": invoice.fields.get("berthDateTime"),
            "departureDateTime": invoice.fields.get("departureDateTime"),
            "nationality": invoice.fields.get("nationality"),
            "grt": invoice.fields.get("grt"),
            "blNumber": None,
            "containerNumbers": [],
            "operationLink": {"status": "PENDING_VERIFIED_MATCH"},
        },
        "source": {"page": invoice.physicalPage, "printedPage": invoice.printedPage},
        "template": {"documentType": DOCUMENT_TYPE, "templateId": TEMPLATE_ID},
    }


def classify_occurrences(occurrences: list[dict[str, Any]]) -> None:
    """Set each occurrence's duplicate status, in place. `occurrences` are in upload order."""
    by_identity: dict[str, list[dict[str, Any]]] = {}
    for occurrence in occurrences:
        by_identity.setdefault(occurrence["identity"], []).append(occurrence)
    for identity, group in by_identity.items():
        fingerprints = {occurrence["fingerprint"] for occurrence in group}
        if len(fingerprints) == 1:
            for position, occurrence in enumerate(group):
                occurrence["duplicate"] = {
                    "status": UNIQUE if position == 0 else DUPLICATE_OCCURRENCE,
                    "firstOccurrence": group[0]["ref"],
                    "differences": [],
                }
            continue
        first = group[0]
        for occurrence in group:
            differences = []
            if occurrence["fingerprint"] != first["fingerprint"]:
                differences = _differences(first["content"], occurrence["content"])
            occurrence["duplicate"] = {
                "status": CONFLICT,
                "firstOccurrence": first["ref"],
                "differences": differences,
            }


def summarise(files: list[dict[str, Any]], occurrences: list[dict[str, Any]]) -> dict[str, Any]:
    identities = {occurrence["identity"] for occurrence in occurrences}
    conflicting = {occurrence["identity"] for occurrence in occurrences if occurrence["duplicate"]["status"] == CONFLICT}
    clean = [occurrence for occurrence in occurrences if occurrence["identity"] not in conflicting]
    unique_keys = {candidate["sourceKey"] for occurrence in clean for candidate in occurrence["candidates"]}
    return {
        "filesReceived": len(files),
        "filesSucceeded": sum(1 for item in files if item["success"]),
        "filesFailed": sum(1 for item in files if not item["success"]),
        "invoiceOccurrences": len(occurrences),
        "uniqueInvoices": len(identities),
        "duplicateInvoiceOccurrences": sum(
            1 for occurrence in occurrences if occurrence["duplicate"]["status"] == DUPLICATE_OCCURRENCE
        ),
        "conflictingInvoices": len(conflicting),
        "costLineOccurrences": sum(len(occurrence["candidates"]) for occurrence in occurrences),
        "uniqueCostLineCandidates": len(unique_keys),
    }

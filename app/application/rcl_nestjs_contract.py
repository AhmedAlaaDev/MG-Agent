"""Compatibility adapter: RCL Sales extraction -> the request body the existing NestJS backend accepts.

The backend is not modified. Its contract, taken from its source:

- Route: `POST rcl-invoice-imports` (controller `RclInvoiceImportController`, `@Controller('rcl-invoice-imports')`).
  The global prefix is applied by the backend's `configureHttp`, so the base URL configured in
  `RCL_BACKEND_BASE_URL` must include it.
- Body: `StageRclInvoiceBody` = `{ payload: RclInvoicePayload, fileSha256: string }`, where `fileSha256`
  is 64 lowercase or uppercase hex characters.
- `RclInvoicePayload` and `RclInvoicePayloadCharge`: `rcl-invoice-import.types.ts`.

The backend derives every Operation match, Logistics Service, currency id and record identity itself.
This adapter therefore sends only printed source values. It never sends Operation ids, Logistics Service
ids, currency GUIDs, exchange rates, or any value the backend would have to trust from the caller.

Nothing here writes to Dataverse. This module only builds the request body.
"""

from __future__ import annotations

from typing import Any

from app.application.rcl_sales import EXCHANGE_FIELDS

# Top-level fields of RclInvoicePayload that the FastAPI side can supply from the PDF.
PAYLOAD_FIELDS = (
    "templateId",
    "issuer",
    "invoiceNumber",
    "invoiceDate",
    "customerName",
    "debtorCode",
    "blNumber",
    "containerNumbers",
    "vesselName",
    "voyageNumber",
    "quotationReference",
    "charges",
    "totals",
    "validation",
)

# Fields of RclInvoicePayloadCharge. `exchangeRate` is deliberately absent: the PDF rate is never sent.
CHARGE_FIELDS = (
    "rowNumber",
    "externalChargeCode",
    "descriptionRaw",
    "description",
    "suffix",
    "sizeType",
    "quantity",
    "currency",
    "rate",
    "amountBeforeTax",
    "vatPercentage",
    "vatAmount",
    "amountAfterTax",
    "invoiceAmountEGP",
)

# Fields of RclInvoicePayload.totals. `transactionTotal` and `sources` are the optional fields the
# backend's reconciliation reads (currency printed beside the VAT total, and whether an EGP total is printed).
TOTALS_FIELDS = (
    "currency",
    "amountBeforeTax",
    "vatAmount",
    "totalAmount",
    "totalPayable",
    "transactionTotal",
    "sources",
)

ISSUE_FIELDS = ("code", "severity", "message", "rowNumber", "field")

STAGE_BODY_FIELDS = ("payload", "fileSha256")


def build_stage_request(payload: dict[str, Any], *, file_sha256: str) -> dict[str, Any]:
    """Return the exact `StageRclInvoiceBody` for one verified invoice.

    `payload` is the parser output for the same PDF. The caller must have verified extraction and the
    FastAPI financial gate before calling this. The backend repeats its own checks.
    """
    body = {
        "payload": _payload(payload),
        "fileSha256": file_sha256.lower(),
    }
    assert tuple(body) == STAGE_BODY_FIELDS
    return body


def _payload(payload: dict[str, Any]) -> dict[str, Any]:
    out = {
        "templateId": payload["templateId"],
        "issuer": payload.get("issuer"),
        "invoiceNumber": payload.get("invoiceNumber"),
        "invoiceDate": payload.get("invoiceDate"),
        "customerName": payload.get("customerName"),
        "debtorCode": payload.get("debtorCode"),
        "blNumber": payload.get("blNumber"),
        "containerNumbers": list(payload.get("containerNumbers") or []),
        "vesselName": payload.get("vesselName"),
        "voyageNumber": payload.get("voyageNumber"),
        "quotationReference": payload.get("quotationReference"),
        "charges": [_charge(c) for c in payload["charges"]],
        "totals": _totals(payload["totals"]),
        "validation": _validation(payload["validation"]),
    }
    assert tuple(out) == PAYLOAD_FIELDS
    return out


def _charge(charge: dict[str, Any]) -> dict[str, Any]:
    out = {field: charge.get(field) for field in CHARGE_FIELDS}
    # Printed text is kept exactly as extracted: no reformatting, no arithmetic, no defaults.
    out["rowNumber"] = int(charge["rowNumber"])
    assert "exchangeRate" not in out
    assert tuple(out) == CHARGE_FIELDS
    return out


def _totals(totals: dict[str, Any]) -> dict[str, Any]:
    sources = totals.get("sources") or {}
    transaction = totals.get("transactionTotal")
    out = {
        "currency": totals.get("currency"),
        # This template prints no subtotal before tax. It is sent as null, never derived.
        "amountBeforeTax": None,
        "vatAmount": totals.get("vatAmount"),
        "totalAmount": totals.get("totalAmount"),
        "totalPayable": totals.get("totalPayable"),
        "transactionTotal": (
            {"currency": transaction.get("currency"), "amount": transaction.get("amount")}
            if transaction
            else None
        ),
        "sources": {
            "vatAmount": {"currency": (sources.get("vatAmount") or {}).get("currency")},
            "totalAmount": {"label": (sources.get("totalAmount") or {}).get("label")},
        },
    }
    assert tuple(out) == TOTALS_FIELDS
    return out


def _validation(validation: dict[str, Any]) -> dict[str, Any]:
    # Exchange-column issues are not extraction errors for this endpoint, so they are not forwarded.
    errors = _issues(validation.get("errors", []))
    warnings = _issues(validation.get("warnings", []))
    return {"ok": not errors, "errors": errors, "warnings": warnings}


def _issues(issues: list[dict[str, Any]]) -> list[dict[str, Any]]:
    kept = [issue for issue in issues if issue.get("field") not in EXCHANGE_FIELDS]
    return [{field: issue.get(field) for field in ISSUE_FIELDS} for issue in kept]


def forwarded_field_names(body: Any) -> set[str]:
    """Every object key present in a request body. Used by tests to prove that no exchange field is sent."""
    found: set[str] = set()
    if isinstance(body, dict):
        for key, value in body.items():
            found.add(key)
            found |= forwarded_field_names(value)
    elif isinstance(body, list):
        for item in body:
            found |= forwarded_field_names(item)
    return found


# ---- Known backend gaps -----------------------------------------------------------------
#
# Each gap was confirmed by reading the NestJS source. A gap blocks forwarding because the backend
# cannot accept, reconcile or create this invoice safely. FastAPI does not work around a gap and
# does not invent the missing value. When the backend changes, the matching gap must be removed here
# in the same change, with its evidence re-checked.

ROUTE_NOT_REGISTERED = (
    "ROUTE_NOT_REGISTERED",
    "The backend stage route is not registered: RclInvoiceImportController is not imported by any NestJS module, "
    "so POST rcl-invoice-imports does not exist at runtime.",
    "apps/backend/src/modules/application/rcl-invoice-import/rcl-invoice-import.controller.ts "
    "('Not mounted in AppModule yet'); no *.module.ts references the controller.",
)
LOGISTIC_SERVICE_NOT_VERIFIED = (
    "LOGISTIC_SERVICE_NOT_VERIFIED",
    "No RCL charge code has a verified Logistics Service in the backend mapping. Every row resolves UNMAPPED, "
    "so no Sales Line can be created.",
    "apps/backend/src/modules/application/rcl-invoice-import/rcl-charge-service-mapping.ts (RCL_CHARGE_MAPPING_CONFIG "
    "has no verified entries).",
)
INVOICE_HEADER_REQUIRED = (
    "CUSTOMER_INVOICE_HEADER_REQUIRED",
    "The backend requires a draft Customer Invoice header for the Operation before it creates any line. "
    "FastAPI has no source for that header.",
    "apps/backend/src/modules/application/rcl-invoice-import/rcl-invoice-preflight.ts (MISSING_CUSTOMER_INVOICE_HEADER).",
)
OPERATION_PORTS_NOT_WIRED = (
    "OPERATION_PORTS_NOT_WIRED",
    "The backend's production Operation reader and Dataverse writers are not wired. The stage service is built "
    "only in tests.",
    "apps/backend/src/modules/application/rcl-invoice-import/rcl-invoice-import.controller.ts ('production ports wired').",
)
ZERO_VAT_NOT_IN_BACKEND = (
    "ZERO_VAT_NOT_IN_BACKEND",
    "The backend has no zero-VAT rule. A blank row VAT is UNVERIFIABLE there, so the backend would refuse this "
    "invoice even though FastAPI accepts zero VAT under the approved template rule.",
    "apps/backend/src/modules/application/rcl-invoice-import/rcl-financial-reconciliation.ts (totalVatCheck).",
)


def _currency_gap(currency: str) -> tuple[str, str, str]:
    return (
        "CURRENCY_NOT_CONFIGURED",
        f"The backend has no verified currency id for {currency}. Only EGP is configured, so a {currency} "
        "Sales Line cannot be created.",
        "apps/backend/src/modules/application/rcl-invoice-import/rcl-dataverse-adapters.ts (CURRENCY_IDS_BY_CODE).",
    )


def backend_gaps(extraction: dict[str, Any]) -> list[dict[str, str]]:
    """Known backend limits that make safe submission of this extraction impossible. Empty means none is known."""
    gaps = [ROUTE_NOT_REGISTERED, LOGISTIC_SERVICE_NOT_VERIFIED, INVOICE_HEADER_REQUIRED, OPERATION_PORTS_NOT_WIRED]
    currencies = sorted({candidate["currency"] for candidate in extraction["salesLineCandidates"]})
    gaps.extend(_currency_gap(currency) for currency in currencies if currency != "EGP")
    if extraction["vatEvidence"]["zeroVatAccepted"]:
        gaps.append(ZERO_VAT_NOT_IN_BACKEND)
    return [{"code": code, "message": message, "evidence": evidence} for code, message, evidence in gaps]

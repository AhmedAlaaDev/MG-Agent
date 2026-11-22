"""RCL Sales: the extraction result, one Sales Line Candidate per physical charge row, and the backend payload.

The printed `Exch. Rate` is ignored everywhere in this module. It is not read for any amount, not
used in reconciliation or eligibility, and not written to any candidate or to the backend payload.
The generic parser still reads the column for legacy endpoints; this module drops it.

Pure functions only. No I/O, no outbound calls, no Dataverse or NestJS imports.
"""

from __future__ import annotations

import hashlib
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from app.domain.rules.rcl_sales_financials import (
    STATUS_RECONCILED,
    SalesLineAmounts,
    SalesTotals,
    reconcile_sales_invoice,
    vat_evidence,
)

TEMPLATE_ID = "RCL_FAR137_V1_2"
DOCUMENT_TYPE = "RCL_SALES_INVOICE"
STATUS_EXTRACTION_FAILED = "EXTRACTION_FAILED"
SERVICE_MAPPING_PENDING = "PENDING_BACKEND_MAPPING"
OPERATION_LINK_PENDING = "PENDING_BACKEND_MATCH"

# Parser fields that come from the Exch. Rate column. They are never a reason to refuse an invoice.
EXCHANGE_FIELDS = frozenset({"exchange_rate", "exchangeRate"})
# Keys that must not appear anywhere in an RCL Sales response or backend payload.
FORBIDDEN_KEYS = frozenset({"exchangeRate", "exchange_rate", "exchangeRateRaw", "exch"})

_REASONS = {
    STATUS_EXTRACTION_FAILED: "EXTRACTION_FAILED",
    "MISMATCH": "FINANCIAL_RECONCILIATION_FAILED",
    "UNVERIFIABLE": "FINANCIAL_RECONCILIATION_UNVERIFIABLE",
}


def build_rcl_sales_extraction(payload: dict[str, Any], *, file_sha256: str) -> dict[str, Any]:
    """The RCL Sales result for one parsed invoice. Extraction and financial status are separate."""
    errors = _without_exchange(payload["validation"]["errors"])
    warnings = _without_exchange(payload["validation"]["warnings"])
    extraction_ok = not errors
    lines = [_line_amounts(c) for c in payload["charges"]]
    totals = _totals(payload["totals"])
    result = reconcile_sales_invoice(lines, totals)
    status, checks = result.status, result.checks
    if not extraction_ok:
        status = STATUS_EXTRACTION_FAILED
    reasons = [] if status == STATUS_RECONCILED else [_REASONS.get(status, "FINANCIAL_RECONCILIATION_UNVERIFIABLE")]
    invoice_number = payload.get("invoiceNumber")
    bl_number = payload.get("blNumber")
    issuer = payload.get("issuer")
    return {
        "templateId": TEMPLATE_ID,
        "documentType": DOCUMENT_TYPE,
        "source": {"fileSha256": file_sha256},
        "invoice": {
            "number": invoice_number,
            "date": payload.get("invoiceDate"),
            "printDate": payload.get("invoicePrintDate"),
            "issuer": issuer,
            "reportingOffice": payload.get("reportingOffice"),
            "payee": payload.get("payee"),
            "printedBy": payload.get("printedBy"),
        },
        "customer": {
            "name": payload.get("customerName"),
            "address": payload.get("customerAddress"),
            "debtorCode": payload.get("debtorCode"),
            "taxRegistrationNumber": payload.get("customerTRN"),
        },
        "shipment": {
            "blNumber": bl_number,
            "containerNumbers": payload.get("containerNumbers", []),
            "vesselName": payload.get("vesselName"),
            "voyageNumber": payload.get("voyageNumber"),
            "etaEtd": payload.get("etaEtd"),
            "pol": {"code": payload.get("polCode"), "name": payload.get("polName")},
            "pod": {"code": payload.get("podCode"), "name": payload.get("podName")},
            "quotationReference": payload.get("quotationReference"),
            "customerReference": payload.get("customerReference"),
            "chargeCategory": payload.get("chargeCategory"),
            # Direction is not printed on the document, so it is not inferred from the invoice number.
            "direction": None,
            "operationLink": {"status": OPERATION_LINK_PENDING},
        },
        "salesLineCandidates": [_candidate(c, invoice_number, bl_number, issuer) for c in payload["charges"]],
        "totals": _printed_totals(payload["totals"]),
        "vatEvidence": vat_evidence(lines, totals, result.zero_vat_accepted),
        "validation": {"ok": extraction_ok, "errors": errors, "warnings": warnings},
        "financialReconciliation": {
            "status": status,
            "financialReconciled": status == STATUS_RECONCILED,
            "checks": [check.to_dict() for check in checks],
        },
        "submission": {"eligible": not reasons, "reasonCodes": reasons},
    }


def contains_forbidden_key(value: Any) -> Optional[str]:
    """Name of the first forbidden exchange-rate key found anywhere in the value, or None."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key in FORBIDDEN_KEYS:
                return key
            found = contains_forbidden_key(item)
            if found:
                return found
    elif isinstance(value, list):
        for item in value:
            found = contains_forbidden_key(item)
            if found:
                return found
    return None


def _without_exchange(issues: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [issue for issue in issues if issue.get("field") not in EXCHANGE_FIELDS]


def _dec(text: Optional[str]) -> Optional[Decimal]:
    if text is None or text == "":
        return None
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def _line_amounts(charge: dict[str, Any]) -> SalesLineAmounts:
    return SalesLineAmounts(
        row_number=charge["rowNumber"],
        currency=charge.get("currency"),
        quantity=_dec(charge.get("quantity")),
        rate=_dec(charge.get("rate")),
        amount_before_tax=_dec(charge.get("amountBeforeTax")),
        vat_percentage=_dec(charge.get("vatPercentage")),
        vat_amount=_dec(charge.get("vatAmount")),
        amount_after_tax=_dec(charge.get("amountAfterTax")),
        invoice_amount_egp=_dec(charge.get("invoiceAmountEGP")),
    )


def _totals(totals: dict[str, Any]) -> SalesTotals:
    sources = totals.get("sources", {})
    transaction = totals.get("transactionTotal") or {}
    return SalesTotals(
        payable_currency=totals.get("currency"),
        total_payable=_dec(totals.get("totalPayable")),
        vat_currency=(sources.get("vatAmount") or {}).get("currency"),
        total_vat=_dec(totals.get("vatAmount")),
        egp_total_printed=(sources.get("totalAmount") or {}).get("label") is not None,
        total_amount_egp=_dec(totals.get("totalAmount")),
        transaction_currency=transaction.get("currency"),
        transaction_total=_dec(transaction.get("amount")),
    )


def _printed_totals(totals: dict[str, Any]) -> dict[str, Any]:
    transaction = totals.get("transactionTotal") or {}
    sources = totals.get("sources", {})
    return {
        "payableCurrency": totals.get("currency"),
        "totalPayable": totals.get("totalPayable"),
        "vatCurrency": (sources.get("vatAmount") or {}).get("currency"),
        "printedVatTotal": totals.get("vatAmount"),
        "totalAmountEGP": totals.get("totalAmount"),
        "transactionCurrency": transaction.get("currency"),
        "transactionTotal": transaction.get("amount"),
    }


def _candidate(
    charge: dict[str, Any],
    invoice_number: Optional[str],
    bl_number: Optional[str],
    issuer: Optional[str],
) -> dict[str, Any]:
    """One physical charge row. The key is the invoice identity plus the row number and code, so
    two rows with the same code stay distinct and no candidate is merged."""
    row_number = charge["rowNumber"]
    code = charge.get("externalChargeCode")
    identity = f"RCL_SALES|{issuer or ''}|{invoice_number or ''}|{bl_number or ''}|row:{row_number}|code:{code or ''}"
    return {
        "sourceKey": hashlib.sha256(identity.encode("utf-8")).hexdigest(),
        "source": "RCL_FAR137",
        "sourceInvoiceNumber": invoice_number,
        "blNumber": bl_number,
        "rowNumber": row_number,
        "chargeCode": code,
        "logisticsServiceDescription": charge.get("description") or charge.get("descriptionRaw"),
        "rawDescription": charge.get("descriptionRaw"),
        "chargeSuffix": charge.get("suffix"),
        "sizeType": charge.get("sizeType"),
        "quantity": charge.get("quantity"),
        "currency": charge.get("currency"),
        "unitPrice": charge.get("rate"),
        "netAmount": charge.get("amountBeforeTax"),
        "vatPercentage": charge.get("vatPercentage"),
        "vatAmount": charge.get("vatAmount"),
        "grossAmount": charge.get("amountAfterTax"),
        "invoiceAmountEGP": charge.get("invoiceAmountEGP"),
        "serviceMappingStatus": SERVICE_MAPPING_PENDING,
    }

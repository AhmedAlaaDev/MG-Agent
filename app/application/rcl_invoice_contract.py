"""Public response contract for the standalone RCL invoice extraction API.

Pure functions only. This module performs no I/O and has no Dataverse, database, NestJS
or MG Operation dependency. It turns the deterministic parser output into the JSON shape
returned to callers, maps parser errors to the public error codes, and builds
source-data Sales Line candidates. It never invents internal service ids.
"""

from __future__ import annotations

from typing import Any, Optional

from app.domain.rules.rcl_invoice_financials import (
    STATUS_MISMATCH,
    STATUS_RECONCILED,
)
from app.infrastructure.pdf.parsers.pdf_rcl_import_invoice import PARSER_VERSION

# Public error codes and the HTTP status each one returns.
API_ERROR_STATUS: dict[str, int] = {
    "INVALID_PDF": 400,
    "FILE_TOO_LARGE": 413,
    "UNSUPPORTED_RCL_TEMPLATE": 422,
    "NATIVE_TEXT_UNAVAILABLE": 422,
    "MISSING_INVOICE_NUMBER": 422,
    "MISSING_BL_NUMBER": 422,
    "INVALID_CHARGE_TABLE": 422,
    "FINANCIAL_TOTAL_MISMATCH": 422,
    "FINANCIAL_RECONCILIATION_FAILED": 422,
    "FINANCIAL_RECONCILIATION_UNVERIFIABLE": 422,
    "UNSUPPORTED_CURRENCY_FORMAT": 422,
    "INVALID_HEADER_FIELD": 422,
    "VALIDATION_FAILED": 422,
}

# Why an extracted invoice may not be submitted. Empty when it may be.
_SUBMISSION_REASONS: dict[str, list[str]] = {
    STATUS_RECONCILED: [],
    "EXTRACTION_FAILED": ["EXTRACTION_FAILED"],
    STATUS_MISMATCH: ["FINANCIAL_RECONCILIATION_FAILED"],
    "UNVERIFIABLE": ["FINANCIAL_RECONCILIATION_UNVERIFIABLE"],
}

# When several errors apply, the first code in this list is reported as the primary code.
PRIMARY_ERROR_PRIORITY: tuple[str, ...] = (
    "INVALID_PDF",
    "FILE_TOO_LARGE",
    "UNSUPPORTED_RCL_TEMPLATE",
    "NATIVE_TEXT_UNAVAILABLE",
    "MISSING_INVOICE_NUMBER",
    "MISSING_BL_NUMBER",
    "INVALID_CHARGE_TABLE",
    "FINANCIAL_TOTAL_MISMATCH",
    "UNSUPPORTED_CURRENCY_FORMAT",
    "INVALID_HEADER_FIELD",
    "VALIDATION_FAILED",
)

_PARSER_TO_API: dict[str, str] = {
    "EMPTY_FILE": "INVALID_PDF",
    "MALFORMED_PDF": "INVALID_PDF",
    "ENCRYPTED_PDF": "INVALID_PDF",
    "NOT_A_PDF": "INVALID_PDF",
    "FILE_TOO_LARGE": "FILE_TOO_LARGE",
    "UNSUPPORTED_PAGE_COUNT": "UNSUPPORTED_RCL_TEMPLATE",
    "UNSUPPORTED_RCL_INVOICE_TEMPLATE": "UNSUPPORTED_RCL_TEMPLATE",
    "CHARGE_TABLE_NOT_FOUND": "INVALID_CHARGE_TABLE",
    "CHARGE_TABLE_END_NOT_FOUND": "INVALID_CHARGE_TABLE",
    "NATIVE_TEXT_UNAVAILABLE": "NATIVE_TEXT_UNAVAILABLE",
    "INVOICE_NUMBER_MISSING": "MISSING_INVOICE_NUMBER",
    "BL_NUMBER_MISSING": "MISSING_BL_NUMBER",
    "INVALID_INVOICE_NUMBER": "INVALID_HEADER_FIELD",
    "INVALID_BL_NUMBER": "INVALID_HEADER_FIELD",
    "INVALID_DATE": "INVALID_HEADER_FIELD",
    "INVALID_PORT_CODE": "INVALID_HEADER_FIELD",
    "NO_CHARGE_ROWS": "INVALID_CHARGE_TABLE",
    "CHARGE_TEXT_OUTSIDE_COLUMNS": "INVALID_CHARGE_TABLE",
    "CHARGE_COLUMN_MISSING": "INVALID_CHARGE_TABLE",
    "CHARGE_ROW_INCOMPLETE": "INVALID_CHARGE_TABLE",
    "CHARGE_ROW_NUMBER_INVALID": "INVALID_CHARGE_TABLE",
    "CHARGE_ROW_SEQUENCE_MISMATCH": "INVALID_CHARGE_TABLE",
    "INVALID_NUMERIC_VALUE": "INVALID_CHARGE_TABLE",
    "NEGATIVE_AMOUNT_NOT_SUPPORTED": "INVALID_CHARGE_TABLE",
    "INVALID_CURRENCY": "UNSUPPORTED_CURRENCY_FORMAT",
    "UNSUPPORTED_CURRENCY": "UNSUPPORTED_CURRENCY_FORMAT",
    "TOTAL_CURRENCY_NOT_FOUND": "UNSUPPORTED_CURRENCY_FORMAT",
    "PRINTED_TOTALS_DISAGREE": "FINANCIAL_TOTAL_MISMATCH",
}


def api_code_for(parser_code: str) -> str:
    """Map an internal parser or validation code to a public error code."""
    if parser_code in _PARSER_TO_API:
        return _PARSER_TO_API[parser_code]
    if parser_code.startswith(("ROW_", "TOTAL_")):
        return "FINANCIAL_TOTAL_MISMATCH"
    return "VALIDATION_FAILED"


def build_failure_envelope(
    issues: list[dict[str, Any]],
    warnings: Optional[list[dict[str, Any]]] = None,
) -> tuple[int, dict[str, Any]]:
    """Return (HTTP status, JSON body) for a rejected invoice. No charge data is returned."""
    errors = [_error_item(issue) for issue in issues]
    primary = _primary(errors)
    body = {
        "success": False,
        "error": {
            "code": primary,
            "message": _primary_message(errors, primary),
        },
        "errors": errors,
        "warnings": [_warning_item(w) for w in (warnings or [])],
    }
    return API_ERROR_STATUS[primary], body


def build_submission_rejection(payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """Return (422, body) for an invoice that may not be submitted because its amounts are not reconciled.

    The printed values are returned unchanged in `issues`; nothing is staged.
    """
    reconciliation = payload["financialReconciliation"]
    status = reconciliation["status"]
    if status == STATUS_MISMATCH:
        code = "FINANCIAL_RECONCILIATION_FAILED"
        message = "Invoice cannot be submitted because financial reconciliation failed."
    else:
        code = "FINANCIAL_RECONCILIATION_UNVERIFIABLE"
        message = "Invoice cannot be submitted because financial reconciliation could not be verified."
    body = {
        "success": False,
        "error": {
            "code": code,
            "message": message,
            "invoiceNumber": payload.get("invoiceNumber"),
            "financialStatus": status,
        },
        "issues": [_reconciliation_issue(check) for check in reconciliation["checks"] if check["status"] != "PASSED"],
    }
    return 422, body


def build_extraction_data(payload: dict[str, Any]) -> dict[str, Any]:
    """Public data object for an extracted invoice. Extraction succeeded; financial status is separate."""
    raw = payload.get("rawLabelValues", {})
    charges = [_charge(c) for c in payload["charges"]]
    totals = payload["totals"]
    invoice_number = payload.get("invoiceNumber")
    bl_number = payload.get("blNumber")
    return {
        "templateId": payload["templateId"],
        "parserVersion": PARSER_VERSION,
        "invoice": {
            "number": invoice_number,
            "numberRaw": _blank_to_none(raw.get("invoice_number")),
            "date": payload.get("invoiceDate"),
            "printDate": payload.get("invoicePrintDate"),
            "issuer": payload.get("issuer"),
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
            "blNumberRaw": _blank_to_none(raw.get("bl_text")),
            "containerNumbers": payload.get("containerNumbers", []),
            "containerNumbersRaw": _blank_to_none(raw.get("container_text")),
            "vesselName": payload.get("vesselName"),
            "voyageNumber": payload.get("voyageNumber"),
            "etaEtd": payload.get("etaEtd"),
            "pol": {"code": payload.get("polCode"), "name": payload.get("polName")},
            "pod": {"code": payload.get("podCode"), "name": payload.get("podName")},
            "quotationReference": payload.get("quotationReference"),
            "customerReference": payload.get("customerReference"),
            "chargeCategory": payload.get("chargeCategory"),
        },
        "charges": charges,
        "totals": {
            "transactionCurrency": (totals.get("transactionTotal") or {}).get("currency"),
            "transactionTotal": (totals.get("transactionTotal") or {}).get("amount"),
            "currency": totals.get("currency"),
            "subtotal": totals.get("amountBeforeTax"),
            "vat": totals.get("vatAmount"),
            "total": totals.get("totalAmount"),
            "totalPayable": totals.get("totalPayable"),
            "sources": totals.get("sources"),
        },
        "validation": {
            "ok": payload["validation"]["ok"],
            "errors": [],
            "warnings": [_warning_item(w) for w in payload["validation"]["warnings"]],
        },
        "financialReconciliation": _financial_reconciliation(payload),
        "submission": _submission(payload),
        "salesLineCandidates": [_sales_line_candidate(c, invoice_number, bl_number) for c in charges],
    }


def build_review_data(payload: dict[str, Any]) -> dict[str, Any]:
    """Extraction for a rejected invoice, for human review only.

    Nothing here is validated: every Sales Line candidate is marked `validated: false`,
    the top-level `readyForSalesLines` is false, and each charge lists the errors that
    belong to its row. Use this to inspect what was read, never to create records.
    """
    data = build_extraction_data(payload)
    errors = [_error_item(issue) for issue in payload["validation"]["errors"]]
    by_row: dict[Any, list[str]] = {}
    for error in errors:
        by_row.setdefault(error["rowNumber"], []).append(error["parserCode"])
    for charge in data["charges"]:
        charge["validationErrors"] = by_row.get(charge["rowNumber"], [])
    data["salesLineCandidates"] = [
        {**candidate, "validated": False} for candidate in data["salesLineCandidates"]
    ]
    data["validation"] = {
        "ok": False,
        "errors": errors,
        "warnings": [_warning_item(w) for w in payload["validation"]["warnings"]],
    }
    data["readyForSalesLines"] = False
    data["reviewOnly"] = True
    return data


def _financial_reconciliation(payload: dict[str, Any]) -> dict[str, Any]:
    return dict(payload["financialReconciliation"])


def _submission(payload: dict[str, Any]) -> dict[str, Any]:
    status = payload["financialReconciliation"]["status"]
    reasons = _SUBMISSION_REASONS.get(status, [status])
    return {"eligible": not reasons, "reasonCodes": list(reasons)}


def _reconciliation_issue(check: dict[str, Any]) -> dict[str, Any]:
    return {
        "code": check["code"],
        "checkId": check["checkId"],
        "status": check["status"],
        "rowNumber": check["rowNumber"],
        "field": check["field"],
        "currency": check["currency"],
        "expected": check["expected"],
        "actual": check["actual"],
        "difference": check["difference"],
        "message": check["message"],
    }


def _charge(c: dict[str, Any]) -> dict[str, Any]:
    return {
        "rowNumber": c["rowNumber"],
        "chargeCode": c["externalChargeCode"],
        "description": c["description"],
        "rawDescription": c["descriptionRaw"],
        "chargeSuffix": c["suffix"],
        "sizeType": c["sizeType"],
        "quantity": c["quantity"],
        "currency": c["currency"],
        "unitRate": c["rate"],
        "amountBeforeTax": c["amountBeforeTax"],
        "vatPercentage": c["vatPercentage"],
        "vatAmount": c["vatAmount"],
        "amountAfterTax": c["amountAfterTax"],
        "exchangeRate": c["exchangeRate"],
        "invoiceAmountEGP": c["invoiceAmountEGP"],
        "sources": c["sources"],
    }


def _sales_line_candidate(
    charge: dict[str, Any],
    invoice_number: Optional[str],
    bl_number: Optional[str],
) -> dict[str, Any]:
    """Source-data candidate for a future Sales Line consumer. Not a write payload."""
    return {
        "sourceInvoiceNumber": invoice_number,
        "blNumber": bl_number,
        "rowNumber": charge["rowNumber"],
        "chargeCode": charge["chargeCode"],
        "logisticsServiceDescription": charge["description"],
        "sizeType": charge["sizeType"],
        "quantity": charge["quantity"],
        "unitPrice": charge["unitRate"],
        "currency": charge["currency"],
        "netAmount": charge["amountBeforeTax"],
        "vatPercentage": charge["vatPercentage"],
        "vatAmount": charge["vatAmount"],
        "grossAmount": charge["amountAfterTax"],
        "exchangeRate": charge["exchangeRate"],
        "invoiceAmountEGP": charge["invoiceAmountEGP"],
    }


def _error_item(issue: dict[str, Any]) -> dict[str, Any]:
    parser_code = str(issue.get("code", "UNKNOWN"))
    return {
        "code": api_code_for(parser_code),
        "parserCode": parser_code,
        "message": issue.get("message", ""),
        "rowNumber": issue.get("rowNumber"),
        "field": issue.get("field"),
    }


def _warning_item(issue: dict[str, Any]) -> dict[str, Any]:
    return {
        "code": str(issue.get("code", "UNKNOWN")),
        "message": issue.get("message", ""),
        "rowNumber": issue.get("rowNumber"),
        "field": issue.get("field"),
    }


def _primary(errors: list[dict[str, Any]]) -> str:
    present = {e["code"] for e in errors}
    for code in PRIMARY_ERROR_PRIORITY:
        if code in present:
            return code
    return "VALIDATION_FAILED"


def _primary_message(errors: list[dict[str, Any]], primary: str) -> str:
    for error in errors:
        if error["code"] == primary:
            return error["message"]
    return "The invoice could not be validated"


def _blank_to_none(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None

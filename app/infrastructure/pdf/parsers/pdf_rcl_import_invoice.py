"""Deterministic parser for RCL Feeder import tax invoices (FAR137 report V.1.2).

Native PDF text only. Header values are read from label positions on the same
baseline. Charge rows are read from fixed column bands. No language model and no
fuzzy matching is used. Money is parsed to Decimal and checked by
app/domain/rules/rcl_invoice_financials.py. Nothing is written anywhere.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Optional, Sequence

import fitz

from app.domain.rules.rcl_invoice_financials import (
    FAILED,
    STATUS_EXTRACTION_FAILED,
    STATUS_RECONCILED,
    UNVERIFIABLE,
    ChargeAmounts,
    PrintedTotals,
    RclValidationIssue,
    ReconciliationCheck,
    reconcile_invoice,
)

MAX_PDF_BYTES = 10 * 1024 * 1024
PARSER_VERSION = "1.3.0"
ROW_TOLERANCE = 2.5

_MONEY_TOKEN = re.compile(r"-?\d{1,3}(?:,\d{3})*\.\d{2}|-?\d+\.\d{2}")
_PLAIN_NUMBER = re.compile(r"-?\d+(?:\.\d+)?")
_CHARGE_CODE = re.compile(r"([A-Z0-9]{3,10})-(.+?)(?:,\s*([A-Z]))?")
_CURRENCY_CODE = re.compile(r"[A-Z]{3}")
_CONTAINER = re.compile(r"[A-Z]{4}\d{7}")
_CHARGE_CATEGORY = re.compile(r"[A-Z][A-Za-z]* Charges")
_TOTAL_RULES = (
    ("total_payable", re.compile(r"Total Amount Payable in ([A-Z]{3})\b", re.IGNORECASE)),
    ("total_amount", re.compile(r"Total Amount in ([A-Z]{3})\b", re.IGNORECASE)),
    ("total_vat", re.compile(r"Total VAT amount in ([A-Z]{3})\b", re.IGNORECASE)),
)


@dataclass(frozen=True)
class PdfWord:
    text: str
    x0: float
    y0: float
    x1: float
    y1: float


@dataclass(frozen=True)
class RclInvoiceTemplate:
    template_id: str
    anchors: tuple[str, ...]
    page_count: int
    # Left edge of each text column (row number, description, size/type, currency), in PDF points.
    columns: tuple[tuple[str, float], ...]
    right_edge: float
    # Right edge of each right-aligned amount column. Amounts are matched by their right edge.
    numeric_right_edges: tuple[tuple[str, float], ...]
    # Words ending at or left of this x are text cells; words ending further right are table values.
    value_start: float


RCL_IMPORT_FAR137_V1_2 = RclInvoiceTemplate(
    template_id="RCL_IMPORT_TAX_INVOICE_FAR137_V1_2",
    anchors=(
        "Rcl Feeder Pte Ltd",
        "TAX INVOICE",
        "Invoice No.",
        "B/L No",
        "Manifest Charges",
        "Charge Description",
        "Total Amount Payable",
        "FAR137 INVOICE REPORT V.1.2",
    ),
    page_count=1,
    columns=(
        ("row_no", 20.0),
        ("description", 44.0),
        ("size_type", 176.0),
        ("quantity", 216.0),
        ("currency", 236.0),
        ("rate", 276.0),
        ("amount_before_tax", 322.0),
        ("vat_percentage", 366.0),
        ("vat_amount", 414.0),
        ("amount_after_tax", 460.0),
        ("exchange_rate", 502.0),
        ("invoice_amount", 565.0),
    ),
    right_edge=612.0,
    numeric_right_edges=(
        ("quantity", 222.4),
        ("rate", 301.3),
        ("amount_before_tax", 355.3),
        ("vat_percentage", 386.8),
        ("vat_amount", 436.3),
        ("amount_after_tax", 485.8),
        ("exchange_rate", 539.5),
        ("invoice_amount", 593.5),
    ),
    value_start=206.0,
)
RCL_TEMPLATES: tuple[RclInvoiceTemplate, ...] = (RCL_IMPORT_FAR137_V1_2,)

_REQUIRED_CELLS = (
    "description",
    "quantity",
    "currency",
    "rate",
    "amount_before_tax",
    "vat_percentage",
    "vat_amount",
    "amount_after_tax",
    "exchange_rate",
    "invoice_amount",
)
_MONEY_CELLS = (
    "quantity",
    "rate",
    "amount_before_tax",
    "vat_percentage",
    "vat_amount",
    "amount_after_tax",
    "exchange_rate",
    "invoice_amount",
)
# Header labels, longest first so "Invoice Print Date" wins over "Invoice Date".
_LABELS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("Invoice", "Print", "Date"), "invoice_print_date"),
    (("Invoice", "Date"), "invoice_date"),
    (("Invoice", "No."), "invoice_number"),
    (("Printed", "By"), "printed_by"),
    (("Attn.",), "customer_name"),
    (("Debtor",), "debtor_code"),
    (("CUSTOMER", "TRN"), "customer_trn"),
    (("Container", "No"), "container_text"),
    (("B/L", "No"), "bl_text"),
    (("Vessel/Voyage",), "vessel_voyage"),
    (("ETA/ETD",), "eta_etd"),
    (("Quotation",), "quotation_reference"),
    (("Cust", "Ref."), "customer_reference"),
    (("POL",), "pol"),
    (("POD",), "pod"),
)


class RclInvoiceParseError(Exception):
    """A file-level or template-level failure. The caller must not create records."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def parse_rcl_import_invoice_pdf(pdf_bytes: bytes) -> dict[str, Any]:
    """Parse one RCL import tax invoice PDF. Raises RclInvoiceParseError on failure."""
    if not pdf_bytes:
        raise RclInvoiceParseError("EMPTY_FILE", "The uploaded file is empty.")
    if len(pdf_bytes) > MAX_PDF_BYTES:
        raise RclInvoiceParseError("FILE_TOO_LARGE", "The PDF exceeds the maximum upload size.")
    document = _open_pdf(pdf_bytes)
    try:
        if document.is_encrypted or document.needs_pass:
            raise RclInvoiceParseError("ENCRYPTED_PDF", "Encrypted PDFs are not supported.")
        page_count = document.page_count
        words = _page_words(document[0]) if page_count else []
    finally:
        document.close()
    if not words:
        raise RclInvoiceParseError(
            "NATIVE_TEXT_UNAVAILABLE",
            "The PDF has no native text layer. OCR is not enabled for this template.",
        )
    return parse_rcl_import_invoice_words(words, page_count=page_count)


def parse_rcl_import_invoice_words(
    words: Sequence[PdfWord],
    *,
    page_count: int = 1,
) -> dict[str, Any]:
    """Parse the words of the first page. Values are reported as printed; nothing is recalculated."""
    rows = _group_rows(words)
    template = _identify_template(rows)
    if page_count != template.page_count:
        raise RclInvoiceParseError(
            "UNSUPPORTED_PAGE_COUNT",
            f"Template {template.template_id} expects {template.page_count} page(s), got {page_count}.",
        )
    desc_index = next((i for i, row in enumerate(rows) if any(w.text == "Description" for w in row)), None)
    if desc_index is None:
        raise RclInvoiceParseError("CHARGE_TABLE_NOT_FOUND", "The charge table header was not found.")

    issues: list[RclValidationIssue] = []
    header = _read_header(rows, desc_index, issues)
    end_index = next(
        (i for i in range(desc_index + 1, len(rows)) if _row_text(rows[i]).startswith("Amount Due")),
        None,
    )
    if end_index is None:
        raise RclInvoiceParseError("CHARGE_TABLE_END_NOT_FOUND", "The charge table end marker was not found.")

    charges = _read_charges(rows, desc_index, end_index, template, issues)
    if not charges:
        issues.append(_issue("NO_CHARGE_ROWS", "No charge rows were parsed", "error"))
    totals_raw = _read_totals(rows)
    issues.append(
        _issue(
            "FINANCIAL_VALUES_NOT_VERIFIED",
            "Amounts are reported as printed in the document. They are checked against each other, not against the source ledger.",
            "warning",
        )
    )
    reconciliation_status, checks = _reconcile(charges, totals_raw)
    return _payload(template, header, charges, totals_raw, issues, reconciliation_status, checks)


def _open_pdf(pdf_bytes: bytes) -> fitz.Document:
    try:
        return fitz.open(stream=pdf_bytes, filetype="pdf")
    except (fitz.EmptyFileError, fitz.FileDataError) as exc:
        raise RclInvoiceParseError("MALFORMED_PDF", "The file is not a readable PDF.") from exc


def _page_words(page: fitz.Page) -> list[PdfWord]:
    return [
        PdfWord(text=str(w[4]), x0=float(w[0]), y0=float(w[1]), x1=float(w[2]), y1=float(w[3]))
        for w in page.get_text("words")
        if str(w[4]).strip()
    ]


def _group_rows(words: Sequence[PdfWord]) -> list[list[PdfWord]]:
    rows: list[list[PdfWord]] = []
    for word in sorted(words, key=lambda w: (w.y0, w.x0)):
        if rows and word.y0 - rows[-1][0].y0 <= ROW_TOLERANCE:
            rows[-1].append(word)
        else:
            rows.append([word])
    return [sorted(row, key=lambda w: w.x0) for row in rows]


def _row_text(row: Sequence[PdfWord]) -> str:
    return " ".join(w.text for w in row)


def _squash(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().casefold()


def _identify_template(rows: Sequence[Sequence[PdfWord]]) -> RclInvoiceTemplate:
    page_text = _squash(" ".join(_row_text(row) for row in rows))
    for template in RCL_TEMPLATES:
        if all(_squash(anchor) in page_text for anchor in template.anchors):
            return template
    raise RclInvoiceParseError(
        "UNSUPPORTED_RCL_INVOICE_TEMPLATE",
        "The PDF does not match a supported RCL import invoice template.",
    )


def _split_labels(row: Sequence[PdfWord]) -> tuple[dict[str, str], list[str]]:
    """Return label values on this row and any free text before the first label."""
    texts = [w.text for w in row]
    starts: list[tuple[int, int, str]] = []
    index = 0
    while index < len(texts):
        match = next(
            (label for label in _LABELS if tuple(texts[index : index + len(label[0])]) == label[0]),
            None,
        )
        if match is None:
            index += 1
            continue
        starts.append((index, len(match[0]), match[1]))
        index += len(match[0])
    first = starts[0][0] if starts else len(texts)
    free = [t for t in texts[:first] if t != ":"]
    values: dict[str, str] = {}
    for position, (start, length, key) in enumerate(starts):
        end = starts[position + 1][0] if position + 1 < len(starts) else len(texts)
        values[key] = " ".join(t for t in texts[start + length : end] if t != ":")
    return values, free


def _read_header(
    rows: Sequence[Sequence[PdfWord]],
    desc_index: int,
    issues: list[RclValidationIssue],
) -> dict[str, Any]:
    header_rows = rows[:desc_index]
    values: dict[str, str] = {}
    issuer_index = None
    attn_index = None
    charge_category = None
    for index, row in enumerate(header_rows):
        row_values, free = _split_labels(row)
        for key, value in row_values.items():
            values.setdefault(key, value)
        if _row_text(row) == "Rcl Feeder Pte Ltd":
            issuer_index = index
        if "customer_name" in row_values:
            attn_index = index
        if not row_values and _CHARGE_CATEGORY.fullmatch(" ".join(free)):
            charge_category = " ".join(free)

    issuer = _row_text(header_rows[issuer_index]) if issuer_index is not None else None
    reporting_office = _next_free_text(header_rows, issuer_index)
    customer_address = _address_lines(header_rows, attn_index)
    payee = _payee(rows)

    invoice_number = _normalize_code(values.get("invoice_number", ""))
    bl_number = _normalize_code(values.get("bl_text", ""))
    containers = [c for c in re.split(r"[,\s]+", values.get("container_text", "")) if c]
    pol_code, pol_name = _split_port(values.get("pol", ""))
    pod_code, pod_name = _split_port(values.get("pod", ""))
    vessel_name, voyage_number = _split_vessel(values.get("vessel_voyage", ""))
    invoice_date = _iso_date(values.get("invoice_date", ""), "invoice_date", issues)
    print_date = _iso_date(values.get("invoice_print_date", ""), "invoice_print_date", issues)
    eta_etd = _iso_date(values.get("eta_etd", ""), "eta_etd", issues)

    _validate_header(
        issues,
        invoice_number=invoice_number,
        bl_number=bl_number,
        containers=containers,
        invoice_date=invoice_date,
        print_date=print_date,
        pol_code=pol_code,
        pod_code=pod_code,
    )
    return {
        "issuer": issuer,
        "reportingOffice": reporting_office,
        "payee": payee,
        "invoiceNumber": invoice_number or None,
        "invoiceDate": invoice_date,
        "invoicePrintDate": print_date,
        "printedBy": values.get("printed_by") or None,
        "customerName": values.get("customer_name") or None,
        "customerAddress": customer_address,
        "debtorCode": values.get("debtor_code") or None,
        "customerTRN": values.get("customer_trn") or None,
        "blNumber": bl_number or None,
        "containerNumbers": containers,
        "vesselName": vessel_name,
        "voyageNumber": voyage_number,
        "etaEtd": eta_etd,
        "polCode": pol_code,
        "polName": pol_name,
        "podCode": pod_code,
        "podName": pod_name,
        "quotationReference": values.get("quotation_reference") or None,
        "customerReference": values.get("customer_reference") or None,
        "chargeCategory": charge_category,
        "rawLabelValues": dict(values),
    }


def _next_free_text(rows: Sequence[Sequence[PdfWord]], index: Optional[int]) -> Optional[str]:
    """Text of the row directly below `index` when that row carries no labels."""
    if index is None or index + 1 >= len(rows):
        return None
    values, free = _split_labels(rows[index + 1])
    if values or not free:
        return None
    return " ".join(free)


def _address_lines(rows: Sequence[Sequence[PdfWord]], index: Optional[int]) -> Optional[str]:
    """Free text on the rows below the customer name, one line each, until a row has none.

    A continuation line can share its baseline with header labels (for example "Invoice Date"),
    so only the text before the first label is taken from such a row.
    """
    if index is None:
        return None
    lines: list[str] = []
    for row in rows[index + 1 :]:
        _, free = _split_labels(row)
        if not free:
            break
        lines.append(" ".join(free))
    return "\n".join(lines) or None


def _payee(rows: Sequence[Sequence[PdfWord]]) -> Optional[str]:
    match = re.search(r"Amount Due to (.+?) In\b", " ".join(_row_text(r) for r in rows))
    return match.group(1).strip() if match else None


def _normalize_code(raw: str) -> str:
    return re.sub(r"\s+", "", raw).upper()


def _split_port(raw: str) -> tuple[Optional[str], Optional[str]]:
    match = re.fullmatch(r"([A-Z]{5})\s*-\s*(.+)", raw.strip())
    if not match:
        return None, None
    return match.group(1), match.group(2).strip()


def _split_vessel(raw: str) -> tuple[Optional[str], Optional[str]]:
    text = raw.strip()
    if not text:
        return None, None
    if "/" not in text:
        return text, None
    vessel, voyage = text.rsplit("/", 1)
    return vessel.strip() or None, voyage.strip() or None


def _iso_date(raw: str, field: str, issues: list[RclValidationIssue]) -> Optional[str]:
    if not raw:
        return None
    try:
        return datetime.strptime(raw.strip(), "%d/%m/%Y").date().isoformat()
    except ValueError:
        issues.append(_issue("INVALID_DATE", f"{field} '{raw}' is not a valid DD/MM/YYYY date", "error", field=field))
        return None


def _validate_header(
    issues: list[RclValidationIssue],
    *,
    invoice_number: str,
    bl_number: str,
    containers: list[str],
    invoice_date: Optional[str],
    print_date: Optional[str],
    pol_code: Optional[str],
    pod_code: Optional[str],
) -> None:
    if not invoice_number:
        issues.append(_issue("INVOICE_NUMBER_MISSING", "Invoice number is missing", "error", field="invoice_number"))
    elif not re.fullmatch(r"[A-Z0-9]{4,30}", invoice_number):
        issues.append(_issue("INVALID_INVOICE_NUMBER", "Invoice number has an unexpected format", "error", field="invoice_number"))
    if not bl_number:
        issues.append(_issue("BL_NUMBER_MISSING", "B/L number is missing", "error", field="bl_number"))
    elif not re.fullmatch(r"[A-Z0-9]{6,20}", bl_number):
        issues.append(_issue("INVALID_BL_NUMBER", "B/L number has an unexpected format", "error", field="bl_number"))
    if not containers:
        issues.append(_issue("CONTAINER_MISSING", "No container number was printed", "warning", field="container_number"))
    for container in containers:
        if not _CONTAINER.fullmatch(container):
            issues.append(
                _issue("CONTAINER_FORMAT_UNUSUAL", f"Container '{container}' is not in ISO 6346 form", "warning", field="container_number")
            )
    if invoice_date and print_date and print_date < invoice_date:
        issues.append(
            _issue(
                "PRINT_DATE_BEFORE_INVOICE_DATE",
                "Invoice print date is earlier than the invoice date. Confirm this is expected.",
                "warning",
                field="invoice_print_date",
            )
        )
    if pol_code is None:
        issues.append(_issue("INVALID_PORT_CODE", "Port of loading is missing or not a 5-letter code", "error", field="pol"))
    if pod_code is None:
        issues.append(_issue("INVALID_PORT_CODE", "Port of discharge is missing or not a 5-letter code", "error", field="pod"))


def _assign_columns(
    row: Sequence[PdfWord],
    template: RclInvoiceTemplate,
) -> tuple[dict[str, list[str]], list[PdfWord]]:
    cells: dict[str, list[str]] = {}
    stray: list[PdfWord] = []
    for word in row:
        name = _cell_for(word, template)
        if name is None:
            stray.append(word)
        else:
            cells.setdefault(name, []).append(word.text)
    return cells, stray


def _cell_for(word: PdfWord, template: RclInvoiceTemplate) -> Optional[str]:
    """Text cells are matched by left edge. Amounts are right-aligned, so they are matched by right edge.

    A wide amount such as 13,346.14 starts left of its column, so its left edge would place it in
    the column before.
    """
    is_currency = _CURRENCY_CODE.fullmatch(word.text) is not None and _column_for(word.x0, template) == "currency"
    if word.x1 <= template.value_start or is_currency:
        return _column_for(word.x0, template)
    if word.x0 >= template.right_edge:
        return None
    return min(template.numeric_right_edges, key=lambda column: abs(word.x1 - column[1]))[0]


def _column_for(x0: float, template: RclInvoiceTemplate) -> Optional[str]:
    found: Optional[str] = None
    for name, start in template.columns:
        if x0 >= start:
            found = name
    if found is None or x0 >= template.right_edge:
        return None
    return found


def _read_charges(
    rows: Sequence[Sequence[PdfWord]],
    desc_index: int,
    end_index: int,
    template: RclInvoiceTemplate,
    issues: list[RclValidationIssue],
) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    for index in range(desc_index + 1, end_index):
        cells, stray = _assign_columns(rows[index], template)
        if not blocks and not cells.get("row_no"):
            continue  # column headings above the first charge row
        for word in stray:
            issues.append(
                _issue(
                    "CHARGE_TEXT_OUTSIDE_COLUMNS",
                    f"Text '{word.text}' at x={word.x0:.1f} is outside the charge table",
                    "error",
                )
            )
        if cells.get("row_no"):
            number = " ".join(cells["row_no"])
            if not re.fullmatch(r"\d{1,3}", number):
                issues.append(_issue("CHARGE_ROW_NUMBER_INVALID", f"Row number '{number}' is invalid", "error"))
                continue
            blocks.append({"row_number": int(number), "cells": cells})
        elif [name for name in cells if name != "description"]:
            issues.append(
                _issue(
                    "CHARGE_ROW_INCOMPLETE",
                    f"Row {blocks[-1]['row_number']} continues into a numeric column, which is not supported",
                    "error",
                    row_number=blocks[-1]["row_number"],
                )
            )
        else:
            blocks[-1]["cells"].setdefault("description", []).extend(cells.get("description", []))

    charges = [_charge_from_block(block, issues) for block in blocks]
    sequence = [c["rowNumber"] for c in charges]
    if sequence != list(range(1, len(sequence) + 1)):
        issues.append(_issue("CHARGE_ROW_SEQUENCE_MISMATCH", f"Row numbers are {sequence}", "error"))
    return charges


_COLUMN_LABELS: dict[str, str] = {
    "description": "Charge Description",
    "size_type": "Size/ Type",
    "quantity": "Qty",
    "currency": "Curr",
    "rate": "Rate",
    "amount_before_tax": "Charge Amount before tax",
    "vat_percentage": "Tax% (VAT)",
    "vat_amount": "Tax Amount",
    "amount_after_tax": "Charge Amount after tax",
    "exchange_rate": "Exch. Rate",
    "invoice_amount": "Invoice Amount (EGP)",
}
# Numeric cells: checked for a readable number, never recalculated.
_NUMERIC_CELLS = (
    "quantity",
    "rate",
    "amount_before_tax",
    "vat_percentage",
    "vat_amount",
    "amount_after_tax",
    "exchange_rate",
    "invoice_amount",
)
# Output field -> source cell.
_CHARGE_FIELD_CELLS: dict[str, str] = {
    "sizeType": "size_type",
    "description": "description",
    "quantity": "quantity",
    "unitRate": "rate",
    "amountBeforeTax": "amount_before_tax",
    "vatPercentage": "vat_percentage",
    "vatAmount": "vat_amount",
    "amountAfterTax": "amount_after_tax",
    "exchangeRate": "exchange_rate",
    "invoiceAmountEGP": "invoice_amount",
}
# Cells printed in the row's own currency. The invoice-amount column is always EGP.
_ROW_CURRENCY_CELLS = ("rate", "amount_before_tax", "vat_amount", "amount_after_tax")


def _charge_from_block(block: dict[str, Any], issues: list[RclValidationIssue]) -> dict[str, Any]:
    row_number: int = block["row_number"]
    raw = {name: " ".join(block["cells"].get(name, [])) for name in _COLUMN_LABELS}
    for name in _REQUIRED_CELLS:
        if not raw[name]:
            issues.append(
                _issue(
                    "CHARGE_CELL_MISSING",
                    f"Row {row_number} has no printed {_COLUMN_LABELS[name]}",
                    "warning",
                    row_number,
                    name,
                )
            )
    for name in _NUMERIC_CELLS:
        if raw[name] and _decimal(raw[name]) is None:
            issues.append(
                _issue(
                    "INVALID_NUMERIC_VALUE",
                    f"Row {row_number} {name} '{raw[name]}' cannot be read as a number",
                    "error",
                    row_number,
                    name,
                )
            )
    currency = raw["currency"]
    if currency and not re.fullmatch(r"[A-Z]{3}", currency):
        issues.append(
            _issue(
                "INVALID_CURRENCY",
                f"Row {row_number} currency '{currency}' is not a currency code",
                "error",
                row_number,
                "currency",
            )
        )

    code, description, suffix = _split_charge_description(raw["description"])
    charge: dict[str, Any] = {
        "rowNumber": row_number,
        "externalChargeCode": code,
        "descriptionRaw": raw["description"] or None,
        "description": description or None,
        "suffix": suffix,
        "sizeType": raw["size_type"] or None,
        "quantity": _text(raw["quantity"]),
        "currency": currency or None,
        "rate": _text(raw["rate"]),
        "amountBeforeTax": _text(raw["amount_before_tax"]),
        "vatPercentage": _text(raw["vat_percentage"]),
        "vatAmount": _text(raw["vat_amount"]),
        "amountAfterTax": _text(raw["amount_after_tax"]),
        "exchangeRate": _text(raw["exchange_rate"]),
        "invoiceAmountEGP": _text(raw["invoice_amount"]),
    }
    charge["sources"] = _charge_sources(raw)
    return charge


def _charge_sources(raw: dict[str, str]) -> dict[str, Any]:
    """Where each printed value came from. A blank cell is recorded as not printed."""
    currency = raw["currency"] or None
    sources: dict[str, Any] = {}
    for field, cell in _CHARGE_FIELD_CELLS.items():
        entry: dict[str, Any] = {"column": _COLUMN_LABELS[cell], "printed": bool(raw[cell])}
        if cell in _ROW_CURRENCY_CELLS:
            entry["currency"] = currency
        elif cell == "invoice_amount":
            entry["currency"] = "EGP"
        sources[field] = entry
    return sources


def _split_charge_description(raw: str) -> tuple[Optional[str], str, Optional[str]]:
    """'30490-LIFT OFF CHARGE, A' -> ('30490', 'LIFT OFF CHARGE', 'A'). Raw text is kept by the caller."""
    match = _CHARGE_CODE.fullmatch(raw.strip())
    if not match:
        return None, raw.strip(), None
    return match.group(1), match.group(2).strip(), match.group(3)


def _read_totals(rows: Sequence[Sequence[PdfWord]]) -> dict[str, tuple[str, Optional[str]]]:
    found: dict[str, tuple[str, Optional[str]]] = {}
    for key, pattern in _TOTAL_RULES:
        for row in rows:
            match = pattern.search(_row_text(row))
            if not match:
                continue
            amount = next((w.text for w in reversed(row) if _MONEY_TOKEN.fullmatch(w.text)), None)
            found[key] = (match.group(1).upper(), amount)
            break
    return found





def _reconcile(
    charges: Sequence[dict[str, Any]],
    totals_raw: dict[str, tuple[str, Optional[str]]],
) -> tuple[str, list[ReconciliationCheck]]:
    """Check the printed amounts against each other. Printed values are never changed."""
    totals = PrintedTotals(
        currency=_totals_currency(totals_raw),
        total_vat=_printed_decimal(totals_raw, "total_vat"),
        total_amount=_printed_decimal(totals_raw, "total_amount") if _is_egp(totals_raw, "total_amount") else None,
        total_payable=_printed_decimal(totals_raw, "total_payable"),
    )
    return reconcile_invoice(
        [_charge_amounts(charge) for charge in charges],
        totals,
        require_total_amount=_is_egp(totals_raw, "total_amount"),
    )


def _charge_amounts(charge: dict[str, Any]) -> ChargeAmounts:
    numbers = {
        "quantity": charge["quantity"],
        "rate": charge["rate"],
        "amount_before_tax": charge["amountBeforeTax"],
        "vat_percentage": charge["vatPercentage"],
        "vat_amount": charge["vatAmount"],
        "amount_after_tax": charge["amountAfterTax"],
        "exchange_rate": charge["exchangeRate"],
        "invoice_amount": charge["invoiceAmountEGP"],
    }
    return ChargeAmounts(
        row_number=charge["rowNumber"],
        currency=charge["currency"],
        **{name: _decimal(raw) if raw else None for name, raw in numbers.items()},
    )


def _printed_decimal(totals_raw: dict[str, tuple[str, Optional[str]]], key: str) -> Optional[Decimal]:
    raw = totals_raw.get(key, (None, None))[1]
    return _decimal(raw) if raw else None


def _is_egp(totals_raw: dict[str, tuple[str, Optional[str]]], key: str) -> bool:
    return key in totals_raw and totals_raw[key][0] == "EGP"


def _transaction_total(totals_raw: dict[str, tuple[str, Optional[str]]]) -> Optional[tuple[str, str]]:
    """A printed total in a foreign currency, for example "Total Amount in USD". Returns (currency, printed text)."""
    found = totals_raw.get("total_amount")
    if not found or found[0] == "EGP" or not found[1]:
        return None
    if _decimal(found[1]) is None:
        return None
    return found[0], _text(found[1])


def _totals_currency(totals_raw: dict[str, tuple[str, Optional[str]]]) -> Optional[str]:
    return next((totals_raw[k][0] for k in ("total_payable", "total_amount", "total_vat") if k in totals_raw), None)


def _totals_sources(totals_raw: dict[str, tuple[str, Optional[str]]]) -> dict[str, Any]:
    """Where each printed total came from, with its label and currency."""
    prefixes = {
        "vatAmount": ("total_vat", "Total VAT amount in"),
        "totalAmount": ("total_amount", "Total Amount in"),
        "totalPayable": ("total_payable", "Total Amount Payable in"),
    }
    sources: dict[str, Any] = {
        "amountBeforeTax": {"printed": False, "label": None, "reason": "not printed in this template"},
    }
    for field, (key, prefix) in prefixes.items():
        currency, raw = totals_raw.get(key, (None, None))
        sources[field] = {
            "label": f"{prefix} {currency}" if currency else None,
            "printed": bool(raw),
            "currency": currency,
        }
    if not _is_egp(totals_raw, "total_amount"):
        # "Total Amount in <currency>" is a transaction total, not the EGP total.
        sources["totalAmount"] = {"label": None, "printed": False, "currency": None, "reason": "no EGP total printed"}
    transaction = _transaction_total(totals_raw)
    sources["transactionTotal"] = {
        "label": f"Total Amount in {transaction[0]}" if transaction else None,
        "printed": transaction is not None,
        "currency": transaction[0] if transaction else None,
    }
    return sources


def _payload(
    template: RclInvoiceTemplate,
    header: dict[str, Any],
    charges: list[dict[str, Any]],
    totals_raw: dict[str, tuple[str, Optional[str]]],
    issues: list[RclValidationIssue],
    reconciliation_status: str,
    checks: list[ReconciliationCheck],
) -> dict[str, Any]:
    errors = [i.to_dict() for i in issues if i.severity == "error"]
    warnings = [i.to_dict() for i in issues if i.severity == "warning"]
    # Extraction problems take precedence: an invoice that was not read cannot be reconciled.
    status = STATUS_EXTRACTION_FAILED if errors else reconciliation_status
    transaction = _transaction_total(totals_raw)
    return {
        "templateId": template.template_id,
        **header,
        "charges": charges,
        "totals": {
            "currency": _totals_currency(totals_raw),
            # This template does not print a subtotal, so none is derived.
            "amountBeforeTax": None,
            "vatAmount": _text(totals_raw.get("total_vat", (None, None))[1]),
            "totalAmount": _text(totals_raw["total_amount"][1]) if _is_egp(totals_raw, "total_amount") else None,
            "transactionTotal": {"currency": transaction[0], "amount": transaction[1]} if transaction else None,
            "totalPayable": _text(totals_raw.get("total_payable", (None, None))[1]),
            "sources": _totals_sources(totals_raw),
        },
        "validation": {
            "ok": not errors,
            "errors": errors,
            "warnings": warnings,
        },
        "financialReconciliation": {
            "status": status,
            "financialReconciled": status == STATUS_RECONCILED,
            "checks": [check.to_dict() for check in checks],
            "errors": [c.to_issue().to_dict() for c in checks if c.status == FAILED],
            "warnings": [c.to_issue().to_dict() for c in checks if c.status == UNVERIFIABLE],
        },
    }


def _text(raw: str) -> Optional[str]:
    return raw.replace(",", "") if raw else None


def _decimal(raw: str) -> Optional[Decimal]:
    cleaned = raw.replace(",", "").strip()
    if not _PLAIN_NUMBER.fullmatch(cleaned):
        return None
    return Decimal(cleaned)


def _issue(
    code: str,
    message: str,
    severity: str,
    row_number: Optional[int] = None,
    field: Optional[str] = None,
) -> RclValidationIssue:
    return RclValidationIssue(code, message, severity, row_number, field)

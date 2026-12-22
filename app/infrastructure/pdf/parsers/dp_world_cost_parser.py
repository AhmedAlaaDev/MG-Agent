"""DP World Sokhna supplier cost invoices (template DP_WORLD_SOKHNA_COST_INVOICE_V1).

Deterministic extraction from PyMuPDF's native text layer and word geometry. No OCR and no AI model is used.
Printed values are kept exactly as printed. Decimal arithmetic is used only to check them, never to replace them.

Each page with a "SALES - INVOICE" heading and an "Invoice No:" label is one invoice. A page without that header
is refused, because its invoice boundary cannot be proven.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

TEMPLATE_ID = "DP_WORLD_SOKHNA_COST_INVOICE_V1"
DOCUMENT_TYPE = "RCL_COST_INVOICE"
SUPPLIER_NAME = "DP World"

# Column geometry measured on the supplied documents (PDF points; page 595 x 842).
HEADER_VALUE_X_MIN = 250.0  # header values start at x of about 285 or more; labels end before 200
ROW_NUMBER_X_MAX = 60.0  # the "#" column sits at about x 43-49
DESCRIPTION_X_MIN = 60.0
DESCRIPTION_X_MAX = 300.0  # "Rate" column starts at about x 345
NUMBER_X_MIN = 300.0  # rate, quantity and amount are all to the right of the description
TOTALS_VALUE_X_MIN = 480.0  # Sub Total, VAT and final amounts sit in the right-hand column
LINE_TOLERANCE = 3.0  # words within 3 points vertically are on the same line
FOOTER_Y_MIN = 795.0  # "Page n of m" sits at y of about 799-800; an Arabic footer line sits at about 782
DESCRIPTION_LEAD = 3.0  # a row's description may sit a few points below its numbers

_MONEY = re.compile(r"^\d{1,3}(?:,\d{3})*\.\d+$|^\d+\.\d+$")
_ROW_NUMBER = re.compile(r"^\d{1,3}$")
_CURRENCY_HEADER = re.compile(r"^\((USD|EGP)\)$")
_PAGE_FOOTER = re.compile(r"Page (\d+) of (\d+)")

# (label, number of label words, field name). The label words are the first words of a header line.
HEADER_LABELS = (
    ("Invoice No:", 2, "invoiceNumber"),
    ("Invoice Date:", 2, "invoiceDateTime"),
    ("Date:", 1, "documentDate"),
    ("Messers:", 1, "billedPartyRaw"),
    ("Vessel Type:", 2, "vesselType"),
    ("Vessel:", 1, "vesselRaw"),
    ("Arrival:", 1, "arrivalDateTime"),
    ("Berth:", 1, "berthDateTime"),
    ("Departure:", 1, "departureDateTime"),
    ("Nationality:", 1, "nationality"),
    ("GRT:", 1, "grt"),
    ("Currency:", 1, "currency"),
)


class CostParseError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Word:
    x0: float
    y0: float
    text: str


@dataclass
class ChargeRow:
    rowNumber: int
    rawDescription: str
    rate: Decimal
    quantity: Decimal
    amount: Decimal
    rawRate: str
    rawQuantity: str
    rawAmount: str


@dataclass
class InvoicePage:
    physicalPage: int
    printedPage: int | None
    printedPageCount: int | None
    invoiceNumber: str
    fields: dict[str, str | None]
    currency: str | None
    tableCurrency: str
    rows: list[ChargeRow]
    subtotal: Decimal | None
    vat: Decimal | None
    total: Decimal | None
    rawSubtotal: str | None
    rawVat: str | None
    rawTotal: str | None
    totalInWords: str | None
    supplierEvidence: str | None
    notes: list[str] = field(default_factory=list)


def group_lines(words: list[Word]) -> list[list[Word]]:
    """Words on the same baseline, left to right, in top-to-bottom order."""
    lines: list[list[Word]] = []
    for word in sorted(words, key=lambda w: (w.y0, w.x0)):
        if lines and abs(word.y0 - lines[-1][0].y0) <= LINE_TOLERANCE:
            lines[-1].append(word)
        else:
            lines.append([word])
    return [sorted(line, key=lambda w: w.x0) for line in lines]


def _text(line: list[Word]) -> str:
    return " ".join(word.text for word in line)


def _number(text: str) -> Decimal:
    try:
        return Decimal(text.replace(",", ""))
    except InvalidOperation as exc:  # pragma: no cover - guarded by _MONEY
        raise CostParseError("INVALID_NUMBER", f"Not a printed amount: {text!r}") from exc


def _header_value(line: list[Word], label_words: int) -> str:
    return " ".join(word.text for word in line[label_words:])


def _parse_header(lines: list[list[Word]]) -> dict[str, str | None]:
    fields: dict[str, str | None] = {name: None for _, _, name in HEADER_LABELS}
    for line in lines:
        text = _text(line)
        for label, label_words, name in HEADER_LABELS:
            if text.startswith(label):
                value = _header_value(line, label_words).strip()
                fields[name] = value or None
                break
    vessel = fields.pop("vesselRaw")
    if vessel:
        name, _, voyage = vessel.partition(",")
        fields["vesselName"] = name.strip() or None
        fields["voyageReference"] = voyage.strip() or None
    else:
        fields["vesselName"] = None
        fields["voyageReference"] = None
    return fields


def _find_table_header(lines: list[list[Word]]) -> tuple[int, str]:
    for index, line in enumerate(lines):
        if {"Description", "Rate", "Qty", "Amount"} <= {word.text for word in line}:
            for word in line:
                match = _CURRENCY_HEADER.match(word.text)
                if match:
                    return index, match.group(1)
            raise CostParseError("UNSUPPORTED_TEMPLATE", "The charge table has no (USD) or (EGP) amount heading.")
    raise CostParseError("UNSUPPORTED_TEMPLATE", "The charge table header was not found.")


def _is_terminator(line: list[Word]) -> bool:
    return line[0].text in {"Sub", "VAT", "Only"}


def _parse_rows(lines: list[list[Word]], start: int, end: int) -> list[ChargeRow]:
    anchors: list[tuple[int, list[Word]]] = []
    for index in range(start, end):
        line = lines[index]
        first = line[0]
        if first.x0 < ROW_NUMBER_X_MAX and _ROW_NUMBER.match(first.text):
            anchors.append((index, line))
    rows: list[ChargeRow] = []
    table_bottom = lines[end][0].y0 if end < len(lines) else float("inf")
    for position, (index, line) in enumerate(anchors):
        numbers = [word for word in line if word.x0 >= NUMBER_X_MIN and _MONEY.match(word.text)]
        if len(numbers) != 3:
            raise CostParseError(
                "INVALID_CHARGE_ROW",
                f"Row {line[0].text} does not have exactly one rate, quantity and amount.",
            )
        rate_word, quantity_word, amount_word = numbers
        band_top = line[0].y0 - DESCRIPTION_LEAD
        next_top = anchors[position + 1][1][0].y0 if position + 1 < len(anchors) else table_bottom
        band_bottom = next_top - DESCRIPTION_LEAD
        description_words = [
            word
            for row_line in lines[index:end]
            for word in row_line
            if band_top <= word.y0 < band_bottom and DESCRIPTION_X_MIN <= word.x0 < DESCRIPTION_X_MAX
        ]
        description = " ".join(word.text for word in sorted(description_words, key=lambda w: (w.y0, w.x0)))
        if not description:
            raise CostParseError("INVALID_CHARGE_ROW", f"Row {line[0].text} has no description.")
        rows.append(
            ChargeRow(
                rowNumber=int(line[0].text),
                rawDescription=description,
                rate=_number(rate_word.text),
                quantity=_number(quantity_word.text),
                amount=_number(amount_word.text),
                rawRate=rate_word.text,
                rawQuantity=quantity_word.text,
                rawAmount=amount_word.text,
            )
        )
    return rows


def _rightmost_amount(line: list[Word]) -> tuple[Decimal | None, str | None]:
    values = [word for word in line if word.x0 >= TOTALS_VALUE_X_MIN and _MONEY.match(word.text)]
    if not values:
        return None, None
    return _number(values[-1].text), values[-1].text


def parse_invoice_page(words: list[Word], physical_page: int, page_text: str) -> InvoicePage:
    """One physical page with one invoice. Raises CostParseError when the template is not recognised."""
    lines = group_lines(words)
    if "DP World" not in page_text:
        raise CostParseError("UNSUPPORTED_TEMPLATE", "The page has no DP World supplier evidence.")
    if not any("SALES - INVOICE" in _text(line) for line in lines):
        raise CostParseError("UNSUPPORTED_TEMPLATE", "The page has no 'SALES - INVOICE' heading.")
    fields = _parse_header(lines)
    if not fields["invoiceNumber"]:
        raise CostParseError("MISSING_INVOICE_NUMBER", "The page has no invoice number.")
    if not fields["currency"]:
        raise CostParseError("UNSUPPORTED_TEMPLATE", "The page has no currency.")

    header_index, table_currency = _find_table_header(lines)
    end = next((i for i in range(header_index + 1, len(lines)) if _is_terminator(lines[i])), len(lines))
    rows = _parse_rows(lines, header_index + 1, end)
    if not rows:
        raise CostParseError("INVALID_CHARGE_TABLE", "The charge table has no rows.")

    subtotal = vat = total = None
    raw_subtotal = raw_vat = raw_total = total_in_words = None
    notes: list[str] = []
    for line in lines[end:]:
        text = _text(line)
        if text.startswith("Sub Total"):
            subtotal, raw_subtotal = _rightmost_amount(line)
        elif line[0].text == "VAT":
            vat, raw_vat = _rightmost_amount(line)
        elif line[0].text == "Only":
            total, raw_total = _rightmost_amount(line)
            total_in_words = text
    if total is None:
        notes.append("FINAL_AMOUNT_NOT_PRINTED")
    if subtotal is None:
        notes.append("SUBTOTAL_NOT_PRINTED")
    if vat is None:
        notes.append("VAT_NOT_PRINTED")

    # The footer ("Page n of m") is the bottom band of the page; its digits sit a point above the words, so the
    # band is read left to right rather than top to bottom.
    footer_text = " ".join(word.text for word in sorted((w for w in words if w.y0 >= FOOTER_Y_MIN), key=lambda w: w.x0))
    footer = _PAGE_FOOTER.search(footer_text)
    return InvoicePage(
        physicalPage=physical_page,
        printedPage=int(footer.group(1)) if footer else None,
        printedPageCount=int(footer.group(2)) if footer else None,
        invoiceNumber=fields.pop("invoiceNumber"),
        fields=fields,
        currency=fields["currency"],
        tableCurrency=table_currency,
        rows=rows,
        subtotal=subtotal,
        vat=vat,
        total=total,
        rawSubtotal=raw_subtotal,
        rawVat=raw_vat,
        rawTotal=raw_total,
        totalInWords=total_in_words,
        supplierEvidence="DP World Sokhna S.A.E." if "DP World Sokhna S.A.E." in page_text else None,
        notes=notes,
    )


def parse_dp_world_pdf(pdf_bytes: bytes) -> list[InvoicePage]:
    """Every invoice in one PDF, in page order. Raises CostParseError for any page that is not understood."""
    import fitz  # PyMuPDF, imported here so the pure parsing above stays testable without it

    if not pdf_bytes:
        raise CostParseError("EMPTY_FILE", "The uploaded file is empty.")
    try:
        document = fitz.open(stream=pdf_bytes, filetype="pdf")
    except Exception as exc:
        raise CostParseError("INVALID_PDF", "The file is not a readable PDF.") from exc
    try:
        if document.is_encrypted or document.needs_pass:
            raise CostParseError("ENCRYPTED_PDF", "Encrypted PDFs are not accepted.")
        if document.page_count == 0:
            raise CostParseError("INVALID_PDF", "The PDF has no pages.")
        invoices: list[InvoicePage] = []
        for index, page in enumerate(document, start=1):
            raw_words = page.get_text("words")
            words = [Word(x0=w[0], y0=w[1], text=w[4]) for w in raw_words]
            page_text = page.get_text("text")
            invoices.append(parse_invoice_page(words, index, page_text))
        return invoices
    finally:
        document.close()

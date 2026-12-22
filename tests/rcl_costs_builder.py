"""Synthetic DP World Sokhna cost invoices, generated at test time.

The layout copies the measured geometry of the real template (label, value and column positions), so the parser can
be exercised in CI without any customer document. Every value is invented. Each page carries the text
"SYNTHETIC TEST INVOICE" so that it can never be mistaken for a real invoice.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import fitz

RATE_CENTRE = 366.2
QTY_CENTRE = 446.2
AMOUNT_CENTRE = 526.2
TOTALS_RIGHT = 561.2
FONT_SIZE = 7


@dataclass
class SyntheticRow:
    description: str
    rate: str
    quantity: str
    amount: str


@dataclass
class SyntheticInvoice:
    invoice_number: str = "SYN0000001"
    invoice_datetime: str = "2026-10-13 08:18"
    currency: str = "USD"
    table_currency: str | None = None  # defaults to the header currency
    rows: list[SyntheticRow] = field(default_factory=list)
    subtotal: str | None = None
    vat: str | None = None
    total: str | None = None
    billed_party: str = "MESCO AS AGENT FOR RCL FEEDER"
    vessel: str = "SYNTH VESSEL, SYN0001"
    include_heading: bool = True
    include_dp_world: bool = True
    printed_page: tuple[int, int] | None = None


def _text(page, x, y, text, *, right=None, centre=None):
    if right is not None:
        x = right - fitz.get_text_length(text, fontsize=FONT_SIZE)
    elif centre is not None:
        x = centre - fitz.get_text_length(text, fontsize=FONT_SIZE) / 2
    page.insert_text((x, y), text, fontsize=FONT_SIZE)


def draw_invoice(page, invoice: SyntheticInvoice) -> None:
    table_currency = invoice.table_currency or invoice.currency
    _text(page, 40, 20, "SYNTHETIC TEST INVOICE")
    if invoice.include_heading:
        _text(page, 425.6, 45, "SALES - INVOICE")
    _text(page, 420.6, 68, "Date:")
    _text(page, 442.4, 68, invoice.invoice_datetime.split(" ")[0])
    _text(page, 30.8, 122, "Invoice No:")
    _text(page, 347.4, 122, invoice.invoice_number)
    _text(page, 30.8, 136, "Invoice Date:")
    date, _, time = invoice.invoice_datetime.partition(" ")
    _text(page, 332.3, 136, date)
    _text(page, 376.5, 136, time)
    _text(page, 30.8, 151, "Messers:")
    _text(page, 288.8, 151, invoice.billed_party)
    _text(page, 30.8, 165, "Vessel:")
    _text(page, 317.5, 165, invoice.vessel)
    _text(page, 30.8, 179, "Vessel Type:")
    _text(page, 352.7, 179, "LOLO")
    for label, y, value in (("Arrival:", 194, "2026-10-05 04:15"), ("Berth:", 208, "2026-10-05 04:15"),
                            ("Departure:", 223, "2026-10-07 17:15")):
        _text(page, 30.8, y, label)
        date, _, time = value.partition(" ")
        _text(page, 332.3, y, date)
        _text(page, 376.5, y, time)
    _text(page, 30.8, 237, "Nationality:")
    _text(page, 345.6, 237, "PANAMA")
    _text(page, 30.8, 251, "GRT:")
    _text(page, 353.4, 251, "25319")
    _text(page, 30.8, 266, "Currency:")
    _text(page, 355.7, 266, invoice.currency)

    _text(page, 43.6, 287, "#")
    _text(page, 167.8, 287, "Description")
    _text(page, 355.2, 287, "Rate")
    _text(page, 437.3, 287, "Qty")
    _text(page, 490.9, 287, "Amount")
    _text(page, 532.2, 287, f"({table_currency})")

    y = 307.0
    for number, row in enumerate(invoice.rows, start=1):
        _text(page, 43.5, y, str(number))
        _text(page, 66.8, y + 1, row.description)
        _text(page, 0, y, row.rate, centre=RATE_CENTRE)
        _text(page, 0, y, row.quantity, centre=QTY_CENTRE)
        _text(page, 0, y, row.amount, centre=AMOUNT_CENTRE)
        y += 20.0
    last = y - 20.0

    if invoice.subtotal is not None:
        _text(page, 235, last + 22, "Sub Total")
        _text(page, 0, last + 22, invoice.subtotal, right=TOTALS_RIGHT)
        if invoice.vat is not None:
            _text(page, 247, last + 45, "VAT")
            _text(page, 0, last + 45, invoice.vat, right=TOTALS_RIGHT)
        words_y = last + (68 if invoice.vat is not None else 45)
    else:
        words_y = last + 22
    if invoice.total is not None:
        _text(page, 74.9, words_y, f"Only synthetic amount in words {invoice.currency}")
        _text(page, 0, words_y, invoice.total, right=TOTALS_RIGHT)

    if invoice.include_dp_world:
        _text(page, 81.2, 729, "DP World Sokhna S.A.E.")
    if invoice.printed_page is not None:
        number, count = invoice.printed_page
        _text(page, 528.5, 806, "Page")
        _text(page, 547.0, 805, str(number))
        _text(page, 553.5, 806, "of")
        _text(page, 561.7, 805, str(count))


def build_pdf(invoices: list[SyntheticInvoice], *, encrypted: bool = False) -> bytes:
    document = fitz.open()
    for invoice in invoices:
        draw_invoice(document.new_page(width=595, height=842), invoice)
    if encrypted:
        return document.tobytes(encryption=fitz.PDF_ENCRYPT_AES_256, owner_pw="owner", user_pw="user")
    return document.tobytes()


def usd_two_rows() -> SyntheticInvoice:
    return SyntheticInvoice(
        invoice_number="SYN0000001",
        rows=[SyntheticRow("SYNTH HANDLING 20'", "10.0000", "3.00", "30.00"),
              SyntheticRow("SYNTH LIFT - ON (1 - 2 DAYS)", "5.5000", "4.00", "22.00")],
        total="52.00",
    )


def egp_with_vat_and_a_two_cent_difference() -> SyntheticInvoice:
    return SyntheticInvoice(
        invoice_number="SYN0000002",
        currency="EGP",
        rows=[SyntheticRow("SYNTH TONNAGE FEES", "9.1923", "3,639.52", "33,455.54")],
        subtotal="33,455.54",
        vat="4,683.78",
        total="38,139.32",
        billed_party="MESCO AS AGENT FOR RCL FEEDER1",
    )

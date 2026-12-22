"""Deterministic FAR137-style PDF builder for tests.

The builder writes text at the coordinates measured on the reference invoice, so the
production parser's position rules apply unchanged. It is used only to create controlled
variants (more rows, other currencies, blank fields, broken arithmetic). Totals are computed
here with Decimal, independently of the parser, unless a test overrides them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Optional, Sequence

import fitz

CENT = Decimal("0.01")
FONT = 8
BASELINE_OFFSET = 6.5  # insert baseline = word top + offset, matching the reference word tops
FIRST_ROW_Y = 291.0
ROW_HEIGHT = 15.0
CONTINUATION_STEP = 8.0

#: Right edge of each right-aligned amount column, measured on the printed invoices.
RIGHT_EDGE = {
    "quantity": 222.4,
    "rate": 301.3,
    "amount_before_tax": 355.3,
    "vat_percentage": 386.8,
    "vat_amount": 436.3,
    "amount_after_tax": 485.8,
    "exchange_rate": 539.5,
    "invoice_amount": 593.5,
}

COLUMN_X = {
    "row_no": 27.0,
    "description": 45.0,
    "size_type": 180.0,
    "quantity": 219.0,
    "currency": 240.0,
    "rate": 280.0,
    "amount_before_tax": 334.0,
    "vat_percentage": 369.0,
    "vat_amount": 419.0,
    "amount_after_tax": 465.0,
    "exchange_rate": 511.0,
    "invoice_amount": 572.0,
}

DEFAULT_HEADER: dict[str, Optional[str]] = {
    "issuer": "Rcl Feeder Pte Ltd",
    "office": "MESCO-MARINE & ENGINEERING SERVICE COMPANY (MESCO)",
    "office_address": "8 PATRICE LUMUMBA STREET, BAB SHARQ, ALEXANDRIA,EGYPT",
    "invoice_number": "ISOKA2025009268",
    "invoice_date": "27/10/2025",
    "print_date": "22/10/2025",
    "printed_by": "Abdelrahman Yaser",
    "customer_name": "MISR OCTOBER FOOD INDUSTRIES",
    "customer_address": "6 OCTOBER 3ND ZONE EGYPT",
    "customer_address_2": None,
    "debtor": "MISOCF0001",
    "customer_trn": None,
    "bl_number": "DUBCB25007330",
    "containers": "BMOU1690427,",
    "vessel": "SM MAHI",
    "voyage": "25007W",
    "eta": "25/10/2025",
    "pol": "AEDXB - JEBEL ALI, U.A.E",
    "pod": "EGSOK - SOKHNA PORT",
    "quotation": "DUB007852",
    "customer_reference": None,
    "charge_category": "Manifest Charges",
    "footer": "FAR137 INVOICE REPORT V.1.2",
}


@dataclass
class ChargeSpec:
    row_no: int
    lines: list[str]  # first line is "CODE-DESCRIPTION, S"; further lines are wrapped description text
    size_type: Optional[str]
    quantity: str
    currency: str
    rate: str
    before: str
    vat_percentage: str
    vat_amount: str
    after: str
    exchange_rate: str
    invoice_amount: str


def _q(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def make_charge(
    row_no: int,
    code: str,
    description: str,
    *,
    suffix: str = "A",
    size_type: Optional[str] = "20 GP",
    quantity: str = "1",
    currency: str = "EGP",
    rate: str = "250.00",
    vat_percentage: str = "14.00",
    exchange_rate: str = "1.000000",
    extra_lines: Sequence[str] = (),
    **overrides: str,
) -> ChargeSpec:
    """Build a row whose arithmetic is correct. Keyword overrides break a single field on purpose."""
    qty = Decimal(quantity)
    rate_d = Decimal(rate)
    before = _q(qty * rate_d)
    vat = _q(before * Decimal(vat_percentage) / Decimal(100))
    after = before + vat
    exch = Decimal(exchange_rate)
    invoice = _q(after * exch)
    first = f"{code}-{description}, {suffix}" if suffix else f"{code}-{description}"
    values = {
        "quantity": quantity,
        "currency": currency,
        "rate": rate,
        "before": f"{before:.2f}",
        "vat_percentage": f"{Decimal(vat_percentage):.2f}",
        "vat_amount": f"{vat:.2f}",
        "after": f"{after:.2f}",
        "exchange_rate": f"{exch:.6f}",
        "invoice_amount": f"{invoice:.2f}",
    }
    values.update(overrides)
    return ChargeSpec(
        row_no=row_no,
        lines=[first, *extra_lines],
        size_type=size_type,
        quantity=values["quantity"],
        currency=values["currency"],
        rate=values["rate"],
        before=values["before"],
        vat_percentage=values["vat_percentage"],
        vat_amount=values["vat_amount"],
        after=values["after"],
        exchange_rate=values["exchange_rate"],
        invoice_amount=values["invoice_amount"],
    )


def _d(value: str) -> Decimal:
    """Blank or malformed cells contribute zero to the builder's own totals; the printed cell stays as written."""
    try:
        return Decimal(value) if value else Decimal(0)
    except ArithmeticError:
        return Decimal(0)


def printed_totals(charges: Sequence[ChargeSpec]) -> dict[str, str]:
    """Totals computed from the rows in EGP, as the template prints them."""
    vat = sum((_q(_d(c.vat_amount) * _d(c.exchange_rate)) for c in charges), Decimal(0))
    gross = sum((_q(_d(c.after) * _d(c.exchange_rate)) for c in charges), Decimal(0))
    payable = sum((_d(c.invoice_amount) for c in charges), Decimal(0))
    return {
        "total_vat": f"{vat:.2f}",
        "total_amount": f"{gross:.2f}",
        "total_payable": f"{payable:.2f}",
    }


class _PageWriter:
    def __init__(self, page: fitz.Page) -> None:
        self.page = page

    def put(self, x: float, top: float, text: str, size: int = FONT) -> None:
        if text == "":
            return
        self.page.insert_text((x, top + BASELINE_OFFSET), text, fontsize=size, fontname="helv")

    def amount(self, right_edge: float, top: float, text: str) -> None:
        """Right-aligned amount, with thousands separators as the printed invoice shows them."""
        if text == "":
            return
        try:
            text = f"{Decimal(text):,}"
        except ArithmeticError:
            pass  # malformed values are drawn as written, so the parser can reject them
        width = fitz.get_text_length(text, fontname="helv", fontsize=FONT)
        self.put(right_edge - width, top, text)

    def labelled(self, x: float, top: float, label: str, value: Optional[str]) -> None:
        """Write a label, then its value after a measured gap so the two stay separate words."""
        self.put(x, top, label)
        if value:
            width = fitz.get_text_length(label, fontname="helv", fontsize=FONT)
            self.put(x + width + 4.0, top, value)


def build_far137_pdf(
    charges: Sequence[ChargeSpec],
    *,
    header: Optional[dict[str, Optional[str]]] = None,
    totals: Optional[dict[str, Optional[str]]] = None,
    currency_label: str = "EGP",
    include_totals: bool = True,
) -> bytes:
    """Return a one-page PDF with the FAR137 layout. Keys in `header` and `totals` override defaults."""
    values = {**DEFAULT_HEADER, **(header or {})}
    printed = {**printed_totals(charges), **(totals or {})}
    doc = fitz.open()
    page = doc.new_page(width=612, height=842)
    w = _PageWriter(page)

    w.put(248.1, 15.5, values["issuer"] or "", 10)
    w.put(152.4, 45.0, values["office"] or "")
    w.put(152.4, 60.5, values["office_address"] or "")
    w.put(277.4, 130.6, "TAX INVOICE", 10)

    # Header block: each label is followed by its value, so the parser reads them on one row.
    w.labelled(22.5, 148.5, "Attn. :", values["customer_name"])
    w.labelled(363.4, 148.5, "Invoice No. :", values["invoice_number"])
    w.put(49.5, 156.2, values["customer_address"] or "")
    # A second address line shares its baseline with "Invoice Date", as on the printed invoice.
    w.put(49.5, 163.8, values["customer_address_2"] or "")
    w.labelled(363.4, 162.0, "Invoice Date :", values["invoice_date"])
    w.labelled(22.5, 175.6, "CUSTOMER TRN :", values["customer_trn"])
    w.labelled(363.4, 175.6, "Invoice Print Date :", values["print_date"])
    w.labelled(22.5, 189.0, "Debtor :", values["debtor"])
    w.labelled(363.4, 189.0, "Printed By :", values["printed_by"])
    w.put(22.5, 212.0, values["charge_category"] or "")
    w.labelled(22.5, 219.6, "Container No :", values["containers"])
    w.labelled(22.5, 237.6, "B/L No :", values["bl_number"])
    vessel_voyage = " / ".join(p for p in [values["vessel"], values["voyage"]] if p) or None
    w.labelled(171.8, 237.6, "Vessel/Voyage :", vessel_voyage)
    w.labelled(364.5, 237.6, "ETA/ETD :", values["eta"])
    w.labelled(473.5, 237.6, "Quotation :", values["quotation"])
    w.labelled(22.5, 251.2, "POL :", values["pol"])
    w.labelled(203.5, 251.2, "POD :", values["pod"])
    w.labelled(474.4, 251.2, "Cust Ref. :", values["customer_reference"])

    # Table header. "Charge Description" must appear in one row, and "Description" marks the header.
    for x, text in [
        (29.1, "No."), (45.0, "Charge"), (76.0, "Description"), (175.5, "Size/"),
        (214.2, "Qty"), (238.5, "Curr"), (286.6, "Rate"), (369.0, "Tax%"), (505.7, "Exch."),
    ]:
        w.put(x, 273.6, text)

    row_top = FIRST_ROW_Y
    for charge in charges:
        w.put(COLUMN_X["row_no"], row_top, str(charge.row_no))
        for index, line in enumerate(charge.lines):
            w.put(COLUMN_X["description"], row_top + CONTINUATION_STEP * index, line)
        block = ROW_HEIGHT + CONTINUATION_STEP * (len(charge.lines) - 1)
        if charge.size_type:
            w.put(COLUMN_X["size_type"], row_top, charge.size_type)
        w.amount(RIGHT_EDGE["quantity"], row_top, charge.quantity)
        w.put(COLUMN_X["currency"], row_top, charge.currency)
        w.amount(RIGHT_EDGE["rate"], row_top, charge.rate)
        w.amount(RIGHT_EDGE["amount_before_tax"], row_top, charge.before)
        w.amount(RIGHT_EDGE["vat_percentage"], row_top, charge.vat_percentage)
        w.amount(RIGHT_EDGE["vat_amount"], row_top, charge.vat_amount)
        w.amount(RIGHT_EDGE["amount_after_tax"], row_top, charge.after)
        w.amount(RIGHT_EDGE["exchange_rate"], row_top, charge.exchange_rate)
        w.amount(RIGHT_EDGE["invoice_amount"], row_top, charge.invoice_amount)
        row_top += block

    end_y = row_top + 30.0
    if include_totals:
        w.put(27.0, end_y, "Amount Due to " + (values["office"] or "") + " In")
        w.put(409.5, end_y, "Total Amount in " + currency_label)
        w.put(572.6, end_y, printed.get("total_amount") or "")
        w.put(409.5, end_y + 14.0, "Total Amount Payable in " + currency_label)
        w.put(572.6, end_y + 14.0, printed.get("total_payable") or "")
        w.put(409.5, end_y + 54.0, "Total VAT amount in " + currency_label)
        w.put(572.6, end_y + 54.0, printed.get("total_vat") or "")

    if values["footer"]:
        w.put(22.5, 818.0, values["footer"])
    w.put(561.2, 818.0, "Page 1 of 1")
    data = doc.tobytes()
    doc.close()
    return data


def reference_charges() -> list[ChargeSpec]:
    """The two rows of the reference invoice ISOKA2025009268."""
    return [
        make_charge(1, "30490", "LIFT OFF CHARGE", size_type="20 GP", rate="250.00"),
        make_charge(
            2,
            "40090",
            "D/O FEE (PER B/L)",
            size_type="0 **",
            rate="625.00",
        ),
    ]


def reference_pdf() -> bytes:
    return build_far137_pdf(reference_charges())


@dataclass
class VariantSpec:
    """A labelled variant used by the test matrix."""

    name: str
    charges: list[ChargeSpec] = field(default_factory=list)
    header: dict[str, Optional[str]] = field(default_factory=dict)
    totals: dict[str, Optional[str]] = field(default_factory=dict)
    extra: dict[str, Any] = field(default_factory=dict)

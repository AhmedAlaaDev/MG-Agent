"""Exchange-free reconciliation for RCL Sales invoices.

The printed `Exch. Rate` is never read here. No amount is converted, no EGP amount is calculated,
and no VAT is derived from another currency. Every comparison is between printed values in the
same currency, or between printed EGP values. A comparison that would need a conversion is
reported as NOT_COMPARABLE_CURRENCY and is never called a mismatch.

Each check is PASSED, FAILED (the printed values disagree), UNVERIFIABLE (a value it needs is
blank) or NOT_COMPARABLE_CURRENCY. A blank value is never treated as zero, with one approved
exception described in `zero_vat_accepted`.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Optional, Sequence

PASSED = "PASSED"
FAILED = "FAILED"
UNVERIFIABLE = "UNVERIFIABLE"
NOT_COMPARABLE_CURRENCY = "NOT_COMPARABLE_CURRENCY"

STATUS_RECONCILED = "RECONCILED"
STATUS_MISMATCH = "MISMATCH"
STATUS_UNVERIFIABLE = "UNVERIFIABLE"

PAYABLE_CURRENCY = "EGP"
ZERO_VAT_CODE = "ZERO_VAT_ACCEPTED"
_CENT = Decimal("0.01")
_HUNDRED = Decimal(100)
_ZERO = Decimal("0")


@dataclass(frozen=True)
class SalesLineAmounts:
    """Printed amounts of one physical charge row. The Exch. Rate column and the EGP amount derived from it are deliberately absent."""

    row_number: int
    currency: Optional[str]
    quantity: Optional[Decimal]
    rate: Optional[Decimal]
    amount_before_tax: Optional[Decimal]
    vat_percentage: Optional[Decimal]
    vat_amount: Optional[Decimal]
    amount_after_tax: Optional[Decimal]


@dataclass(frozen=True)
class SalesTotals:
    """Printed invoice totals. Each currency is the currency printed beside the value."""

    payable_currency: Optional[str]
    total_payable: Optional[Decimal]
    vat_currency: Optional[str]
    total_vat: Optional[Decimal]
    # "Total Amount in EGP" is checked only when the label is printed.
    egp_total_printed: bool
    total_amount_egp: Optional[Decimal]
    transaction_currency: Optional[str]
    transaction_total: Optional[Decimal]


@dataclass(frozen=True)
class SalesCheck:
    check_id: str
    status: str
    code: str
    message: str
    row_number: Optional[int]
    field: Optional[str]
    currency: Optional[str]
    expected: Optional[Decimal]
    actual: Optional[Decimal]

    @property
    def difference(self) -> Optional[Decimal]:
        if self.expected is None or self.actual is None:
            return None
        return _money(self.actual - self.expected)

    def to_dict(self) -> dict[str, object]:
        return {
            "checkId": self.check_id,
            "status": self.status,
            "code": self.code,
            "message": self.message,
            "rowNumber": self.row_number,
            "field": self.field,
            "currency": self.currency,
            "expected": _text(self.expected),
            "actual": _text(self.actual),
            "difference": _text(self.difference),
        }


@dataclass(frozen=True)
class SalesReconciliation:
    status: str
    checks: list[SalesCheck]
    zero_vat_accepted: bool


def reconcile_sales_invoice(lines: Sequence[SalesLineAmounts], totals: SalesTotals) -> SalesReconciliation:
    """Run every exchange-free check. FAILED makes a MISMATCH. Any UNVERIFIABLE or NOT_COMPARABLE_CURRENCY
    check leaves the invoice UNVERIFIABLE. RECONCILED requires every check to pass."""
    if not lines:
        checks = [_unverifiable("total.rows", "NO_CHARGE_ROWS", "No charge rows were parsed", None, None, None)]
        return SalesReconciliation(sales_status(checks), checks, False)
    zero_vat = zero_vat_accepted(lines, totals)
    checks: list[SalesCheck] = []
    for line in lines:
        checks.extend(_line_checks(line, zero_vat))
    checks.extend(_invoice_checks(lines, totals, zero_vat))
    return SalesReconciliation(sales_status(checks), checks, zero_vat)


def sales_status(checks: Sequence[SalesCheck]) -> str:
    if any(check.status == FAILED for check in checks):
        return STATUS_MISMATCH
    if not checks or any(check.status != PASSED for check in checks):
        return STATUS_UNVERIFIABLE
    return STATUS_RECONCILED


def zero_vat_accepted(lines: Sequence[SalesLineAmounts], totals: SalesTotals) -> bool:
    """The approved FAR137 V1.2 rule for zero VAT at invoice level.

    Accepted only when all of these hold:
    - the invoice prints total VAT exactly 0.00;
    - every charge row's VAT percentage and VAT amount are blank (no conflicting positive VAT);
    - every row has printed quantity, unit rate, net and gross, and gross equals net (same currency);
    - quantity x rate equals the printed net for every row;
    - the printed payable check and any printed transaction-currency and EGP total checks pass.

    Charge-level VAT stays null. Only the invoice-level VAT check is established, by this rule.
    Zero is the same in every currency, so the printed 0.00 is not a cross-currency comparison.
    """
    if not lines or totals.payable_currency != PAYABLE_CURRENCY:
        return False
    if totals.total_vat is None or totals.total_vat != _ZERO:
        return False
    if any(line.vat_percentage is not None or line.vat_amount is not None for line in lines):
        return False
    for line in lines:
        if None in (line.quantity, line.rate, line.amount_before_tax, line.amount_after_tax):
            return False
        if _money(line.amount_before_tax) != _money(line.amount_after_tax):
            return False
        if _money(line.quantity * line.rate) != _money(line.amount_before_tax):
            return False
    return all(check.status == PASSED for check in _base_checks(lines, totals))


def vat_evidence(lines: Sequence[SalesLineAmounts], totals: SalesTotals, zero_vat: bool) -> dict[str, Any]:
    """Classifies each VAT fact so the reviewer sees what was printed and what was accepted."""
    if totals.total_vat is None:
        invoice = "MISSING"
    elif totals.total_vat == _ZERO:
        invoice = "EXPLICIT_ZERO"
    else:
        invoice = "POSITIVE"
    charges = [_charge_vat_state(line) for line in lines]
    conflicting = invoice == "EXPLICIT_ZERO" and "POSITIVE" in charges
    return {
        "invoice": invoice,
        "charges": charges,
        "conflicting": conflicting,
        "zeroVatAccepted": zero_vat,
    }


def _charge_vat_state(line: SalesLineAmounts) -> str:
    if line.vat_percentage is None and line.vat_amount is None:
        return "BLANK"
    if line.vat_percentage is None or line.vat_amount is None:
        return "INCOMPLETE"
    return "ZERO" if line.vat_amount == _ZERO else "POSITIVE"


def _line_checks(line: SalesLineAmounts, zero_vat: bool = False) -> list[SalesCheck]:
    if not line.currency:
        return [_unverifiable("row.currency", "CURRENCY_NOT_VERIFIABLE",
                              f"Row {line.row_number}: currency is not printed", line.row_number, "currency", None)]
    if zero_vat:
        return [_quantity_rate(line), _zero_vat_row(line), _gross_against_net(line)]
    return [_quantity_rate(line), _vat(line), _gross(line)]


def _quantity_rate(line: SalesLineAmounts) -> SalesCheck:
    if line.quantity is None or line.rate is None or line.amount_before_tax is None:
        return _unverifiable(
            "row.quantity_rate", "AMOUNT_NOT_VERIFIABLE",
            f"Row {line.row_number}: quantity, unit rate or amount before tax is not printed",
            line.row_number, "amount_before_tax", line.currency,
        )
    return _compare(
        "row.quantity_rate", "ROW_QTY_RATE_MISMATCH", f"Row {line.row_number}: quantity x rate",
        line.row_number, "amount_before_tax", line.currency,
        _money(line.quantity * line.rate), _money(line.amount_before_tax),
    )


def _vat(line: SalesLineAmounts) -> SalesCheck:
    if line.vat_percentage is None or line.vat_amount is None:
        return _unverifiable(
            "row.vat", "VAT_NOT_VERIFIABLE",
            f"Row {line.row_number}: VAT is not printed; a blank VAT is not treated as zero",
            line.row_number, "vat_amount", line.currency,
        )
    if line.amount_before_tax is None:
        return _unverifiable(
            "row.vat", "AMOUNT_NOT_VERIFIABLE", f"Row {line.row_number}: amount before tax is not printed",
            line.row_number, "amount_before_tax", line.currency,
        )
    return _compare(
        "row.vat", "ROW_VAT_MISMATCH", f"Row {line.row_number}: amount before tax x VAT%",
        line.row_number, "vat_amount", line.currency,
        _money(line.amount_before_tax * line.vat_percentage / _HUNDRED), _money(line.vat_amount),
    )


def _gross(line: SalesLineAmounts) -> SalesCheck:
    if line.amount_before_tax is None or line.vat_amount is None or line.amount_after_tax is None:
        missing_vat = line.vat_amount is None
        return _unverifiable(
            "row.gross", "VAT_NOT_VERIFIABLE" if missing_vat else "AMOUNT_NOT_VERIFIABLE",
            f"Row {line.row_number}: net, VAT or gross amount is not printed",
            line.row_number, "vat_amount" if missing_vat else "amount_after_tax", line.currency,
        )
    return _compare(
        "row.gross", "ROW_GROSS_MISMATCH", f"Row {line.row_number}: amount before tax + VAT",
        line.row_number, "amount_after_tax", line.currency,
        _money(line.amount_before_tax + line.vat_amount), _money(line.amount_after_tax),
    )


def _zero_vat_row(line: SalesLineAmounts) -> SalesCheck:
    """Charge VAT is blank and stays null. The invoice-level zero rule establishes it as zero for this row."""
    return SalesCheck(
        "row.vat", PASSED, ZERO_VAT_CODE,
        f"Row {line.row_number}: charge VAT is blank; zero VAT accepted at invoice level",
        line.row_number, "vat_amount", line.currency, _ZERO, None,
    )


def _gross_against_net(line: SalesLineAmounts) -> SalesCheck:
    return _compare(
        "row.gross", "ROW_GROSS_MISMATCH", f"Row {line.row_number}: amount before tax + zero VAT",
        line.row_number, "amount_after_tax", line.currency,
        _money(line.amount_before_tax), _money(line.amount_after_tax),
    )


def _invoice_checks(lines: Sequence[SalesLineAmounts], totals: SalesTotals, zero_vat: bool) -> list[SalesCheck]:
    if totals.payable_currency != PAYABLE_CURRENCY:
        return [_unverifiable(
            "total.currency", "UNSUPPORTED_CURRENCY",
            f"Printed total payable is in {totals.payable_currency}; this check needs {PAYABLE_CURRENCY}",
            None, "total_payable", totals.payable_currency,
        )]
    return [_total_vat(lines, totals, zero_vat)] + _base_checks(lines, totals)


def _base_checks(lines: Sequence[SalesLineAmounts], totals: SalesTotals) -> list[SalesCheck]:
    """Invoice checks that do not depend on VAT: the printed payable, and the transaction and EGP totals."""
    checks: list[SalesCheck] = []
    # The transaction-currency check exists only when the invoice prints a transaction-currency total.
    if totals.transaction_currency is not None or totals.transaction_total is not None:
        checks.append(_transaction_total(lines, totals))
    checks.append(_total_payable(lines, totals))
    if totals.egp_total_printed:
        checks.append(_egp_total(lines, totals))
    if totals.total_amount_egp is not None and totals.total_payable is not None:
        checks.append(_compare(
            "total.printed_agree", "PRINTED_TOTALS_DISAGREE", "Printed total amount in EGP against printed total payable",
            None, "total_payable", PAYABLE_CURRENCY,
            _money(totals.total_amount_egp), _money(totals.total_payable),
        ))
    return checks


def _total_vat(lines: Sequence[SalesLineAmounts], totals: SalesTotals, zero_vat: bool) -> SalesCheck:
    if zero_vat:
        return SalesCheck(
            "total.vat", PASSED, ZERO_VAT_CODE,
            "Printed total VAT is 0.00 and every charge VAT is blank; zero VAT accepted at invoice level",
            None, "total_vat", totals.vat_currency, _ZERO, _money(totals.total_vat),
        )
    if totals.total_vat is None or totals.vat_currency is None:
        return _unverifiable("total.vat", "VAT_NOT_VERIFIABLE", "Printed total VAT is blank", None, "total_vat", totals.vat_currency)
    if any(line.currency != totals.vat_currency for line in lines):
        return _not_comparable(
            "total.vat", "Printed VAT total is in a different currency from the row VAT; it is not converted",
            None, "total_vat", totals.vat_currency,
        )
    if any(line.vat_amount is None for line in lines):
        return _unverifiable(
            "total.vat", "VAT_NOT_VERIFIABLE",
            "Total VAT cannot be summed: a row has no printed VAT", None, "total_vat", totals.vat_currency,
        )
    expected = sum((_money(line.vat_amount) for line in lines), Decimal(0))
    return _compare("total.vat", "TOTAL_VAT_MISMATCH", "Sum of row VAT", None, "total_vat", totals.vat_currency,
                    _money(expected), _money(totals.total_vat))


def _transaction_total(lines: Sequence[SalesLineAmounts], totals: SalesTotals) -> SalesCheck:
    if totals.transaction_total is None or totals.transaction_currency is None:
        return _unverifiable("total.transaction", "TOTAL_NOT_PRINTED", "Printed transaction-currency total is blank",
                             None, "transaction_total", totals.transaction_currency)
    if any(line.currency != totals.transaction_currency for line in lines):
        return _not_comparable(
            "total.transaction", "Rows are not all in the transaction currency; they are not converted",
            None, "transaction_total", totals.transaction_currency,
        )
    if any(line.amount_after_tax is None for line in lines):
        return _unverifiable("total.transaction", "AMOUNT_NOT_VERIFIABLE",
                             "Transaction total cannot be summed: a row has no printed gross amount",
                             None, "transaction_total", totals.transaction_currency)
    expected = sum((_money(line.amount_after_tax) for line in lines), Decimal(0))
    return _compare("total.transaction", "TRANSACTION_TOTAL_MISMATCH", "Sum of row gross amounts",
                    None, "transaction_total", totals.transaction_currency,
                    _money(expected), _money(totals.transaction_total))


def _total_payable(lines: Sequence[SalesLineAmounts], totals: SalesTotals) -> SalesCheck:
    """The printed payable is in EGP. Rows in another currency would need the printed exchange rate, which is never used."""
    if totals.total_payable is None:
        return _unverifiable("total.payable", "TOTAL_NOT_PRINTED", "Printed total payable is blank",
                             None, "total_payable", PAYABLE_CURRENCY)
    if any(line.currency != PAYABLE_CURRENCY for line in lines):
        return _not_comparable(
            "total.payable", "Rows are not all in EGP; they are not converted, so the printed payable is not checked",
            None, "total_payable", PAYABLE_CURRENCY,
        )
    if any(line.amount_after_tax is None for line in lines):
        return _unverifiable("total.payable", "AMOUNT_NOT_VERIFIABLE",
                             "Total payable cannot be summed: a row has no printed gross amount",
                             None, "total_payable", PAYABLE_CURRENCY)
    expected = sum((_money(line.amount_after_tax) for line in lines), Decimal(0))
    return _compare("total.payable", "TOTAL_PAYABLE_MISMATCH", "Sum of row gross amounts in EGP",
                    None, "total_payable", PAYABLE_CURRENCY, _money(expected), _money(totals.total_payable))


def _egp_total(lines: Sequence[SalesLineAmounts], totals: SalesTotals) -> SalesCheck:
    if totals.total_amount_egp is None:
        return _unverifiable("total.amount_egp", "TOTAL_NOT_PRINTED", "Printed total amount in EGP is blank",
                             None, "total_amount", PAYABLE_CURRENCY)
    if any(line.currency != PAYABLE_CURRENCY for line in lines):
        return _not_comparable("total.amount_egp", "Rows are not all in EGP; they are not converted",
                               None, "total_amount", PAYABLE_CURRENCY)
    if any(line.amount_after_tax is None for line in lines):
        return _unverifiable("total.amount_egp", "AMOUNT_NOT_VERIFIABLE",
                             "Total amount cannot be summed: a row has no printed gross amount",
                             None, "total_amount", PAYABLE_CURRENCY)
    expected = sum((_money(line.amount_after_tax) for line in lines), Decimal(0))
    return _compare("total.amount_egp", "TOTAL_AMOUNT_MISMATCH", "Sum of row gross amounts in EGP",
                    None, "total_amount", PAYABLE_CURRENCY, _money(expected), _money(totals.total_amount_egp))


def _compare(check_id: str, mismatch_code: str, label: str, row_number: Optional[int], field: str,
             currency: Optional[str], expected: Decimal, actual: Decimal) -> SalesCheck:
    if expected == actual:
        return SalesCheck(check_id, PASSED, check_id, f"{label} agrees", row_number, field, currency, expected, actual)
    return SalesCheck(check_id, FAILED, mismatch_code, f"{label} is {expected}, printed {actual}",
                      row_number, field, currency, expected, actual)


def _unverifiable(check_id: str, code: str, message: str, row_number: Optional[int],
                  field: Optional[str], currency: Optional[str]) -> SalesCheck:
    return SalesCheck(check_id, UNVERIFIABLE, code, message, row_number, field, currency, None, None)


def _not_comparable(check_id: str, message: str, row_number: Optional[int],
                    field: Optional[str], currency: Optional[str]) -> SalesCheck:
    return SalesCheck(check_id, NOT_COMPARABLE_CURRENCY, "NOT_COMPARABLE_CURRENCY", message,
                      row_number, field, currency, None, None)


def _money(value: Decimal) -> Decimal:
    return value.quantize(_CENT, rounding=ROUND_HALF_UP)


def _text(value: Optional[Decimal]) -> Optional[str]:
    return None if value is None else format(value, "f")

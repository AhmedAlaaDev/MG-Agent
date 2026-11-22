"""Exact money checks for RCL import tax invoices.

Every check ends in one of three states:

- PASSED: the printed values agree.
- FAILED: the printed values disagree. This is a mismatch.
- UNVERIFIABLE: a value the check needs is not printed, so nothing can be concluded.

A blank printed value is never treated as zero, and no check passes by assumption. Money is
compared at printed precision (cents, half-up) and never with a tolerance. Printed values are
never changed. Arithmetic uses Decimal only.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional, Sequence

PASSED = "PASSED"
FAILED = "FAILED"
UNVERIFIABLE = "UNVERIFIABLE"

STATUS_RECONCILED = "RECONCILED"
STATUS_MISMATCH = "MISMATCH"
STATUS_UNVERIFIABLE = "UNVERIFIABLE"
# Set by the parser when the document itself was not read correctly. Reconciliation is not run then.
STATUS_EXTRACTION_FAILED = "EXTRACTION_FAILED"

CURRENCY_MINOR_UNITS: dict[str, int] = {
    "EGP": 2,
    "USD": 2,
    "EUR": 2,
    "GBP": 2,
    "AED": 2,
    "SAR": 2,
}
CENT = Decimal("0.01")
PRINTED_TOTALS_CURRENCY = "EGP"
_HUNDRED = Decimal(100)

# Codes carried by FAILED checks: the printed values disagree.
MISMATCH_CODES = frozenset(
    {
        "ROW_QTY_RATE_MISMATCH",
        "ROW_VAT_MISMATCH",
        "ROW_GROSS_MISMATCH",
        "ROW_EGP_AMOUNT_MISMATCH",
        "TOTAL_VAT_MISMATCH",
        "TOTAL_AMOUNT_MISMATCH",
        "TOTAL_PAYABLE_MISMATCH",
        "PRINTED_TOTALS_DISAGREE",
    }
)


@dataclass(frozen=True)
class RclValidationIssue:
    code: str
    message: str
    severity: str
    row_number: Optional[int] = None
    field: Optional[str] = None

    def to_dict(self) -> dict[str, object]:
        return {
            "code": self.code,
            "severity": self.severity,
            "message": self.message,
            "rowNumber": self.row_number,
            "field": self.field,
        }


@dataclass(frozen=True)
class ChargeAmounts:
    """Printed amounts of one charge row. A field is None when its cell is blank or unreadable."""

    row_number: int
    currency: Optional[str]
    quantity: Optional[Decimal]
    rate: Optional[Decimal]
    amount_before_tax: Optional[Decimal]
    vat_percentage: Optional[Decimal]
    vat_amount: Optional[Decimal]
    amount_after_tax: Optional[Decimal]
    exchange_rate: Optional[Decimal]
    invoice_amount: Optional[Decimal]


@dataclass(frozen=True)
class PrintedTotals:
    currency: Optional[str]
    total_vat: Optional[Decimal]
    total_amount: Optional[Decimal]
    total_payable: Optional[Decimal]


@dataclass(frozen=True)
class ReconciliationCheck:
    check_id: str
    status: str
    code: str
    message: str
    row_number: Optional[int]
    field: Optional[str]
    currency: Optional[str]
    expected: Optional[Decimal]
    printed: Optional[Decimal]

    @property
    def difference(self) -> Optional[Decimal]:
        if self.expected is None or self.printed is None:
            return None
        return _money(self.printed - self.expected)

    def to_issue(self) -> RclValidationIssue:
        severity = "error" if self.status == FAILED else "warning"
        return RclValidationIssue(self.code, self.message, severity, self.row_number, self.field)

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
            "actual": _text(self.printed),
            "difference": _text(self.difference),
        }


def minor_unit_tolerance(currency: str) -> Optional[Decimal]:
    """Return one minor unit for a configured currency, or None if unknown."""
    minor = CURRENCY_MINOR_UNITS.get(currency)
    if minor is None:
        return None
    return Decimal(1).scaleb(-minor)


def egp_equivalent(amount: Decimal, exchange_rate: Decimal) -> Decimal:
    """Row amount in EGP, rounded half-up to the cent."""
    return _money(amount * exchange_rate)


def check_charge(charge: ChargeAmounts) -> list[ReconciliationCheck]:
    """Row checks: quantity x rate, VAT, gross, and EGP conversion."""
    if not charge.currency:
        return [_unverifiable("CURRENCY_NOT_VERIFIABLE", f"Row {charge.row_number}: currency is not printed", charge.row_number, "currency", None)]
    if minor_unit_tolerance(charge.currency) is None:
        return [
            _unverifiable(
                "UNSUPPORTED_CURRENCY",
                f"Row {charge.row_number}: no minor-unit precision is configured for currency {charge.currency!r}",
                charge.row_number,
                "currency",
                charge.currency,
            )
        ]
    return [
        _quantity_rate_check(charge),
        _vat_check(charge),
        _gross_check(charge),
        _egp_check(charge),
    ]


def check_invoice_totals(
    charges: Sequence[ChargeAmounts],
    totals: PrintedTotals,
    *,
    require_total_amount: bool,
) -> list[ReconciliationCheck]:
    """Invoice checks: the printed VAT, EGP total and payable against the sums of the rows.

    `require_total_amount` is True when the template prints an EGP total. A transaction-currency
    invoice with no EGP total skips that check rather than failing it.
    """
    if not totals.currency:
        return [_unverifiable("TOTAL_CURRENCY_NOT_FOUND", "Printed total currency is missing", None, "currency", None)]
    if totals.currency != PRINTED_TOTALS_CURRENCY:
        return [
            _unverifiable(
                "UNSUPPORTED_CURRENCY",
                f"Printed totals are in {totals.currency}; this template prints {PRINTED_TOTALS_CURRENCY} totals",
                None,
                "currency",
                totals.currency,
            )
        ]
    if not charges:
        return [_unverifiable("NO_CHARGE_ROWS", "No charge rows were parsed", None, None, None)]
    checks = [_total_vat_check(charges, totals)]
    if require_total_amount:
        checks.append(_total_amount_check(charges, totals))
    checks.append(_total_payable_check(charges, totals))
    if totals.total_amount is not None and totals.total_payable is not None:
        checks.append(_printed_totals_agree_check(totals))
    return checks


def reconcile_invoice(
    charges: Sequence[ChargeAmounts],
    totals: PrintedTotals,
    *,
    require_total_amount: bool,
) -> tuple[str, list[ReconciliationCheck]]:
    """Run every check. Any FAILED check makes the invoice a MISMATCH. Otherwise any UNVERIFIABLE
    check makes it UNVERIFIABLE. RECONCILED requires every check to be PASSED."""
    checks: list[ReconciliationCheck] = []
    for charge in charges:
        checks.extend(check_charge(charge))
    checks.extend(check_invoice_totals(charges, totals, require_total_amount=require_total_amount))
    return reconciliation_status(checks), checks


def reconciliation_status(checks: Sequence[ReconciliationCheck]) -> str:
    if any(check.status == FAILED for check in checks):
        return STATUS_MISMATCH
    if any(check.status == UNVERIFIABLE for check in checks) or not checks:
        return STATUS_UNVERIFIABLE
    return STATUS_RECONCILED


def validate_charge_arithmetic(charge: ChargeAmounts) -> list[RclValidationIssue]:
    """Issues for every check that did not pass. Kept for callers that want issues, not checks."""
    return [check.to_issue() for check in check_charge(charge) if check.status != PASSED]


def validate_printed_totals(
    charges: Sequence[ChargeAmounts],
    totals: PrintedTotals,
    *,
    require_total_amount: bool = True,
) -> list[RclValidationIssue]:
    """Issues for every invoice-level check that did not pass."""
    return [
        check.to_issue()
        for check in check_invoice_totals(charges, totals, require_total_amount=require_total_amount)
        if check.status != PASSED
    ]


def _quantity_rate_check(charge: ChargeAmounts) -> ReconciliationCheck:
    check_id = "row.quantity_rate"
    if charge.quantity is None or charge.rate is None or charge.amount_before_tax is None:
        return _unverifiable(
            "AMOUNT_NOT_VERIFIABLE",
            f"Row {charge.row_number}: quantity, unit rate or amount before tax is not printed",
            charge.row_number,
            "amount_before_tax",
            charge.currency,
            check_id=check_id,
        )
    return _compare(
        check_id,
        "ROW_QTY_RATE_MISMATCH",
        f"Row {charge.row_number}: quantity x rate",
        charge.row_number,
        "amount_before_tax",
        charge.currency,
        _money(charge.quantity * charge.rate),
        _money(charge.amount_before_tax),
    )


def _vat_check(charge: ChargeAmounts) -> ReconciliationCheck:
    check_id = "row.vat"
    if charge.vat_percentage is None or charge.vat_amount is None:
        return _unverifiable(
            "VAT_NOT_VERIFIABLE",
            f"Row {charge.row_number}: VAT is not printed; a blank VAT is not treated as zero",
            charge.row_number,
            "vat_amount",
            charge.currency,
            check_id=check_id,
        )
    if charge.amount_before_tax is None:
        return _unverifiable(
            "AMOUNT_NOT_VERIFIABLE",
            f"Row {charge.row_number}: amount before tax is not printed",
            charge.row_number,
            "amount_before_tax",
            charge.currency,
            check_id=check_id,
        )
    return _compare(
        check_id,
        "ROW_VAT_MISMATCH",
        f"Row {charge.row_number}: amount before tax x VAT%",
        charge.row_number,
        "vat_amount",
        charge.currency,
        _money(charge.amount_before_tax * charge.vat_percentage / _HUNDRED),
        _money(charge.vat_amount),
    )


def _gross_check(charge: ChargeAmounts) -> ReconciliationCheck:
    check_id = "row.gross"
    if charge.amount_before_tax is None or charge.vat_amount is None or charge.amount_after_tax is None:
        field = "vat_amount" if charge.vat_amount is None else "amount_after_tax"
        code = "VAT_NOT_VERIFIABLE" if charge.vat_amount is None else "AMOUNT_NOT_VERIFIABLE"
        return _unverifiable(
            code,
            f"Row {charge.row_number}: net, VAT or gross amount is not printed",
            charge.row_number,
            field,
            charge.currency,
            check_id=check_id,
        )
    return _compare(
        check_id,
        "ROW_GROSS_MISMATCH",
        f"Row {charge.row_number}: amount before tax + VAT",
        charge.row_number,
        "amount_after_tax",
        charge.currency,
        _money(charge.amount_before_tax + charge.vat_amount),
        _money(charge.amount_after_tax),
    )


def _egp_check(charge: ChargeAmounts) -> ReconciliationCheck:
    check_id = "row.egp_amount"
    if charge.amount_after_tax is None:
        return _unverifiable(
            "AMOUNT_NOT_VERIFIABLE",
            f"Row {charge.row_number}: gross amount is not printed",
            charge.row_number,
            "amount_after_tax",
            charge.currency,
            check_id=check_id,
        )
    if charge.exchange_rate is None:
        return _unverifiable(
            "EXCHANGE_RATE_NOT_VERIFIABLE",
            f"Row {charge.row_number}: exchange rate is not printed; it is not inferred",
            charge.row_number,
            "exchange_rate",
            charge.currency,
            check_id=check_id,
        )
    if charge.invoice_amount is None:
        return _unverifiable(
            "AMOUNT_NOT_VERIFIABLE",
            f"Row {charge.row_number}: invoice amount in EGP is not printed",
            charge.row_number,
            "invoice_amount",
            charge.currency,
            check_id=check_id,
        )
    return _compare(
        check_id,
        "ROW_EGP_AMOUNT_MISMATCH",
        f"Row {charge.row_number}: amount after tax x exchange rate",
        charge.row_number,
        "invoice_amount",
        charge.currency,
        egp_equivalent(charge.amount_after_tax, charge.exchange_rate),
        _money(charge.invoice_amount),
    )


def _total_vat_check(charges: Sequence[ChargeAmounts], totals: PrintedTotals) -> ReconciliationCheck:
    check_id = "total.vat"
    if totals.total_vat is None:
        return _unverifiable("VAT_NOT_VERIFIABLE", "Printed total VAT is blank", None, "total_vat", PRINTED_TOTALS_CURRENCY, check_id=check_id)
    missing = [c.row_number for c in charges if c.vat_amount is None or c.exchange_rate is None]
    if missing:
        return _unverifiable(
            "VAT_NOT_VERIFIABLE",
            f"Total VAT cannot be summed: row(s) {', '.join(map(str, missing))} have no printed VAT or exchange rate",
            None,
            "total_vat",
            PRINTED_TOTALS_CURRENCY,
            check_id=check_id,
        )
    expected = sum((egp_equivalent(c.vat_amount, c.exchange_rate) for c in charges), Decimal(0))
    return _compare(check_id, "TOTAL_VAT_MISMATCH", "Sum of row VAT in EGP", None, "total_vat", PRINTED_TOTALS_CURRENCY, _money(expected), _money(totals.total_vat))


def _total_amount_check(charges: Sequence[ChargeAmounts], totals: PrintedTotals) -> ReconciliationCheck:
    check_id = "total.amount"
    if totals.total_amount is None:
        return _unverifiable("TOTAL_NOT_PRINTED", "Printed total amount in EGP is blank", None, "total_amount", PRINTED_TOTALS_CURRENCY, check_id=check_id)
    if any(c.amount_after_tax is None or c.exchange_rate is None for c in charges):
        return _unverifiable("AMOUNT_NOT_VERIFIABLE", "Total amount cannot be summed: a row has no printed gross or exchange rate", None, "total_amount", PRINTED_TOTALS_CURRENCY, check_id=check_id)
    expected = sum((egp_equivalent(c.amount_after_tax, c.exchange_rate) for c in charges), Decimal(0))
    return _compare(check_id, "TOTAL_AMOUNT_MISMATCH", "Sum of row gross in EGP", None, "total_amount", PRINTED_TOTALS_CURRENCY, _money(expected), _money(totals.total_amount))


def _total_payable_check(charges: Sequence[ChargeAmounts], totals: PrintedTotals) -> ReconciliationCheck:
    check_id = "total.payable"
    if totals.total_payable is None:
        return _unverifiable("TOTAL_NOT_PRINTED", "Printed total payable is blank", None, "total_payable", PRINTED_TOTALS_CURRENCY, check_id=check_id)
    if any(c.invoice_amount is None for c in charges):
        return _unverifiable("AMOUNT_NOT_VERIFIABLE", "Total payable cannot be summed: a row has no printed EGP amount", None, "total_payable", PRINTED_TOTALS_CURRENCY, check_id=check_id)
    expected = sum((_money(c.invoice_amount) for c in charges), Decimal(0))
    return _compare(check_id, "TOTAL_PAYABLE_MISMATCH", "Sum of row EGP amounts", None, "total_payable", PRINTED_TOTALS_CURRENCY, _money(expected), _money(totals.total_payable))


def _printed_totals_agree_check(totals: PrintedTotals) -> ReconciliationCheck:
    return _compare(
        "total.printed_agree",
        "PRINTED_TOTALS_DISAGREE",
        "Printed total amount against printed total payable",
        None,
        "total_payable",
        PRINTED_TOTALS_CURRENCY,
        _money(totals.total_amount),
        _money(totals.total_payable),
    )


def _compare(
    check_id: str,
    mismatch_code: str,
    label: str,
    row_number: Optional[int],
    field: str,
    currency: Optional[str],
    expected: Decimal,
    printed: Decimal,
) -> ReconciliationCheck:
    if expected == printed:
        return ReconciliationCheck(check_id, PASSED, check_id, f"{label} agrees", row_number, field, currency, expected, printed)
    return ReconciliationCheck(
        check_id,
        FAILED,
        mismatch_code,
        f"{label} is {expected}, printed {printed}",
        row_number,
        field,
        currency,
        expected,
        printed,
    )


def _unverifiable(
    code: str,
    message: str,
    row_number: Optional[int],
    field: Optional[str],
    currency: Optional[str],
    *,
    check_id: Optional[str] = None,
) -> ReconciliationCheck:
    return ReconciliationCheck(check_id or code.lower(), UNVERIFIABLE, code, message, row_number, field, currency, None, None)


def _money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def _text(value: Optional[Decimal]) -> Optional[str]:
    return None if value is None else format(value, "f")

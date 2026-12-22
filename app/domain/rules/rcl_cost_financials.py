"""Arithmetic checks for DP World cost invoices.

Every printed value is kept as printed. Decimal arithmetic only checks them. There is no tolerance: a difference
is a MISMATCH, and it is reported with its exact size. No exchange rate is applied, and a VAT row that is absent
is not assumed to be zero.

Check statuses: PASSED, MISMATCH, NOT_APPLICABLE, UNVERIFIABLE.
Invoice statuses: RECONCILED (every check passed or not applicable), MISMATCH (at least one check failed),
UNVERIFIABLE (no check failed, but at least one value needed for a check is not printed).
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Iterable

CENT = Decimal("0.01")

PASSED = "PASSED"
MISMATCH = "MISMATCH"
NOT_APPLICABLE = "NOT_APPLICABLE"
UNVERIFIABLE = "UNVERIFIABLE"

RECONCILED = "RECONCILED"
INVOICE_MISMATCH = "MISMATCH"
INVOICE_UNVERIFIABLE = "UNVERIFIABLE"


def _money(value: Decimal) -> str:
    return f"{value.quantize(CENT, rounding=ROUND_HALF_UP):,.2f}"


def _check(code: str, status: str, expected: Decimal | None = None, printed: Decimal | None = None,
           message: str = "") -> dict[str, Any]:
    difference = None
    if expected is not None and printed is not None:
        difference = _money(printed - expected)
    return {
        "code": code,
        "status": status,
        "expected": None if expected is None else _money(expected),
        "printed": None if printed is None else _money(printed),
        "difference": difference,
        "message": message,
    }


def row_check(row_number: int, rate: Decimal, quantity: Decimal, amount: Decimal) -> dict[str, Any]:
    """rate x quantity, rounded half-up to cents, against the printed row amount. The printed amount is kept."""
    expected = (rate * quantity).quantize(CENT, rounding=ROUND_HALF_UP)
    if expected == amount:
        return _check(f"ROW_{row_number}_RATE_X_QUANTITY", PASSED, expected, amount)
    return _check(
        f"ROW_{row_number}_RATE_X_QUANTITY",
        MISMATCH,
        expected,
        amount,
        "The printed amount differs from rate x quantity. The printed value is kept unchanged.",
    )


def reconcile(
    amounts: Iterable[Decimal],
    row_checks: list[dict[str, Any]],
    *,
    header_currency: str | None,
    table_currency: str,
    subtotal: Decimal | None,
    vat: Decimal | None,
    total: Decimal | None,
) -> dict[str, Any]:
    checks = list(row_checks)
    charge_sum = sum(amounts, Decimal("0"))

    if subtotal is not None:
        status = PASSED if charge_sum == subtotal else MISMATCH
        checks.append(_check("CHARGES_VS_SUBTOTAL", status, charge_sum, subtotal))
    else:
        checks.append(_check("CHARGES_VS_SUBTOTAL", NOT_APPLICABLE, message="No Sub Total is printed."))

    if total is None:
        checks.append(_check("TOTAL_PRINTED", UNVERIFIABLE, message="The final amount is not printed."))
    elif subtotal is None:
        if vat is None:
            status = PASSED if charge_sum == total else MISMATCH
            checks.append(_check("CHARGES_VS_TOTAL", status, charge_sum, total,
                                 "No Sub Total and no VAT row are printed, so the charges are the whole total."))
        else:
            expected = charge_sum + vat
            status = PASSED if expected == total else MISMATCH
            checks.append(_check("CHARGES_PLUS_VAT_VS_TOTAL", status, expected, total))
    elif vat is None:
        checks.append(_check("VAT_PRINTED", UNVERIFIABLE,
                             message="No VAT row is printed. It is not assumed to be zero."))
    else:
        expected = subtotal + vat
        status = PASSED if expected == total else MISMATCH
        checks.append(_check("SUBTOTAL_PLUS_VAT_VS_TOTAL", status, expected, total))

    if header_currency is None:
        checks.append(_check("CURRENCY_CONSISTENT", UNVERIFIABLE, message="The header currency is not printed."))
    else:
        status = PASSED if header_currency == table_currency else MISMATCH
        checks.append({"code": "CURRENCY_CONSISTENT", "status": status, "expected": table_currency,
                       "printed": header_currency, "difference": None, "message": ""})

    return {"status": invoice_status(checks), "checks": checks}


def invoice_status(checks: list[dict[str, Any]]) -> str:
    statuses = {check["status"] for check in checks}
    if MISMATCH in statuses:
        return INVOICE_MISMATCH
    if UNVERIFIABLE in statuses:
        return INVOICE_UNVERIFIABLE
    return RECONCILED

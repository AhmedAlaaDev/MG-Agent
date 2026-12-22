"""Financial reconciliation rules for RCL import invoices, checked without PDFs.

Each test states the printed values of a small invoice and the expected status of the checks.
Blank values are never treated as zero. Money is compared at cents with half-up rounding.
"""

from dataclasses import replace
from decimal import Decimal as D

from app.domain.rules.rcl_invoice_financials import (
    FAILED,
    PASSED,
    STATUS_MISMATCH,
    STATUS_RECONCILED,
    STATUS_UNVERIFIABLE,
    UNVERIFIABLE,
    ChargeAmounts,
    PrintedTotals,
    check_charge,
    reconcile_invoice,
)


def row(number: int = 1, **overrides) -> ChargeAmounts:
    """A correct EGP row: 1 x 250.00, VAT 14% = 35.00, gross 285.00, EGP 285.00."""
    values = dict(
        row_number=number,
        currency="EGP",
        quantity=D("1"),
        rate=D("250.00"),
        amount_before_tax=D("250.00"),
        vat_percentage=D("14.00"),
        vat_amount=D("35.00"),
        amount_after_tax=D("285.00"),
        exchange_rate=D("1.000000"),
        invoice_amount=D("285.00"),
    )
    values.update(overrides)
    return ChargeAmounts(**values)


def totals(**overrides) -> PrintedTotals:
    values = dict(currency="EGP", total_vat=D("35.00"), total_amount=D("285.00"), total_payable=D("285.00"))
    values.update(overrides)
    return PrintedTotals(**values)


def statuses(checks) -> dict[str, str]:
    return {check.check_id: check.status for check in checks}


def codes(checks) -> set[str]:
    return {check.code for check in checks if check.status != PASSED}


def reconcile(charges, printed=None, *, require_total_amount=True):
    return reconcile_invoice(charges, printed or totals(), require_total_amount=require_total_amount)


# Row arithmetic -------------------------------------------------------------------------


def test_valid_row_passes_every_row_check():
    assert set(statuses(check_charge(row()))) == {"row.quantity_rate", "row.vat", "row.gross", "row.egp_amount"}
    assert all(c.status == PASSED for c in check_charge(row()))


# A wrong printed value also fails the checks that depend on it, so each test asserts its own check.


def test_incorrect_net_is_a_quantity_rate_mismatch():
    assert "ROW_QTY_RATE_MISMATCH" in codes(check_charge(row(amount_before_tax=D("251.00"))))


def test_incorrect_vat_is_a_vat_mismatch_with_expected_and_printed_values():
    [vat] = [c for c in check_charge(row(vat_amount=D("36.00"))) if c.check_id == "row.vat"]
    assert (vat.status, vat.code) == (FAILED, "ROW_VAT_MISMATCH")
    assert (vat.expected, vat.printed, vat.difference) == (D("35.00"), D("36.00"), D("1.00"))


def test_incorrect_gross_is_a_gross_mismatch():
    assert "ROW_GROSS_MISMATCH" in codes(check_charge(row(amount_after_tax=D("286.00"))))


def test_currency_conversion_is_rounded_half_up_to_the_cent():
    # 20.00 x 51.9354 = 1038.708 -> 1038.71
    charge = row(currency="USD", quantity=D("1"), rate=D("20.00"), amount_before_tax=D("20.00"),
                 vat_percentage=D("0.00"), vat_amount=D("0.00"), amount_after_tax=D("20.00"),
                 exchange_rate=D("51.935400"), invoice_amount=D("1038.71"))
    assert codes(check_charge(charge)) == set()


def test_wrong_conversion_is_an_egp_amount_mismatch():
    charge = row(currency="USD", quantity=D("1"), rate=D("20.00"), amount_before_tax=D("20.00"),
                 vat_percentage=D("0.00"), vat_amount=D("0.00"), amount_after_tax=D("20.00"),
                 exchange_rate=D("51.935400"), invoice_amount=D("1038.70"))
    assert codes(check_charge(charge)) == {"ROW_EGP_AMOUNT_MISMATCH"}


def test_half_cent_rounds_up_as_a_documented_rule_and_is_not_a_tolerance():
    # 1.00 x 0.125 = 0.125 rounds half-up to 0.13. A printed 0.12 is a mismatch, not an accepted tolerance.
    charge = row(currency="USD", quantity=D("1"), rate=D("1.00"), amount_before_tax=D("1.00"),
                 vat_percentage=D("0.00"), vat_amount=D("0.00"), amount_after_tax=D("1.00"),
                 exchange_rate=D("0.125"), invoice_amount=D("0.13"))
    assert codes(check_charge(charge)) == set()
    assert codes(check_charge(replace(charge, invoice_amount=D("0.12")))) == {"ROW_EGP_AMOUNT_MISMATCH"}


def test_explicit_zero_vat_is_verified_when_printed():
    charge = row(vat_percentage=D("0.00"), vat_amount=D("0.00"), amount_after_tax=D("250.00"), invoice_amount=D("250.00"))
    status, checks = reconcile([charge], totals(total_vat=D("0.00"), total_amount=D("250.00"), total_payable=D("250.00")))
    assert status == STATUS_RECONCILED


def test_blank_vat_is_unverifiable_and_never_zero():
    charge = row(vat_percentage=None, vat_amount=None, amount_after_tax=None, invoice_amount=None)
    status, checks = reconcile([charge], totals(total_vat=D("0.00"), total_amount=None, total_payable=D("250.00")),
                               require_total_amount=False)
    assert status == STATUS_UNVERIFIABLE
    assert "VAT_NOT_VERIFIABLE" in codes(checks)


def test_missing_exchange_rate_is_not_inferred():
    charge = row(exchange_rate=None)
    checks = check_charge(charge)
    assert statuses(checks)["row.egp_amount"] == UNVERIFIABLE
    assert [c.code for c in checks if c.status == UNVERIFIABLE] == ["EXCHANGE_RATE_NOT_VERIFIABLE"]


def test_unconfigured_currency_is_unverifiable_not_guessed():
    checks = check_charge(row(currency="XYZ"))
    assert [(c.status, c.code) for c in checks] == [(UNVERIFIABLE, "UNSUPPORTED_CURRENCY")]


# Invoice totals -------------------------------------------------------------------------


def test_printed_vat_total_that_disagrees_with_the_rows_is_a_mismatch():
    status, checks = reconcile([row()], totals(total_vat=D("36.00")))
    assert status == STATUS_MISMATCH
    assert codes(checks) == {"TOTAL_VAT_MISMATCH"}


def test_printed_payable_that_disagrees_with_the_rows_is_a_mismatch():
    status, checks = reconcile([row()], totals(total_payable=D("284.00"), total_amount=D("284.00")))
    assert status == STATUS_MISMATCH
    assert {"TOTAL_PAYABLE_MISMATCH", "TOTAL_AMOUNT_MISMATCH"} <= codes(checks)


def test_unexplained_one_cent_payable_difference_is_a_mismatch():
    status, checks = reconcile([row()], totals(total_payable=D("285.01"), total_amount=D("285.00")))
    assert status == STATUS_MISMATCH
    [payable] = [c for c in checks if c.check_id == "total.payable"]
    assert (payable.expected, payable.printed, payable.difference) == (D("285.00"), D("285.01"), D("0.01"))


def test_blank_printed_total_is_unverifiable_and_not_zero():
    status, checks = reconcile([row()], totals(total_payable=None))
    assert status == STATUS_UNVERIFIABLE
    assert "TOTAL_NOT_PRINTED" in codes(checks)


def test_blank_printed_vat_total_is_unverifiable():
    status, checks = reconcile([row()], totals(total_vat=None))
    assert status == STATUS_UNVERIFIABLE
    assert "VAT_NOT_VERIFIABLE" in codes(checks)


def test_transaction_currency_invoice_without_an_egp_total_skips_that_check():
    status, checks = reconcile([row()], totals(total_amount=None), require_total_amount=False)
    assert status == STATUS_RECONCILED
    assert "total.amount" not in statuses(checks)


def test_multiple_lines_are_summed_before_comparison():
    second = row(2, amount_before_tax=D("625.00"), rate=D("625.00"), vat_amount=D("87.50"),
                 amount_after_tax=D("712.50"), invoice_amount=D("712.50"))
    status, _ = reconcile([row(), second], totals(total_vat=D("122.50"), total_amount=D("997.50"), total_payable=D("997.50")))
    assert status == STATUS_RECONCILED


def test_mixed_currency_invoice_reconciles_in_egp():
    usd = row(2, currency="USD", rate=D("20.00"), amount_before_tax=D("20.00"), vat_percentage=D("0.00"),
              vat_amount=D("0.00"), amount_after_tax=D("20.00"), exchange_rate=D("50.250000"),
              invoice_amount=D("1005.00"))
    status, _ = reconcile([row(), usd], totals(total_vat=D("35.00"), total_amount=D("1290.00"), total_payable=D("1290.00")))
    assert status == STATUS_RECONCILED


def test_any_unverifiable_line_blocks_reconciliation_even_when_other_lines_match():
    status, checks = reconcile([row(), row(2, vat_amount=None)], totals(total_vat=D("35.00"), total_amount=None,
                                                                       total_payable=D("570.00")),
                               require_total_amount=False)
    assert status == STATUS_UNVERIFIABLE
    assert statuses(checks)["row.quantity_rate"] == PASSED


def test_a_mismatch_outranks_an_unverifiable_check():
    status, _ = reconcile([row(vat_amount=D("36.00")), row(2, vat_amount=None)], totals(total_vat=D("35.00"),
                                                                                     total_amount=None,
                                                                                     total_payable=D("570.00")),
                          require_total_amount=False)
    assert status == STATUS_MISMATCH


def test_no_charge_rows_is_unverifiable():
    status, checks = reconcile([], totals())
    assert status == STATUS_UNVERIFIABLE
    assert codes(checks) == {"NO_CHARGE_ROWS"}

"""Contract tests: the FastAPI adapter against the NestJS backend's actual source.

The backend is read, never written. Where its source is present, the field lists in
app/application/rcl_nestjs_contract.py must equal the field names declared there. Where it is absent,
the field-list tests are skipped with the reason stated, and the rest still run.
"""

import re
from pathlib import Path

import pytest

from app.application import rcl_nestjs_contract as contract
from app.application.rcl_sales import build_rcl_sales_extraction
from app.infrastructure.pdf.parsers.pdf_rcl_import_invoice import parse_rcl_import_invoice_pdf
from paths import PROJECT_ROOT
from test_rcl_sales_real_invoices import GOLDEN, REAL

BACKEND_RCL = PROJECT_ROOT.parent / "backend" / "src" / "modules" / "application" / "rcl-invoice-import"
TYPES_FILE = BACKEND_RCL / "rcl-invoice-import.types.ts"
CONTROLLER_FILE = BACKEND_RCL / "rcl-invoice-import.controller.ts"
EXCHANGE_NAMES = {"exchangeRate", "exchange_rate", "exchangeRateRaw", "exch"}

needs_backend_source = pytest.mark.skipif(
    not TYPES_FILE.exists(),
    reason="NestJS backend source is not present at ../backend; field-name checks cannot run",
)


def _interface_block(source: str, name: str) -> list[str]:
    lines = source.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith(f"export interface {name} {{"))
    block = []
    for line in lines[start + 1 :]:
        if line.startswith("}"):
            break
        block.append(line)
    return block


def _top_fields(source: str, name: str) -> dict[str, bool]:
    """Field name -> optional? for the direct members of an exported interface (two-space indent)."""
    fields: dict[str, bool] = {}
    for line in _interface_block(source, name):
        match = re.match(r"^  (\w+)(\?)?:", line)
        if match:
            fields[match.group(1)] = bool(match.group(2))
    return fields


def _nested_fields(source: str, name: str, key: str) -> dict[str, bool]:
    """Members of an inline object type assigned to `key` inside an interface (four-space indent)."""
    block = _interface_block(source, name)
    start = next(i for i, line in enumerate(block) if re.match(rf"^  {key}\??: \{{", line))
    fields: dict[str, bool] = {}
    for line in block[start + 1 :]:
        if line.startswith("  }") or line.startswith("  };"):
            break
        match = re.match(r"^    (\w+)(\?)?:", line)
        if match:
            fields[match.group(1)] = bool(match.group(2))
    return fields


@needs_backend_source
def test_payload_fields_are_exactly_the_backend_rcl_invoice_payload_members():
    source = TYPES_FILE.read_text(encoding="utf-8")
    declared = _top_fields(source, "RclInvoicePayload")
    assert set(contract.PAYLOAD_FIELDS) - {"totals", "validation", "charges"} <= set(declared)
    assert set(declared) == set(contract.PAYLOAD_FIELDS)


@needs_backend_source
def test_charge_fields_are_the_backend_members_without_the_exchange_rate():
    declared = _top_fields(TYPES_FILE.read_text(encoding="utf-8"), "RclInvoicePayloadCharge")
    assert declared.get("exchangeRate") is True, "the backend must still treat exchangeRate as optional"
    assert set(contract.CHARGE_FIELDS) == set(declared) - {"exchangeRate"}


@needs_backend_source
def test_totals_fields_match_the_backend_totals_type():
    declared = _nested_fields(TYPES_FILE.read_text(encoding="utf-8"), "RclInvoicePayload", "totals")
    assert set(contract.TOTALS_FIELDS) == set(declared)
    assert declared["transactionTotal"] is True and declared["sources"] is True


@needs_backend_source
def test_validation_issue_fields_match_the_backend_issue_type():
    declared = _top_fields(TYPES_FILE.read_text(encoding="utf-8"), "RclInvoicePayloadIssue")
    assert set(contract.ISSUE_FIELDS) == set(declared)


@needs_backend_source
def test_stage_body_fields_match_the_backend_controller_body():
    declared = _top_fields(CONTROLLER_FILE.read_text(encoding="utf-8"), "StageRclInvoiceBody")
    assert set(contract.STAGE_BODY_FIELDS) == set(declared)


def test_the_adapter_declares_no_exchange_rate_field_anywhere():
    for group in (contract.PAYLOAD_FIELDS, contract.CHARGE_FIELDS, contract.TOTALS_FIELDS, contract.ISSUE_FIELDS):
        assert not EXCHANGE_NAMES & set(group)


def _stage(name: str) -> dict:
    data = (REAL / name).read_bytes()
    payload = parse_rcl_import_invoice_pdf(data)
    import hashlib

    extraction = build_rcl_sales_extraction(payload, file_sha256=hashlib.sha256(data).hexdigest())
    assert extraction["validation"]["ok"] is True
    return contract.build_stage_request(payload, file_sha256=hashlib.sha256(data).hexdigest())


@pytest.mark.parametrize("golden", GOLDEN, ids=lambda g: g.file)
def test_each_real_invoice_is_projected_with_its_printed_identity_and_rows(golden):
    body = _stage(golden.file)
    payload = body["payload"]
    assert payload["invoiceNumber"] == golden.invoice
    assert payload["blNumber"] == golden.bl
    assert payload["issuer"], "the issuer identifies the invoice for the backend's duplicate check"
    assert len(payload["charges"]) == len(golden.lines)
    for charge, line in zip(payload["charges"], golden.lines):
        assert charge["rowNumber"] == line.row
        assert charge["externalChargeCode"] == line.code
        assert charge["currency"] == line.currency
        assert charge["quantity"] == line.quantity
        assert charge["rate"] == line.rate
        assert charge["amountBeforeTax"] == line.net
        assert charge["vatPercentage"] == line.vat_percentage
        assert charge["vatAmount"] == line.vat
        assert charge["amountAfterTax"] == line.gross
        # The NestJS type still requires this member; its value is the printed column and no check uses it.
        assert "invoiceAmountEGP" in charge


@pytest.mark.parametrize("golden", GOLDEN, ids=lambda g: g.file)
def test_no_exchange_rate_and_no_fabricated_backend_identifiers_are_sent(golden):
    body = _stage(golden.file)
    names = contract.forwarded_field_names(body)
    assert not (EXCHANGE_NAMES & names)
    forbidden = {"operationId", "logisticServiceId", "tariffQuoteId", "currencyId", "transactioncurrencyid",
                 "mesco_Operation", "xollsp_LogisticService", "xollsp_TariffQuote", "xollsp_Currency"}
    assert not (forbidden & names)


def test_the_eight_invoices_forward_ten_charge_rows():
    rows = [len(_stage(g.file)["payload"]["charges"]) for g in GOLDEN]
    assert len(rows) == 8
    assert sum(rows) == 10


def test_printed_totals_are_sent_as_printed_and_the_missing_subtotal_is_null():
    payload = _stage(GOLDEN[4].file)["payload"]  # ISOKA2026006150: EGP rows, VAT 204.75, payable 1111.50
    assert payload["totals"]["vatAmount"] == "204.75"
    assert payload["totals"]["totalPayable"] == "1111.50"
    assert payload["totals"]["totalAmount"] == "1111.50"
    assert payload["totals"]["amountBeforeTax"] is None


def test_the_usd_transaction_total_is_sent_for_the_backend_reconciliation():
    payload = _stage(GOLDEN[3].file)["payload"]  # ISOKA2026006151: USD 22.80
    assert payload["totals"]["transactionTotal"] == {"currency": "USD", "amount": "22.80"}
    assert payload["totals"]["sources"]["vatAmount"] == {"currency": "EGP"}


def test_blank_row_vat_is_sent_as_null_never_zero():
    payload = _stage(GOLDEN[0].file)["payload"]  # ISOKP2026000694: VAT cells blank
    assert payload["charges"][0]["vatPercentage"] is None
    assert payload["charges"][0]["vatAmount"] is None


def test_duplicate_charge_codes_stay_two_rows_in_source_order():
    payload = _stage(GOLDEN[5].file)["payload"]  # ISOKP2026000687: two 15400 rows
    assert [c["rowNumber"] for c in payload["charges"]] == [1, 2]
    assert [c["externalChargeCode"] for c in payload["charges"]] == ["15400", "15400"]
    assert [c["rate"] for c in payload["charges"]] == ["500.00", "7675.00"]


def test_the_validation_block_has_the_backend_shape_and_drops_exchange_issues():
    payload = _stage(GOLDEN[2].file)["payload"]
    assert set(payload["validation"]) == {"ok", "errors", "warnings"}
    assert payload["validation"]["ok"] is True
    for issue in payload["validation"]["warnings"]:
        assert set(issue) == set(contract.ISSUE_FIELDS)
        assert issue["field"] not in EXCHANGE_NAMES

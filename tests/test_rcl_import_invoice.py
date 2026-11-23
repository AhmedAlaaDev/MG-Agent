"""RCL Feeder import tax invoice (FAR137 V.1.2): golden fixture and failure paths."""

from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import fitz
import pytest
from fastapi.testclient import TestClient

from app.domain.rules.rcl_invoice_financials import (
    ChargeAmounts,
    PrintedTotals,
    validate_charge_arithmetic,
    validate_printed_totals,
)
from app.infrastructure.pdf.parsers.pdf_rcl_import_invoice import (
    PdfWord,
    RclInvoiceParseError,
    parse_rcl_import_invoice_pdf,
    parse_rcl_import_invoice_words,
)
from app.main import app
from paths import PROJECT_ROOT
from rcl_pdf_builder import build_far137_pdf, make_charge

client = TestClient(app, headers={"Authorization": "Ticket a0000000-0000-4000-8000-000000000001"})
RCL_PDF = PROJECT_ROOT / "tests" / "test_fixtures" / "rcl" / "rcl_import_invoice_far137.pdf"
OTHER_NATIVE_PDF = PROJECT_ROOT / "tests" / "test_fixtures" / "cosco_6508637890.pdf"
SCANNED_PDF = PROJECT_ROOT / "tests" / "test_fixtures" / "saco_three_invoices_2026.pdf"

GOLDEN = {
    "templateId": "RCL_IMPORT_TAX_INVOICE_FAR137_V1_2",
    "issuer": "Rcl Feeder Pte Ltd",
    "reportingOffice": "MESCO-MARINE & ENGINEERING SERVICE COMPANY (MESCO)",
    "invoiceNumber": "ISOKA2025009268",
    "invoiceDate": "2025-10-27",
    "invoicePrintDate": "2025-10-22",
    "customerName": "MISR OCTOBER FOOD INDUSTRIES",
    "customerAddress": "6 OCTOBER 3ND ZONE EGYPT",
    "debtorCode": "MISOCF0001",
    "customerTRN": None,
    "blNumber": "DUBCB25007330",
    "containerNumbers": ["BMOU1690427"],
    "vesselName": "SM MAHI",
    "voyageNumber": "25007W",
    "etaEtd": "2025-10-25",
    "polCode": "AEDXB",
    "podCode": "EGSOK",
    "quotationReference": "DUB007852",
    "customerReference": None,
    "chargeCategory": "Manifest Charges",
    "charges": [
        {
            "rowNumber": 1,
            "externalChargeCode": "30490",
            "descriptionRaw": "30490-LIFT OFF CHARGE, A",
            "description": "LIFT OFF CHARGE",
            "suffix": "A",
            "sizeType": "20 GP",
            "quantity": "1",
            "currency": "EGP",
            "rate": "250.00",
            "amountBeforeTax": "250.00",
            "vatPercentage": "14.00",
            "vatAmount": "35.00",
            "amountAfterTax": "285.00",
            "exchangeRate": "1.000000",
            "invoiceAmountEGP": "285.00",
        },
        {
            "rowNumber": 2,
            "externalChargeCode": "40090",
            "descriptionRaw": "40090-D/O FEE (PER B/L), A",
            "description": "D/O FEE (PER B/L)",
            "suffix": "A",
            "sizeType": "0 **",
            "quantity": "1",
            "currency": "EGP",
            "rate": "625.00",
            "amountBeforeTax": "625.00",
            "vatPercentage": "14.00",
            "vatAmount": "87.50",
            "amountAfterTax": "712.50",
            "exchangeRate": "1.000000",
            "invoiceAmountEGP": "712.50",
        },
    ],
    "totals": {
        "currency": "EGP",
        "amountBeforeTax": None,
        "vatAmount": "122.50",
        "totalAmount": "997.50",
        "totalPayable": "997.50",
        "transactionTotal": None,
    },
}


def _load_words(path: Path = RCL_PDF) -> list[PdfWord]:
    document = fitz.open(path)
    try:
        return [
            PdfWord(str(w[4]), float(w[0]), float(w[1]), float(w[2]), float(w[3]))
            for w in document[0].get_text("words")
        ]
    finally:
        document.close()


def _edit_word(words: list[PdfWord], text: str, y0: float, x0: float, new_text=None) -> list[PdfWord]:
    """Replace (new_text) or drop (new_text=None) the one word at this position."""
    out: list[PdfWord] = []
    hits = 0
    for word in words:
        if word.text == text and abs(word.y0 - y0) < 0.5 and abs(word.x0 - x0) < 0.5:
            hits += 1
            if new_text is not None:
                out.append(replace(word, text=new_text))
            continue
        out.append(word)
    assert hits == 1, f"expected one word {text!r} at ({x0}, {y0}), found {hits}"
    return out


def _codes(issues: list[dict]) -> set[str]:
    return {issue["code"] for issue in issues}


def test_golden_fixture_keeps_raw_label_values_for_traceability():
    payload = parse_rcl_import_invoice_pdf(RCL_PDF.read_bytes())
    assert payload["rawLabelValues"]["customer_trn"] == ""
    assert payload["rawLabelValues"]["container_text"] == "BMOU1690427,"


def test_other_native_pdf_is_rejected_as_unsupported_template():
    with pytest.raises(RclInvoiceParseError) as excinfo:
        parse_rcl_import_invoice_pdf(OTHER_NATIVE_PDF.read_bytes())
    assert excinfo.value.code == "UNSUPPORTED_RCL_INVOICE_TEMPLATE"


def test_scanned_pdf_without_text_layer_is_not_guessed():
    with pytest.raises(RclInvoiceParseError) as excinfo:
        parse_rcl_import_invoice_pdf(SCANNED_PDF.read_bytes())
    assert excinfo.value.code == "NATIVE_TEXT_UNAVAILABLE"


def test_empty_and_malformed_files_fail_safely():
    with pytest.raises(RclInvoiceParseError) as empty:
        parse_rcl_import_invoice_pdf(b"")
    assert empty.value.code == "EMPTY_FILE"
    with pytest.raises(RclInvoiceParseError) as malformed:
        parse_rcl_import_invoice_pdf(b"not a pdf at all")
    assert malformed.value.code == "MALFORMED_PDF"


def test_multi_page_pdf_is_rejected():
    source = fitz.open(RCL_PDF)
    combined = fitz.open()
    combined.insert_pdf(source)
    combined.insert_pdf(source)
    data = combined.tobytes()
    combined.close()
    source.close()
    with pytest.raises(RclInvoiceParseError) as excinfo:
        parse_rcl_import_invoice_pdf(data)
    assert excinfo.value.code == "UNSUPPORTED_PAGE_COUNT"


def test_wrapped_description_line_does_not_create_a_phantom_charge():
    words = _load_words()
    words.append(PdfWord("CONTINUED", 50.0, 300.5, 100.0, 306.0))
    payload = parse_rcl_import_invoice_words(words)
    assert [c["rowNumber"] for c in payload["charges"]] == [1, 2]
    assert "CONTINUED" in payload["charges"][0]["descriptionRaw"]
    assert payload["validation"]["ok"] is True


def test_amount_displaced_into_wrong_column_blocks_the_invoice():
    words = _edit_word(_load_words(), "35.00", 291.0, 419.0, new_text=None)
    words.append(PdfWord("35.00", 340.0, 291.0, 370.0, 298.7))  # lands in the amount-before-tax band
    payload = parse_rcl_import_invoice_words(words)
    assert payload["validation"]["ok"] is False
    assert "INVALID_NUMERIC_VALUE" in _codes(payload["validation"]["errors"])


def test_foreign_currency_row_reconciles_when_its_egp_amount_matches():
    # Row 2 declared in USD with rate 1.0: the EGP-equivalent sums still reconcile to the printed EGP totals.
    words = _edit_word(_load_words(), "EGP", 306.16, 240.04, new_text="USD")
    payload = parse_rcl_import_invoice_words(words)
    assert payload["charges"][1]["currency"] == "USD"
    assert payload["validation"]["ok"] is True


def test_zero_vat_row_reconciles():
    charge = ChargeAmounts(
        row_number=1,
        currency="EGP",
        quantity=Decimal("2"),
        rate=Decimal("100.00"),
        amount_before_tax=Decimal("200.00"),
        vat_percentage=Decimal("0.00"),
        vat_amount=Decimal("0.00"),
        amount_after_tax=Decimal("200.00"),
        exchange_rate=Decimal("1.000000"),
        invoice_amount=Decimal("200.00"),
    )
    assert validate_charge_arithmetic(charge) == []


def test_exchange_rate_is_applied_once():
    charge = ChargeAmounts(
        row_number=1,
        currency="USD",
        quantity=Decimal("1"),
        rate=Decimal("100.00"),
        amount_before_tax=Decimal("100.00"),
        vat_percentage=Decimal("0.00"),
        vat_amount=Decimal("0.00"),
        amount_after_tax=Decimal("100.00"),
        exchange_rate=Decimal("50.250000"),
        invoice_amount=Decimal("5025.00"),
    )
    assert validate_charge_arithmetic(charge) == []
    doubled = replace(charge, invoice_amount=Decimal("252506.25"))
    assert [i.code for i in validate_charge_arithmetic(doubled)] == ["ROW_EGP_AMOUNT_MISMATCH"]


def test_unconfigured_currency_is_not_guessed():
    charge = ChargeAmounts(
        row_number=1,
        currency="XYZ",
        quantity=Decimal("1"),
        rate=Decimal("1.00"),
        amount_before_tax=Decimal("1.00"),
        vat_percentage=Decimal("0.00"),
        vat_amount=Decimal("0.00"),
        amount_after_tax=Decimal("1.00"),
        exchange_rate=Decimal("1.000000"),
        invoice_amount=Decimal("1.00"),
    )
    assert [i.code for i in validate_charge_arithmetic(charge)] == ["UNSUPPORTED_CURRENCY"]


def test_printed_totals_must_equal_the_row_sums_exactly_at_currency_precision():
    charge = ChargeAmounts(
        row_number=1,
        currency="EGP",
        quantity=Decimal("1"),
        rate=Decimal("250.00"),
        amount_before_tax=Decimal("250.00"),
        vat_percentage=Decimal("14.00"),
        vat_amount=Decimal("35.00"),
        amount_after_tax=Decimal("285.00"),
        exchange_rate=Decimal("1.000000"),
        invoice_amount=Decimal("285.00"),
    )
    good = PrintedTotals("EGP", Decimal("35.00"), Decimal("285.00"), Decimal("285.00"))
    assert validate_printed_totals([charge], good) == []
    off_by_cent = PrintedTotals("EGP", Decimal("35.01"), Decimal("285.00"), Decimal("285.00"))
    assert [i.code for i in validate_printed_totals([charge], off_by_cent)] == ["TOTAL_VAT_MISMATCH"]


def test_endpoint_returns_parsed_invoice_without_writes():
    with RCL_PDF.open("rb") as handle:
        response = client.post(
            "/extract/invoice/rcl-import/parse",
            files={"file": ("RCL Import invoice.pdf", handle, "application/pdf")},
        )
    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert body["data"]["invoice"]["number"] == "ISOKA2025009268"
    assert len(body["data"]["charges"]) == 2


def test_endpoint_rejects_non_pdf_with_a_public_error_code():
    response = client.post(
        "/extract/invoice/rcl-import/parse",
        files={"file": ("invoice.txt", b"text", "text/plain")},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_PDF"

    response = client.post(
        "/extract/invoice/rcl-import/parse",
        files={"file": ("invoice.pdf", b"not a pdf at all", "application/pdf")},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_PDF"


# --- submit endpoint: forwards to the NestJS backend with the caller's credentials -----------

import hashlib  # noqa: E402

import requests  # noqa: E402

from app.api.routers import rcl_invoices as rcl_router  # noqa: E402
from app.api.routers import rcl_sales as sales_router  # noqa: E402
from app.core.config import settings  # noqa: E402


@pytest.fixture(autouse=True)
def forwarding_mechanics_without_known_gaps(monkeypatch):
    """Forwarding mechanics only. The known backend gaps block forwarding by design; see test_rcl_sales_gaps.py."""
    monkeypatch.setattr(sales_router, "backend_gaps", lambda extraction: [])


class _FakeBackendResponse:
    def __init__(self, status_code: int, body: dict):
        self.status_code = status_code
        self._body = body
        self.text = str(body)

    def json(self) -> dict:
        return self._body


def _submit(auth: str | None = "Ticket a0000000-0000-4000-8000-000000000001", data: bytes | None = None):
    headers = {"Authorization": auth} if auth is not None else {"Authorization": ""}
    return client.post(
        "/extract/invoice/rcl-import/submit",
        files={"file": ("RCL Import invoice.pdf", data or RCL_PDF.read_bytes(), "application/pdf")},
        headers=headers,
    )


def test_submit_requires_authorization_before_reading_the_file(monkeypatch):
    monkeypatch.setattr(settings, "rcl_backend_base_url", "https://backend.example")
    response = _submit(auth=None)
    assert response.status_code == 401
    assert response.json()["detail"]["code"] == "AUTHORIZATION_REQUIRED"


def test_submit_fails_closed_when_the_backend_is_not_configured(monkeypatch):
    monkeypatch.setattr(settings, "rcl_backend_base_url", "")
    response = _submit()
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "RCL_BACKEND_NOT_CONFIGURED"


def test_submit_forwards_payload_hash_and_credentials_unchanged(monkeypatch):
    monkeypatch.setattr(settings, "rcl_backend_base_url", "https://backend.example/")
    captured: dict = {}

    def fake_post(url, **kwargs):
        captured.update(url=url, **kwargs)
        return _FakeBackendResponse(201, {"stagingStatus": "STAGED"})

    monkeypatch.setattr(rcl_router.requests, "post", fake_post)
    data = RCL_PDF.read_bytes()

    response = _submit(auth="Ticket a0000000-0000-4000-8000-000000000001", data=data)

    assert response.status_code == 201
    assert response.json() == {"stagingStatus": "STAGED"}
    assert captured["url"] == "https://backend.example/rcl-invoice-imports"
    assert captured["headers"] == {"Authorization": "Ticket a0000000-0000-4000-8000-000000000001"}
    assert captured["json"]["fileSha256"] == hashlib.sha256(data).hexdigest()
    assert captured["json"]["payload"]["invoiceNumber"] == "ISOKA2025009268"
    assert captured["timeout"] == rcl_router.BACKEND_TIMEOUT_SECONDS


def test_submit_passes_backend_refusals_through_with_their_status(monkeypatch):
    monkeypatch.setattr(settings, "rcl_backend_base_url", "https://backend.example")
    monkeypatch.setattr(
        rcl_router.requests,
        "post",
        lambda url, **kwargs: _FakeBackendResponse(409, {"message": "different content"}),
    )
    response = _submit()
    assert response.status_code == 409
    assert response.json() == {"message": "different content"}


def test_submit_reports_an_unreachable_backend_as_502(monkeypatch):
    monkeypatch.setattr(settings, "rcl_backend_base_url", "https://backend.example")

    def unreachable(url, **kwargs):
        raise requests.ConnectionError("no route")

    monkeypatch.setattr(rcl_router.requests, "post", unreachable)
    response = _submit()
    assert response.status_code == 502
    assert response.json()["detail"]["code"] == "RCL_BACKEND_UNREACHABLE"




def _subset(mapping: dict, keys) -> dict:
    return {key: mapping[key] for key in keys}


GOLDEN_CHARGE_KEYS = (
    "rowNumber", "externalChargeCode", "descriptionRaw", "description", "suffix", "sizeType",
    "quantity", "currency", "rate", "amountBeforeTax", "vatPercentage", "vatAmount",
    "amountAfterTax", "exchangeRate", "invoiceAmountEGP",
)


def test_golden_fixture_matches_the_printed_values():
    payload = parse_rcl_import_invoice_pdf(RCL_PDF.read_bytes())
    for key, expected in GOLDEN.items():
        if key in ("charges", "totals"):
            continue
        assert payload[key] == expected, key
    assert [_subset(c, GOLDEN_CHARGE_KEYS) for c in payload["charges"]] == GOLDEN["charges"]
    assert _subset(payload["totals"], GOLDEN["totals"]) == GOLDEN["totals"]


def test_golden_fixture_is_ok_with_only_the_print_date_and_verification_warnings():
    validation = parse_rcl_import_invoice_pdf(RCL_PDF.read_bytes())["validation"]
    assert validation["ok"] is True
    assert validation["errors"] == []
    assert _codes(validation["warnings"]) == {"PRINT_DATE_BEFORE_INVOICE_DATE", "FINANCIAL_VALUES_NOT_VERIFIED"}


def test_inconsistent_printed_vat_is_kept_as_printed_and_reported():
    # The row's VAT is changed so it no longer equals 14% of the net. The printed value must stay.
    words = _edit_word(_load_words(), "35.00", 291.0, 419.0, new_text="36.00")
    payload = parse_rcl_import_invoice_words(words)
    assert payload["validation"]["ok"] is True  # extraction succeeded
    assert payload["financialReconciliation"]["status"] == "MISMATCH"
    assert {"ROW_VAT_MISMATCH", "ROW_GROSS_MISMATCH", "TOTAL_VAT_MISMATCH"} <= _codes(
        payload["financialReconciliation"]["errors"]
    )
    assert payload["charges"][0]["vatAmount"] == "36.00"
    assert payload["totals"]["vatAmount"] == "122.50"


def test_inconsistent_printed_payable_is_kept_as_printed_and_reported():
    words = _edit_word(_load_words(), "997.50", 365.0, 572.64, new_text="997.00")
    payload = parse_rcl_import_invoice_words(words)
    assert payload["validation"]["ok"] is True
    assert payload["financialReconciliation"]["status"] == "MISMATCH"
    assert {"TOTAL_PAYABLE_MISMATCH", "PRINTED_TOTALS_DISAGREE"} <= _codes(
        payload["financialReconciliation"]["errors"]
    )
    assert payload["totals"]["totalPayable"] == "997.00"


def test_foreign_currency_row_is_kept_as_printed_with_its_printed_egp_amount():
    words = _edit_word(_load_words(), "EGP", 306.16, 240.04, new_text="USD")
    words = _edit_word(words, "1.000000", 306.16, 510.72, new_text="2.000000")
    payload = parse_rcl_import_invoice_words(words)
    assert payload["validation"]["ok"] is True
    assert payload["financialReconciliation"]["status"] == "MISMATCH"
    assert "ROW_EGP_AMOUNT_MISMATCH" in _codes(payload["financialReconciliation"]["errors"])
    assert payload["charges"][1]["exchangeRate"] == "2.000000"
    assert payload["charges"][1]["invoiceAmountEGP"] == "712.50"


def test_missing_printed_vat_total_is_null_and_unverifiable_but_not_an_extraction_error():
    words = _edit_word(_load_words(), "122.50", 405.48, 572.64, new_text=None)
    payload = parse_rcl_import_invoice_words(words)
    assert payload["validation"]["ok"] is True
    assert payload["financialReconciliation"]["status"] == "UNVERIFIABLE"
    assert payload["financialReconciliation"]["financialReconciled"] is False
    assert "VAT_NOT_VERIFIABLE" in _codes(payload["financialReconciliation"]["warnings"])
    assert payload["totals"]["vatAmount"] is None


def test_golden_fixture_is_financially_reconciled():
    reconciliation = parse_rcl_import_invoice_words(_load_words())["financialReconciliation"]
    assert reconciliation["status"] == "RECONCILED"
    assert reconciliation["financialReconciled"] is True
    assert reconciliation["errors"] == []
    assert reconciliation["warnings"] == []


def test_usd_invoice_values_are_extracted_exactly_as_printed():
    # SHACB26002949: the row is 20.00 USD, the printed VAT in EGP is 218.13 (inconsistent with the row).
    # The printed value is kept and the mismatch is reported as an error.
    path = PROJECT_ROOT / "tests" / "test_fixtures" / "rcl" / "rcl_usd_printed_vat_mismatch_SHACB26002949.pdf"
    payload = parse_rcl_import_invoice_words(_load_words(path))
    assert payload["validation"]["ok"] is True
    assert payload["financialReconciliation"]["status"] == "MISMATCH"
    assert "TOTAL_VAT_MISMATCH" in _codes(payload["financialReconciliation"]["errors"])
    assert payload["totals"] == {
        "currency": "EGP",
        "amountBeforeTax": None,
        "vatAmount": "218.13",
        "totalAmount": None,
        "transactionTotal": {"currency": "USD", "amount": "22.80"},
        "totalPayable": "1184.13",
        "sources": payload["totals"]["sources"],
    }
    charge = payload["charges"][0]
    assert (charge["currency"], charge["rate"], charge["amountBeforeTax"], charge["vatAmount"]) == ("USD", "20.00", "20.00", "2.80")
    assert (charge["amountAfterTax"], charge["exchangeRate"], charge["invoiceAmountEGP"]) == ("22.80", "51.935400", "1184.13")


def test_submit_never_stages_an_invoice_whose_amounts_do_not_reconcile(monkeypatch):
    monkeypatch.setattr(settings, "rcl_backend_base_url", "https://backend.example")
    monkeypatch.setattr(rcl_router.requests, "post", lambda url, **kwargs: pytest.fail("backend must not be called"))
    mismatched = build_far137_pdf(
        [make_charge(1, "30490", "LIFT OFF CHARGE", size_type="20 GP")],
        totals={"total_vat": "99.00"},
    )
    response = _submit(data=mismatched)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "FINANCIAL_RECONCILIATION_FAILED"
    assert response.json()["error"]["financialStatus"] == "MISMATCH"

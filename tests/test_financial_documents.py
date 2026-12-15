"""Spec scenarios 1-6 and 11 for the reviewed financial-document flow."""
import asyncio
from pathlib import Path

import pytest
from app.infrastructure.pdf import ocr_extractor

from app.application.financial_documents import (
    extract_financial_documents,
    resolve_payable,
    to_invoice_payload,
)
from app.application.invoice_dataverse_mapper import build_single_invoice_lookup_plan
from app.application.operation_reference_match import (
    match_method,
    match_operations,
    references_match,
)

FIXTURES = Path(__file__).parent / "test_fixtures"
COSCO_TEXT = (FIXTURES / "cosco_6508637890_layout.txt").read_text(encoding="utf-8")
COSCO_PDF = FIXTURES / "cosco_6508637890.pdf"
SACO_SCAN_PDF = FIXTURES / "saco_three_invoices_2026.pdf"


def _by_reference(documents):
    return {doc["document_reference"]: doc for doc in documents}


def test_financial_service_mapping_uses_unique_catalog_labels_and_keeps_unknowns_unresolved():
    descriptions = [
        "STORAGE", "Ocean Freight", "non stackable charges",
        "Discharge fees (مصاريف تفريغ)",
        "Administrative expenses (مصاريف إدارية)",
        "Electronic bill of lading insertion fees (م ادراج بوالص الكترونى)",
    ]
    labels = ["Storage Service", "Sea Freight", "Non Stackable Charges", "Discharge Fees", "Admin Fees", "Manifest fees"]
    references = {
        "currencies": [{"transactioncurrencyid": "egp", "isocurrencycode": "EGP"}],
        "shipping_lines": [{"mesco_shippinglineid": "vendor", "mesco_name": "Saco Shipping Egypt"}],
        "services": [{"xollsp_servicedefinitionid": str(index), "xollsp_name": label} for index, label in enumerate(labels)],
        "container_numbers": [],
    }
    plan = build_single_invoice_lookup_plan(
        {"currency": "EGP", "vendor_name": "Saco Shipping Egypt", "line_items": [{"service_description": name} for name in descriptions]},
        references,
    )
    services = plan["lookups"]["services"]
    assert [services[name]["id"] for name in descriptions] == ["0", "1", "2", "3", "4", None]
    assert services[descriptions[-1]]["status"] == "unresolved"


# Test 1 - mixed charge currencies
def test_mixed_charge_currencies_use_amount_due_currency():
    doc = _by_reference(extract_financial_documents(COSCO_TEXT))["F202656319"]
    assert doc["payable_currency"] == "USD"
    assert doc["payable_amount"] == "37.43"
    assert doc["currency_source"] == "AMOUNT DUE"
    charges = [(c["description"], c["original_amount"], c["original_currency"], c["payable_currency_amount"]) for c in doc["charges"]]
    assert charges == [
        ("DEST. DOC FEE", "20.00", "USD", "20.00"),
        ("Port Security Charge", "10.00", "EUR", "11.62"),
        ("Carrier Security Charge", "5.00", "EUR", "5.81"),
    ]
    assert doc["charges"][1]["exchange_rate"] == "1.16160"
    assert not [w for w in doc["warnings"] if "differ" in w]


def test_line_currency_never_wins_over_printed_payable_currency():
    lines = ["Port Security Charge 1 10.0000 EUR 10.00 1.16160 0% 11.62", "AMOUNT DUE USD 11.62"]
    charges = [{"original_currency": "EUR"}]
    assert resolve_payable(lines, charges)["payable_currency"] == "USD"


# Test 2 - EGP invoice
def test_egp_invoice_amount_due():
    payable = resolve_payable(["Subtotal: 800.00 EGP", "VAT: 112.00 EGP", "Amount Due: EGP 912.00"], [])
    assert payable["payable_currency"] == "EGP"
    assert str(payable["payable_amount"]) == "912.00"
    doc = _by_reference(extract_financial_documents(COSCO_TEXT))["L202689000"]
    assert (doc["payable_currency"], doc["payable_amount"], doc["subtotal"], doc["tax_amount"]) == ("EGP", "912.00", "800.00", "112.00")


def test_summary_currency_and_unresolved_currency():
    assert resolve_payable(["TOTAL IN USD", "GRAND TOTAL 50.00"], [])["payable_currency"] == "USD"
    unresolved = resolve_payable(["GRAND TOTAL 50.00"], [{"original_currency": "EUR"}, {"original_currency": "USD"}])
    assert unresolved["payable_currency"] is None


def test_printed_total_kept_and_mismatch_warned():
    text = "Invoice No. X1234567\nInvoice\nFee 1 10.0000 USD 10.00 1.00000 0% 10.00\nAMOUNT DUE USD 12.00\n"
    doc = extract_financial_documents(text)[0]
    assert doc["payable_amount"] == "12.00"
    assert any("differ" in w for w in doc["warnings"])


# Test 3 - multiple invoices in one PDF
EXPECTED = {
    "F202656319": ("claim", "Liner Claim", "USD", "37.43"),
    "L202689000": ("vendor_invoice", "Invoice", "EGP", "912.00"),
    "L202689028": ("vendor_invoice", "Invoice", "USD", "375.00"),
    "L202689050": ("vendor_invoice", "Invoice", "USD", "120.00"),
}


def _assert_cosco(documents):
    assert [d["document_reference"] for d in documents] == list(EXPECTED)
    for doc in documents:
        kind, label, currency, amount = EXPECTED[doc["document_reference"]]
        assert (doc["document_type"], doc["document_type_label"], doc["payable_currency"], doc["payable_amount"]) == (kind, label, currency, amount)
        assert doc["bill_of_lading"] == "6508637890"
        assert doc["container_number"] == "UETU5417513"
        assert doc["requires_review"] is True
    assert [d["source_pages"] for d in documents] == [[1], [2], [3], [4]]
    assert any("Liner Claim" in w for w in documents[0]["warnings"])
    assert not [w for d in documents for w in d["warnings"] if "differ" in w]


def test_cosco_layout_text_splits_into_four_documents():
    _assert_cosco(extract_financial_documents(COSCO_TEXT))


@pytest.mark.skipif(not COSCO_PDF.exists(), reason="COSCO PDF fixture missing")
def test_cosco_pdf_through_existing_text_extractor():
    from app.infrastructure.pdf.pdf_extractor import extract_native_pdf_text

    _assert_cosco(extract_financial_documents(extract_native_pdf_text(COSCO_PDF.read_bytes()).text))


def test_multi_page_invoice_is_not_split():
    text = (
        "--- PAGE 1 ---\nInvoice No. INV100200\nInvoice\nA 1 5.0000 USD 5.00 1.00000 0% 5.00\n"
        "--- PAGE 2 ---\nPAGE NO. 2\nB 1 5.0000 USD 5.00 1.00000 0% 5.00\nAMOUNT DUE USD 10.00\n"
    )
    docs = extract_financial_documents(text)
    assert len(docs) == 1 and docs[0]["source_pages"] == [1, 2] and docs[0]["payable_amount"] == "10.00"


@pytest.mark.skipif(
    not Path(ocr_extractor.pytesseract.pytesseract.tesseract_cmd).is_file(),
    reason="Tesseract is not available",
)
def test_saco_scanned_pdf_regression_keeps_three_invoice_boundaries_and_source_pages():
    from app.api.routers.invoices import INVOICE_REVIEW_OCR_DPI, _printed_amount_words_currency
    from app.infrastructure.pdf.pdf_extractor import extract_pdf_text_professionally

    extracted = extract_pdf_text_professionally(
        SACO_SCAN_PDF.read_bytes(),
        ocr_dpi=INVOICE_REVIEW_OCR_DPI,
    )
    documents = extract_financial_documents(extracted["text"])
    assert [document["document_reference"] for document in documents] == [
        "INV-2026-24983", "INV-2026-24022", "INV-2026-24020",
    ]
    assert [document["source_pages"] for document in documents] == [[1], [2], [3]]
    assert [document["vendor_vat_number"] for document in documents] == [
        "297923900", "297923900", "297923900",
    ]
    assert [(document["bill_of_lading"], document["container_number"]) for document in documents] == [
        ("GCHAM26070744", "TEMU5391541"),
        ("GCHAM26070744", "TEMU5391541"),
        ("GCHAM26070744", "TEMU5391541"),
    ]
    assert _printed_amount_words_currency(extracted["text"], documents[1]["source_pages"]) == "EUR"


def test_invoice_payload_posts_cost_lines_in_payable_currency():
    doc = _by_reference(extract_financial_documents(COSCO_TEXT))["F202656319"]
    payload = to_invoice_payload(doc)
    assert payload["currency"] == "USD" and payload["vendor_invoice_number"] == "F202656319"
    assert [(i["unit_price"], i["currency"], i["original_currency"]) for i in payload["line_items"]] == [
        (20.0, "USD", "USD"), (11.62, "USD", "EUR"), (5.81, "USD", "EUR")
    ]


# Test 4 / 5 - matching
@pytest.mark.parametrize("stored", ["COSCO 6508637890", "cosco - 6508637890", "COSCO:6508637890", "COSCO / 6508637890", " 6508637890 "])
def test_carrier_prefixed_reference_matches(stored):
    assert match_method("6508637890", stored) in ("exact", "normalized-exact", "normalized-reference-token")


@pytest.mark.parametrize("stored", ["COSCO 65086378901", "BL 65086378901", "8637890", "COSCO 508637890"])
def test_no_partial_or_trailing_digit_match(stored):
    assert match_method("6508637890", stored) is None
    assert match_method("8637890", "COSCO 6508637890") is None


def test_multi_token_reference_contains_token():
    assert match_method("COSU 6508637890", "COSCO COSU-6508637890 BL") == "contains-token"


def test_is_bl_matched_flag_no_longer_false_positive():
    assert references_match("6508637890", "COSCO 6508637890")
    assert not references_match("6508637890", "COSCO 65086378901")


def test_single_candidate_is_selected_with_method():
    rows = [
        {"mesco_operationid": "op-1", "mesco_code": "IMP-1", "mesco_masterblno": "COSCO 6508637890", "mesco_bltype": 886150001},
        {"mesco_operationid": "op-2", "mesco_code": "IMP-2", "mesco_masterblno": "COSCO 65086378901", "mesco_bltype": 886150001},
    ]
    result = match_operations(rows, "6508637890")
    assert result["status"] == "matched" and result["selected_operation_id"] == "op-1"
    assert result["candidates"][0]["match_method"] == "normalized-reference-token"
    assert result["candidates"][0]["matched_value"] == "COSCO 6508637890"


# Test 6 - ambiguous master/house
def test_master_and_house_sharing_reference_require_selection():
    rows = [
        {"mesco_operationid": "m-1", "mesco_code": "M-1", "mesco_masterblno": "6508637890", "mesco_bltype": 886150001},
        {"mesco_operationid": "h-1", "mesco_code": "COSCO 6508637890", "mesco_masterblno": "HBL-1", "mesco_bltype": 886150002, "_mesco_operation_value": "m-1"},
    ]
    result = match_operations(rows, "6508637890")
    assert result["status"] == "ambiguous" and result["selected_operation_id"] is None
    assert {c["bl_type"] for c in result["candidates"]} == {"master", "house"}


class _FakeClient:
    def __init__(self, rows):
        self.rows, self.urls = rows, []

    def get(self, url):
        self.urls.append(url)
        rows = self.rows

        class _Resp:
            status_code = 200

            def json(self):
                return {"value": rows}
        return _Resp()


def test_find_candidates_escapes_and_filters_contains_results():
    from app.application.operation_reference_match import find_operation_candidates

    client = _FakeClient([{"mesco_operationid": "op-9", "mesco_code": "X", "mesco_masterblno": "COSCO 65086378901"}])
    result = find_operation_candidates(client, "6508637890")
    assert "contains(mesco_masterblno,'6508637890')" in client.urls[0]
    assert result["status"] == "not_found"


# Test 10 / 11 - idempotent posting and unchanged non-posting behaviour
def test_idempotency_key_returns_first_posting(monkeypatch):
    from app.api.routers import invoices
    from app.api.schemas import InvoiceExtractResponse

    calls = []

    async def fake_once(**kwargs):
        calls.append(kwargs)
        await asyncio.sleep(0.01)
        return InvoiceExtractResponse(success=True, data={"n": len(calls)})

    monkeypatch.setattr(invoices, "_extract_invoice_once", fake_once)
    invoices._IDEMPOTENT_RESULTS.clear()

    async def run():
        common = dict(file=None, operation_id="op", current_bl=None, post_to_dataverse=True, reviewed_json="{}",
                      llm_provider=None, llm_model=None)
        return await asyncio.gather(
            invoices.extract_invoice(**common, idempotency_key="k1"),
            invoices.extract_invoice(**common, idempotency_key="k1"),
            invoices.extract_invoice(**common, idempotency_key="k2"),
        )

    first, second, other = asyncio.run(run())
    assert len(calls) == 2
    assert first is second and other is not first


def test_idempotency_key_does_not_cache_failed_cost_line_results(monkeypatch):
    from app.api.routers import invoices
    from app.api.schemas import InvoiceExtractResponse

    calls = []

    async def fake_once(**kwargs):
        calls.append(kwargs)
        return InvoiceExtractResponse(
            success=True,
            dataverse_results=[{"success": False, "error": "origin required"}],
        )

    monkeypatch.setattr(invoices, "_extract_invoice_once", fake_once)
    invoices._IDEMPOTENT_RESULTS.clear()
    common = dict(
        file=None,
        operation_id="op",
        current_bl=None,
        post_to_dataverse=True,
        reviewed_json="{}",
        llm_provider=None,
        llm_model=None,
        idempotency_key="failed-cost-line",
    )
    asyncio.run(invoices.extract_invoice(**common))
    asyncio.run(invoices.extract_invoice(**common))
    assert len(calls) == 2


def test_retry_posts_again_when_a_cached_cost_line_was_deleted(monkeypatch):
    from app.api.routers import invoices
    from app.api.schemas import InvoiceExtractResponse
    from app.infrastructure.dataverse.client_service import DataverseClientService

    first_id = "11111111-1111-1111-1111-111111111111"
    second_id = "22222222-2222-2222-2222-222222222222"
    in_dynamics = set()
    postings = []

    async def fake_once(**kwargs):
        postings.append(kwargs)
        in_dynamics.update({first_id, second_id})
        return InvoiceExtractResponse(
            success=True,
            dataverse_results=[
                {"type": "container", "success": True, "id": "not-a-cost-line"},
                {"success": True, "xollsp_quotecostlineid": first_id},
                {"success": True, "entity_url": f"https://org/api/data/v9.2/xollsp_quotecostlines({second_id})"},
            ],
        )

    class _Client:
        def get(self, url):
            rows = [{"xollsp_quotecostlineid": line_id} for line_id in in_dynamics if line_id in url]

            class _Resp:
                def json(self):
                    return {"value": rows}
            return _Resp()

    monkeypatch.setattr(invoices, "_extract_invoice_once", fake_once)
    monkeypatch.setattr(DataverseClientService, "get_instance", classmethod(lambda cls: _Client()))
    invoices._IDEMPOTENT_RESULTS.clear()
    common = dict(file=None, operation_id="op", current_bl=None, post_to_dataverse=True, reviewed_json="{}",
                  llm_provider=None, llm_model=None, idempotency_key="deleted-lines")

    first = asyncio.run(invoices.extract_invoice(**common))
    assert asyncio.run(invoices.extract_invoice(**common)) is first
    assert len(postings) == 1

    in_dynamics.discard(second_id)
    assert asyncio.run(invoices.extract_invoice(**common)) is not first
    assert len(postings) == 2


def test_without_key_each_call_runs(monkeypatch):
    from app.api.routers import invoices
    from app.api.schemas import InvoiceExtractResponse

    calls = []

    async def fake_once(**kwargs):
        calls.append(kwargs)
        return InvoiceExtractResponse(success=True)

    monkeypatch.setattr(invoices, "_extract_invoice_once", fake_once)
    common = dict(file=None, operation_id=None, current_bl=None, post_to_dataverse=False, reviewed_json=None,
                  llm_provider=None, llm_model=None, idempotency_key="k1")
    asyncio.run(invoices.extract_invoice(**common))
    asyncio.run(invoices.extract_invoice(**common))
    assert len(calls) == 2


def test_sea_freight_cost_line_inherits_route_from_selected_operation():
    from app.api.routers.invoices import _sea_freight_route_bindings

    services = [{"xollsp_servicedefinitionid": "sea", "xollsp_name": "Sea Freight"}]
    assert _sea_freight_route_bindings("sea", services, "origin-id", "destination-id") == {
        "xollsp_From@odata.bind": "/xollsp_addresses(origin-id)",
        "xollsp_To@odata.bind": "/xollsp_addresses(destination-id)",
    }
    assert _sea_freight_route_bindings("other", services, "origin-id", None) == {}


def test_reviewed_invoice_post_ocr_scopes_to_its_source_page(monkeypatch):
    import io
    import json

    from fastapi import UploadFile
    from app.api.routers import invoices
    from app.infrastructure.dataverse.client_service import DataverseClientService
    import fitz

    observed_page_counts = []
    original_extractor = invoices.extract_document_text_professionally

    def record_ocr_page_count(source_bytes, filename, **kwargs):
        with fitz.open(stream=source_bytes, filetype="pdf") as pdf:
            observed_page_counts.append(len(pdf))
        return original_extractor(source_bytes, filename, **kwargs)

    def unavailable_client(*_args, **_kwargs):
        raise RuntimeError("Dataverse unavailable in this test")

    monkeypatch.setattr(invoices, "extract_document_text_professionally", record_ocr_page_count)
    monkeypatch.setattr(DataverseClientService, "get_instance", unavailable_client)
    reviewed = {"vendor_invoice_number": "INV-TEST-1", "currency": "EUR", "line_items": [], "source_pages": [2]}
    response = asyncio.run(invoices._extract_invoice_once(
        file=UploadFile(file=io.BytesIO(SACO_SCAN_PDF.read_bytes()), filename=SACO_SCAN_PDF.name),
        operation_id=None, current_bl=None, post_to_dataverse=False,
        reviewed_json=json.dumps(reviewed), llm_provider=None, llm_model=None,
    ))
    assert response.success is True
    assert response.data["vendor_invoice_number"] == "INV-TEST-1"
    assert observed_page_counts == [1]


def test_carrier_prefix_glued_to_bl_matches_both_ways():
    from app.application.operation_reference_match import match_method, match_operations, references_match
    assert match_method("6508637890", "COSU6508637890") == "carrier-prefix-token"
    assert match_method("6508637890", "MEDU6508637890 / HBL1") == "carrier-prefix-token"
    assert match_method("COSU6508637890", "6508637890") == "carrier-prefix-token"
    assert references_match("COSU6508637890", "6508637890")
    rows = [{"mesco_operationid": "49d8", "mesco_code": "O-13063", "mesco_masterblno": "COSU6508637890", "mesco_bltype": 886150001}]
    result = match_operations(rows, "6508637890")
    assert result["status"] == "matched" and result["selected_operation_id"] == "49d8"
    assert result["candidates"][0]["match_method"] == "carrier-prefix-token"


def test_carrier_prefix_never_accepts_extra_or_partial_digits():
    from app.application.operation_reference_match import match_method
    assert match_method("6508637890", "COSU65086378901") is None
    assert match_method("6508637890", "COSU86508637890") is None
    assert match_method("6508637890", "COSU508637890") is None
    assert match_method("6508637890", "COSU6508637890X") is None
    assert match_method("6508637890", "1COSU6508637890") is None
    assert match_method("COSU65086378901", "6508637890") is None
    assert match_method("508637890", "COSU6508637890") is None


def test_search_term_uses_bare_number_for_prefixed_reference():
    from app.application.operation_reference_match import _search_term
    assert _search_term("COSU6508637890") == "6508637890"
    assert _search_term("6508637890") == "6508637890"


class _FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload, self.status_code = payload, status_code

    def json(self):
        return self._payload


class _FakeOperationClient:
    """Read-only fake: answers the contains search and single-operation reads."""

    def __init__(self, rows):
        self.rows, self.urls = rows, []

    def get(self, url):
        self.urls.append(url)
        if url.startswith("mesco_operations("):
            op_id = url.split("(", 1)[1].split(")", 1)[0]
            return _FakeResponse(next(r for r in self.rows if r["mesco_operationid"] == op_id))
        return _FakeResponse({"value": self.rows})

    def post(self, *a, **k):
        raise AssertionError("no writes")

    patch = delete = post


def _op(op_id, code, bl, bl_type):
    return {"mesco_operationid": op_id, "mesco_code": code, "mesco_masterblno": bl, "mesco_bltype": bl_type}


def test_container_reference_selects_the_matching_master_among_duplicate_bls():
    from app.application.operation_reference_match import find_operation_candidates

    class _Client:
        def get(self, url):
            if url.startswith("mesco_containers?"):
                return _FakeResponse({"value": [{"_mesco_masteroperation_value": "master-2"}]})
            return _FakeResponse({"value": [
                _op("master-1", "M-1", "GCHAM26070744", 886150001),
                _op("master-2", "M-2", "GCHAM26070744", 886150001),
            ]})

    match = find_operation_candidates(_Client(), "GCHAM26070744", container_number="TEMU5391541")
    assert match["selected_operation_id"] == "master-2"
    assert match["container_match_status"] == "matched"
    assert [candidate["container_match"] for candidate in match["candidates"]] == [False, True]


def test_multi_flow_master_fallback_matches_carrier_prefixed_master():
    from app.api.routers.invoices import _resolve_invoice_operation
    client = _FakeOperationClient([_op("49d8", "O-13063", "COSU6508637890", 886150001)])
    result = _resolve_invoice_operation(client, "6508637890", "master")
    assert result["row"]["mesco_code"] == "O-13063"
    assert result["match_method"] == "carrier-prefix-token"
    assert "contains(mesco_masterblno,'6508637890')" in client.urls[0]


def test_multi_flow_house_lookup_ignores_masters_and_never_auto_picks():
    from app.api.routers.invoices import _resolve_invoice_operation
    only_master = _FakeOperationClient([_op("m", "O-1", "COSU6508637890", 886150001)])
    assert _resolve_invoice_operation(only_master, "6508637890", "house")["row"] is None
    two = _FakeOperationClient([_op("h1", "O-2", "HB123456", 886150002), _op("h2", "O-3", "MEDU HB123456", 886150002)])
    result = _resolve_invoice_operation(two, "HB123456", "house")
    assert result["row"] is None
    assert len(result["candidates"]) == 2
    assert "matches 2 operations" in result["error"]


def test_multi_flow_rejects_extra_digits_and_escapes_quotes():
    from app.api.routers.invoices import _resolve_invoice_operation
    client = _FakeOperationClient([_op("x", "O-9", "COSU65086378901", 886150002)])
    assert _resolve_invoice_operation(client, "6508637890", "house")["row"] is None
    quoted = _FakeOperationClient([])
    _resolve_invoice_operation(quoted, "AB'123456", "house")
    assert "''" in quoted.urls[0] or "AB'123456" not in quoted.urls[0]


def test_saco_vendor_tax_number_comes_from_the_dated_registration_line():
    from app.application.financial_documents import _saco_identity

    lines = [
        "SACO SHIPPING EGYPT",
        "TEL: (03) 3991050 399105025",
        "Fax: (03) 3991051 3991051 5",
        "INV-2026-36863",
        "2 ball go Uglball 297923900: .wudll Jaruuill ad, 02-12-2026: 4,9 dyaiswngll",
    ]

    identity = _saco_identity({"lines": lines}, "\n".join(lines))

    assert identity["vendor_vat_number"] == "297923900"
    assert identity["invoice_date"] == "02-12-2026"


def test_cost_line_post_is_sent_again_after_a_transient_dataverse_error(monkeypatch):
    from app.api.routers import invoices

    class Response:
        def __init__(self, status_code):
            self.status_code = status_code

    class Client:
        def __init__(self, statuses):
            self.statuses = list(statuses)
            self.calls = 0

        def post(self, url, json=None):
            self.calls += 1
            return Response(self.statuses.pop(0))

    monkeypatch.setattr(invoices.time, "sleep", lambda _seconds: None)

    flaky = Client([404, 412, 201])
    assert invoices._post_cost_line(flaky, {"xollsp_name": "OCEAN FREIGHT"}).status_code == 201
    assert flaky.calls == 3

    rejected = Client([400])
    assert invoices._post_cost_line(rejected, {"xollsp_name": "OCEAN FREIGHT"}).status_code == 400
    assert rejected.calls == 1

    always_down = Client([503, 503, 503, 503])
    assert invoices._post_cost_line(always_down, {"xollsp_name": "OCEAN FREIGHT"}).status_code == 503
    assert always_down.calls == 4


def test_repeated_charge_descriptions_each_get_their_own_cost_line():
    from app.api.routers import invoices

    reviewed = invoices._with_charge_identities({
        "vendor_invoice_number": "msd2611801446",
        "line_items": [
            {"service_description": "OCEAN FREIGHT", "quantity": 1, "unit_price": 1394.90},
            {"service_description": "OCEAN FREIGHT", "quantity": 1, "unit_price": 866.45},
            {"service_description": "CFS", "quantity": 1, "unit_price": 250, "source_line_id": "KEEP#9"},
        ],
    })
    items = reviewed["line_items"]
    assert [item["source_line_id"] for item in items] == ["MSD2611801446#1", "MSD2611801446#2", "KEEP#9"]

    saved = []

    class Client:
        def get(self, url):
            class Rows:
                def json(self_inner):
                    return {"value": [dict(row) for row in saved if row["xollsp_name"] == "OCEAN FREIGHT"]}
            return Rows()

    for item in items[:2]:
        existing = invoices._find_existing_invoice_cost_line(Client(), "op", True, "MSD2611801446", item)
        assert existing is None
        saved.append({
            "xollsp_quotecostlineid": item["source_line_id"],
            "xollsp_name": "OCEAN FREIGHT",
            "xollsp_quantity": 1.0,
            "xollsp_unitamount": item["unit_price"],
            "xollsp_comments": invoices._invoice_cost_values(item)["comments"],
        })
    assert len(saved) == 2


def test_repeated_charges_are_added_into_one_line():
    from app.application.financial_documents import merge_repeated_charges

    def charge(description, amount, quantity="1"):
        return {"description": description, "quantity": quantity, "original_amount": amount, "original_currency": "USD",
                "exchange_rate": None, "tax_rate": None, "payable_currency_amount": None, "tax_amount": None}

    document = {
        "warnings": [],
        "charges": [
            charge("OCEAN FREIGHT", "1394.90", "13.0"), charge("OCEAN FREIGHT", "866.45", "8.075"),
            charge("OCEAN FREIGHT", "751.10", "7.0"), charge("OCEAN FREIGHT", "107.30", "1.0"),
            charge("WAREHOUSE FEE", "690.00"), charge("REFUND", "1081.00"), charge("LSS", "115.00"),
            charge("PSS", "184.00"), charge("CFS", "250.00"),
        ],
    }
    merge_repeated_charges(document)

    assert [c["description"] for c in document["charges"]] == ["OCEAN FREIGHT", "WAREHOUSE FEE", "REFUND", "LSS", "PSS", "CFS"]
    assert document["charges"][0]["original_amount"] == "3119.75"
    assert sum(float(c["original_amount"]) for c in document["charges"]) == 5439.75
    assert "4 OCEAN FREIGHT lines" in document["warnings"][0]

    untouched = {"warnings": [], "charges": [charge("CFS", "1.00"), charge("PSS", "2.00")]}
    merge_repeated_charges(untouched)
    assert len(untouched["charges"]) == 2 and untouched["warnings"] == []


def test_payable_currency_falls_back_to_the_single_charge_currency():
    from app.application.financial_documents import fill_missing_payable_currency

    document = {"payable_currency": None, "charges": [{"original_currency": "USD"}, {"original_currency": "usd"}]}
    fill_missing_payable_currency(document)
    assert document["payable_currency"] == "USD"

    mixed = {"payable_currency": None, "charges": [{"original_currency": "USD"}, {"original_currency": "EUR"}]}
    fill_missing_payable_currency(mixed)
    assert not mixed["payable_currency"]

    printed = {"payable_currency": "EUR", "charges": [{"original_currency": "USD"}]}
    fill_missing_payable_currency(printed)
    assert printed["payable_currency"] == "EUR"


def test_cfs_pss_and_refund_map_to_their_dynamics_services():
    from app.application.invoice_dataverse_mapper import canonical_service_label

    assert canonical_service_label("CFS") == "CFS - Container Freight Station"
    assert canonical_service_label("PSS") == "PSS- Peak Season Surcharge"
    assert canonical_service_label("REFUND") == "Refund / Kick Back"


class _RouteResponse:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self._body = body

    def json(self):
        return self._body


class _RouteClient:
    def __init__(self, operations):
        self.operations = operations
        self.requests = []

    def get(self, url):
        self.requests.append(url)
        key = url.split("(")[1].split(")")[0]
        row = self.operations.get(key)
        return _RouteResponse(200, row) if row else _RouteResponse(404, {})


def test_operation_destination_comes_from_the_master_when_the_house_has_none():
    from app.api.routers.invoices import _operation_route_ends

    client = _RouteClient({"master": {"_mesco_origin_value": "shenzhen", "_mesco_destination_value": "alex"}})
    house = {"_mesco_origin_value": "shenzhen", "_mesco_destination_value": None, "_mesco_operation_value": "master"}
    assert _operation_route_ends(client, house) == ("shenzhen", "alex")

    complete = {"_mesco_origin_value": "a", "_mesco_destination_value": "b", "_mesco_operation_value": "master"}
    client.requests.clear()
    assert _operation_route_ends(client, complete) == ("a", "b")
    assert client.requests == []

    orphan = {"_mesco_origin_value": "a", "_mesco_destination_value": None}
    assert _operation_route_ends(client, orphan) == ("a", None)


def test_sea_freight_without_a_destination_is_refused_with_the_operation_named():
    import pytest
    from app.api.routers.invoices import _sea_freight_route_bindings

    services = [{"xollsp_servicedefinitionid": "s1", "xollsp_name": "Sea Freight"}, {"xollsp_servicedefinitionid": "s2", "xollsp_name": "THC"}]
    bindings = _sea_freight_route_bindings("s1", services, "o", "d", "operation O-1")
    assert bindings == {"xollsp_From@odata.bind": "/xollsp_addresses(o)", "xollsp_To@odata.bind": "/xollsp_addresses(d)"}
    assert _sea_freight_route_bindings("s2", services, None, None, "operation O-1") == {}
    with pytest.raises(ValueError, match=r"Destination on operation O-1"):
        _sea_freight_route_bindings("s1", services, "o", None, "operation O-1")


def test_saco_container_and_bl_come_from_the_arrival_date_line_not_the_booking_number():
    from app.application.financial_documents import _saco_shipment_references

    lines = [
        "SACO SHIPPING EGYPT",
        "00CU9062909 : dsp e_sy 05-12-2026 Jpg Avli GLSEALX2611011 : 4_saJguJl 5,",
        "EALX2611011 : jou! e_) Sales: jooll E95",
    ]
    assert _saco_shipment_references(lines) == ("OOCU9062909", "GLSEALX2611011")

    lines = ["CSNU8291582 : 4___igloJl a_4, 05-12-2026 :Jp�ogll ayli PSLSHAALE02244 : dodoul @5,"]
    assert _saco_shipment_references(lines) == ("CSNU8291582", "PSLSHAALE02244")

    assert _saco_shipment_references(["no printed references here"]) == (None, None)


def test_saco_references_survive_garbled_punctuation_and_never_use_the_container_as_bl():
    from app.application.financial_documents import _saco_bill_of_lading, _saco_shipment_references

    assert _saco_shipment_references(["CSNU8291582 ; dolaJl 05-12-2026 Ayli PSLSHAALE02244 dodoul"]) == ("CSNU8291582", "PSLSHAALE02244")
    assert _saco_shipment_references(["IM26110472 : dl>yJl 08-12-2026 297923900"]) == (None, None)

    # The container misread with a B for the 8 must not be taken as the B/L.
    assert _saco_bill_of_lading("CSNUB291582 and CSNU8291582", "CSNU8291582") is None
    assert _saco_bill_of_lading("CSNUB291582 GLSEALX2611011", "CSNU8291582") == "GLSEALX2611011"


def test_a_container_read_twice_is_replaced_by_the_ai_bill_of_lading_or_left_empty():
    from app.api.routers.invoices import _replace_container_read_as_bill_of_lading

    document = {"container_number": "CSNU8291582", "bill_of_lading": "CSNUB291582", "warnings": []}
    _replace_container_read_as_bill_of_lading(document, {"bill_of_lading": "PSLSHAALE02244"})
    assert document["bill_of_lading"] == "PSLSHAALE02244" and document["warnings"] == []

    document = {"container_number": "CSNU8291582", "bill_of_lading": "CSNUB291582", "warnings": []}
    _replace_container_read_as_bill_of_lading(document, {"bill_of_lading": "CSNUB291582"})
    assert document["bill_of_lading"] is None and len(document["warnings"]) == 1

    untouched = {"container_number": "CSNU8291582", "bill_of_lading": "PSLSHAALE02244", "warnings": []}
    _replace_container_read_as_bill_of_lading(untouched, {"bill_of_lading": "OTHER123456"})
    assert untouched["bill_of_lading"] == "PSLSHAALE02244"


_HYBRID_TEXT = """[NATIVE PDF TEXT]
--- PAGE 2 ---
[VISUAL WORD ORDER]
INV-2026-38042 : ر قم ة بمطال
1غيف رت  ف يمصارEGP
1920.00
[BLOCK ORDER]
INV-2026-38042 block order copy
--- PAGE 1 ---
[OCR FULL PAGE BEST]
INV-2026-38034 ocr page one
--- PAGE 2 ---
[OCR FULL PAGE BEST]
INV-2026-38042 ocr page two with misread totals
--- PAGE 3 ---
[OCR FULL PAGE BEST]
INV-2026-38040 ocr page three
"""


def test_a_page_read_as_native_text_and_again_by_ocr_is_one_page_in_page_order():
    from app.application.financial_documents import split_documents, split_pages

    pages = split_pages(_HYBRID_TEXT)
    assert [number for number, _ in pages] == [1, 2, 3]
    assert "1920.00" in dict(pages)[2] and "misread totals" not in dict(pages)[2]
    assert [(d["reference"], d["pages"]) for d in split_documents(_HYBRID_TEXT)] == [
        ("INV-2026-38034", [1]), ("INV-2026-38042", [2]), ("INV-2026-38040", [3]),
    ]


def _consistent_document(description: str) -> dict:
    return {
        "source_pages": [2], "warnings": [], "vendor_vat_number": "297923900", "payable_currency": "EGP",
        "subtotal": "1920.00", "tax_amount": "0.00", "payable_amount": "1920.00",
        "charges": [{"description": description, "original_amount": "1920.00", "payable_currency_amount": "1920.00"}],
    }


def test_text_layer_invoice_with_arabic_labels_gets_its_labels_read_from_the_page_image_only(monkeypatch):
    from app.api.routers import invoices

    relabelled, ai_reads = [], []
    monkeypatch.setattr(invoices, "_pdf_page_subset", lambda file_bytes, pages: b"page")
    monkeypatch.setattr(invoices, "_enrich_arabic_charge_labels", lambda document, page_bytes, rotated: relabelled.append(document["source_pages"]))
    monkeypatch.setattr(invoices, "_enrich_single_financial_document", lambda *args: ai_reads.append(args[0]) or True)

    arabic = _consistent_document("غيف رت يمصار")
    latin = _consistent_document("Ocean Freight")
    assert invoices._financial_document_needs_ai(arabic) is False

    method = invoices._enrich_financial_documents([arabic, latin], b"pdf", "thc.pdf", extraction_method="hybrid_native_ocr")

    assert relabelled == [[2]]
    assert ai_reads == []
    assert method == "deterministic+ai"
    assert arabic["warnings"] == []


def test_unreadable_arabic_labels_leave_a_warning_and_never_fail_the_review(monkeypatch):
    from app.api.routers import invoices

    monkeypatch.setattr(invoices, "_pdf_page_subset", lambda file_bytes, pages: b"page")

    def failing(*args):
        raise RuntimeError("model unavailable")

    monkeypatch.setattr(invoices, "_enrich_arabic_charge_labels", failing)
    document = _consistent_document("غيف رت يمصار")

    method = invoices._enrich_financial_documents([document], b"pdf", "thc.pdf", extraction_method="hybrid_native_ocr")

    assert method == "deterministic"
    assert len(document["warnings"]) == 1

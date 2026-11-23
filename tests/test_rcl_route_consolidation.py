"""RCL Sales is the single canonical API. Legacy routes still work, but are hidden from OpenAPI.

Route registration and OpenAPI visibility are checked against app.openapi(). HTTP behaviour is checked
separately, through the test client, so a hidden route is still proven to answer.
"""

import inspect

import pytest
from fastapi.testclient import TestClient

from app.api.routers import rcl_invoices, rcl_sales
from app.core.config import settings
from app.infrastructure.pdf.parsers import pdf_rcl_import_invoice
from app.main import app
from paths import PROJECT_ROOT
from rcl_pdf_builder import build_far137_pdf, make_charge
from test_rcl_sales_real_invoices import GOLDEN, REAL

client = TestClient(app, headers={"Authorization": "Ticket a0000000-0000-4000-8000-000000000001"})
CANONICAL_EXTRACT = "/api/rcl-sales/extract"
CANONICAL_SUBMIT = "/api/rcl-sales/submit"
LEGACY_PARSE = "/extract/invoice/rcl-import/parse"
LEGACY_SUBMIT = "/extract/invoice/rcl-import/submit"
RCL_PATHS = {CANONICAL_EXTRACT, CANONICAL_SUBMIT, LEGACY_PARSE, LEGACY_SUBMIT}

# Operations that are not RCL. They must stay registered and visible, unchanged.
UNRELATED_PATHS = {
    "/extract/invoice", "/extract/invoice/documents", "/extract/invoice/documents/jobs",
    "/extract/invoice/documents/jobs/{job_id}", "/extract/invoice/multi", "/extract/invoice/excel",
    "/extract/invoice/vendors", "/extract/invoice/storage", "/extract/invoice/saco",
    "/extract/invoice/globelink", "/health",
}


def _schema() -> dict:
    return app.openapi()


def _real(name: str) -> bytes:
    return (REAL / name).read_bytes()


def _post(path: str, name: str, data: bytes, headers=None, form=None):
    return client.post(path, files={"file": (name, data, "application/pdf")}, headers=headers or {}, data=form or {})


# 1. Route registration -----------------------------------------------------------------


def test_the_canonical_and_the_legacy_routes_are_registered_with_no_method_path_conflicts():
    registered = [(m, r.path) for r in app.routes for m in getattr(r, "methods", set())]
    for path in (CANONICAL_EXTRACT, CANONICAL_SUBMIT, LEGACY_PARSE, LEGACY_SUBMIT):
        assert ("POST", path) in registered, path
    assert len(registered) == len(set(registered)), "a route is registered twice"


def test_unrelated_invoice_routes_remain_registered():
    registered = {r.path for r in app.routes}
    assert UNRELATED_PATHS <= registered


# 2. OpenAPI visibility ------------------------------------------------------------------


def test_openapi_shows_exactly_the_two_canonical_rcl_sales_operations():
    paths = _schema()["paths"]
    sales_visible = {p for p in paths if p.startswith("/api/rcl-sales")}
    assert sales_visible == {CANONICAL_EXTRACT, CANONICAL_SUBMIT}
    assert list(paths[CANONICAL_EXTRACT]) == ["post"]
    assert list(paths[CANONICAL_SUBMIT]) == ["post"]


def test_rcl_costs_is_its_own_swagger_section_with_one_operation():
    paths = _schema()["paths"]
    costs_visible = {p for p in paths if p.startswith("/api/rcl-costs")}
    assert costs_visible == {"/api/rcl-costs/extract"}
    assert paths["/api/rcl-costs/extract"]["post"]["tags"] == ["RCL Costs"]
    # No other RCL route is visible: the legacy aliases stay hidden.
    other_rcl = {p for p in paths if "rcl" in p.lower()} - {p for p in paths if p.startswith("/api/rcl-sales")} - costs_visible
    assert other_rcl == set()


def test_the_canonical_operations_carry_the_required_names_and_descriptions():
    paths = _schema()["paths"]
    extract = paths[CANONICAL_EXTRACT]["post"]
    submit = paths[CANONICAL_SUBMIT]["post"]
    assert extract["summary"] == "Extract RCL Sales Invoice"
    assert extract["description"] == "Extract an RCL FAR137 invoice and generate all Sales Line Candidates without financial writes."
    assert submit["summary"] == "Submit RCL Sales Invoice"
    assert submit["description"] == "Validate and forward an eligible RCL invoice using the existing backend contract."
    assert extract["tags"] == submit["tags"] == ["RCL Sales"]


def test_the_legacy_operations_are_hidden_from_openapi_but_still_answer_over_http():
    paths = _schema()["paths"]
    assert LEGACY_PARSE not in paths
    assert LEGACY_SUBMIT not in paths
    # Hidden does not mean removed: the legacy paths still answer.
    assert _post(LEGACY_PARSE, "x.txt", b"text").status_code == 400
    assert client.post(LEGACY_SUBMIT, files={"file": ("x.pdf", b"%PDF-1.4", "application/pdf")}, headers={"Authorization": ""}).status_code == 401


def test_the_unrelated_operations_are_still_visible_in_openapi():
    paths = set(_schema()["paths"])
    assert UNRELATED_PATHS <= paths


def test_openapi_operation_ids_are_unique():
    ids = [op["operationId"] for methods in _schema()["paths"].values() for op in methods.values()]
    assert len(ids) == len(set(ids))


# 3. One parser, one implementation ----------------------------------------------------


def test_both_parse_paths_use_the_one_shared_far137_parser():
    assert rcl_invoices.parse_rcl_import_invoice_pdf is pdf_rcl_import_invoice.parse_rcl_import_invoice_pdf
    assert rcl_sales.parse_rcl_import_invoice_pdf is pdf_rcl_import_invoice.parse_rcl_import_invoice_pdf


def test_there_is_exactly_one_parser_definition_in_the_application():
    sources = list((PROJECT_ROOT / "app").rglob("*.py"))
    definitions = [p for p in sources if "def parse_rcl_import_invoice_pdf(" in p.read_text(encoding="utf-8")]
    assert len(definitions) == 1


def test_the_legacy_submit_is_the_canonical_workflow_not_a_second_copy():
    # The alias calls the canonical implementation directly, so the gates cannot drift apart.
    assert inspect.getsource(rcl_sales.submit_rcl_import_legacy).count("_submit(") == 1
    assert inspect.getsource(rcl_sales.submit_rcl_sales).count("_submit(") == 1


# 4. Equivalent business data between the legacy parse and the canonical extraction ----


@pytest.mark.parametrize("golden", GOLDEN, ids=lambda g: g.file)
def test_legacy_parse_and_canonical_extract_produce_the_same_business_data(golden):
    legacy = _post(LEGACY_PARSE, golden.file, _real(golden.file)).json()["data"]
    canonical = _post(CANONICAL_EXTRACT, golden.file, _real(golden.file)).json()["data"]
    assert legacy["invoice"]["number"] == canonical["invoice"]["number"] == golden.invoice
    assert legacy["shipment"]["blNumber"] == canonical["shipment"]["blNumber"] == golden.bl
    assert legacy["customer"]["name"] == canonical["customer"]["name"] == golden.customer
    legacy_rows = [(c["chargeCode"], c["currency"], c["unitRate"], c["amountBeforeTax"], c["vatAmount"],
                    c["amountAfterTax"], c["invoiceAmountEGP"]) for c in legacy["charges"]]
    canonical_rows = [(c["chargeCode"], c["currency"], c["unitPrice"], c["netAmount"], c["vatAmount"],
                       c["grossAmount"], c["invoiceAmountEGP"]) for c in canonical["salesLineCandidates"]]
    assert legacy_rows == canonical_rows
    assert legacy["totals"]["totalPayable"] == canonical["totals"]["totalPayable"] == golden.payable


def test_the_legacy_response_keeps_its_exchange_rate_field_and_the_canonical_one_never_does():
    # The one documented difference: the legacy contract predates the exchange-rate exclusion.
    legacy = _post(LEGACY_PARSE, GOLDEN[3].file, _real(GOLDEN[3].file)).json()["data"]
    canonical = _post(CANONICAL_EXTRACT, GOLDEN[3].file, _real(GOLDEN[3].file)).json()
    assert "exchangeRate" in legacy["charges"][0]
    assert "exchangeRate" not in str(canonical)


# 5. Financial validation and submission gates are the same for both submit routes -----


@pytest.mark.parametrize("golden", GOLDEN, ids=lambda g: g.file)
def test_both_submit_routes_give_the_same_decision_for_every_real_invoice(monkeypatch, golden):
    monkeypatch.setattr(settings, "rcl_backend_base_url", "https://backend.example")
    sent = []

    def refuse(url, **kwargs):
        sent.append(url)
        raise AssertionError("no outbound call is allowed while a known backend gap applies")

    monkeypatch.setattr(rcl_invoices.requests, "post", refuse)
    headers = {"Authorization": "Ticket a0000000-0000-4000-8000-000000000001"}
    canonical = _post(CANONICAL_SUBMIT, golden.file, _real(golden.file), headers=headers)
    legacy = _post(LEGACY_SUBMIT, golden.file, _real(golden.file), headers=headers)
    assert canonical.status_code == legacy.status_code == 422
    assert canonical.json()["error"]["code"] == legacy.json()["error"]["code"]
    assert sent == []


def test_a_legacy_submit_of_a_mismatch_is_refused_by_the_financial_gate(monkeypatch):
    monkeypatch.setattr(settings, "rcl_backend_base_url", "https://backend.example")
    monkeypatch.setattr(rcl_invoices.requests, "post", lambda url, **kwargs: pytest.fail("must not be called"))
    data = build_far137_pdf(
        [make_charge(1, "30490", "LIFT OFF CHARGE", size_type="20 GP")], totals={"total_vat": "99.00"}
    )
    response = _post(LEGACY_SUBMIT, "x.pdf", data, headers={"Authorization": "Ticket a0000000-0000-4000-8000-000000000001"})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "FINANCIAL_RECONCILIATION_FAILED"


def test_the_legacy_submit_no_longer_forwards_the_exchange_rate_or_uses_the_exchange_based_gate(monkeypatch):
    # Recorded so the change is visible: an invoice reconciled only on the old exchange-based rule is no longer forwarded.
    monkeypatch.setattr(settings, "rcl_backend_base_url", "https://backend.example")
    monkeypatch.setattr(rcl_sales, "backend_gaps", lambda extraction: [])
    sent = []

    class _Ok:
        status_code = 201
        text = "{}"

        def json(self):
            return {"stagingStatus": "STAGED"}

    def record(url, **kwargs):
        sent.append(kwargs["json"])
        return _Ok()

    monkeypatch.setattr(rcl_invoices.requests, "post", record)
    pdf = build_far137_pdf([make_charge(1, "30490", "LIFT OFF CHARGE", size_type="20 GP", rate="250.00")],
                           totals={"total_vat": "35.00", "total_amount": "285.00", "total_payable": "285.00"})
    response = _post(LEGACY_SUBMIT, "x.pdf", pdf, headers={"Authorization": "Ticket a0000000-0000-4000-8000-000000000001"})
    assert response.status_code == 201
    assert len(sent) == 1
    assert "exchangeRate" not in str(sent[0])
    assert set(sent[0]) == {"payload", "fileSha256"}


# 6. Canonical extraction options -------------------------------------------------------


def test_extract_without_review_refuses_a_document_that_is_read_but_does_not_validate():
    bad = build_far137_pdf([make_charge(1, "30490", "LIFT OFF CHARGE", size_type="20 GP", vat_amount="2O.80")])
    response = _post(CANONICAL_EXTRACT, "bad.pdf", bad)
    assert response.status_code == 422
    assert "data" not in response.json()


def test_extract_with_review_returns_the_document_for_review_only_with_nothing_ready_for_creation():
    bad = build_far137_pdf([make_charge(1, "30490", "LIFT OFF CHARGE", size_type="20 GP", vat_amount="2O.80")])
    response = _post(CANONICAL_EXTRACT, "bad.pdf", bad, form={"review": "true"})
    assert response.status_code == 200
    body = response.json()
    assert body["success"] is False and body["reviewMode"] is True
    assert body["error"]["code"] == "VALIDATION_FAILED_REVIEW_ONLY"
    assert body["data"]["readyForSalesLines"] is False
    assert body["data"]["reviewOnly"] is True
    assert all(c["validated"] is False for c in body["data"]["salesLineCandidates"])


def test_review_mode_does_not_rescue_an_unreadable_file():
    response = _post(CANONICAL_EXTRACT, "bad.pdf", b"%PDF-1.4 broken", form={"review": "true"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_PDF"


def test_an_unsupported_pdf_is_refused_with_the_canonical_code():
    response = _post(CANONICAL_EXTRACT, "cosco.pdf", (PROJECT_ROOT / "tests" / "test_fixtures" / "cosco_6508637890.pdf").read_bytes())
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "UNSUPPORTED_TEMPLATE"


# 7. The eight invoices through the canonical route -------------------------------------


def test_the_eight_original_invoices_give_eight_invoices_and_ten_sales_line_candidates():
    counts = {}
    for golden in GOLDEN:
        data = _post(CANONICAL_EXTRACT, golden.file, _real(golden.file)).json()["data"]
        counts[data["invoice"]["number"]] = len(data["salesLineCandidates"])
    assert counts == {
        "ISOKP2026000694": 1, "ISOKA2026006838": 1, "ISOKA2026006839": 1, "ISOKA2026006151": 1,
        "ISOKA2026006150": 2, "ISOKP2026000687": 2, "ISOKA2026006149": 1, "ISOKA2026006148": 1,
    }
    assert len(counts) == 8 and sum(counts.values()) == 10


def test_the_canonical_candidates_for_the_eight_invoices_keep_their_printed_values():
    for golden in GOLDEN:
        data = _post(CANONICAL_EXTRACT, golden.file, _real(golden.file)).json()["data"]
        for candidate, line in zip(data["salesLineCandidates"], golden.lines):
            assert (candidate["rowNumber"], candidate["chargeCode"], candidate["currency"],
                    candidate["unitPrice"], candidate["netAmount"], candidate["grossAmount"],
                    candidate["invoiceAmountEGP"]) == (line.row, line.code, line.currency, line.rate,
                                                       line.net, line.gross, line.egp)


"""Multi-PDF extraction on POST /api/rcl-sales/extract: parity, isolation, ordering, limits and admission.

Extraction must never call the backend. Every test that sends files asserts that no outbound request was made.
"""

from concurrent.futures import ThreadPoolExecutor

import pytest
import requests
from fastapi.testclient import TestClient

from app.application import rcl_admission
from app.application.rcl_admission import Admission, user_key
from app.core.config import settings
from app.main import app
from test_rcl_sales_real_invoices import GOLDEN, REAL

client = TestClient(app, headers={"Authorization": "Ticket a0000000-0000-4000-8000-000000000001"})
EXTRACT = "/api/rcl-sales/extract"
REAL_NAMES = [golden.file for golden in GOLDEN]


def _real(name: str) -> bytes:
    return (REAL / name).read_bytes()


def _part(name: str, data: bytes) -> tuple:
    return ("file", (name, data, "application/pdf"))


def _post(parts: list, headers: dict | None = None):
    return client.post(EXTRACT, files=parts, headers=headers or {})


@pytest.fixture
def no_outbound(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("RCL extraction must not call the backend")

    monkeypatch.setattr(requests, "post", refuse)


@pytest.fixture
def batch_of_real_invoices(no_outbound):
    return [_part(name, _real(name)) for name in REAL_NAMES]


def test_one_file_keeps_the_single_invoice_response(no_outbound):
    response = _post([_part(REAL_NAMES[0], _real(REAL_NAMES[0]))])
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"success", "data"}
    assert body["success"] is True
    assert "mode" not in body and "results" not in body


def test_the_batch_of_all_golden_invoices_matches_the_single_responses(batch_of_real_invoices):
    batch = _post(batch_of_real_invoices)
    assert batch.status_code == 200, batch.text
    body = batch.json()
    assert body["mode"] == "batch"
    assert body["success"] is True
    assert body["summary"] == {
        "filesReceived": 8,
        "filesSucceeded": 8,
        "filesFailed": 0,
        "invoicesExtracted": 8,
        "salesLineCandidates": sum(len(g.lines) for g in GOLDEN),
    }
    assert [item["index"] for item in body["results"]] == list(range(8))
    assert [item["filename"] for item in body["results"]] == REAL_NAMES
    for item, name in zip(body["results"], REAL_NAMES):
        single = _post([_part(name, _real(name))]).json()
        assert item["success"] is True
        assert item["status"] == 200
        assert item["error"] is None
        assert item["data"] == single["data"], name


def test_a_duplicate_pdf_in_one_batch_is_extracted_twice_with_the_same_identity(no_outbound):
    name = REAL_NAMES[0]
    data = _real(name)
    body = _post([_part(name, data), _part(name, data)]).json()
    first, second = body["results"]
    assert first["success"] and second["success"]
    assert first["data"]["source"]["fileSha256"] == second["data"]["source"]["fileSha256"]
    assert first["data"]["invoice"]["number"] == second["data"]["invoice"]["number"]


def test_different_invoices_sharing_one_bl_keep_their_own_numbers(no_outbound):
    shared = [name for name in REAL_NAMES if name.startswith("import_SHACB26002949")][:2]
    body = _post([_part(name, _real(name)) for name in shared]).json()
    numbers = [item["data"]["invoice"]["number"] for item in body["results"]]
    assert len(set(numbers)) == 2
    assert {item["data"]["shipment"]["blNumber"] for item in body["results"]} == {"SHACB26002949"}


def test_a_bad_file_does_not_stop_the_others(no_outbound):
    good = REAL_NAMES[0]
    body = _post(
        [
            _part(good, _real(good)),
            _part("notes.pdf", b"this is not a pdf"),
            _part(good, _real(good)),
        ]
    ).json()
    assert [item["success"] for item in body["results"]] == [True, False, True]
    assert body["results"][1]["error"]["code"] == "INVALID_PDF"
    assert body["results"][2]["data"]["invoice"]["number"] == body["results"][0]["data"]["invoice"]["number"]
    assert body["summary"]["filesSucceeded"] == 2
    assert body["summary"]["filesFailed"] == 1
    assert body["success"] is False


def test_empty_wrong_extension_and_malformed_files_are_isolated(no_outbound):
    good = REAL_NAMES[0]
    body = _post(
        [
            _part(good, _real(good)),
            _part("empty.pdf", b""),
            _part("data.txt", _real(good)),
            _part("broken.pdf", b"%PDF-1.4 truncated garbage"),
        ]
    ).json()
    results = body["results"]
    assert results[0]["success"] is True
    assert results[1]["error"]["code"] == "INVALID_PDF"
    assert results[2]["error"]["code"] == "INVALID_PDF"
    assert results[3]["success"] is False
    assert results[3]["error"]["code"]


def test_order_is_kept_under_concurrent_batches(no_outbound):
    names = REAL_NAMES[:4]

    def send(index: int):
        ordered = names[index:] + names[:index]
        parts = [_part(name, _real(name)) for name in ordered]
        response = _post(parts, headers={"Authorization": f"Ticket a0000000-0000-4000-8000-{index:012x}"})
        return ordered, response

    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(send, range(4)))
    for ordered, response in outcomes:
        assert response.status_code == 200, response.text
        assert [item["filename"] for item in response.json()["results"]] == ordered


def test_too_many_files_is_refused_for_the_whole_request(monkeypatch, no_outbound):
    monkeypatch.setattr(settings, "rcl_batch_max_files", 2)
    name = REAL_NAMES[0]
    response = _post([_part(name, _real(name))] * 3)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "TOO_MANY_FILES"


def test_a_batch_over_the_total_byte_limit_is_refused_for_the_whole_request(monkeypatch, no_outbound):
    name = REAL_NAMES[0]
    data = _real(name)
    monkeypatch.setattr(settings, "rcl_batch_max_total_bytes", len(data) + 1)
    response = _post([_part(name, data), _part(name, data)])
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "BATCH_TOO_LARGE"


def test_a_slow_document_times_out_on_its_own_result(monkeypatch, no_outbound):
    # A zero timeout is already past when the parse starts, so the outcome does not depend on the clock.
    monkeypatch.setattr(settings, "rcl_document_timeout_seconds", 0.0)
    name = REAL_NAMES[0]
    body = _post([_part(name, _real(name)), _part(name, _real(name))]).json()
    assert [item["status"] for item in body["results"]] == [504, 504]
    assert {item["error"]["code"] for item in body["results"]} == {"DOCUMENT_TIMEOUT"}


def test_a_caller_over_its_own_limit_gets_429_with_retry_after(monkeypatch, no_outbound):
    admission = Admission(max_requests=8, max_user_requests=1, max_documents=64, retry_after_seconds=7)
    monkeypatch.setattr(rcl_admission, "ADMISSION", admission)
    name = REAL_NAMES[0]
    held = admission.begin(user_key("aaaaaaaa-0000-4000-8000-00000000000a"))
    try:
        refused = _post([_part(name, _real(name))], headers={"Authorization": "Ticket a0000000-0000-4000-8000-00000000000a"})
        other = _post([_part(name, _real(name))], headers={"Authorization": "Ticket a0000000-0000-4000-8000-00000000000b"})
    finally:
        held.close()
    assert refused.status_code == 429
    assert refused.json()["error"]["code"] == "USER_CONCURRENCY_LIMIT"
    assert refused.headers["Retry-After"] == "7"
    assert other.status_code == 200


def test_the_service_at_its_global_limit_gets_503_with_retry_after(monkeypatch, no_outbound):
    admission = Admission(max_requests=1, max_user_requests=5, max_documents=64, retry_after_seconds=3)
    monkeypatch.setattr(rcl_admission, "ADMISSION", admission)
    name = REAL_NAMES[0]
    held = admission.begin(user_key("bbbbbbbb-0000-4000-8000-00000000000b"))
    try:
        busy = _post([_part(name, _real(name))], headers={"Authorization": "Ticket a0000000-0000-4000-8000-00000000000a"})
    finally:
        held.close()
    assert busy.status_code == 503
    assert busy.json()["error"]["code"] == "SERVICE_BUSY"
    assert busy.headers["Retry-After"] == "3"


def test_a_batch_larger_than_the_pending_document_budget_is_refused(monkeypatch, no_outbound):
    admission = Admission(max_requests=8, max_user_requests=8, max_documents=2, retry_after_seconds=5)
    monkeypatch.setattr(rcl_admission, "ADMISSION", admission)
    name = REAL_NAMES[0]
    response = _post([_part(name, _real(name))] * 3)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "SERVICE_BUSY"


def test_admission_is_released_after_success_and_after_a_refused_batch(monkeypatch, no_outbound):
    admission = Admission(max_requests=8, max_user_requests=2, max_documents=64, retry_after_seconds=5)
    monkeypatch.setattr(rcl_admission, "ADMISSION", admission)
    monkeypatch.setattr(settings, "rcl_batch_max_total_bytes", 10)
    name = REAL_NAMES[0]
    assert _post([_part(name, _real(name))]).status_code == 413
    assert _post([_part(name, _real(name))]).status_code == 413
    assert admission.snapshot() == {"activeRequests": 0, "activeDocuments": 0, "activeCallers": 0}


def test_the_extract_field_is_a_list_of_files_in_the_openapi_schema():
    spec = app.openapi()
    body_ref = spec["paths"][EXTRACT]["post"]["requestBody"]["content"]["multipart/form-data"]["schema"]["$ref"]
    properties = spec["components"]["schemas"][body_ref.rsplit("/", 1)[-1]]["properties"]
    assert properties["file"]["type"] == "array"

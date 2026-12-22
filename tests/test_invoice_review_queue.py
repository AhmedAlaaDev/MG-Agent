import asyncio
import threading
import time

import pytest
from fastapi import HTTPException

from app.api.routers import invoices
from app.api.schemas import FinancialDocumentsResponse


class _Upload:
    filename = "synthetic.csv"

    async def read(self) -> bytes:
        return b"synthetic"


def _documents(_raw_text):
    return [
        {"bill_of_lading": "BL1", "container_number": None, "source_pages": [1], "warnings": []},
        {"bill_of_lading": " bl1 ", "container_number": None, "source_pages": [2], "warnings": []},
        {"bill_of_lading": "BL2", "container_number": None, "source_pages": [3], "warnings": []},
    ]


@pytest.fixture
def review_stubs(monkeypatch):
    calls = {"read_peak": 0, "read_running": 0, "matched": []}
    lock = threading.Lock()

    def fake_text_layer(*_args, **_kwargs):
        with lock:
            calls["read_running"] += 1
            calls["read_peak"] = max(calls["read_peak"], calls["read_running"])
        time.sleep(0.1)
        with lock:
            calls["read_running"] -= 1
        return {"text": "synthetic", "method": "native", "page_count": 3}

    def fake_match(_client, reference, container_number=None):
        calls["matched"].append(reference)
        return {"status": "matched", "extracted_reference": reference}

    monkeypatch.setattr(invoices, "extract_document_text_layer", fake_text_layer)
    monkeypatch.setattr(invoices, "extract_financial_documents", _documents)
    monkeypatch.setattr(invoices.DataverseClientService, "get_instance", staticmethod(lambda: object()))
    monkeypatch.setattr(invoices, "fetch_single_invoice_reference_data", lambda _client: ({}, []))
    monkeypatch.setattr(invoices, "find_operation_candidates", fake_match)
    monkeypatch.setattr(invoices, "to_invoice_payload", lambda _document: {})
    monkeypatch.setattr(invoices, "build_single_invoice_lookup_plan", lambda *_args: {})
    return calls


def test_text_reading_runs_one_per_cpu_while_reviews_proceed_together(review_stubs):
    async def scenario():
        return await asyncio.gather(*(invoices.extract_invoice_documents(_Upload()) for _ in range(5)))

    results = asyncio.run(scenario())

    assert all(result.success for result in results)
    assert review_stubs["read_peak"] == invoices._REVIEW_CPU_POOL._max_workers


def test_each_unique_reference_is_searched_once(review_stubs):
    result = asyncio.run(invoices.extract_invoice_documents(_Upload()))

    assert sorted(review_stubs["matched"]) == ["BL1", "BL2"]
    assert [document["operation_match"]["status"] for document in result.documents] == ["matched"] * 3


def test_reviews_beyond_the_active_limit_are_refused(monkeypatch):
    async def scenario():
        release = asyncio.Event()

        async def fake_extract(_upload):
            await release.wait()
            return FinancialDocumentsResponse(success=True)

        monkeypatch.setattr(invoices, "extract_invoice_documents", fake_extract)
        monkeypatch.setattr(invoices, "_FINANCIAL_REVIEW_JOBS", {})

        for _ in range(invoices._FINANCIAL_REVIEW_ACTIVE_LIMIT):
            await invoices.start_financial_review_job(_Upload())
        with pytest.raises(HTTPException) as busy:
            await invoices.start_financial_review_job(_Upload())
        assert busy.value.status_code == 503

        release.set()
        await asyncio.gather(*invoices._FINANCIAL_REVIEW_TASKS)
        assert {job["status"] for job in invoices._FINANCIAL_REVIEW_JOBS.values()} == {"completed"}

    asyncio.run(scenario())


def test_queued_reviews_run_one_at_a_time_and_all_complete(monkeypatch):
    """Several uploads at once must not run together: overlapping reviews overran the 1 GB container."""
    async def scenario():
        running = {"now": 0, "peak": 0}
        release = asyncio.Event()

        async def fake_extract(_upload):
            running["now"] += 1
            running["peak"] = max(running["peak"], running["now"])
            await release.wait()
            running["now"] -= 1
            return FinancialDocumentsResponse(success=True)

        monkeypatch.setattr(invoices, "extract_invoice_documents", fake_extract)
        monkeypatch.setattr(invoices, "_FINANCIAL_REVIEW_JOBS", {})
        monkeypatch.setattr(invoices.settings, "invoice_review_concurrency", 1)

        started = [await invoices.start_financial_review_job(_Upload()) for _ in range(3)]
        await asyncio.sleep(0.05)
        jobs = invoices._FINANCIAL_REVIEW_JOBS
        assert running["now"] == 1
        assert sorted(jobs[s.job_id]["stage"] for s in started) == ["queued", "queued", "queued"]

        release.set()
        await asyncio.gather(*invoices._FINANCIAL_REVIEW_TASKS)
        assert running["peak"] == 1
        assert {jobs[s.job_id]["status"] for s in started} == {"completed"}

    asyncio.run(scenario())

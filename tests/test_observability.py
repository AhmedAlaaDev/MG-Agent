import asyncio

import pytest
from fastapi.testclient import TestClient

from app.api.routers import invoices
from app.api.schemas import FinancialDocumentsResponse
from app.core.config import settings
from app.infrastructure.observability.event_log import EVENTS
from app.main import app

KEY = "synthetic-observability-key"


class _Upload:
    filename = "secret-supplier-name.pdf"

    async def read(self) -> bytes:
        return b"x" * 4096


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(settings, "observability_api_key", KEY)
    monkeypatch.setattr(invoices, "_FINANCIAL_REVIEW_JOBS", {})
    EVENTS.clear()
    return TestClient(app, headers={"X-API-Key": KEY})


def _run_two_jobs(monkeypatch):
    async def scenario():
        release = asyncio.Event()

        async def fake_extract(_upload):
            invoices._mark_review_stage(invoices._REVIEW_JOB.get(), "ai", pages=3)
            invoices.logger.warning("synthetic warning inside a job")
            await release.wait()
            return FinancialDocumentsResponse(success=False, error="synthetic failure")

        monkeypatch.setattr(invoices, "extract_invoice_documents", fake_extract)
        await invoices.start_financial_review_job(_Upload())
        await invoices.start_financial_review_job(_Upload())
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(*invoices._FINANCIAL_REVIEW_TASKS)

    asyncio.run(scenario())


def test_data_routes_are_closed_without_a_configured_key(monkeypatch):
    monkeypatch.setattr(settings, "observability_api_key", "")

    assert TestClient(app).get("/observability/status").status_code == 503
    assert TestClient(app).get("/observability/events").status_code == 503


def test_data_routes_refuse_a_wrong_key(client):
    assert client.get("/observability/status", headers={"X-API-Key": "wrong"}).status_code == 401
    assert client.delete("/observability/events", headers={"X-API-Key": "wrong"}).status_code == 401


def test_status_reports_review_stages_without_file_names(client, monkeypatch):
    _run_two_jobs(monkeypatch)

    response = client.get("/observability/status")

    assert response.status_code == 200
    jobs = response.json()["invoiceReview"]["jobs"]
    assert [(job["status"], job["stage"], job["pages"], job["uploadKb"], job["success"], job["error"]) for job in jobs] == [
        ("completed", "done", 3, 4, False, "synthetic failure"),
    ] * 2
    assert [stage["stage"] for stage in jobs[0]["stages"]] == ["queued", "ai", "done"]
    assert all(len(job["id"]) == 8 for job in jobs)
    assert "secret-supplier-name" not in response.text


def test_job_events_are_tagged_and_filterable(client, monkeypatch):
    _run_two_jobs(monkeypatch)
    job_id = client.get("/observability/status").json()["invoiceReview"]["jobs"][0]["id"]

    events = client.get("/observability/events", params={"jobId": job_id, "sortDirection": "asc"}).json()

    assert [event["eventType"] for event in events["data"]] == [
        "invoice_review.job.started",
        "invoice_review.job.stage",
        "log.record",
        "invoice_review.job.stage",
        "invoice_review.job.failed",
    ]
    assert events["data"][-1]["error"] == {"message": "synthetic failure"}
    assert events["summary"] == {"total": 5, "info": 3, "warn": 1, "error": 1}
    assert "secret-supplier-name" not in str(events)


def test_requests_are_recorded_with_a_request_id_and_events_can_be_cleared(client):
    response = client.get("/business-rules?token=should-not-be-logged", headers={"X-Request-Id": "req-123"})

    assert response.headers["x-request-id"] == "req-123"
    events = client.get("/observability/events", params={"eventType": "http.request.completed"}).json()["data"]
    assert [(e["message"], e["status"], e["requestId"]) for e in events] == [("GET /business-rules", "200", "req-123")]
    assert "should-not-be-logged" not in str(events)

    assert client.delete("/observability/events").json() == {"removed": 1}
    assert client.get("/observability/events").json()["pagination"]["total"] == 0


def test_dashboard_page_is_served_without_a_key():
    response = TestClient(app).get("/observability")

    assert response.status_code == 200
    assert "Extractor Observability" in response.text

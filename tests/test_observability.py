import asyncio

from fastapi.testclient import TestClient

from app.api.routers import invoices
from app.api.schemas import FinancialDocumentsResponse
from app.main import app


class _Upload:
    filename = "secret-supplier-name.pdf"

    async def read(self) -> bytes:
        return b"x" * 4096


def test_status_reports_review_stages_without_file_names(monkeypatch):
    monkeypatch.setattr(invoices, "_FINANCIAL_REVIEW_JOBS", {})

    async def start_two_jobs():
        release = asyncio.Event()

        async def fake_extract(_upload):
            invoices._mark_review_stage(invoices._REVIEW_JOB.get(), "ai", pages=3)
            await release.wait()
            return FinancialDocumentsResponse(success=False, error="synthetic")

        monkeypatch.setattr(invoices, "extract_invoice_documents", fake_extract)
        await invoices.start_financial_review_job(_Upload())
        await invoices.start_financial_review_job(_Upload())
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(*invoices._FINANCIAL_REVIEW_TASKS)

    asyncio.run(start_two_jobs())

    response = TestClient(app).get("/observability/status")

    assert response.status_code == 200
    body = response.json()
    jobs = body["invoiceReview"]["jobs"]
    assert [(job["status"], job["stage"], job["pages"], job["uploadKb"], job["success"]) for job in jobs] == [
        ("completed", "done", 3, 4, False),
        ("completed", "done", 3, 4, False),
    ]
    assert "secret-supplier-name" not in response.text
    assert body["rcl"]["admission"]["activeRequests"] == 0
    assert set(body["process"]) >= {"uptimeSeconds", "memoryRssMb", "cpusInUse"}


def test_dashboard_page_is_served():
    response = TestClient(app).get("/observability")

    assert response.status_code == 200
    assert "Extractor Live Status" in response.text

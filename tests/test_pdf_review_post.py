"""Review-page posting: each CRM master is posted independently, with the B/L type applied.

The Dataverse uploader is replaced with a fake, so no request reaches Dynamics.
"""

from fastapi.testclient import TestClient

import app.api.routers.extract as extract_router
from main import app


def test_post_dynamics_posts_each_master_and_reports_partial_failure(monkeypatch) -> None:
    sent = []

    def fake_upload(master, retry_config=None, deduplicate=True):
        sent.append(master)
        if master.get("mesco_masterblno") == "FAILME":
            raise RuntimeError("simulated Dataverse error")
        return {"master_id": "00000000-0000-0000-0000-000000000001", "houses": [], "containers": [], "cargo": []}

    monkeypatch.setattr(extract_router, "upload_crm_json", fake_upload)
    client = TestClient(app)

    response = client.post(
        "/test/pdf/post-dynamics",
        json={"crm_masters": [{"mesco_masterblno": "MEDMRPALY12907"}, {"mesco_masterblno": "FAILME"}]},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["success"] is False
    assert [item["success"] for item in body["results"]] == [True, False]
    assert body["results"][1]["error"] == "simulated Dataverse error"
    assert len(sent) == 2
    assert sent[0]["mesco_bltype"] == 886150001  # master B/L type applied before upload


def test_post_dynamics_rejects_empty_payload() -> None:
    response = TestClient(app).post("/test/pdf/post-dynamics", json={"crm_masters": []})
    assert response.status_code == 400

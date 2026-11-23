"""Upload guard and admission: size before buffering, verified caller, ticket lifetime, concurrency invariants."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.api.rcl_upload_guard import EXTRACT_PATH, RclUploadGuard
from app.application import rcl_admission
from app.application.rcl_admission import Admission, AdmissionRejected, user_key
from app.core.config import settings

ZERO = {"activeRequests": 0, "activeDocuments": 0, "activeCallers": 0}
USER_A = "aaaaaaaa-0000-4000-8000-00000000000a"
USER_B = "bbbbbbbb-0000-4000-8000-00000000000b"
BEARER = ("authorization", "Ticket a0000000-0000-4000-8000-000000000001")


class Recorder:
    """Feeds body chunks like uvicorn does, and counts how often the app asked for more."""

    def __init__(self, chunks):
        self._chunks = list(chunks)
        self.calls = 0

    async def receive(self):
        self.calls += 1
        if not self._chunks:
            return {"type": "http.request", "body": b"", "more_body": False}
        body = self._chunks.pop(0)
        return {"type": "http.request", "body": body, "more_body": bool(self._chunks)}


async def reading_app(scope, receive, send):
    while True:
        message = await receive()
        if not message.get("more_body"):
            break
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


def scope_for(headers=None, path=EXTRACT_PATH, method="POST"):
    if headers is None:
        headers = [BEARER]
    return {
        "type": "http",
        "method": method,
        "path": path,
        "headers": [(name.encode(), value.encode()) for name, value in headers],
        "client": ("203.0.113.7", 1234),
        "query_string": b"",
    }


def run(app, scope, recorder):
    sent = []

    async def send(message):
        sent.append(message)

    asyncio.run(RclUploadGuard(app)(scope, recorder.receive, send))
    return sent


def body_of(sent):
    return json.loads(sent[-1]["body"])


@pytest.fixture
def fresh_admission(monkeypatch):
    admission = Admission(max_requests=8, max_user_requests=2, max_documents=64, retry_after_seconds=4)
    monkeypatch.setattr(rcl_admission, "ADMISSION", admission)
    return admission


@pytest.fixture
def small_limit(monkeypatch):
    monkeypatch.setattr(settings, "rcl_batch_max_total_bytes", 1000)
    monkeypatch.setattr(settings, "rcl_request_overhead_bytes", 0)


def test_a_declared_length_over_the_limit_is_refused_before_any_body_is_read(fresh_admission, small_limit):
    reached = []

    async def app(scope, receive, send):
        reached.append(True)

    recorder = Recorder([b"x"])
    sent = run(app, scope_for([("content-length", "5000"), BEARER]), recorder)
    assert sent[0]["status"] == 413
    assert body_of(sent)["error"]["code"] == "FILE_TOO_LARGE"
    assert recorder.calls == 0
    assert reached == []
    assert fresh_admission.snapshot() == ZERO


def test_a_body_without_a_length_is_refused_at_the_first_byte_past_the_limit(fresh_admission, small_limit):
    recorder = Recorder([b"a" * 600, b"b" * 600, b"c" * 600])
    sent = run(reading_app, scope_for(), recorder)
    assert sent[0]["status"] == 413
    assert body_of(sent)["error"]["code"] == "FILE_TOO_LARGE"
    assert recorder.calls == 2  # the third chunk was never requested
    assert fresh_admission.snapshot() == ZERO


def test_an_application_that_swallows_the_overflow_and_answers_itself_gets_exactly_one_413(fresh_admission, small_limit):
    """The application catches the guard's error and sends its own 400. The guard must drop that response and
    send one 413: never two response starts, never the application's status."""

    async def swallowing_app(scope, receive, send):
        try:
            while True:
                message = await receive()
                if not message.get("more_body"):
                    break
        except Exception:
            await send({"type": "http.response.start", "status": 400, "headers": []})
            await send({"type": "http.response.body", "body": b"parse error"})

    sent = run(swallowing_app, scope_for(), Recorder([b"a" * 600, b"b" * 600]))
    starts = [m for m in sent if m["type"] == "http.response.start"]
    bodies = [m for m in sent if m["type"] == "http.response.body"]
    assert len(starts) == 1
    assert len(bodies) == 1
    assert starts[0]["status"] == 413
    assert body_of(sent)["error"]["code"] == "FILE_TOO_LARGE"
    assert fresh_admission.snapshot() == ZERO


def test_a_request_under_the_limit_passes_through_and_its_ticket_is_released(fresh_admission, small_limit):
    sent = run(reading_app, scope_for(), Recorder([b"a" * 100]))
    assert sent[0]["status"] == 200
    assert fresh_admission.snapshot() == ZERO


def test_a_verified_user_over_its_limit_is_refused_before_the_body_is_read(monkeypatch):
    admission = Admission(max_requests=8, max_user_requests=1, max_documents=64, retry_after_seconds=7)
    monkeypatch.setattr(rcl_admission, "ADMISSION", admission)
    held = admission.begin(user_key(USER_A))
    try:
        reached = []

        async def app(scope, receive, send):
            reached.append(True)

        recorder = Recorder([b"x"])
        sent = run(app, scope_for([("authorization", "Ticket a0000000-0000-4000-8000-00000000000a")]), recorder)
        assert sent[0]["status"] == 429
        assert body_of(sent)["error"]["code"] == "USER_CONCURRENCY_LIMIT"
        assert dict(sent[0]["headers"])[b"retry-after"] == b"7"
        assert recorder.calls == 0
        assert reached == []
    finally:
        held.close()


def test_the_process_over_its_global_limit_is_refused_before_the_body_is_read(monkeypatch):
    admission = Admission(max_requests=1, max_user_requests=5, max_documents=64, retry_after_seconds=3)
    monkeypatch.setattr(rcl_admission, "ADMISSION", admission)
    held = admission.begin(user_key(USER_B))
    try:
        recorder = Recorder([b"x"])
        sent = run(reading_app, scope_for([("authorization", "Ticket a0000000-0000-4000-8000-00000000000a")]), recorder)
        assert sent[0]["status"] == 503
        assert body_of(sent)["error"]["code"] == "SERVICE_BUSY"
        assert recorder.calls == 0
    finally:
        held.close()


def test_through_the_real_app_an_oversized_declared_upload_is_refused_with_413(fresh_admission, small_limit):
    from fastapi.testclient import TestClient

    from app.main import app

    response = TestClient(app).post(
        EXTRACT_PATH,
        content=b"x" * 5000,
        headers={"content-type": "application/octet-stream", "authorization": "Ticket a0000000-0000-4000-8000-000000000001"},
    )
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "FILE_TOO_LARGE"
    assert fresh_admission.snapshot() == ZERO


def test_a_browser_can_read_the_guard_refusal_because_cors_wraps_it(fresh_admission, small_limit):
    from fastapi.testclient import TestClient

    from app.main import app

    response = TestClient(app).post(
        EXTRACT_PATH,
        content=b"x" * 5000,
        headers={
            "content-type": "application/octet-stream",
            "origin": "https://mgc.crm4.dynamics.com",
            "authorization": "Ticket a0000000-0000-4000-8000-000000000001",
        },
    )
    assert response.status_code == 413
    assert response.headers.get("access-control-allow-origin") == "https://mgc.crm4.dynamics.com"


def test_through_the_real_app_a_chunked_upload_over_the_limit_is_refused_mid_read(fresh_admission, small_limit):
    from fastapi.testclient import TestClient

    from app.main import app

    boundary = "rclboundary"

    def chunks():
        # A valid multipart upload whose file part is streamed with no Content-Length. FastAPI reads it,
        # and the limit is reached in the middle of that read.
        yield (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"big.pdf\"\r\n"
            "Content-Type: application/pdf\r\n\r\n"
        ).encode()
        for _ in range(3):
            yield b"%PDF-" + b"a" * 595
        yield f"\r\n--{boundary}--\r\n".encode()

    response = TestClient(app).post(
        EXTRACT_PATH,
        content=chunks(),
        headers={
            "content-type": f"multipart/form-data; boundary={boundary}",
            "authorization": "Ticket a0000000-0000-4000-8000-000000000001",
        },
    )
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "FILE_TOO_LARGE"
    assert fresh_admission.snapshot() == ZERO


def test_paths_outside_the_rcl_routes_are_not_touched(fresh_admission, small_limit):
    recorder = Recorder([b"a" * 5000])
    sent = run(reading_app, scope_for(headers=[], path="/extract/pdf"), recorder)
    assert sent[0]["status"] == 200  # no size guard and no caller check on other paths
    assert fresh_admission.snapshot() == ZERO


def test_the_admission_key_is_the_verified_user_not_the_token():
    assert user_key(USER_A) == "user:" + USER_A
    assert user_key(USER_A.upper()) == user_key(USER_A)  # case does not split one user into two buckets


def test_a_ticket_releases_once_and_refuses_documents_after_close():
    admission = Admission(max_requests=2, max_user_requests=2, max_documents=5, retry_after_seconds=1)
    ticket = admission.begin("user:x")
    ticket.reserve_documents(3)
    ticket.close()
    ticket.close()
    assert admission.snapshot() == ZERO
    with pytest.raises(RuntimeError):
        ticket.reserve_documents(1)


def test_a_document_budget_is_enforced_per_reservation():
    admission = Admission(max_requests=8, max_user_requests=8, max_documents=5, retry_after_seconds=1)
    first = admission.begin("user:a")
    second = admission.begin("user:b")
    first.reserve_documents(4)
    with pytest.raises(AdmissionRejected) as refused:
        second.reserve_documents(2)
    assert refused.value.status_code == 503
    first.close()
    second.reserve_documents(2)  # the budget is free again
    second.close()
    assert admission.snapshot() == ZERO


def test_concurrent_callers_never_exceed_the_limits_and_all_counters_return_to_zero():
    admission = Admission(max_requests=8, max_user_requests=2, max_documents=20, retry_after_seconds=1)
    violations = []

    def caller(index: int) -> int:
        admitted = 0
        for _ in range(200):
            try:
                ticket = admission.begin(f"user:{index % 5}")
            except AdmissionRejected:
                continue
            try:
                ticket.reserve_documents(3)
            except AdmissionRejected:
                ticket.close()
                continue
            snapshot = admission.snapshot()
            if snapshot["activeRequests"] > 8 or snapshot["activeDocuments"] > 20:
                violations.append(snapshot)
            admitted += 1
            ticket.close()
        return admitted

    with ThreadPoolExecutor(max_workers=32) as pool:
        admitted = sum(pool.map(caller, range(32)))
    assert admitted > 0
    assert violations == []
    assert admission.snapshot() == ZERO

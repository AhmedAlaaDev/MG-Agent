"""Operational event log for the observability dashboard.

The same event shape as the D365FO middleware's operational logs (eventId, timestamp, level, message, context,
eventType, requestId, jobId, status, durationMs, error, metadata), kept in memory for this process only. The newest
MAX_EVENTS are kept; a restart or deployment starts an empty log. Events never carry request or response bodies.
"""

from __future__ import annotations

import logging
import threading
import traceback
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterator, Optional
from uuid import uuid4

MAX_EVENTS = 5000
LEVELS = ("info", "warn", "error")

_request_id: ContextVar[Optional[str]] = ContextVar("observability_request_id", default=None)
_job_id: ContextVar[Optional[str]] = ContextVar("observability_job_id", default=None)


@dataclass
class OperationalEvent:
    level: str
    message: str
    context: str
    eventType: str
    eventId: str = field(default_factory=lambda: uuid4().hex)
    timestamp: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    requestId: Optional[str] = None
    jobId: Optional[str] = None
    status: Optional[str] = None
    durationMs: Optional[int] = None
    error: Optional[dict[str, str]] = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class EventQuery:
    page: int = 1
    limit: int = 50
    level: Optional[str] = None
    search: Optional[str] = None
    event_type: Optional[str] = None
    status: Optional[str] = None
    route: Optional[str] = None
    job_id: Optional[str] = None
    request_id: Optional[str] = None
    since: Optional[str] = None
    until: Optional[str] = None
    ascending: bool = False


class EventLog:
    def __init__(self, max_events: int = MAX_EVENTS) -> None:
        self._events: deque[OperationalEvent] = deque(maxlen=max_events)
        self._lock = threading.Lock()

    def emit(self, level: str, message: str, *, context: str, event_type: str, **fields: Any) -> None:
        event = OperationalEvent(
            level=level,
            message=message,
            context=context,
            eventType=event_type,
            requestId=fields.pop("requestId", None) or _request_id.get(),
            jobId=fields.pop("jobId", None) or _job_id.get(),
            **fields,
        )
        with self._lock:
            self._events.append(event)

    def query(self, query: EventQuery) -> dict[str, Any]:
        with self._lock:
            events = list(self._events)
        matching = [event for event in events if _matches(event, query)]
        if not query.ascending:
            matching.reverse()
        start = (query.page - 1) * query.limit
        total = len(matching)
        return {
            "data": [asdict(event) for event in matching[start:start + query.limit]],
            "pagination": {
                "page": query.page,
                "limit": query.limit,
                "total": total,
                "totalPages": max(1, -(-total // query.limit)),
                "hasNextPage": start + query.limit < total,
                "hasPreviousPage": query.page > 1,
            },
            "summary": {"total": total, **{level: sum(e.level == level for e in matching) for level in LEVELS}},
        }

    def clear(self) -> int:
        with self._lock:
            removed = len(self._events)
            self._events.clear()
        return removed


def _matches(event: OperationalEvent, query: EventQuery) -> bool:
    path = str(event.metadata.get("path") or "")
    if query.level and event.level != query.level:
        return False
    if query.event_type and event.eventType != query.event_type:
        return False
    if query.status and (event.status or "") != query.status:
        return False
    if query.route and query.route.lower() not in path.lower():
        return False
    if query.job_id and not (event.jobId or "").startswith(query.job_id):
        return False
    if query.request_id and (event.requestId or "") != query.request_id:
        return False
    if query.since and event.timestamp < query.since:
        return False
    if query.until and event.timestamp > query.until:
        return False
    if query.search:
        term = query.search.lower()
        haystack = " ".join((event.message, event.context, event.eventType, path, (event.error or {}).get("message", "")))
        if term not in haystack.lower():
            return False
    return True


EVENTS = EventLog()


@contextmanager
def request_scope(request_id: str) -> Iterator[None]:
    token = _request_id.set(request_id)
    try:
        yield
    finally:
        _request_id.reset(token)


def bind_job(job_id: str) -> None:
    """Tag the events of the current task with a job id. Tasks copy their context, so this stays in the task."""
    _job_id.set(job_id)


class EventLogHandler(logging.Handler):
    """Copies log records into the event log, tagged with the current request and job."""

    _LEVELS = {logging.WARNING: "warn", logging.ERROR: "error", logging.CRITICAL: "error"}

    def emit(self, record: logging.LogRecord) -> None:
        try:
            error = None
            if record.exc_info and record.exc_info[1] is not None:
                exc = record.exc_info[1]
                error = {
                    "name": type(exc).__name__,
                    "message": str(exc),
                    "stack": "".join(traceback.format_exception(*record.exc_info))[-4000:],
                }
            EVENTS.emit(
                self._LEVELS.get(record.levelno, "info"),
                record.getMessage(),
                context=record.name,
                event_type="log.record",
                error=error,
            )
        except Exception:
            self.handleError(record)


_handler_lock = threading.Lock()
_handler_installed = False


def install_log_capture() -> None:
    """Capture app warnings and errors, and the uvicorn.error progress lines (invoice review steps)."""
    global _handler_installed
    with _handler_lock:
        if _handler_installed:
            return
        warnings_handler = EventLogHandler(level=logging.WARNING)
        # uvicorn.error has its own handler below; skip it here in case it propagates.
        warnings_handler.addFilter(lambda record: not record.name.startswith("uvicorn"))
        logging.getLogger().addHandler(warnings_handler)
        logging.getLogger("uvicorn.error").addHandler(EventLogHandler(level=logging.INFO))
        _handler_installed = True

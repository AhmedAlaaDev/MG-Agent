"""The Dataverse lookups behind the Ticket check: a missing record is None, and an outage or refusal is unavailable.

The client raises for a 4xx answer, so the lookup must read the status from that error. A 404 must not look like an
outage, because that would turn an unknown Ticket into 503 AUTH_UNAVAILABLE.
"""

import pytest
import requests

from app.infrastructure.dataverse import mg_ticket_store as store


class _Client:
    def __init__(self, error: Exception) -> None:
        self.error = error

    def get(self, path, timeout):
        raise self.error


def _http_error(status: int) -> requests.HTTPError:
    response = requests.Response()
    response.status_code = status
    return requests.HTTPError(f"{status} error", response=response)


def test_a_missing_ticket_is_none_so_the_caller_answers_invalid_ticket(monkeypatch):
    monkeypatch.setattr(store, "_client", lambda: _Client(_http_error(404)))
    assert store.fetch_ticket("00000000-0000-4000-8000-000000000000") is None


def test_a_refused_lookup_is_unavailable_and_fails_closed(monkeypatch):
    monkeypatch.setattr(store, "_client", lambda: _Client(_http_error(403)))
    with pytest.raises(store.TicketStoreUnavailable):
        store.fetch_ticket("00000000-0000-4000-8000-000000000000")


def test_a_network_failure_is_unavailable(monkeypatch):
    monkeypatch.setattr(store, "_client", lambda: _Client(requests.ConnectionError("no route")))
    with pytest.raises(store.TicketStoreUnavailable):
        store.fetch_ticket("00000000-0000-4000-8000-000000000000")

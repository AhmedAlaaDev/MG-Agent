"""Reporting consignee through upload_crm_json: the team default and the reviewer's choice on a House B/L."""

import pytest

import app.infrastructure.dataverse.uploader as uploader
from app.infrastructure.dataverse.uploader_team import (
    ALEXANDRIA_TEAM,
    ALTERNATIVE_EURO,
    ALTERNATIVE_MESCO,
    LOAD_LCL,
    PORT_SAID_TEAM,
)

HOUSE_ID = "house-1"
HOUSE_BL_TYPE = 886150002
REPORTING_FIELDS = ("mesco_hideconsignee", "mesco_alternativeconsignee")


def _upload_house(monkeypatch, *, team, reused=False, **choice):
    """Upload one House B/L; returns the reporting fields sent with the record and those patched after it."""
    sent, patched = {}, {}

    class DummyClient:
        base_url = "https://example.crm4.dynamics.com/api/data/v9.2"

    def fake_upsert(_client, fields, **_kwargs):
        sent.update({k: v for k, v in fields.items() if k in REPORTING_FIELDS or k.startswith("_")})
        return HOUSE_ID, reused

    def fake_update(_client, _entity, _record_id, patch):
        patched.update({k: v for k, v in patch.items() if k in REPORTING_FIELDS})

    monkeypatch.setattr(uploader.DataverseClientService, "get_instance", staticmethod(lambda _retry: DummyClient()))
    monkeypatch.setattr(uploader, "_preprocess_payload", lambda fields, _entity, _client: dict(fields))
    monkeypatch.setattr(uploader, "_upsert_operation", fake_upsert)
    monkeypatch.setattr(uploader, "_update_entity", fake_update)
    monkeypatch.setattr(uploader, "_find_existing_operation", lambda *a, **k: None)
    monkeypatch.setattr(uploader, "_find_master_by_shipment_evidence", lambda *a, **k: None)
    monkeypatch.setattr(uploader, "_get_operation_parent", lambda _c, _op: None)
    monkeypatch.setattr(uploader, "uploader_team_names", lambda _client, _user: [team])

    record = {
        "mesco_masterblno": "HBL1",
        "mesco_bltype": HOUSE_BL_TYPE,
        "mesco_loadtype": LOAD_LCL,
        "mesco_hideconsignee": False,  # what the extractor reads on every record
        **choice,
    }
    uploader.upload_crm_json({"data": record})
    return sent, patched


def test_a_new_house_is_hidden_for_alexandria(monkeypatch):
    sent, patched = _upload_house(monkeypatch, team=ALEXANDRIA_TEAM)

    assert sent == {}
    assert patched["mesco_hideconsignee"] is True
    assert patched["mesco_alternativeconsignee"] in (ALTERNATIVE_MESCO, ALTERNATIVE_EURO)


def test_a_new_house_is_not_hidden_for_port_said(monkeypatch):
    assert _upload_house(monkeypatch, team=PORT_SAID_TEAM) == ({}, {})


@pytest.mark.parametrize(
    "team, choice",
    [
        (ALEXANDRIA_TEAM, {"mesco_hideconsignee": False}),
        (PORT_SAID_TEAM, {"mesco_hideconsignee": True, "mesco_alternativeconsignee": ALTERNATIVE_EURO}),
    ],
)
def test_the_reviewers_choice_wins_over_the_team_default(monkeypatch, team, choice):
    sent, patched = _upload_house(monkeypatch, team=team, _reporting_reviewed=True, **choice)

    assert sent == choice
    assert patched == {}


def test_re_uploading_a_house_keeps_its_reporting_fields(monkeypatch):
    assert _upload_house(monkeypatch, team=ALEXANDRIA_TEAM, reused=True) == ({}, {})

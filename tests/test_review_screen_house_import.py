"""The BL Extractor review screen's two calls: reading a file writes nothing, and a House B/L import creates only the House."""

import pytest
from fastapi.testclient import TestClient

import app.api.routers.extract as extract_router
import app.infrastructure.dataverse.uploader as uploader
from app.infrastructure.dataverse.uploader_team import (
    ALEXANDRIA_TEAM,
    ALTERNATIVE_EURO,
    ALTERNATIVE_MESCO,
    LOAD_LCL,
    PORT_SAID_TEAM,
)
from app.main import app

MASTER_BL_TYPE = 886150001
HOUSE_BL_TYPE = 886150002
HOUSES = "mesco_Operation_mesco_Operation_mesco_Operation"
CONTAINERS = "mesco_Container_MasterOperation_mesco_Operation"
PARENT_BIND = "mesco_Operation@odata.bind"
EXISTING_MASTERS = {"MBL-1": "master-1", "MBL-2": "master-2"}


@pytest.fixture
def dataverse(monkeypatch):
    """Records the operations an upload would create or update, in order."""
    operations = []

    class DummyClient:
        base_url = "https://example.crm4.dynamics.com/api/data/v9.2"

    def fake_upsert(_client, fields, **kwargs):
        operations.append({"fields": dict(fields), **kwargs})
        return f"operation-{len(operations)}", False

    monkeypatch.setattr(uploader.DataverseClientService, "get_instance", staticmethod(lambda _retry: DummyClient()))
    monkeypatch.setattr(uploader, "_preprocess_payload", lambda fields, _entity, _client: dict(fields))
    monkeypatch.setattr(uploader, "_upsert_operation", fake_upsert)
    monkeypatch.setattr(uploader, "_update_entity", lambda *a, **k: True)
    monkeypatch.setattr(uploader, "_create_entity", lambda *a, **k: "child-1")
    monkeypatch.setattr(uploader, "_find_existing_container", lambda *a, **k: None)
    monkeypatch.setattr(uploader, "_link_container_to_house", lambda *a, **k: None)
    monkeypatch.setattr(uploader, "_find_existing_operation", lambda _c, bl_no, **k: EXISTING_MASTERS.get(bl_no))
    monkeypatch.setattr(uploader, "_find_master_by_shipment_evidence", lambda *a, **k: None)
    monkeypatch.setattr(uploader, "_find_explicit_master_for_master_upload", lambda *a, **k: None)
    monkeypatch.setattr(uploader, "_find_parent_master_for_master_upload", lambda *a, **k: None)
    monkeypatch.setattr(uploader, "_get_operation_parent", lambda _c, _op: None)
    monkeypatch.setattr(uploader, "_get_operation_lookup_bind", lambda *a, **k: None)
    monkeypatch.setattr(uploader, "_get_operation_fields", lambda *a, **k: {})
    monkeypatch.setattr(uploader, "_adopt_orphan_houses_for_master", lambda *a, **k: [])
    monkeypatch.setattr(uploader, "_adopt_orphan_houses_by_shipment_evidence", lambda *a, **k: [])
    monkeypatch.setattr(uploader, "_existing_cargo_map", lambda *a, **k: {})
    monkeypatch.setattr(uploader, "_upsert_house_linked_cargo", lambda *a, **k: None)
    monkeypatch.setattr(uploader, "_sync_operation_totals_from_cargo", lambda *a, **k: None)
    monkeypatch.setattr(uploader, "uploader_team_names", lambda _client, _user: [PORT_SAID_TEAM])
    return operations


def _review_payload(bl_type=HOUSE_BL_TYPE, house=None, **root):
    """What the review screen posts for a House PDF: a master-shaped wrapper with the House nested."""
    return {
        "mesco_bltype": bl_type,
        "mesco_loadtype": LOAD_LCL,
        HOUSES: [
            {
                "mesco_bltype": HOUSE_BL_TYPE,
                "mesco_masterblno": "HBL-1",
                "mesco_loadtype": LOAD_LCL,
                **(house or {}),
            }
        ],
        CONTAINERS: [{"mesco_containernumber": "MSCU1234567"}],
        "mesco_Cargo_MasterOperation_mesco_Operation": [{"mesco_descriptionofgoods": "FABRIC", "mesco_noofpackages": 8}],
        **root,
    }


def _import(payload, query=""):
    response = TestClient(app).post(f"/upload/dataverse/json{query}", json=payload)
    body = response.json()
    assert body["success"], body.get("error")
    return body["result"]


@pytest.mark.parametrize(
    "root, house",
    [
        ({"mesco_masterbllinkno": "MBL-1"}, {}),  # the reviewer picked "Linked master B/L"
        ({}, {"mesco_masterbllinkno": "MBL-1"}),  # the extractor read it on the house
        ({"mesco_masterblno": "MBL-1"}, {}),  # the document's own master B/L number
        ({"mesco_masterbllinkno": "MBL-1"}, {"mesco_masterbllinkno": "MBL-2"}),  # the picker wins
    ],
)
def test_a_house_import_creates_only_the_house_under_its_master(dataverse, root, house):
    result = _import(_review_payload(house=house, **root))

    assert len(dataverse) == 1
    created = dataverse[0]
    assert (created["is_house"], created["bl_no"], created["master_id"]) == (True, "HBL-1", "master-1")
    assert created["fields"]["mesco_bltype"] == HOUSE_BL_TYPE
    assert created["fields"]["mesco_masterblno"] == "HBL-1"
    assert created["fields"][PARENT_BIND] == "/mesco_operations(master-1)"
    assert result["root_kind"] == "house"
    assert result["parent_master_id"] == "master-1"
    assert (len(result["containers"]), len(result["cargo"])) == (1, 1)


def test_a_house_whose_master_does_not_exist_is_created_alone(dataverse):
    result = _import(_review_payload(mesco_masterbllinkno="NOT-THERE"))

    assert [(op["is_house"], op["bl_no"]) for op in dataverse] == [(True, "HBL-1")]
    assert PARENT_BIND not in dataverse[0]["fields"]
    assert result["parent_master_id"] is None


def test_the_house_keeps_the_reviewers_reporting_consignee_and_the_top_level_fields(dataverse):
    choice = {"_reporting_reviewed": True, "mesco_hideconsignee": True, "mesco_alternativeconsignee": ALTERNATIVE_EURO}

    _import(_review_payload(house=choice, mesco_voytruckno="V1", mesco_hideconsignee=False))

    fields = dataverse[0]["fields"]
    assert fields["mesco_hideconsignee"] is True
    assert fields["mesco_alternativeconsignee"] == ALTERNATIVE_EURO
    assert "_reporting_reviewed" not in fields
    assert fields["mesco_voytruckno"] == "V1"


def test_a_master_import_still_creates_the_master_and_its_house(dataverse):
    _import(_review_payload(bl_type=MASTER_BL_TYPE, mesco_masterblno="MBL-9"))

    assert [(op["is_house"], op["bl_no"]) for op in dataverse] == [(False, "MBL-9"), (True, "HBL-1")]


def test_several_houses_are_still_imported_under_one_master(dataverse):
    payload = _review_payload(mesco_masterblno="MBL-9")
    payload[HOUSES].append({"mesco_bltype": HOUSE_BL_TYPE, "mesco_masterblno": "HBL-2"})

    _import(payload)

    assert [(op["is_house"], op["fields"].get("mesco_bltype")) for op in dataverse] == [
        (False, MASTER_BL_TYPE),
        (True, HOUSE_BL_TYPE),
        (True, HOUSE_BL_TYPE),
    ]


def test_the_bl_type_query_still_overrides_the_payload(dataverse):
    _import(_review_payload(mesco_masterblno="MBL-9"), query="?bl_type=master")

    assert [op["is_house"] for op in dataverse] == [False, True]


def _upload_manifest(monkeypatch, team, choices):
    """Import one Master with a House per choice; returns the reporting fields patched onto each House."""
    patches = {}
    monkeypatch.setattr(uploader, "uploader_team_names", lambda _client, _user: [team])
    monkeypatch.setattr(uploader, "_update_entity", lambda _c, _e, record_id, patch: patches.update({record_id: patch}))
    payload = _review_payload(bl_type=MASTER_BL_TYPE, mesco_masterblno="MBL-9")
    payload[HOUSES] = [
        {"mesco_bltype": HOUSE_BL_TYPE, "mesco_masterblno": f"HBL-{n}", "mesco_loadtype": LOAD_LCL, **choice}
        for n, choice in enumerate(choices, start=1)
    ]
    result = _import(payload)
    return [patches.get(house["id"], {}).get("mesco_alternativeconsignee") for house in result["houses"]]


def test_a_manifest_alternates_the_alternative_consignee_across_its_houses(dataverse, monkeypatch):
    alternatives = _upload_manifest(monkeypatch, ALEXANDRIA_TEAM, [{}] * 5)

    first, second = alternatives[:2]
    assert {first, second} == {ALTERNATIVE_MESCO, ALTERNATIVE_EURO}
    assert alternatives == [first, second, first, second, first]


def test_a_reviewed_house_does_not_break_the_alternation_of_the_others(dataverse, monkeypatch):
    not_hidden = {"_reporting_reviewed": True, "mesco_hideconsignee": False, "mesco_alternativeconsignee": None}

    first, reviewed, third, fourth = _upload_manifest(monkeypatch, ALEXANDRIA_TEAM, [{}, not_hidden, {}, {}])

    assert reviewed is None
    assert third != first
    assert fourth == first


def test_a_port_said_manifest_hides_no_consignee(dataverse, monkeypatch):
    assert _upload_manifest(monkeypatch, PORT_SAID_TEAM, [{}] * 3) == [None, None, None]


@pytest.mark.parametrize(
    "query, form, uploads",
    [
        ("?post_to_dataverse=false", {}, False),  # the review screen reading a file
        ("", {}, True),
        ("", {"post_to_dataverse": "false"}, False),
        ("?post_to_dataverse=true", {"post_to_dataverse": "false"}, False),
    ],
)
def test_reading_a_file_uploads_only_when_asked(monkeypatch, query, form, uploads):
    seen = {}

    async def fake_extract(_file, **kwargs):
        seen["post_to_dataverse"] = kwargs["post_to_dataverse"]
        return extract_router.ExtractResponse(success=True)

    monkeypatch.setattr(extract_router, "_extract_file_inner", fake_extract)
    monkeypatch.setattr(extract_router.audit_store, "start_upload", lambda **_: None)
    monkeypatch.setattr(extract_router.audit_store, "finish_upload", lambda *a, **k: None)

    response = TestClient(app).post(f"/extract/file{query}", data=form, files={"file": ("house.pdf", b"%PDF-1.4")})

    assert response.status_code == 200
    assert seen == {"post_to_dataverse": uploads}

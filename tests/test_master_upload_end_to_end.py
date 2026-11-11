"""End-to-end: a forwarder house typed as a Master is linked under its master through upload_crm_json.

Dynamics is replaced by a fake that holds the state seen on 2026-11-11: master 10268640
(O-16215) and an earlier house sent as a Master (X1553005170). The upload of X1553005180
is typed as a Master, as the extractor produced it.
"""

import app.infrastructure.dataverse.uploader as uploader
from app.application.crm_output_formatter import records_to_master_json

FMT = "@OData.Community.Display.V1.FormattedValue"
MASTER_ID = "master-O-16215"
SIBLING_ID = "sibling-O-16218"
NEW_HOUSE_ID = "new-house-O-16220"


def _operation_row(op_id, bl, created):
    return {
        "mesco_operationid": op_id,
        "mesco_masterblno": bl,
        "mesco_voytruckno": "0ELARW1TK",
        "createdon": created,
        f"_mesco_vessel_value{FMT}": "GISELE A",
        f"_mesco_origin_value{FMT}": "Mersin",
        f"_mesco_destination_value{FMT}": "Alexandria, Egypt (old)",
    }


def _house_record():
    return {
        "mesco_masterblno": "X1553005180",
        "mesco_bltype": 886150001,  # typed as Master, the way the extractor returned it
        "mesco_voytruckno": "0ELARW1TK",
        "mesco_vessel": "GISELE A",
        "mesco_origin": "MERSIN",
        "mesco_destination": "ALEXANDRIA",
        "container_number": "GLDU0723058",
        "seal_number": "55679",
        "containers": [
            {
                "container_number": "GLDU0723058",
                "seal_number": "55679",
                "container_type": "40HC",
                "packages": "1 PALLET",
                "gross_weight_kg": "300",
                "measurement_cbm": "1",
            }
        ],
    }


def test_master_typed_house_is_upserted_as_house_under_its_master(monkeypatch):
    rows = {
        MASTER_ID: _operation_row(MASTER_ID, "10268640", "2026-11-11T11:49:45Z"),
        SIBLING_ID: _operation_row(SIBLING_ID, "X1553005170", "2026-11-11T11:59:13Z"),
    }
    upserts = []
    updates = []

    class DummyClient:
        base_url = "https://example.crm4.dynamics.com/api/data/v9.2"

    monkeypatch.setattr(
        uploader.DataverseClientService,
        "get_instance",
        staticmethod(lambda _retry: DummyClient()),
    )
    monkeypatch.setattr(uploader, "_preprocess_payload", lambda fields, _entity, _client: dict(fields))
    monkeypatch.setattr(uploader, "_candidate_operation_ids_by_container", lambda _c, _n: {MASTER_ID, SIBLING_ID})
    monkeypatch.setattr(uploader, "_candidate_operation_ids_by_seal", lambda _c, _s: {MASTER_ID, SIBLING_ID})
    monkeypatch.setattr(uploader, "_candidate_rows_by_voyage", lambda _c, _v, **_kw: list(rows.values()))
    monkeypatch.setattr(uploader, "_operation_candidate_row", lambda _c, op_id, **_kw: rows.get(op_id))
    monkeypatch.setattr(uploader, "_find_existing_operation", lambda *a, **k: None)
    monkeypatch.setattr(uploader, "_get_operation_parent", lambda _c, _op: None)
    monkeypatch.setattr(uploader, "_get_operation_lookup_bind", lambda *a, **k: None)
    monkeypatch.setattr(uploader, "_get_operation_fields", lambda *a, **k: {})

    def fake_upsert(_client, fields, bl_no=None, is_house=False, master_id=None, deduplicate=True):
        upserts.append({"bl": bl_no, "is_house": is_house, "master_id": master_id, "bltype": fields.get("mesco_bltype")})
        return NEW_HOUSE_ID, False

    def fake_update(_client, entity, record_id, patch):
        updates.append((record_id, dict(patch)))

    monkeypatch.setattr(uploader, "_upsert_operation", fake_upsert)
    monkeypatch.setattr(uploader, "_update_entity", fake_update)
    monkeypatch.setattr(uploader, "_create_entity", lambda *a, **k: "unused")
    monkeypatch.setattr(uploader, "_link_container_to_house", lambda *a, **k: None)

    crm = records_to_master_json([_house_record()])
    result = uploader.upload_crm_json(crm)

    assert result["reclassified_as_house_of"] == MASTER_ID
    assert upserts[0]["is_house"] is True
    assert upserts[0]["master_id"] == MASTER_ID
    assert upserts[0]["bltype"] == 886150002  # House
    assert (NEW_HOUSE_ID, {"mesco_Operation@odata.bind": f"/mesco_operations({MASTER_ID})"}) in [
        (rid, {k: v for k, v in patch.items() if k == "mesco_Operation@odata.bind"}) for rid, patch in updates
    ]
    assert result["house_linking"]["parent_master_id"] == MASTER_ID

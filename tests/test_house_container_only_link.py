"""A house whose only evidence is its container links to that container's master, when unique."""

import app.infrastructure.dataverse.uploader as du

FMT = "@OData.Community.Display.V1.FormattedValue"


def _master(op_id, *, vessel="VESSEL A", voyage="100A"):
    return {
        "mesco_operationid": op_id,
        "mesco_masterblno": f"COSU{op_id}",
        "mesco_voytruckno": voyage,
        "createdon": "2026-01-01T00:00:00Z",
        f"_mesco_vessel_value{FMT}": vessel,
    }


def _house(**extra):
    return {"mesco_masterblno": "HBL-2026-001", "container_number": "MSCU 123456-7", **extra}


def test_container_alone_links_when_one_master_holds_it():
    result = du._best_shipment_match({"m1": _master("m1")}, _house(), {"m1"}, set())
    assert result == ("m1", 4, ["container"])


def test_container_alone_does_not_link_when_another_master_also_holds_a_container():
    candidates = {"m1": _master("m1")}
    assert du._best_shipment_match(candidates, _house(), {"m1", "m2"}, set()) is None


def test_container_alone_does_not_link_when_masters_tie_on_the_container():
    candidates = {"m1": _master("m1"), "m2": _master("m2")}
    assert du._best_shipment_match(candidates, _house(), {"m1", "m2"}, set()) is None


def test_container_alone_is_blocked_by_a_different_vessel():
    candidates = {"m1": _master("m1", vessel="VESSEL A")}
    assert du._best_shipment_match(candidates, _house(mesco_vessel="VESSEL B"), {"m1"}, set()) is None


def test_container_alone_is_blocked_by_a_different_voyage():
    candidates = {"m1": _master("m1", voyage="100A")}
    assert du._best_shipment_match(candidates, _house(mesco_voytruckno="200B"), {"m1"}, set()) is None


def test_a_matching_vessel_and_voyage_still_links_through_the_scored_rule():
    candidates = {"m1": _master("m1")}
    house = _house(mesco_vessel="VESSEL A", mesco_voytruckno="100A")
    assert du._best_shipment_match(candidates, house, {"m1"}, set()) == ("m1", 9, ["vessel", "voyage", "container"])


def test_a_seal_alone_is_still_not_enough():
    candidates = {"m1": _master("m1")}
    assert du._best_shipment_match(candidates, _house(), set(), {"m1"}) is None

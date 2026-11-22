"""A forwarder house typed as a Master is reclassified only under a clearly owning master.

Shapes follow the live Dynamics rows: lookups come back as formatted labels, and
createdon decides ties (the master is created before its houses).
"""

import app.infrastructure.dataverse.uploader as du

FMT = "@OData.Community.Display.V1.FormattedValue"


def _master_row(op_id, bl, created, *, vessel="GISELE A", voyage="0ELARW1TK", origin="Mersin",
                destination="Alexandria, Egypt (old)"):
    return {
        "mesco_operationid": op_id,
        "mesco_masterblno": bl,
        "mesco_voytruckno": voyage,
        "createdon": created,
        f"_mesco_vessel_value{FMT}": vessel,
        f"_mesco_origin_value{FMT}": origin,
        f"_mesco_destination_value{FMT}": destination,
    }


def _house_payload(bl="X1553005180"):
    return {
        "mesco_masterblno": bl,
        "mesco_voytruckno": "0ELARW1TK",
        "mesco_vessel": "GISELE A",
        "mesco_origin": "MERSIN",
        "mesco_destination": "ALEXANDRIA",
    }


def test_forwarder_house_is_claimed_by_the_master_that_owns_its_container():
    candidates = {
        "master": _master_row("master", "10268640", "2026-11-11T11:49:45Z"),
    }
    assert du._choose_parent_master_for_master_upload(
        candidates, _house_payload(), {"master"}, set()
    ) == "master"


def test_tie_between_masters_goes_to_the_oldest():
    candidates = {
        "sibling": _master_row("sibling", "X1553005170", "2026-11-11T11:59:13Z"),
        "master": _master_row("master", "10268640", "2026-11-11T11:49:45Z"),
    }
    assert du._choose_parent_master_for_master_upload(
        candidates, _house_payload(), {"master", "sibling"}, set()
    ) == "master"


def test_equal_scores_and_equal_creation_time_stay_a_master():
    candidates = {
        "a": _master_row("a", "10268640", "2026-11-11T11:49:45Z"),
        "b": _master_row("b", "10268641", "2026-11-11T11:49:45Z"),
    }
    assert du._choose_parent_master_for_master_upload(
        candidates, _house_payload(), {"a", "b"}, set()
    ) is None


def test_a_record_is_never_its_own_parent():
    candidates = {"self": _master_row("self", "X1553005180", "2026-11-11T12:01:00Z")}
    assert du._choose_parent_master_for_master_upload(
        candidates, _house_payload("X1553005180"), {"self"}, set()
    ) is None


def test_voyage_and_vessel_without_a_container_or_seal_are_not_enough():
    candidates = {"master": _master_row("master", "10268640", "2026-11-11T11:49:45Z")}
    assert du._choose_parent_master_for_master_upload(
        candidates, _house_payload(), set(), set()
    ) is None


def test_container_alone_without_the_voyage_is_not_enough():
    candidates = {
        "master": _master_row("master", "10268640", "2026-11-11T11:49:45Z", voyage="OTHERVOY"),
    }
    assert du._choose_parent_master_for_master_upload(
        candidates, _house_payload(), {"master"}, set()
    ) is None


def test_a_seal_match_counts_as_the_container_anchor():
    candidates = {"master": _master_row("master", "10268640", "2026-11-11T11:49:45Z")}
    assert du._choose_parent_master_for_master_upload(
        candidates, _house_payload(), set(), {"master"}
    ) == "master"


def test_a_different_route_does_not_block_a_clear_container_and_voyage_match():
    candidates = {
        "master": _master_row("master", "10268640", "2026-11-11T11:49:45Z",
                              origin="Istanbul Airport", destination="Damietta"),
    }
    # vessel 2 + voyage 3 + container 4 = 9 still clears the bar; the route only adds to it.
    assert du._choose_parent_master_for_master_upload(
        candidates, _house_payload(), {"master"}, set()
    ) == "master"

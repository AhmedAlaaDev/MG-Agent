"""Reviewed invoice charges keep their own cost line, even when two charges are identical."""

import pytest

from app.api.routers import invoices as invoices_router


class FakeResponse:
    def __init__(self, body):
        self._body = body

    def json(self):
        return self._body


class FakeCostLines:
    """Stands in for xollsp_quotecostlines; the lookup returns every row posted so far."""

    def __init__(self, rows=()):
        self.rows = [dict(row) for row in rows]
        self.patched = []

    def get(self, query):
        return FakeResponse({"value": [dict(row) for row in self.rows]})

    def post_charge(self, item, invoice="INV-1", operation="op-1"):
        """Same decision as the posting loop: update the matched line, otherwise create one."""
        existing = invoices_router._find_existing_invoice_cost_line(self, operation, False, invoice, item)
        values = invoices_router._invoice_cost_values(item)
        if existing:
            self.patched.append(existing)
            row = next(row for row in self.rows if row["xollsp_quotecostlineid"] == existing)
            row.update(
                xollsp_quantity=values["quantity"],
                xollsp_unitamount=values["unit_price"],
                xollsp_comments=values["comments"],
            )
            return existing
        new_id = f"cl-{len(self.rows) + 1}"
        self.rows.append({
            "xollsp_quotecostlineid": new_id,
            "xollsp_name": item["service_description"],
            "xollsp_quantity": values["quantity"],
            "xollsp_unitamount": values["unit_price"],
            "xollsp_comments": values["comments"],
        })
        return new_id


def _charge(line_id, description="Ocean Freight", amount=20):
    return {
        "source_line_id": line_id,
        "service_description": description,
        "quantity": 1,
        "unit_price": amount,
        "total_amount": amount,
        "currency": "USD",
    }


def test_identical_charges_each_get_their_own_cost_line():
    store = FakeCostLines()
    first = store.post_charge(_charge("REF#1"))
    second = store.post_charge(_charge("REF#2"))
    assert first != second
    assert len(store.rows) == 2
    assert store.patched == []


def test_a_retry_updates_the_same_cost_line():
    store = FakeCostLines()
    first = store.post_charge(_charge("REF#1"))
    retry = store.post_charge(_charge("REF#1"))
    assert retry == first
    assert len(store.rows) == 1
    assert store.patched == [first]


def test_a_legacy_line_is_claimed_once_and_only_by_exact_amounts():
    legacy = {
        "xollsp_quotecostlineid": "legacy-1",
        "xollsp_name": "Ocean Freight",
        "xollsp_quantity": 1,
        "xollsp_unitamount": 20,
        "xollsp_comments": "Ocean freight paid in advance",
    }
    store = FakeCostLines([legacy])
    assert store.post_charge(_charge("REF#1")) == "legacy-1"
    # The claimed line now carries REF#1's token, so an identical second charge cannot take it.
    assert store.post_charge(_charge("REF#2")) == "cl-2"
    assert store.patched == ["legacy-1"]


def test_legacy_line_with_different_amount_is_not_claimed():
    legacy = {
        "xollsp_quotecostlineid": "legacy-1",
        "xollsp_name": "Ocean Freight",
        "xollsp_quantity": 1,
        "xollsp_unitamount": 35,
        "xollsp_comments": None,
    }
    store = FakeCostLines([legacy])
    assert store.post_charge(_charge("REF#1", amount=20)) == "cl-2"
    assert store.patched == []


def test_another_charges_token_is_never_reused():
    store = FakeCostLines([{
        "xollsp_quotecostlineid": "line-2",
        "xollsp_name": "Ocean Freight",
        "xollsp_quantity": 1,
        "xollsp_unitamount": 20,
        "xollsp_comments": "[invoice-line:REF#2]",
    }])
    assert invoices_router._find_existing_invoice_cost_line(store, "op-1", False, "INV-1", _charge("REF#1")) is None


def test_identity_is_not_a_prefix_match():
    store = FakeCostLines([{
        "xollsp_quotecostlineid": "line-11",
        "xollsp_name": "Ocean Freight",
        "xollsp_quantity": 1,
        "xollsp_unitamount": 20,
        "xollsp_comments": "[invoice-line:REF#11]",
    }])
    assert invoices_router._find_existing_invoice_cost_line(store, "op-1", False, "INV-1", _charge("REF#1")) is None


def test_identity_is_written_into_the_cost_line_comments():
    comments = invoices_router._invoice_cost_values(_charge("REF#1"))["comments"]
    assert "[invoice-line:REF#1]" in comments


@pytest.mark.parametrize("bad_id", ["REF]#1", "REF\n#1", "x" * 121])
def test_invalid_identity_fails_closed(bad_id):
    with pytest.raises(ValueError):
        invoices_router._invoice_line_token({"source_line_id": bad_id})


def test_charges_without_identity_keep_the_existing_behaviour():
    assert invoices_router._invoice_line_token({"service_description": "Ocean Freight"}) is None

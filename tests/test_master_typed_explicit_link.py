"""A record typed as a Master that names its master (mesco_masterbllinkno) binds that master's lookup."""

import app.infrastructure.dataverse.uploader as du


def _payload(**extra):
    return {"mesco_masterblno": "ISALY2607040", "mesco_bltype": 886150001, **extra}


def test_named_master_is_bound_when_it_exists(monkeypatch):
    seen = []

    def fake_find(_client, bl_no, *, is_house, master_id=None):
        seen.append((bl_no, is_house))
        return "master-16475-parent" if bl_no == "MILTK1ALX000810A" else None

    monkeypatch.setattr(du, "_find_existing_operation", fake_find)
    parent = du._find_explicit_master_for_master_upload(object(), _payload(mesco_masterbllinkno="MILTK1ALX000810A"))
    assert parent == "master-16475-parent"
    assert seen == [("MILTK1ALX000810A", False)]


def test_missing_named_master_leaves_the_record_unbound(monkeypatch):
    monkeypatch.setattr(du, "_find_existing_operation", lambda *a, **k: None)
    assert du._find_explicit_master_for_master_upload(object(), _payload(mesco_masterbllinkno="NOPE")) is None


def test_no_link_number_means_no_explicit_master(monkeypatch):
    def must_not_search(*_a, **_k):
        raise AssertionError("no link number, so nothing should be searched")

    monkeypatch.setattr(du, "_find_existing_operation", must_not_search)
    assert du._find_explicit_master_for_master_upload(object(), _payload()) is None


def test_a_record_is_never_bound_to_itself(monkeypatch):
    def must_not_search(*_a, **_k):
        raise AssertionError("a record naming its own B/L must not search for a parent")

    monkeypatch.setattr(du, "_find_existing_operation", must_not_search)
    payload = _payload(mesco_masterbllinkno="isaly 2607040")
    assert du._find_explicit_master_for_master_upload(object(), payload) is None

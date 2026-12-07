from types import SimpleNamespace

from app.infrastructure.dataverse.uploader_team import (
    ALEXANDRIA_TEAM,
    ALTERNATIVE_MESCO,
    ALTERNATIVE_EURO,
    LOAD_LCL,
    alternative_consignees,
    PORT_SAID_TEAM,
    hide_consignee_default,
    uploader_team_names,
)


def test_alexandria_is_on_and_port_said_is_off():
    assert hide_consignee_default(LOAD_LCL, [ALEXANDRIA_TEAM]) is True
    assert hide_consignee_default(LOAD_LCL, [PORT_SAID_TEAM]) is False


def test_neither_or_both_teams_is_off():
    assert hide_consignee_default(LOAD_LCL, ["Mesco Overseas"]) is False
    assert hide_consignee_default(LOAD_LCL, [ALEXANDRIA_TEAM, PORT_SAID_TEAM]) is False
    assert hide_consignee_default(LOAD_LCL, []) is False


def test_only_lcl_gets_a_default():
    assert hide_consignee_default(886150008, [ALEXANDRIA_TEAM]) is None
    assert hide_consignee_default(None, [ALEXANDRIA_TEAM]) is None


def test_alternatives_alternate_from_the_start_and_start_randomly():
    assert alternative_consignees(4, ALTERNATIVE_MESCO) == [886150000, 886150001, 886150000, 886150001]
    assert alternative_consignees(3, ALTERNATIVE_EURO) == [886150001, 886150000, 886150001]
    assert alternative_consignees(0) == []
    assert {alternative_consignees(1)[0] for _ in range(60)} == {886150000, 886150001}


def test_team_names_come_from_the_uploader_and_failures_are_empty():
    class Client:
        def __init__(self, fail=False):
            self.fail, self.urls = fail, []

        def get(self, url):
            self.urls.append(url)
            if self.fail:
                raise RuntimeError("boom")
            return SimpleNamespace(content=b"x", json=lambda: {"value": [{"name": ALEXANDRIA_TEAM}]})

    ok = Client()
    assert uploader_team_names(ok, "u1") == [ALEXANDRIA_TEAM]
    assert "systemusers(u1)" in ok.urls[0]
    assert uploader_team_names(Client(fail=True), "u1") == []
    assert uploader_team_names(ok, None) == []

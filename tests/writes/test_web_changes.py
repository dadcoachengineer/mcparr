"""The routes of Settings, Changes: what the page is given, what a save may change and what it
refuses."""

from __future__ import annotations

import contextlib
import copy
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml
from fake_kinds import FAKE_SERVICE_KINDS
from test_service import ARR

from mcparr.db import DB_FILE, Database, DatabaseError
from mcparr.health import Severity
from mcparr.kinds import KINDS
from mcparr.service import WRITES_HEALTH_KEY
from mcparr.web import api, instances
from mcparr.web import writes as page
from mcparr.writes.actions.sonarr import SET_MONITORED
from mcparr.writes.classes import PersonReason
from mcparr.writes.journal import HEAD_FILE, KEY_FILE
from mcparr.writes.lease import Lease
from writes.action_fixtures import action, register
from writes.web_rig import Site

pytestmark = pytest.mark.anyio

URL = "/api/v1/settings/writes"
LOCAL = "fakearr_set_flag"
ALL_ON = {
    "enabled": True,
    "instances": {"main": {"classes": {"local": True}, "actions": {LOCAL: True}}},
}


@pytest.fixture
def one_action(monkeypatch: pytest.MonkeyPatch) -> None:
    register(monkeypatch, action(description="Sets a flag. It does no more."))


async def view(site: Site) -> dict[str, Any]:
    async with site.client() as c:
        answer = await c.get(URL)
        assert answer.status_code == 200, answer.text
        found: dict[str, Any] = answer.json()
        return found


async def save(site: Site, changes: object, revision: str | None = None) -> tuple[int, Any]:
    async with site.client() as c:
        seen = revision or (await c.get(URL)).json()["revision"]
        answer = await c.put(URL, json={"revision": seen, "changes": changes})
        return answer.status_code, answer.json()


def offered(answer: dict[str, Any]) -> dict[str, Any]:
    found: dict[str, Any] = answer["instances"][0]["actions"][0]
    return found


async def test_an_install_with_no_action_is_offered_no_switch_and_makes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    register(monkeypatch)
    site = Site(tmp_path)
    before = (tmp_path / "config.yaml").read_bytes()
    answer = await view(site)
    assert answer["has_actions"] is False
    assert (answer["instances"], answer["limits"], answer["problems"]) == ([], [], [])
    assert (answer["offered"], answer["enabled"], answer["file_in_force"]) == ([], False, True)
    assert (answer["journal_locked"], answer["record_waiting"], answer["no_lease"]) == (
        False,
        False,
        False,
    )
    status, refused = await save(site, {"enabled": True})
    assert status == 400
    assert "no change to switch on" in refused["error"]
    assert (tmp_path / "config.yaml").read_bytes() == before
    assert not {KEY_FILE, HEAD_FILE} & site.files()
    assert site.rows() == []
    assert not [m for m in site.health.messages() if m.key.startswith("writes:")]


async def test_an_install_that_switched_nothing_on_has_what_ships_off(tmp_path: Path) -> None:
    sonarr = {**ARR, "name": "shows", "kind": "sonarr", "options": {}}
    site = Site(tmp_path, instances=[sonarr])
    before = (tmp_path / "config.yaml").read_bytes()
    answer = await view(site)
    assert answer["has_actions"] is True
    assert offered(answer)["name"] == "sonarr_set_monitored"
    assert (offered(answer)["on"], offered(answer)["in_force"]) == (False, False)
    assert offered(answer)["asks_a_person"] is True
    assert answer["instances"][0]["classes"] == {"local": False, "indexer": False}
    assert (answer["offered"], answer["enabled"], answer["tokens_allowed"]) == ([], False, 0)
    assert (tmp_path / "config.yaml").read_bytes() == before
    assert not {KEY_FILE, HEAD_FILE} & site.files()
    assert site.rows() == []


async def test_looking_at_the_page_writes_nothing(tmp_path: Path, one_action: None) -> None:
    site = Site(tmp_path)
    before = (tmp_path / "config.yaml").read_bytes()
    answer = await view(site)
    assert offered(answer) == {
        "name": LOCAL,
        "title": "Set a flag",
        "sentence": "Sets a flag.",
        "class": "local",
        "asks_a_person": False,
        "asks_anyway": None,
        "at_once": False,
        "on": False,
        "in_force": False,
    }
    assert answer["instances"][0]["classes"] == {"local": False}
    assert answer["tokens_allowed"] == 0
    assert "section" not in answer
    assert (tmp_path / "config.yaml").read_bytes() == before
    assert not {KEY_FILE, HEAD_FILE} & site.files()


async def test_all_three_on_is_written_out_recorded_and_in_force(
    tmp_path: Path, one_action: None
) -> None:
    site = Site(tmp_path)
    status, answer = await save(site, ALL_ON)
    assert status == 200, answer
    assert site.config()["writes"] == {
        "enabled": True,
        "instances": {"main": {"local": True, "actions": {LOCAL: True}}},
    }
    assert offered(answer)["in_force"] is True
    assert answer["offered"] == [{"title": "Set a flag", "instances": ["main"]}]
    assert answer["file_in_force"] is True
    (row,) = site.rows()
    assert (row["event"], row["client"], row["detail"]) == ("config", "admin", "source: web")
    assert f"writes.instances.main.actions.{LOCAL}: not set -> on" in str(row["plan"])


@pytest.mark.parametrize("missing", ["enabled", "class", "action"])
async def test_two_of_the_three_switch_nothing_on(
    tmp_path: Path, one_action: None, missing: str
) -> None:
    site = Site(tmp_path)
    instance: dict[str, Any] = {"classes": {"local": True}, "actions": {LOCAL: True}}
    changes: dict[str, Any] = {"enabled": True, "instances": {"main": instance}}
    if missing == "enabled":
        del changes["enabled"]
    else:
        del instance["classes" if missing == "class" else "actions"]
    status, answer = await save(site, changes)
    assert status == 200, answer
    assert offered(answer)["in_force"] is False


async def test_off_is_written_over_what_is_there_and_the_rest_is_kept(
    tmp_path: Path, one_action: None
) -> None:
    other = {
        "tags": {"allowed": ["kept"]},
        "limits": {"local": {"per_day": 5}},
        "instances": {"main": {"external": True, "actions": {"a_later_one": True}}},
    }
    site = Site(tmp_path, writes=other)
    status, _ = await save(site, ALL_ON)
    assert status == 200
    status, answer = await save(
        site, {"instances": {"main": {"actions": {LOCAL: False}}}, "limits": {"local.per_hour": 7}}
    )
    assert status == 200, answer
    assert site.config()["writes"] == {
        "enabled": True,
        "tags": {"allowed": ["kept"]},
        "limits": {"local": {"per_day": 5, "per_hour": 7}},
        "instances": {
            "main": {
                "external": True,
                "local": True,
                "actions": {"a_later_one": True, LOCAL: False},
            }
        },
    }


async def test_switching_off_what_is_not_there_adds_nothing(
    tmp_path: Path, one_action: None
) -> None:
    site = Site(tmp_path)
    status, _ = await save(
        site,
        {"enabled": False, "instances": {"main": {"classes": {"local": False}}}},
    )
    assert status == 200
    assert "writes" not in site.config()
    assert site.rows() == []


async def test_a_stale_page_is_refused(tmp_path: Path, one_action: None) -> None:
    site = Site(tmp_path)
    before = (tmp_path / "config.yaml").read_bytes()
    status, _ = await save(site, ALL_ON, revision="0" * 64)
    assert status == 409
    assert (tmp_path / "config.yaml").read_bytes() == before
    assert site.rows() == []


@pytest.mark.parametrize(
    "changes",
    [
        None,
        {},
        [],
        {"confirmers": {LOCAL: "model"}},
        {"enabled": "on"},
        {"instances": {"other": {"classes": {"local": True}}}},
        {"instances": {"main": {"classes": {"destructive": True}}}},
        {"instances": {"main": {"actions": {"fakearr_drop_item": True}}}},
        {"instances": {"main": {"actions": {LOCAL: 1}}}},
        {"instances": {"main": {"tags": {}}}},
        {"limits": {"destructive.per_hour": 5}},
        {"limits": {"bulk_max": 5}},
        {"limits": {"local.per_hour": 10_001}},
        {"limits": {"local.per_hour": -1}},
        {"limits": {"local.per_hour": True}},
        {"limits": {"local.per_hour": "5"}},
        {"limits": {"preview_minutes": 31}},
        {"limits": {"journal_retention_days": 29}},
    ],
)
async def test_a_change_the_page_does_not_offer_is_refused(
    tmp_path: Path, one_action: None, changes: object
) -> None:
    site = Site(tmp_path)
    before = (tmp_path / "config.yaml").read_bytes()
    status, answer = await save(site, changes)
    assert status == 400, answer
    assert (tmp_path / "config.yaml").read_bytes() == before
    assert site.rows() == []


@pytest.mark.parametrize(
    "limits",
    ["many", {"local": "many"}, {"local": {"per_hour": 1, "per_week": 2}}],
)
async def test_a_number_is_not_written_into_limits_that_cannot_be_read(
    tmp_path: Path, one_action: None, limits: object
) -> None:
    site = Site(tmp_path, writes={"limits": limits})
    before = (tmp_path / "config.yaml").read_bytes()
    states = {entry["key"]: entry["state"] for entry in (await view(site))["limits"]}
    assert states["local.per_hour"] == "unreadable"
    status, answer = await save(site, {"limits": {"local.per_hour": 5}})
    assert status == 400
    assert "cannot be read" in answer["error"]
    assert (tmp_path / "config.yaml").read_bytes() == before


async def test_the_numbers_are_shown_as_the_file_has_them(tmp_path: Path, one_action: None) -> None:
    writes = {
        "limits": {"local": {"per_hour": "off"}, "cooldown_minutes": 0, "preview_minutes": 9},
        "journal_retention_days": 45,
    }
    found = {e["key"]: e for e in (await view(Site(tmp_path, writes=writes)))["limits"]}
    assert list(found) == [
        "local.per_hour",
        "local.per_day",
        "preview_per_hour",
        "cooldown_minutes",
        "pause_minutes",
        "preview_minutes",
        "journal_retention_days",
    ]
    assert {k: (e["state"], e["value"]) for k, e in found.items()} == {
        "local.per_hour": ("off", None),
        "local.per_day": ("default", 300),
        "preview_per_hour": ("default", 300),
        "cooldown_minutes": ("unreadable", None),
        "pause_minutes": ("default", 60),
        "preview_minutes": ("set", 9),
        "journal_retention_days": ("set", 45),
    }
    assert (found["local.per_hour"]["min"], found["local.per_hour"]["max"]) == (0, 10_000)


async def test_an_unknown_key_keeps_the_main_switch_out_of_force(
    tmp_path: Path, one_action: None
) -> None:
    site = Site(tmp_path, writes={"confirmer": {}})
    status, answer = await save(site, ALL_ON)
    assert status == 200
    assert answer["enabled"] is True
    assert answer["offered"] == []
    assert offered(answer)["in_force"] is False
    assert any("unknown key" in problem for problem in answer["problems"])


async def test_a_limit_with_no_field_that_cannot_be_read_is_listed(
    tmp_path: Path, one_action: None
) -> None:
    limits = {"prompt_per_hour": "x", "bulk_max": "x", "external": {"per_day": "x"}}
    site = Site(tmp_path, writes={"limits": limits})
    assert (await view(site))["problems"] == [
        "writes.limits.bulk_max: cannot be read, so no change of several items at once is allowed",
        "writes.limits.external.per_day: cannot be read, so nothing of this class is allowed",
        "writes.limits.prompt_per_hour: cannot be read, so no question is asked and a change a "
        "person confirms is refused",
    ]


@pytest.mark.parametrize(
    "limits",
    [{"pause_minutes": "x"}, {"local": {"per_hour": "x"}}, {"local": "x"}],
    ids=["simple", "cap", "class"],
)
async def test_a_limit_marked_beside_its_field_is_not_listed_too(
    tmp_path: Path, one_action: None, limits: dict[str, Any]
) -> None:
    answer = await view(Site(tmp_path, writes={"limits": limits}))
    assert answer["problems"] == []
    assert "unreadable" in [limit["state"] for limit in answer["limits"]]


@pytest.mark.parametrize("limits", ["x", {"per_hour": 1}], ids=["not a mapping", "unknown key"])
async def test_what_is_listed_of_the_limits_already_is_listed_once(
    tmp_path: Path, one_action: None, limits: object
) -> None:
    (problem,) = (await view(Site(tmp_path, writes={"limits": limits})))["problems"]
    assert problem.startswith("writes.limits: ")


async def test_the_own_proxy_as_a_restart_target_starts_and_is_shown(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    site = Site(
        tmp_path,
        kinds={**FAKE_SERVICE_KINDS, "docker": KINDS["docker"]},
        instances=[ARR, {"kind": "docker", "name": "box", "url": "http://sock-proxy:2375"}],
        writes={"docker": {"box": {"restartable": ["sock-proxy"]}}},
    )
    said = "writes.docker.box.restartable: names the instance's own proxy, never restarted"
    assert (await view(site))["problems"] == [said]
    assert f"config.yaml: {said}" in caplog.messages
    (message,) = [m for m in site.health.messages() if m.key == WRITES_HEALTH_KEY]
    assert message.message.startswith("1 setting under writes in config.yaml cannot be used")


def test_two_writers_of_the_same_file_do_not_both_win(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The change settings are saved in a worker thread, beside the saves of the other pages: the
    second writer of one reading is refused, not written over the first."""
    site = Site(tmp_path)
    config = site.service.runtime.config
    previous = (tmp_path / "config.yaml").read_bytes()
    reached = threading.Barrier(2)
    checked = instances.ensure_unchanged

    def slow(data_dir: Path, seen: bytes) -> None:
        checked(data_dir, seen)
        # Without the lock both pass the check before either writes.
        with contextlib.suppress(threading.BrokenBarrierError):
            reached.wait(timeout=1)

    monkeypatch.setattr(instances, "ensure_unchanged", slow)
    refused: list[Exception] = []

    def write() -> None:
        try:
            instances.write_config(tmp_path, config, previous)
        except instances.InstanceError as error:
            refused.append(error)

    writers = [threading.Thread(target=write) for _ in range(2)]
    for writer in writers:
        writer.start()
    for writer in writers:
        writer.join(timeout=10)
    assert len(refused) == 1


def test_a_save_beside_another_records_nothing_that_never_was(
    tmp_path: Path, one_action: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second save is held between its look at the file and its record, while the first one
    writes: it is refused, and the journal says nothing of what it had read."""
    site = Site(tmp_path)
    actions = site.service.actions.actions

    def save_once(ws: instances.Workspace) -> None:
        data = page.plan_patch(ws, ALL_ON, actions)
        page.save_writes(ws, page.plan_writes(ws, data, actions), actions, site.log, actor="admin")

    first, second = (api._workspace(site.state) for _ in range(2))
    checked = instances.ensure_unchanged
    held = [True]

    def overtaken(data_dir: Path, seen: bytes) -> None:
        checked(data_dir, seen)
        if held:
            held.clear()
            save_once(first)

    monkeypatch.setattr(page, "ensure_unchanged", overtaken)
    with pytest.raises(instances.InstanceError) as refused:
        save_once(second)
    assert refused.value.status == 409
    assert [row["detail"] for row in site.rows()] == ["source: web"]
    site.service.use(site.load())
    assert list(page.running_state(site.service).offered) == [LOCAL]


@pytest.mark.parametrize(
    ("file", "running", "same"),
    [
        ({1: {}, "main": {}}, {"main": {}, 1: {}}, True),
        ({1: True, "main": {}}, {"1": True, "main": {}}, False),
        ({"a": [1]}, {"a": [True]}, False),
    ],
)
def test_two_readings_are_compared_whatever_types_the_keys_have(
    file: object, running: object, same: bool
) -> None:
    assert page._unchanged(file, running) is same


@pytest.mark.parametrize("route", ["save", "delete"])
async def test_an_instance_saved_beside_the_change_settings_records_nothing_that_never_was(
    tmp_path: Path, one_action: None, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    """The change settings are saved between the instance route's reading of the file and its
    record of it: the route is refused, and the journal says nothing of what it had read."""
    other = {**copy.deepcopy(ARR), "name": "other", "url": "http://192.0.2.30:9000"}
    site = Site(tmp_path, instances=[ARR, other])
    actions = site.service.actions.actions
    record = api._record_file_writes

    def overtaken(state: api.WebState, ws: instances.Workspace) -> None:
        mine = api._workspace(state)
        data = page.plan_patch(mine, ALL_ON, actions)
        config = page.plan_writes(mine, data, actions)
        page.save_writes(mine, config, actions, site.log, actor="admin")
        record(state, ws)

    monkeypatch.setattr(api, "_record_file_writes", overtaken)
    async with site.client() as c:
        revision = (await c.get("/api/v1/instances")).json()["revision"]
        url = "/api/v1/instances/other"
        if route == "delete":
            answer = await c.request("DELETE", url, json={"revision": revision})
        else:
            draft: dict[str, Any] = {
                "name": "other",
                "kind": "fakearr",
                "url": "http://192.0.2.31:9000",
            }
            draft["credential"] = {"api_key": {"source": "env", "env": "ARR_KEY"}}
            answer = await c.put(url, json={"revision": revision, "instance": draft})
    assert answer.status_code == 409, answer.text
    assert [row["detail"] for row in site.rows()] == ["source: web"]
    site.service.use(site.load())
    assert list(page.running_state(site.service).offered) == [LOCAL]


# --- the real action ------------------------------------------------------------------------------

SONARR = {
    "kind": "sonarr",
    "name": "shows",
    "url": "http://192.0.2.20:8989",
    "credential": {"api_key": {"env": "ARR_KEY"}},
}
REAL_ON = {
    "enabled": True,
    "instances": {
        "shows": {"classes": {"local": True}, "actions": {SET_MONITORED.name: True}},
    },
}


async def test_the_real_action_is_offered_as_the_page_says_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    register(monkeypatch, action(), SET_MONITORED)
    kinds = {**FAKE_SERVICE_KINDS, "sonarr": KINDS["sonarr"]}
    site = Site(tmp_path, kinds=kinds, instances=[ARR, SONARR])
    answer = await view(site)
    shows = next(i for i in answer["instances"] if i["name"] == "shows")
    assert shows["classes"] == {"local": False}
    assert shows["actions"] == [
        {
            "name": "sonarr_set_monitored",
            "title": "Monitor or unmonitor a series",
            "sentence": page.OWNER_SENTENCES["sonarr_set_monitored"],
            "class": "local",
            "asks_a_person": True,
            "asks_anyway": None,
            "at_once": False,
            "on": False,
            "in_force": False,
        }
    ]
    assert answer["confirmers"] == [
        {
            "name": "sonarr_set_monitored",
            "title": "Monitor or unmonitor a series",
            "app": "Sonarr",
            "confirmer": "person",
            "asks_anyway": None,
            "at_once": None,
        }
    ]
    status, saved = await save(site, REAL_ON)
    assert status == 200, saved
    assert saved["offered"] == [{"title": "Monitor or unmonitor a series", "instances": ["shows"]}]


# --- what the server does, told apart from what the file says -------------------------------------

OFFERED = [{"title": "Set a flag", "instances": ["main"]}]


async def switched_on(site: Site) -> None:
    status, answer = await save(site, ALL_ON)
    assert status == 200, answer
    assert answer["offered"] == OFFERED


def rewrite(site: Site, **changed: Any) -> None:
    """A hand edit of config.yaml that no reload has taken."""
    written = {**site.config(), **changed}
    (site.data_dir / "config.yaml").write_text(yaml.safe_dump(written), encoding="utf-8")


async def test_off_in_a_file_the_server_has_not_taken_is_not_off(
    tmp_path: Path, one_action: None
) -> None:
    site = Site(tmp_path)
    await switched_on(site)
    rewrite(site, writes={"enabled": False})
    answer = await view(site)
    assert (answer["enabled"], answer["file_in_force"]) == (False, False)
    assert answer["offered"] == OFFERED
    assert offered(answer)["in_force"] is True
    await site.reload()
    answer = await view(site)
    assert (answer["offered"], answer["file_in_force"]) == ([], True)


async def test_a_one_written_for_a_true_is_not_what_the_server_runs(
    tmp_path: Path, one_action: None
) -> None:
    site = Site(tmp_path)
    await switched_on(site)
    rewrite(site, writes={**site.config()["writes"], "enabled": 1})
    assert (await view(site))["file_in_force"] is False


async def test_a_disabled_instance_the_server_has_not_taken_is_still_offered(
    tmp_path: Path, one_action: None
) -> None:
    site = Site(tmp_path)
    await switched_on(site)
    rewrite(site, instances=[{**ARR, "enabled": False}])
    answer = await view(site)
    assert (answer["offered"], answer["file_in_force"]) == (OFFERED, False)


async def test_a_file_that_cannot_be_used_still_says_what_is_offered(
    tmp_path: Path, one_action: None
) -> None:
    site = Site(tmp_path)
    await switched_on(site)
    (tmp_path / "config.yaml").write_text("instances: [", encoding="utf-8")
    answer = await view(site)
    assert answer["revision"] is None
    assert answer["has_actions"] is True
    assert (answer["offered"], answer["file_in_force"]) == (OFFERED, False)


async def test_a_locked_journal_is_said_and_offers_nothing(
    tmp_path: Path, one_action: None
) -> None:
    site = Site(tmp_path)
    await switched_on(site)
    (tmp_path / HEAD_FILE).unlink()
    answer = await view(site)
    # The lock is said at once. The server still lists the action until it next looks at the
    # journal, and the page says that too: it is what an assistant is shown.
    assert (answer["offered"], answer["journal_locked"]) == (OFFERED, True)
    assert answer["record_waiting"] is False
    await site.log.look()
    answer = await view(site)
    assert (answer["offered"], answer["journal_locked"]) == ([], True)


async def test_a_record_that_waits_is_said_and_offers_nothing(
    tmp_path: Path, one_action: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = Site(tmp_path)

    def busy(*args: object, **kwargs: object) -> None:
        raise DatabaseError("busy")

    monkeypatch.setattr(site.journal, "record_change", busy)
    status, answer = await save(site, ALL_ON)
    assert status == 200, answer
    assert (answer["offered"], answer["record_waiting"]) == ([], True)
    assert answer["journal_locked"] is False


async def test_another_server_holding_the_lease_is_said(tmp_path: Path, one_action: None) -> None:
    site = Site(tmp_path, lease=False)
    assert Lease(Database(tmp_path / DB_FILE), "another-server").acquire()
    status, answer = await save(site, ALL_ON)
    assert status == 200, answer
    assert (answer["offered"], answer["no_lease"]) == ([], True)
    assert offered(answer)["in_force"] is False


async def test_an_action_on_a_torrent_is_offered_and_says_when_a_person_is_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    register(monkeypatch, action(targets_torrent=True))
    status, answer = await save(Site(tmp_path), ALL_ON)
    assert status == 200, answer
    row = offered(answer)
    assert row["in_force"] is True
    assert row["sentence"] == (
        "A fixture action. A person has to confirm a change when the torrent is on a private "
        "tracker, or when MCParr can't tell whether the torrent's tracker is private."
    )


@pytest.mark.parametrize("owner", [None, "model"])
async def test_an_action_that_may_ask_a_person_says_when_in_both_places(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: str | None
) -> None:
    may_ask = replace(SET_MONITORED, plan_reasons=frozenset({PersonReason.NEW_NAME}))
    register(monkeypatch, action(), may_ask)
    kinds = {**FAKE_SERVICE_KINDS, "sonarr": KINDS["sonarr"]}
    writes: dict[str, Any] = {} if owner is None else {"confirmers": {may_ask.name: owner}}
    site = Site(tmp_path, kinds=kinds, instances=[ARR, SONARR], writes=writes)
    answer = await view(site)
    when = "when the change makes a new name in the app, such as a tag"
    shows = next(i for i in answer["instances"] if i["name"] == "shows")
    [row] = shows["actions"]
    assert (row["asks_anyway"], row["asks_a_person"]) == (when, owner is None)
    assert [choice["asks_anyway"] for choice in answer["confirmers"]] == [when]


# --- what cannot be read is not written over ------------------------------------------------------


@pytest.mark.parametrize(
    "writes",
    [
        ["keep me"],
        {"instances": ["keep me"]},
        {"instances": {"main": ["keep me"]}},
        {"instances": {"main": {"actions": ["keep me"]}}},
    ],
)
async def test_a_save_writes_over_nothing_it_cannot_read(
    tmp_path: Path, one_action: None, writes: object
) -> None:
    site = Site(tmp_path, writes=writes)
    before = (tmp_path / "config.yaml").read_bytes()
    status, answer = await save(site, ALL_ON)
    assert status == 400
    assert "cannot be read" in answer["error"]
    assert (tmp_path / "config.yaml").read_bytes() == before


async def test_each_number_is_told_with_what_is_taken_from_the_file(
    tmp_path: Path, one_action: None
) -> None:
    writes = {
        "limits": {
            "local": {"per_hour": "off", "per_day": "many"},
            "cooldown_minutes": "off",
            "pause_minutes": "soon",
        },
        "journal_retention_days": "long",
    }
    view_of = await view(Site(tmp_path, writes=writes))
    assert {e["key"]: e["in_force"] for e in view_of["limits"]} == {
        "local.per_hour": None,
        "local.per_day": 0,
        "preview_per_hour": 300,
        "cooldown_minutes": None,
        "pause_minutes": 1440,
        "preview_minutes": 5,
        "journal_retention_days": 3650,
    }


async def test_the_pause_after_a_restored_backup_is_said_with_its_end(
    tmp_path: Path, one_action: None
) -> None:
    site = Site(tmp_path)
    await switched_on(site)
    assert (await view(site))["paused_until"] is None
    (tmp_path / HEAD_FILE).unlink()
    site.journal.acknowledge_restore("owner")
    before = time.time()
    answer = await view(site)
    assert before + 3500 < answer["paused_until"] < time.time() + 3601
    # The Status answer gives the end of a message that has one, and of no other.
    site.health.set("fake:ends", Severity.WARNING, "ends", until=answer["paused_until"])
    site.health.set("fake:stays", Severity.WARNING, "stays")
    async with site.client() as c:
        found = (await c.get("/api/v1/system/status")).json()["health"]
    held = {m["key"]: m for m in found}
    assert held["fake:ends"]["until"] == answer["paused_until"]
    assert "until" not in held["fake:stays"]


# --- what the line on every page goes by --------------------------------------------------------


async def changes_on(site: Site) -> Any:
    async with site.client() as c:
        answer = await c.get("/api/v1/system/status")
        assert answer.status_code == 200, answer.text
        return answer.json()["changes"]


async def test_the_status_says_changes_are_on_only_while_one_is_offered(
    tmp_path: Path, one_action: None
) -> None:
    site = Site(tmp_path)
    assert await changes_on(site) is None
    # The switch alone, with no change under it, offers nothing.
    await save(site, {"enabled": True})
    assert await changes_on(site) is None
    await save(site, ALL_ON)
    assert await changes_on(site) == {"until": None, "seconds_left": None}
    await save(site, {"enabled": False})
    assert await changes_on(site) is None


async def test_the_status_gives_the_end_of_the_time(tmp_path: Path, one_action: None) -> None:
    site = Site(tmp_path)
    await save(site, {**ALL_ON, "duration": 3600})
    found = await changes_on(site)
    assert 3500 < found["seconds_left"] <= 3600
    assert abs(found["until"] - time.time() - 3600) < 100


@pytest.mark.parametrize("how", ["paused", "not read", "no server"])
async def test_the_status_says_nothing_where_a_change_cannot_be_made(
    tmp_path: Path, one_action: None, how: str
) -> None:
    site = Site(tmp_path)
    await save(site, ALL_ON)
    running = site.state.running
    assert running is not None
    now = running()

    def broken() -> page.Running:
        raise DatabaseError("made up")

    site.state.running = {
        "paused": lambda: now._replace(paused_until=time.time() + 60),
        "not read": broken,
        "no server": None,
    }[how]
    assert await changes_on(site) is None

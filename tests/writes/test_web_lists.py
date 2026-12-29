"""The lists of tags and containers on Settings, Changes: when the page is given them, what a save
of them writes, and what it refuses. Fixture actions stand for the ones that read them."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest
from fake_kinds import FAKE_SERVICE_KINDS
from test_service import ARR

from mcparr.kinds import KINDS
from mcparr.web import instances
from mcparr.writes.actions.sonarr import SET_MONITORED
from mcparr.writes.classes import Confirmer
from mcparr.writes.settings import Restarts, Tags
from mcparr.writes.spec import OwnerSetting
from writes.action_fixtures import action, register
from writes.test_web_changes import URL, save, view
from writes.web_rig import Site

pytestmark = pytest.mark.anyio

PROXY_URL = "http://proxy.example:2375"
MAIN = {**copy.deepcopy(ARR), "url": PROXY_URL}
SHOWS = {**copy.deepcopy(ARR), "name": "shows", "kind": "sonarr", "options": {}}
KINDS_USED = {**FAKE_SERVICE_KINDS, "sonarr": KINDS["sonarr"]}
TAGS = {"allowed": ["keep", "extra"], "protected": ["pinned"]}
BOXES = {"restartable": ["app", "other"], "safe_to_bounce": ["app"], "essential": ["core"]}
ALL = {
    "tags": {"allowed": ["new"], "protected": []},
    "containers": {"main": {"restartable": ["app"]}},
}


@pytest.fixture
def both(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fake app has a change of tags and a restart, Sonarr the change that ships."""
    register(
        monkeypatch,
        action(name="fakearr_tag", owner_settings=frozenset({OwnerSetting.TAGS})),
        action(name="fakearr_restart", owner_settings=frozenset({OwnerSetting.RESTARTS})),
        SET_MONITORED,
    )


def site_of(tmp_path: Path, **writes: Any) -> Site:
    return Site(tmp_path, kinds=KINDS_USED, instances=[MAIN, SHOWS], writes=writes)


def held(tmp_path: Path) -> bytes:
    return (tmp_path / "config.yaml").read_bytes()


async def test_with_the_actions_that_ship_the_page_has_no_list_and_takes_none(
    tmp_path: Path,
) -> None:
    site = Site(tmp_path, kinds=KINDS_USED, instances=[SHOWS], writes={"tags": TAGS})
    answer = await view(site)
    assert answer["has_actions"] is True
    assert not {"tags", "containers"} & set(answer)
    before = held(tmp_path)
    rows = site.rows()
    for changes in (
        {"tags": {"allowed": ["new"]}},
        {"containers": {"shows": {"restartable": ["app"]}}},
    ):
        status, refused = await save(site, changes)
        assert status == 400, refused
    assert held(tmp_path) == before
    assert site.rows() == rows


async def test_the_lists_are_given_as_written_for_the_apps_that_read_them(
    tmp_path: Path, both: None
) -> None:
    site = site_of(tmp_path, tags=TAGS, docker={"main": BOXES})
    answer = await view(site)
    assert answer["tags"] == {"apps": ["fakearr"], "readable": True, **TAGS}
    assert answer["containers"] == [
        {
            "name": "main",
            "label": "main",
            "app": "fakearr",
            "enabled": True,
            "readable": True,
            "proxy": ["proxy", "proxy.example"],
            "restart_actions": [],
            **BOXES,
        }
    ]


async def test_the_restarts_the_owner_may_give_to_the_assistant_are_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads = frozenset({OwnerSetting.RESTARTS})
    asks = {"confirmer": Confirmer.PERSON, "owner_may_delegate": True}
    register(
        monkeypatch,
        action(name="fakearr_restart", owner_settings=reads, **asks),
        action(name="fakearr_stop", owner_settings=reads),
        action(name="fakearr_tag", owner_settings=frozenset({OwnerSetting.TAGS}), **asks),
    )
    answer = await view(site_of(tmp_path))
    assert answer["containers"][0]["restart_actions"] == ["fakearr_restart"]


async def test_a_list_no_app_here_reads_is_not_given(tmp_path: Path, both: None) -> None:
    site = Site(tmp_path, kinds=KINDS_USED, instances=[SHOWS])
    assert not {"tags", "containers"} & set(await view(site))


async def test_lists_are_written_put_in_force_and_recorded_and_the_rest_is_kept(
    tmp_path: Path, both: None
) -> None:
    writes = {
        "enabled": True,
        "limits": {"local": {"per_day": 5}},
        "instances": {"main": {"external": True, "actions": {"a_later_one": True}}},
        "docker": {"shows": {"essential": ["kept"]}},
        "person_clients": ["example-client"],
    }
    site = site_of(tmp_path, **writes)
    file_before, rows = site.config(), site.rows()
    status, answer = await save(
        site,
        {
            "tags": {"allowed": ["b", "a", "b"], "protected": ["pinned"]},
            "containers": {
                "main": {"restartable": ["app", "core"], "safe_to_bounce": ["app"]},
            },
        },
    )
    assert status == 200, answer
    written = site.config()
    assert written["writes"] == {
        **writes,
        "tags": {"allowed": ["b", "a"], "protected": ["pinned"]},
        "docker": {
            "shows": {"essential": ["kept"]},
            "main": {"restartable": ["app", "core"], "safe_to_bounce": ["app"]},
        },
    }
    assert written["server"] == file_before["server"]
    assert [(i["name"], i["url"]) for i in written["instances"]] == [
        (i["name"], i["url"]) for i in file_before["instances"]
    ]
    assert answer["tags"]["allowed"] == ["b", "a"]
    assert answer["containers"][0]["restartable"] == ["app", "core"]
    in_force = site.service.runtime.writes
    assert in_force.tags == Tags(frozenset({"a", "b"}), frozenset({"pinned"}))
    assert in_force.docker["main"].safe_to_bounce == {"app"}
    assert len(site.rows()) == len(rows) + 1
    row = site.rows()[-1]
    assert (row["event"], row["client"], row["detail"]) == ("config", "admin", "source: web")
    for part in (
        "writes.tags.allowed: not set -> a, b",
        "writes.tags.protected: not set -> pinned",
        "writes.docker.main.restartable: not set -> app, core",
        "writes.docker.main.safe_to_bounce: not set -> app",
    ):
        assert part in str(row["plan"]).replace("['", "").replace("', '", ", ").replace("']", "")


async def test_an_empty_list_is_written_over_one_and_not_added_where_there_is_none(
    tmp_path: Path, both: None
) -> None:
    site = site_of(tmp_path)
    rows = site.rows()
    nothing = {
        "tags": {"allowed": [], "protected": []},
        "containers": {"main": {"restartable": [], "essential": []}},
    }
    status, answer = await save(site, nothing)
    assert status == 200, answer
    assert "writes" not in site.config()
    assert site.rows() == rows
    status, _ = await save(site, ALL)
    assert status == 200
    status, answer = await save(site, nothing)
    assert status == 200, answer
    assert site.config()["writes"] == {
        "tags": {"allowed": []},
        "docker": {"main": {"restartable": []}},
    }
    assert site.service.runtime.writes.tags == Tags()
    assert site.service.runtime.writes.docker["main"] == Restarts()


@pytest.mark.parametrize(
    ("changes", "field", "why"),
    [
        ({"tags": {"allowed": "keep"}}, "tags.allowed", "not a list of names"),
        ({"tags": {"protected": None}}, "tags.protected", "not a list of names"),
        ({"tags": {"allowed": [1]}}, "tags.allowed", "empty or not text"),
        ({"tags": {"allowed": [""]}}, "tags.allowed", "empty or not text"),
        ({"tags": {"allowed": ["a" * 101]}}, "tags.allowed", "longer than 100 characters"),
        ({"tags": {"allowed": ["a\u200bb"]}}, "tags.allowed", "has a hidden character"),
        ({"tags": {"allowed": ["a"] * 201}}, "tags.allowed", "more than 200 names"),
        (
            {"containers": {"main": {"restartable": ["two words"]}}},
            "containers.main.restartable",
            "is not a container name",
        ),
        (
            {"containers": {"main": {"safe_to_bounce": ["-app"]}}},
            "containers.main.safe_to_bounce",
            "is not a container name",
        ),
        (
            {"containers": {"main": {"essential": ["a/b"]}}},
            "containers.main.essential",
            "is not a container name",
        ),
        (
            {"containers": {"main": {"restartable": ["Proxy"]}}},
            "containers.main.restartable",
            "this instance's own proxy is never restarted",
        ),
        (
            {"containers": {"main": {"safe_to_bounce": ["proxy.example"]}}},
            "containers.main.safe_to_bounce",
            "this instance's own proxy is never restarted",
        ),
    ],
)
async def test_a_list_that_cannot_be_read_is_refused_at_its_field(
    tmp_path: Path, both: None, changes: dict[str, Any], field: str, why: str
) -> None:
    site = site_of(tmp_path, tags=TAGS, docker={"main": BOXES})
    before = held(tmp_path)
    rows = site.rows()
    # A good list beside it is not written either.
    changes = copy.deepcopy(changes)
    changes.setdefault("tags", {}).setdefault("protected", ["other"])
    status, answer = await save(site, changes)
    assert status == 400, answer
    assert answer["field"] == field
    assert why in answer["error"]
    assert answer["error"].startswith("writes.")
    assert held(tmp_path) == before
    assert site.rows() == rows


async def test_an_essential_container_may_be_the_proxy(tmp_path: Path, both: None) -> None:
    site = site_of(tmp_path)
    status, answer = await save(site, {"containers": {"main": {"essential": ["proxy"]}}})
    assert status == 200, answer


async def test_a_proxy_already_listed_holds_up_no_save(tmp_path: Path, both: None) -> None:
    site = site_of(tmp_path, docker={"main": {"restartable": ["proxy"]}})
    status, answer = await save(site, {"containers": {"main": {"restartable": ["proxy", "app"]}}})
    assert status == 200, answer
    assert site.service.runtime.writes.docker["main"].restartable == {"app"}


@pytest.mark.parametrize(
    "changes",
    [
        {"tags": ["keep"]},
        {"tags": {"other": []}},
        {"containers": []},
        {"containers": {"shows": {"restartable": ["app"]}}},
        {"containers": {"gone": {"restartable": ["app"]}}},
        {"containers": {"main": ["app"]}},
        {"containers": {"main": {"other": []}}},
    ],
)
async def test_a_list_the_page_does_not_offer_is_refused(
    tmp_path: Path, both: None, changes: object
) -> None:
    site = site_of(tmp_path)
    before = held(tmp_path)
    rows = site.rows()
    status, answer = await save(site, changes)
    assert status == 400, answer
    assert held(tmp_path) == before
    assert site.rows() == rows


@pytest.mark.parametrize(
    "tags",
    [
        ["keep"],
        {"allowed": ["keep"], "protected": "pinned"},
        {"allowed": [1], "protected": []},
        {"allowed": [], "later": []},
    ],
)
async def test_tags_that_cannot_be_read_are_said_and_not_written_over(
    tmp_path: Path, both: None, tags: object
) -> None:
    site = site_of(tmp_path, tags=tags)
    answer = await view(site)
    assert answer["tags"] == {
        "apps": ["fakearr"],
        "readable": False,
        "allowed": [],
        "protected": [],
    }
    before = held(tmp_path)
    rows = site.rows()
    status, refused = await save(site, {"tags": {"protected": []}})
    assert status == 400, refused
    assert "cannot be read" in refused["error"]
    assert held(tmp_path) == before
    assert site.rows() == rows
    # The other lists are still the owner's to set.
    status, answer = await save(site, {"containers": {"main": {"restartable": ["app"]}}})
    assert status == 200, answer
    assert site.config()["writes"]["tags"] == tags


@pytest.mark.parametrize(
    "docker",
    [
        ["keep"],
        {"main": ["keep"]},
        {"main": {"restartable": ["app"], "essential": "core"}},
        {"main": {"later": []}},
    ],
)
async def test_containers_that_cannot_be_read_are_said_and_not_written_over(
    tmp_path: Path, both: None, docker: object
) -> None:
    site = site_of(tmp_path, docker=docker)
    row = (await view(site))["containers"][0]
    assert row["readable"] is False
    assert (row["restartable"], row["safe_to_bounce"], row["essential"]) == ([], [], [])
    before = held(tmp_path)
    rows = site.rows()
    status, refused = await save(site, {"containers": {"main": {"essential": []}}})
    assert status == 400, refused
    assert "cannot be read" in refused["error"]
    assert held(tmp_path) == before
    assert site.rows() == rows


async def test_a_page_behind_another_save_is_refused(tmp_path: Path, both: None) -> None:
    site = site_of(tmp_path)
    rows = site.rows()
    seen = (await view(site))["revision"]
    status, _ = await save(site, {"tags": {"protected": ["first"]}}, revision=seen)
    assert status == 200
    status, _ = await save(site, {"tags": {"protected": ["second"]}}, revision=seen)
    assert status == 409
    assert site.config()["writes"] == {"tags": {"protected": ["first"]}}
    assert len(site.rows()) == len(rows) + 1


async def test_as_many_names_as_the_reader_takes_are_saved_and_recorded(
    tmp_path: Path, both: None
) -> None:
    site = site_of(tmp_path)
    rows = site.rows()
    names = [f"{number:03}-" + "x" * 96 for number in range(200)]
    status, answer = await save(site, {"tags": {"allowed": names}})
    assert status == 200, answer
    assert answer["record_waiting"] is False
    assert len(site.rows()) == len(rows) + 1
    assert (await view(site))["tags"]["allowed"] == names


async def test_a_file_that_cannot_be_written_is_said_and_stays(
    tmp_path: Path, both: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = site_of(tmp_path, tags=TAGS)
    before = held(tmp_path)

    def read_only(*_: object) -> None:
        raise PermissionError("read-only")

    monkeypatch.setattr(instances, "write_atomic", read_only)
    status, answer = await save(site, ALL)
    assert status == 500, answer
    assert "could not be written: PermissionError" in answer["error"]
    assert held(tmp_path) == before


async def test_a_file_that_cannot_be_read_takes_no_list(tmp_path: Path, both: None) -> None:
    site = site_of(tmp_path)
    revision, rows = (await view(site))["revision"], site.rows()
    (tmp_path / "config.yaml").write_text("writes: [", encoding="utf-8")
    answer = await view(site)
    assert answer["revision"] is None
    assert not {"tags", "containers"} & set(answer)
    async with site.client() as c:
        put = await c.put(URL, json={"revision": revision, "changes": ALL})
    assert put.status_code >= 400, put.text
    assert held(tmp_path) == b"writes: ["
    assert site.rows() == rows

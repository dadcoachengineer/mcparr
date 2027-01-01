"""The lists of tags and containers on Settings, Changes: when the page is given them, what a save
of them writes, and what it refuses. Fixture actions stand for the ones that read them."""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from fake_kinds import FAKE_SERVICE_KINDS
from test_service import ARR

from mcparr.kinds import KINDS
from mcparr.runtime import carry_changed
from mcparr.web import instances
from mcparr.writes.actions.sonarr import SET_MONITORED
from mcparr.writes.classes import Confirmer
from mcparr.writes.settings import Restarts, Tags, name_list_fault, resolve, visible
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


async def test_with_seerr_alone_the_shipped_actions_give_no_list_and_take_none(
    tmp_path: Path,
) -> None:
    seerr = {
        "name": "asks",
        "kind": "seerr",
        "url": "http://192.0.2.12:5055",
        "credential": {"api_key": {"env": "ARR_KEY"}},
    }
    kinds = {**KINDS_USED, "seerr": KINDS["seerr"]}
    site = Site(tmp_path, kinds=kinds, instances=[seerr], writes={"tags": TAGS})
    answer = await view(site)
    assert answer["has_actions"] is True
    assert not {"tags", "containers"} & set(answer)
    before = held(tmp_path)
    rows = site.rows()
    for changes in (
        {"tags": {"allowed": ["new"]}},
        {"containers": {"asks": {"restartable": ["app"]}}},
    ):
        status, refused = await save(site, changes)
        assert status == 400, refused
    assert held(tmp_path) == before
    assert site.rows() == rows


# Every change that reads the tag lists: the page asks whether one of them is on.
TAG_CHANGES = [
    "qbittorrent_change_tags",
    "sonarr_change_tags",
    "sonarr_create_tag",
    "radarr_change_tags",
    "radarr_create_tag",
    "lidarr_change_tags",
    "lidarr_create_tag",
]


@pytest.mark.parametrize(
    ("kind", "app", "port"),
    [("sonarr", "Sonarr", 8989), ("radarr", "Radarr", 7878), ("lidarr", "Lidarr", 8686)],
)
async def test_with_an_arr_alone_the_shipped_actions_give_the_tag_lists_and_take_them(
    tmp_path: Path, kind: str, app: str, port: int
) -> None:
    arr = {
        "name": "shows",
        "kind": kind,
        "url": f"http://192.0.2.10:{port}",
        "credential": {"api_key": {"env": "ARR_KEY"}},
    }
    site = Site(tmp_path, kinds={**KINDS_USED, kind: KINDS[kind]}, instances=[arr])
    answer = await view(site)
    assert answer["tags"] == {
        "apps": [app],
        "actions": TAG_CHANGES,
        "readable": True,
        "allowed": [],
        "protected": [],
        "refused": [],
    }
    assert "containers" not in answer
    status, answer = await save(site, {"tags": {"allowed": ["reviewed"]}})
    assert status == 200, answer
    assert site.service.runtime.writes.tags == Tags(frozenset({"reviewed"}))


async def test_with_qbittorrent_the_shipped_actions_give_the_tag_lists_and_take_them(
    tmp_path: Path,
) -> None:
    qbit = {
        "name": "qbit",
        "kind": "qbittorrent",
        "url": "http://192.0.2.10:8080",
        "credential": {"api_key": {"env": "ARR_KEY"}},
    }
    kinds = {**KINDS_USED, "qbittorrent": KINDS["qbittorrent"]}
    site = Site(tmp_path, kinds=kinds, instances=[qbit])
    answer = await view(site)
    assert answer["tags"] == {
        "apps": ["qBittorrent"],
        "actions": TAG_CHANGES,
        "readable": True,
        "allowed": [],
        "protected": [],
        "refused": [],
    }
    assert "containers" not in answer
    status, answer = await save(site, {"tags": {"allowed": ["reviewed"]}})
    assert status == 200, answer
    assert site.service.runtime.writes.tags == Tags(frozenset({"reviewed"}))


async def test_with_docker_the_shipped_actions_give_the_container_lists_and_take_them(
    tmp_path: Path,
) -> None:
    docker = {"name": "dock", "kind": "docker", "url": "http://192.0.2.11:2375"}
    kinds = {**KINDS_USED, "docker": KINDS["docker"]}
    site = Site(tmp_path, kinds=kinds, instances=[docker])
    answer = await view(site)
    (containers,) = answer["containers"]
    assert containers["actions"] == containers["restart_actions"] == ["docker_restart_container"]
    assert "tags" not in answer
    status, answer = await save(site, {"containers": {"dock": {"restartable": ["player"]}}})
    assert status == 200, answer
    assert site.service.runtime.writes.docker["dock"].restartable == {"player"}


async def test_the_page_is_told_which_tag_stops_the_changes(tmp_path: Path) -> None:
    qbit = {
        "name": "qbit",
        "kind": "qbittorrent",
        "url": "http://192.0.2.10:8080",
        "credential": {"api_key": {"env": "ARR_KEY"}},
    }
    kinds = {**KINDS_USED, "qbittorrent": KINDS["qbittorrent"]}
    tags = {"protected": ["kept", "\u2764\ufe0f"]}
    site = Site(tmp_path, kinds=kinds, instances=[qbit], writes={"tags": tags})
    answer = await view(site)
    assert answer["tags"]["readable"] is False
    assert (
        "writes.tags.protected: '\u2764\\uFE0F' has a hidden character, U+FE0F, at position 2"
        in answer["problems"]
    )


def with_a_login(tmp_path: Path, **writes: Any) -> Site:
    """A site with an app whose user name and password MCParr stores."""
    qbit = {
        "name": "qbit",
        "kind": "qbittorrent",
        "url": "http://192.0.2.10:8080",
        "credential": {"username": {"env": "QB_USER"}, "password": {"env": "QB_PASS"}},
    }
    docker = {"name": "dock", "kind": "docker", "url": "http://192.0.2.11:2375"}
    kinds = {**KINDS_USED, "qbittorrent": KINDS["qbittorrent"], "docker": KINDS["docker"]}
    env = {"QB_USER": "exname", "QB_PASS": "fake-qb-password-0000"}
    return Site(tmp_path, kinds=kinds, instances=[qbit, docker], env=env, writes=writes)


async def test_a_saved_name_with_a_stored_user_name_is_warned_of(tmp_path: Path) -> None:
    site = with_a_login(
        tmp_path,
        tags={"allowed": ["exname-test", "reviewed"]},
        docker={"dock": {"restartable": ["exname_app", "player"]}},
    )
    answer = await view(site)
    assert answer["tags"]["refused"] == ["exname-test"]
    assert answer["containers"][0]["refused"] == ["exname_app"]


async def test_the_warning_comes_with_the_save_and_follows_the_stored_name(
    tmp_path: Path,
) -> None:
    site = with_a_login(tmp_path)
    assert (await view(site))["tags"]["refused"] == []
    status, answer = await save(site, {"tags": {"allowed": ["exname-test", "othername"]}})
    assert status == 200, answer
    assert answer["tags"]["refused"] == ["exname-test"]
    site.env["QB_USER"] = "othername"
    # As a running server reloads: the old name is still held for a while.
    site.service.use(carry_changed(site.service.runtime, site.load()))
    assert (await view(site))["tags"]["refused"] == ["exname-test", "othername"]


@pytest.mark.parametrize(
    ("apps", "warned"),
    [
        (["sonarr"], ["Exname-picks"]),
        (["qbittorrent"], []),
        (["qbittorrent", "sonarr"], ["Exname-picks"]),
    ],
)
async def test_a_tag_is_also_read_in_lower_case_where_an_app_stores_it_so(
    tmp_path: Path, apps: list[str], warned: list[str]
) -> None:
    login = {"username": {"env": "QB_USER"}, "password": {"env": "QB_PASS"}}
    every = {
        "qbittorrent": {"url": "http://192.0.2.10:8080", "credential": login},
        "sonarr": {"url": "http://192.0.2.10:8989", "credential": {"api_key": {"env": "ARR_KEY"}}},
    }
    instances: list[dict[str, Any]] = [{"name": kind, "kind": kind, **every[kind]} for kind in apps]
    if "qbittorrent" not in apps:  # Sonarr has no user name: another app holds it.
        other = {"url": "http://192.0.2.11:8080", "credential": login}
        instances.append({"name": "other", "kind": "transmission", **other})
    kinds = {**KINDS_USED, **{i["kind"]: KINDS[i["kind"]] for i in instances}}
    env = {"QB_USER": "exname", "QB_PASS": "fake-qb-password-0000"}
    site = Site(
        tmp_path,
        kinds=kinds,
        instances=instances,
        env=env,
        writes={"tags": {"allowed": ["Exname-picks", "Reviewed"]}},
    )
    assert (await view(site))["tags"]["refused"] == warned


async def test_no_warning_answers_a_guess_of_a_password(tmp_path: Path) -> None:
    site = with_a_login(tmp_path)
    status, answer = await save(site, {"tags": {"allowed": ["fake-qb-password-0000"]}})
    assert status == 200, answer
    assert answer["tags"]["refused"] == []


async def test_no_warning_of_a_user_name_that_is_also_a_password(tmp_path: Path) -> None:
    site = with_a_login(tmp_path, tags={"allowed": ["exname-test"]})
    assert (await view(site))["tags"]["refused"] == ["exname-test"]
    site.env["QB_PASS"] = "exname"
    await site.reload()
    assert (await view(site))["tags"]["refused"] == []


async def test_the_warning_holds_nothing_stored_beyond_what_was_typed(tmp_path: Path) -> None:
    site = with_a_login(tmp_path, tags={"allowed": ["EXNAME-test"]})
    answer = await view(site)
    assert answer["tags"]["refused"] == ["EXNAME-test"]
    said = json.dumps(answer)
    assert "exname" not in said
    assert "fake-qb-password-0000" not in said


async def test_the_lists_are_given_as_written_for_the_apps_that_read_them(
    tmp_path: Path, both: None
) -> None:
    site = site_of(tmp_path, tags=TAGS, docker={"main": BOXES})
    answer = await view(site)
    assert answer["tags"] == {
        "apps": ["fakearr"],
        "actions": ["fakearr_tag"],
        "readable": True,
        **TAGS,
        "refused": [],
    }
    assert answer["containers"] == [
        {
            "name": "main",
            "label": "main",
            "app": "fakearr",
            "enabled": True,
            "readable": True,
            "proxy": ["proxy", "proxy.example"],
            "actions": ["fakearr_restart"],
            "restart_actions": [],
            **BOXES,
            "media": [],
            "media_broken": [],
            "refused": [],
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
        "writes.tags.allowed: added a, b",
        "writes.tags.protected: added pinned",
        "writes.docker.main.restartable: added app, core",
        "writes.docker.main.safe_to_bounce: added app",
    ):
        assert part in str(row["plan"]).split("; ")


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
        "actions": ["fakearr_tag"],
        "readable": False,
        "allowed": [],
        "protected": [],
        "refused": [],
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
    assert _listed(_plans(site, len(rows)), "writes.tags.allowed: added ") == names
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


# --- one reading of a name, for the file, the server and the page ---------------------------------

# The same table the browser tests type into the page (ui/e2e/changes-lists.spec.ts).
ODD = json.loads(
    (Path(__file__).parents[2] / "ui" / "e2e" / "odd-names.json").read_text(encoding="utf-8")
)


@pytest.mark.parametrize("case", ODD["names"], ids=lambda case: ascii(case["line"]))
def test_the_reader_takes_a_name_only_as_it_reads(case: dict[str, Any]) -> None:
    for containers in (False, True):
        taken = case["taken"] and not (containers and not case["sent"].isascii())
        if not (containers and " " in case["sent"]):
            assert (name_list_fault([case["sent"]], containers=containers) is None) is taken
    # In the file the name is as typed, spaces and all.
    exact = case["taken"] and case["line"] == case["sent"]
    assert (name_list_fault([case["line"]], containers=False) is None) is exact


@pytest.mark.parametrize("odd", ["pinned ", " pinned", "pinned\u3164", "pinned\ufe0f"])
def test_a_list_with_a_name_that_does_not_read_as_it_looks_fails_closed(odd: str) -> None:
    found = resolve(
        {
            "tags": {"allowed": ["pinned", odd], "protected": ["kept", odd]},
            "docker": {"main": {"restartable": ["app"], "essential": [odd]}},
            "person_clients": [odd],
        }
    )
    assert found.tags == Tags(protected=None)
    assert found.docker["main"] == Restarts()
    assert found.person_clients == frozenset()
    why = "has a space at its start or end" if odd != odd.strip() else "has a hidden character"
    for path in ("writes.tags.allowed", "writes.tags.protected", "writes.docker.main.essential"):
        (problem,) = [p for p in found.problems if p.startswith(f"{path}:")]
        assert why in problem
        # The name is there to be found, with the character that does not show written out.
        assert visible(odd) in problem
        assert odd == odd.strip() or odd.strip() in problem
        # Where in the name it stands: an emoji's mark cannot be seen.
        if odd == odd.strip():
            assert f"U+{ord(odd[-1]):04X}, at position {len(odd)}" in problem


async def test_the_page_is_told_how_two_names_are_compared(tmp_path: Path, both: None) -> None:
    fold = (await view(site_of(tmp_path)))["fold"]
    for code in range(sys.maxunicode + 1):
        char = chr(code)
        assert fold.get(char, char) == char.casefold()


@pytest.mark.parametrize("pair", ODD["pairs"], ids=lambda pair: ascii(pair["allowed"]))
def test_the_pairs_of_the_table_are_the_same_name_as_it_says(pair: dict[str, Any]) -> None:
    one, other = pair["allowed"], pair["protected"]
    assert (one.casefold() == other.casefold()) is pair["same"]
    # The part of the table that the browser tests give the page is the server's.
    for char in one + other:
        assert ODD["fold"].get(char, char) == char.casefold()


async def test_the_page_is_given_no_list_of_a_name_that_does_not_read(
    tmp_path: Path, both: None
) -> None:
    site = site_of(tmp_path, tags={"protected": ["pinned "]})
    answer = await view(site)
    assert answer["tags"]["readable"] is False
    assert answer["tags"]["protected"] == []
    assert any("has a space at its start or end" in one for one in answer["problems"])


async def test_where_the_whole_section_cannot_be_read_the_lists_are_not_shown_empty(
    tmp_path: Path, both: None
) -> None:
    site = Site(tmp_path, kinds=KINDS_USED, instances=[MAIN, SHOWS])
    document = site.config()
    document["writes"] = True
    (tmp_path / "config.yaml").write_text(json.dumps(document), encoding="utf-8")
    await site.reload()
    answer = await view(site)
    assert answer["tags"]["readable"] is False
    assert answer["containers"][0]["readable"] is False


# --- the record of a long list ---------------------------------------------------------------


def _plans(site: Site, after: int) -> list[str]:
    return [item for row in site.rows()[after:] for item in str(row["plan"]).split("; ")]


def _listed(items: list[str], lead: str) -> list[str]:
    return [
        name for item in items if item.startswith(lead) for name in item[len(lead) :].split(", ")
    ]


async def test_one_name_more_on_a_long_list_and_one_fewer_are_each_named(
    tmp_path: Path, both: None
) -> None:
    many = [f"a-name-of-some-length-{n:03}" for n in range(60)]
    site = site_of(tmp_path, tags={"protected": [*many]}, docker={"main": {"essential": [*many]}})
    before = len(site.rows())
    status, answer = await save(
        site,
        {
            "tags": {"protected": [*many[:30], *many[31:], "zz-newly-added"]},
            "containers": {"main": {"essential": many[:59]}},
        },
    )
    assert status == 200, answer
    assert _plans(site, before) == [
        f"writes.docker.main.essential: removed {many[59]}",
        "writes.tags.protected: added zz-newly-added",
        f"writes.tags.protected: removed {many[30]}",
    ]


async def test_the_largest_save_names_every_name(tmp_path: Path, both: None) -> None:
    def names(lead: str, count: int) -> list[str]:
        return [f"{lead}{n:03}".ljust(100, "x") for n in range(count)]

    old, new = names("o", 140), names("n", 140)
    boxes, essential = names("c", 140), names("e", 140)
    site = site_of(tmp_path, tags={"allowed": [*old], "protected": [*old]})
    before = len(site.rows())
    # Close to the most a request may be (64 KiB).
    changes = {
        "tags": {"allowed": new, "protected": new},
        "containers": {"main": {"restartable": boxes, "essential": essential}},
    }
    assert 55_000 < len(json.dumps(changes)) < 64_000
    status, answer = await save(site, changes)
    assert status == 200, answer
    items = _plans(site, before)
    for key in ("tags.allowed", "tags.protected"):
        assert _listed(items, f"writes.{key}: added ") == new
        assert _listed(items, f"writes.{key}: removed ") == old
    assert _listed(items, "writes.docker.main.restartable: added ") == boxes
    assert _listed(items, "writes.docker.main.essential: added ") == essential
    assert all(len(str(row["plan"])) < 4000 for row in site.rows()[before:])
    assert not any("[cut" in item for item in items)
    assert answer["record_waiting"] is False
    assert site.service.change_log is not None
    assert site.service.change_log.holds(site.service.runtime.writes)


@pytest.mark.parametrize(
    ("name", "seen"),
    [
        ("pinned", "pinned"),
        ("\u2764\ufe0f", "\u2764\\uFE0F"),
        ("a\U000e0100", "a\\U000E0100"),
        ("caf\u00e9\u200b", "caf\u00e9\\u200B"),
    ],
)
def test_a_name_is_shown_with_what_cannot_be_seen_written_out(name: str, seen: str) -> None:
    assert visible(name) == seen

"""``writes.docker.<instance>.media_servers``: how it is read, what a save on the Changes page
writes of it, and what a rename or a delete of an instance does to it."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest

from mcparr.config import Instance
from mcparr.kinds import KINDS
from mcparr.writes.settings import TARGET_KEY, Restarts, drop_instance, lists_of, resolve
from writes.test_web_changes import save, view
from writes.web_rig import Site

pytestmark = pytest.mark.anyio

USED = KINDS
DOCK: dict[str, Any] = {"kind": "docker", "name": "dock", "url": "http://192.0.2.20:2375"}


def server(kind: str, name: str, port: int = 8096, **changed: Any) -> dict[str, Any]:
    part = "token" if kind == "plex" else "api_key"
    return {
        "kind": kind,
        "name": name,
        "url": f"http://192.0.2.30:{port}",
        "credential": {part: {"env": "ARR_KEY"}},
        **changed,
    }


TV = server("plex", "tv", 32400)
FILMS = server("jellyfin", "films")
OFF = server("emby", "attic", 8097, enabled=False)
LISTS = {"restartable": ["player", "second", "third"]}


def writes(ties: Any = None, **lists: Any) -> dict[str, Any]:
    entry = {**LISTS, **lists}
    if ties is not None:
        entry["media_servers"] = ties
    return {"docker": {"dock": entry}}


def site_of(tmp_path: Path, ties: Any = None, *extra: dict[str, Any], **lists: Any) -> Site:
    return Site(
        tmp_path,
        kinds=USED,
        instances=[DOCK, *(extra or (TV, FILMS, OFF))],
        writes=writes(ties, **lists),
    )


def ties(site: Site) -> Any:
    return site.config()["writes"]["docker"]["dock"].get("media_servers")


# --- the file ------------------------------------------------------------------------------------


def instances(*entries: dict[str, Any]) -> list[Instance]:
    return [Instance.model_validate(entry) for entry in entries]


def test_a_tie_is_read_with_a_null_kept() -> None:
    found = resolve(writes({"player": "tv", "second": None}), instances(DOCK, TV))
    assert dict(found.docker["dock"].media) == {"player": "tv", "second": None}
    assert found.docker["dock"].restartable == frozenset(LISTS["restartable"])


@pytest.mark.parametrize("value", [None, {}])
def test_no_ties_are_no_ties(value: Any) -> None:
    section = writes()
    section["docker"]["dock"]["media_servers"] = value
    found = resolve(section, instances(DOCK, TV))
    assert dict(found.docker["dock"].media) == {}
    assert found.problems == ()
    assert not any("media_servers" in key for key in found.policy())


@pytest.mark.parametrize("value", ["tv", ["player"], {"player": 1}, {"no good": "tv"}, {7: "tv"}])
def test_ties_that_cannot_be_read_hold_every_restart(value: Any) -> None:
    section = writes(value)
    found = resolve(section, instances(DOCK, TV))
    restarts = found.docker["dock"]
    assert restarts.restartable == frozenset()
    assert restarts.faults == (("writes.docker.dock.media_servers", None),)
    assert (
        lists_of(section["docker"]["dock"], ("restartable", "safe_to_bounce", "essential")) is None
    )
    assert any(p.startswith("writes.docker.dock.media_servers: ") for p in found.problems)


@pytest.mark.parametrize("value", [None, "gone", "dock"])
def test_a_tie_to_no_media_server_is_a_problem(value: str | None) -> None:
    found = resolve(writes({"player": value}), instances(DOCK, TV))
    assert found.problems == (
        "writes.docker.dock.media_servers.player: no Plex, Jellyfin or Emby instance of this "
        "name, so it is not restarted",
    )


@pytest.mark.parametrize("name", ["Player", "playr"])
def test_a_tie_of_a_container_that_may_not_be_restarted_is_a_problem(name: str) -> None:
    found = resolve(writes({name: "tv"}), instances(DOCK, TV))
    assert found.problems == (
        f"writes.docker.dock.media_servers.{name}: no container of this name is under May be "
        "restarted",
    )


def test_a_tie_makes_nothing_restartable() -> None:
    found = resolve(writes({"extra": "tv"}), instances(DOCK, TV))
    assert "extra" not in found.docker["dock"].restartable


def test_the_record_holds_each_tie_and_the_address_it_stood_for() -> None:
    section = {"docker": {"dock": {"media_servers": {"player": "tv", "second": None}}}}
    found = resolve(section, instances(DOCK, TV)).policy()
    assert found["writes.docker.dock.media_servers.player"] == "tv"
    assert found["writes.docker.dock.media_servers.second"] == "no instance"
    assert f"{TARGET_KEY}tv" in found
    assert f"{TARGET_KEY}dock" in found
    moved = resolve(section, instances(DOCK, server("plex", "tv", 1))).policy()
    assert moved[f"{TARGET_KEY}tv"] != found[f"{TARGET_KEY}tv"]


def test_a_value_that_is_no_name_is_not_written_down() -> None:
    found = resolve(writes({"player": "http://user:fake-password-0000@192.0.2.9"}), None)
    assert "fake-password" not in str(found.policy())
    said = resolve(writes({"player": "fake-password-0000 x"}), instances(DOCK, TV))
    assert "fake-password" not in " ".join(said.problems)


def test_a_dropped_media_server_leaves_its_ties_to_nothing() -> None:
    section = writes({"player": "tv", "second": "films"})
    left = drop_instance(copy.deepcopy(section), "tv")
    assert left == writes({"player": None, "second": "films"})
    assert drop_instance(section, "tv", renamed_to="shows") == writes(
        {"player": "shows", "second": "films"}
    )
    assert resolve(left, instances(DOCK, TV)).docker["dock"] != Restarts()


# --- the page ------------------------------------------------------------------------------------


async def test_the_page_has_a_row_for_each_media_server(tmp_path: Path) -> None:
    site = site_of(tmp_path, {"player": "tv", "second": "tv", "third": "gone"})
    (one,) = (await view(site))["containers"]
    assert one["media"] == [
        {"name": "tv", "label": "tv", "enabled": True, "containers": ["player", "second"]},
        {"name": "films", "label": "films", "enabled": True, "containers": []},
        {"name": "attic", "label": "attic", "enabled": False, "containers": []},
    ]
    assert one["media_broken"] == ["third"]


async def test_a_save_writes_the_map_by_container_and_records_it(tmp_path: Path) -> None:
    site = site_of(tmp_path)
    before = len(site.rows())
    status, answer = await save(
        site,
        {"containers": {"dock": {"media_servers": {"tv": ["player", "second"]}}}},
    )
    assert status == 200, answer
    assert ties(site) == {"player": "tv", "second": "tv"}
    said = "; ".join(str(row["plan"]) for row in site.rows()[before:])
    assert "writes.docker.dock.media_servers.player: not set -> tv" in said


async def test_a_container_moves_from_one_row_to_another_in_one_save(tmp_path: Path) -> None:
    site = site_of(tmp_path, {"player": "tv", "second": "tv"})
    status, answer = await save(
        site,
        {"containers": {"dock": {"media_servers": {"tv": ["second"], "films": ["player"]}}}},
    )
    assert status == 200, answer
    assert ties(site) == {"player": "films", "second": "tv"}


@pytest.mark.parametrize(
    "rows",
    [{"films": ["player"]}, {"films": ["second"], "attic": ["second"]}],
)
async def test_one_container_in_two_rows_is_refused(
    tmp_path: Path, rows: dict[str, list[str]]
) -> None:
    site = site_of(tmp_path, {"player": "tv"})
    status, answer = await save(site, {"containers": {"dock": {"media_servers": rows}}})
    assert status == 400, answer
    assert answer["field"] == f"containers.dock.media_servers.{list(rows)[-1]}"
    assert "is under another server too" in answer["error"]
    assert ties(site) == {"player": "tv"}


async def test_the_last_tie_can_be_taken_out(tmp_path: Path) -> None:
    site = Site(
        tmp_path,
        kinds=USED,
        instances=[DOCK, TV],
        writes={"docker": {"dock": {"media_servers": {"player": "tv"}}}},
    )
    status, answer = await save(site, {"containers": {"dock": {"media_servers": {"tv": []}}}})
    assert status == 200, answer
    assert "docker" not in site.config().get("writes", {})


async def test_a_broken_tie_stays_until_it_is_cleared(tmp_path: Path) -> None:
    site = site_of(tmp_path, {"player": "gone", "second": None, "third": "tv"})
    # Another save leaves them.
    status, answer = await save(
        site, {"containers": {"dock": {"restartable": ["player"], "media_servers": {"films": []}}}}
    )
    assert status == 200, answer
    assert ties(site) == {"player": "gone", "second": None, "third": "tv"}
    status, answer = await save(site, {"containers": {"dock": {"media_servers": {"": []}}}})
    assert status == 200, answer
    assert ties(site) == {"player": "gone", "second": None, "third": "tv"}
    # Only a broken tie that is named goes: a tie to a server that is there does not.
    status, answer = await save(
        site, {"containers": {"dock": {"media_servers": {"": ["player", "third", "other"]}}}}
    )
    assert status == 200, answer
    assert ties(site) == {"second": None, "third": "tv"}


async def test_a_broken_tie_is_replaced_by_a_row(tmp_path: Path) -> None:
    site = site_of(tmp_path, {"player": None})
    status, answer = await save(
        site, {"containers": {"dock": {"media_servers": {"films": ["player"]}}}}
    )
    assert status == 200, answer
    assert ties(site) == {"player": "films"}


@pytest.mark.parametrize(
    "rows",
    [{"gone": ["player"]}, {"dock": ["player"]}, {"tv": "player"}, {"tv": ["a b"]}, ["player"]],
)
async def test_a_save_the_page_does_not_offer_is_refused(tmp_path: Path, rows: Any) -> None:
    site = site_of(tmp_path, {"second": "tv"})
    status, answer = await save(site, {"containers": {"dock": {"media_servers": rows}}})
    assert status == 400, answer
    assert ties(site) == {"second": "tv"}


async def test_ties_that_cannot_be_read_are_not_typed_over(tmp_path: Path) -> None:
    site = site_of(tmp_path, ["player"])
    (one,) = (await view(site))["containers"]
    assert one["readable"] is False
    assert (one["media_broken"], [row["containers"] for row in one["media"]]) == ([], [[], [], []])
    for changes in ({"restartable": ["player"]}, {"media_servers": {"tv": ["player"]}}):
        status, answer = await save(site, {"containers": {"dock": changes}})
        assert status == 400, answer
    assert ties(site) == ["player"]


# --- a rename and a delete ------------------------------------------------------------------------


def instance(name: str, port: int = 32400) -> dict[str, Any]:
    return {
        "kind": "plex",
        "name": name,
        "url": f"http://192.0.2.30:{port}",
        "credential": {"token": {"source": "stored", "value": "fake-token-0000"}},
    }


async def sent(site: Site, method: str, path: str, **body: Any) -> None:
    async with site.client() as c:
        revision = (await c.get("/api/v1/instances")).json()["revision"]
        answer = await c.request(method, path, json={"revision": revision, **body})
        assert answer.status_code in (200, 201), answer.text
    await site.reload()


async def with_tie(tmp_path: Path, tied: str = "tv") -> Site:
    site = Site(tmp_path, kinds=USED, instances=[DOCK], writes=writes({"player": tied}))
    await sent(site, "POST", "/api/v1/instances", instance=instance("tv"))
    return site


async def test_a_rename_on_the_page_carries_the_tie(tmp_path: Path) -> None:
    site = await with_tie(tmp_path, "gone")
    # The instance that was made took no tie that named it before it was there.
    assert ties(site) == {"player": "gone"}
    status, answer = await save(
        site, {"containers": {"dock": {"media_servers": {"tv": ["player"]}}}}
    )
    assert status == 200, answer
    renamed = instance("shows")
    await sent(site, "PUT", "/api/v1/instances/tv", instance=renamed)
    assert ties(site) == {"player": "shows"}


async def test_a_delete_keeps_the_tie_and_a_new_instance_of_the_name_inherits_nothing(
    tmp_path: Path,
) -> None:
    site = await with_tie(tmp_path, "later")
    status, answer = await save(
        site, {"containers": {"dock": {"media_servers": {"tv": ["player"]}}}}
    )
    assert status == 200, answer
    await sent(site, "DELETE", "/api/v1/instances/tv")
    assert ties(site) == {"player": None}
    await sent(site, "POST", "/api/v1/instances", instance=instance("tv"))
    assert ties(site) == {"player": None}
    assert site.service.runtime.writes.docker["dock"].media == {"player": None}


@pytest.mark.parametrize("how", ["new", "renamed"])
async def test_a_name_a_tie_already_holds_is_not_taken_up(tmp_path: Path, how: str) -> None:
    site = await with_tie(tmp_path, "later")
    if how == "new":
        await sent(site, "POST", "/api/v1/instances", instance=instance("later", 1))
    else:
        await sent(site, "PUT", "/api/v1/instances/tv", instance=instance("later"))
    assert ties(site) == {"player": None}

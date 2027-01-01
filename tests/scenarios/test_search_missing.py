"""The made-up world misses an episode, a movie and an album: each is found with a read tool and
its search previewed, with the ids a read tool gave. Nothing is sent to any app but reads."""

from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from writes import preview_rig
from writes.confirm_rig import running
from writes.preview_rig import OTHER_URL, Rig, said

from mcparr.tokens import set_token_tier
from mcparr.writes.actions.lidarr import SEARCH_ALBUM
from mcparr.writes.actions.radarr import SEARCH_MOVIE
from mcparr.writes.actions.sonarr import SEARCH_EPISODE
from mcparr.writes.classes import Tier
from mcparr.writes.spec import ActionSpec
from scenarios.harness import Stack
from scenarios.world import World, build_world

pytestmark = pytest.mark.anyio

# The rig's confirmed address for the second credential.
MOVED = "192.0.2.11"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def incomplete(world: World) -> World:
    """The made-up world with no file for one episode, for one film in HD and for the album."""
    gone = {("tv", (2, 3)), ("hd", None), ("music", None)}
    found: set[tuple[str, object]] = set()
    copies = []
    for copy in world.copies:
        key = (copy.instance, copy.episode)
        if key in gone and key not in found:
            found.add(key)
            copy = replace(copy, imported=None, monitored=True)
        copies.append(copy)
    assert found == gone
    return replace(world, copies=tuple(copies))


def bare(value: str) -> str:
    """A name as an assistant reads it: without the fence around a service's text."""
    return re.sub(r"<<[^>]*>>", "", value)


async def episodes(c: Any) -> dict[str, Any]:
    missing = await c.call({}, name="sonarr_missing")
    first = missing["structuredContent"]["items"][0]["item"]
    listed = await c.call({}, name="sonarr_series")
    (series,) = [
        row
        for row in listed["structuredContent"]["items"]
        if bare(row["title"]) == bare(first["series"])
    ]
    item = await c.call(
        {"id": series["id"], "episodes": True, "season": first["season"]}, name="sonarr_item"
    )
    (episode,) = [
        e
        for e in item["structuredContent"]["season_episodes"]["items"]
        if e["number"] == first["episode"]
    ]
    wanted = {"series_id": series["id"], "tvdb_id": series["tvdb_id"], "episode_id": episode["id"]}
    return {"episodes": [wanted]}


async def movies(c: Any) -> dict[str, Any]:
    missing = await c.call({}, name="radarr_missing")
    first = missing["structuredContent"]["items"][0]
    return {"movies": [{"movie_id": first["id"], "tmdb_id": first["tmdb_id"]}]}


async def albums(c: Any) -> dict[str, Any]:
    missing = await c.call({}, name="lidarr_missing")
    first = missing["structuredContent"]["items"][0]
    listed = await c.call({}, name="lidarr_artists")
    (row,) = listed["structuredContent"]["items"]
    item = await c.call({"id": row["id"], "albums": True}, name="lidarr_item")
    (artist,) = item["structuredContent"]["items"]
    (album,) = [a for a in artist["album_list"] if bare(a["title"]) == bare(first["item"]["album"])]
    wanted = {
        "artist_id": artist["id"],
        "foreign_artist_id": artist["foreign_artist_id"],
        "album_id": album["id"],
    }
    return {"albums": [wanted]}


CASES = {
    "sonarr": (SEARCH_EPISODE, episodes),
    "radarr": (SEARCH_MOVIE, movies),
    "lidarr": (SEARCH_ALBUM, albums),
}


@pytest.mark.parametrize("kind", CASES)
async def test_a_missing_item_is_found_and_its_search_previewed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    action: ActionSpec
    action, ids = CASES[kind]
    (tmp_path / "world").mkdir()
    stack = Stack.build(tmp_path / "world", incomplete(build_world()))
    app = next(a for a in stack.apps.values() if a.kind == kind)
    stack.apps["moved"] = replace(app, instance="moved", host=MOVED)
    stack.servers[MOVED] = stack.servers[app.host]
    monkeypatch.setattr(preview_rig, "FakeSonarr", lambda: stack._route)
    instance = {
        "kind": kind,
        "name": kind,
        "url": OTHER_URL,
        "credential": {"api_key": {"env": "OTHER_KEY"}},
    }
    switched = {
        "enabled": True,
        "instances": {kind: {"local": True, "indexer": True, "actions": {action.name: True}}},
    }
    rig = Rig(
        tmp_path / "server",
        monkeypatch,
        config=preview_rig.document(switched, [instance]),
        action=action,
    )
    set_token_tier(rig.data_dir, "local", Tier.INDEXER)
    async with running(rig) as c:
        arguments = await ids(c)
        answer = await c.call({**arguments, "dry_run": True}, name=action.name)
    assert not answer["isError"], said(answer)
    assert "Preview: nothing has been changed." in said(answer)
    assert "can download what it picks without asking again" in said(answer)
    assert {r.method for r in stack.sent} == {"GET"}

"""One person, one code, in every app (#543); a device's name hidden until shown (#542); and an
instance's own name (#529).

``who-asked-did-they-watch`` walks the main case. These tests hold the rest of it: the same account
gives the same code in each app that knows it, two accounts of one person (Plex and Jellyfin) give
two codes, the server's owner has none in Plex's sessions, a name that is hidden does not change
the code, and a person filter returns the plays of every account of the Tracearr user.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from scenarios.conftest import Survey
from scenarios.harness import Stack
from scenarios.questions import bare
from scenarios.world import (
    ANNA,
    BEN,
    CLEO,
    DARA,
    GLASS,
    HARD,
    LANTERN,
    Play,
    Stream,
    World,
    ago,
    build_world,
)

pytestmark = pytest.mark.anyio

DEVICE = "Living Room TV"


def codes(reply_data: dict[str, Any], field: str = "user") -> dict[str, set[str]]:
    """The person codes an answer gives for each name it shows."""
    found: dict[str, set[str]] = {}
    for row in reply_data.get("items") or reply_data.get("requests") or []:
        code = row.get("person")
        if code is not None:
            found.setdefault(bare(row.get(field) or row.get("requester")), set()).add(code)
    return found


def played_on(world: World) -> World:
    """Ben plays a film on Plex and one on Jellyfin; Anna, the owner, streams on Plex."""
    return replace(
        world,
        streams=(Stream(LANTERN, ANNA, "plex", transcode=False),),
        plays=(
            *world.plays,
            Play(LANTERN, BEN, "plex", ago(days=2), 100),
            Play(HARD, BEN, "jellyfin", ago(days=1), 100),
        ),
    )


async def test_the_same_account_has_the_same_code_in_every_app(tmp_path: Path) -> None:
    stack = Stack.build(tmp_path, played_on(build_world()))
    async with stack.session():
        seerr = await stack.call("seerr_requests", limit=100)
        tautulli = await stack.call("tautulli_history", limit=100)
        tracearr = await stack.call("tracearr_history", limit=100)
    asked = codes(seerr.data, "requester")
    for person in ("Cleo", "Ben"):
        played = codes(tautulli.data)[person] & {
            c for c in codes(tracearr.data)[person] if c in codes(tautulli.data)[person]
        }
        assert played, f"{person}: Tautulli and Tracearr give no code in common"
    assert codes(seerr.data, "requester")["Cleo"] <= codes(tautulli.data)["Cleo"]
    assert asked["Cleo"] <= codes(tracearr.data)["Cleo"]
    assert asked["Ben"] <= codes(tracearr.data)["Ben"]


async def test_a_person_whose_name_is_hidden_still_has_the_code(tmp_path: Path) -> None:
    """Seerr shows Dara by her email address, which MCParr hides. The code is not the name."""
    world = build_world()
    world = replace(
        world, plays=(*world.plays, Play(GLASS, DARA, "plex", ago(days=1), 100, version="uhd"))
    )
    stack = Stack.build(tmp_path, world)
    async with stack.session():
        seerr = await stack.call("seerr_requests", limit=100)
        tautulli = await stack.call("tautulli_history", limit=100)
    named = {"Anna", "Ben", "Cleo"}
    hidden = [r for r in seerr.data["requests"] if bare(r["requester"]) not in named]
    assert hidden, "Dara's request shows no hidden name"
    assert "example.com" not in json.dumps(hidden)
    assert {hidden[0]["person"]} == codes(tautulli.data)["Dara"]


async def test_two_accounts_of_one_person_have_two_codes(tmp_path: Path) -> None:
    """Ben plays on Plex and on Jellyfin: two accounts, which no app can say are one person."""
    stack = Stack.build(tmp_path, played_on(build_world()))
    async with stack.session():
        tracearr = await stack.call("tracearr_history", limit=100)
        jellyfin = await stack.call("jellyfin_history", limit=100)
    plex_code = {
        r["person"]
        for r in tracearr.data["items"]
        if r["server_type"] == "plex" and bare(r["user"]) == "Ben"
    }
    jelly_code = {
        r["person"]
        for r in tracearr.data["items"]
        if r["server_type"] == "jellyfin" and bare(r["user"]) == "Ben"
    }
    assert len(plex_code) == 1
    assert len(jelly_code) == 1
    assert plex_code != jelly_code
    # Jellyfin's own history gives that same code for the same account.
    assert jelly_code <= codes(jellyfin.data)["ben"]


async def test_plex_gives_its_owner_no_code_and_the_other_apps_give_one(tmp_path: Path) -> None:
    """Plex's own sessions call the owner 1, which is not a person: null, never a wrong match."""
    stack = Stack.build(tmp_path, played_on(build_world()))
    async with stack.session():
        sessions = await stack.call("plex_sessions")
        seerr = await stack.call("seerr_requests", limit=100)
    assert [s["person"] for s in sessions.data["sessions"]] == [None]
    anna = [r for r in seerr.data["requests"] if bare(r["requester"]) == "Anna"]
    assert anna
    assert all(r["person"] is not None for r in anna)


async def test_a_person_filter_gives_every_account_of_that_tracearr_user(tmp_path: Path) -> None:
    stack = Stack.build(tmp_path, played_on(build_world()))
    async with stack.session():
        whole = await stack.call("tracearr_history", limit=100)
        ben = next(
            r["person"]
            for r in whole.data["items"]
            if bare(r["user"]) == "Ben" and r["server_type"] == "plex"
        )
        found = await stack.call("tracearr_history", person=ben, limit=100)
    expected = [r for r in whole.data["items"] if bare(r["user"]) == "Ben"]
    assert len(found.data["items"]) == len(expected) > 0
    assert {bare(r["user"]) for r in found.data["items"]} == {"Ben"}
    assert {r["server_type"] for r in found.data["items"]} == {"plex", "jellyfin"}


# --- devices (#542) ----


def test_no_device_name_is_in_any_answer_by_default(surveyed_all: Survey) -> None:
    answers, _, _ = surveyed_all
    shown = [tool for tool, data in answers.items() if DEVICE in json.dumps(data)]
    assert not shown, f"{DEVICE!r} is in the answers of {shown}"


async def test_the_device_setting_shows_the_name_where_the_owner_turns_it_on(
    tmp_path: Path,
) -> None:
    masking = {"services": {s: {"device_name": "show"} for s in ("plex", "tautulli", "tracearr")}}
    stack = Stack.build(tmp_path, played_on(build_world()), masking=masking)
    async with stack.session():
        found = {
            tool: DEVICE in (await stack.call(tool)).dump
            for tool in (
                "plex_sessions",
                "tautulli_history",
                "tracearr_history",
                "tracearr_streams",
            )
        }
    assert all(found.values()), found


async def test_a_hidden_device_is_still_one_device_in_two_plays(tmp_path: Path) -> None:
    """The same hidden name reads the same in each play, so two plays on one device show as that."""
    stack = Stack.build(tmp_path, played_on(build_world()))
    reply = await stack.call("tracearr_history", limit=100)
    devices = {r["device"] for r in reply.data["items"]}
    assert len(devices) == 1
    assert DEVICE not in next(iter(devices))


# --- friendly names (#529) ----


async def test_a_call_that_must_name_an_instance_says_each_ones_own_name(tmp_path: Path) -> None:
    stack = Stack.build(tmp_path, build_world())
    reply = await stack.call("radarr_status")
    assert reply.error
    assert "Movies in HD" in reply.text
    assert "Movies in 4K" in reply.text
    assert CLEO not in reply.text

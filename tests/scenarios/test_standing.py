"""Why a whole download client does not move: each reason is a fact the client states.

A queue that does not move has one of a few reasons, and an assistant that is told the wrong one
sends the owner to the wrong place (to the news provider for a full disk). Each case here gives a
usenet client one trouble and reads back exactly the reasons MCParr names: no more (a disk that
could not be read is not a full disk, an empty paused queue has no reason) and no fewer.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from scenarios.harness import Stack
from scenarios.world import build_world, in_trouble

pytestmark = pytest.mark.anyio

SAB = "sabnzbd_queue"
NZB = "nzbget_queue"

# (the trouble, the tool, the reasons MCParr names, the reasons it could not check)
CASES = [
    ("no trouble, sab", {}, SAB, [], []),
    ("no trouble, nzbget", {}, NZB, [], []),
    ("sab: no news server switched on", {"sab_servers": "none"}, SAB, ["no_news_server_on"], []),
    ("sab: every server blocked", {"sab_servers": "blocked"}, SAB, ["news_servers_blocked"], []),
    ("sab: the disk is full", {"sab_disk": "full"}, SAB, ["no_space_left"], []),
    ("sab: the disk could not be read", {"sab_disk": "unreadable"}, SAB, [], []),
    ("sab: paused for a time", {"sab_paused": "timer"}, SAB, ["paused_for_a_time"], []),
    ("sab: paused by hand", {"sab_paused": "hand"}, SAB, ["paused"], []),
    (
        "sab: the read of the servers fails",
        {"sab_servers": "unreadable"},
        SAB,
        [],
        ["no_news_server_on", "news_servers_blocked"],
    ),
    ("nzbget: paused for a time", {"nzbget_paused": "timer"}, NZB, ["paused_for_a_time"], []),
    ("nzbget: paused by hand", {"nzbget_paused": "hand"}, NZB, ["paused"], []),
    ("nzbget: no news server on", {"nzbget_servers": "none"}, NZB, ["no_news_server_on"], []),
    ("nzbget: the disk is full", {"nzbget_disk": "full"}, NZB, ["no_space_left"], []),
    ("nzbget: the disk could not be read", {"nzbget_disk": "unreadable"}, NZB, [], []),
]


@pytest.mark.parametrize(
    ("trouble", "tool", "reasons", "unchecked"),
    [pytest.param(t, tool, r, u, id=name) for name, t, tool, r, u in CASES],
)
async def test_a_queue_names_exactly_the_reasons_its_client_states(
    trouble: dict[str, str], tool: str, reasons: list[str], unchecked: list[str], tmp_path: Path
) -> None:
    stack = Stack.build(tmp_path, in_trouble(**trouble)(build_world()))
    reply = await stack.call(tool)
    assert not reply.error, reply.text[:200]
    assert reply.data["not_moving_because"] == reasons
    assert reply.data["not_moving_unchecked"] == unchecked


@pytest.mark.parametrize("tool", [SAB, NZB])
@pytest.mark.parametrize("pause", ["timer", "hand"])
async def test_an_empty_paused_queue_has_no_reason(tool: str, pause: str, tmp_path: Path) -> None:
    """Nothing is waiting, so nothing is held back: the pause says nothing about downloads."""
    trouble = {"sab_paused": pause} if tool == SAB else {"nzbget_paused": pause}
    world = in_trouble(**trouble)(build_world())
    world = replace(world, downloads=())
    stack = Stack.build(tmp_path, world)
    reply = await stack.call(tool)
    assert not reply.error, reply.text[:200]
    assert reply.data["total"] == 0
    assert reply.data["not_moving_because"] == []


async def test_a_pause_with_a_timer_says_when_it_ends(tmp_path: Path) -> None:
    stack = Stack.build(
        tmp_path, in_trouble(sab_paused="timer", nzbget_paused="timer")(build_world())
    )
    sab = await stack.call(SAB)
    nzb = await stack.call(NZB)
    assert sab.data["resumes_in_seconds"] == 30 * 60
    assert nzb.data["resume_at"] == "2026-12-24T12:30:00Z"


async def test_a_pause_without_a_timer_does_not_say_when_it_ends(tmp_path: Path) -> None:
    stack = Stack.build(
        tmp_path, in_trouble(sab_paused="hand", nzbget_paused="hand")(build_world())
    )
    assert (await stack.call(SAB)).data["resumes_in_seconds"] is None
    assert (await stack.call(NZB)).data["resume_at"] is None

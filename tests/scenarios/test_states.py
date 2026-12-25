"""A torrent is in the state the world says, in each client's own words.

The three clients name states differently: qBittorrent in words (``stalledUP``), Transmission in
numbers that MCParr turns into words, Deluge in words with capitals. A table that shifts a number
or a word by one still gives a state, so the world gives every state to every client and the
test reads each back against the client's own words.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from scenarios.apps_clients import QBIT_STATE
from scenarios.harness import Stack
from scenarios.questions import bare
from scenarios.world import build_world, every_state

pytestmark = pytest.mark.anyio

# The words of each client for a state of the world: Transmission's status 0 is "stopped", 3
# "queued to download", 4 "downloading", 6 "seeding"; Deluge's state names start with a capital.
WORDS = {
    "qbittorrent_torrents": QBIT_STATE,
    "transmission_torrents": {
        "seeding": "seeding",
        "downloading": "downloading",
        "stalled": "downloading",
        "queued": "queued to download",
        "paused": "stopped",
        "error": "seeding",
    },
    "deluge_torrents": {
        "seeding": "Seeding",
        "downloading": "Downloading",
        "stalled": "Downloading",
        "queued": "Queued",
        "paused": "Paused",
        "error": "Error",
    },
}


@pytest.mark.parametrize("tool", sorted(WORDS))
async def test_each_torrent_is_in_the_state_the_world_gives_it(tool: str, tmp_path: Path) -> None:
    stack = Stack.build(tmp_path, every_state(build_world()))
    reply = await stack.call(tool, limit=100)
    assert not reply.error, reply.text[:200]
    found = {bare(row["name"]): row["state"] for row in reply.data["items"]}
    client = tool.split("_")[0]
    wrong = []
    for state, word in WORDS[tool].items():
        name = f"State.Test.{client}.{state}-EXAMPLE"
        if found.get(name) != word:
            wrong.append(f"{state}: the client says {word!r}, MCParr says {found.get(name)!r}")
    assert not wrong, f"{tool}: {wrong}"


# The shared word (``standing``) for each state of the world, by tool: the same word for the same
# thing in every client, except that Deluge never says stalled (a torrent that downloads and one
# that has stalled are both Downloading there) and a finished torrent with nobody to upload to
# (qBittorrent's stalledUP, which the world calls seeding) is seeding, not stalled.
STANDING = {
    "qbittorrent_torrents": {
        "seeding": "seeding",
        "downloading": "downloading",
        "stalled": "stalled",
        "queued": "queued",
        "paused": "paused",
        "error": "failed",
    },
    "transmission_torrents": {
        "seeding": "seeding",
        "downloading": "downloading",
        "stalled": "stalled",
        "queued": "queued",
        "paused": "paused",
        "error": "failed",
    },
    "deluge_torrents": {
        "seeding": "seeding",
        "downloading": "downloading",
        "stalled": "downloading",
        "queued": "queued",
        "paused": "paused",
        "error": "failed",
    },
}


@pytest.mark.parametrize("tool", sorted(STANDING))
async def test_each_torrent_stands_in_the_shared_word_of_its_state(
    tool: str, tmp_path: Path
) -> None:
    stack = Stack.build(tmp_path, every_state(build_world()))
    reply = await stack.call(tool, limit=100)
    assert not reply.error, reply.text[:200]
    found = {bare(row["name"]): row["standing"] for row in reply.data["items"]}
    client = tool.split("_")[0]
    wrong = []
    for state, word in STANDING[tool].items():
        name = f"State.Test.{client}.{state}-EXAMPLE"
        if found.get(name) != word:
            wrong.append(f"{state}: should stand {word!r}, MCParr says {found.get(name)!r}")
    assert not wrong, f"{tool}: {wrong}"

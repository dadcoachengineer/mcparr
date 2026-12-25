"""Values that a wrong reading can be told from: a search time, and a host that is switched off."""

from __future__ import annotations

from pathlib import Path

import pytest

from scenarios.harness import Stack
from scenarios.proof import FENCE
from scenarios.world import (
    NOW,
    ago,
    album_searched,
    build_world,
    iso,
    one_host_off,
)

pytestmark = pytest.mark.anyio


async def test_the_last_search_of_a_missing_album_is_its_time_or_none(tmp_path: Path) -> None:
    (tmp_path / "never").mkdir()
    (tmp_path / "searched").mkdir()
    never = await Stack.build(tmp_path / "never", build_world()).call("lidarr_missing")
    searched = await Stack.build(tmp_path / "searched", album_searched(build_world())).call(
        "lidarr_missing"
    )
    assert never.data["items"][0]["last_search"] is None, "Lidarr never searched: no time"
    found = searched.data["items"][0]["last_search"]
    assert found == iso(ago(days=2)), "the time of the last search, as Lidarr wrote it"
    assert found < iso(NOW)


async def test_a_proxy_host_that_is_off_is_told_from_one_that_is_on(tmp_path: Path) -> None:
    stack = Stack.build(tmp_path, one_host_off(build_world()))
    reply = await stack.call("npm_proxy_hosts")
    assert not reply.error, reply.text[:200]
    state = {FENCE.sub("", h["domain_names"][0]): h["enabled"] for h in reply.data["hosts"]}
    assert state == {
        "plex.example.com": True,
        "requests.example.com": True,
        "old.example.com": False,
    }

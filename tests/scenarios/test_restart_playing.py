"""The made-up world's media server plays, then does not: a preview of a restart of its container,
with the container's name taken from a read tool's answer."""

from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from writes import preview_rig
from writes.confirm_rig import running
from writes.preview_rig import OTHER_URL, Rig, said

from mcparr.writes.actions import docker as action
from mcparr.writes.actions.docker import RESTART_CONTAINER
from mcparr.writes.own_container import OwnContainer
from scenarios.harness import Stack
from scenarios.world import World, build_world, busy_evening

pytestmark = pytest.mark.anyio

TOOL = "docker_restart_container"
# The rig's confirmed address for the media server's credential.
MOVED = "192.0.2.11"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def config(docker: str, plex: str) -> dict[str, Any]:
    writes = {
        "enabled": True,
        "instances": {"docker": {"local": True, "actions": {TOOL: True}}},
        "docker": {"docker": {"restartable": ["plex"], "media_servers": {"plex": "plex"}}},
    }
    instances = [
        {"kind": "docker", "name": "docker", "url": docker},
        {
            "kind": "plex",
            "name": "plex",
            "url": plex,
            "credential": {"token": {"env": "OTHER_KEY"}},
        },
    ]
    return preview_rig.document(writes, instances)


@pytest.mark.parametrize("playing", [True, False])
async def test_a_restart_of_the_media_container_is_previewed_only_while_it_is_idle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, playing: bool
) -> None:
    world: World = busy_evening(build_world()) if playing else build_world()
    assert any(s.server == "plex" for s in world.streams) is playing
    (tmp_path / "world").mkdir()
    stack = Stack.build(tmp_path / "world", world)
    docker = stack.apps["docker"]
    monkeypatch.setattr(action, "read_own_container", lambda: OwnContainer(inside=False))
    monkeypatch.setattr(preview_rig, "FakeSonarr", lambda: stack._route)
    rig = Rig(
        tmp_path / "server",
        monkeypatch,
        config=config(f"http://{docker.host}:2375", OTHER_URL),
        action=RESTART_CONTAINER,
    )
    # The made-up Plex answers at the rig's confirmed address.
    plex = stack.apps["plex"]
    stack.apps["moved"] = replace(plex, instance="moved", host=MOVED)
    stack.servers[MOVED] = stack.servers[plex.host]
    async with running(rig) as c:
        listed = await c.call({}, name="docker_containers")
        # The name as an assistant reads it: without the fence around a service's text.
        (name,) = [
            re.sub(r"<<[^>]*>>", "", row["name"])
            for row in listed["structuredContent"]["containers"]
            if "plex" in row["image"]
        ]
        answer = await c.call({"container": name, "dry_run": True}, name=TOOL)
    refused = "Its media server is playing 1 stream (paused ones count)." in said(answer)
    assert refused is playing, said(answer)
    assert answer["isError"] is playing, said(answer)
    assert not any(r.method == "POST" for r in stack.sent)

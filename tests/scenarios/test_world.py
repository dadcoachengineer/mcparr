"""The made-up world holds together, and every app in it answers through the real service."""

from __future__ import annotations

from pathlib import Path

import pytest

from scenarios.apps import ALL_APPS
from scenarios.harness import Stack
from scenarios.world import NOW, build_world

pytestmark = pytest.mark.anyio


def test_the_world_has_what_the_questions_need() -> None:
    world = build_world()
    assert len(world.titles) == 7
    assert len(world.people) == 4
    assert {t.kind for t in world.titles} == {"movie", "show", "album"}
    assert len(world.disks) == 2
    assert 3 <= len(world.containers) <= 8
    assert len([m for m in world.monitors if m.kind == "push"]) == 1
    assert len(world.jobs) == 1
    # One movie in HD and 4K, one nobody watched.
    glass = [c for c in world.copies if c.title == "glass"]
    assert {c.instance for c in glass} == {"hd", "uhd"}
    watched = {p.title for p in world.plays}
    assert [t.key for t in world.titles if t.key not in watched and t.kind == "movie"] == ["unseen"]


def test_every_time_is_before_now_or_a_fixed_distance_after() -> None:
    world = build_world()
    moments = [c.imported for c in world.copies if c.imported] + [p.when for p in world.plays]
    assert all(m < NOW for m in moments)


def test_no_address_is_outside_the_documentation_range() -> None:
    assert all(app.host.startswith("192.0.2.") for app in ALL_APPS.values() if app.has_url)
    assert len({app.host for app in ALL_APPS.values() if app.has_url}) == sum(
        app.has_url for app in ALL_APPS.values()
    )


async def test_every_app_in_the_world_is_healthy_through_the_real_service(tmp_path: Path) -> None:
    stack = Stack.build(tmp_path, build_world())
    reply = await stack.call("stack_health")
    assert not reply.error
    states = {i["instance"]: i["state"] for i in reply.data["instances"]}
    assert set(states) == set(ALL_APPS)
    assert set(states.values()) == {"ok"} or states["jobs"] == "file_source"
    assert [s for n, s in states.items() if s != "ok" and n != "jobs"] == []

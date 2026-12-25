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
    assert len(world.titles) == 7, "the world has not seven titles"
    assert len(world.people) == 4, "the world has not four people"
    assert {t.kind for t in world.titles} == {"movie", "show", "album"}, (
        "the world lacks a movie, a show or an album"
    )
    assert len(world.disks) == 2, "the world has not two disks"
    assert 3 <= len(world.containers) <= 8, "the world has too few or too many containers"
    assert len([m for m in world.monitors if m.kind == "push"]) == 1, (
        "the world has not one push monitor"
    )
    assert len(world.jobs) == 1, "the world has not one job"
    # One movie in HD and 4K, one nobody watched.
    glass = [c for c in world.copies if c.title == "glass"]
    assert {c.instance for c in glass} == {"hd", "uhd"}, (
        "Glass Meridian is not in both Radarr instances"
    )
    watched = {p.title for p in world.plays}
    assert [t.key for t in world.titles if t.key not in watched and t.kind == "movie"] == [
        "unseen"
    ], "the title nobody watched is not the one expected"


def test_every_time_is_before_now_or_a_fixed_distance_after() -> None:
    world = build_world()
    moments = [c.imported for c in world.copies if c.imported] + [p.when for p in world.plays]
    assert all(m < NOW for m in moments), "a moment of the world is in the future"


def test_no_address_is_outside_the_documentation_range() -> None:
    assert all(app.host.startswith("192.0.2.") for app in ALL_APPS.values() if app.has_url), (
        "an app has an address outside the documentation range"
    )
    assert len({app.host for app in ALL_APPS.values() if app.has_url}) == sum(
        app.has_url for app in ALL_APPS.values()
    ), "two apps share an address"


async def test_every_app_in_the_world_is_healthy_through_the_real_service(tmp_path: Path) -> None:
    stack = Stack.build(tmp_path, build_world())
    reply = await stack.call("stack_health")
    assert not reply.error, "the health report was refused"
    states = {i["instance"]: i["state"] for i in reply.data["instances"]}
    assert set(states) == set(ALL_APPS), "the health report does not name every app"
    assert set(states.values()) == {"ok"} or states["jobs"] == "file_source", (
        "an app is not ok in the health report"
    )
    assert [s for n, s in states.items() if s != "ok" and n != "jobs"] == [], (
        "an app other than the jobs file is not ok"
    )

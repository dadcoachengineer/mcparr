"""The made-up world has one clock and one instant: no answer depends on the date or the zone
of the machine that runs the tests, and every time is the one the world says, in UTC.

A kind that reads the real clock (a calendar from today, a "since" of the last hours, a
certificate that expires, a download's speed since it began) passes on the day it is written and
fails a week later. ``harness.world_clock`` gives each kind the world's NOW; this file proves it,
by asking every tool again with the machine in another zone and the real ``time.time`` a year on.
"""

from __future__ import annotations

import os
import re
import sys
import time
from collections.abc import Iterator
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Any, Self

import pytest

from scenarios.discover import merged, survey_worlds
from scenarios.world import build_world, iso

KINDS = Path(__file__).resolve().parents[2] / "src" / "mcparr" / "kinds"
YEAR = 366 * 86_400


def without_versions(node: Any) -> Any:
    """``installed_version`` is null for a call that finds another reading it, by design."""
    if isinstance(node, dict):
        return {k: without_versions(v) for k, v in node.items() if k != "installed_version"}
    if isinstance(node, list):
        return [without_versions(v) for v in node]
    return node


def answers() -> dict[str, Any]:
    found: dict[str, Any] = without_versions(dict(merged(survey_worlds())[0]))
    return found


@pytest.fixture(scope="module")
def baseline() -> dict[str, Any]:
    return answers()


@pytest.fixture
def zone(request: pytest.FixtureRequest) -> Iterator[None]:
    """The machine in another zone: the process clock's zone, as ``TZ`` sets it."""
    before = os.environ.get("TZ")
    os.environ["TZ"] = request.param
    time.tzset()
    try:
        yield
    finally:
        if before is None:
            del os.environ["TZ"]
        else:
            os.environ["TZ"] = before
        time.tzset()


@pytest.mark.parametrize("zone", ["Pacific/Auckland"], indirect=True)
def test_no_answer_depends_on_the_zone_of_the_machine(baseline: dict[str, Any], zone: None) -> None:
    assert answers() == baseline, (
        "an answer depends on the zone of the machine: a kind reads the clock or a local time"
    )


def test_no_answer_depends_on_the_real_clock(
    baseline: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every kind is shown a clock a year on: the harness must give it the world's instead."""
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + YEAR)

    class Later(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> Self:
            return cls.fromtimestamp(real() + YEAR, tz)

    for name, module in sys.modules.items():
        if name.startswith("mcparr.kinds.") and getattr(module, "datetime", None) is datetime:
            monkeypatch.setattr(module, "datetime", Later)
    assert answers() == baseline, (
        "an answer depends on the real clock: a kind reads the date outside the world's clock"
    )


def test_no_kind_reads_the_clock_in_a_way_the_world_cannot_set() -> None:
    """The harness replaces the ``datetime`` and ``time`` names a kind imports, and ``_now``. A
    clock read through another name would escape it, so no kind may write one."""
    reads = re.compile(r"\bfrom time import|date\.today\(")
    found = [p.name for p in sorted(KINDS.glob("*.py")) if reads.search(p.read_text())]
    assert not found, f"{found}: read the clock as `datetime.now(UTC)` or `time.time()`"


def test_every_time_an_answer_gives_is_in_utc(baseline: dict[str, Any]) -> None:
    """A time with a zone in it says UTC (``Z``), never an offset, in every tool's answer."""
    stamp = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}")
    offset = re.compile(r"[+-]\d{2}:?\d{2}$")
    wrong: set[str] = set()

    def walk(tool: str, key: str, node: Any) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                walk(tool, k, v)
        elif isinstance(node, list):
            for v in node:
                walk(tool, key, v)
        elif isinstance(node, str) and stamp.match(node) and offset.search(node):
            wrong.add(f"{tool}.{key}")

    for tool, replies in baseline.items():
        for data in replies:
            walk(tool, "", data)
    assert not wrong, f"times with an offset: {sorted(wrong)}"


def test_the_plays_of_each_tool_are_at_the_instant_the_world_says() -> None:
    """The same play, in the world's own words: one instant, whichever way the app wrote it."""
    world = build_world()
    plays = {iso(p.when) for p in world.plays}
    got, _, _ = merged([world])
    for tool in ("tracearr_history", "tautulli_history"):
        started = {row["started"] for data in got[tool] for row in data["items"]}
        assert started, tool
        assert started <= plays, f"{tool}: {sorted(started - plays)}"

"""Problems that are filed and not fixed yet, written as the behavior that is wanted.

Each test is an expected failure, strict: it fails the run when the problem is fixed, so whoever
fixes it removes the mark here. (#506, for stack_health, is in test_stress.py.)
"""

from __future__ import annotations

from pathlib import Path

import pytest

from scenarios.harness import Stack
from scenarios.proof import FENCE
from scenarios.world import HARD, build_world

pytestmark = pytest.mark.anyio


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="#505: a title with an ampersand comes back as &amp; in every tool",
)
async def test_a_title_with_an_ampersand_is_shown_as_it_is_written(tmp_path: Path) -> None:
    world = build_world()
    written = world.title(HARD).name
    assert "&" in written, "the world no longer has a title with an ampersand to test #505"
    stack = Stack.build(tmp_path, world)
    reply = await stack.call("radarr_item", instance="hd", title="Crème")
    assert not reply.error, "the tool refused a title with an ampersand"
    shown = FENCE.sub("", reply.data["items"][0]["title"])
    assert shown == written, "#505: the title is shown escaped, as &amp;"

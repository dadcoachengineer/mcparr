"""A title with an ampersand, as an assistant hands it on (#505, #511).

The fence shows ``Tom & Jerry`` as ``Tom &amp; Jerry`` in an answer, on purpose. What matters is
that the text, taken out of one answer as it stands there, finds the same movie in the next tool.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from scenarios.harness import Stack
from scenarios.proof import FENCE
from scenarios.world import HARD, build_world

pytestmark = pytest.mark.anyio

TOOLS: tuple[tuple[str, dict[str, str]], ...] = (
    ("radarr_item", {"instance": "hd"}),
    ("stack_find", {}),
)


@pytest.mark.parametrize("fenced", [True, False], ids=["with the fence marks", "without them"])
@pytest.mark.parametrize(("tool", "extra"), TOOLS, ids=[t for t, _ in TOOLS])
async def test_a_title_taken_from_an_answer_finds_the_same_movie_in_the_next_tool(
    tool: str, extra: dict[str, str], fenced: bool, tmp_path: Path
) -> None:
    world = build_world()
    written = world.title(HARD).name
    assert "&" in written, "the world no longer has a title with an ampersand"
    stack = Stack.build(tmp_path, world)
    first = await stack.call("radarr_item", instance="hd", title="Crème")
    assert not first.error, "the first lookup was refused"
    shown = first.data["items"][0]["title"]  # as it stands in the answer, fence and escape
    assert "&amp;" in shown, "the answer no longer shows the escaped title"
    handed = shown if fenced else FENCE.sub("", shown)
    reply = await stack.call(tool, **extra, title=handed)
    assert not reply.error, f"{tool} refused the title as the answer wrote it: {reply.text[:200]}"
    found = FENCE.sub("", reply.dump)
    assert "Crème" in found, f"{tool} did not find the same movie"
    assert "&amp;" in found, f"{tool} did not find the same movie"

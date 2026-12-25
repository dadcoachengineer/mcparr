"""The table of links (``links.py``) against what the tools answer in the made-up world.

For each entry the two answers are read through the real service, and their rows about the same
thing are compared (``proof.py``): ``id`` must share a value only this thing's rows hold, ``name``
only a name, ``none`` nothing. Both directions are measured. A link that gets worse fails here,
and so does one that gets better: the table has to say what is true today.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from scenarios.harness import Stack
from scenarios.links import BEGIN, END, LINKS, End, Link, render
from scenarios.proof import Row, single, verdicts
from scenarios.world import build_world

pytestmark = pytest.mark.anyio

DOC = Path(__file__).resolve().parents[2] / "docs" / "testing-questions.md"


async def rows_of(stack: Stack, end: End) -> list[Row]:
    found: list[Row] = []
    for tool, arguments in end.calls(stack.world):
        reply = await stack.call(tool, **arguments)
        assert not reply.error, f"{end.label}: {tool} {arguments} failed: {reply.text[:200]}"
        found.extend(end.rows(stack.world, arguments, reply.data))
    return found


@pytest.mark.parametrize("link", LINKS, ids=[link.key for link in LINKS])
async def test_each_link_is_what_the_table_says(link: Link, tmp_path: Path) -> None:
    stack = Stack.build(tmp_path, link.setup(build_world()))
    a, b = await rows_of(stack, link.a), await rows_of(stack, link.b)
    assert a, f"{link.key}: the first answer has no row about any thing"
    assert b, f"{link.key}: the second answer has no row about any thing"
    # One answer about one thing cannot tell things apart: the proof needs another thing in one.
    assert not (single(a) and single(b)), f"{link.key}: both answers are about one thing"
    forward, backward = verdicts(a, b), verdicts(b, a)
    assert forward == backward, f"{link.key}: the two directions differ: {forward} / {backward}"
    expected = {subject: link.expected(subject) for subject in forward}
    assert forward == expected, f"{link.key}: measured {forward}, the table says {link.join}"
    if isinstance(link.join, dict):
        assert set(link.join) == set(forward), f"{link.key}: the table names {set(link.join)}"


def test_the_table_has_each_link_once_and_says_how_to_improve_a_weak_one() -> None:
    keys = [link.key for link in LINKS]
    assert len(keys) == len(set(keys)), "two links have the same key"
    for link in LINKS:
        weak = link.join != "id" and link.join != "?"
        if weak:
            assert link.smallest, f"{link.key}: say the smallest addition that would make an id"
        else:
            assert not link.smallest, "a link that is already an id says what would improve it"


def test_the_document_shows_the_table_as_links_py_writes_it() -> None:
    text = DOC.read_text(encoding="utf-8")
    assert BEGIN in text, "the document has no start marker for the table of links"
    assert END in text, "the document has no end marker for the table of links"
    shown = text[text.index(BEGIN) : text.index(END) + len(END)]
    assert shown == render(), (
        "run PYTHONPATH=tests uv run python -m scenarios.links and paste it in the doc"
    )

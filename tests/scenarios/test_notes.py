"""A sentence that a tool's text writes of its own stands in the structured part too (#566).

Claude Code gives its assistant only the structured part of an answer and the Claude desktop app
only the text, so a sentence that stands in one alone is lost to the other. The sentences are the
lines of the text that are neither the first (which counts what the fields hold) nor an item's
(they hold an app's text, or start with a space), and they end like a sentence. A line that a field
of the answer holds already (``note``, ``caution``, ``not_moving_because``) need not be said again.
A new tool that writes such a line only into its text fails here.

The rule is simple, so it lets some through, which a reader of a new tool must still check: a
sentence with no final period (or without a closing parenthesis, for one that opens with one), one
of fewer than three words, one joined to a line of an item or to the middle of the first line
(``a; b`` where ``b`` is a sentence), and a line that holds a field's text of 30 characters or more
(``note``, ``caution``), which is taken as that field's. A sentence a tool writes only in a case
that no survey world reaches is not seen at all.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path
from typing import Any

import pytest

from mcparr.tools.registry import STRUCTURED_HEADING
from scenarios.discover import read_everything, survey_worlds
from scenarios.harness import Reply, Stack

NOT_OWN = ("Kinds shown", "Left out:")
SHORT = 3  # words: a shorter line is a count or a name, not a sentence


def read_worlds() -> list[Reply]:
    kept: list[Reply] = []
    for world in survey_worlds():
        with tempfile.TemporaryDirectory() as folder:
            asyncio.run(read_everything(Stack.build(Path(folder), world), kept))
    return [reply for reply in kept if not reply.error]


@pytest.fixture(scope="module")
def replies() -> list[Reply]:
    return read_worlds()


def strings(node: Any) -> list[str]:
    if isinstance(node, dict):
        return [s for value in node.values() for s in strings(value)]
    if isinstance(node, list):
        return [s for value in node for s in strings(value)]
    return [node] if isinstance(node, str) else []


def sentences(reply: Reply) -> list[str]:
    """The lines of a reply's text that are MCParr's own sentences and no field holds."""
    head = reply.text.split("\n\n" + STRUCTURED_HEADING)[0]
    fields = {k: v for k, v in reply.data.items() if k != "notes"}
    held = [s for s in strings(fields) if len(s) >= 30]
    found = []
    for line in head.splitlines():
        words = line.split()
        if not line or line[0] == " " or "<<untrusted" in line:
            continue
        if line.startswith(NOT_OWN) or len(words) < SHORT:
            continue
        if not (line.endswith(".") or (line.startswith("(") and line.endswith(")"))):
            continue
        if any(s in line for s in held):
            continue
        found.append(line)
    return found


def test_every_sentence_of_a_text_is_in_the_structured_part_too(replies: list[Reply]) -> None:
    missing = [
        f"{reply.tool}: {line[:100]}"
        for reply in replies
        for line in sentences(reply)
        if line not in reply.data.get("notes", [])
    ]
    assert not missing, "\n".join(sorted(set(missing)))


def test_the_survey_finds_sentences_to_check(replies: list[Reply]) -> None:
    tools = {reply.tool for reply in replies if sentences(reply)}
    assert {"sonarr_storage", "radarr_storage", "jellyfin_history", "emby_history"} <= tools


def test_a_note_is_said_once_in_the_text(replies: list[Reply]) -> None:
    for reply in replies:
        head = reply.text.split("\n\n" + STRUCTURED_HEADING)[0]
        for note in reply.data.get("notes", []):
            assert head.count(note) == 1, (reply.tool, note)


def test_the_text_block_holds_the_notes_as_well(replies: list[Reply]) -> None:
    for reply in replies:
        for note in reply.data.get("notes", []):
            assert json.dumps(note, ensure_ascii=False)[1:-1] in reply.text, reply.tool

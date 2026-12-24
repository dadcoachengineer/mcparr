"""The text MCParr sends every client when it connects (#450)."""

from __future__ import annotations

import re

from mcparr.kinds import KINDS
from mcparr.service import INSTRUCTIONS, build_registry
from mcparr.tools.stack import StackSources


def test_the_first_512_characters_stand_alone() -> None:
    # One client cuts the text there: read-only, the fence and the first tool to use are in it.
    head = INSTRUCTIONS[:512]
    assert "read-only" in head
    assert "<<untrusted:SERVICE.FIELD>>...<</>>" in head
    assert "stack_health" in head


def test_the_text_is_short() -> None:
    assert len(INSTRUCTIONS) <= 800


def test_every_tool_it_names_exists() -> None:
    registry = build_registry(KINDS, StackSources(instances=tuple, kinds=KINDS, messages=list))
    named = set(re.findall(r"\b[a-z]+_[a-z_]+\b", INSTRUCTIONS))
    assert {"stack_health", "stack_find"} <= named
    assert named <= set(registry.names)


def test_it_holds_either_way_a_tool_may_be_switched_off() -> None:
    # Each tool is named "if listed"; unnumbered markers (stdio) are not promised numbers.
    assert "stack_health if it is listed" in INSTRUCTIONS
    assert "stack_find, if listed" in INSTRUCTIONS
    assert "Where a marker has a number" in INSTRUCTIONS

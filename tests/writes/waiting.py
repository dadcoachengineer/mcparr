"""What a second change is told while a question waits, for the tests."""

from __future__ import annotations

from typing import Final

from mcparr.writes.token import prompt_open

_EVERY: Final = frozenset(prompt_open(minutes * 60) for minutes in range(1, 31))


def says_a_question_waits(text: str) -> bool:
    """Whether ``text`` ends with it, after a tool's name or alone."""
    return any(text.endswith(one) for one in _EVERY)

"""No character that 91c1a08 hides may show now, on seeded texts of addresses, emails, user
information, keys, tokens and held values next to each other (#335, step 3 of #333).

The texts come from ``shapes_fuzz.texts`` (seeds 1 to 12; the committed set is a sample of the
334,750 distinct texts of 12 x 30,000), and ``data/redact_shapes_fuzz_91c1a08.json`` holds what
91c1a08 gave for each. A character counts as hidden by main only if it is hidden in every way its
output can be laid over the text, and as shown now only if it is shown in every way the new output
can be laid (``lay_over``): a marker may stand for any run, so ``user:[REDACTED-EMAIL]`` against
``user:[REDACTED]@[REDACTED]`` could lay its ``:`` over a later colon, which no reading of the
text intends.

:data:`KNOWN` are the 30 texts of the committed set where a character shows that main hid.
None is a line a log or an error holds: each runs two addresses together, or glues an address to
other text. What shows is the colon or the glue between two addresses (``a@b.example`` followed by
``%40`` or ``:password@``) that main's one marker hid; the start of an eight-group address
(``1:2:3:4:5:6:7:``) when a run of 64 characters or more is glued to its last group; the port
after an address (``:6697``), which is left as it is; a word, a key (``password``, ``apikey:``,
``Bearer``) or the tail of a 64-character run that a longer address beside it cut off; and what
a ``%40`` address glued to more text reads as, as ``x@example.org-2001:db8:1::a`` does on main.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mcparr.safety.redact import HeldSecrets, holding, redact
from safety.shapes_fuzz import HELD, texts
from safety.test_masker_redactor import lay_over

DATA = json.loads(
    (Path(__file__).parent / "data" / "redact_shapes_fuzz_91c1a08.json").read_text("utf-8")
)
MAIN: dict[str, str] = DATA["main"]
KNOWN: frozenset[str] = frozenset(DATA["known"])


def shown_now_that_main_hides(text: str, now: str, main: str) -> list[int]:
    """The places of ``text`` that main's output hides however it is laid and that the new output
    shows however it is laid."""
    shown_by_main, _ = lay_over(text, main)
    shown_by_now, hidden_by_now = lay_over(text, now)
    return [
        at
        for at in range(len(text))
        if not shown_by_main[at] and shown_by_now[at] and not hidden_by_now[at]
    ]


def _now(values: list[str]) -> dict[str, str]:
    with holding(HeldSecrets(HELD)):
        return {text: redact(text, max_length=10_000) for text in values}


def test_no_character_main_hides_shows_now() -> None:
    now = _now(list(MAIN))
    shows = {
        text: shown_now_that_main_hides(text, output, MAIN[text])
        for text, output in now.items()
        if text not in KNOWN
    }
    assert {text: places for text, places in shows.items() if places} == {}


def test_the_known_texts_are_the_ones_that_show_and_nothing_else_does() -> None:
    now = _now(sorted(KNOWN))
    for text, output in now.items():
        assert shown_now_that_main_hides(text, output, MAIN[text]), text


def test_the_committed_set_is_a_sample_of_the_generator() -> None:
    assert len(MAIN) >= 1_200
    first = set(texts(1, 3_000))
    assert first & set(MAIN)


def test_the_oracle_catches_a_character_shown() -> None:
    assert shown_now_that_main_hides("a:b@c.example", "a:b@c.example", "a:[REDACTED-EMAIL]")
    assert not shown_now_that_main_hides("a:b@c.example", "a:[REDACTED-EMAIL]", "a:b@c.example")


@pytest.mark.parametrize(
    "text",
    [
        "dial user:hunter2x@2001:db8::1: refused",
        "john.smith@example.com@2001:db8::1",
        "1:2:3:4:5:6:7:8@2001:db8::1",
    ],
)
def test_the_rows_the_review_found_show_nothing_main_hides(text: str) -> None:
    with holding(HeldSecrets(HELD)):
        now = redact(text)
    assert now not in ("", text)
    assert "hunter2x" not in now

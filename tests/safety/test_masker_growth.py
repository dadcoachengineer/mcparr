"""The masker's work grows in line with the length of a text (#333, step 3, PR 3).

A text 4 times as long takes about 4 times as long, in every written form a held value takes, and
for a text that is one long run of one form (the case where each match used to scan the pieces of
the run). The bound is loose against noise (6 times for 4 times the length) and far under what a
square gives (16 times).
"""

from __future__ import annotations

import time
from collections.abc import Callable

import pytest

from mcparr.safety.masker import mask_text
from mcparr.safety.redact import HeldSecrets, holding

_KEY = "abcd"
_SHORT = 24_000
_LONG = 96_000
_FORMS: dict[str, Callable[[str], str]] = {
    "percent run": lambda v: "".join(f"%{b:02x}" for b in v.encode()),
    "percent run, upper": lambda v: "".join(f"%{b:02X}" for b in v.encode()),
    "json run": lambda v: "".join(f"\\u{ord(c):04x}" for c in v),
    "html decimal run": lambda v: "".join(f"&#{ord(c)};" for c in v),
    "html hex run": lambda v: "".join(f"&#x{ord(c):x};" for c in v),
    "zero-width spaces": lambda v: "\u200b".join(v) + "\u200b" * 20,
    "variation selectors": lambda v: "\ufe0f".join(v) + "\ufe0f" * 20,
    "plain": lambda v: v + " ",
}


def _text(unit: str, length: int) -> str:
    return (unit * (length // len(unit) + 1))[:length]


def _best_of(text: str, runs: int = 3) -> float:
    best = float("inf")
    for _ in range(runs):
        start = time.perf_counter()
        mask_text(text)
        best = min(best, time.perf_counter() - start)
    return best


@pytest.mark.timing
@pytest.mark.parametrize("form", sorted(_FORMS))
def test_the_time_grows_in_line_with_the_length(form: str) -> None:
    unit = _FORMS[form](_KEY)
    with holding(HeldSecrets([_KEY])):
        short = _best_of(_text(unit, _SHORT))
        long = _best_of(_text(unit, _LONG))
    # A floor on the short time keeps a very fast run from making the ratio noise.
    assert long <= 6 * max(short, 0.005), (form, short, long)


_MANY = [f"key{n:02d}x" for n in range(40)]


@pytest.mark.timing
@pytest.mark.parametrize("form", sorted(_FORMS))
def test_the_time_grows_in_line_with_the_length_with_many_held_values(form: str) -> None:
    """One run of escapes with a different held value after another in it."""
    unit = "".join(_FORMS[form](value) for value in _MANY)
    with holding(HeldSecrets(_MANY)):
        short = _best_of(_text(unit, _SHORT))
        long = _best_of(_text(unit, _LONG))
    assert long <= 6 * max(short, 0.005), (form, short, long)

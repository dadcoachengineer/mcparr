"""No held value can show for the masker having read less of a long text (#333, step 3, PR 3).

The argument is at ``mcparr.safety.masker.READ_AS_FAR_AS``. The generator below tests it: a held
value of 4 to 200 characters (letters whose case changes their length, punctuation, spaces), each
character written as itself or in one family of forms (percent in UTF-8 or Latin-1, JSON string
escapes, HTML references with up to 16 digits), in the original, upper or lower case, with
invisible characters between and inside the forms, of every kind the masker looks through, in any
number up to 250 (7,000 of U+FE0F for the shortest values). The text is filler
that shrinks (the value in its forms, which are marks) or does not (digits), then the value
across the end of what is read or the redactor's cut, then more filler.

The oracle: for each pair of characters in a row in the value (case folded), the output shows it
no more often than the output of reading the whole text does, after the output is decoded in
every form. Reading the whole text is what main does. The window and the cut are scaled down 4 to
1 as they are (the redactor's cut is a quarter of the window), so a case is a text of 65,536.
"""

from __future__ import annotations

import html
import os
import random
import re
import urllib.parse
from typing import Any

import pytest

from mcparr.safety import masker
from mcparr.safety import redact as redactor
from mcparr.safety.masker import mask_text
from mcparr.safety.redact import HeldSecrets, holding

_SPECIAL = "ßΐŉǰﬁİǅῼᾳΰﬃﬗ"  # a case change makes each several characters
_PLAIN = "éñλЖøΩжç"
_PUNCTUATION = "!#$%*+=?~^ ;,:"
# Every character the masker looks through, by its own definition (``masker.ignorable``), less the
# line breaks one_line makes spaces. Some are drawn at random, and these always: the two a fence
# keeps (U+FE0E, U+FE0F), a zero-width space and a soft hyphen.
_LOOKED_THROUGH = [
    chr(c)
    for c in range(0x110000)
    if not 0xD800 <= c < 0xE000 and masker.ignorable(chr(c)) and not chr(c).isspace()
]
_COMMON = ["\ufe0e", "\ufe0f", "\ufe0f", "\u200b", "\u00ad"]


def _invisible(rng: random.Random) -> str:
    return rng.choice(_COMMON) if rng.random() < 0.6 else rng.choice(_LOOKED_THROUGH)


_SCALE = int(os.environ.get("MCPARR_WINDOW_SCALE", "4"))
_WINDOW = 262_144 // _SCALE
_CUT = 65_536 // _SCALE
_SEEDS = int(os.environ.get("MCPARR_WINDOW_SEEDS", "150"))
_FIRST = int(os.environ.get("MCPARR_WINDOW_FIRST", "0"))


def _form(rng: random.Random, char: str, family: str) -> str:
    if family == "pct8":
        return "".join(f"%{b:02X}" for b in char.encode())
    if family == "pctL":
        return f"%{ord(char):02X}" if ord(char) < 256 else char
    if family == "json":
        return f"\\u{ord(char):04x}"
    if family == "ref":
        digits = rng.randint(1, 16)
        if rng.random() < 0.5:
            return f"&#x{ord(char):0{max(digits, 1)}x};"
        return f"&#{ord(char):0{max(digits, 1)}d};"
    return char


def _written(rng: random.Random, value: str) -> str:
    """The value as an app may write it: one family, mixed with the characters as they are, in one
    case, with invisible characters in any number between and inside."""
    family = rng.choice(["raw", "pct8", "pctL", "json", "ref", "ref"])
    value = rng.choice([value, value.upper(), value.lower()])
    many = rng.random() < 0.15
    huge = len(value) <= 12 and rng.random() < 0.08
    parts: list[str] = []
    for char in value:
        part = _form(rng, char, family) if rng.random() < 0.8 else char
        if rng.random() < 0.3:
            at = rng.randint(0, len(part))
            part = part[:at] + _invisible(rng) * rng.randint(0, 3) + part[at:]
        parts.append(part)
        if rng.random() < (0.5 if many else 0.1):
            run = 7000 if huge else 250 if many else 3
            parts.append(("\ufe0f" if huge else _invisible(rng)) * rng.randint(1, run))
    return "".join(parts)


def _case(seed: int) -> tuple[str, str]:
    rng = random.Random(seed)  # noqa: S311 - a repeatable generator, not a secret
    size = rng.choice([4, 6, 12, 40, 100, 200])
    alphabet = _SPECIAL + _PLAIN + _PUNCTUATION
    value = "".join(rng.choice(alphabet) for _ in range(size)).strip() or "ßß!!"
    if len(value) < 4:
        value += "ΐ!ß "
        value = value.strip()
    anchor = rng.choice([_WINDOW, _CUT, _CUT, _WINDOW])
    start = max(0, anchor - rng.randint(0, 3 * size) - rng.choice([0, 0, 20, 400]))
    prefix: list[str] = []
    length = 0
    shrink = rng.choice([0, 0, 1, 2])  # the share of the way to the start that shrinks
    while shrink and length < start * shrink // 2 - 400:
        one = _written(rng, value) + " "
        prefix.append(one)
        length += len(one)
    prefix.append("0123456789 " * ((start - length) // 11 + 1))
    text = "".join(prefix)[:start]
    text += _written(rng, value) + " " + "0123456789 " * (3 * _WINDOW // 11)
    return value, text


_ESCAPE = re.compile(r"\\u([0-9a-fA-F]{4})")


def _decoded(text: str) -> str:
    """``text`` as an app would read it, in each form: invisible characters gone, references,
    percent escapes (as UTF-8, else Latin-1) and JSON escapes decoded, in lower case."""
    text = "".join(c for c in text if not masker.ignorable(c))
    text = html.unescape(text)
    text = _ESCAPE.sub(lambda m: chr(int(m.group(1), 16)), text)
    try:
        text = urllib.parse.unquote(text, errors="strict")
    except UnicodeDecodeError:
        text = urllib.parse.unquote(text, encoding="latin-1")
    return text.casefold()


def _pairs(value: str) -> list[str]:
    return [(value[i] + value[i + 1]).casefold() for i in range(len(value) - 1)]


def _shows(seed: int, monkeypatch: pytest.MonkeyPatch) -> tuple[list[str], list[str]]:
    """The pairs of the value that the output shows more than the whole text read does, and those
    that the whole text read shows at all."""
    value, text = _case(seed)
    held = HeldSecrets([value])
    with monkeypatch.context() as scaled:
        scaled.setattr(masker, "READ_AS_FAR_AS", _WINDOW)
        scaled.setattr(masker, "DEFAULT_MAX_LENGTH", _CUT)
        scaled.setattr(redactor, "DEFAULT_MAX_LENGTH", _CUT)
        for function in (redactor.redact, redactor.redact_as_before):
            defaults: dict[str, Any] = function.__kwdefaults__ or {}
            scaled.setitem(defaults, "max_length", _CUT)
        with holding(held):
            shown = mask_text(text)
        scaled.setattr(masker, "READ_AS_FAR_AS", 10 * len(text))
        with holding(held):
            whole = mask_text(text)
    # None is the whole text masked: it shows nothing.
    out, base = _decoded(shown or ""), _decoded(whole or "")
    more = [pair for pair in set(_pairs(value)) if out.count(pair) > base.count(pair)]
    return more, [pair for pair in set(_pairs(value)) if base.count(pair)]


def test_a_value_across_the_end_of_what_is_read_shows_no_more_than_the_whole_text_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unmatched = 0
    for seed in range(_FIRST, _FIRST + _SEEDS):
        more, seen_in_whole = _shows(seed, monkeypatch)
        assert more == [], (seed, more)
        unmatched += bool(seen_in_whole)
    # A form the masker does not read, or one the redactor's own cut splits, shows in both: a
    # fraction of the cases, which the oracle leaves to main.
    assert unmatched <= _SEEDS // 4


def test_a_value_the_end_of_the_window_cuts_is_not_shown_at_the_true_constants() -> None:
    value = "ßΐŉ!ǰ"
    wide = "".join(f"&#x{ord(c):016x};" + "\u200b" * 3 for c in value)
    start = "0123456789 " * 1000
    start += wide * ((262_144 - 45 - len(start)) // len(wide))
    start += " " * (262_144 - 45 - len(start))
    with holding(HeldSecrets([value])):
        shown = mask_text(start + wide + "x " * 100_000)
    assert shown is not None
    assert "&#x" not in shown
    assert "ß" not in shown


def test_the_windowed_branch_and_the_whole_text_branch_are_both_taken(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sizes: list[int] = []
    real = masker._mask

    def spy(line: str, *args: object) -> str | None:
        sizes.append(len(line))
        return real(line, *args)  # type: ignore[arg-type]

    monkeypatch.setattr(masker, "_mask", spy)
    monkeypatch.setattr(masker, "READ_AS_FAR_AS", _WINDOW)
    monkeypatch.setattr(masker, "DEFAULT_MAX_LENGTH", _CUT)
    for seed in range(40):
        value, text = _case(seed)
        with holding(HeldSecrets([value])):
            mask_text(text)
    assert any(size == _WINDOW for size in sizes)
    assert any(size > _WINDOW for size in sizes)

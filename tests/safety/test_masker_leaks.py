"""A held value written in a form the masker reads shows no part of itself deep in a long text, or
across the redactor's cut at 65,536 characters (#333, step 3, PR 3).

The masker reads the whole text. An earlier design read its first 262,144 characters, and each of
these forms left the front of a value showing there, so a limit like it can't come back unseen.
Each text puts the value so that its middle stands on the place named, and nothing is allowed to
show of it after it is decoded as an app would read it.
"""

from __future__ import annotations

import html
import re
import urllib.parse

import pytest

from mcparr.safety.masker import mask_text
from mcparr.safety.redact import TRUNCATED, HeldSecrets, holding

_PLACES = {"262,144 characters into the text": 262_144, "the redactor's cut": 65_536}
_FILLER = "0123456789 "
# The invisible characters the texts below hold, named here and not asked of the masker: were it to
# stop looking through one, what it then left showing would still be read.
_INVISIBLE = "\u200b\ufe0f"


def _hex(c: str) -> str:
    return f"&#x{ord(c):016x};"


def _decoded(text: str) -> str:
    text = "".join(c for c in text if c not in _INVISIBLE)
    text = html.unescape(text)
    text = re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), text)
    return urllib.parse.unquote(text).casefold()


# (what it is, the value, how it is written; the leak it stands for)
_CASES = [
    ("every character a 16-digit hex reference", "jqxzwvhg", lambda v: "".join(map(_hex, v))),
    (
        "invisible runs between the characters",
        "ghijklmnop",
        lambda v: "".join(c + "\u200b" * 300 for c in v),
    ),
    (
        "U+FE0F after each character",
        "qrstuvwxyz",
        lambda v: "".join(c + "\ufe0f" * 7000 for c in v),
    ),
    (
        "a character whose capitals are three",
        "\u0390" * 40,
        lambda v: v.upper(),
    ),
    (
        "e and U+0301 as two references each, in NFD",
        "jxe\u0301qzvje\u0301",
        lambda v: "".join(_hex(c) for c in v),
    ),
    (
        "a named reference",
        "\u2233" * 12,
        lambda v: "&CounterClockwiseContourIntegral;" * len(v),
    ),
]


@pytest.mark.parametrize("place", sorted(_PLACES))
@pytest.mark.parametrize(("name", "value", "write"), _CASES, ids=[c[0] for c in _CASES])
def test_nothing_of_a_value_shows_across_a_place_where_a_cut_could_fall(
    place: str, name: str, value: str, write: object
) -> None:
    written = write(value)  # type: ignore[operator]
    at = _PLACES[place] - len(written) // 2
    if at > 100_000:
        # The text before the place is the value, over and over: the marks shrink it under the
        # redactor's cut, so what stands at the place would be shown.
        unit = written + " "
        text = unit * (at // len(unit))
        text += " " * (at - len(text)) + written + " " + unit * 4
    else:
        text = (_FILLER * (at // len(_FILLER) + 1))[:at] + written + " "
    text += _FILLER * ((262_144 + 1_000 - len(text)) // len(_FILLER) + 1)
    assert len(text) > 262_144
    with holding(HeldSecrets([value])):
        masked = mask_text(text)
    assert masked is not None
    if "\ufe0f" not in written:  # the fence keeps U+FE0F, so the text it leaves is always long
        assert (at > 100_000) != masked.endswith(TRUNCATED), "the case is not the one it says"
    shown = _decoded(masked)
    pairs = {(value[i] + value[i + 1]).casefold() for i in range(len(value) - 1)}
    assert not any(pair in shown for pair in pairs if pair.strip(_FILLER)), (name, place)

"""Each rule of the read limit matters (#333, step 3, PR 3): a text in which it is the only thing
between a held value and the output. The rules are at ``mcparr.safety.masker.READ_AS_FAR_AS``; the
limits are the true ones (a window of 262,144 characters, the redactor's cut at 65,536).

Each text is built so that the window ends inside a held value, the characters it looks through
(zero-width spaces, U+FE0F) leave the text little to show, and the redactor's cut falls inside the
front of that value if the window is used. The oracle is the one of ``test_masker_window.py``: no
pair of the value's characters in a row shows more than reading the whole text shows.
"""

from __future__ import annotations

import pytest

from mcparr.safety.masker import READ_AS_FAR_AS, mask_text
from mcparr.safety.redact import DEFAULT_MAX_LENGTH, HeldSecrets, holding
from safety.test_masker_window import _decoded, _pairs

_ZERO = "\u200b"


def _text(pieces: list[str], front: int, visible: int, gap: str = _ZERO) -> str:
    """``visible`` digits, then zero-width characters up to the window, with the first ``front``
    pieces of the value written in them so that the window ends right after the ``front``th; then
    the rest of the pieces and more text."""
    written = "".join(pieces[:front])
    pad = READ_AS_FAR_AS - visible - len(written)
    assert pad >= 0
    return (
        "0123456789" * (visible // 10) + gap * pad + written + "".join(pieces[front:]) + " 1" * 99
    )


def _shows(value: str, text: str) -> list[str]:
    """The pairs of ``value`` that the masker's output shows more than reading the whole text."""
    with holding(HeldSecrets([value])):
        shown = mask_text(text)
    assert shown is not None
    out = _decoded(shown)
    return [p for p in set(_pairs(value)) if out.count(p) > 0]


def _check(value: str, pieces: list[str], front: int, visible: int, gap: str = _ZERO) -> None:
    text = _text(pieces, front, visible, gap)
    assert len(text) > READ_AS_FAR_AS
    assert _shows(value, text) == []


_VALUE = "ΐ!ß#ǰ$ŉ%" * 5  # 40 characters
_CUT = DEFAULT_MAX_LENGTH


def test_a_front_of_a_value_before_the_cut_is_not_shown_where_the_window_ends() -> None:
    """Without ``_split_value``: the text is longer than the cut by less than the front."""
    pieces = list(_VALUE)
    _check(_VALUE, pieces, 30, visible=_CUT - 20)


def test_only_what_the_masker_looks_through_does_not_count_as_shown() -> None:
    """Without the strip in the measure: the zero-width characters are most of the window."""
    _check(_VALUE, list(_VALUE), 30, visible=100)


def test_u_fe0f_does_not_count_as_shown_text() -> None:
    """The masker looks through U+FE0F and a fence keeps it: 7,000 after each character of a
    12-character value show nothing, and the redactor's cut falls inside the value."""
    value = "ΐ!ß#ǰ$ŉ%ΐ!ß#"
    pieces = [c + "\ufe0f" * 7000 for c in value]
    _check(value, pieces, 10, visible=100, gap="\ufe0f")
    _check(value, pieces, 10, visible=_CUT - 20, gap="\ufe0f")


def test_a_line_break_in_a_value_is_one_line_in_the_window_as_in_the_text() -> None:
    """Without ``one_line`` on the window: a value with a space written across a line break is
    found only as the one line the fence shows, and the marks shrink the text."""
    value = "ΐ!ß ǰ$ŉ"
    unit = "ΐ!ß\nǰ$ŉ "
    filler = unit * ((READ_AS_FAR_AS - 400) // len(unit))
    pieces = list("ΐ!ß\nǰ")
    text = filler + _ZERO * (READ_AS_FAR_AS - len(filler) - len("".join(pieces))) + "".join(pieces)
    text += "$ŉ " + "0123456789 " * 100
    assert len(text) > READ_AS_FAR_AS
    assert _shows(value, text) == []


def test_the_longest_case_mapping_of_a_character_counts() -> None:
    """Without the case maximum: each character in capitals is three, as a 16-digit reference
    each: 60 characters a character."""
    value = "ΐ" * 40
    pieces = ["".join(f"&#x{ord(c):016x};" for c in "ΐ".upper()) for _ in value]
    # The margin without the case maximum is 40 * 34 = 1,360; the front is 38 * 60 = 2,280.
    _check(value, pieces, 38, visible=_CUT + 1_400 - 38 * 60 + 0)


def test_the_widest_form_of_one_character_counts() -> None:
    """With a multiplier of 1 the margin is the number of characters: 40."""
    value = "!#$%*+=?~^" * 4
    pieces = [f"&#x{ord(c):016x};" for c in value]
    _check(value, pieces, 38, visible=_CUT + 60 - 38 * 20)


@pytest.mark.parametrize("front", [1, 10, 39])
def test_the_text_is_read_whole_whichever_character_the_window_ends_after(front: int) -> None:
    pieces = [f"&#x{ord(c):016x};" for c in _VALUE]
    _check(_VALUE, pieces, front, visible=_CUT - 20)

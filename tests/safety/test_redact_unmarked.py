"""Text with no held value's mark is redacted as at f2c9936, or masked more where a fix since then
applies (#212).

The passes added for a held value's mark run only where the text holds one. The expected outputs
in ``data/redact_unmarked_f2c9936.json`` were taken from f2c9936 itself: realistic lines, the
review examples of #212 with no held value, and fuzzed text on which an earlier head of the fix
differed from it. :func:`redact_as_before` still gives each of them; :func:`redact` gives each,
but for the outputs in ``_FIXED_SINCE``, each of which shows no word or character more often.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from masking_autobrr import read_errors

from mcparr.safety import redact as redact_module
from mcparr.safety.redact import HELD_MARK, redact, redact_as_before

_IP_AND_JWT = (
    "=[REDACTED-IP]eyJdpfWkgMKn0Je.hLhb4aSmUk63.Pu6Mgqa.b@mail.example.org"
    "920e23fc3103aadcca5da9e661c3a0f43c2x3u@example.com"
    "acBP0Eg4Mi8a2zz2aax2cb7ca775077f411f2001a95a31725e1b57"
)
_CASES = json.loads(
    (Path(__file__).parent / "data" / "redact_unmarked_f2c9936.json").read_text(encoding="utf-8")
)
# The outputs a fix since f2c9936 changes, which mask more: text, then what redact() gives now.
_FIXED_SINCE: dict[str, str] = {
    # A tracker URL nested in another, after a keyed value and " = " (#288).
    "apikey=k = https://t.example/announce?u=https://inner.example/a&u=jsmith": (
        "apikey=[REDACTED] = [REDACTED-URL]"
    ),
    # A password with punctuation before an @ and a host, masked whole by the last step (#357).
    "%%a.bx@3-1.com_.@db4.example.org:F2TUmv!byazcyy@4xe1y2b.y5d1xyc.example.org": (
        "[REDACTED-EMAIL]_.@db4.example.org:[REDACTED-EMAIL]"
    ),
    # A marker for an address in the input, and what follows it up to the marker for an email's
    # local part, which the last step takes in (#357).
    _IP_AND_JWT: ("=[REDACTED-IP][REDACTED-EMAIL]@example.[REDACTED]"),
    # A marker in the input, after what reads as a password (#357): it is taken in with it.
    'apikey=Y1Z":65:62::9143a1:b:b9:a9d[REDACTED-EMAIL] =Pa55word': (
        'apikey=[REDACTED]":65:62::9143a1:b:b9:[REDACTED-EMAIL] =Pa55word'
    ),
}


@pytest.mark.parametrize(("text", "expected"), _CASES["redact"])
def test_text_with_no_mark_is_redacted_as_before(text: str, expected: str) -> None:
    assert HELD_MARK not in text
    assert redact_as_before(text) == expected
    assert redact(text) == _FIXED_SINCE.get(text, expected)


@pytest.mark.parametrize(("text", "now"), _FIXED_SINCE.items())
def test_an_output_a_fix_changed_shows_no_more_than_before(text: str, now: str) -> None:
    [expected] = [out for case, out in _CASES["redact"] if case == text]
    assert now != expected
    shown = re.compile(r"\[REDACTED(?:-[A-Z]+)?\]")
    rest = iter(shown.sub("", expected))
    assert all(char in rest for char in shown.sub("", now))


# These errors hold no value of the network and no run the kind's own passes read further, so
# they are as f2c9936 gave them but for a host name beside a marker, which is masked whole now.
@pytest.mark.parametrize(("text", "secrets", "expected"), _CASES["autobrr"])
def test_an_autobrr_error_with_no_mark_or_local_part_run_is_redacted_as_before(
    text: str, secrets: list[str], expected: list[str]
) -> None:
    assert read_errors("network.error", [text], secrets) == expected


def _in_turn(text: str, *, keep_marks: bool, fixed: bool) -> str:
    for before_pass, fixed_pass, _ in redact_module._UNMARKED_PASSES:
        text = fixed_pass(text) if fixed else before_pass(text)
    return redact_module._unmarked_end(text, keep_marks=keep_marks, as_before=not fixed)


_SIDE_BY_SIDE = [
    *(text for text, _ in _CASES["redact"]),
    "x Bearer abcdef123456!rest y",
    "QBT_SID_8080=fakeSessIdValue01, qbt_s\u0130d_1=fakeSessIdValue01",
    "login ok, QBT_\u017fID_2=fakeSessIdValue01 set",
    "QBT_S\u0131D_3=fakeSessIdValue01 Bearer abc1!def$ghi",
    "session_sid_1 = fakeSessIdValue01",
    "x sid_7: fakeSessIdValue01 y",
    f"auth {HELD_MARK}eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJhbGljZSJ9.c2lnbmF0dXJlMTIz end",
    f"password={'x' * 4080}{HELD_MARK}tail99 end, {HELD_MARK.upper()} = x",
    "apikey=k = https://t.example/announce?u=https://inner.example/a&u=jsmith end",
    "apikey=k = https://t.example/announce?passkey: fakeTokenValue01 end",
    "http://announce=" * 50,
    "token=abc = http%3A%2F%2Ft%2Fannounce%3Fn%3Dhttp%3A%2F%2Fx%3D&u=jsmith",
]


@pytest.mark.parametrize("text", _SIDE_BY_SIDE)
@pytest.mark.parametrize("keep_marks", [False, True])
def test_the_two_pass_sets_side_by_side_give_what_each_gives_alone(
    text: str, keep_marks: bool
) -> None:
    # redact() runs f2c9936's passes and the fixed ones side by side, and a pass whose two forms
    # give the same text on text without certain words runs once: that is the same as running
    # each set in turn, IGNORECASE spellings of those words included.
    assert redact_module._redact_both(text, keep_marks=keep_marks) == (
        _in_turn(text, keep_marks=keep_marks, fixed=False),
        _in_turn(text, keep_marks=keep_marks, fixed=True),
    )

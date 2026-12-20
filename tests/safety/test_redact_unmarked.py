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
from pathlib import Path

import pytest

from mcparr.kinds import autobrr
from mcparr.safety.redact import HELD_MARK, redact, redact_as_before, shows_more

_CASES = json.loads(
    (Path(__file__).parent / "data" / "redact_unmarked_f2c9936.json").read_text(encoding="utf-8")
)
# The outputs a fix since f2c9936 changes, which mask more: text, then what redact() gives now.
_FIXED_SINCE: dict[str, str] = {
    # A tracker URL nested in another, after a keyed value and " = " (#288).
    "apikey=k = https://t.example/announce?u=https://inner.example/a&u=jsmith": (
        "apikey=[REDACTED] = [REDACTED-URL]"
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
    assert not shows_more(now, expected)


# autobrr's own step for an address's local part masks a little more in any error (see
# test_kind_autobrr); these errors hold no run that it now reads further.
@pytest.mark.parametrize(("text", "secrets", "expected"), _CASES["autobrr"])
def test_an_autobrr_error_with_no_mark_or_local_part_run_is_redacted_as_before(
    text: str, secrets: list[str], expected: list[str]
) -> None:
    assert autobrr._errors("network.error", [text], secrets) == expected

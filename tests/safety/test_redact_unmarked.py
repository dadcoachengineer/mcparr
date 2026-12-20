"""Text with no held value's mark is redacted exactly as at f2c9936 (#212).

The passes added for a held value's mark run only where the text holds one. The expected outputs
in ``data/redact_unmarked_f2c9936.json`` were taken from f2c9936 itself: realistic lines, the
review examples of #212 with no held value, and fuzzed text on which an earlier head of the fix
differed from it.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mcparr.kinds import autobrr
from mcparr.safety.redact import HELD_MARK, redact

_CASES = json.loads(
    (Path(__file__).parent / "data" / "redact_unmarked_f2c9936.json").read_text(encoding="utf-8")
)


@pytest.mark.parametrize(("text", "expected"), _CASES["redact"])
def test_text_with_no_mark_is_redacted_as_before(text: str, expected: str) -> None:
    assert HELD_MARK not in text
    assert redact(text) == expected


# autobrr's own step for an address's local part masks a little more in any error (see
# test_kind_autobrr); these errors hold no run that it now reads further.
@pytest.mark.parametrize(("text", "secrets", "expected"), _CASES["autobrr"])
def test_an_autobrr_error_with_no_mark_or_local_part_run_is_redacted_as_before(
    text: str, secrets: list[str], expected: list[str]
) -> None:
    assert autobrr._errors("network.error", [text], secrets) == expected

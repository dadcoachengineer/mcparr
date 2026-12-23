"""A text the redactor's passes do not fall back on is masked as on main (#333, step 3, PR 2).

The fallback by words changes only a text where the shape passes disagree with the redactor's
older output. Everywhere else the output is main's: the one ``redact()`` gives, with the values
found by the masker marked, and nothing compared with the older output or the passes alone. A
login, an email, an address, a host, a ``%40``, a held host, a held user name and a held password
are all texts of that kind. The table is the output of ``mask()`` at 6e5bef9 for each line.
The last six are headers with white space beside the colon, a value glued in front: main masked
each whole. Since the mechanism (#333, step 3, PR 3) the masker lets go of the space a pass writes
after a header's colon where the text does not fall back either, so each is masked in part, and
hides all the redactor hides: ``_HEADERS_NOW`` has what it gives.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from mcparr.safety.masker import Category, Declared, Literal, mask
from mcparr.safety.redact import HeldSecrets, holding

_ROWS: list[dict[str, Any]] = json.loads(
    (Path(__file__).parent / "data" / "masker_main_6e5bef9.json").read_text()
)


# The one realistic line that holds a bare IPv6 address with a colon after it, which main (6e5bef9)
# showed (#359): text, then what the masker gives now.
_FIXED_SINCE: dict[str, str] = {
    "mount.cifs //[2001:db8::7]/media failed for 2001:db8::45: permission denied": (
        "mount.cifs //[[REDACTED-IP]]/media failed for [REDACTED-IP]: permission denied"
    ),
}


def test_the_table_is_wide_enough() -> None:
    # 364 realistic lines, then six crafted headers.
    assert len(_ROWS) == 370
    assert any(row["user_names"] for row in _ROWS)
    assert any(row["declared"] for row in _ROWS)
    assert any("%40" in row["text"] and row["held"] for row in _ROWS)


# The six headers at the end of the table, as they are masked now (the table has main's output,
# which was ``None``: the whole text).
_HEADERS_NOW: dict[int, str] = {
    364: "[REDACTED]Cookie\u2003: [REDACTED]",
    365: "[REDACTED]X-Api-Key\u2003: [REDACTED]",
    366: "[REDACTED]X-Api-Key\u00a0: [REDACTED]",
    367: "[REDACTED]Set-Cookie\u00a0: [REDACTED]",
    368: "[REDACTED]x-api-key: [REDACTED]",
    369: "[REDACTED]X-Api-Key : [REDACTED]",
}


def test_the_line_that_changed_is_in_the_table() -> None:
    assert [row["text"] for row in _ROWS if row["text"] in _FIXED_SINCE]


@pytest.mark.parametrize("row", _ROWS, ids=[f"{i}" for i in range(len(_ROWS))])
def test_a_line_is_masked_as_on_main(row: dict[str, Any]) -> None:
    expected = _HEADERS_NOW.get(_ROWS.index(row), _FIXED_SINCE.get(row["text"], row["expected"]))
    held = HeldSecrets(row["held"], watch=row["watch"], user_names=row["user_names"])
    declared = Declared(tuple(Literal(v, Category.CREDENTIAL) for v in row["declared"]))
    with holding(held):
        assert mask(row["text"], declared) == expected

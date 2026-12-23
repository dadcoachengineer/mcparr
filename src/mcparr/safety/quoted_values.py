"""A quoted value that JSON wrote with escapes, or that never closes, for the redactor (#386).

A call's arguments are written as JSON, where a quote inside a string is ``\\"``, and a JSON
text that is itself an argument has it as ``\\\\\\"``, one level deeper. The passes for a secret's
value read a quote as ``"`` or ``'``, so ``password=\\"x y\\"`` took the backslash for the whole
value and left the rest showing. The passes cannot count levels, so this module does: it reads a
quoted value that follows a credential's name (the redactor finds the name and its separator) and
says where it ends.

A quote that JSON wrote at depth ``d`` has ``2**d - 1`` backslashes before it (none at depth 0),
and each backslash that the text holds at that depth has ``2**d``. So at the depth of the opening
quote, with ``k`` backslashes, a quote with ``m`` backslashes before it

- closes the value when ``m - k`` is a multiple of ``2 * (k + 1)``: the quote of the same depth,
  after any number of backslashes of the text, in pairs (``p\\\\"`` ends the value ``p\\``);
- is a part of the value when ``m - k`` is ``k + 1`` more than that: a quote the text escapes
  (``a\\"b``), one depth deeper;
- ends the string the value is in in any other case, and the value with it, unclosed: a
  shallower quote, or one that no depth explains.

A value with no closing quote ends there, or at the end of its line, so nothing after it shows,
and no pass has to guess how far a value goes. A value that is read is skipped by the
next, and a run of backslashes is counted once, so the time is linear in the text (measured, see
``tests/safety/test_quoted_values.py``).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from typing import Final

__all__ = ["quoted_spans"]

_LINE_BREAK: Final = re.compile(r"[\r\n]")


class _Lines:
    """Where the line of a place ends, for places asked in order."""

    def __init__(self, text: str) -> None:
        self._text = text
        self._at = -1

    def end(self, place: int) -> int:
        if self._at < place:
            found = _LINE_BREAK.search(self._text, place)
            self._at = found.start() if found is not None else len(self._text)
        return self._at


def _value_end(text: str, at: int, lines: _Lines) -> tuple[int, bool] | None:
    """Where the quoted value that starts at ``at`` (backslashes and a quote) ends, and whether it
    closed; None for a value that is not read (an escaped single quote, which JSON never writes)."""
    line_end = lines.end(at)
    i = at
    while i < line_end and text[i] == "\\":
        i += 1
    if i >= line_end:
        return None
    k = i - at
    quote = text[i]
    if quote == "'" and k:
        return None
    unit = k + 1
    pos = i + 1
    while True:
        found = text.find(quote, pos, line_end)
        if found == -1:
            return line_end, False
        backslashes = 0
        while found - backslashes > pos and text[found - backslashes - 1] == "\\":
            backslashes += 1
        extra = backslashes - k
        if extra >= 0 and extra % (2 * unit) == 0:
            return found + 1, True
        if extra > 0 and extra % (2 * unit) == unit:
            pos = found + 1
            continue
        return found - backslashes, False


def quoted_spans(
    text: str, prefixes: Iterable[re.Pattern[str]], skip: Callable[[str], bool]
) -> list[tuple[int, int]]:
    """The places of the quoted values that follow what each of ``prefixes`` matches, as (start,
    end) of the value with its quotes. A prefix ends where the value starts (a lookahead for the
    quote); ``skip(prefix)`` leaves one out (a name that holds no secret). A value that closes
    in plain quotes, whose first closing quote is the one it ends at, is the passes' own and is
    not given."""
    hits = sorted({(m.start(), m.end()) for pattern in prefixes for m in pattern.finditer(text)})
    lines = _Lines(text)
    spans: list[tuple[int, int]] = []
    done = 0
    for start, at in hits:
        if start < done or at >= len(text) or skip(text[start:at]):
            continue
        read = _value_end(text, at, lines)
        if read is None:
            continue
        end, closed = read
        if closed and text[at] != "\\" and text.find(text[at], at + 1, end) == end - 1:
            # The passes read it whole, and what is inside it is theirs: a name in it opens no
            # value of its own, or its span would take the closing quote the passes look for.
            done = end
            continue
        spans.append((at, end))
        done = end
    return spans

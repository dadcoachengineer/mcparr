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
        self._string_end = (-2, -1, -1)  # the answer, where it was asked from, its line's end
        self._start = 0
        self._quotes = (0, 0, 0)  # where the line starts, where it was counted to, and the count

    def end(self, place: int) -> int:
        if self._at < place:
            low = max(self._at, 0)
            breaks = (self._text.rfind("\n", low, place), self._text.rfind("\r", low, place))
            self._start = max(*breaks) + 1 if max(*breaks) != -1 else self._start
            found = _LINE_BREAK.search(self._text, place)
            self._at = found.start() if found is not None else len(self._text)
        return self._at

    def in_string(self, place: int) -> bool:
        """Whether ``place`` (one that :meth:`end` was asked for) stands between an odd number of
        double quotes that nothing escapes, from the start of its line: inside a JSON string."""
        line, counted, count = self._quotes
        if line != self._start or counted > place:
            line, counted, count = self._start, self._start, 0
        chunk = self._text[counted:place]
        count += chunk.count('"') - chunk.count('\\"')
        self._quotes = (line, place, count)
        return count % 2 == 1

    def string_end(self, pos: int, line_end: int) -> int:
        """:func:`_json_string_end` for places asked in order: an answer that still holds (nothing
        found up to the line's end, or a quote not yet passed) is not looked for again."""
        found, asked, line = self._string_end
        if line == line_end and asked <= pos and (found == -1 or found >= pos):
            return found
        found = _json_string_end(self._text, pos, line_end)
        self._string_end = (found, pos, line_end)
        return found


_KEY_CHARS: Final = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_AFTER_KEY: Final = re.compile(r"\s{0,8}:")
_STRING_END: Final = re.compile(r"\s{0,8}(?:[,}\]:]|$)")
_WORD_END: Final = re.compile(r"\S*")


def _opens_a_key(text: str, quote_at: int, backslashes: int, line_end: int) -> bool:
    """Whether the quote at ``quote_at`` opens a key (``"token": ``), not closes a value: a word,
    the same quote with the same backslashes, and a colon follow it."""
    word = _KEY_CHARS.match(text, quote_at + 1, line_end)
    if word is None:
        return False
    i = word.end()
    if text[i : i + backslashes] != "\\" * backslashes:
        return False
    i += backslashes
    return (
        i < line_end
        and text[i] == text[quote_at]
        and _AFTER_KEY.match(text, i + 1, line_end) is not None
    )


def _json_string_end(text: str, pos: int, limit: int) -> int:
    """Where the string that holds an apostrophe's value ends, in ``text[pos:limit]``, or -1: a
    double quote with no backslash before it, that a comma, a bracket, a colon or the end of the
    line follows. The value cannot go past it."""
    at = text.find('"', pos, limit)
    while at != -1:
        if text[at - 1] != "\\" and _STRING_END.match(text, at + 1, limit):
            return at
        at = text.find('"', at + 1, limit)
    return -1


def _small_word(text: str, at: int, line_end: int) -> int:
    """Where the word of small letters after an apostrophe at ``at`` ends (``'tis``,
    ``'forgotten"``), which no password is taken to be, or -1: the apostrophe is not a quote."""
    word = _WORD_END.match(text, at + 1, line_end)
    if word is None:
        return -1
    letters = word.group().rstrip("\"'.,;:!?)}]")
    if letters.isalpha() and letters.islower() and letters.isascii():
        return at + 1 + len(letters)
    return -1


def _value_end(text: str, at: int, lines: _Lines) -> tuple[int, bool] | None:
    """Where the quoted value that starts at ``at`` (backslashes and a quote) ends, and whether it
    closed; None for a value that is not read (an escaped single quote, which JSON never writes,
    and an apostrophe before a word of small letters, when no apostrophe follows it)."""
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
    # An apostrophe in a JSON string (``"it's a token: 'x"``, an odd number of double quotes before
    # it on its line): the value cannot go past the string's end.
    limit = line_end
    if quote == "'" and lines.in_string(i):
        string_end = lines.string_end(pos, line_end)
        if string_end != -1:
            limit = string_end
    while True:
        found = text.find(quote, pos, limit)
        if found == -1:
            if quote == "'":
                word_end = _small_word(text, i, line_end)
                if word_end != -1:
                    # Not a value. But a pass after this one would close it at the next apostrophe
                    # of the line, and take the arguments between: so the word alone is hidden
                    # then, and the sentence is left whole when no apostrophe follows.
                    return (word_end, False) if text.find("'", word_end, line_end) != -1 else None
            return limit, False
        backslashes = 0
        while found - backslashes > pos and text[found - backslashes - 1] == "\\":
            backslashes += 1
        extra = backslashes - k
        if extra >= 0 and extra % (2 * unit) == 0:
            if _opens_a_key(text, found, backslashes, line_end):
                return found - backslashes, False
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

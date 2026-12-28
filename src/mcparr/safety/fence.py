"""Fencing of untrusted text (PRD rule R5).

Every free-text value from a service (a title, a release or torrent name, an announce, a log line)
is returned as ``<<untrusted:SERVICE.FIELD>>text<</>>``. Inside the fence:

- line breaks and other whitespace controls become a single space;
- every other control, format (zero-width, bidi, soft hyphen), surrogate, private-use and unassigned
  character is removed, and so are the invisible fillers (combining grapheme joiner, Hangul fillers,
  braille blank, Khmer inherent vowels) and the variation selectors other than the emoji ones
  (U+FE0E, U+FE0F), which can smuggle hidden text;
- ``&``, ``<`` and ``>`` are escaped as ``&amp;``, ``&lt;`` and ``&gt;``, so the text cannot open or
  close a fence of its own;
- the text is capped at ``max_length`` characters before escaping, with a marker saying it was cut.
"""

from __future__ import annotations

import re
import unicodedata
from array import array
from collections.abc import Collection
from typing import Final

FENCE_CLOSE = "<</>>"
TRUNCATION_MARKER = "…[truncated]"
DEFAULT_MAX_LENGTH = 500

# A fence's opening or closing mark, as :func:`fence` writes it. Text inside a fence has no ``<``.
MARKS: Final = re.compile(rf"<<untrusted:[^<>]*>>|{re.escape(FENCE_CLOSE)}")

_LABEL = re.compile(r"[a-z][a-z0-9_]*")
_FIELD = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*")
# Whitespace that would break a line or a record: replaced by a space, not removed, so words stay
# apart.
_BREAKING_WHITESPACE = frozenset(["\t", "\n", "\v", "\f", "\r", "\x1c", "\x1d", "\x1e", "\x85"]) | {
    chr(0x2028),  # LINE SEPARATOR
    chr(0x2029),  # PARAGRAPH SEPARATOR
}
_REMOVED_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn"})
_INVISIBLE = frozenset(
    {chr(c) for c in (0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x180F, 0x2800, 0x3164, 0xFFA0)}
    | {chr(c) for c in range(0x180B, 0x180E)}
    | {chr(c) for c in range(0xFE00, 0xFE0E)}
    | {chr(c) for c in range(0xE0100, 0xE01F0)}
)
# The markup a fence escapes; the redactor also removes a held credential in this form.
MARKUP_ESCAPES: Final = str.maketrans({"&": "&amp;", "<": "&lt;", ">": "&gt;"})


def _removed(char: str) -> bool:
    return char in _INVISIBLE or unicodedata.category(char) in _REMOVED_CATEGORIES


def removes(char: str) -> bool:
    """Whether :func:`clean_text` removes ``char`` (rather than keep it, or make it a space)."""
    return char not in _BREAKING_WHITESPACE and _removed(char)


def clean_text(value: str) -> str:
    """Remove control, format and unassigned characters; turn line breaks into spaces."""
    if value.isprintable() and _INVISIBLE.isdisjoint(value):
        return value  # the usual case, at C speed: no line break, and nothing here is removed
    # Each character ``value`` holds is looked at once, however often it stands there.
    changed = {
        ord(char): " " if char in _BREAKING_WHITESPACE else None
        for char in set(value)
        if char in _BREAKING_WHITESPACE or _removed(char)
    }
    return value.translate(changed)


# Each line break as a space: text that reads as printable once its breaks are spaces, and holds
# no named invisible character, has nothing to remove (checked at C speed).
_BREAKS_AS_SPACES: Final = {ord(c): " " for c in _BREAKING_WHITESPACE}


def _nothing_removed(value: str) -> bool:
    return _INVISIBLE.isdisjoint(value) and (
        value.isprintable() or value.translate(_BREAKS_AS_SPACES).isprintable()
    )


def strip_invisible(value: str) -> str:
    """Remove what :func:`clean_text` removes, and keep line breaks, so a character the fence
    drops cannot hide a secret from the redactor (#167). Text bound for a fence is redacted as
    :func:`clean_text` gives it, one line, so a line break cannot either."""
    if _nothing_removed(value):
        return value  # the usual case, at C speed: nothing here is removed
    gone = _gone(value)
    return re.sub(f"[{re.escape(''.join(sorted(gone)))}]+", "", value) if gone else value


def _gone(value: str) -> set[str]:
    """The characters of ``value`` that :func:`strip_invisible` removes: each one ``value``
    holds is looked at once, however often it stands there."""
    return {c for c in set(value) if c not in _BREAKING_WHITESPACE and _removed(c)}


def one_line(value: str) -> str:
    """``value`` with each line break a space, as :func:`clean_text` makes it, and nothing
    removed: text bound for a fence is redacted in this form, so a line break the fence turns into
    a space hides no secret, and a character the fence removes is still seen where it stands
    (#167)."""
    if value.isprintable():
        return value
    return "".join(" " if c in _BREAKING_WHITESPACE else c for c in value)


def strip_invisible_map(value: str) -> tuple[str, array[int]] | None:
    """:func:`strip_invisible` of ``value`` and, for each character kept, where it stands in
    ``value``; None when nothing is removed. A held value is looked for in both (#167)."""
    if _nothing_removed(value) or not (gone := _gone(value)):
        return None
    kept = array("q")
    parts: list[str] = []
    done = 0
    for removed in re.finditer(f"[{re.escape(''.join(sorted(gone)))}]+", value):
        kept.extend(range(done, removed.start()))
        parts.append(value[done : removed.start()])
        done = removed.end()
    kept.extend(range(done, len(value)))
    parts.append(value[done:])
    return "".join(parts), kept


def fence(
    service: str,
    field: str,
    value: str,
    *,
    max_length: int = DEFAULT_MAX_LENGTH,
    whole: Collection[str] = (),
    cut: bool = False,
) -> str:
    """Return ``value`` cleaned, capped, escaped and wrapped in an untrusted-text fence.

    ``service`` and ``field`` are names chosen by MCParr's code, never by a service: a name that
    does not fit the label pattern is a programming error and raises ``ValueError``. The cap
    never splits one of ``whole`` (the redactor's markers): the text is cut before it instead.
    With ``cut``, ``value`` was cut to ``max_length`` already, and gets the notice of it.
    """
    if not _LABEL.fullmatch(service):
        raise ValueError(f"invalid fence service label: {service!r}")
    if not _FIELD.fullmatch(field):
        raise ValueError(f"invalid fence field label: {field!r}")
    if max_length < 1:
        raise ValueError("max_length must be at least 1")
    raw = value[: max_length * 4]
    text = clean_text(raw)
    if len(text) > max_length or len(raw) < len(value):
        text, cut = text[: _cut(text, max_length, whole)], True
    if cut:
        text += TRUNCATION_MARKER
    return f"<<untrusted:{service}.{field}>>{text.translate(MARKUP_ESCAPES)}{FENCE_CLOSE}"


def _cut(text: str, limit: int, whole: Collection[str]) -> int:
    """Where ``text`` is cut to ``limit`` characters: at ``limit``, or at the start of one of
    ``whole`` that a cut there would split, and so on back while a cut splits one (#333)."""
    cut = limit
    moved = True
    while moved:
        moved = False
        for mark in whole:
            # Only an occurrence that starts before the cut and ends after it fits this window.
            start = text.find(mark, max(0, cut - len(mark) + 1), cut + len(mark) - 1)
            if start != -1:
                cut, moved = start, True
    return cut


def marks_of(text: str) -> list[str] | None:
    """The fence marks of ``text`` in order, or None where an opening has no end of its own."""
    marks = MARKS.findall(text)
    paired = len(marks) % 2 == 0 and all(
        opening != FENCE_CLOSE and closing == FENCE_CLOSE
        for opening, closing in zip(marks[::2], marks[1::2], strict=True)
    )
    return marks if paired else None


def same_marks(before: str, after: str) -> bool:
    """Whether ``after`` has the fences of ``before``, each whole."""
    marks = marks_of(before)
    return marks is not None and marks_of(after) == marks

"""Fencing of untrusted text (PRD rule R5).

Every free-text value from a service (a title, a release or torrent name, an announce, a log line)
is returned as ``<<untrusted:SERVICE.FIELD>>text<</>>``. Inside the fence:

- line breaks and other whitespace controls become a single space;
- every other control, format (zero-width, bidi, soft hyphen), surrogate, private-use and unassigned
  character is removed;
- ``&``, ``<`` and ``>`` are escaped as ``&amp;``, ``&lt;`` and ``&gt;``, so the text cannot open or
  close a fence of its own;
- the text is capped at a length, with a marker saying it was cut.
"""

from __future__ import annotations

import re
import unicodedata

FENCE_CLOSE = "<</>>"
TRUNCATION_MARKER = "…[truncated]"
DEFAULT_MAX_LENGTH = 500

_LABEL = re.compile(r"^[a-z][a-z0-9_]*$")
_FIELD = re.compile(r"^[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*$")
# Whitespace that would break a line or a record: replaced by a space, not removed, so words stay
# apart.
_BREAKING_WHITESPACE = frozenset(["\t", "\n", "\v", "\f", "\r", "\x1c", "\x1d", "\x1e", "\x85"]) | {
    chr(0x2028),  # LINE SEPARATOR
    chr(0x2029),  # PARAGRAPH SEPARATOR
}
_REMOVED_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn"})
_ESCAPES = str.maketrans({"&": "&amp;", "<": "&lt;", ">": "&gt;"})


def clean_text(value: str) -> str:
    """Remove control, format and unassigned characters; turn line breaks into spaces."""
    out: list[str] = []
    for char in value:
        if char in _BREAKING_WHITESPACE:
            out.append(" ")
        elif unicodedata.category(char) not in _REMOVED_CATEGORIES:
            out.append(char)
    return "".join(out)


def fence(service: str, field: str, value: str, *, max_length: int = DEFAULT_MAX_LENGTH) -> str:
    """Return ``value`` cleaned, capped, escaped and wrapped in an untrusted-text fence.

    ``service`` and ``field`` are names chosen by MCParr's code, never by a service: a name that
    does not fit the label pattern is a programming error and raises ``ValueError``.
    """
    if not _LABEL.match(service):
        raise ValueError(f"invalid fence service label: {service!r}")
    if not _FIELD.match(field):
        raise ValueError(f"invalid fence field label: {field!r}")
    if max_length < 1:
        raise ValueError("max_length must be at least 1")
    text = clean_text(value)
    if len(text) > max_length:
        text = text[:max_length] + TRUNCATION_MARKER
    return f"<<untrusted:{service}.{field}>>{text.translate(_ESCAPES)}{FENCE_CLOSE}"

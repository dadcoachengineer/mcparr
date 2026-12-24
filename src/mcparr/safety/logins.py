"""A login in the path or the query of a link (#476).

IPTV providers put the user name and the password in the path of a stream link:

- ``/live/USER/PASSWORD/12345.ts``, and the same with ``movie`` and ``series``;
- ``/timeshift/USER/PASSWORD/60/2026-12-24:10-00/12345.ts``.

The shape is strict: the word, two parts, then a number with or without an extension (``.ts``,
``.m3u8``, ``.mkv``) as the last part of the path, which may be followed by a query. Both parts
are hidden. The link must have a host (``http://tv.example.net:8080/...``, ``tv.example.net/...``
or ``//tv.example.net/...``), or be the path of a request after an HTTP method (``GET /live/...``):
a path in a file system has neither, so ``/media/movie/Some Film/Extras/1.mkv`` is not read. A
link that has the shape is read whatever the parts hold, so a title with a host and a number
(``https://site.example/series/some-show/season-1/12``) is hidden too. The form with no word
(``/USER/PASSWORD/12345``) is not recognized: ``/user/repo/123`` looks the same.

In a query, the value of a user name parameter (``username``, ``user``, ``login``, ``uname``, ...)
is hidden when the same query has a password parameter, in any order (a password whose name is
written encoded, which the other passes do not read, is hidden too), with names and separators
written plain, percent-encoded, as ``&amp;`` or as JSON ``\\u0026``.

A link inside the query of another is read on its own. In text cut at a limit, a link that ends
where the text does has the parts after its word hidden when the shape is not whole yet. A link is
read once, left to right, so the time grows with the text.
"""

from __future__ import annotations

import re
from typing import Final
from urllib.parse import unquote

from mcparr.safety.links import _BARE_HOST, _HOST, _PATH, _SCHEME, _SEP, _SEPARATOR, _TAIL

__all__ = ["hide_logins"]

# The text must hold one of these for the pass to look further.
_WORTH_LOOKING: Final = re.compile(r"(?i)live|movie|series|timeshift|[?]|%3F")
_METHOD: Final = (
    r"(?i:(?<=GET )|(?<=POST )|(?<=HEAD )|(?<=PUT )|(?<=DELETE )|(?<=PATCH )|(?<=OPTIONS ))"
)
_NO_SCHEME: Final = rf"(?<![A-Za-z0-9:.]){_SEP}{{2}}{_HOST}"
_LINK: Final = re.compile(
    rf"(?:{_SCHEME}{_HOST}|{_NO_SCHEME}|{_BARE_HOST}|{_METHOD})" + _PATH + _TAIL
)
_WORDS: Final = frozenset({"live", "movie", "series", "timeshift"})
# A stream's number, with or without an extension; the start of a timeshift.
_STREAM: Final = re.compile(r"[0-9]+(?:\.[A-Za-z0-9]{1,5})?")
_MINUTES: Final = re.compile(r"[0-9]+")
_START: Final = re.compile(r"(?=[^0-9]*[0-9])[0-9A-Za-z:_-]{4,32}")
_MARKER_ONLY: Final = re.compile(r"\[REDACTED[A-Za-z0-9-]*\]")

_QUERY_SEPARATOR: Final = re.compile(r"(&amp;|&|%26|\\+u0026|;)", re.IGNORECASE)
_PASSWORD_NAME: Final = re.compile(r"(?:^|[_.\-\[])(?:pass|password|passwd|pwd)\]?$")
_USER_NAME: Final = re.compile(
    r"(?:^|[_.\-\[])(?:user|username|user_?name|login|uname|usr|account)\]?$|^u$"
)
_EQUALS: Final = re.compile(r"=|%3D", re.IGNORECASE)


def hide_logins(text: str, mark: str, cut: str = "") -> str:
    """``text`` with the user name and the password in the path of each stream link, and the user
    name beside a password in a query, replaced by ``mark``. ``cut`` is the note that ends a text
    cut to a limit."""
    if _WORTH_LOOKING.search(text) is None:
        return text
    body = text[: -len(cut)] if cut and text.endswith(cut) else text
    at_cut = body is not text
    hidden = _scan(body, mark, at_cut, 0)
    return hidden + cut if at_cut else hidden


# A link in the query of a link in the query of a link: past this depth the query is hidden whole,
# so the time stays linear.
_MOST_NESTED: Final = 6


def _scan(text: str, mark: str, at_cut: bool, depth: int) -> str:
    return _LINK.sub(lambda link: _login(link, mark, at_cut, len(text), depth), text)


def _login(link: re.Match[str], mark: str, at_cut: bool, end: int, depth: int) -> str:
    path, tail = link.group(1), link.group(2)
    front = link.group(0)[: link.start(1) - link.start()]
    cut = at_cut and link.end() == end
    if depth >= _MOST_NESTED and tail:
        return front + _hide_in_path(path, mark, cut=False) + tail[0] + mark
    inner = _scan(tail, mark, cut, depth + 1) if tail else tail
    return front + _hide_in_path(path, mark, cut=cut and not tail) + _hide_in_query(inner, mark)


def _hide_in_path(path: str, mark: str, *, cut: bool) -> str:
    pieces = _SEPARATOR.split(path)
    parts = pieces[2::2]
    for at, part in enumerate(parts):
        word = part.lower()
        if word not in _WORDS:
            continue
        after = parts[at + 1 :]
        whole = 5 if word == "timeshift" else 3
        whole_shape = len(after) == whole and _is_stream(word, after)
        if whole_shape or cut:
            for offset in (1, 2):
                if offset <= len(after):
                    pieces[2 * (at + offset) + 2] = mark
            break
    return "".join(pieces)


def _is_stream(word: str, after: list[str]) -> bool:
    if word != "timeshift":
        return _STREAM.fullmatch(after[2]) is not None
    return (
        _MINUTES.fullmatch(after[2]) is not None
        and _START.fullmatch(after[3]) is not None
        and _STREAM.fullmatch(after[4]) is not None
    )


def _hide_in_query(tail: str, mark: str) -> str:
    if not tail.startswith("?"):
        return tail
    items = _QUERY_SEPARATOR.split(tail[1:])
    names = [_name(item) for item in items[::2]]
    if not any(_PASSWORD_NAME.search(name) for name in names):
        return tail
    for at, name in enumerate(names):
        if _USER_NAME.search(name) or _PASSWORD_NAME.search(name):
            items[2 * at] = _with_value(items[2 * at], mark)
    return "?" + "".join(items)


def _name(item: str) -> str:
    return unquote(_EQUALS.split(item, maxsplit=1)[0]).lower()


def _with_value(item: str, mark: str) -> str:
    found = _EQUALS.search(item)
    if found is None:
        return item
    value = item[found.end() :]
    if not value or "://" in value or _MARKER_ONLY.fullmatch(value) is not None:
        return item
    return item[: found.end()] + mark

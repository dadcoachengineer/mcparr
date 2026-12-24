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

from mcparr.safety.links import _BARE_HOST, _HOST, _MARKER, _PATH, _SCHEME, _SEP, _SEPARATOR, _TAIL

__all__ = ["hide_logins"]

# The text must hold one of these for the pass to look further.
_WORTH_LOOKING: Final = re.compile(r"(?i)live|movie|series|timeshift|[?]|%(?:25)*3F|u003F")
_METHOD: Final = (
    r"(?i:(?<=GET )|(?<=POST )|(?<=HEAD )|(?<=PUT )|(?<=DELETE )|(?<=PATCH )|(?<=OPTIONS ))"
)
_NO_SCHEME: Final = rf"(?<![A-Za-z0-9:.]){_SEP}{{2}}{_HOST}"
# A path alone (``/get.php?username=U&password=P``) has only its query read: a path in a file
# system looks the same, so its parts are not.
_BARE_PATH: Final = rf"(?P<bare>)(?<![A-Za-z0-9._:/\\%-])(?<!(?<!\])@)(?={_SEP})"
_LINK: Final = re.compile(
    rf"(?:{_SCHEME}{_HOST}|{_NO_SCHEME}|{_BARE_HOST}|{_METHOD}|{_BARE_PATH})" + _PATH + _TAIL
)
_WORDS: Final = frozenset({"live", "movie", "series", "timeshift"})
# A stream's number, with or without an extension; the start of a timeshift.
# The number and its extension are the start of the last part: what follows them, if it does not
# go on the run of letters and digits (``1.ts.``, ``1.ts,``, ``1.ts:``, ``1.ts&quot;``), does not
# matter.
_STREAM: Final = re.compile(rf"(?:[0-9]+(?:\.[A-Za-z0-9]{{1,5}})?|{_MARKER})(?![A-Za-z0-9])")
_MINUTES: Final = re.compile(r"[0-9]+(?![A-Za-z0-9])")
_START: Final = re.compile(r"(?=[^0-9]*[0-9])[0-9A-Za-z:_-]{4,32}(?![0-9A-Za-z:_-])")
_MARKER_ONLY: Final = re.compile(_MARKER)

# The ``?`` that starts a query, the ``&`` between its items and the ``=`` in an item, written
# plain, percent-encoded any number of times (as the ``/`` of a path is, see ``_SEP``) or as a
# JSON escape.
# A backslash, which may itself be percent-encoded when a link with a JSON escape in it is.
_BACKSLASHES: Final = r"(?:\\|%(?:25)*+5C)++"
_QUERY_START: Final = re.compile(rf"\?|%(?:25)*+3F|{_BACKSLASHES}u003F", re.IGNORECASE)
_QUERY_SEPARATOR: Final = re.compile(
    rf"((?:&|%(?:25)*+26)(?:amp(?:;|%(?:25)*+3B))?|{_BACKSLASHES}u0026|;|%(?:25)*+3B)",
    re.IGNORECASE,
)
# A secret's name, as the masker reads one: a password, a key, a token (``password[]=``). A bare
# ``p`` is one only beside a user name (see ``_hide_in_query``): ``?p=2`` is a page.
_PASSWORD_NAME: Final = re.compile(
    r"(?:^|[_.\-\[])(?:pass|password|passwd|pwd|secret|key|apikey|api_key|token)(?:\[\])?\]?$"
)
_SHORT_NAME: Final = re.compile(r"p(?:\[\])?")
_USER_NAME: Final = re.compile(
    r"(?:^|[_.\-\[])(?:user|username|user_?name|login|uname|usr|account)(?:\[\])?\]?$|^u$"
)
_ESCAPE_BEGUN: Final = re.compile(r"\\u[0-9A-Fa-f]{0,3}\Z")
_DIGITS: Final = re.compile(r"[0-9]+")
_EQUALS: Final = re.compile(rf"=|%(?:25)*+3D|{_BACKSLASHES}u003D", re.IGNORECASE)


def hide_logins(text: str, mark: str, cut: str = "") -> str:
    """``text`` with the user name and the password in the path of each stream link, and the user
    name beside a password in a query, replaced by ``mark``. ``cut`` is the note that ends a text
    cut to a limit."""
    if _WORTH_LOOKING.search(text) is None:
        return text
    body = text[: -len(cut)] if cut and text.endswith(cut) else text
    at_cut = body is not text
    # A backslash that ends a cut text starts an escape the cut took away (``\``, ``\u00``): it
    # belongs to the link.
    stripped = _without_begun_escape(body) if at_cut else body
    hidden = _scan(stripped, mark, at_cut, 0) + body[len(stripped) :]
    return hidden + cut if at_cut else hidden


# A link in the query of a link in the query of a link: past this depth the query is hidden whole,
# so the time stays linear.
_MOST_NESTED: Final = 6
# The most times a name in a query is read as percent-encoded.
_MOST_DECODED: Final = 6
# The name of an item that is still encoded after that many readings.
_TOO_DEEP: Final = "\x00"


def _without_begun_escape(body: str) -> str:
    # Only the last 5 characters are looked at, so the time does not grow with a run of backslashes.
    tail = body[-5:]
    found = _ESCAPE_BEGUN.search(tail)
    kept = body[: len(body) - len(tail) + found.start()] if found else body
    return kept.rstrip("\\")


def _scan(text: str, mark: str, at_cut: bool, depth: int) -> str:
    return _LINK.sub(lambda link: _login(link, mark, at_cut, len(text), depth), text)


def _login(link: re.Match[str], mark: str, at_cut: bool, end: int, depth: int) -> str:
    # The groups: the empty one that marks a bare path, then the path, then the query.
    path, tail = link.group(2), link.group(3)
    front = link.group(0)[: link.start(2) - link.start()]
    bare = link.group("bare") is not None
    cut = at_cut and link.end() == end
    if depth >= _MOST_NESTED and tail:
        shown = path if bare else _hide_in_path(path, mark, cut=False)
        return front + shown + tail[0] + mark
    if not tail:
        # A link written whole in percent-encoding has its ``?`` in its last part of the path.
        found = _QUERY_START.search(path)
        if found is not None:
            path, tail = path[: found.start()], path[found.start() :]
    inner = _scan(tail, mark, cut, depth + 1) if tail else tail
    shown = path if bare else _hide_in_path(path, mark, cut=cut and not tail)
    return front + shown + _hide_in_query(inner, mark, cut=cut)


def _hide_in_path(path: str, mark: str, *, cut: bool) -> str:
    pieces = _SEPARATOR.split(path)
    # The parts are the even pieces. From a word on, only the parts up to the one that starts with
    # the number count: what follows it, whatever it holds (``1.m3u8|Referer=http://a.example/``),
    # does not matter.
    count = len(pieces) // 2 + 1
    for at in range(1, count):
        word = pieces[2 * at].lower()
        if word not in _WORDS:
            continue
        after = count - at - 1
        whole = 5 if word == "timeshift" else 3
        if (after >= whole and _is_stream(word, pieces, at)) or cut:
            for offset in (1, 2):
                if offset <= after:
                    pieces[2 * (at + offset)] = mark
            break
    return "".join(pieces)


def _is_stream(word: str, pieces: list[str], at: int) -> bool:
    """Whether the parts after ``pieces[2 * at]`` are the end of a stream's path."""
    if word != "timeshift":
        return _STREAM.match(pieces[2 * (at + 3)]) is not None
    return (
        _MINUTES.match(pieces[2 * (at + 3)]) is not None
        and _START.match(pieces[2 * (at + 4)]) is not None
        and _STREAM.match(pieces[2 * (at + 5)]) is not None
    )


def _hide_in_query(tail: str, mark: str, *, cut: bool) -> str:
    start = _QUERY_START.match(tail)
    if start is None:
        return tail
    items = _QUERY_SEPARATOR.split(tail[start.end() :])
    names = [_name(item) for item in items[::2]]
    # A name that is still encoded where the reading ends is no readable text: its value is hidden.
    secret = {
        at for at, name in enumerate(names) if name == _TOO_DEEP or _PASSWORD_NAME.search(name)
    }
    # A ``p`` stands for a password only right beside a user name, and not when both are digits
    # alone (``?user=5&p=2``).
    for at, name in enumerate(names):
        if _SHORT_NAME.fullmatch(name):
            for near in (at - 1, at + 1):
                beside = 0 <= near < len(names) and _USER_NAME.search(names[near])
                if beside and not _both_numbers(items[2 * at], items[2 * near]):
                    secret.update((at, near))
    # A query cut in this link may be cut before the password: the user name is hidden as it is.
    if not cut and not secret:
        return tail
    for at, name in enumerate(names):
        if at in secret or _USER_NAME.search(name):
            items[2 * at] = _with_value(items[2 * at], mark)
    return start.group(0) + "".join(items)


def _both_numbers(first: str, second: str) -> bool:
    values = [_EQUALS.split(item, maxsplit=1)[1:] for item in (first, second)]
    return all(v and _DIGITS.fullmatch(v[0]) for v in values)


def _name(item: str) -> str:
    name = _EQUALS.split(item, maxsplit=1)[0]
    # Read as deeply as the path is (``_SEP``): until it no longer changes, and no more than the
    # text can hold (each round takes off at least one ``%``).
    for _ in range(_MOST_DECODED):
        decoded = unquote(name)
        if decoded == name:
            return name.lower()
        name = decoded
    return name.lower() if unquote(name) == name else _TOO_DEEP


def _with_value(item: str, mark: str) -> str:
    found = _EQUALS.search(item)
    if found is None:
        return item
    value = item[found.end() :]
    if not value or "://" in value or _MARKER_ONLY.fullmatch(value) is not None:
        return item
    return item[: found.end()] + mark

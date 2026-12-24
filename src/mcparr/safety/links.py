"""The path of a link, where a tracker puts the user's passkey (#444).

A tracker's download link has the passkey in its path, as in
``https://tracker.example/download/123/KEY``, and so do RSS and torrent links. The redactor's
other passes know a key by its shape alone: hex of 32 or more, or 20 or more mixed letters and
digits that change class often. Here the place says more. In a link whose path has a segment that
names a download, an RSS feed or a torrent, a run of :data:`KEY_LENGTH` or more letters and digits
is hidden, unless it is plain:

- a number (digits alone, of any length);
- words: each part of it is a word that reads as one (vowels in at least 1 of 4 letters, and never
  more than 3 consonants in a row), a number of up to 8 digits, or an acronym of 3 to 5 capitals,
  where the parts are the words of a camel-cased name and the digits beside letters.

That keeps a release's name, a slug and the name of a file (all of which have a ``.``, ``-`` or
``_`` between their words, or read as words) and hides a key, which reads as neither. A run is
read between the characters that are neither a letter nor a digit, so a key with a ``-`` or a ``_``
in it is read in pieces, and a key of small letters alone may read as words (measured: see the
changelog).

The link is found plain, percent-encoded (``https%3A%2F%2F``), JSON-escaped (``https:\\/\\/``) and
in quotes or brackets, which end its path. A link is read once, left to right, with no part of the
text read twice: the time grows with the text.
"""

from __future__ import annotations

import re
from typing import Final

__all__ = ["KEY_LENGTH", "hide_download_links", "hide_link_paths", "is_plain"]

# From this length a run of letters and digits in a link's path is read as a key unless it is plain.
KEY_LENGTH: Final = 16

# The words a text must hold, in any case, for the pass to look for a link in it: a superset of
# what ``_NAMES`` finds, so that text with none costs one search.
_KEY_WORDS: Final = re.compile(
    r"(?i)download|torrent|rss|nzb|dl|(?:/|%(?:25)*2f|u002f|\\)d(?:/|%(?:25)*2f|\\|\.|$)"
)
# A part of a path that names a download, an RSS feed or a torrent: the word inside the part's
# name (``torrent_download``, ``rssdownload.php``, ``getrss``), ``rss`` or ``dl`` only where no
# letter is beside it (``cross`` and ``address`` have no ``rss`` of their own), or ``d`` alone.
_NAMES: Final = re.compile(
    r"download|torrent|^rss|rss$|(?<![a-z])rss(?![a-z])|(?<![a-z])dl(?![a-z])|^d$"
)

# The slash of a path, as it is written plain, JSON-escaped (once or in JSON in JSON, any number of
# backslashes), percent-encoded (any number of times) or as a JSON ``\u``.
_SEP: Final = r"(?:/|\\+/|%(?:25)*+2[Ff]|\\+u002[Ff])"
_COLON: Final = r"(?::|%(?:25)*+3[Aa]|\\+u003[Aa])"
_SEPARATOR: Final = re.compile(rf"({_SEP})")
# A marker a pass left in a path stays in it whole, whatever it holds.
# Its number or its tag may follow (``[REDACTED-IP-1]``, a sentinel's ``~`` and ``^``).
_MARKER: Final = r"\[REDACTED[A-Za-z0-9~^-]*\]"
# A marker, or one in the brackets of an IPv6 address that was hidden (``[[REDACTED-IP]]``).
_HIDDEN: Final = rf"(?:\[(?:{_MARKER})\]|{_MARKER})"
# A value that a call holds, marked before the passes run (see ``redact.HELD_MARK``).
HELD_MARK: Final = "zqmcparrheldzq"
_HOST: Final = (
    # The host: up to the first slash, the end of the address (a quote, a bracket, a "?" or a "#")
    # or white space. A bracketed address and a marker are part of it.
    rf"(?:{_HIDDEN}|\[[0-9A-Fa-f:.]*\]|(?!{_SEP})[^\s\\?#\"'<>()\[\]{{}}`])*+"
)
# The path: one or more slashes and what follows each, up to the next slash.
_PATH: Final = rf"((?:{_SEP}(?:{_HIDDEN}|(?!{_SEP})[^\s\\?#\"'<>()\[\]{{}}`])*+)++)"
# What follows it: a query or a fragment, read for keys as the path is.
_TAIL: Final = (
    rf"((?:[?#](?:{_HIDDEN}|\[\]|\\+(?=/|u00[0-9A-Fa-f]{{2}})|[^\s\\\"'<>()\[\]{{}}`])*+)*+)"
)
_SCHEME: Final = rf"(?<![A-Za-z0-9])(?i:https?){_COLON}{_SEP}{{2}}"
# A link with a scheme: autobrr hides the path of such a link whole.
_LINK: Final = re.compile(_SCHEME + _HOST + _PATH)
# A host with no scheme (``tv.example.net:8080/...``), where a slash follows.
# A label of a host name: plain characters and markers, in any order (``192.0.2.1.nip.io`` hidden
# by an earlier pass reads ``[REDACTED-IP].nip.io``, and two markers may sit side by side).
# A plain character of a host that does not start a held value.
_PLAIN: Final = rf"(?:(?!{HELD_MARK})[A-Za-z0-9-])"
_LABEL: Final = rf"(?:{_HIDDEN}|{HELD_MARK}|[A-Za-z0-9-])++"
_BARE_HOST: Final = (
    # A name of labels joined by dots, with a dot or a marker in it.
    rf"(?:(?<![A-Za-z0-9.@_/\\%-])(?:{_LABEL}(?:\.{_LABEL})++|{_PLAIN}*+(?:(?:{_HIDDEN}|{HELD_MARK})"
    rf"{_PLAIN}*+)++(?:[.@]{_LABEL})*+)(?:{_COLON}[0-9]{{1,5}})?+(?={_SEP})"
    # An IPv6 address in brackets that is percent-encoded (``%5B2001%3Adb8%3A%3A1%5D``).
    rf"|(?<![A-Za-z0-9._/\\%-])(?<!(?<!\])@)%(?:25)*+5B(?:[A-Za-z0-9.-]|%(?:25)*+[0-9A-Fa-f]{{2}})*?"
    rf"%(?:25)*+5D(?:{_COLON}[0-9]{{1,5}})?+(?={_SEP}))"
)
# A link as a log writes it: with a scheme, with a host and no scheme (``//host/...`` is a path
# alone, whole), or a path alone (``GET /download/12/KEY``).
_ANY_LINK: Final = re.compile(
    rf"(?:{_SCHEME}{_HOST}"
    rf"|{_BARE_HOST}"
    rf"|(?<![A-Za-z0-9._:/\\%-])(?<!(?<!\])@)(?={_SEP}))" + _PATH + _TAIL
)
_RUN: Final = re.compile(r"[A-Za-z0-9]+")
_PARTS: Final = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+")
_VOWELS: Final = frozenset("aeiou")
_MOST_CONSONANTS: Final = 3
_ACRONYM: Final = range(3, 6)
_MOST_DIGITS: Final = 8
# The small words of a CamelCase name (``LordOfTheRings``), which have no vowel to spare.
_SMALL_WORDS: Final = frozenset(
    {"of", "to", "in", "on", "at", "by", "is", "it", "or", "an", "as", "be", "do", "go", "he"}
    | {"if", "me", "my", "no", "so", "up", "us", "we"}
)


def _reads_as_word(letters: str) -> bool:
    """Whether ``letters`` (3 or more, one case) have vowels in 1 of 4 and no run of more than
    3 consonants."""
    lower = letters.lower()
    if len(lower) < 3 or sum(c in _VOWELS for c in lower) * 4 < len(lower):
        return False
    consonants = 0
    for char in lower:
        consonants = 0 if char in _VOWELS else consonants + 1
        if consonants > _MOST_CONSONANTS:
            return False
    return True


# A title written as words: each starts with one capital and has two or more small letters after
# it, with a small word (``Of``, ``To``) or a Roman numeral (``II``) in between.
_TITLE_WORD: Final = r"(?:[A-Z][a-z]{2,}|[A-Z][a-z]|II|III|IV|VI|VII|VIII|IX|XI|XII)"
_TITLE: Final = re.compile(rf"{_TITLE_WORD}+")
_TITLE_WORDS: Final = re.compile(r"[A-Z][a-z]+")


# The longest word of a title: a run of one capital and small letters alone, longer than this, is
# read as a word only by its vowels.
_MOST_TITLE_WORD: Final = 15


def _is_a_title(run: str) -> bool:
    return _TITLE.fullmatch(run) is not None and all(
        (len(word) != 2 or word.lower() in _SMALL_WORDS) and len(word) <= _MOST_TITLE_WORD
        for word in _TITLE_WORDS.findall(run)
    )


def is_plain(run: str) -> bool:
    """Whether ``run``, letters and digits alone, is a number or words (see the module)."""
    if run.isdigit():
        return True
    if len(run) >= KEY_LENGTH and run == run.upper():
        # Capitals alone, with or without digits: no title or file name has so long a word.
        return False
    if _is_a_title(run):
        return True
    for part in _PARTS.findall(run):
        if part.isdigit():
            if len(part) > _MOST_DIGITS:
                return False
        elif part.isupper():
            if len(part) not in _ACRONYM and not _reads_as_word(part):
                return False
        elif not _reads_as_word(part) and part.lower() not in _SMALL_WORDS:
            return False
    return True


def _names_a_download(path: str) -> bool:
    """Whether a part of ``path`` names a download, read without its extension (``getrss.php``), or
    ends in ``.torrent`` or ``.nzb``, which is one whatever comes before."""
    for part in _SEPARATOR.split(path)[::2]:
        name = part.lower()
        if name.endswith((".torrent", ".nzb")) or _NAMES.search(name.split(".", 1)[0]):
            return True
    return False


def _hide_key_runs(path: str, mark: str, *, cut: bool) -> str:
    """``path`` with each run of a key's length that is not plain replaced by ``mark``. With
    ``cut``, the path was cut where it ends: its last run is hidden whatever it is, since it may be
    the front of a key."""
    pieces = _SEPARATOR.split(path)
    for index in range(0, len(pieces), 2):
        piece = pieces[index]
        last = cut and index == len(pieces) - 1
        if len(piece) >= KEY_LENGTH or last:
            pieces[index] = _RUN.sub(lambda run, last=last: _hidden(run, mark, last), piece)
    return "".join(pieces)


def _hidden(run: re.Match[str], mark: str, last: bool) -> str:
    found = run.group()
    if last and run.end() == len(run.string):
        return mark
    return found if len(found) < KEY_LENGTH or is_plain(found) else mark


def hide_download_links(text: str, mark: str, cut: str = "") -> str:
    """``text`` with the keys in the path, the query and the fragment of each download, RSS or
    torrent link hidden. ``cut`` is the note that ends a text cut to a limit: a link that ends
    where it starts has its last run hidden, whatever it is."""
    if _KEY_WORDS.search(text) is None:
        return text
    body = text[: -len(cut)] if cut and text.endswith(cut) else text
    at_cut = body is not text
    hidden = _scan(body, mark, at_cut, 0)
    return hidden + cut if at_cut else hidden


# A link in the query of a link in the query of a link: past this depth the rest of the query is
# read as a key's runs (every run of a key's length that is not plain), so the time stays linear.
_MOST_NESTED: Final = 6


def _scan(text: str, mark: str, at_cut: bool, depth: int) -> str:
    return _ANY_LINK.sub(lambda link: _download(link, mark, at_cut, len(text), depth), text)


def _download(link: re.Match[str], mark: str, at_cut: bool, end: int, depth: int) -> str:
    path, tail = link.group(1), link.group(2)
    cut = at_cut and link.end() == end
    if not _names_a_download(path):
        # A link in the query of another (``/go?u=https://host/download/KEY``) is read on its own.
        if not tail:
            return link.group(0)
        front = link.group(0)[: link.start(2) - link.start()]
        if depth >= _MOST_NESTED:
            return front + _hide_key_runs(tail, mark, cut=cut)
        return front + _scan(tail, mark, cut, depth + 1)
    front = link.group(0)[: link.start(1) - link.start()]
    return (
        front
        + _hide_key_runs(path, mark, cut=cut and not tail)
        + _hide_key_runs(tail, mark, cut=cut)
    )


def hide_link_paths(text: str, mark: str) -> str:
    """``text`` with the whole path of each link, after its first slash, replaced by ``mark``, so
    no part of it that could be a key shows."""
    return _LINK.sub(lambda link: _path_hidden(link, mark), text)


def _path_hidden(link: re.Match[str], mark: str) -> str:
    path = link.group(1)
    first = _SEPARATOR.match(path)
    if first is None or first.end() == len(path):
        return link.group(0)
    return link.group(0)[: link.start(1) - link.start() + first.end()] + mark

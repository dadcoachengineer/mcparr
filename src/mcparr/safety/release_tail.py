"""The tail of a release name, for the token pass of the redactor (#383).

The token pass hides a run of 20 or more letters, digits, ``-`` and ``_`` that mixes capitals,
small letters and digits and changes class often. A release name's codec and group
(``H265-LongExampleGr0up``) is one such run, and it was hidden as if it were a key.

A run is the tail of a release name, and shows, only where all of these hold:

- it starts with a known codec, source or audio tag and a dash (``x265-``), the tag standing at the
  start of the run or after a ``-`` or ``_`` (a name joined with underscores), or it is the dash
  and the group after a bracketed tag (``[x264]-Group``, which Sonarr and Radarr write);
- the group that follows the tag, and any run before the tag, are shorter than ``TAIL_LIMIT``
  characters, the length from which a run alone is read as a key. A key of that length or more
  after a tag stays hidden as the token pass hides it, whatever it looks like;
- no ``=`` follows the run, as one follows the name of a parameter, whose value the passes after
  the token pass hide;
- the run stands after a dot, a white space, ``[`` or ``(``, as a release name has it, and not at
  the start of the text, after ``=``, ``:``, ``/``, a quote or any other mark;
- the word before it (a name like ``key``, ``token`` or ``password``, also with ``is`` between)
  is not the name of a credential, and the white-space-delimited word it is in has no ``?`` or
  ``&``, which a URL's query has.

The rule is asked only of a run the token pass hides, so it can only show text that the pass
hid, and never one that a key alone would show (see ``redact._token_like``). What decides it is
read without a bound by a guess at a value's length: the word's ``?`` and ``&`` are found in the
whole text, once, and the credential word is read back from the start of the run.
"""

from __future__ import annotations

import bisect
import re
from collections.abc import Callable
from typing import Final

__all__ = ["TAIL_LIMIT", "Tails"]

# The length of a group, or of what is before a tag, from which a run is a key and not a name.
# It is the length at which the token pass starts to read a run, so that a key of 20 or more
# characters after a tag is hidden as it is on its own, and one of 16 to 19, which no pass hides
# on its own, is shown as it is there.
TAIL_LIMIT: Final = 20

# Codec, source and audio tags that release names write before the group (Sonarr, Radarr, autobrr
# and the scene's naming rules). Tags of two letters (``nf``, ``dd``, ``dl``) are left out: a random
# key holds one between two dashes more often than it holds a longer tag (measured, see #383).
_TAGS: Final = (
    r"[hx]26[45]|avc|hevc|av1|xvid|divx|vp9|mpeg2|vc-?1"
    r"|web|webrip|webdl|hdtv|pdtv|sdtv|bluray|bdrip|brrip|dvdrip|hdrip|remux|dvd"
    r"|aac|ac3|eac3|ddp|dts|truehd|flac|opus|atmos|10bit|8bit|hdr|hdr10"
)
_TAG_DASH: Final = re.compile(rf"(?i)(?:^|(?<=[_-]))(?:{_TAGS})-")
_BRACKETED: Final = re.compile(rf"(?i)(?:^|[\[(._ -])(?:{_TAGS})[\]) ]{{1,2}}\Z")
_DOT_BEFORE_NUMBER: Final = re.compile(r"(?i)[hx]\.\Z")
_BEFORE: Final = frozenset(".[(")
_SKIPPED: Final = frozenset(":=.[(")
_NAME_BEFORE: Final = re.compile(r"[A-Za-z0-9_-]{1,90}\Z")
_CONNECTORS: Final = frozenset({"is", "was", "are"})
_WORD: Final = re.compile(r"\S+")
# What the passes after the token pass read after a marker: a value after its ``=``, which they
# would mask. A run that a ``=`` follows is a name of a parameter, not a release name's tail.
_EQUALS: Final = re.compile(r"[ \t]{0,8}(?:=|%3[Dd])")
_BRACKET_LOOK: Final = 48


class Tails:
    """Whether a run of ``text`` is a release name's tail. Made once for a text: what it reads
    of the whole text (where the words with a ``?`` or an ``&`` are) it reads once, when asked."""

    def __init__(self, text: str, is_credential_name: Callable[[str], bool]) -> None:
        self._text = text
        self._is_name = is_credential_name
        self._queries: tuple[list[int], list[int]] | None = None

    def is_tail(self, start: int, end: int) -> bool:
        """Whether ``text[start:end]``, a run the token pass hides, is a release name's tail."""
        if start == 0 or not self._split(start, end):
            return False
        if _EQUALS.match(self._text, end):
            return False
        return not self._in_query(start) and not self._after_credential(start)

    def _split(self, start: int, end: int) -> bool:
        """The shape: a tag and a dash, and a group and what is before the tag shorter than the
        limit, standing where a release name's tail stands."""
        text = self._text
        before = text[start - 1]
        run = text[start:end]
        if run[0] == "-":
            if before not in "]) " or not _BRACKETED.search(
                text, max(0, start - _BRACKET_LOOK), start
            ):
                return False
            return len(run) - 1 < TAIL_LIMIT
        if not (before in _BEFORE or before.isspace()):
            return False
        found = _TAG_DASH.search(run)
        if found is None and run[:3] in ("264", "265") and run[3:4] == "-":
            # ``H.264-Group``: the dot split the tag, and the run starts after it.
            if _DOT_BEFORE_NUMBER.search(text, max(0, start - 2), start) is None:
                return False
            return len(run) - 4 < TAIL_LIMIT
        if found is None:
            return False
        return found.start() < TAIL_LIMIT and len(run) - found.end() < TAIL_LIMIT

    def _in_query(self, start: int) -> bool:
        """Whether the word of ``start`` (between white space) holds a ``?`` or an ``&``."""
        if self._queries is None:
            starts: list[int] = []
            ends: list[int] = []
            if "?" in self._text or "&" in self._text:
                for word in _WORD.finditer(self._text):
                    if "?" in word.group() or "&" in word.group():
                        starts.append(word.start())
                        ends.append(word.end())
            self._queries = (starts, ends)
        starts, ends = self._queries
        if not starts:
            return False
        i = bisect.bisect_right(starts, start) - 1
        return i >= 0 and start < ends[i]

    def _after_credential(self, start: int) -> bool:
        """Whether the word before ``start`` is a credential's name, with only white space or one
        of ``:=.[(`` between, and ``is`` or ``was`` or ``are`` as a word that may stand between."""
        text = self._text
        end = self._skip_back(start)
        for _ in range(2):
            found = _NAME_BEFORE.search(text, max(0, end - 90), end)
            if found is None:
                return False
            word = found.group()
            if word.lower() in _CONNECTORS:
                end = self._skip_back(found.start())
                continue
            return self._is_name(word)
        return False

    def _skip_back(self, at: int) -> int:
        text = self._text
        while at > 0 and (text[at - 1] in _SKIPPED or text[at - 1].isspace()):
            at -= 1
        return at

"""What MCParr names itself stays readable, though a held user name has the same text (#517).

An instance's name, an app's kind and a tool's name are MCParr's own: the kinds are public and the
instance's name is the operator's, which an assistant needs to name in its next call. NZBGet's
default login name is ``nzbget``, so hiding the user name hid MCParr's own words. A held user
name is left alone where it is one of those names, as a word of its own, outside every fence.

What stands outside the fences of a text is MCParr's own, not a list of fields: every text from a
service is fenced (``mcparr.safety.fence``), and the fence escapes ``<`` and ``>``, so a service's
text cannot close one and put its own words outside. A text with a fence not closed is fenced to
its end. This holds for a structured field too, whose string carries its fence. Nothing else is
let go: a held password, key or cookie (a value that is not held only as a user name), a user name
that is not one of the names, one inside a fence, one that overlaps another held value, and one
inside a longer word.
"""

from __future__ import annotations

import re
import weakref
from bisect import bisect_left, bisect_right
from collections.abc import Collection, Iterable
from typing import Final

from mcparr.safety.redact import HeldSecrets, _masked

__all__ = ["own_split", "quoted_name", "scrub_keeping_own", "without_own_user_names"]


def quoted_name(name: str) -> str:
    """``name`` for a line that puts it in quotes (``qbt ("Kids' shows"): ok``): a backslash and a
    quote are escaped, so a name with quotes or brackets cannot end the quotes early (#468)."""
    return name.replace("\\", "\\\\").replace('"', '\\"')


_FENCE: Final = re.compile(r"<<untrusted:.*?(?:<</>>|\Z)", re.DOTALL)
_WORD: Final = re.compile(r"[A-Za-z0-9_.\-]+")
# The most dots and hyphens a word may have at each end and still be a name (``(nzbget.)``).
_EDGE_LIMIT: Final = 8


class _Own:
    """The held user names that are also a name MCParr gives itself (a kind, an instance, a tool),
    and what is held besides: a held password, key or cookie is never in ``exempt``, for a value
    held as one is not a user name (see ``HeldSecrets.user_names``)."""

    def __init__(self, held: HeldSecrets, names: frozenset[str]) -> None:
        exempt = [v for v in held.user_names if v.casefold() in names]
        self.names = names
        # A word longer than the longest name, with the dots and hyphens that are cut from its
        # ends (:func:`_word_at`), is not one of them: it is not cut out to be compared.
        self.longest = max(map(len, names), default=0)
        self.exempt = HeldSecrets(exempt, watch=exempt, user_names=exempt)
        # What either finds is noted where ``held``'s own search would note it: the warning that a
        # user name was found in text MCParr returned reads ``held.seen``.
        self.exempt.seen = held.seen
        rest = [v for v in held.values if v not in exempt]
        self.rest = HeldSecrets(
            rest,
            watch=[v for v in held.watch if v not in exempt],
            user_names=[v for v in held.user_names if v not in exempt],
        )
        self.rest.seen = held.seen


_OWN_CACHE: Final[weakref.WeakKeyDictionary[HeldSecrets, dict[frozenset[str], _Own | None]]] = (
    weakref.WeakKeyDictionary()
)


def own_split(held: HeldSecrets, names: Collection[str]) -> _Own | None:
    """What a held user name that is one of MCParr's own ``names`` is left alone for (#517), or
    None where no held user name is one: the check is then as it was."""
    wanted = frozenset(n.casefold() for n in names if n)
    if not held.user_names or not any(v.casefold() in wanted for v in held.user_names):
        return None
    cache = _OWN_CACHE.setdefault(held, {})
    if wanted not in cache:
        cache[wanted] = _Own(held, wanted)
    return cache[wanted]


class _Runs:
    """Disjoint, sorted runs of a text, looked up by bisection: whether a span touches one."""

    def __init__(self, spans: Iterable[tuple[int, int]]) -> None:
        merged: list[tuple[int, int]] = []
        for start, end in sorted(spans):
            if merged and start < merged[-1][1]:
                merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
            else:
                merged.append((start, end))
        self.starts = [s for s, _ in merged]
        self.ends = [e for _, e in merged]

    def touches(self, start: int, end: int) -> bool:
        """Whether a run overlaps ``text[start:end]``: of the runs that begin before ``end``, the
        last one reaches furthest, so only it is looked at."""
        at = bisect_left(self.starts, end) - 1
        return at >= 0 and self.ends[at] > start

    def containing(self, index: int) -> tuple[int, int] | None:
        at = bisect_right(self.starts, index) - 1
        return (self.starts[at], self.ends[at]) if at >= 0 and self.ends[at] > index else None


def scrub_keeping_own(own: _Own, text: str, label: re.Match[str] | None = None) -> str:
    """``text`` with every held value hidden, as :meth:`HeldSecrets.scrub_outside` hides them,
    except a held user name that is one of MCParr's own names where it stands outside every fence
    of the text, as a word of its own (a name, a path piece, never a part of a longer word). What
    stands outside the fences is MCParr's own text: a service's text is fenced, and the fence
    escapes ``<`` so a service cannot close one. A value inside a fence (one never closed runs to
    the end), one that overlaps a held value of any other kind, and a value in a word that is not
    MCParr's own name are hidden. The fences and the words are found once, and each value looks
    them up, so the time grows with the text."""
    fences = _Runs(m.span() for m in _FENCE.finditer(text))
    rest = own.rest._spans(text)
    others = _Runs(rest)
    words = _Runs(m.span() for m in _WORD.finditer(text))
    spans = list(rest)
    kept = False
    for a, b in own.exempt._spans(text, note=False):
        if fences.touches(a, b) or others.touches(a, b) or not _is_own_word(own, text, words, a, b):
            spans.append((a, b))
            kept = True
    if kept:
        own.exempt.note_values(own.exempt.values)
    if label is not None:
        start, end = label.span(1)
        spans = [s for s in spans if not (start <= s[0] and s[1] <= end)]
    return _masked(text, spans) if spans else text


def _is_own_word(own: _Own, text: str, words: _Runs, start: int, end: int) -> bool:
    """Whether the run of letters, digits, ``_``, ``.`` and ``-`` that ``text[start:end]`` is in,
    with those it touches at either edge, is one of MCParr's own names (a ``.`` or ``-`` at its
    ends does not count)."""
    before = words.containing(start - 1) if start > 0 else None
    after = words.containing(end) if end < len(text) else None
    left = before[0] if before is not None else start
    right = after[1] if after is not None else end
    # Only the dots and hyphens at the ends can go, and a name has none of its own to spare.
    if right - left > own.longest + 2 * _EDGE_LIMIT:
        return False
    return text[left:right].strip(".-").casefold() in own.names


def without_own_user_names(held: HeldSecrets, names: Collection[str]) -> HeldSecrets:
    """``held`` without the user names that are one of MCParr's own ``names``: for a text that
    MCParr writes whole and no service has a word in (a health message)."""
    own = own_split(held, names)
    return held if own is None else own.rest

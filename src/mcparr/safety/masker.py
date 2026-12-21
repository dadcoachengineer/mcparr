"""The shared masker (#333): an adapter declares what is sensitive, and one pass masks it.

For a call, an adapter declares each sensitive value it read (a monitor URL's user name or
password, say) as a :class:`Literal`, tagged with its :class:`Category`. The masker finds every
form of every declared value (each encoding :func:`~mcparr.safety.redact.written_forms` gives),
and every held credential (:func:`~mcparr.safety.redact.held_spans`), in the original text, at
once and overlapping ones included, as written and with the characters a fence removes taken out
(#167). It masks the union, each run of overlapping or touching values under one marker. So the
result cannot depend on the order the values come in, nor on the hash seed, and no value can
match inside a marker, since every marker is written after every value is found.

A value shorter than 8 characters is matched only as a whole word, as a held one is, so a short
user name does not cut ordinary words apart.

The operator's policy shows some categories; a value of a category it shows is not looked for.
A credential is never shown (R4). Until the policy can be set (#333), nothing is shown beyond
what the redactor's shapes leave, so each adapter's output stays as main gives it.

Until the redactor's shape passes move into the masker, the values found are replaced by the
held value's mark, and :func:`~mcparr.safety.redact.redact_strict` then runs the shape passes and
writes every marker. Where those passes would fall back to an older pass set's output, the whole
text is masked instead: never an output that shows less of what a fix since masks.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Final, NamedTuple

from mcparr.safety.fence import one_line, strip_invisible_map
from mcparr.safety.redact import (
    HELD_MARK,
    REDACTED,
    REDACTED_EMAIL,
    REDACTED_HOST,
    REDACTED_IP,
    REDACTED_URL,
    held_spans,
    note_held,
    redact_strict,
    written_forms,
)


class Category(StrEnum):
    """A kind of sensitive value, most restrictive first (AGENTS.md, Sensitive fields)."""

    CREDENTIAL = "credential"
    USERINFO = "userinfo"
    EMAIL = "email"
    ADDRESS = "address"
    USER_NAME = "user_name"
    IRC_NICK = "irc_nick"
    FILE_PATH = "file_path"
    TRACKER_NAME = "tracker_name"


# The categories no policy can show (R4).
LOCKED: Final = frozenset({Category.CREDENTIAL})
_RANK: Final = {category: rank for rank, category in enumerate(Category)}

# MCParr's own markers, which a cut to length never splits.
MARKERS: Final = (REDACTED, REDACTED_URL, REDACTED_EMAIL, REDACTED_IP, REDACTED_HOST)

# A value shorter than this is matched only as a whole word (as a held value is).
WHOLE_WORD_BELOW: Final = 8


@dataclass(frozen=True, slots=True)
class Literal:
    """A value an adapter read and declares sensitive: masked wherever it appears, in any of the
    forms an app or MCParr may write it in."""

    value: str
    category: Category


@dataclass(frozen=True, slots=True)
class Declared:
    """What an adapter declares sensitive for one call."""

    literals: tuple[Literal, ...] = ()


class Span(NamedTuple):
    """Where a sensitive value stands in a text, and its category."""

    start: int
    end: int
    category: Category


def _stricter(first: Category, second: Category) -> Category:
    return first if _RANK[first] <= _RANK[second] else second


# The most searches a Masker keeps compiled for the forms texts were found to hold.
_KEPT_SEARCHES: Final = 64


class Masker:
    """The search for a call's declared values under a policy that shows ``shown``."""

    def __init__(self, declared: Declared, *, shown: Collection[Category] = frozenset()) -> None:
        if not LOCKED.isdisjoint(shown):
            raise ValueError("a credential is never shown (R4)")
        anywhere: dict[str, bool] = {}
        category: dict[str, Category] = {}
        for literal in declared.literals:
            if not literal.value or literal.category in shown:
                continue
            for form in written_forms(literal.value):
                long = len(literal.value) >= WHOLE_WORD_BELOW or len(form) >= WHOLE_WORD_BELOW
                anywhere[form] = anywhere.get(form, False) or long
                had = category.get(form)
                category[form] = (
                    literal.category if had is None else _stricter(had, literal.category)
                )
        # Longest first, then by the form itself: at each place the longest is found, and the
        # search is the same whatever order the values came in.
        self._forms = tuple(sorted(anywhere, key=lambda f: (-len(f), f)))
        self._anywhere = anywhere
        self._category = category
        self._searches: dict[tuple[str, ...], re.Pattern[str]] = {}

    def _search(self, forms: tuple[str, ...]) -> re.Pattern[str]:
        """One pattern that finds ``forms`` at every place one starts, overlapping ones included,
        the longest at each place."""
        search = self._searches.get(forms)
        if search is None:
            alternatives = "|".join(
                re.escape(f) if self._anywhere[f] else rf"(?<![^\W_]){re.escape(f)}(?![^\W_])"
                for f in forms
            )
            search = re.compile(f"(?=({alternatives}))")
            if len(self._searches) >= _KEPT_SEARCHES:
                self._searches.clear()
            self._searches[forms] = search
        return search

    def spans(self, text: str) -> list[Span]:
        """Every declared value in ``text``, found as written and with the characters a fence
        removes taken out, each as a span of ``text``."""
        if not self._forms:
            return []
        found: list[Span] = []
        stripped = strip_invisible_map(text)
        views = [(text, None)] if stripped is None else [(text, None), stripped]
        for view, at in views:
            # Only the forms the view holds are searched for, a quick look at C speed first.
            present = tuple(f for f in self._forms if f in view)
            if not present:
                continue
            for match in self._search(present).finditer(view):
                start, end = match.span(1)
                if at is not None:
                    start, end = at[start], at[end - 1] + 1
                found.append(Span(start, end, self._category[match.group(1)]))
        return found


@functools.lru_cache(maxsize=32)
def masker_for(declared: Declared, shown: frozenset[Category] = frozenset()) -> Masker:
    """The :class:`Masker` for ``declared`` under a policy that shows ``shown``, compiled once
    for the texts of a call."""
    return Masker(declared, shown=shown)


def merged(spans: Iterable[Span]) -> list[Span]:
    """``spans`` with each run of overlapping or touching ones joined, under the most restrictive
    of their categories."""
    joined: list[Span] = []
    for span in sorted(spans):
        if joined and span.start <= joined[-1].end:
            last = joined[-1]
            joined[-1] = Span(
                last.start, max(last.end, span.end), _stricter(last.category, span.category)
            )
        else:
            joined.append(span)
    return joined


def marked(text: str, spans: Iterable[Span], mark: str) -> str:
    """``text`` with each run of overlapping or touching ``spans`` replaced by ``mark``."""
    shown: list[str] = []
    done = 0
    for span in merged(spans):
        shown += (text[done : span.start], mark)
        done = span.end
    shown.append(text[done:])
    return "".join(shown)


def mask(value: str, declared: Declared, *, shown: frozenset[Category] = frozenset()) -> str | None:
    """``value`` as the one line a fence shows, with every declared value and every held one
    masked in one pass, and then every secret-shaped value (see
    :func:`~mcparr.safety.redact.redact_strict`); None where the whole text is to be masked.
    Each watched held value it finds is noted (see :func:`~mcparr.safety.redact.note_held`),
    as the redactor notes it, unless the whole text is masked."""
    line = one_line(value)
    spans = masker_for(declared, shown).spans(line)
    spans += (Span(start, end, Category.CREDENTIAL) for start, end in held_spans(line))
    masked = redact_strict(marked(line, spans, HELD_MARK))
    if masked is not None:
        note_held(line)
    return masked

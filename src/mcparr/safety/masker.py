"""The shared masker (#333): an adapter declares what is sensitive, and one pass masks it.

For a call, an adapter declares each sensitive value it read (a monitor URL's password, say) as a
:class:`Literal`, tagged with its :class:`Category`. The credentials MCParr holds for the call are
added as credentials, and a held user name (one :class:`~mcparr.safety.redact.HeldSecrets`
watches) as a user name. The masker finds every value in the original text, at once and
overlapping ones included, in these forms (the list the owner pinned on #333 for migration bar
2):

- in any case;
- percent-encoded in UTF-8 or in Latin-1, with a space as ``+`` or not;
- with JSON string escapes;
- with HTML character references: decimal, hex, zero-padded, and named entities;
- split by default-ignorable characters (Unicode's Default_Ignorable_Code_Point, variation
  selectors included), or by the characters a fence removes.

Each value is also looked for in each form :func:`~mcparr.safety.redact.written_forms` gives. The
encodings are found in views of the text: the text with each escape decoded, or with those
characters taken out, each character mapped back to where it stands in the text. The masker masks
the union of what it finds, each run of overlapping or touching values under one marker. So the
result cannot depend on the order the values come in, nor on the hash seed, and no value can
match inside a marker, since every marker is written after every value is found.

A credential of 4 or more characters is masked wherever it stands, inside a longer word too. A
shorter one, and any other value shorter than 8 characters, is masked only as a whole word, so it
does not cut ordinary words apart.

The operator's policy shows some categories; a value of a category it shows is not looked for. A
credential is never shown (R4). Until the policy can be set (#333), nothing is shown beyond what
the redactor's shapes leave, so each adapter's output stays as main gives it.

Until the redactor's shape passes move into the masker, the values found are replaced by the held
value's mark, and :func:`~mcparr.safety.redact.redact_strict` then runs the shape passes and
writes every marker. Where those passes would fall back to an older pass set's output, the whole
text is masked instead: never an output that shows less of what a fix since masks.
"""

from __future__ import annotations

import html
import json
import re
from array import array
from collections.abc import Callable, Collection, Iterable, Iterator
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Final, NamedTuple

from mcparr.safety.fence import one_line, removes, strip_invisible_map
from mcparr.safety.redact import (
    HELD_MARK,
    REDACTED,
    REDACTED_EMAIL,
    REDACTED_HOST,
    REDACTED_IP,
    REDACTED_URL,
    HeldSecrets,
    case_folded,
    current_held,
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

# A value shorter than this is matched only as a whole word (as a held value is)...
WHOLE_WORD_BELOW: Final = 8
# ...but a credential this long or longer is matched anywhere (#333, bar 2).
CREDENTIAL_ANYWHERE_FROM: Final = 4


@dataclass(frozen=True, slots=True)
class Literal:
    """A value an adapter read and declares sensitive: masked wherever it appears, in any of the
    forms the masker finds (see the module's docstring)."""

    value: str
    category: Category


@dataclass(frozen=True, slots=True)
class Declared:
    """What an adapter declares sensitive for one call. It keeps the searches compiled for it, so
    they are made once a call and let go with it."""

    literals: tuple[Literal, ...] = ()
    _maskers: dict[tuple[frozenset[Category], HeldSecrets | None], Masker] = field(
        default_factory=dict, init=False, repr=False, compare=False, hash=False
    )

    def masker(
        self, shown: frozenset[Category] = frozenset(), held: HeldSecrets | None = None
    ) -> Masker:
        """The :class:`Masker` for these values and ``held``'s, under a policy that shows
        ``shown``."""
        key = (shown, held)
        found = self._maskers.get(key)
        if found is None:
            found = self._maskers[key] = Masker(self, shown=shown, held=held)
        return found


class Span(NamedTuple):
    """Where a sensitive value stands in a text, its category, and the held user name it is, if
    it is one."""

    start: int
    end: int
    category: Category
    watched: str = ""


def _stricter(first: Category, second: Category) -> Category:
    return first if _RANK[first] <= _RANK[second] else second


# --- views of a text: decoded, or with characters taken out, mapped back to the text ---------

# Unicode 15.1, DerivedCoreProperties.txt: Default_Ignorable_Code_Point.
_DEFAULT_IGNORABLE: Final = re.compile(
    "["
    + "".join(
        f"\\U{first:08x}-\\U{last:08x}"
        for first, last in (
            (0x00AD, 0x00AD),
            (0x034F, 0x034F),
            (0x061C, 0x061C),
            (0x115F, 0x1160),
            (0x17B4, 0x17B5),
            (0x180B, 0x180F),
            (0x200B, 0x200F),
            (0x202A, 0x202E),
            (0x2060, 0x206F),
            (0x3164, 0x3164),
            (0xFE00, 0xFE0F),
            (0xFEFF, 0xFEFF),
            (0xFFA0, 0xFFA0),
            (0xFFF0, 0xFFF8),
            (0x1BCA0, 0x1BCA3),
            (0x1D173, 0x1D17A),
            (0xE0000, 0xE0FFF),
        )
    )
    + "]"
)


def ignorable(char: str) -> bool:
    """Whether the masker reads ``char`` as not there: a default-ignorable character, or one a
    fence removes."""
    return _DEFAULT_IGNORABLE.match(char) is not None or removes(char)


class _View(NamedTuple):
    """A text a value is looked for in, and for each of its characters the span of the text it
    stands for (None for the text itself)."""

    text: str
    starts: array[int] | None = None
    ends: array[int] | None = None

    def span(self, start: int, end: int) -> tuple[int, int]:
        if self.starts is None or self.ends is None:
            return start, end
        return self.starts[start], self.ends[end - 1]

    def then(self, outer: _View | None) -> _View | None:
        """``outer``, a view of this view, as a view of the text this one is of."""
        if outer is None or outer.starts is None or outer.ends is None:
            return outer
        if self.starts is None or self.ends is None:
            return outer
        starts, ends = self.starts, self.ends
        return _View(
            outer.text,
            array("q", (starts[s] for s in outer.starts)),
            array("q", (ends[e - 1] for e in outer.ends)),
        )


# A decoder gives, for an escape a pattern found, each character it stands for with the span of
# the escape it came from; or None, to leave the escape as it is.
_Pieces = list[tuple[str, int, int]]


def _decoded(
    text: str, pattern: re.Pattern[str], decode: Callable[[re.Match[str]], _Pieces | None]
) -> _View | None:
    """``text`` with each escape ``pattern`` finds decoded; None if none is."""
    parts: list[str] = []
    starts, ends = array("q"), array("q")
    done = 0
    for match in pattern.finditer(text):
        pieces = decode(match)
        if not pieces:
            continue
        parts.append(text[done : match.start()])
        starts.extend(range(done, match.start()))
        ends.extend(range(done + 1, match.start() + 1))
        for chars, start, end in pieces:
            parts.append(chars)
            starts.extend([start] * len(chars))
            ends.extend([end] * len(chars))
        done = match.end()
    if not parts:
        return None
    parts.append(text[done:])
    starts.extend(range(done, len(text)))
    ends.extend(range(done + 1, len(text) + 1))
    return _View("".join(parts), starts, ends)


_PERCENT: Final = re.compile(r"(?:%[0-9A-Fa-f]{2})+")


def _utf8(match: re.Match[str]) -> _Pieces:
    """A run of percent escapes as UTF-8: each character with the escapes of its bytes; a byte
    that starts no character is left as written."""
    at = match.start()
    data = bytes.fromhex(match.group(0).replace("%", ""))
    pieces: _Pieces = []
    i = 0
    while i < len(data):
        for size in (1, 2, 3, 4):
            try:
                char = data[i : i + size].decode("utf-8")
            except UnicodeDecodeError:
                continue
            pieces.append((char, at + 3 * i, at + 3 * (i + size)))
            i += size
            break
        else:
            pieces.append((match.group(0)[3 * i : 3 * i + 3], at + 3 * i, at + 3 * i + 3))
            i += 1
    return pieces


def _latin_1(match: re.Match[str]) -> _Pieces:
    at = match.start()
    data = bytes.fromhex(match.group(0).replace("%", ""))
    return [(chr(byte), at + 3 * i, at + 3 * i + 3) for i, byte in enumerate(data)]


_PLUS: Final = re.compile(r"\+")


def _space(match: re.Match[str]) -> _Pieces:
    return [(" ", match.start(), match.end())]


# A JSON string escape: a surrogate pair, a \u escape, or a short one.
_JSON: Final = re.compile(
    r"\\u[dD][89abAB][0-9a-fA-F]{2}\\u[dD][c-fC-F][0-9a-fA-F]{2}"
    r"|\\u[0-9a-fA-F]{4}|\\[\"\\/bfnrt]"
)


def _json(match: re.Match[str]) -> _Pieces:
    return [(json.loads(f'"{match.group(0)}"'), match.start(), match.end())]


# An HTML character reference: decimal or hex, any number of leading zeros, or named; with its
# ";" or, as a browser reads some, without.
_REFERENCE: Final = re.compile(
    r"&(?:#[0-9]{1,16};?|#[xX][0-9a-fA-F]{1,16};?|[A-Za-z][A-Za-z0-9]{0,31};?)"
)


def _reference(match: re.Match[str]) -> _Pieces | None:
    chars = html.unescape(match.group(0))
    return None if chars == match.group(0) else [(chars, match.start(), match.end())]


def _without(view: _View, gone: Callable[[str], bool]) -> _View | None:
    """``view`` with each character ``gone`` takes out; None if it takes none."""
    chars = {c for c in set(view.text) if gone(c)}
    if not chars:
        return None
    pattern = re.compile(f"[{re.escape(''.join(sorted(chars)))}]+")
    return view.then(_decoded(view.text, pattern, lambda _: [("", 0, 0)]))


def _views(text: str) -> Iterator[_View]:
    """``text``, each decoded view of it, and each of those with the characters the masker reads
    as not there taken out."""
    plain = _View(text)
    decoded = [plain]
    if "%" in text:
        for bytes_as in (_utf8, _latin_1):
            view = _decoded(text, _PERCENT, bytes_as)
            if view is not None:
                decoded.append(view)
                if "+" in text:
                    spaced = view.then(_decoded(view.text, _PLUS, _space))
                    decoded += [spaced] if spaced is not None else []
    escapes: tuple[tuple[re.Pattern[str], Callable[[re.Match[str]], _Pieces | None], str], ...]
    escapes = ((_JSON, _json, "\\"), (_REFERENCE, _reference, "&"))
    for pattern, decode, sign in escapes:
        if sign in text and (view := _decoded(text, pattern, decode)) is not None:
            decoded.append(view)
    for view in decoded:
        yield view
        if (stripped := _without(view, ignorable)) is not None:
            yield stripped
    # As a held value is looked for on main: with only the characters a fence removes taken out.
    if (kept := strip_invisible_map(text)) is not None:
        yield _View(kept[0], kept[1], array("q", (at + 1 for at in kept[1])))


# --- the search ---------------------------------------------------------------------------------

# The most searches a Masker keeps compiled for the forms texts were found to hold.
_KEPT_SEARCHES: Final = 64


class _Group:
    """The forms of the values one search looks for: one category's, or one held user name's,
    which is noted when found."""

    def __init__(self, category: Category, watched: str) -> None:
        self.category = category
        self.watched = watched
        self.anywhere: dict[str, bool] = {}
        self.forms: tuple[tuple[str, str], ...] = ()
        self._searches: dict[tuple[str, ...], re.Pattern[str]] = {}

    def add(self, value: str) -> None:
        anywhere = len(value) >= WHOLE_WORD_BELOW or (
            self.category in LOCKED and len(value) >= CREDENTIAL_ANYWHERE_FROM
        )
        bare = "".join(c for c in value if not ignorable(c))
        forms = written_forms(value) | (written_forms(bare) if bare else frozenset())
        for form in forms:
            long = anywhere or len(form) >= WHOLE_WORD_BELOW
            self.anywhere[form] = self.anywhere.get(form, False) or long

    def done(self) -> None:
        # Longest first, then by the form itself: at each place the longest is found, and the
        # search is the same whatever order the values came in.
        ordered = sorted(self.anywhere, key=lambda f: (-len(f), f))
        self.forms = tuple((f, case_folded(f)) for f in ordered)

    def search(self, forms: tuple[str, ...]) -> re.Pattern[str]:
        """One pattern that finds ``forms``, in any case, at every place one starts, overlapping
        ones included, the longest at each place."""
        search = self._searches.get(forms)
        if search is None:
            alternatives = "|".join(
                re.escape(f) if self.anywhere[f] else rf"(?<![^\W_]){re.escape(f)}(?![^\W_])"
                for f in forms
            )
            search = re.compile(f"(?=({alternatives}))", re.IGNORECASE)
            if len(self._searches) >= _KEPT_SEARCHES:
                self._searches.clear()
            self._searches[forms] = search
        return search


class Masker:
    """The search for a call's declared values, and ``held``'s, under a policy that shows
    ``shown``."""

    def __init__(
        self,
        declared: Declared,
        *,
        shown: Collection[Category] = frozenset(),
        held: HeldSecrets | None = None,
    ) -> None:
        if not LOCKED.isdisjoint(shown):
            raise ValueError("a credential is never shown (R4)")
        groups: dict[tuple[Category, str], _Group] = {}
        literals = [(lit.value, lit.category, "") for lit in declared.literals]
        if held is not None:
            literals += [
                (v, Category.USER_NAME, v) if v in held.watch else (v, Category.CREDENTIAL, "")
                for v in held.values
            ]
        for value, category, watched in literals:
            if value and category not in shown:
                key = (category, watched)
                groups.setdefault(key, _Group(category, watched)).add(value)
        for group in groups.values():
            group.done()
        self._groups = [groups[key] for key in sorted(groups)]

    def spans(self, text: str) -> list[Span]:
        """Every value in ``text``, found as the module's docstring says, each as a span of
        ``text``."""
        found: list[Span] = []
        if not self._groups:
            return found
        for view in _views(text):
            folded = case_folded(view.text)
            for group in self._groups:
                # Only the forms the view holds are searched for, a quick look at C speed first.
                present = tuple(f for f, fold in group.forms if fold in folded)
                if not present:
                    continue
                for match in group.search(present).finditer(view.text):
                    start, end = view.span(*match.span(1))
                    found.append(Span(start, end, group.category, group.watched))
        return found


def merged(spans: Iterable[Span]) -> list[Span]:
    """``spans`` with each run of overlapping or touching ones joined, under the most restrictive
    of their categories."""
    joined: list[Span] = []
    for span in sorted(spans):
        if joined and span.start <= joined[-1].end:
            last = joined[-1]
            category = _stricter(last.category, span.category)
            joined[-1] = Span(last.start, max(last.end, span.end), category)
        else:
            joined.append(Span(span.start, span.end, span.category))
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
    Each held user name it finds is noted (see :meth:`HeldSecrets.note_values`), as the redactor
    notes it, unless the whole text is masked."""
    line = one_line(value)
    held = current_held()
    spans = declared.masker(shown, held).spans(line)
    masked = redact_strict(marked(line, spans, HELD_MARK))
    if masked is not None and held is not None:
        held.note_values(span.watched for span in spans if span.watched)
    return masked

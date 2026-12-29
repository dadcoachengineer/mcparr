"""The shared masker (#333): an adapter declares what is sensitive, and one pass masks it.

For a call, an adapter declares each sensitive value it read (a monitor URL's password, say) as a
:class:`Literal`, tagged with its :class:`Category`. The values MCParr holds for the call are
added as credentials, but for a value held only as a user name (see
:class:`~mcparr.safety.redact.HeldSecrets`). The masker finds every value in the original text, at
once and overlapping ones included, in these forms (the list the owner pinned on #333 for
migration bar 2):

- in any case, also where a change of case changes a character's length (``ß`` and ``SS``);
- percent-encoded in UTF-8 or in Latin-1, with a space as ``+`` or not;
- with JSON string escapes;
- with HTML character references: decimal, hex, zero-padded, and named entities;
- split by default-ignorable characters (Unicode's Default_Ignorable_Code_Point, variation
  selectors included), or by the characters a fence removes, also inside an escape: each escape
  is read in the text as it stands and in the text with those characters taken out (#350).

Each value is also looked for in each form :func:`~mcparr.safety.redact.written_forms` gives. The
encodings are found in views of the text: the text with each escape decoded, or with those
characters taken out, each character mapped back to where it stands in the text. The forms of
each group of values are searched for as one trie, so a search takes about as long for a thousand
values as for one. The masker masks the union of what it finds, each run of overlapping or
touching values under one marker. So the result cannot depend on the order the values come in,
nor on the hash seed, and no value can match inside a marker, since every marker is written
after every value is found.

A credential of 4 or more characters is masked wherever it stands, inside a longer word too. A
shorter one, and any other value shorter than 8 characters, is masked only as a whole word, so it
does not cut ordinary words apart. Whether it stands as a whole word is judged in each view of the
text and also in the text as a fence shows it, where the default-ignorable characters it keeps
(U+FE0E and U+FE0F) are neighbours too (#350).

A literal can ask to be found where it would not be (#333, steps 6 and 7): ``anywhere`` finds it
inside a longer word although it is under 8 characters and no credential, and ``digits_after`` finds
a short one before digits (``bob`` in ``bob12``; the digits stay), judging its neighbours as
autobrr always has, by ASCII letters and digits. A call can also ask for the part of a value at
the start or the end of a text to go (``edge``, see :meth:`Masker.spans`), and give a pass of the
kind's own that runs on the answer and may only replace runs by markers (``then``, see
:func:`mask`).

A value held only as a user name is found as the redactor finds it, until the operator's toggle
for user names (#333): in the forms :func:`~mcparr.safety.redact.written_forms` gives (as written,
all uppercase or all lowercase), in the text and in the text as a fence shows it, and as a whole
word if it is shorter than 8 characters. So a user name that is also an ordinary word (``admin``)
is not masked in another case (``Router Admin page``).

The operator's policy shows some categories; a value of a category it shows is not looked for. A
credential is never shown (R4). Until the policy can be set (#333), nothing is shown beyond what
the redactor's shapes leave, so each adapter's output stays as main gives it.

Until the redactor's shape passes move into the masker, the values found are replaced by the held
value's mark, and :func:`~mcparr.safety.redact.redact_strict_outputs` then runs the shape passes
and writes every marker. Where those passes would fall back to an older pass set's output, which
can show what a fix since masks, the text is masked by words (:func:`_by_words`): each outcome of
the passes is laid over the text, each word (a run of characters between white space) that they
disagree on is masked, and the rest is kept. An output can have white space beside a marker that
the text does not (a pass writes ``Cookie:x`` as ``Cookie: [REDACTED]``): it is laid over the text
with that white space taken out, and none beside a marker counts as shown or hidden
(:func:`_laid`). The whole text is masked only where the text holds a marker of its own, which no
layout tells from a hidden run; or an output is not the text with runs replaced; or what is
written could still be read as showing something that any output hides, which a piece repeated
between two runs does (the same header twice in a text, or a header glued to the shape before it).

The masker never shows what the redactor hides (#353). A run of values glued to other letters and
digits is one mark here, and the redactor, which reads the text with no declared value, can hide
more of the characters around the values than the shape passes do on the marked text. So where a
text holds a value, the redactor is also run on the text by itself (with what the call holds), and
each character it hides that the output above shows is masked too (:func:`_as_much_as_redact`).
Where the passes fell back, its older output (``redact_as_before``) and each outcome of the shape
passes alone are run on the text too, and each character any of them hides is masked. A text the
passes do not fall back on is masked as on main: the redactor's output is the only one it is
compared with, and is laid over the text as it always was. Each output is laid over the text as a
text with runs replaced by markers, which can be done in more than one way where a piece of it is
in the text twice. The masker's output is kept only if every way hides all that any way of laying
the redactor's does; otherwise the widest runs of both are written, and that text is laid over the
text again and must hide all of them in every way, or the whole text is masked. So a character the
redactor hides is hidden in what the masker gives, however it is read, except in a text with a
marker of its own, which is masked whole where the two outputs differ, and in a text the redactor
cuts (past 65,536 characters). There the two are compared as far as the redactor's reaches: the
masker's own output is kept, with what follows masked by its own passes, or what is written is cut
where the shorter of the two reaches."""

from __future__ import annotations

import codecs
import contextvars
import html
import json
import re
import threading
import weakref
from array import array
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Collection, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from itertools import accumulate
from typing import Final, NamedTuple
from typing import Literal as OneOf

from mcparr.safety.encoded import edge as encoded_edge
from mcparr.safety.encoded import encoded_in
from mcparr.safety.fence import (
    TRUNCATION_MARKER,
    clean_text,
    one_line,
    removes,
    strip_invisible,
    strip_invisible_map,
)
from mcparr.safety.redact import (
    HELD_MARK,
    REDACTED,
    REDACTED_EMAIL,
    REDACTED_HOST,
    REDACTED_IP,
    REDACTED_URL,
    TRUNCATED,
    HeldSecrets,
    _shows_text,
    bounded,
    current_held,
    cut_held,
    holding_for_log,
    holds_held,
    last_step_at,
    last_step_within,
    redact,
    redact_as_before,
    redact_strict_outputs,
    shows_other,
    stepped,
    unstepped,
    with_joined_keys,
    with_last_step,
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
    DISPLAY_NAME = "display_name"
    DEVICE_NAME = "device_name"


# The categories no policy can show (R4).
LOCKED: Final = frozenset({Category.CREDENTIAL})
_RANK: Final = {category: rank for rank, category in enumerate(Category)}

# MCParr's own markers, which a cut to length never splits.
MARKERS: Final = (REDACTED, REDACTED_URL, REDACTED_EMAIL, REDACTED_IP, REDACTED_HOST)

# How much of a value at the edge of a text, at least, goes with ``edge`` (as Docker's trim does).
EDGE_LEAST: Final = 3
type Edge = OneOf["start", "end"]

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
    # Found inside a longer word although it is shorter than WHOLE_WORD_BELOW and no credential.
    anywhere: bool = False
    # Found where digits follow it (``bob`` in ``bob12``), the digits left as they are: a value of
    # digits alone is still found only as a word. Neighbours are judged as ASCII letters and
    # digits, as autobrr judged a short network value, not as any letter or digit.
    digits_after: bool = False


@dataclass(frozen=True, slots=True)
class Declared:
    """What an adapter declares sensitive for one call. It keeps the :class:`Masker` made for it,
    so the texts of a call share one; no masker outlives the call's values."""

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


class _CallValues:
    """The values one call declared (:func:`declare_for_call`), and the lists made of them."""

    def __init__(self) -> None:
        self.literals: tuple[Literal, ...] = ()
        self.made: dict[frozenset[Category], Declared] = {}


_CALL_VALUES: contextvars.ContextVar[_CallValues | None] = contextvars.ContextVar(
    "mcparr_call_values", default=None
)


@contextmanager
def declaring() -> Iterator[None]:
    """Within this block (a tool call, and the tasks and threads it starts) values can be declared
    for the whole call (:func:`declare_for_call`): every text masked from then on has them hidden,
    also the call's records and the log. They go when the block ends."""
    token = _CALL_VALUES.set(_CallValues())
    try:
        yield
    finally:
        _CALL_VALUES.reset(token)


def declare_for_call(literals: Iterable[Literal]) -> None:
    """Add ``literals`` to what the call that is running declares sensitive. Outside
    :func:`declaring` it raises, so that no value is taken and then forgotten."""
    found = tuple(literals)
    if not found:
        return
    values = _CALL_VALUES.get()
    if values is None:
        raise RuntimeError("a value was declared outside a call")
    merged = tuple(dict.fromkeys((*values.literals, *found)))
    if merged != values.literals:
        values.literals, values.made = merged, {}


def call_declared(shown: frozenset[Category] = frozenset()) -> Declared | None:
    """What the call declared, without the values of the categories in ``shown``; None where that
    is nothing. A record and the log leave nothing out."""
    values = _CALL_VALUES.get()
    if values is None or not values.literals:
        return None
    found = values.made.get(shown)
    if found is None:
        kept = tuple(one for one in values.literals if one.category not in shown)
        found = values.made[shown] = Declared(kept)
    return found if found.literals else None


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


# A decoder gives, for an escape a pattern found, each run of characters it stands for with the
# span of the escape it came from; or None, to leave the escape as it is.
_Pieces = list[tuple[str, int, int]]
_Decoder = Callable[[re.Match[str]], _Pieces | None]
# An edit of a view: a run of it that stands for another span of the text under it (an escape
# decoded, or characters taken out). Where it starts in the view, how far a character after it
# stands from where it stands in that text, and for each run of its characters, their count and
# the span they stand for. Every character between edits stands for itself.
_Edit = tuple[int, int, tuple[tuple[int, int, int], ...]]


class _View:
    """A text a value is looked for in, and how each of its characters maps to the text
    ``under`` it (None for the text itself). The view's text is made at C speed where it can be;
    its edits are found only as far as a value is found in it, to map that value back."""

    __slots__ = ("_ends", "_more", "_pieces", "_shifts", "_starts", "text", "under")

    def __init__(
        self, text: str, under: _View | None = None, edits: Iterator[_Edit] | None = None
    ) -> None:
        self.text = text
        self.under = under
        self._more = edits
        self._starts: list[int] = []
        self._shifts: list[int] = []
        self._pieces: list[tuple[tuple[int, int, int], ...]] = []
        # For each edit, where each of its pieces ends in the view: found once, so that the piece
        # a character is in is found by bisection, whatever the length of the run of escapes.
        self._ends: list[list[int]] = []

    def _first_and_last(self, at: int) -> tuple[int, int]:
        """Where the span the character at ``at`` stands for starts, and its last character."""
        # Each edit that starts at or before it, and one more, is found first.
        while self._more is not None and (not self._starts or self._starts[-1] <= at):
            if (edit := next(self._more, None)) is None:
                self._more = None
                break
            start, shift, pieces = edit
            self._starts.append(start)
            self._shifts.append(shift)
            self._pieces.append(pieces)
            self._ends.append(
                list(accumulate((count for count, _, _ in pieces), initial=start))[1:]
            )
        edit_at = bisect_right(self._starts, at) - 1
        if edit_at < 0:
            return at, at
        piece = bisect_right(self._ends[edit_at], at)
        if piece < len(self._pieces[edit_at]):
            _, start, end = self._pieces[edit_at][piece]
            return start, end - 1
        return at + self._shifts[edit_at], at + self._shifts[edit_at]

    def span(self, start: int, end: int) -> tuple[int, int]:
        """The span of the original text ``text[start:end]`` stands for."""
        first, _ = self._first_and_last(start)
        _, last = self._first_and_last(end - 1)
        if self.under is None:
            return first, last + 1
        return self.under.span(first, last + 1)

    @property
    def mapped(self) -> bool:
        """Whether a character may stand for other than itself in the text under it."""
        return self.under is not None or self._more is not None or bool(self._starts)


def _edits(text: str, pattern: re.Pattern[str], decode: _Decoder) -> Iterator[_Edit]:
    """The edits of ``text`` with each escape ``pattern`` finds decoded, in order."""
    length = done = 0
    for match in pattern.finditer(text):
        pieces = decode(match)
        if pieces is None:
            continue
        start, end = match.span()
        length += start - done
        begins = length
        length += sum(len(chars) for chars, _, _ in pieces)
        yield begins, end - length, tuple((len(c), at, to) for c, at, to in pieces)
        done = end


def _joined(decode: _Decoder) -> str | Callable[[re.Match[str]], str]:
    """What stands for each escape in the text ``decode`` reads, made without its pieces where it
    can be."""
    if decode is _space:
        return " "
    if (fast := _TEXT.get(decode)) is not None:
        return fast

    def joined(match: re.Match[str]) -> str:
        pieces = decode(match)
        return match.group(0) if pieces is None else "".join([chars for chars, _, _ in pieces])

    return joined


def _beneath(view: _View) -> _View | None:
    """``view``, as the view a view of it is under: None for the text itself."""
    return view if view.mapped else None


def _decoded(view: _View, pattern: re.Pattern[str], decode: _Decoder) -> _View | None:
    """``view`` with each escape ``pattern`` finds decoded; None if that changes nothing."""
    text = pattern.sub(_joined(decode), view.text)
    if text == view.text:
        return None
    return _View(text, _beneath(view), _edits(view.text, pattern, decode))


def _taken(match: re.Match[str]) -> _Pieces:
    return []


def _without(view: _View, gone: Callable[[str], bool]) -> _View | None:
    """``view`` with each character ``gone`` takes out; None if it takes none."""
    if view.text.isascii() and view.text.isprintable():
        return None  # no control character, and no default-ignorable one, is printable ASCII
    chars = "".join(sorted(c for c in set(view.text) if gone(c)))
    if not chars:
        return None
    pattern = re.compile(f"[{re.escape(chars)}]+")
    return _View(pattern.sub("", view.text), _beneath(view), _edits(view.text, pattern, _taken))


_PERCENT: Final = re.compile(r"(?:%[0-9A-Fa-f]{2})+")


def _utf8(match: re.Match[str]) -> _Pieces:
    """A run of percent escapes as UTF-8: each character with the escapes of its bytes; a byte
    that starts no character is left as written."""
    at = match.start()
    data = bytes.fromhex(match.group(0).replace("%", ""))
    if data.isascii():
        return [(chr(byte), at + 3 * i, at + 3 * i + 3) for i, byte in enumerate(data)]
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


def _as_written(error: UnicodeError) -> tuple[str, int]:
    """Where UTF-8 meets a byte that starts no character: its escape, kept."""
    if not isinstance(error, UnicodeDecodeError):
        raise error
    return "".join([f"%{byte:02X}" for byte in error.object[error.start : error.end]]), error.end


codecs.register_error("mcparr.escaped", _as_written)


def _utf8_text(match: re.Match[str]) -> str:
    """What :func:`_utf8` reads, as one string. An escape left as written is in capitals, which
    no search of a decoded view tells from lowercase (it ignores case)."""
    return bytes.fromhex(match.group(0).replace("%", "")).decode("utf-8", "mcparr.escaped")


def _latin_1_text(match: re.Match[str]) -> str:
    return bytes.fromhex(match.group(0).replace("%", "")).decode("latin-1")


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


def _json_text(match: re.Match[str]) -> str:
    found = match.group(0)
    return chr(int(found[2:], 16)) if len(found) == 6 and found[1] == "u" else _json(match)[0][0]


# What a decoder's escapes read as, where that is made without the span each came from.
_TEXT: Final[dict[_Decoder, Callable[[re.Match[str]], str]]] = {
    _utf8: _utf8_text,
    _latin_1: _latin_1_text,
    _json: _json_text,
}


# An HTML character reference: decimal or hex, any number of leading zeros, or named; with its
# ";" or, as a browser reads some, without.
_REFERENCE: Final = re.compile(
    r"&(?:#[0-9]{1,16};?|#[xX][0-9a-fA-F]{1,16};?|[A-Za-z][A-Za-z0-9]{0,31};?)"
)


def _reference(match: re.Match[str]) -> _Pieces | None:
    chars = html.unescape(match.group(0))
    return None if chars == match.group(0) else [(chars, match.start(), match.end())]


class _Read(NamedTuple):
    """A view of a text, and which searches look in it: the exact ones (held user names, as the
    redactor finds a held value) and the others (see :class:`_Group`)."""

    view: _View
    exact: bool
    other: bool


def _views(text: str) -> Iterator[_Read]:
    """The views of ``text`` to search: ``text`` and the text with the characters a fence removes
    taken out, which the exact searches read as the redactor does; and, for the others, each
    decoded view of ``text``, folded where it holds a character whose case folds to more than one
    character, and each of those with the characters the masker reads as not there taken out.
    Each text is read once."""
    seen: set[str] = set()
    for read in _all_views(text):
        if read.other:
            if read.view.text in seen:
                read = read._replace(other=False)
            seen.add(read.view.text)
        if read.exact or read.other:
            yield read


# A run of percent escapes holding a byte past ASCII, which UTF-8 and Latin-1 read differently.
_PAST_ASCII: Final = re.compile(r"%[89A-Fa-f][0-9A-Fa-f]")


def _splits_an_escape(text: str) -> bool:
    """Whether a character read as not there stands inside what may be an escape: after the
    "%", "&" or "\\" that starts one and the letters, digits and "#" that follow it."""
    gone = "".join(sorted(c for c in set(text) if ignorable(c)))
    return bool(gone) and re.search(rf"[%&\\][A-Za-z0-9#]*[{re.escape(gone)}]", text) is not None


def _all_views(text: str) -> Iterator[_Read]:
    plain = _View(text)
    # As the redactor looks for a held value: in the text, and in the text with only the
    # characters a fence removes taken out.
    yield _Read(plain, True, False)
    if (fenced := _without(plain, removes)) is not None:
        yield _Read(fenced, True, False)
    # An escape is decoded as the text stands and with the characters the masker reads as not
    # there taken out first, so one of them inside an escape ("%2", U+FE0F, "D") does not keep it
    # from being read (#350).
    bases = [plain]
    bare = _without(plain, ignorable)
    if bare is not None and _splits_an_escape(text):
        bases.append(bare)
    views = list(bases)
    for base in bases:
        decoders = list(_decoders(base.text))
        views += [v for p, read in decoders if (v := _decoded(base, p, read)) is not None]
        # In a form, "+" is a space, read before the percent escapes are.
        if "+" in base.text and (spaced := _decoded(base, _PLUS, _space)) is not None:
            views.append(spaced)
            views += [
                v
                for p, read in _decoders(spaced.text)
                if p is _PERCENT and (v := _decoded(spaced, p, read)) is not None
            ]
    for view in views:
        # Every other search ignores case, which reads each change of case but the one that
        # changes a character's length ("ß" and "SS"): so it reads the view with each such
        # character folded ("ss" for "ß", "fi" for "ﬁ"), as the forms of a value are (see
        # _Group.add), and never the view as it stands.
        folded = _folded(view)
        read = folded or view
        yield _Read(read, False, True)
        stripped = bare if read is plain else _without(read, ignorable)
        if stripped is not None:
            yield _Read(stripped, False, True)


def _fold(match: re.Match[str]) -> _Pieces:
    at = match.start()
    return [(char.casefold(), at + i, at + i + 1) for i, char in enumerate(match.group(0))]


def _folded(view: _View) -> _View | None:
    """``view`` with each character whose case folds to more than one character folded; None if
    it holds none. Its text is made at C speed."""
    longer = {c: c.casefold() for c in set(view.text) if len(c.casefold()) > 1}
    if not longer:
        return None
    pattern = re.compile(f"[{re.escape(''.join(sorted(longer)))}]+")
    text = view.text
    for char, folds in longer.items():
        text = text.replace(char, folds)
    return _View(text, _beneath(view), _edits(view.text, pattern, _fold))


def _decoders(text: str) -> Iterator[tuple[re.Pattern[str], _Decoder]]:
    """The escapes ``text`` may hold, each with how it is read."""
    if "%" in text:
        yield _PERCENT, _utf8
        if _PAST_ASCII.search(text):
            yield _PERCENT, _latin_1
    if "\\" in text:
        yield _JSON, _json
    if "&" in text:
        yield _REFERENCE, _reference


# --- the search ---------------------------------------------------------------------------------

# A trie of forms: each character to the forms that go on with it, "" where one ends.
type _Trie = dict[str, _Trie]

# A short form is matched only where no letter, digit or "_" stands before it or after it.
_WORD_BEFORE: Final = r"(?<![^\W_])"
_WORD_AFTER: Final = r"(?![^\W_])"
# What ``digits_after`` reads: ASCII letters and digits are the neighbours, and the digits that
# follow the value are let through (possessive: a run of digits is read once).
_ASCII_BEFORE: Final = r"(?<![A-Za-z0-9])"
_DIGITS_THEN_END: Final = r"(?=[0-9]*+(?![A-Za-z0-9]))"
# How a form is matched: only as a whole word, as a word that digits may follow, or anywhere.
_AS_WORD, _AS_WORD_DIGITS, _AS_ANYWHERE = 0, 1, 2


def _punctuated(value: str) -> bool:
    """Whether ``value`` begins and ends in a character that is no letter, digit or "_", with a
    letter or a digit between (so a run of punctuation alone is still read as a word)."""
    return (
        len(value) >= 3
        and not value[0].isalnum()
        and value[0] != "_"
        and not value[-1].isalnum()
        and value[-1] != "_"
        and any(c.isalnum() for c in value)
    )


def _alternatives(forms: Collection[str], key: Callable[[str], str], end: str) -> str:
    """A pattern that matches each of ``forms``, the longest at each place, then ``end``: built
    as a trie, so a search tries each character once at each place, not once for each form
    (#333). Each character is written as ``key`` gives it."""
    trie: _Trie = {}
    for form in forms:
        node = trie
        for char in form:
            node = node.setdefault(key(char), {})
        node[""] = {}

    def pattern(node: _Trie) -> str:
        run = ""
        # A run of characters with one way on is written as it is, with no group.
        while len(node) == 1 and "" not in node:
            ((char, node),) = node.items()
            run += re.escape(char)
        branches = [
            re.escape(char) + pattern(after) for char, after in sorted(node.items()) if char
        ]
        branches += [end] if "" in node else []
        if len(branches) == 1:
            return run + branches[0]
        return f"{run}(?:{'|'.join(branches)})"

    return pattern(trie)


def _search(
    forms: Collection[str], key: Callable[[str], str], end: str, flags: int, before: str = ""
) -> str:
    """:func:`_alternatives`, or, for forms that branch deeper than a pattern can nest, each form
    in turn, longest first. Tried inside the lookahead (and ``before``) it is compiled in, so that
    a trie that just fits alone does not fail there, by the depth it is compiled at."""
    try:
        alternatives = _alternatives(forms, key, end)
        re.compile(f"(?=({before}{alternatives}))", flags)
    except (RecursionError, re.error, OverflowError):
        ordered = sorted(forms, key=lambda f: (-len(f), f))
        alternatives = "|".join(re.escape(f) + end for f in ordered)
    return alternatives


def _lower(char: str) -> str:
    # A pattern that ignores case matches a character as its lowercase: forms that differ only
    # in case share their place in the trie. One whose lowercase is longer stays as it is.
    lower = char.lower()
    return lower if len(lower) == 1 else char


def _same(char: str) -> str:
    return char


_EDGE_LOCK: Final = threading.Lock()
# What a decoder writes for bytes it cannot read, as a cut inside a character leaves them.
_UNREADABLE: Final = "\ufffd"
# The tail of a character reference a cut left at the start of a text ("115;", "x73;", "amp;"),
# and of a ``\u`` or percent escape ("u0073", "073", "3").
_CUT_REFERENCE: Final = re.compile(r"[#xX]?[A-Za-z0-9]*;")
_CUT_ESCAPE: Final = re.compile(r"[uU]?[0-9A-Fa-f]{0,4}")
# The start of an escape a cut left at the end of a text ("&#11", "&am", "%7", "\u00").
_CUT_AT_END: Final = re.compile(r"(?:&#?[A-Za-z0-9]*|%[0-9A-Fa-f]?|\\(?:u[0-9A-Fa-f]{0,3})?)\Z")


class _Group:
    """The forms of the values one search looks for: one category's, or one held value's that is
    noted when found (see :meth:`HeldSecrets.note_values`). An ``exact`` group's are held user
    names, found only as the redactor finds a held value: in its views of the text, in no other
    case than their forms'."""

    def __init__(self, category: Category, watched: str, exact: bool) -> None:
        self.category = category
        self.watched = watched
        self.exact = exact
        self.modes: dict[str, int] = {}
        self.searches: tuple[re.Pattern[str], ...] = ()
        self._candidates: re.Pattern[str] | None = None
        self._keys: dict[str, bool] = {}
        self._edge: tuple[str, ...] | None = None

    def add(self, value: str, *, anywhere: bool = False, digits_after: bool = False) -> None:
        # What the value is made of is what is left without the characters read as not there.
        bare = "".join(c for c in value if not ignorable(c))
        size = len(value) if self.exact else len(bare)
        anywhere = (
            anywhere
            or size >= WHOLE_WORD_BELOW
            or (self.category in LOCKED and size >= CREDENTIAL_ANYWHERE_FROM)
        )
        # A value that begins and ends in punctuation (``"a"``) needs no word boundary: nothing
        # of it can be a part of a longer word, so it is found glued to a letter as well.
        anywhere = anywhere or _punctuated(value)
        mode = _AS_ANYWHERE if anywhere else _AS_WORD
        if mode == _AS_WORD and digits_after and not bare.isdigit():
            mode = _AS_WORD_DIGITS
        forms = set(written_forms(value))
        if not self.exact:
            if bare:
                forms |= written_forms(bare)
            # Case-folded, for a case change that changes a character's length (see _folded).
            forms |= {form.casefold() for form in forms}
        for form in forms:
            here = _AS_ANYWHERE if len(form) >= WHOLE_WORD_BELOW else mode
            self.modes[form] = max(self.modes.get(form, _AS_WORD), here)

    def done(self) -> None:
        """Compile the searches: one for the forms matched anywhere and one for those matched
        only as a whole word, each finding its forms (in any case, unless the group is exact) at
        every place one starts, overlapping ones included, the longest at each place. The same
        whatever order the values came in."""
        key, flags = (_same, re.NOFLAG) if self.exact else (_lower, re.IGNORECASE)
        anywhere, whole, digits = (
            [f for f, mode in self.modes.items() if mode == wanted]
            for wanted in (_AS_ANYWHERE, _AS_WORD, _AS_WORD_DIGITS)
        )
        searches = []
        if anywhere:
            searches.append(f"(?=({_search(anywhere, key, '', flags)}))")
        if whole:
            searches.append(
                f"(?=({_WORD_BEFORE}{_search(whole, key, _WORD_AFTER, flags, _WORD_BEFORE)}))"
            )
        if digits:
            found = _search(digits, key, _DIGITS_THEN_END, flags, _ASCII_BEFORE)
            searches.append(f"(?=({_ASCII_BEFORE}{found}))")
        self.searches = tuple(re.compile(search, flags) for search in searches)
        # Everything a shared masker reads is made here, before it is shared: nothing is filled in
        # on first use, where a second thread would see it half done.
        self._candidates = None
        short = [*whole, *digits]
        self._keys = {"".join(map(_lower, f)): False for f in whole}
        self._keys |= {"".join(map(_lower, f)): True for f in digits}
        if short:
            search = _search(short, _lower, "", re.IGNORECASE)
            self._candidates = re.compile(f"(?=({search}))", re.IGNORECASE)

    def edge_forms(self) -> tuple[str, ...]:
        """The forms of the group's values, as ``key`` reads them (see :meth:`done`), that an edge
        is compared with. Made on first use, whole, under a lock: most texts have no edge."""
        if (forms := self._edge) is None:
            with _EDGE_LOCK:
                if (forms := self._edge) is None:
                    key = _same if self.exact else _lower
                    forms = tuple(sorted({"".join(map(key, f)) for f in self.modes if len(f) > 1}))
                    self._edge = forms
        return forms

    def edge_start(self, view: str, least: int) -> int:
        """How much of ``view``'s start (``view`` as :meth:`edge_forms` reads, in any case), after
        any U+FFFD, is the end of a form, at ``least`` characters or more; 0 if none is. The
        longest end is taken. Only the start of ``view`` is compared with a form's end: what a
        form is written as is read as ``view`` has it, with an escape decoded and a character
        read as not there taken out, however many characters the text spent on it."""
        # A cut inside a character of the value leaves its bytes as U+FFFD before the rest.
        rest = view.lstrip(_UNREADABLE)
        if len(rest) < least:
            return 0
        head, size = rest[:least], 0
        for form in self.edge_forms():
            at = form.find(head, 1)
            while at != -1:
                if len(form) - at > size and rest.startswith(form[at:]):
                    size = len(form) - at
                at = form.find(head, at + 1)
        return len(view) - len(rest) + size if size else 0

    def edge_end(self, view: str, least: int) -> int:
        """Where the part of ``view``'s end, before any U+FFFD, that is the start of a form (not
        the whole form), ``least`` characters or more, starts; ``len(view)`` if none is."""
        rest = view.rstrip(_UNREADABLE)
        if len(rest) < least:
            return len(view)
        tail, size = rest[-least:], 0
        for form in self.edge_forms():
            at = form.find(tail)
            while at != -1:
                if size < at + least < len(form) and rest.endswith(form[: at + least]):
                    size = at + least
                at = form.find(tail, at + 1)
        return len(rest) - size if size else len(view)

    def whole_as_shown(self, view: _View, text: str, kept: array[int] | None) -> list[Span]:
        """Each short form in ``view`` that stands as a whole word in ``text`` as a fence shows it
        (with the characters it removes taken out, which leaves U+FE0E and U+FE0F), wherever
        ``view`` has it: the neighbours of a form are judged there, not in ``view``, in which each
        default-ignorable character is gone (#350). Found, with the forms' own search, only where
        a form is, so all the forms at a place are looked at, not the longest alone."""
        if self._candidates is None:
            return []
        found: list[Span] = []
        for match in self._candidates.finditer(view.text):
            start, longest = match.start(1), match.end(1) - match.start(1)
            for size in range(longest, 0, -1):
                key = "".join(map(_lower, view.text[start : start + size]))
                if key in self._keys:
                    first, end = view.span(start, start + size)
                    if _whole_as_shown(text, kept, first, end, self._keys[key]):
                        found.append(Span(first, end, self.category, self.watched))
        return found


def _whole_as_shown(
    text: str, kept: array[int] | None, start: int, end: int, digits: bool = False
) -> bool:
    """Whether no letter or digit stands next to ``text[start:end]`` in ``text`` as a fence shows
    it: ``kept`` gives where each character it keeps stands (None: all of them). With ``digits``,
    only an ASCII letter or digit is a neighbour, and the ASCII digits after the value are not."""
    word = _ascii_alnum if digits else str.isalnum
    if kept is None:
        before, after = start - 1, end
        while digits and after < len(text) and text[after] in _DIGITS:
            after += 1
    else:
        i = bisect_left(kept, start)
        before = kept[i - 1] if i > 0 else -1
        j = bisect_left(kept, end)
        while digits and j < len(kept) and text[kept[j]] in _DIGITS:
            j += 1
        after = kept[j] if j < len(kept) else len(text)
    return not ((before >= 0 and word(text[before])) or (after < len(text) and word(text[after])))


_DIGITS: Final = frozenset("0123456789")


def _ascii_alnum(char: str) -> bool:
    return char.isascii() and char.isalnum()


def _lowered(text: str) -> str:
    """``text`` as a search that ignores case reads each character (see :func:`_lower`), at C
    speed and as long."""
    table = {ord(c): low for c in set(text) if (low := _lower(c)) != c}
    return text.translate(table) if table else text


def _cut_variants(text: str, edge: Edge) -> list[tuple[int, str]]:
    """The text a cut inside an escape (a character reference, a ``\\u`` or percent escape) may
    have left: with what is left of the escape taken off its start, or its end. A text holds
    the escape's own characters there, which no view of it decodes, so the part of a value
    that follows (precedes) is read as a text of its own, and the hidden part reaches back over
    the debris. Few: the debris is read once, and at most six places are tried."""
    if edge == "start":
        at = {m.end() for m in (_CUT_REFERENCE.match(text),) if m}
        escape = _CUT_ESCAPE.match(text)
        at |= set(range(1, escape.end() + 1)) if escape else set()
        return [(i, text[i:]) for i in sorted(at) if 0 < i < len(text)]
    found = _CUT_AT_END.search(text)
    return [(found.start(), text[: found.start()])] if found and found.start() > 0 else []


_HELD_GROUPS: Final[
    weakref.WeakKeyDictionary[HeldSecrets, dict[frozenset[Category], list[_Group]]]
] = weakref.WeakKeyDictionary()
_HELD_GROUPS_LOCK: Final = threading.RLock()


def _held_groups(held: HeldSecrets, shown: frozenset[Category]) -> list[_Group]:
    """The searches for ``held``'s values under a policy that shows ``shown``, made once for the
    held set: it is whole before it is put here, and nothing in a group changes afterwards."""
    if (found := _HELD_GROUPS.get(held, {}).get(shown)) is not None:
        return found
    with _HELD_GROUPS_LOCK:
        by_shown = _HELD_GROUPS.setdefault(held, {})
        if (found := by_shown.get(shown)) is None:
            groups: dict[tuple[Category, str, bool], _Group] = {}
            for v in held.values:
                exact = v in held.user_names
                category = Category.USER_NAME if exact else Category.CREDENTIAL
                if v and category not in shown:
                    key = (category, v if v in held.watch else "", exact)
                    groups.setdefault(key, _Group(*key)).add(v)
            for group in groups.values():
                group.done()
            found = by_shown[shown] = [groups[key] for key in sorted(groups)]
        return found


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
        # A weak reference: a masker kept with its held set (see ``held_masker``) must not keep it.
        self._held = None if held is None else weakref.ref(held)
        groups: dict[tuple[Category, str, bool], _Group] = {}
        for lit in declared.literals:
            if lit.value and lit.category not in shown:
                key = (lit.category, "", False)
                group = groups.setdefault(key, _Group(*key))
                group.add(lit.value, anywhere=lit.anywhere, digits_after=lit.digits_after)
        for group in groups.values():
            group.done()
        # The held values' searches are the same for every masker of the call, whatever it
        # declares, so they are built once for the held set. A search finds each form at each
        # place it stands, so two searches for one category find what one for both would (the
        # spans are merged), and no answer changes.
        held_groups = _held_groups(held, frozenset(shown)) if held is not None else []
        self._groups = [groups[key] for key in sorted(groups)] + held_groups

    def spans(self, text: str, edge: Edge | None = None, least: int = EDGE_LEAST) -> list[Span]:
        """Every value in ``text``, found as the module's docstring says, each as a span of
        ``text``. With ``edge`` ``"start"`` (or ``"end"``), also the start (end) of the text where
        it is the end (start) of a value, ``least`` characters or more of it, as a cut left it;
        found in every view of the text the values are, so in every form written, however long its
        escapes or its hidden characters make it: each view is compared from its own start (end),
        and no part of the text is read as far as some length. Also where the cut fell inside an
        escape (see :func:`_cut_variants`). The value of a category the policy shows is not."""
        if edge not in (None, "start", "end"):
            raise ValueError(f"edge is 'start' or 'end', not {edge!r}")
        found: list[Span] = []
        if not self._groups:
            return found
        # U+FE0E and U+FE0F are the default-ignorable characters a fence keeps: only where the
        # text has one does a short value's word boundary differ as the text is shown (#350).
        shown = "\ufe0e" in text or "\ufe0f" in text
        mapped = strip_invisible_map(text) if shown else None
        kept = mapped[1] if mapped is not None else None
        for read in _views(text):
            view = read.view
            for group in self._groups:
                if not (read.exact if group.exact else read.other):
                    continue
                for search in group.searches:
                    for match in search.finditer(view.text):
                        start, end = view.span(*match.span(1))
                        found.append(Span(start, end, group.category, group.watched))
                if shown and not group.exact:
                    found += group.whole_as_shown(view, text, kept)
            if (held := None if self._held is None else self._held()) is not None:
                # a held credential in Base64 (see encoded)
                found += [
                    Span(*view.span(s, e), Category.CREDENTIAL)
                    for s, e in encoded_in(view.text, held, anywhere=True)
                ]
            if edge is not None:
                found += self._edge_of(read, held, len(text), edge, least)
        if edge is not None:
            for at, variant in _cut_variants(text, edge):
                found += [
                    # A part found past what a cut left of an escape reaches back over it.
                    Span(0, at + span.end, span.category)
                    if edge == "start"
                    else Span(span.start, len(text), span.category)
                    for span in self._edge_spans(variant, edge, least)
                ]
        return found

    def _edge_spans(self, text: str, edge: Edge, least: int) -> list[Span]:
        """The edge of ``text`` alone (see :meth:`spans`)."""
        held = None if self._held is None else self._held()
        return [
            span
            for read in _views(text)
            for span in self._edge_of(read, held, len(text), edge, least)
        ]

    def _edge_of(
        self, read: _Read, held: HeldSecrets | None, size: int, edge: Edge, least: int
    ) -> list[Span]:
        """The part of the text at its ``edge`` that is the end (start) of a value, in one view
        of it: as a span of the text, from its start or to its end."""
        view, found, lowered = read.view, [], None
        for group in self._groups:
            if not (read.exact if group.exact else read.other):
                continue
            if lowered is None:
                lowered = _lowered(view.text)
            seen = view.text if group.exact else lowered
            if edge == "start":
                if length := group.edge_start(seen, least):
                    found.append(Span(0, view.span(0, length)[1], group.category))
            elif (at := group.edge_end(seen, least)) < len(seen):
                found.append(Span(view.span(at, len(seen))[0], size, group.category))
        if held is not None:
            # a part of a held credential in Base64 at the edge (see encoded)
            if edge == "start" and (stop := encoded_edge(view.text, held, least)) is not None:
                found.append(Span(0, view.span(0, stop)[1], Category.CREDENTIAL))
            elif edge == "end":
                back = encoded_edge(view.text, held, least, end=True)
                if back is not None:
                    found.append(
                        Span(view.span(back, len(view.text))[0], size, Category.CREDENTIAL)
                    )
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


# --- what the redactor hides, in the text ---------------------------------------------------------

_MARKER: Final = re.compile("|".join(re.escape(m) for m in sorted(MARKERS, key=len, reverse=True)))

type _Runs = list[tuple[int, int]]
# A run of the text that an output hides, with the markers it writes there.
type _Hidden = list[tuple[int, int, tuple[str, ...]]]
_PADDED: Final = re.compile(r"\s*(" + _MARKER.pattern + r")\s*")
# The redactor's notice of a cut after a marker that took its first words in: ``[REDACTED] before
# redaction]`` (a pass that hides the rest of a line, a header's value, does not stop at the cut).
_EATEN_NOTICE: Final = re.compile(r"(?<=\]) before redaction\]\Z")


def _without_notice(shown: str) -> tuple[str, bool]:
    """``shown`` without the redactor's notice of a cut, and whether it had one: the notice, or
    what a pass left of it, which is nothing that the text can have shown."""
    body = shown.removesuffix(TRUNCATED)
    if body != shown:
        return body, True
    eaten = _EATEN_NOTICE.search(shown, max(0, len(shown) - 32))
    return (shown, False) if eaten is None else (shown[: eaten.start()], True)


# The start of a marker, at the end of a text that was cut inside one.
_MARKER_START: Final = re.compile(
    "(?:" + "|".join(re.escape(m[:n]) for m in MARKERS for n in range(len(m) - 1, 0, -1)) + ")$"
)


def _laid(
    text: str,
    shown: str,
    *,
    certain: bool = False,
    reach: list[int] | None = None,
    padded: bool = True,
) -> _Hidden | None:
    """:func:`_lay`; and, unless ``padded`` is False (a text the passes do not fall back on),
    where ``shown`` is not the text with runs replaced only because of
    white space it has beside a marker that the text does not (a pass writes ``Cookie:x`` as
    ``Cookie: [REDACTED]``), :func:`_lay` of it with that white space taken out and each run
    starting and ending at its first and last character that is not white space: which white
    space beside a marker is shown and which is hidden is not known then, and none counts as
    either. Every other piece still has to be in the text as it is, so an output that is not the
    text's is not laid."""
    tried: list[int] = []
    if (laid := _lay(text, shown, certain=certain, reach=tried)) is None:
        if not padded or (spaced := _PADDED.sub(r"\1", shown)) == shown:
            return None
        tried = []
        if (laid := _lay(text, spaced, certain=certain, reach=tried)) is None:
            return None
        laid = _trimmed(text, laid)
    if reach is not None:
        reach += tried
    return laid


def _trimmed(text: str, laid: _Hidden) -> _Hidden:
    """``laid`` with white space taken from the ends of each run."""
    trimmed: _Hidden = []
    for start, end, marks in laid:
        while start < end and text[start].isspace():
            start += 1
        while end > start and text[end - 1].isspace():
            end -= 1
        if start < end:
            trimmed.append((start, end, marks))
    return trimmed


def _lay(
    text: str, shown: str, *, certain: bool = False, reach: list[int] | None = None
) -> _Hidden | None:
    """The runs of ``text`` that ``shown``, an output for it, may hide. ``shown`` is ``text``
    with runs replaced by markers: the text between two markers is as it was, so the runs lie
    between the places each piece can stand. Where a piece could stand in more than one place
    (it is in the text twice) the output can be laid over the text in more than one way: the
    runs are as wide as any way makes them, so the result hides at least what ``shown`` does; or,
    with ``certain``, as narrow as every way makes them (a run may be empty, and is left out), so
    the result is what ``shown`` hides however it is laid. A text the redactor cut (it ends in
    the note of that) is read as far as it goes: what is past the cut, which no fence shows, is
    in no run, and with ``reach`` the place the last piece of a cut text ends, at the earliest, is
    added to it. None where ``shown`` is no such text."""
    body, cut = _without_notice(shown)
    if cut and (split := _MARKER_START.search(body, max(0, len(body) - 16))) is not None:
        # A cut that falls inside a marker (the redactor cut text whose values were already
        # replaced by one): what the marker stood for is not known, so the text is read as far
        # as the marker's start and no further.
        body = body[: split.start()]
    pieces = _MARKER.split(body)
    marks = _MARKER.findall(body)
    if len(pieces) == 1:
        if cut and reach is not None:
            reach.append(len(pieces[0]))
        return [] if text.startswith(pieces[0]) and (cut or text == pieces[0]) else None
    # Markers side by side are one marker that hides a character for each.
    groups: list[tuple[int, str, tuple[str, ...]]] = [(0, pieces[0], ())]
    for piece, mark in zip(pieces[1:], marks, strict=True):
        cover, before, kinds = groups[-1]
        if before == "" and len(groups) > 1:
            groups[-1] = (cover + 1, piece, (*kinds, mark))
        else:
            groups.append((1, piece, (mark,)))
    # The first piece starts the text and the last ends it (or, in a cut text, stands as early as
    # it can). A piece between stands as early as it can after the one before it (from the front),
    # and as late as it can before the one after it (from the back): a run starts at the earliest
    # end of the piece before it, and ends at the latest start of the piece after it.
    first, last = groups[0][1], groups[-1][1]
    size = len(text)
    if not text.startswith(first) or not (cut or text.endswith(last)):
        return None
    early = [(0, len(first))]
    for index, (cover, piece, _) in enumerate(groups[1:], start=1):
        ends = index == len(groups) - 1 and not cut
        at = size - len(piece) if ends else text.find(piece, early[-1][1] + cover)
        if at == -1 or at < early[-1][1] + cover:
            return None
        early.append((at, at + len(piece)))
    # A piece fits the place the front gave it, so it is found there at the latest.
    if cut and reach is not None:
        reach.append(early[-1][1])
    late = [early[-1]]
    for index in range(len(groups) - 2, 0, -1):
        at = text.rfind(piece := groups[index][1], 0, late[-1][0] - groups[index + 1][0])
        late.append((at, at + len(piece)))
    late.reverse()
    late.insert(0, early[0])
    found: _Hidden = []
    for i in range(len(groups) - 1):
        # The piece before the run ends at the latest at late[i], and the one after it starts
        # at the earliest at early[i + 1]: that much is hidden however it is laid.
        start, end = (late[i][1], early[i + 1][0]) if certain else (early[i][1], late[i + 1][0])
        if start < end:
            found.append((start, end, groups[i + 1][2]))
    return found


def hidden(text: str, shown: str) -> _Runs | None:
    """:func:`_laid`'s runs of ``text``, without their markers."""
    laid = _laid(text, shown, padded=False)
    return None if laid is None else [(start, end) for start, end, _ in laid]


def _union(runs: Iterable[tuple[int, int]]) -> _Runs:
    joined: _Runs = []
    for start, end in sorted(runs):
        if joined and start <= joined[-1][1]:
            joined[-1] = (joined[-1][0], max(joined[-1][1], end))
        else:
            joined.append((start, end))
    return joined


def _not_in(runs: _Runs, inside: _Runs) -> _Runs:
    """The parts of ``runs`` that no run of ``inside`` covers (each joined, in order)."""
    left: _Runs = []
    at = 0
    for start, end in runs:
        while at < len(inside) and inside[at][1] <= start:
            at += 1
        here, index = start, at
        while index < len(inside) and inside[index][0] < end:
            if inside[index][0] > here:
                left.append((here, inside[index][0]))
            here = max(here, inside[index][1])
            index += 1
        if here < end:
            left.append((here, end))
    return left


def _written(text: str, found: _Hidden, limit: int | None = None) -> str:
    """``text`` with each run of ``found`` (the runs of two outputs) replaced by markers, where
    runs that overlap or touch are one run. A run that one output hides as it stands keeps the
    markers that output wrote there; where none does, the marker is the kind every output wrote
    in it, or :data:`REDACTED` where they wrote more than one. With a ``limit``, the text is cut
    there, as the redactor cuts one, and ends in the note of that."""
    runs: list[tuple[int, int, list[tuple[int, int, tuple[str, ...]]]]] = []
    for start, end, marks in sorted(found, key=lambda run: run[:2]):
        if limit is not None:
            if start >= limit:
                continue
            end = min(end, limit)
        run = (start, end, marks)
        if runs and run[0] <= runs[-1][1]:
            last = runs[-1]
            runs[-1] = (last[0], max(last[1], run[1]), [*last[2], run])
        else:
            runs.append((run[0], run[1], [run]))
    shown: list[str] = []
    done = 0
    for start, end, entries in runs:
        whole = {marks for s, e, marks in entries if (s, e) == (start, end)}
        kinds = {mark for _, _, marks in entries for mark in marks}
        if len(whole) == 1:
            marks = next(iter(whole))
        else:
            marks = (next(iter(kinds)) if len(kinds) == 1 else REDACTED,)
        shown += (text[done:start], *marks)
        done = end
    if limit is None:
        shown.append(text[done:])
        return "".join(shown)
    shown.append(text[done:limit])
    return "".join(shown) + TRUNCATED


def _as_much_as_redact(
    line: str, masked: str, outputs: tuple[str, ...], *, padded: bool = True
) -> str | None:
    """``masked``, the line with its values masked and then its shapes, or, where one of
    ``outputs`` (:func:`~mcparr.safety.redact.redact` on the line by itself, with what the call
    holds and no declared value, first, then, where the passes fell back, the older output and
    each outcome of the shape passes) hides a character that ``masked`` shows, every output's
    hidden runs written as one marker each: the masker never shows what the redactor hides (#353).
    With ``padded`` False (the passes did not fall back) the outputs are laid over the line as
    on main: no white space beside a marker is let go.

    An output can be laid over the line in more than one way when a piece of it is in the line
    twice: what the masker hid is what it hid in every way, and what an output hid is what it
    hid in any way, and ``masked`` is kept only if the second is within the first. What is
    written is checked the same way: it must hide, in every way it can be laid, the whole of the
    outputs' runs. A text one output cut (as the redactor does past its length) is written as far
    as the shorter of them reaches, and cut there. None where the whole text is to be masked:
    where an output cannot be laid over the line, or the line holds a marker of its own, which no
    layout tells from a hidden run, or what is written can be read as showing a character."""
    text = strip_invisible(line)
    if "[REDACTED" in text:
        # No layout tells a marker of the text's own from a hidden run: the redactor's output
        # (the first) is kept only where it is the same.
        return masked if outputs[0] == masked else None
    # An output that is the line hides nothing (but where nothing falls back, it is laid as it
    # always was: an output that is the line leaves ``masked`` to be laid over it).
    shown = tuple(
        output for output in outputs if output != masked and (not padded or output != text)
    )
    if not shown:
        return masked
    reach: list[int] = []
    other: _Hidden = []
    for output in shown:
        if (laid := _laid(text, output, reach=reach, padded=padded)) is None:
            return None
        other += laid
    if (own := _laid(text, masked, reach=reach, padded=padded)) is None:
        return None
    sure = _laid(text, masked, certain=True, padded=padded) or []
    if not _not_in(_union((s, e) for s, e, _ in other), _union((s, e) for s, e, _ in sure)):
        return masked
    return _written_over(text, [*other, *own], min(reach) if reach else None, padded=padded)


def _written_over(
    text: str,
    found: _Hidden,
    limit: int | None,
    must: _Hidden | None = None,
    *,
    padded: bool = True,
) -> str | None:
    """``text`` with the runs of ``found`` written as markers (see :func:`_written`), or None
    where that can be laid over the text so as to show a character of a run of ``must`` (the
    runs of ``found``, unless given): it is the text with runs replaced, which can be laid over
    it in more than one way too, and stands only if every way hides all that was to be hidden.
    A text cut at ``limit`` that does not stand (what is left of a run at the cut can be laid in
    two places) is cut where the last run before it starts instead, and shows less."""
    ends = [len(text)]
    if limit is not None:
        ends = [limit, *sorted({s for s, _, _ in found if s < limit})[-1:]]
    for reach in ends:
        written = _written(text, found, None if limit is None else reach)
        union = _union(
            (s, min(e, reach)) for s, e, _ in (found if must is None else must) if s < reach
        )
        certain = _laid(text, written, certain=True, padded=padded) or []
        if not _not_in(union, _union((s, e) for s, e, _ in certain)):
            return written
    return None


_WORD: Final = re.compile(r"\S+")


def _symmetric(first: _Runs, second: _Runs) -> _Runs:
    """The parts of the text that exactly one of two lists of runs covers (each a union)."""
    return _union([*_not_in(first, second), *_not_in(second, first)])


def _by_words(line: str, outputs: tuple[str, ...]) -> str | None:
    """``line`` with, for several outputs the shape passes gave it (see
    :func:`~mcparr.safety.redact.redact_strict_outputs`), what any of them hides, and each word
    (a run of characters between white space) that they disagree on, hidden whole: a place where
    one output hides a character that another shows, in some way either can be laid over the
    line, makes the word it is in a disagreement. None where the whole line is to be masked: an
    output cannot be laid over the line, or the line holds a marker of its own, or what is
    written can be read as showing a character that any output hides (see
    :func:`_as_much_as_redact`)."""
    text = strip_invisible(line)
    if "[REDACTED" in text:
        return None
    reach: list[int] = []
    wide: list[_Hidden] = []
    differ: _Runs = []
    first: _Runs = []
    for index, output in enumerate(outputs):
        if (laid := _laid(text, output, reach=reach)) is None:
            return None
        some = _union((s, e) for s, e, _ in laid)
        if index == 0:
            first = some
        else:
            differ += _symmetric(some, first)
        wide.append(laid)
    words = [match.span() for match in _WORD.finditer(text)]
    ends = [end for _, end in words]
    starts = [start for start, _ in words]
    masked: set[int] = set()
    for start, end in _union(differ):
        masked.update(range(bisect_right(ends, start), bisect_left(starts, end)))
    found = [run for laid in wide for run in laid]
    found += [(*words[word], (REDACTED,)) for word in sorted(masked)]
    return _written_over(text, found, min(reach) if reach else None, [r for w in wide for r in w])


def mask(
    value: str,
    declared: Declared,
    *,
    shown: frozenset[Category] = frozenset(),
    edge: Edge | None = None,
    edge_least: int = EDGE_LEAST,
    then: Callable[[str], str] | None = None,
) -> str | None:
    """``value`` as the one line a fence shows, with every declared value and every held one
    masked in one pass, and then every secret-shaped value (see
    :func:`~mcparr.safety.redact.redact_strict_outputs`); where those fall back to older output,
    each word they disagree on is masked (see :func:`_by_words`). None where the whole text is to
    be masked. Where the redactor would hide more of a text than that, the more is masked too (see
    :func:`_as_much_as_redact`). Each held user name it finds is noted (see
    :meth:`HeldSecrets.note_values`), as the redactor notes it, unless the whole text is masked.

    With ``edge``, the part of a value at the start or end of the text goes too (see
    :meth:`Masker.spans`), before the passes, so every pick among outputs sees it. With ``then``,
    the kind's own pass runs on the answer picked, before the last step (see :func:`_after`)."""
    return with_last_step(lambda: _masked(value, declared, shown, edge, edge_least, then))


def _masked(
    value: str,
    declared: Declared,
    shown: frozenset[Category],
    edge: Edge | None = None,
    least: int = EDGE_LEAST,
    then: Callable[[str], str] | None = None,
) -> str | None:
    """:func:`mask` without the last step, which :func:`mask` puts over this answer (#379)."""
    held = current_held()
    return _after(_mask(one_line(value), declared.masker(shown, held), held, edge, least), then)


def _after(masked: str | None, then: Callable[[str], str] | None) -> str | None:
    """``masked``, the answer picked, after ``then``, a pass of the kind's own that may only
    replace runs of it by markers. What it gives is checked: it must be ``masked`` with runs
    replaced by one of MARKERS (:func:`_lay` lays it over ``masked``, every piece between markers
    standing in ``masked`` in order, the first at its start and the last at its end). A pass that
    shows a character or a piece that ``masked`` does not hold, reorders, joins what a marker
    kept apart or writes another marker is not trusted, and the whole text is masked (None):
    the pass is the kind's, and what it was to hide is not known to be hidden. The check does not
    tell whether the pass hid anything, or hid what it should, only that it showed nothing
    new. Runs in the step's place, before the last step: that step reads the markers the pass
    writes, and is the final operation on the answer (#379)."""
    if masked is None or then is None:
        return masked
    changed = then(masked)
    if changed == masked:
        return masked
    return changed if isinstance(changed, str) and _lay(masked, changed) is not None else None


# One masker for the values a call holds and nothing declared, built once for every text of every
# call that holds them (#333). It is kept with the held set and no longer: when the set goes
# (a reload, a Test), so does the masker. The masker holds no reference to the set. It is made
# whole before it is put here, and nothing in it changes afterwards: threads share it.
_HELD_ONLY: Final[weakref.WeakKeyDictionary[HeldSecrets, Masker]] = weakref.WeakKeyDictionary()
# Reentrant: a signal handler that logs while this thread holds it must not wait for itself.
_HELD_ONLY_LOCK: Final = threading.RLock()
_NOTHING_HELD: Final = Masker(Declared())


def held_masker(held: HeldSecrets | None) -> Masker:
    """The :class:`Masker` for ``held``'s values alone, made once for the held set."""
    if held is None or not held.values:
        return _NOTHING_HELD
    # A masker is read without the lock (one dict lookup); one is built under it, once.
    if (found := _HELD_ONLY.get(held)) is not None:
        return found
    with _HELD_ONLY_LOCK:
        found = _HELD_ONLY.get(held)
        if found is None:
            found = _HELD_ONLY[held] = Masker(Declared(), held=held)
        return found


def mask_held(text: str) -> str:
    """During a tool call, ``text`` with each held value replaced by the marker, found as the
    masker finds it (any case, any encoding) and nothing else changed: for a short word an app
    reports from a fixed list, which no pass reads and which is text from outside all the same
    (#333). With nothing held, ``text`` as it is."""
    spans = held_masker(current_held()).spans(text)
    return marked(text, spans, REDACTED) if spans else text


def mask_text(
    value: str,
    *,
    lines: bool = False,
    max_length: int | None = None,
    edge: Edge | None = None,
    edge_least: int = EDGE_LEAST,
    then: Callable[[str], str] | None = None,
    found: list[bool] | None = None,
) -> str | None:
    """:func:`mask` for a text with no declared value: what a call holds is masked, with one
    masker for all its texts (see :func:`held_masker`). The whole text is read, whatever its
    length: the redactor shows no more than its first 65,536 characters, but a value past them can
    still be a form that the cut splits. With ``lines`` its line breaks stay as they are, for a
    log or an error, and not one line as a fence shows it. With ``max_length`` the text is cut
    there, and the cut never splits a marker, as a fence's. None where the whole text is to be
    masked."""
    if max_length is None:
        return with_last_step(lambda: _masked_text(value, lines, edge, edge_least, then, found))
    with unstepped():
        masked = _masked_text(value, lines, edge, edge_least, then, found)
    if masked is None:
        return None
    # The cut falls where it falls on the answer without the last step, and the step is laid over
    # what is left: what is shown is a part of what the text shows without the step (#379).
    shown, cut = last_step_within(masked, max_length, MARKERS)
    return shown + TRUNCATION_MARKER if cut else shown


def mask_text_found(
    value: str,
    *,
    lines: bool = False,
    found: list[bool] | None = None,
    declared: Declared | None = None,
) -> tuple[str | None, bool]:
    """:func:`mask_text` with no cut, the values of ``declared`` masked too, and whether one of
    them or a value that a call holds was found in the text,
    in any form the masker reads: for a caller that compares the answer with another where it
    was. The bool returned is True only for a value found. Where ``found`` is given, True is also
    added to it where the passes fell back to older output with no value found (see
    :func:`_mask_spans`): the two say different things."""
    seen = [False]

    def run() -> str | None:
        held = current_held()
        masker = held_masker(held) if declared is None else declared.masker(held=held)
        masked, seen[0] = _mask_found(
            value if lines else one_line(value), masker, held, found=found
        )
        return masked

    return with_last_step(run), seen[0]


def _masked_text(
    value: str,
    lines: bool,
    edge: Edge | None = None,
    least: int = EDGE_LEAST,
    then: Callable[[str], str] | None = None,
    found: list[bool] | None = None,
) -> str | None:
    """:func:`mask_text` without the cut and the last step."""
    held = current_held()
    line = value if lines else one_line(value)
    return _after(_mask(line, held_masker(held), held, edge, least, found), then)


def _same_marks(held: HeldSecrets, line: str, marks: str) -> bool:
    """Whether :func:`~mcparr.safety.redact.redact` marks the values in ``line`` as ``marks``
    does, with no bound to compare with (``held`` holds no form f2c9936 did not, which is found
    in ``line``), so its shape passes are given ``marks`` as they were."""
    # A safeguard nobody has seen fire (290,000 texts tried): where the redactor holds a form that
    # f2c9936 did not, it also gives the whole text if its output shows anything that the same
    # passes with f2c9936's forms alone hide, which a mark standing in a form's place can make
    # them. ``masked`` is not compared with that bound, so the redactor is run (#134).
    if held.adds_to_before(line):
        return False
    return held.scrub(line, HELD_MARK, note=False) == marks


def _net(line: str, masked: str, outputs: tuple[str, ...]) -> str | None:
    """:func:`_as_much_as_redact`, and where the last step over its answer still shows what the
    redactor's answer with the step hides, that answer is one more output to hide (#550). The step
    finds a secret by its name, and a value the masker hid whole can take the name of the next
    with it (``sid=user:pw@host,apikey: K``), so it has nothing to find in what the masker gives.
    Only where it shows more: else the outputs, and the markers they write, stay as they are."""
    answer = _as_much_as_redact(line, masked, outputs)
    if answer is None:
        return None
    full = stepped(outputs[0])
    if full in outputs or full == line:
        return answer
    # What is shown after the step is what counts: a place that the redactor's answer hides in
    # every way it can be laid, and the masker's shows in one, is one the net must hide.
    after, text = stepped(answer), strip_invisible(line)
    hides = _laid(text, full, certain=True)
    held_back = _laid(text, after, certain=True)
    if hides is None or held_back is None:
        return REDACTED
    if not _not_in(_union((s, e) for s, e, _ in hides), _union((s, e) for s, e, _ in held_back)):
        return answer
    # Where the step's answer cannot be laid over the line, the line is hidden whole.
    return _as_much_as_redact(line, answer, (full,)) or REDACTED


def _mask_spans(
    line: str, spans: list[Span], held: HeldSecrets | None, found: list[bool] | None = None
) -> str | None:
    """:func:`_mask` with the values found in ``line``. Where ``found`` is given, True is added to
    it if a value was found or the passes fell back to older output: the only texts the redactor's
    own answer can differ from this one on."""
    marks = marked(line, spans, HELD_MARK)
    outputs, weaker = redact_strict_outputs(marks)
    if found is not None and (spans or weaker):
        found.append(True)
    masked = _by_words(line, outputs) if weaker else outputs[0]
    if masked is not None and (spans or weaker):
        if not weaker:
            # Nothing falls back: the redactor's output on the line by itself, and no other, laid
            # over the line. White space a pass writes beside a marker (after a header's colon:
            # ``X-Token:abc`` is written ``X-Token: [REDACTED]``) is let go. Where the redactor
            # finds the same values and marks them the same way, and holds no form f2c9936 did
            # not, its shape passes would run on the very text they just ran on and give the same
            # output, which is ``masked``: they are not run again.
            if held is None or not _same_marks(held, line, marks):
                masked = _net(line, masked, (redact(line),))
        else:
            # The passes ran on a line with its values marked, and fell back: the redactor, its
            # older output and the passes alone are run on the line too.
            raw = redact_strict_outputs(line)[0]
            if held is None or not held.values:
                # Nothing is held, and the redactor's answer is still its own: where the passes
                # fall back it can hide what none of their outcomes does (#550).
                outputs = (redact(line), *raw)
            else:
                outputs = (redact(line), redact_as_before(line), *raw)
            masked = _net(line, masked, outputs)
    if masked is not None and held is not None:
        held.note_values(span.watched for span in spans if span.watched)
    return masked


def _alone(text: str) -> tuple[str, _Runs, _Runs]:
    """The redactor's answer for ``text`` with nothing held, what its last step takes into a
    secret's marker there, and every secret that the answer hides: what has the marker of one, and
    a login's password, which the step gives the marker of an email. An address or an email that
    a pass hides is none: a held value can be a part of it, and the rest shows then as on main
    (``ops@[REDACTED]``)."""
    before = redact_strict_outputs(text)[0][0]  # without the step
    answer = stepped(before)
    if answer == text or (laid := _laid(text, answer)) is None:
        return answer, [], []
    marked_secret = _union((s, e) for s, e, markers in laid if set(markers) == {REDACTED})
    if answer == before or (passes := _laid(text, before)) is None:
        return answer, [], marked_secret
    already = _union((s, e) for s, e, _ in passes)
    step = _not_in(_union((s, e) for s, e, _ in laid), already)
    return answer, _not_in(marked_secret, already), _union([*marked_secret, *step])


def _mask(
    line: str,
    masker: Masker,
    held: HeldSecrets | None,
    edge: Edge | None = None,
    least: int = EDGE_LEAST,
    found: list[bool] | None = None,
) -> str | None:
    """The text alone that :func:`_mask_found` gives."""
    return _mask_found(line, masker, held, edge, least, found)[0]


def _mask_found(
    line: str,
    masker: Masker,
    held: HeldSecrets | None,
    edge: Edge | None = None,
    least: int = EDGE_LEAST,
    found: list[bool] | None = None,
) -> tuple[str | None, bool]:
    """:func:`_mask_once`, or that with a joined key read (see
    :func:`~mcparr.safety.redact.with_joined_keys`)."""
    return with_joined_keys(
        line, lambda: _mask_once(line, masker, held, edge, least, found), lambda made: made[0]
    )


def _mask_once(
    line: str,
    masker: Masker,
    held: HeldSecrets | None,
    edge: Edge | None = None,
    least: int = EDGE_LEAST,
    found: list[bool] | None = None,
) -> tuple[str | None, bool]:
    """:func:`mask` for ``line`` as it is to be read, with ``masker``'s values,
    and whether one was found (not whether the passes fell back: that is ``found``'s, see
    :func:`_mask_spans`).

    Where a value is found, no secret shows that the redactor hides with nothing held. The marker of
    a held value can stand in for what a pass looks for: with ``plex`` held it splits the name of
    ``X-Plex-Token: a#b``, and takes in the name of ``plex=password=ab&cd``, which the last step
    looks for before the ``&``. So the line is read with nothing marked as well. What the step
    takes into a secret's marker there is marked with the values. If the answer, with the step,
    still shows anything that the one with nothing held doesn't, every secret that one hides is
    marked. That comes second, as a pass may write a marker that says more
    (``[REDACTED-EMAIL]``).

    It must be asked with nothing shown but the declared names, and no numbers: the answer is the
    default's, and a setting or a number comes after it (see :func:`~mcparr.safety.shown.read_over`
    and the call's finisher). ``alone`` is what the redactor hides with nothing held and nothing
    shown, and ``shows_other`` reads text where it has a marker: a kind that a setting shows, or a
    marker with a number, would count as "shows more", and every secret of the line would be hidden
    for nothing. A caller that moves a setting into the masker decides which secrets to hide with
    nothing shown first, and makes its answer from the values the setting leaves hidden and those
    secrets (``tests/safety/test_shown_held_words.py`` keeps the yardstick)."""
    spans = masker.spans(line, edge, least)
    if not spans:
        return _mask_spans(line, spans, held, found), False
    mapped = strip_invisible_map(line)
    text, places = mapped if mapped is not None else (line, range(len(line)))
    alone, ends, hidden = _alone(text)

    def of(runs: _Runs) -> list[Span]:
        return [Span(places[s], places[e - 1] + 1, Category.CREDENTIAL) for s, e in runs if s < e]

    masked = _mask_spans(line, [*spans, *of(ends)], held, found)
    if masked is None or not hidden or not shows_other(stepped(masked), alone):
        return masked, True
    return _mask_spans(line, [*spans, *of(hidden)], held, found), True


def masked_whole(
    text: str,
    lines: bool,
    found: list[bool] | None = None,
    redacted_first: bool = False,
    log: bool = False,
    max_length: int | None = None,
    declared: Declared | None = None,
) -> tuple[str | None, list[str]]:
    """:func:`mask_text` without the cut and the last step, and what main gave for the text (also
    without the step, which the caller puts over it) to compare the result of ours with. Where the
    text holds a held value, never showing what main gave for it hidden: main removed the held
    values first and ran the redactor on what was left, and a shape can end where that text ended
    it and not where the marked one does (``user@[2001:db8::15]%40<hex>``). That is run once more,
    and the masker never shows what it hides (see :func:`_as_much_as_redact`). None for the answer
    where the whole text is to be masked: where the masker says so, or where main's bound gave the
    marker alone. ``found`` is given to :func:`mask_text_found`: it is also filled where the passes
    fell back to older output with no value found, which the returned answer does not say (the
    log compares with the redactor there).

    With ``log`` main's answer is what the log gave: the redactor under the held values (see
    :func:`~mcparr.safety.redact.holding_for_log`), which has a fallback of its own and gives a
    text, never the marker alone where main's log did not. The marker alone comes only from the
    masker."""
    masked, seen = mask_text_found(text, lines=lines, found=found, declared=declared)
    held = current_held()
    # Where the masker found no value the text is masked as main masked it: it finds all that the
    # redactor's search for held values does. The log keeps the redactor's search as well.
    if masked is None or held is None or not (seen or (log and holds_held(text))):
        return masked, []
    if log:
        # The call's and the process's values are held (see :func:`mask_for_log`): the redactor
        # removes them itself, as it did for the log.
        outputs = [_redact_unstepped(text)]
        return _as_much_as_redact(text, masked, tuple(outputs)), outputs
    outputs = [_before(held, text, lines, max_length)]
    if redacted_first:
        outputs.append(_before(held, text, lines, max_length, redacted_first=True))
    # :data:`_WHOLE` can't be laid over the text, so the whole goes. Where a client wrote the same
    # characters, the comparison in the caller finds that more shows.
    answer = _as_much_as_redact(text if lines else one_line(text), masked, tuple(outputs))
    return answer, outputs


def _redact_unstepped(text: str) -> str:
    with unstepped():
        return redact(text)


def _label_as_main(text: str) -> str:
    """The place of an invalid-arguments message as main made its label, before the held values
    were removed from it: redacted, with the redactor's last step, which was part of the text
    that main's removal then read."""
    return contextvars.Context().run(redact, clean_text(text))


def _redacted(text: str) -> str:
    """The redactor's answer for ``text``, made apart from the call: it holds nothing, as main's
    redactor held nothing, and no bound is open."""
    return contextvars.Context().run(_redact_unstepped, text)


# What :func:`_before` gives where main's bound gave the marker alone: told apart from an answer
# that is the marker because the text is a held value, which is no fallback.
_WHOLE: Final = "\x00whole"


def _before(
    held: HeldSecrets,
    text: str,
    lines: bool,
    max_length: int | None = None,
    *,
    redacted_first: bool = False,
) -> str:
    """What main gave for ``text``: the redactor's answer after ``held``'s values were removed
    from it, cleaned first unless ``lines``, or :data:`_WHOLE` where :func:`bounded` found that
    answer to show a character or a piece that the forms f2c9936 held alone hide: in the whole
    answer, or in what a cut to ``max_length`` left of it, which is what main compared. With
    ``redacted_first`` the text was redacted before the values were removed. The text is read
    whole, whatever its length; the pick is made without the last step, as it is one of the two
    answers :func:`_as_much_as_redact` compares (#379)."""

    def make(using: HeldSecrets) -> str:
        # The removal runs in the bound, which sees what it finds; the redactor runs outside it.
        start = _label_as_main(text) if redacted_first else text
        scrubbed = using.scrub(start)
        return _redacted(scrubbed if lines else clean_text(scrubbed))

    def shows(made: str, bound: str) -> bool:
        return _shows_text(made, bound) or (
            max_length is not None and _shows_text(made[:max_length], bound[:max_length])
        )

    with unstepped():
        return bounded(held, make, _WHOLE, shows=shows)


# A log line is cut here, as the redactor cut it (``DEFAULT_MAX_LENGTH``).
LOG_MAX_LENGTH: Final = 65536


def mask_for_log(text: str) -> str:
    """``text``, a part of a log record, masked for every place MCParr writes its log (the
    console and the database, which the log page and the export read): its line breaks stay,
    every kind of value is masked, no setting shows one, and no marker is numbered, since a
    record is read by people who have no call's table (#333). The values are the call's and the
    process's together, as :func:`~mcparr.safety.redact.holding_for_log` has them: a token a login
    gives during the call is only in the process's. With no call (the loop, a worker thread, a
    library's record), the process's own (see :func:`~mcparr.safety.redact.hold_for_process`);
    with none of either, the shapes alone.
    Cut at :data:`LOG_MAX_LENGTH`, never through a marker, and without the word the cut is in."""
    with holding_for_log():
        return _for_log(text)


# The most characters a cut record loses for the word the cut is in.
_LAST_WORD: Final = 4096
# How much of a record that cannot be written as it is cut is tried a second time.
_SHORTER: Final = LOG_MAX_LENGTH - 2 * _LAST_WORD


def _without_last_word(shown: str) -> str:
    """A cut record without the word its cut is in. A secret can be known by what follows it (the
    quote that closes it, the ``@`` after a password), which the cut takes away, so what is left
    of it would show. Of a longer word than :data:`_LAST_WORD` that many characters go, and a
    marker is never split."""
    first = max(0, len(shown) - _LAST_WORD)
    at = len(shown)
    while at > first and not shown[at - 1].isspace():
        at -= 1
    if at > first or at == 0:
        return shown[:at]
    for marker in MARKERS:
        size = len(marker)
        if (start := shown.find(marker, max(0, at - size + 1), at + size - 1)) >= 0:
            return shown[:start]
    return shown[:at]


def _for_log(text: str) -> str:
    """:func:`mask_for_log` with the values held, whose are the call's or the process's. Every
    pick is made without the last step and the step is laid over what is left (#379). A record is
    cut once and says so once: the redactor's own notice of a cut is taken off, and the log's
    stands in its place."""
    found: list[bool] = []
    with unstepped():
        masked, _ = masked_whole(text, True, found, log=True, declared=call_declared())
    if masked is None:
        if len(text) <= LOG_MAX_LENGTH:
            return REDACTED
        # What stands at the cut of a long record can be what no layout tells: a shorter part of
        # it is masked by itself, cut where no held value and no word is.
        shorter = _for_log(_without_last_word(cut_held(text, _SHORTER)))
        return shorter if shorter == REDACTED else shorter + TRUNCATION_MARKER
    body, notice = _without_notice(masked)
    stepped, at, cut = last_step_at(body, LOG_MAX_LENGTH, MARKERS)
    shown = stepped[:at]
    # The log shows no character that the redactor, with its last step, hides: it is what the log
    # used before the masker, and the step can hide a run that the masker's marker does not take
    # in (``name:pw#[REDACTED]`` where the redactor gives ``name:[REDACTED]``). The redactor is run
    # only where a value was found or the passes fell back, and the record was read whole: of
    # 31,099 texts, the answers of the two were the same on each of 22,594 where neither
    # happened. A record cut by the limit or by the redactor's reach is not compared, as it was
    # not before: that is a second run of the passes over its 65,536 characters, which doubles
    # what a long record costs.
    if found and not cut and not notice and (main := redact(text)) != shown:
        if (compared := _as_much_as_redact(text, shown, (main,))) is None:
            return REDACTED
        shown = compared
    if not cut and not notice:
        return shown
    return _without_last_word(shown) + TRUNCATION_MARKER

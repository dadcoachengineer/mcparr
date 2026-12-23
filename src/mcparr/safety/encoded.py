"""Held values in Base64 (#365).

An app, a log or a model can write a held password, key or token in Base64: alone, as a run inside
a longer one (``Authorization: Basic``, a JWT's parts, a ``data:`` URL), or encoded twice. This
module finds them. :func:`held_in` takes a text and a :class:`~mcparr.safety.redact.HeldSecrets`
and gives back each held value in the text, as written or in Base64, with where it stands.

What counts, as the owner pinned it on #365:

- A held password, key or token of 4 or more characters. A value held only as a user name is not
  looked for in Base64: it keeps the redactor's rules.
- Standard and URL alphabets, with and without padding, at each of the three byte offsets of a
  group, alone or inside a longer run, and encoded twice.
- What is decoded is searched as any text is, with the held value's own search
  (:class:`~mcparr.safety.redact.HeldSecrets`), so a value that was percent-encoded, escaped or in
  another letter case before it was encoded is found too.
- The whole run is the place: a run is the longest stretch of Base64 characters, and up to two
  ``=`` that end it.

Not looked for: Base64 split across lines or other characters, Base64 of UTF-16, other encodings
(Base32), three or more layers, and the encoded form of a value that a percent escape splits
(``%2B`` for ``+``).

How it stays short and linear: a run is decoded four times, from each of its first four
characters, which puts one of them on the start of the encoder's groups whatever came before; so
every offset of a value is read. The decoded texts of all runs, from one start, are joined with a
separator no form holds and searched at once, once for the first layer and once for the second. A
run that holds a value is not read again for the second layer. The work is a fixed number of
passes over the text and over what it decodes to, and what the second layer decodes is no longer
than the first's.

Three things keep it fast and change no answer. A run is first checked with a pattern (see
:func:`_look`) for a place that could hold the first bytes of a form: nearly every word has none,
and is not decoded. What was read for a run is remembered by its text. A run at the start of a text
is also read as if cut in the middle of a group, for the values that a cut leaves whole.
"""

from __future__ import annotations

import binascii
import re
import string
import weakref
from bisect import bisect_right
from collections.abc import Collection, Mapping
from itertools import accumulate
from typing import TYPE_CHECKING, Final, NamedTuple

from mcparr.safety.fence import strip_invisible

if TYPE_CHECKING:
    from mcparr.safety.redact import HeldSecrets

# The fewest characters a value must have to be looked for in Base64 (#365).
MIN_VALUE: Final = 4
# Layers: the text's own run, and a run that its decoding holds.
_LAYERS: Final = 2
_STARTS: Final[tuple[int, ...]] = (0, 1, 2, 3)
_ALPHABET: Final = "A-Za-z0-9+/_-"
_URL_ALPHABET: Final = str.maketrans("-_", "+/")
# A character no form of a value holds and no run holds, to join decoded texts with.
_SEPARATORS: Final = tuple(map(chr, range(32)))
# The runs, for the edges of a text: of any length.
_EDGE_RUN: Final = re.compile(rf"[{_ALPHABET}]+={{0,2}}")
_EDGE_RUN_BACK: Final = re.compile(rf"={{0,2}}[{_ALPHABET}]+")
# Texts whose runs were read last, per set of held values.
_KEPT_TEXTS: Final = 4
# Runs of this many characters or fewer are remembered as holding a value or not, up to this many.
_KNOWN_LENGTH: Final = 256
_KNOWN_RUNS: Final = 4096


class Found(NamedTuple):
    """Where a held value stands in a text: ``encoded`` if it is in Base64, and then the span is
    the whole run."""

    start: int
    end: int
    encoded: bool


_STANDARD: Final = string.ascii_uppercase + string.ascii_lowercase + string.digits + "+/"
# The longest a value is looked for in as a pattern: more bytes in a row make a stronger look, but
# a longer pattern.
_LOOK_BYTES: Final = 12


def _sixes(allowed: Collection[int], byte: int, part: int) -> frozenset[int]:
    """The 6-bit values that character ``part`` of a group of 4 (0 to 3) can have, so that byte
    ``byte`` of the group's 3 (0 to 2) is one of ``allowed``. Each byte is held by two characters:
    the first has its first 6 bits or its first 2, the second its last 2 or its last 6. The
    rest of what a character holds is the bits of the byte beside it, which may be any."""
    if (byte, part) == (0, 0):
        return frozenset(v >> 2 for v in allowed)
    if (byte, part) == (0, 1):
        return frozenset((top << 4) | low for top in {v & 3 for v in allowed} for low in range(16))
    if (byte, part) == (1, 1):
        return frozenset(
            (high << 4) | low for low in {v >> 4 for v in allowed} for high in range(4)
        )
    if (byte, part) == (1, 2):
        return frozenset((top << 2) | low for top in {v & 15 for v in allowed} for low in range(4))
    if (byte, part) == (2, 2):
        return frozenset(
            (high << 2) | low for low in {v >> 6 for v in allowed} for high in range(16)
        )
    return frozenset(v & 63 for v in allowed)


def _look(bytes_of: Mapping[int, Collection[int]]) -> re.Pattern[str]:
    """A pattern for a place in a run of Base64 (the standard alphabet) that may decode to text
    holding what ``bytes_of`` says: for each count, a place that holds that many bytes in a row,
    each one of the bytes given for it, at any of the three bytes of a group they may start at.
    A run with no such place, read from any of its characters, decodes to no such text; one that
    has it may hold anything. The first and the last character of a place hold bits of the bytes
    beside it too, which are not the place's, so each is held to what its own byte gives."""
    places = []
    for count, allowed in sorted(bytes_of.items()):
        roles = {(at, part): _sixes(allowed, at, part) for at in range(3) for part in (at, at + 1)}
        written: dict[frozenset[int], str] = {}
        for first in range(3):
            classes: dict[int, frozenset[int]] = {}
            for byte in range(first, first + count):
                group, at = divmod(byte, 3)
                for part in (at, at + 1):
                    position = 4 * group + part
                    allows = roles[at, part]
                    classes[position] = (
                        classes[position] & allows if position in classes else allows
                    )
            for allows in classes.values():
                if allows not in written:
                    chars = "".join(_STANDARD[v] for v in sorted(allows))
                    written[allows] = "[" + re.escape(chars) + "]"
            places.append(
                "".join(written[classes[at]] for at in range(min(classes), max(classes) + 1))
            )
    return re.compile("|".join(places))


def _look_for(forms: Collection[str]) -> re.Pattern[str]:
    """:func:`_look` for text that holds one of ``forms``: its first bytes (up to
    :data:`_LOOK_BYTES`), each one of the bytes that the forms of its length are made of."""
    bytes_of: dict[int, set[int]] = {}
    for form in forms:
        data = form.encode()
        bytes_of.setdefault(min(len(data), _LOOK_BYTES), set()).update(data)
    return _look(bytes_of)


def _group_size(count: int) -> int:
    """The characters Base64 writes for ``count`` bytes."""
    return 4 * ((count + 2) // 3)


def _decoded(segment: str, first: int) -> bytes:
    """``segment``, Base64 in the standard alphabet with no padding, read from its character
    ``first``: the bytes of every whole group, and of the part of the last."""
    size = len(segment) - first
    if size < 2:
        return b""
    if size % 4 == 1:
        size -= 1
    return binascii.a2b_base64(segment[first : first + size] + "=" * (-size % 4))


def _text(data: bytes) -> str:
    return data.decode("utf-8", "replace")


# A run as Base64 in the standard alphabet, the number it stands for, and the starts to read from.
_Item = tuple[str, int, tuple[int, ...]]


class _Table:
    """The runs of one text, and which of them hold a value, as far as that is known."""

    __slots__ = ("ends", "found", "held", "runs", "starts", "text")

    def __init__(self, text: str, runs: list[tuple[int, int]]) -> None:
        self.text = text
        self.runs = runs
        self.starts = [s for s, _ in runs]
        self.ends = [e for _, e in runs]
        self.held: dict[int, bool] = {}
        # The runs that hold a value, once all of them are known.
        self.found: list[tuple[int, int]] | None = None

    def segment(self, number: int) -> str:
        """Run ``number`` as Base64 in the standard alphabet, with no padding."""
        start, end = self.runs[number]
        segment = self.text[start:end].rstrip("=")
        return segment.translate(_URL_ALPHABET) if "-" in segment or "_" in segment else segment


class _Decoder:
    """The search for the held values of one :class:`HeldSecrets` in Base64: ``search`` is a
    search of their own, for the credentials among them of :data:`MIN_VALUE` characters or more,
    with none in Base64 inside it."""

    def __init__(self, search: HeldSecrets, longest: int) -> None:
        forms = search._forms
        self.search = search
        used = "".join(forms)
        self.separator = next(c for c in _SEPARATORS if c not in used)
        shortest = min(len(form.encode()) for form in forms)
        self.minimum = max(6, -(-8 * shortest // 6))
        # A run can hold a value only if it has a place for the bytes of the shortest form, each
        # one that some form is made of (see _look): this leaves out nearly every word, at the
        # cost of one search a run, and gives the same answer as reading all of them.
        self.look = _look_for(forms)
        # ...or, to read a layer further, a place for a run of Base64 characters, the shortest.
        self.look_run = _look({min(self.minimum, _LOOK_BYTES): set((_STANDARD + "-_=").encode())})
        self.runs = re.compile(rf"[{_ALPHABET}]{{{self.minimum},}}={{0,2}}")
        # The longest form, in Base64 once at any offset, and encoded again.
        widest = max(len(form.encode()) for form in forms)
        self.margin = max(longest, _group_size(_group_size(widest + 2) + 2))
        self._kept: tuple[_Table, ...] = ()
        self._known: dict[tuple[str, bool], bool] = {}

    def table(self, text: str) -> _Table:
        """The runs of ``text``, kept for the last few texts read."""
        for kept in self._kept:
            if kept.text is text or kept.text == text:
                return kept
        made = _Table(text, [m.span() for m in self.runs.finditer(text)])
        self._kept = (made, *self._kept[: _KEPT_TEXTS - 1])
        return made

    def resolve(self, table: _Table, wanted: range) -> None:
        """Know, for each run of ``table`` numbered in ``wanted``, whether it holds a value. A
        short run is known again when another text has it: logs repeat their words."""
        segments = {i: table.segment(i) for i in wanted if i not in table.held}
        unknown = []
        for i, segment in segments.items():
            known = self._known.get((segment, table.starts[i] == 0))
            if known is None:
                unknown.append(i)
            else:
                table.held[i] = known
        if unknown:
            items: list[_Item] = [(segments[i], i, _STARTS) for i in unknown]
            # A run at the start of a text may be what is left of one that was cut there, in the
            # middle of a group: its first bytes are then those of the group's other characters,
            # read as if the ones before them were "A" (with 3 lost, the next group is the first
            # one that the 4 starts read whole).
            items += [
                ("A" * lost + segments[i], i, (0,))
                for i in unknown
                if table.starts[i] == 0
                for lost in (1, 2)
            ]
            hit = self._holding(items, _LAYERS)
            if len(self._known) >= _KNOWN_RUNS:
                self._known.clear()
            for i in unknown:
                table.held[i] = i in hit
                if len(segments[i]) <= _KNOWN_LENGTH:
                    self._known[(segments[i], table.starts[i] == 0)] = i in hit

    def _holding(self, items: list[_Item], layers: int) -> set[int]:
        """The numbers of the ``items`` (a run, the number it stands for, and the starts to read
        it from) whose decoding holds a value, or holds a run that does, to ``layers`` layers.
        The decodings of all the runs are searched at once: first from each run's first start,
        which is the encoder's in nearly every text, then, for the runs not found, from the
        others. A text of runs that all hold a value is read once, not four times."""
        look, look_run = self.look, self.look_run
        eligible = [
            item
            for item in items
            if look.search(item[0]) or (layers > 1 and look_run.search(item[0]))
        ]
        found: set[int] = set()
        for stage in (_STARTS[:1], _STARTS[1:]):
            found |= self._read(
                [
                    (segment, number, tuple(f for f in firsts if f in stage))
                    for segment, number, firsts in eligible
                    if number not in found and any(f in stage for f in firsts)
                ],
                layers,
            )
        return found

    def _read(self, items: list[_Item], layers: int) -> set[int]:
        """:meth:`_holding`, for the starts that ``items`` give, all at once."""
        read = [
            (_text(_decoded(segment, first)), number)
            for segment, number, firsts in items
            for first in firsts
        ]
        if not read:
            return set()
        found = self._found_in(read)
        if layers > 1:
            joined, starts = self._joined(read)
            nested: list[_Item] = [
                (match.group().rstrip("=").translate(_URL_ALPHABET), number, _STARTS)
                for match in self.runs.finditer(joined)
                if (number := read[bisect_right(starts, match.start()) - 1][1]) not in found
            ]
            if nested:
                found |= self._holding(nested, layers - 1)
        return found

    def _joined(self, read: list[tuple[str, int]]) -> tuple[str, list[int]]:
        """The texts of ``read`` joined, and where each starts."""
        starts = [0]
        starts.extend(accumulate(len(text) + 1 for text, _ in read[:-1]))
        return self.separator.join(text for text, _ in read), starts

    def _found_in(self, read: list[tuple[str, int]]) -> set[int]:
        """The numbers of the texts of ``read`` that hold a value."""
        joined, starts = self._joined(read)
        return {
            read[bisect_right(starts, start) - 1][1]
            for start, _ in self.search._plain(joined, note=False)
        }

    def edge(self, text: str, least: int, *, end: bool) -> int | None:
        """For a text cut out of sight at its start (or its ``end``): where the run that stands
        at that edge ends (starts), if what it decodes to begins (ends) with the last (first)
        ``least`` or more characters of a value, a form of one cut short."""
        if end:
            back = _EDGE_RUN_BACK.match(text[::-1])
            if back is None:
                return None
            start = len(text) - back.end()
            run = text[start:]
        else:
            front = _EDGE_RUN.match(text)
            if front is None:
                return None
            start, run = 0, front.group()
        segment = run.rstrip("=")
        segment = segment.translate(_URL_ALPHABET) if "-" in segment or "_" in segment else segment
        if end:
            for first in range(4):
                shown = _text(_decoded(segment, first))
                if self.search._tail(shown, least) < len(shown):
                    return start
            return None
        # The bytes of a group's other characters, where the ones before them are cut (as above).
        for lost in range(4):
            shown = _text(_decoded("A" * lost + segment, 0)[lost:])
            if self.search._head(shown, least):
                return len(run)
        return None


# Each set of held values' search in Base64, made once (None: it has none), and the same for the
# masker, which looks for a short value anywhere in a text, as it does in plain text (#365).
_DECODERS: weakref.WeakKeyDictionary[HeldSecrets, _Decoder | None] = weakref.WeakKeyDictionary()
_ANYWHERE: weakref.WeakKeyDictionary[HeldSecrets, _Decoder | None] = weakref.WeakKeyDictionary()


def _decoder(held: HeldSecrets, *, anywhere: bool = False) -> _Decoder | None:
    """``held``'s search in Base64; None where it has none: for the forms f2c9936 held (the bound,
    see :func:`~mcparr.safety.redact.bounded`), and for values none of which is a credential of
    :data:`MIN_VALUE` characters. With ``anywhere``, a short value is found inside a longer word
    of what is decoded, not only as a word of its own."""
    if held._as_before is held:
        return None
    kept = _ANYWHERE if anywhere else _DECODERS
    if held not in kept:
        values = sorted(
            {
                v
                for v in held.values
                if v not in held.user_names and len(strip_invisible(v)) >= MIN_VALUE
            }
        )
        # A search of their own, never ``held`` itself: the decoder is kept under ``held`` in a
        # weak dictionary, and a value that refers to its key keeps it alive for good.
        search = type(held)(values)
        if anywhere:
            search._anywhere = dict.fromkeys(search._anywhere, True)
        kept[held] = _Decoder(search, held.longest) if values else None
    return kept[held]


def encoded_in(
    text: str, held: HeldSecrets, start: int = 0, end: int | None = None, *, anywhere: bool = False
) -> list[tuple[int, int]]:
    """The runs of ``text[start:end]`` that hold a held value in Base64, each whole, even where
    it reaches past ``start`` or ``end``. With ``anywhere``, a value of 4 to 7 characters is
    found inside a longer word of what is decoded (the masker's rule), not only as a whole word
    (the redactor's)."""
    decoder = _decoder(held, anywhere=anywhere)
    if decoder is None:
        return []
    end = len(text) if end is None else end
    if end <= start:
        return []
    table = decoder.table(text)
    if not table.runs:
        return []
    if start <= 0 and end >= len(text):
        if table.found is None:
            decoder.resolve(table, range(len(table.runs)))
            table.found = [run for i, run in enumerate(table.runs) if table.held[i]]
        return table.found[:]
    first = bisect_right(table.ends, start)
    last = bisect_right(table.starts, end - 1)
    wanted = range(first, last)
    decoder.resolve(table, wanted)
    return [table.runs[i] for i in wanted if table.held[i]]


def held_in(
    text: str, held: HeldSecrets, start: int = 0, end: int | None = None, *, note: bool = True
) -> list[Found]:
    """Every held value in ``text[start:end]``, as written (:meth:`HeldSecrets._plain`'s search,
    which notes a watched value found, with ``note``) or in Base64, each with where it stands."""
    plain = [Found(s, e, False) for s, e in held._plain(text, start, end, note=note)]
    return plain + [Found(s, e, True) for s, e in encoded_in(text, held, start, end)]


def enabled(held: HeldSecrets) -> bool:
    """Whether ``held`` looks for any value in Base64."""
    return _decoder(held) is not None


def holds(text: str, held: HeldSecrets) -> bool:
    """Whether ``text`` holds a held value in Base64."""
    return bool(encoded_in(text, held))


def edge(text: str, held: HeldSecrets, least: int, *, end: bool = False) -> int | None:
    """Where the run at the start (or ``end``) of a text that someone cut stops (starts), if its
    decoding begins (ends) with ``least`` or more characters of the end (start) of a held value.
    Only the text's own layer is read."""
    decoder = _decoder(held)
    return None if decoder is None else decoder.edge(text, least, end=end)


def margin(held: HeldSecrets) -> int:
    """How far past a cut a text must be read to hold a whole held value in Base64, as well as
    as written: the longest form, once in Base64 at any offset, and encoded again."""
    decoder = _decoder(held)
    return held.longest if decoder is None else decoder.margin

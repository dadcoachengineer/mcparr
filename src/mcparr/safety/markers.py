"""Numbered markers (#333, step 4): ``[REDACTED-IP-1]`` in place of ``[REDACTED-IP]``.

A masked address, host name, email address or user name, in what a tool returns over HTTP, reads
with a number. The same value has the same number in every result of the process, so an assistant
can say that two services name one machine, and never learns the value. Nothing else is numbered:
a credential keeps ``[REDACTED]``, and so does every context with no numbering (stdio, the app log,
Activity, the log export).

Two stages, so that the numbers do not depend on which thread finished first:

1. As each text is masked (:func:`number`), a masked run that stands for one value of one kind is
   written as a sentinel, ``[REDACTED-IP~<8 hex>]``, or ``[REDACTED-IP^<8 hex>]`` where the marker
   it had is ``[REDACTED]``. The 8 hex are a keyed hash of the value
   under a key that lives and dies with the process, so a sentinel is the same for one value in
   every call of the process, and a tool that sorts its texts puts them in the same order every
   time. They mean nothing outside a call, which keeps what each stands for.
2. At the end of the call (:class:`Finisher`), the result's strings are read in a fixed order (the
   structured content, then the text) and each sentinel the call wrote is given its number, in the
   order its value first stands. A value's number comes from the process's :class:`Table`.

A text with a length limit is cut where it is cut without numbers, and a number is written only
where the text still fits: room is kept for the widest number the call can give
(:attr:`Call.width`), and a number wider than that, which another call may have taken meanwhile,
keeps the plain marker. The size limit of a whole result is measured on what the client gets, with
the numbers the table would give (:class:`Finisher` with ``dry``). If the numbering fails, the call
answers as it does without numbers (:mod:`mcparr.safety.marker_guard`).

At most :data:`CALL_CAP` distinct values of a kind are numbered in one call; the rest keep
the marker they had, and the text of the result says so (:data:`CAP_NOTE`). Text from outside
that is written like a marker is made to read as text (:data:`LOOKALIKE`).

A number holds for as long as the process runs and its value stays in the table. The table keeps
at most :data:`TABLE_CAP` values of a kind and drops the one seen longest ago, so someone who can
put many distinct addresses into results (text from outside, 16 new ones a call) can push an older
value out; it then gets a new number when it comes back, never an old one.

A number is never given to a second value by the one server that uses the data folder, also
after a restart: the server stores the highest number of each kind (a count, never a value, a tag
or a key, see :meth:`mcparr.db.Database.marker_highs`) in the transaction that records the call,
so a client has no number the database does not hold, and a new table goes on from there. After
a restart a number from before it stands for nothing the table knows. Where the database cannot
be written or read, the numbers go on in memory and may begin again after the next start
(:attr:`Table.kept`).
"""

from __future__ import annotations

import bisect
import contextlib
import contextvars
import hashlib
import hmac
import html
import ipaddress
import re
import secrets
import threading
import time
import unicodedata
from collections import OrderedDict
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, Final
from urllib.parse import unquote

from mcparr.safety.fence import one_line, strip_invisible, strip_invisible_map
from mcparr.safety.masker import _MARKER, Category, Declared, Span, _lay, held_masker
from mcparr.safety.redact import (
    REDACTED,
    REDACTED_EMAIL,
    REDACTED_HOST,
    REDACTED_IP,
    HeldSecrets,
    current_held,
)

# The kinds of value that are numbered, and the marker each has when it is not (today's).
KINDS: Final = ("IP", "EMAIL", "HOST", "USER", "TRACKER", "NAME", "DEVICE")
# The most distinct values of one kind that are numbered in one call, results and errors together.
CALL_CAP: Final = 16
# The most values of one kind the table keeps. All six kinds full (24,576 entries) took 12.7 MB
# in a test of 192.0.2.x-style values with one service each.
TABLE_CAP: Final = 4096
# The line a result's text gets where a value past the cap has no number.
CAP_NOTE: Final = (
    f"Note: more than {CALL_CAP} distinct values of one kind were masked in this result. "
    "Those after the first 16 have no number and read [REDACTED-IP], [REDACTED-EMAIL] or "
    "[REDACTED]."
)
# The largest number given: nine digits, which is as many as the Lookup page reads. A kind whose
# counter is there gives no more numbers, and its markers read as they do without. Even with 16 new
# values of the kind in every call, that is more than 62 million calls.
MAX_NUMBER: Final = 999_999_999
# A value longer than this is not numbered (the longest email address is 254 characters).
MAX_KEY: Final = 320
# A tool name kept with a number.
MAX_TOOL: Final = 80

_NUMBER: Final = "[1-9][0-9]*"
_KINDS: Final = "|".join(KINDS)
# The one pattern that says what a marker with a number looks like.
MARKER: Final = re.compile(rf"\[REDACTED-({_KINDS})-({_NUMBER})\]")
# A marker as the first stage writes it: it never leaves a call. After the kind, ``~`` where the
# marker the text has without numbers names the kind (``[REDACTED-IP]``), ``^`` where it is
# ``[REDACTED]``, so that a sentinel can be written as that marker with nothing else (see
# :mod:`mcparr.safety.marker_guard`).
SENTINEL: Final = re.compile(rf"\[REDACTED-({_KINDS})([~^])([0-9a-f]{{8}})\]")
# Text that is written like either, in any letter case and any digits: outside text is made to
# read as text where it is (see :meth:`Finisher.rewrite`).
LOOKALIKE: Final = re.compile(rf"\[REDACTED-(?:{_KINDS})(?:-\d+|[~^][0-9A-Fa-f]+)\]", re.IGNORECASE)


# --- normalizing: what is "the same" value ----------------------------------------------------


def _fold(raw: str) -> str:
    """Text as a person reads it, in one case: NFKC, then lower case. Lower case and not
    case-folded, so that ``ß`` and ``ss`` stay two values."""
    return unicodedata.normalize("NFKC", strip_invisible(raw)).lower()


def normalize_ip(raw: str) -> str | None:
    """The key every spelling of one address shares, or None where ``raw`` is not read as one.

    The same: an IPv4 address with or without zeros before a part that reads the same in decimal
    and octal (``192.000.002.001``); an IPv6 address in any case, compressed or not, bracketed or
    not; an IPv4-mapped IPv6 address and its IPv4 address. The port is not part of the run.
    Not the same: an IPv4 part with a zero before it whose decimal and octal values differ
    (``010`` is 10 to Python and 8 to a C library), which keeps its written form; an IPv6 address
    with another zone, or with none; digits that are not ASCII; two addresses of the same host
    (v4 and v6) or a host name and its address."""
    if len(raw) > MAX_KEY:  # no address is this long, and a part of one is not read as a number
        return None
    text = raw.strip()
    if text.startswith("["):
        text = text[1:]
    if text.endswith("]"):
        text = text[:-1]
    address, _, zone = text.partition("%")
    if zone.startswith("25") and len(zone) > 2:  # a URL writes the % of a zone as %25
        zone = zone[2:]
    if ":" not in address:
        return None if zone else _ipv4_key(address)
    try:
        parsed = ipaddress.IPv6Address(address)
    except ValueError:
        return None
    if parsed.ipv4_mapped is not None:
        return str(parsed.ipv4_mapped)
    return parsed.compressed + (f"%{zone}" if zone else "")


_OCTET: Final = r"(?:25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])"
# An IPv4 address written as it is usually written: its own key.
_PLAIN_V4: Final = re.compile(rf"{_OCTET}(?:\.{_OCTET}){{3}}")


def _ipv4_key(address: str) -> str | None:
    if _PLAIN_V4.fullmatch(address):
        return address
    parts = address.split(".")
    if len(parts) != 4 or not all(p.isascii() and p.isdigit() for p in parts):
        return None
    # A part is read as a number only once its zeros are off and what is left has three digits at
    # most: ``int`` of 5,000 digits is an error, and such a part is over 255 anyway.
    bare = [p.lstrip("0") for p in parts]
    if any(len(b) > 3 or int(b or "0") > 255 for b in bare):
        return None
    if any(
        len(p) > 1 and p[0] == "0" and int(b or "0") >= 8 for p, b in zip(parts, bare, strict=True)
    ):
        return "lz:" + address
    return ".".join(str(int(b or "0")) for b in bare)


# What is stored for a number is exactly one value of its kind, never a login or a longer text a
# marker stands for (the last step puts the password before an address in one marker, #379).
_HOST_NAME: Final = re.compile(r"[^\W_](?:[\w.\-]*[^\W_])?")
_LOCAL_PART: Final = re.compile(r"[A-Za-z0-9._+\-]+")
_V6_LITERAL: Final = re.compile(r"\[[0-9A-Fa-f:.]+\]")


def normalize_host(raw: str) -> str | None:
    """A host name: NFKC, lower case, without one closing dot. ``www.example`` and ``example``
    are two values. Only a plain name: letters, digits, dots, dashes and underscores inside it."""
    key = _fold(raw)
    key = key[:-1] if key.endswith(".") else key
    if not key or len(key) > MAX_KEY or _HOST_NAME.fullmatch(key) is None:
        return None
    return key


def normalize_email(raw: str) -> str | None:
    """An email address: NFKC and lower case all through, ``%40`` read as ``@``. Plus tags and
    dots in the local part are the account's, and are left as written. Only a plain address: a
    local part of letters, digits and ``._+-``, one ``@``, and a host name, an IPv4 address or an
    IPv6 address in brackets. A login (anything with a ``:``, ``!``, a space or a marker in it)
    is not one."""
    key = _fold(raw.replace("%40", "@"))
    local, at, host = key.partition("@")
    if not at or len(key) > MAX_KEY or _LOCAL_PART.fullmatch(local) is None:
        return None
    if host.startswith("["):
        return key if _V6_LITERAL.fullmatch(host) and normalize_ip(host) else None
    return key if normalize_host(host) is not None else None


def normalize_user(raw: str) -> str | None:
    """A user name: NFKC and lower case, which is how the masker finds a held one (as written,
    all upper case or all lower case)."""
    key = _fold(raw)
    return key if key and len(key) <= MAX_KEY and "[redacted" not in key else None


def _decoded(raw: str) -> str:
    """A value the masker found as written, or as a percent-encoded or HTML-escaped form of it."""
    text = raw
    try:
        if "%" in text:
            text = unquote(text, errors="strict")
        if "&" in text:
            # A character reference of more than 4,300 digits is an error (``int`` of it): the
            # text is then not read as escaped.
            text = html.unescape(text)
    except ValueError:  # UnicodeDecodeError is one
        return raw
    return text


def normalize_name(raw: str) -> str | None:
    """A tracker's name or host, or a person's display name: NFKC and lower case, as one value.
    Not a run that holds a marker, a line break or another control character."""
    key = _fold(raw)
    if not key or len(key) > MAX_KEY or "[redacted" in key:
        return None
    return None if any(unicodedata.category(c).startswith("C") for c in key) else key


def written_form(kind: str, key: str, run: str) -> str:
    """The value as it was written in ``run``, decoded and cleaned, for the page to show: ``key``
    itself where the written form is not one plain value of the same key (an address is always
    in its short standard form). Never a form with markup, a control character or a marker."""
    if kind == "IP":
        return key
    text = strip_invisible(_decoded(run)).strip()
    if kind == "HOST" and text.endswith("."):
        text = text[:-1]
    if (
        not text
        or len(text) > MAX_KEY
        or any(c in "<>&" or unicodedata.category(c).startswith("C") for c in text)
        or normalize(kind, text) != key
    ):
        return key
    return text


def normalize(kind: str, raw: str) -> str | None:
    if kind in ("TRACKER", "NAME", "DEVICE"):
        return normalize_name(raw)
    if kind == "IP":
        return normalize_ip(raw)
    if kind == "EMAIL":
        return normalize_email(raw)
    if kind == "HOST":
        return normalize_host(raw)
    return normalize_user(raw)


# --- the table: what each number stands for, in memory ---------------------------------------


@dataclass(slots=True, repr=False)
class Entry:
    """What a number stands for. The value is kept for the lookup page (4h) and shows in no
    ``repr`` or log line."""

    number: int
    value: str
    services: set[str] = field(default_factory=set)
    seen: float = 0.0
    # When and by which tool the number was first given, and last seen (the lookup page shows
    # both, so a person can tell a number of this run from one of an older chat).
    given: float = 0.0
    given_by: str = ""
    seen_by: str = ""
    # The value as it was first written, decoded and cleaned (never markup): what the page shows.
    # ``value`` is the normalized form that finds and compares.
    written: str = ""

    def __repr__(self) -> str:
        return f"Entry(number={self.number})"


class Counters:
    """The highest number given of each kind, one object for the whole process: every
    :class:`Table` of it takes its numbers here, the one a reload builds as well as the one a slow
    call began on, so no two tables give one number to two values (#420). Thread safe."""

    def __init__(self, first: Mapping[str, int] | None = None) -> None:
        self._lock = threading.Lock()
        self._values = {k: max(0, min(MAX_NUMBER, (first or {}).get(k, 0))) for k in KINDS}

    def take(self, kind: str) -> int:
        """The next number of ``kind``."""
        with self._lock:
            self._values[kind] += 1
            return self._values[kind]

    def value(self, kind: str) -> int:
        with self._lock:
            return self._values[kind]

    def raise_to(self, kind: str, number: int) -> None:
        """Go on from ``number`` if it is higher: another process stored a higher count."""
        with self._lock:
            self._values[kind] = max(self._values[kind], min(MAX_NUMBER, number))

    def all(self) -> dict[str, int]:
        with self._lock:
            return dict(self._values)


class Table:
    """The numbers of one process: ``(kind, normalized value) -> number``, in memory only.

    A kind's counter only goes up, so a number is never given to a second value by the server
    that uses the data folder, also after the table was full. Past ``cap`` entries of a kind the
    one seen longest ago leaves; its value gets a new number if it comes back. The values are
    lost at a restart and no value is stored. A table made with ``first`` goes on from those
    counters, which are the highest numbers given before it (the server keeps them, see
    :meth:`mcparr.db.Database.marker_highs`): every number up to ``base`` is from before this
    table and stands for nothing it knows.
    """

    def __init__(
        self,
        cap: int = TABLE_CAP,
        clock: Callable[[], float] = time.time,
        started: float | None = None,
        first: Mapping[str, int] | None = None,
        counters: Counters | None = None,
    ) -> None:
        self._cap = cap
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: dict[str, OrderedDict[str, Entry]] = {k: OrderedDict() for k in KINDS}
        self._counters = counters if counters is not None else Counters(first)
        # Every number up to this, at the time the table began, is from before it.
        self.base = self._counters.all()
        # Whether the counters are kept where a restart finds them: False once they could not be
        # read or written, when the numbers may begin again after the next start.
        self.kept = True
        self.evicted = 0
        # When this table, which is this process's numbers, began: every number is from after it.
        self.started = time.time() if started is None else started
        # Keys the sentinels of this process; never stored or shown.
        self._tag_key = secrets.token_bytes(32)

    def tag(self, kind: str, key: str, plain: str) -> str:
        """The 8 hex of a value's sentinel: the same for the value in every call of the process,
        and for no one who lacks the key a way back to the value."""
        # surrogatepass: a value from a service may hold a lone surrogate, which has no UTF-8 form.
        data = f"{kind}\0{plain}\0{key}".encode("utf-8", "surrogatepass")
        digest = hmac.new(self._tag_key, data, hashlib.sha256)
        return digest.hexdigest()[:8]

    def number(
        self,
        kind: str,
        key: str,
        services: Iterable[str] = (),
        tool: str = "",
        written: str = "",
    ) -> int:
        tool = tool[:MAX_TOOL]
        now = self._clock()
        with self._lock:
            entries = self._entries[kind]
            entry = entries.get(key)
            if entry is None:
                entry = entries[key] = Entry(self._counters.take(kind), key)
                entry.given = now
                entry.given_by = tool
                entry.written = written or key
                if len(entries) > self._cap:
                    entries.popitem(last=False)
                    self.evicted += 1
            else:
                entries.move_to_end(key)
            entry.services.update(services)
            entry.seen = now
            entry.seen_by = tool
            return entry.number

    def peek(self, kind: str, key: str) -> int | None:
        """The number ``key`` has now, or None where it has none, changing nothing."""
        with self._lock:
            entry = self._entries[kind].get(key)
            return entry.number if entry is not None else None

    def counter(self, kind: str) -> int:
        """How many numbers of ``kind`` have been given: the next one is this plus one."""
        with self._lock:
            return self._counters.value(kind)

    def forget(self, kind: str, number: int) -> bool:
        """Drop the entry for ``number``: its value is a credential now."""
        with self._lock:
            entries: OrderedDict[str, Entry] = self._entries.get(kind, OrderedDict())
            for key, entry in entries.items():
                if entry.number == number:
                    del entries[key]
                    return True
        return False

    def find(self, kind: str, number: int) -> Entry | None:
        """A copy of the entry for ``number``, for the lookup page (it is not the table's own, so
        what the page reads cannot change it)."""
        with self._lock:
            for entry in self._entries.get(kind, {}).values():
                if entry.number == number:
                    return Entry(
                        entry.number,
                        entry.value,
                        set(entry.services),
                        entry.seen,
                        entry.given,
                        entry.given_by,
                        entry.seen_by,
                        entry.written,
                    )
        return None

    def lookup(self, kind: str, number: int) -> tuple[str, frozenset[str], float] | None:
        """The value, the services whose results held it and when it was last seen, for the
        lookup page; None for a number that is unknown, old or never given."""
        with self._lock:
            for entry in self._entries.get(kind, {}).values():
                if entry.number == number:
                    return entry.value, frozenset(entry.services), entry.seen
        return None

    def drop_equal(self, values: Iterable[str]) -> int:
        """Forget every entry that one of ``values`` (the credentials MCParr holds) now equals,
        in the spelling the table keeps. Called at each reload and each Test."""
        dropped = 0
        with self._lock:
            for value in values:
                for kind in KINDS:
                    key = normalize(kind, _decoded(value))
                    if key is not None and self._entries[kind].pop(key, None) is not None:
                        dropped += 1
        return dropped

    def sizes(self) -> dict[str, int]:
        with self._lock:
            return {kind: len(entries) for kind, entries in self._entries.items()}

    def __repr__(self) -> str:
        return f"Table({self.sizes()})"


# --- one call ---------------------------------------------------------------------------------


class Call:
    """The numbering of one tool call: what each sentinel it wrote stands for. It lasts as long
    as the call; the numbers are the :class:`Table`'s. A sentinel in a result that the call did
    not write is text from outside, and is made to read as text."""

    def __init__(self, table: Table, tool: str = "") -> None:
        self.table = table
        self.tool = tool
        self._lock = threading.Lock()
        self._by_value: dict[tuple[str, str, str], str] = {}
        self._by_token: dict[str, tuple[str, str, str]] = {}
        self._services: dict[tuple[str, str], set[str]] = {}
        self._written: dict[tuple[str, str], str] = {}
        # Set where the last check cleaned a result and left sentinels in it (#407): how much of a
        # text the held values cover, outside MCParr's own constants. The numbered result is
        # looked at again with it (``service._shows_more``).
        self.guard: Callable[[str], tuple[int, ...]] | None = None
        # The widest number, in digits, that a value of each kind can have at the end of this
        # call: the counter, and at most CALL_CAP new values. Room is kept for that many digits
        # in a text with a limit, and a number wider than that (another call took numbers while
        # this one ran) is not written.
        self.width = {kind: len(str(table.counter(kind) + CALL_CAP)) for kind in KINDS}

    @property
    def wrote(self) -> bool:
        return bool(self._by_token)

    def token(self, kind: str, key: str, plain: str, service: str, written: str = "") -> str:
        found = self._by_value.get((kind, key, plain))
        if found is not None and service in self._services.get((kind, key), ()):
            return found  # the usual case: seen before, with this service
        with self._lock:
            found = self._by_value.get((kind, key, plain))
            if found is None:
                found = self.table.tag(kind, key, plain)
                while found in self._by_token:  # two values with one tag: a tag of its own
                    found = secrets.token_hex(4)
                self._by_value[(kind, key, plain)] = found
                self._by_token[found] = (kind, key, plain)
            self._written.setdefault((kind, key), written or key)
            if service:
                self._services.setdefault((kind, key), set()).add(service)
            else:
                self._services.setdefault((kind, key), set())
            return found

    def value_of(self, token: str) -> tuple[str, str, str] | None:
        return self._by_token.get(token)

    def written(self, kind: str, key: str) -> str:
        with self._lock:
            return self._written.get((kind, key), key)

    def services(self, kind: str, key: str) -> frozenset[str]:
        with self._lock:
            return frozenset(self._services.get((kind, key), ()))


_CALL: contextvars.ContextVar[Call | None] = contextvars.ContextVar(
    "mcparr_numbering", default=None
)


@contextlib.contextmanager
def numbering(table: Table, tool: str = "") -> Iterator[Call]:
    """Within this block, what is masked is numbered from ``table``; the caller then gives
    the result to a :class:`Finisher`. ``tool`` is the tool the call is for, kept with each
    number the call gives."""
    call = Call(table, tool)
    token = _CALL.set(call)
    try:
        yield call
    finally:
        _CALL.reset(token)


def active() -> Call | None:
    return _CALL.get()


# --- stage 1: in a text, as it is masked ----------------------------------------------------


def _known(
    declared: Declared | None, held: HeldSecrets | None
) -> Mapping[str, frozenset[tuple[str, str]]]:
    """The declared and held values of the kinds that are numbered, as the normalized
    ``(kind, key)`` each would give, by category: what a run the masker marked with its own
    marker may stand for."""
    found: dict[str, set[tuple[str, str]]] = {
        "USER": set(),
        "EMAIL": set(),
        "ADDRESS": set(),
        "TRACKER": set(),
        "NAME": set(),
        "DEVICE": set(),
    }
    for lit in declared.literals if declared is not None else ():
        if lit.category is Category.USER_NAME and (key := normalize_user(lit.value)):
            found["USER"].add(("USER", key))
        elif lit.category is Category.TRACKER_NAME and (key := normalize_name(lit.value)):
            found["TRACKER"].add(("TRACKER", key))
        elif lit.category is Category.DISPLAY_NAME and (key := normalize_name(lit.value)):
            found["NAME"].add(("NAME", key))
        elif lit.category is Category.DEVICE_NAME and (key := normalize_name(lit.value)):
            found["DEVICE"].add(("DEVICE", key))
        elif lit.category is Category.EMAIL and (key := normalize_email(lit.value)):
            found["EMAIL"].add(("EMAIL", key))
        elif lit.category is Category.ADDRESS:
            if key := normalize_ip(lit.value):
                found["ADDRESS"].add(("IP", key))
            elif key := normalize_host(lit.value):
                found["ADDRESS"].add(("HOST", key))
    for value in held.user_names if held is not None else ():
        if key := normalize_user(value):
            found["USER"].add(("USER", key))
    return {name: frozenset(keys) for name, keys in found.items()}


_POOL: Final = {
    Category.USER_NAME: "USER",
    Category.EMAIL: "EMAIL",
    Category.ADDRESS: "ADDRESS",
    Category.TRACKER_NAME: "TRACKER",
    Category.DISPLAY_NAME: "NAME",
    Category.DEVICE_NAME: "DEVICE",
}


class _Spans:
    """The spans of one line, found once, and which of them touch a run: a text of 1 MB holds
    thousands of runs, and each looking through every span cost 1.6 s of 2.1 s (#333)."""

    def __init__(self, spans: Iterable[Span]) -> None:
        self._spans = sorted(spans)
        self._starts = [span.start for span in self._spans]
        # How far the spans up to each one reach: a span that ends before a run starts is skipped.
        reach = 0
        self._reach: list[int] = []
        for span in self._spans:
            reach = max(reach, span.end)
            self._reach.append(reach)

    def touching(self, start: int, end: int) -> list[Span]:
        """The spans that overlap ``start:end``, in order."""
        low = bisect.bisect_right(self._reach, start)
        high = bisect.bisect_left(self._starts, end)
        return [span for span in self._spans[low:high] if span.end > start]


def _own_marker_run(
    run: str,
    start: int,
    end: int,
    spans: _Spans,
    known: Mapping[str, frozenset[tuple[str, str]]],
) -> tuple[str, str] | None:
    """``(kind, key)`` of a run the masker marked with its own marker, which stands for a
    credential, a user name, a declared address or an email: only where every span there is one
    category that is numbered, and the spans are exactly the run, is it that kind. A credential
    beside a user name, or under it, keeps the marker of a credential."""
    inside = spans.touching(start, end)
    categories = {s.category for s in inside}
    if len(categories) != 1 or not categories <= _POOL.keys():
        return None
    reached = start
    for span in inside:
        if span.start > reached:
            return None
        reached = max(reached, span.end)
    if reached < end:
        return None
    (category,) = categories
    text = _decoded(run)
    if category is Category.USER_NAME:
        candidates = [("USER", normalize_user(text))]
    elif category is Category.TRACKER_NAME:
        candidates = [("TRACKER", normalize_name(text))]
    elif category is Category.DISPLAY_NAME:
        candidates = [("NAME", normalize_name(text))]
    elif category is Category.DEVICE_NAME:
        candidates = [("DEVICE", normalize_name(text))]
    elif category is Category.EMAIL:
        candidates = [("EMAIL", normalize_email(text))]
    else:
        candidates = [("IP", normalize_ip(text)), ("HOST", normalize_host(text))]
    for kind, key in candidates:
        if key is not None and (kind, key) in known[_POOL[category]]:
            return kind, key
    return None


# What may stand right before and after the host of a link a kind hid as a host name (autobrr
# writes ``[REDACTED-HOST]`` for what looks like one): the scheme and its two slashes, and the end
# of the host.
_LINK_START: Final = re.compile(r"(?i)\bhttps?://\Z")
_LINK_END: Final = frozenset("/:?#)]}>\"',;")


def _link_host(line: str, start: int, end: int) -> str | None:
    """The key of the host of a link, where ``line[start:end]``, which a kind marked as a host
    name, is exactly that: right after ``http://`` or ``https://`` and before the end of the
    authority, with no user information. A run elsewhere (a file name, a part of a release's
    name, a host in a sentence) is not known to be one host, and keeps its plain marker."""
    if _LINK_START.search(line, max(0, start - 8), start) is None:
        return None
    if end < len(line) and line[end] not in _LINK_END and not line[end].isspace():
        return None
    return normalize_host(line[start:end])


_NAME_CHARS: Final = frozenset("._-@")


def _same_host(line: str, start: int, end: int, hosts: set[str]) -> str | None:
    """The key of ``line[start:end]``, a run a kind marked as a host name, where it is one of
    ``hosts`` (the hosts of this text's links) written the same, and stands apart: no letter,
    digit, ``.``, ``-``, ``_`` or ``@`` right before or after it."""
    if start > 0 and (line[start - 1].isalnum() or line[start - 1] in _NAME_CHARS):
        return None
    if end < len(line) and (line[end].isalnum() or line[end] in _NAME_CHARS):
        return None
    key = normalize_host(line[start:end])
    return key if key in hosts else None


def mark_runs(
    value: str, masked: str, declared: Declared | None, service: str, *, lines: bool = False
) -> str:
    """``masked``, a masker's output for ``value``, with each run that stands for one value of a
    numbered kind written as a sentinel. Everything else, a run that is more than one value, one
    that is laid over the text in more than one way, a credential, is left as it is. With no
    numbering in play, ``masked`` itself. With ``lines``, ``value`` keeps its line breaks, as an
    error's text does."""
    return mark_runs_within(value, masked, declared, service, lines=lines)[0]


def _extra(plain: str, kind: str, width: int) -> int:
    """The most characters a number adds to the marker ``plain``: the widest number the call can
    give a value of ``kind`` (``width`` digits, see :attr:`Call.width`)."""
    return len(f"[REDACTED-{kind}-{'9' * width}]") - len(plain)


def mark_runs_within(
    value: str,
    masked: str,
    declared: Declared | None,
    service: str,
    *,
    at: int | None = None,
    limit: int | None = None,
    lines: bool = False,
) -> tuple[str, int]:
    """:func:`mark_runs`, for a text of which only the first ``at`` characters of ``masked`` are
    shown, within ``limit`` characters, and where ``at`` is in the result. The cut was made on the
    text with no number and no sentinel, and stays where it is: a run past it is not numbered
    (it is not shown), and a run is numbered only while the text, with the longest number of each
    run before it, still fits ``limit``; the others keep the plain marker."""
    end_at = len(masked) if at is None else at
    call = _CALL.get()
    if call is None or "[REDACTED" not in masked:
        return masked, end_at
    line = value if lines else one_line(value)
    wide = _lay(line, masked)
    sure = _lay(line, masked, certain=True)
    if wide is None or sure is None:
        return masked, end_at
    marks = list(_MARKER.finditer(masked))
    held = current_held()
    spans: _Spans | None = None
    known: Mapping[str, frozenset[tuple[str, str]]] | None = None
    sure_runs = set(sure)
    narrowest = {run[0]: run for run in sure}
    # The hosts of the links of this text: a bare host that is the same name has their number.
    link_hosts = {
        key
        for start, run in narrowest.items()
        if run[2] == (REDACTED_HOST,) and (key := _link_host(line, start, run[1])) is not None
    }
    planned: list[tuple[str, str | None]] = []
    room = None if limit is None else limit - end_at
    position = 0
    for run in wide:
        start, end, found = run
        kind_key: tuple[str, str] | None = None
        if len(found) == 1 and found[0] == REDACTED_HOST:
            # The narrowest layout is the host itself where text a kind hid after it (a link's
            # path) leaves the wide one ambiguous, so the run is read from where it surely ends.
            if (narrow := narrowest.get(start)) is not None and narrow[2] == found:
                key = _link_host(line, start, narrow[1]) or _same_host(
                    line, start, narrow[1], link_hosts
                )
                kind_key = ("HOST", key) if key is not None else None
        elif len(found) == 1 and run in sure_runs:
            if found[0] == REDACTED_IP:
                key = normalize_ip(line[start:end])
                kind_key = ("IP", key) if key is not None else None
            elif found[0] == REDACTED_EMAIL:
                key = normalize_email(line[start:end])
                kind_key = ("EMAIL", key) if key is not None else None
            elif found[0] == REDACTED:
                # A call whose kind declares nothing holds values all the same: a held user name
                # is numbered there as it is where a kind declares (#514).
                if spans is None or known is None:
                    masker = (
                        held_masker(held)
                        if declared is None
                        else declared.masker(frozenset(), held)
                    )
                    spans = _Spans(masker.spans(line))
                    known = _known(declared, held)
                kind_key = _own_marker_run(line[start:end], start, end, spans, known)
        if kind_key is not None and room is not None:
            shown = position < len(marks) and marks[position].start() < end_at
            extra = _extra(found[0], kind_key[0], call.width[kind_key[0]])
            if not shown or extra > room:
                kind_key = None
            else:
                room -= extra
        if kind_key is None:
            planned.extend((mark, None) for mark in found)
        else:
            kind, key = kind_key
            written = written_form(kind, key, line[start:end])
            token = call.token(kind, key, found[0], service, written)
            joint = "~" if found[0] == f"[REDACTED-{kind}]" else "^"
            planned.append((found[0], f"[REDACTED-{kind}{joint}{token}]"))
        position += len(found)
    if len(planned) != len(marks) or any(
        m.group(0) != p for m, (p, _) in zip(marks, planned, strict=True)
    ):
        return masked, end_at
    out: list[str] = []
    done = 0
    moved = end_at
    for match, (_, replacement) in zip(marks, planned, strict=True):
        out += (masked[done : match.start()], replacement or match.group(0))
        done = match.end()
        if replacement and match.start() < end_at:
            moved += len(replacement) - len(match.group(0))
    out.append(masked[done:])
    return "".join(out), moved


# --- stage 2: at the end of the call -----------------------------------------------------------


def _read_as_text(text: str, genuine: Callable[[str], str | None]) -> str:
    """``text`` with each run written like a marker made to read as text, except a sentinel whose
    token ``genuine`` gives a marker for, which is written as it. Looked for in ``text`` as a
    fence shows it, with the characters a fence removes taken out, so that an invisible
    character does not keep a run from being found."""
    mapped = strip_invisible_map(text)
    view = mapped[0] if mapped is not None else text
    found = list(LOOKALIKE.finditer(view))
    if not found:
        return text
    kept = mapped[1] if mapped is not None else None
    out: list[str] = []
    done = 0
    for match in found:
        start = kept[match.start()] if kept is not None else match.start()
        end = (kept[match.end() - 1] if kept is not None else match.end() - 1) + 1
        sentinel = SENTINEL.fullmatch(match.group(0))
        replacement = None
        if sentinel is not None and end - start == len(match.group(0)):
            replacement = genuine(sentinel.group(3))
        if replacement is None:
            replacement = "(" + text[start + 1 : end - 1] + ")"
        out += (text[done:start], replacement)
        done = end
    out.append(text[done:])
    return "".join(out)


def read_as_text(text: str) -> str:
    """``text`` with each run written like a marker made to read as text: for a result over HTTP
    that has no numbers (they are off, or failed), where a client that saw numbers would read
    such a run as ours."""
    return _read_as_text(text, lambda _: None)


class Finisher:
    """Gives each sentinel of one call its number, in the order the strings are given to it, and
    makes outside text that is written like a marker read as text.

    Give it the result's strings in a fixed order, the structured content first. The result is
    the same however the call's texts were masked: the order is the result's own."""

    def __init__(self, call: Call, *, cap: int = CALL_CAP, dry: bool = False) -> None:
        self._call = call
        self._cap = cap
        # A dry finisher gives the numbers the table would give now, and changes nothing: it is
        # for the size of a result as the client will get it.
        self._dry = dry
        self._fresh = dict.fromkeys(KINDS, 0)
        self._given: dict[tuple[str, str], int | None] = {}
        self._count = dict.fromkeys(KINDS, 0)
        # Whether a value past the cap kept its plain marker: the result then says so.
        self.capped = False

    def _marker(self, token: str) -> str | None:
        found = self._call.value_of(token)
        if found is None:
            return None
        kind, key, plain = found
        if (kind, key) not in self._given:
            if self._call.table.counter(kind) >= MAX_NUMBER and not self._dry:
                self._given[(kind, key)] = None
            elif self._count[kind] >= self._cap:
                self._given[(kind, key)] = None
                self.capped = True
            else:
                self._count[kind] += 1
                self._given[(kind, key)] = self._number(kind, key)
        number = self._given[(kind, key)]
        # Room was kept for ``width`` digits in a text with a limit: a wider number is not written.
        if number is None or number > MAX_NUMBER or len(str(number)) > self._call.width[kind]:
            return plain
        return f"[REDACTED-{kind}-{number}]"

    def _number(self, kind: str, key: str) -> int:
        table = self._call.table
        if not self._dry:
            return table.number(
                kind,
                key,
                self._call.services(kind, key),
                self._call.tool,
                self._call.written(kind, key),
            )
        found = table.peek(kind, key)
        if found is not None:
            return found
        self._fresh[kind] += 1
        return table.counter(kind) + self._fresh[kind]

    def rewrite(self, text: str) -> str:
        """``text`` with each sentinel the call wrote as its number, and each other run that is
        written like a marker (any letter case, any invisible character in it, any digits)
        made to read as text: its brackets become parentheses."""
        return _read_as_text(text, self._marker)

    def tree(self, value: Any) -> Any:
        """``value``, JSON as a tool gives it, with every string and key given to
        :meth:`rewrite`, in order."""
        if isinstance(value, str):
            return self.rewrite(value)
        if isinstance(value, list):
            return [self.tree(item) for item in value]
        if isinstance(value, dict):
            return {self.rewrite(k): self.tree(v) for k, v in value.items()}
        return value


def demote(call: Call, text: str) -> str:
    """``text`` with each sentinel the call wrote as the marker it had: where a numbered result
    cannot be used (a failure, a result cleaned of a held value)."""

    def plain(match: re.Match[str]) -> str:
        found = call.value_of(match.group(3))
        return found[2] if found is not None else REDACTED

    return SENTINEL.sub(plain, text)


def demote_tree(call: Call, value: Any) -> Any:
    if isinstance(value, str):
        return demote(call, value) if ("~" in value or "^" in value) else value
    if isinstance(value, list):
        return [demote_tree(call, item) for item in value]
    if isinstance(value, dict):
        return {demote_tree(call, k): demote_tree(call, v) for k, v in value.items()}
    return value


def credentials_of(held: HeldSecrets) -> Collection[str]:
    """The values ``held`` holds as a credential, not only as a user name."""
    return [value for value in held.values if value not in held.user_names]

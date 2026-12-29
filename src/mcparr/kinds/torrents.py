"""What the torrent clients (qBittorrent, Transmission, Deluge) share: the output models of their
torrents and categories, and the masking of what a torrent list holds.

A client with no value for a field returns null for it. A client's kind subclasses
:class:`Torrents` and :class:`Categories` to name itself (``kind``) and to describe its answer, and
gives :func:`project` how to find the tracker URLs of one of its torrents (``urls``), how to build
one :class:`Torrent` from its own fields (``build``) and which of its texts to check for length
(``texts``). :func:`field` and :func:`tracker_host` make the three values that are masked: a name,
a category and a tracker's host.

Text in a torrent list goes through the shared masker (:mod:`mcparr.safety.masker`, #333). For
each call that lists torrents, every tracker URL that the client's ``urls`` gives for a torrent (for
qBittorrent its ``tracker`` and every ``tr=`` of its ``magnet_uri``, percent-encoded once inside
the link, so decoded first), the torrent read past the limit too, is read by
:func:`mcparr.safety.urls.url_literals` with its passkeys: the password of a URL, the value
of a parameter named as a credential's, and every path segment and parameter value of 16 or more
characters, or of 8 or more with a letter and a digit. The user name of a URL (3 characters or
more) is declared as a ``user_name``, which the operator's setting can show. Each is masked, in
any encoding the owner pinned on #333, in every torrent's name and category. A tracker's host is a
tracker name, not a hostname: it is shown, masked only as any text is. A kind whose category tool
reads the torrents too masks each name with the values of that list (:func:`mask_categories`); the
others mask them with nothing declared (:func:`category_names`).

The declaring and the masking run in a worker thread of the kind's own limiter (``POOL``), so a
large answer does not hold up the server's other requests (#352), and stop at the next URL or name
when the call is cancelled. One call declares at most :data:`MAX_DECLARED` values, of
:data:`MAX_CHARS` characters in all, :data:`MAX_VALUE` in one, of which at most
:data:`MAX_ORDINARY` are punctuation and :data:`MAX_DEAR` are others that are not plain; it reads
URLs of at most :data:`mcparr.safety.urls.MAX_URL` and at most :data:`MAX_SCAN` in cost
(:class:`mcparr.safety.urls.Budget`); a name or category is at most :data:`MAX_NAME` characters;
and it works at most :data:`DEADLINE` seconds. Past any, no name can be masked with every value,
and one masked with only some would show the rest, so every torrent's name, category and tracker
host in that call is the redaction marker alone, and the result says why (``note``). States, sizes
and times are shown as before.
"""

from __future__ import annotations

import math
import re
import time
from collections import Counter
from collections.abc import Callable, Hashable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, ClassVar, Final, Literal
from urllib.parse import unquote, urlsplit

from pydantic import Field

from mcparr import download_code
from mcparr.kinds import standing as words
from mcparr.kinds.common import check_cancelled, number, redacted, text, whole
from mcparr.masking_policy import ValueKind
from mcparr.safety import masker
from mcparr.safety.redact import current_held
from mcparr.safety.shown import hides
from mcparr.safety.urls import Budget, OverBudget, readings, url_literals
from mcparr.tools.registry import ToolItem, ToolOutput

_HOST: Final = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*[a-z0-9-]{1,63}")
_LONGEST_HOST: Final = 253  # characters: DNS allows no longer name

type UrlsOf = Callable[[Mapping[str, Any], Budget], Iterator[str]]
type Build[T: Torrent] = Callable[[Mapping[str, Any], masker.Declared | None], T]
type TextsOf = Callable[[Mapping[str, Any]], Iterable[object]]


# --- the output models ----------------------------------------------------------------------------


def _none(value: object) -> bool:
    return value is None


class Torrent(ToolItem):
    name: str | None
    download: str | None = Field(default=None, description=download_code.DESCRIPTION)
    category: str | None
    state: str | None
    standing: words.Standing | None = Field(default=None, description=words.STANDING_DESCRIPTION)
    progress: float | None
    ratio: float | None
    size: int | None
    seeding_time: int | None
    added: str | None
    completed: str | None
    last_activity: str | None
    tracker: str | None
    private: bool | None


class Torrents(ToolOutput):
    """A page of torrents. A kind subclasses it, names itself in ``kind`` and describes its answer
    in the subclass's own docstring, which is its schema's description."""

    counts_offset_rows = True
    items_field = "items"
    kind: ClassVar[str]

    instance: str
    total: int | None
    returned: int
    truncated: bool
    items: list[Torrent]
    note: str | None = None

    def text(self) -> str:
        of = f" of {self.total}" if self.total is not None else ""
        if self.total is None and self.truncated:
            of = " (more not shown)"
        lines = [f"{self.kind} {self.instance}: {self.returned}{of} torrents"]
        if self.note is not None:
            lines.append(self.note)
        for t in self.items:
            progress = f"{t.progress * 100:.0f}%" if t.progress is not None else "?"
            lines.append(f"{t.name} [{t.state}] {progress}, ratio {t.ratio}, {t.tracker or ''}")
            if extra := self.detail(t):
                lines.append(f"  {extra}")
        return "\n".join(lines)

    def detail(self, torrent: Torrent) -> str:
        """A second line for a torrent, for a client whose torrents say more than the shared ones;
        none for the shared :class:`Torrent`."""
        return ""


class Categories(ToolOutput):
    """A client's category names (its labels). A kind subclasses it and names itself in ``kind``."""

    kind: ClassVar[str]
    cut_field = "categories"

    instance: str
    categories: list[str]

    def text(self) -> str:
        return f"{self.kind} {self.instance}: {len(self.categories)} categories\n" + "\n".join(
            self.categories
        )


# 2000-01-01 to 2100-01-01: a Unix time outside these is not a real time (a client sends -1 or 0
# for never).
_EARLIEST: Final = 946684800
_LATEST: Final = 4102444800


def real_seconds(value: object) -> int | None:
    """A Unix time in seconds a client reports, or None for -1 and 0 (never) and any other value
    that is no real time."""
    seconds = whole(value)
    return seconds if seconds is not None and _EARLIEST <= seconds <= _LATEST else None


def unix_time(value: object) -> str | None:
    """A Unix time in seconds a client reports, as ISO 8601 in UTC; -1 and 0 mean never, and any
    other value that is no real time is None."""
    seconds = real_seconds(value)
    if seconds is None:
        return None
    return datetime.fromtimestamp(seconds, tz=UTC).isoformat().replace("+00:00", "Z")


def category_names(kind: str, names: Iterable[object]) -> list[str]:
    """The category names, each as text from outside, masked with nothing declared."""
    nothing = masker.Declared()
    found = (text(kind, "category.name", name, declared=nothing) for name in names)
    return [n for n in found if n is not None]


# --- the tracker URLs -----------------------------------------------------------------------------


def host_of(value: object) -> str | None:
    """The host of a tracker URL: its path or query can hold a passkey. None for one that is no
    host name, or is longer than one can be: masking it is one step, which the clock below can not
    stop (#352)."""
    if not isinstance(value, str) or not value:
        return None
    try:
        host = urlsplit(value).hostname
    except ValueError:
        return None
    if host is None or len(host) > _LONGEST_HOST or not _HOST.fullmatch(host):
        return None
    return host


def tracker_host(kind: str, value: object, declared: masker.Declared | None) -> str | None:
    """Only the host of a tracker URL (see :func:`host_of`)."""
    host = host_of(value)
    return None if host is None else field(kind, "torrent.tracker", host, declared)


def field(kind: str, name: str, value: object, declared: masker.Declared | None) -> str | None:
    """A text of a torrent (``torrent.name``, ``torrent.category``) as text from outside, masked
    with what the call declared; with none declared, the redaction marker alone."""
    if declared is None:
        return redacted(kind, name, value)
    return text(kind, name, value, declared=declared)


# A magnet link's tracker parameter: ``tr``, or ``tr.1``, ``tr.2`` for the numbered form.
_TRACKER_PARAM: Final = re.compile(r"tr(?:\.[0-9]+)?", re.IGNORECASE)
# A parameter of a magnet link: what stands between ``&`` and ``;`` (an empty one holds nothing).
_MAGNET_PAIR: Final = re.compile(r"[^&;]+")


def magnet_trackers(magnet: str, budget: Budget) -> Iterator[str]:
    """The tracker URLs of a magnet link: every ``tr=`` of it. A ``tr=`` value is
    percent-encoded once inside the link, so it is decoded (as UTF-8 and as Latin-1) to the URL it
    holds. What is read is spent from ``budget``."""
    _, _, query = magnet.partition("?")
    for found in _MAGNET_PAIR.finditer(query):
        budget.charge(len(found.group()) + 500)
        name, _, raw = found.group().partition("=")
        if raw and _TRACKER_PARAM.fullmatch(name):
            budget.admit(raw)
            budget.charge(10 * len(raw) + 500)
            forms = readings(raw, unquote)
            yield from forms[1:] or forms


# --- what one call may declare and mask -----------------------------------------------------------

# What one call may declare and mask. Masking costs time and memory in proportion to the values
# declared, to the characters in them (unevenly: see below) and to the text it is done in, and a
# crafted answer can make each large. Past any one of these, the call hides every name (#352).
# A library of 500 torrents with 20 tracker URLs each and 2 passkeys of 64 characters in each URL
# declares 20,000 values of 1,280,000 characters.
MAX_DECLARED: Final = 25_000  # values
MAX_CHARS: Final = 1_500_000  # characters in all of them
MAX_VALUE: Final = 512  # characters in one
# The masker reads a letter, a digit and ``.``, ``_`` and ``-`` in about 3 microseconds; any other
# ASCII character in 10 to 80 (``=``, ``/``, ``%`` and ``+`` in 20 to 35), unless it is one of
# ``"'<>&``, a control or a character past ASCII, which in a mix of a few costs 100 to 800, for
# each character of the values. So there are two more limits, each on the characters in all the
# values that are not plain: 25,000 of the first kind (a passkey ending in ``=`` or ``%3D`` in each
# of 20,000), and 500 of the second.
MAX_ORDINARY: Final = 25_000
MAX_DEAR: Final = 500
# The most one read of the answer's URLs costs (see :class:`mcparr.safety.urls.Budget`): one URL
# read can take minutes without it (measured), and the clock below can not stop one in the middle.
# At this, the longest took 1.0 second.
MAX_SCAN: Final = 3_000_000_000
# The longest one call works at declaring and masking, from the thread's start. A thread can not
# be stopped, so the work checks the clock where it checks for a cancelled call (between URLs,
# after the masker is built and between names), and no step between two checks runs long: reading
# a URL (:data:`MAX_SCAN`), building the masker (the limits above) and masking one name, which is
# at most MAX_NAME characters (a file name is at most 255 bytes), or one host, which is at most
# _LONGEST_HOST. Measured at the worst answers: the build under 5 seconds, a name under half a
# second.
DEADLINE: Final = 10.0  # seconds
MAX_NAME: Final = 1_000  # characters in one name or category

_NOT_CHEAP: Final = re.compile(r"[^A-Za-z0-9._-]")
_DEAR: Final = re.compile(r"[^\x20-\x7e]|[\"'<>&]")

_HINT: Final = " A smaller limit or a category may avoid this."
_LIMIT_HINT: Final = " A smaller limit may avoid this."
_CATEGORY_HINT: Final = " A category may avoid this."
_OVER: Final = (
    "Every torrent name, category and tracker host is hidden: the answer holds more than MCParr "
    "can mask in one call (over {cap} tracker values, or values, names or URLs too long or too "
    "costly to read, or more than {seconds} seconds of work, which a busy machine reaches "
    "sooner), and a name masked with only some of them could show the rest."
)


def _advice(limit_helps: bool, category_helps: bool) -> str:
    """What a list that hides every name advises: only what can help."""
    if limit_helps and category_helps:
        return _HINT
    return _LIMIT_HINT if limit_helps else _CATEGORY_HINT if category_helps else ""


NAMES_HIDDEN: Final = (
    "Every category name is hidden: MCParr could not mask the names with the tracker values of "
    "the torrent list, which is more than it reads or can mask in one call, or took too long, and "
    "a name masked with only some of them could show the rest."
)
NAMES_UNREAD: Final = (
    "Every category name is hidden: MCParr could not read the torrent list, whose tracker values "
    "it masks the names with."
)
NAME_TOO_LONG: Final = (
    "Every category name is hidden: one of them is over {chars} characters, too long for MCParr "
    "to mask with the tracker values of the torrent list."
)


class _Late(Exception):
    """The call's time (:data:`DEADLINE`) is up."""


def _now() -> float:
    return time.monotonic()


def deadline_from_now() -> float:
    """When a call that starts to declare and mask now is out of time (:data:`DEADLINE`)."""
    return _now() + DEADLINE


def late(deadline: float) -> bool:
    return _now() > deadline


def _check(deadline: float) -> None:
    """Stop if the call was cancelled, or its time is up."""
    check_cancelled()
    if _now() > deadline:
        raise _Late


def declare(
    listed: Iterable[Any],
    cap: int,
    urls: UrlsOf,
    *,
    scan: int | None = None,
    deadline: float = math.inf,
) -> masker.Declared | None:
    """The sensitive values of every tracker URL of every torrent in the answer, the one read
    past the limit too: each distinct URL is read once (#333). None once the values pass any of
    the limits above (``cap`` of them, :data:`MAX_CHARS`, :data:`MAX_VALUE`, :data:`MAX_ORDINARY`
    and :data:`MAX_DEAR`), or reading costs more than ``scan`` (:data:`MAX_SCAN`): reading stops
    there, so no work depends on what a crafted URL holds (#352). Checks that the call is still
    wanted between URLs."""
    budget = Budget(MAX_SCAN if scan is None else scan)
    chars, ordinary, dear = MAX_CHARS, MAX_ORDINARY, MAX_DEAR
    found: set[masker.Literal] = set()
    read: set[str] = set()
    # Where the setting hides tracker names, each tracker's host is declared, in the field and
    # wherever else it stands (a torrent's name); it is shown by default, and then it is not.
    named = hides(ValueKind.TRACKER_NAME)
    try:
        for item in listed:
            if not isinstance(item, dict):
                continue
            for url in urls(item, budget):
                if url in read:
                    continue
                read.add(url)
                _check(deadline)
                if named and (host := host_of(url)) is not None:
                    found.add(masker.Literal(host, masker.Category.TRACKER_NAME))
                for literal in url_literals(url, passkeys=True, users=True, budget=budget):
                    if literal in found:
                        continue
                    value = literal.value
                    if len(value) > MAX_VALUE:
                        return None
                    found.add(literal)
                    chars -= len(value)
                    if not (value.isascii() and value.isalnum()):
                        not_cheap = _NOT_CHEAP.subn("", value)[1]
                        very = _DEAR.subn("", value)[1]
                        dear -= very
                        ordinary -= not_cheap - very
                    if len(found) > cap or min(chars, ordinary, dear) < 0:
                        return None
    except (OverBudget, _Late):
        return None
    return masker.Declared(tuple(sorted(found, key=lambda lit: (lit.value, lit.category))))


def list_values(
    listed: Iterable[Any],
    urls: UrlsOf,
    texts: Iterable[object],
    deadline: float | None = None,
) -> masker.Declared | None:
    """The values of a torrent list, for every text of an answer or a change made from it: what
    ``urls`` gives of every torrent of ``listed`` (:func:`declare`), ready to mask. None where one
    of ``texts``, the names and categories that are shown, is over :data:`MAX_NAME`, where the
    values are over a limit, or where the time (``deadline``, :data:`DEADLINE` from now when none
    is given) is up: then no name, category or tracker host of this list may be shown. Runs in a
    worker thread."""
    deadline = _now() + DEADLINE if deadline is None else deadline
    if any(isinstance(v, str) and len(v) > MAX_NAME for v in texts):
        return None
    declared = declare(listed, MAX_DECLARED, urls, deadline=deadline)
    if declared is None:
        return None
    # The masker is one step, and the first of the texts would make it: it is made and timed here.
    declared.masker(frozenset(), current_held())
    return None if _now() > deadline else declared


def lookup_note(note: str | None, *, category_helps: bool = False) -> str | None:
    """A list's note as the lookup of one download gives it, without the advice to ask for a
    smaller limit, since such a lookup does not read by the limit. ``category_helps`` says that a
    category would make it read fewer torrents (qBittorrent, where none was given): that advice
    is given."""
    if note is None:
        return None
    for hint in (_HINT, _LIMIT_HINT, _CATEGORY_HINT):
        note = note.removesuffix(hint)
    return note + _advice(False, category_helps)


def mask_categories(
    kind: str, names: Iterable[str], listed: Iterable[Any], urls: UrlsOf
) -> tuple[dict[str, str | None], str | None]:
    """Each of the category names ``names`` as it is shown, masked with the values of the torrent
    list ``listed`` as the list itself masks them (:func:`list_values`), and None; or, where they
    are all hidden instead, the note that says why: where the list hides every name, the time is
    up, or one of ``names`` is over :data:`MAX_NAME`. With no name there is no note. Runs in a
    worker thread."""
    deadline = _now() + DEADLINE
    found = dict.fromkeys(names)
    if not found:
        return {}, None
    declared = list_values(listed, urls, found, deadline)
    if declared is not None:
        try:
            shown: dict[str, str | None] = {}
            for name in found:
                _check(deadline)
                shown[name] = field(kind, "category.name", name, declared)
            return shown, None
        except _Late:
            pass
    long = any(len(name) > MAX_NAME for name in found)
    note = NAME_TOO_LONG.format(chars=f"{MAX_NAME:,}") if long else NAMES_HIDDEN
    return {name: field(kind, "category.name", name, None) for name in found}, note


def project[T: Torrent](
    kind: str,
    listed: list[Any],
    limit: int,
    *,
    urls: UrlsOf,
    build: Build[T],
    texts: TextsOf,
    keep: Callable[[Mapping[str, Any]], bool] | None = None,
    start: int = 0,
    limit_reads_less: bool = True,
    category_reads_less: bool = True,
) -> tuple[list[T], str | None]:
    """The torrents shown, and the note if they are hidden. ``urls`` gives a torrent's tracker
    URLs, ``build`` makes a :class:`Torrent` of a client's torrent and what was declared (None:
    the answer is over the limits, so its masked fields are the redaction marker), and ``texts``
    gives the texts of a torrent that must be at most :data:`MAX_NAME` characters. With ``keep``,
    only the torrents it accepts are shown; ``limit`` of them are shown from the ``start``-th (of
    those it accepts, or of ``listed`` without it); every torrent's URLs are still declared. Runs
    in a worker thread: the declaring and the masking are CPU work that no other request waits for
    (#352).

    ``limit_reads_less`` and ``category_reads_less`` say whether the client is asked for fewer
    torrents with a smaller limit or with a category, for the note's advice: where every torrent
    is read all the same, a smaller limit helps only where a name on the page was too long, or the
    time ran out while the page was masked."""
    deadline = _now() + DEADLINE
    shown_items = [i for i in listed[start : start + limit] if isinstance(i, dict)]
    if keep is not None:
        shown_items = [i for i in listed if isinstance(i, dict) and keep(i)][start : start + limit]
    page_texts = [v for i in shown_items for v in texts(i)]
    declared = list_values(listed, urls, page_texts, deadline)
    # Whether what failed is in the page, which a smaller one would hold less of.
    on_page = any(isinstance(v, str) and len(v) > MAX_NAME for v in page_texts)
    shown: list[T] = []
    if declared is not None:
        try:
            for i in shown_items:
                _check(deadline)
                shown.append(build(i, declared))
            _check(deadline)
        except _Late:
            declared, on_page = None, True
    if declared is None:
        shown = [build(i, None) for i in shown_items]
    note = _OVER.format(cap=f"{MAX_DECLARED:,}", seconds=f"{DEADLINE:g}")
    note += _advice(limit_reads_less or on_page, category_reads_less)
    return shown, note if declared is None else None


# --- seeding goals and the space torrents hold (#453) ---------------------------------------------
#
# What a client needs to say how far a torrent is from its goal and how much space torrents hold,
# in the units the fields use (bytes, seconds, a ratio) and with none of a client's own words in
# them. A kind turns a torrent's fields into the inputs of :func:`assess` and the rows of
# :func:`usage_of`; the output models here carry the answer. Nothing here is text from outside:
# every value is a number, or a word from a fixed list of ours.

type LimitState = Literal["none", "set", "unknown"]
type GoalStatus = Literal["reached", "not_reached", "none", "forced", "downloading", "not_checked"]
type LimitName = Literal["ratio", "seeding_time", "inactive_time"]
type GoalMode = Literal["any", "all"]
type GoalAction = Literal["stop", "remove", "remove_with_content", "super_seeding"]
type Phase = Literal["seeding", "forced", "downloading", "unchecked"]
# Why a limit that is set could not be compared with the torrent: it has no value to compare
# (``no_value``), has never been active (``never_active``: the client counts such a torrent's
# activity from when it was added and never meets an inactive limit), the time is past what a
# client's older release acts on (``over_a_year``), the clock to measure from is not known
# (``no_clock``), or the ratio is not a number to compare (``ratio_unknown``).
type Unmeasured = Literal["no_value", "never_active", "over_a_year", "no_clock", "ratio_unknown"]
type GoalWhy = Literal["state", "mode", "limit_unknown", "limit_unmeasured"]

_BELOW_ONE: Final = math.nextafter(1.0, 0.0)
_ORDER: Final[tuple[LimitName, ...]] = ("ratio", "seeding_time", "inactive_time")


class Limit(ToolItem):
    """One limit of a torrent. ``state`` tells "no limit" (``none``) from "not known" (``unknown``:
    the client did not say, or said something this tool does not read), which a null ``value``
    alone could not. ``value`` is a ratio, or seconds. ``share`` is how much of the limit the
    torrent has reached, from 0 to 1, and ``reached`` whether it has, by the client's own rule;
    both are null for a limit that is not ``set`` or that could not be measured, and then ``why``
    says why. A goal is called reached only where the client itself would say so. A field that is
    null is left out of the answer (the answer is shorter, and nothing is lost: ``state`` says what
    a missing ``value`` means)."""

    state: LimitState
    value: int | float | None = Field(default=None, exclude_if=_none)
    share: float | None = Field(default=None, exclude_if=_none)
    reached: bool | None = Field(default=None, exclude_if=_none)
    why: Unmeasured | None = Field(default=None, exclude_if=_none)


class Goal(ToolItem):
    """How far a torrent is from the limits set in its client. They are the client's own and no
    one else's: a tracker's rule, such as a minimum seeding time, is not known to it, and removing
    a torrent too early can cost the account.

    ``status``: ``reached`` (past the limits, as the client itself would say), ``not_reached``
    (short of them), ``none`` (no limit applies: a torrent that a tool such as qbit_manage holds at
    "none" until its own rules are met has no goal in the client and is this), ``forced`` (the
    client ignores its limits while a torrent is forced), ``downloading`` (not finished, so limits
    do not apply yet) or ``not_checked`` (no answer is given: ``why`` says whether it is the state
    (checking, moving, in error), the mode (not known, and the answer depends on it), a limit not
    known, or a limit that could not be measured, which the limit's own ``why`` says).
    ``progress`` is the share of the goal reached, from 0 to 1: with ``mode`` any (the first limit
    met is the goal) the largest share of any limit, with ``all`` the smallest, null where the mode
    is not known. ``nearest`` is the limit with the largest share. A ``progress``, ``nearest`` or
    ``why`` that is null is left out of the answer. ``action`` is what the client
    does at the goal, null where its list does not say or the torrent follows the client's options.
    Reaching it may only stop the torrent."""

    status: GoalStatus
    progress: float | None = Field(default=None, exclude_if=_none)
    nearest: LimitName | None = Field(default=None, exclude_if=_none)
    mode: GoalMode | None
    action: GoalAction | None
    ratio: Limit
    seeding_time: Limit
    inactive_time: Limit
    why: GoalWhy | None = Field(default=None, exclude_if=_none)


@dataclass(frozen=True, slots=True)
class LimitIn:
    """A limit as a client reports it, before it is compared with anything."""

    state: LimitState
    value: float | None = None


def read_limit(raw: object, *, seconds_per_unit: int | None = None) -> LimitIn:
    """A limit a client reports: -1 is none, 0 or more is a limit, anything else (missing, text,
    another negative, not finite) is unknown. With ``seconds_per_unit`` the value must be a whole
    number of that many seconds (a limit in minutes: 60) and the result is in seconds."""
    value = number(raw)
    if value is None:
        return LimitIn("unknown")
    if value == -1:
        return LimitIn("none")
    if value < 0:
        return LimitIn("unknown")
    if seconds_per_unit is not None:
        if not value.is_integer():
            return LimitIn("unknown")
        value *= seconds_per_unit
    return LimitIn("set", value)


def _measure(limit: LimitIn, current: float | Unmeasured | None, *, seconds: bool) -> Limit:
    if limit.state != "set" or limit.value is None:
        return Limit(state=limit.state, value=None, share=None, reached=None)
    shown = int(limit.value) if seconds else limit.value
    if current is None or isinstance(current, str):
        return Limit(
            state="set",
            value=shown,
            share=None,
            reached=None,
            why="no_value" if current is None else current,
        )
    reached = current >= limit.value
    share = 1.0 if reached else min(current / limit.value, _BELOW_ONE)
    return Limit(state="set", value=shown, share=share, reached=reached)


def assess(
    phase: Phase,
    *,
    mode: GoalMode | None,
    action: GoalAction | None,
    ratio: tuple[LimitIn, float | Unmeasured | None],
    seeding_time: tuple[LimitIn, float | Unmeasured | None],
    inactive_time: tuple[LimitIn, float | Unmeasured | None],
) -> Goal:
    """A torrent's goal. Each limit comes with the torrent's current value for it (a ratio, or
    seconds), or the reason it cannot be compared (:data:`Unmeasured`), or null if the client gave
    no value.

    A torrent that is ``seeding`` has reached its goal when, with mode ``any``, any limit that is
    set is met, and with mode ``all``, every one that is set is met. "Reached" is said only where
    the client itself would say it: a limit that is unknown, or that could not be measured, is not
    guessed, and where it could change the answer the status is ``not_checked``. A limit of 0 is
    met at once."""
    limits: dict[LimitName, Limit] = {
        "ratio": _measure(ratio[0], ratio[1], seconds=False),
        "seeding_time": _measure(seeding_time[0], seeding_time[1], seconds=True),
        "inactive_time": _measure(inactive_time[0], inactive_time[1], seconds=True),
    }

    def goal(
        status: GoalStatus,
        progress: float | None = None,
        *,
        near: bool = False,
        why: GoalWhy | None = None,
    ) -> Goal:
        return Goal(
            status=status,
            progress=progress,
            nearest=_nearest(limits) if near else None,
            mode=mode,
            action=action,
            ratio=limits["ratio"],
            seeding_time=limits["seeding_time"],
            inactive_time=limits["inactive_time"],
            why=why,
        )

    if phase == "downloading":
        return goal("downloading")
    if phase == "unchecked":
        return goal("not_checked", why="state")
    if phase == "forced":
        return goal("forced")
    active = [limit for limit in limits.values() if limit.state == "set"]
    unknown = any(limit.state == "unknown" for limit in limits.values())
    if not active:
        return goal("not_checked", why="limit_unknown") if unknown else goal("none")
    unsure: GoalWhy = "limit_unknown" if unknown else "limit_unmeasured"
    unmeasured = unknown or any(limit.reached is None for limit in active)
    met = [limit.reached for limit in active if limit.reached is not None]
    shares = [limit.share for limit in active if limit.share is not None]

    def decide(how: GoalMode) -> tuple[GoalStatus, float | None]:
        if how == "any":
            if any(met):
                return "reached", 1.0
            return ("not_checked", None) if unmeasured else ("not_reached", max(shares))
        if not all(met):
            # A limit known to be short decides it, whatever the others are.
            return "not_reached", min(shares)
        return ("not_checked", None) if unmeasured else ("reached", 1.0)

    if mode is not None:
        status, progress = decide(mode)
        if status == "not_checked":
            return goal(status, why=unsure)
        return goal(status, progress, near=True)
    # The mode is not known (the list gives a torrent's own value, often "Default", and what that
    # comes to is set in qBittorrent's options). Where the answer is the same either way it is
    # given; where it depends on the mode, it is not.
    any_status, all_status = decide("any")[0], decide("all")[0]
    if any_status != all_status:
        return goal("not_checked", why="mode")
    if any_status == "not_checked":
        return goal("not_checked", why=unsure)
    return goal(any_status, 1.0 if any_status == "reached" else None, near=True)


def _nearest(limits: Mapping[LimitName, Limit]) -> LimitName | None:
    best: LimitName | None = None
    top = -1.0
    for name in _ORDER:
        share = limits[name].share
        if limits[name].state == "set" and share is not None and share > top:
            best, top = name, share
    return best


# --- the space torrents hold ----------------------------------------------------------------------

CAUTION: Final = (
    "Sizes are an upper bound on what is held, not what removing would free: hard-linked and "
    "cross-seeded files count each time, and snapshots or a recycle bin keep space. A goal is "
    "only the limits set in qBittorrent, which knows no tracker's own rule (a minimum seeding "
    "time, say), and reaching it may only stop a torrent: see goal_reached_by_action."
)
SIZES_NOT_READ: Final = "The sizes were not read: the list of torrents is larger than MCParr reads."
MAX_USAGES: Final = 200  # categories shown in one answer, so that it fits the result limit

_BUCKET: Final[Mapping[GoalStatus, str]] = {
    "reached": "goal_reached",
    "not_reached": "goal_not_reached",
    "none": "no_goal",
    "forced": "no_goal",
    "downloading": "downloading",
    "not_checked": "not_checked",
}
_ACTIONS: Final = ("stop", "remove", "remove_with_content", "super_seeding", "unknown")
_PARTS: Final = (*dict.fromkeys(_BUCKET.values()), "total", "shared", *_ACTIONS)


class Tally(ToolItem):
    """A number of torrents, their size and the part of it that is downloaded, in bytes.
    ``unsized`` is how many of the torrents gave no size (counted as 0 in ``size``), so that the
    sum is known to be short of the true one."""

    torrents: int
    size: int
    completed: int
    unsized: int = 0


class Actions(ToolItem):
    """Torrents past their goal, by what the client does there: it ``stop``s the torrent (the
    default in qBittorrent 5.x, and it frees no space), ``remove``s it (the files stay),
    ``remove_with_content`` removes its files too, enables ``super_seeding``, or the list does not
    say (``unknown``: the torrent follows qBittorrent's options, its own value being "Default",
    where the owner can look; up to 4.6 the action is a setting this tool cannot read)."""

    stop: Tally
    remove: Tally
    remove_with_content: Tally
    super_seeding: Tally
    unknown: Tally


class Usage(ToolItem):
    """What one category's torrents hold, or all of them (``name`` null, ``uncategorized`` false;
    "no category" is its own entry, ``name`` null and ``uncategorized`` true). ``total`` is split
    into ``goal_reached``, ``goal_not_reached``, ``no_goal`` (no limit, or forced), ``downloading``
    (not finished, so not yet at a goal) and ``not_checked`` (checking, moving or in error, or a
    limit not known). ``sharing_files`` is the part of ``total`` whose files another torrent in the
    answer also holds (the same path, or with none given the same name and size), so that double
    counting shows."""

    name: str | None
    uncategorized: bool
    total: Tally
    goal_reached: Tally
    goal_reached_by_action: Actions
    goal_not_reached: Tally
    no_goal: Tally
    downloading: Tally
    not_checked: Tally
    sharing_files: Tally


@dataclass(frozen=True, slots=True)
class Row:
    """One torrent, as :func:`usage_of` counts it. ``files`` identifies what it holds on disk
    (:func:`files_key`) and is never returned."""

    category: str | None
    status: GoalStatus
    size: int | None
    completed: int | None
    files: Hashable | None = None
    action: GoalAction | None = None


class _Sums:
    __slots__ = ("completed", "size", "torrents", "unsized")

    def __init__(self) -> None:
        self.torrents = self.size = self.completed = self.unsized = 0

    def add(self, size: int | None, completed: int | None) -> None:
        self.torrents += 1
        if size is None or size < 0:
            self.unsized += 1
        self.size += max(size or 0, 0)
        self.completed += max(completed or 0, 0)

    def tally(self) -> Tally:
        return Tally(
            torrents=self.torrents,
            size=self.size,
            completed=self.completed,
            unsized=self.unsized,
        )


class _Group:
    __slots__ = ("sums",)

    def __init__(self) -> None:
        self.sums = {part: _Sums() for part in _PARTS}

    def usage(self, name: str | None, *, uncategorized: bool) -> Usage:
        s = self.sums
        return Usage(
            name=name,
            uncategorized=uncategorized,
            total=s["total"].tally(),
            goal_reached=s["goal_reached"].tally(),
            goal_reached_by_action=Actions(**{a: s[a].tally() for a in _ACTIONS}),
            goal_not_reached=s["goal_not_reached"].tally(),
            no_goal=s["no_goal"].tally(),
            downloading=s["downloading"].tally(),
            not_checked=s["not_checked"].tally(),
            sharing_files=s["shared"].tally(),
        )


def usage_of(
    rows: Iterable[Row], known: Iterable[str], label: Callable[[str], str | None]
) -> tuple[Usage, list[Usage], int]:
    """The usage of all the rows; of each category (those in ``known`` too, with no torrents), with
    "no category" its own entry, largest first and at most :data:`MAX_USAGES`; and how many
    categories were left out. A torrent counts once, in its own category exactly: a subcategory
    (``parent/child``) is not added to its parent. ``label`` makes a category's name as it is shown
    (masked)."""
    listed = list(rows)
    held = Counter(row.files for row in listed if row.files is not None)
    everything = _Group()
    groups: dict[str | None, _Group] = {name: _Group() for name in known}
    for row in listed:
        group = groups.get(row.category)
        if group is None:
            group = groups[row.category] = _Group()
        shared = row.files is not None and held[row.files] > 1
        for sums in (everything.sums, group.sums):
            sums["total"].add(row.size, row.completed)
            sums[_BUCKET[row.status]].add(row.size, row.completed)
            if shared:
                sums["shared"].add(row.size, row.completed)
            if row.status == "reached":
                sums[row.action or "unknown"].add(row.size, row.completed)
    order = sorted(groups, key=lambda c: (-groups[c].sums["total"].size, c is None, c or ""))
    shown = [
        groups[c].usage(None if c is None else label(c), uncategorized=c is None)
        for c in order[:MAX_USAGES]
    ]
    return everything.usage(None, uncategorized=False), shown, max(len(order) - MAX_USAGES, 0)


def files_key(path: object, name: object, size: object) -> Hashable | None:
    """What identifies the files of a torrent, for telling which torrents hold the same ones: its
    content path, or if it has none, its name and size. Never returned."""
    if isinstance(path, str) and path:
        return ("path", path)
    if isinstance(name, str) and name and isinstance(size, int) and not isinstance(size, bool):
        return ("name", name, size) if size > 0 else None
    return None


class CategoryUsage(Categories):
    """A client's category names and, for all torrents and for each category, how many there are
    and the space they hold. ``unreadable`` is the number of entries in the client's list that were
    not torrents and are not counted. ``categories_not_shown`` is how many categories were left out
    of ``by_category`` (the smallest), which ``overall`` still counts. ``caution`` says what the
    sizes are not. ``sizes_note`` says so when the sizes could not be read, and ``overall`` is then
    null."""

    overall: Usage | None
    by_category: list[Usage]
    categories_not_shown: int
    unreadable: int
    caution: str
    sizes_note: str | None = None
    note: str | None = Field(default=None, exclude_if=_none)

    def text(self) -> str:
        lines = [super().text().split("\n", 1)[0], self.caution]
        if self.sizes_note:
            lines.append(self.sizes_note)
        if self.note:
            lines.append(self.note)
        if self.overall is not None:
            lines.extend(usage_line(usage) for usage in (self.overall, *self.by_category))
        if self.categories_not_shown:
            lines.append(f"{self.categories_not_shown} smaller categories not shown")
        if self.unreadable:
            lines.append(f"{self.unreadable} entries were not torrents and are not counted")
        return "\n".join(lines)


# --- readable text --------------------------------------------------------------------------------


def size_text(size: int | float) -> str:
    """Bytes as a reader says them: 1.5 GiB."""
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if abs(value) < 1024:
            return f"{value:.0f} B" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TiB"


def duration_text(seconds: int | float) -> str:
    """Seconds as a reader says them: 3d 4h, 5h 20m, 40s."""
    days, rest = divmod(int(seconds), 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m" if minutes else f"{secs}s"


def _tally_text(tally: Tally) -> str:
    unsized = f", {tally.unsized} with no size given" if tally.unsized else ""
    return f"{tally.torrents} ({size_text(tally.size)}{unsized})"


def usage_line(usage: Usage) -> str:
    name = "(no category)" if usage.uncategorized else (usage.name or "all")
    parts = [
        f"{label} {_tally_text(tally)}"
        for label, tally in (
            ("goal reached", usage.goal_reached),
            ("not yet", usage.goal_not_reached),
            ("no goal", usage.no_goal),
            ("downloading", usage.downloading),
            ("not checked", usage.not_checked),
        )
        if tally.torrents
    ]
    shared = (
        f"; {usage.sharing_files.torrents} share files with another"
        if usage.sharing_files.torrents
        else ""
    )
    detail = f": {', '.join(parts)}" if parts else ""
    by = usage.goal_reached_by_action
    acts = ", ".join(
        f"{label} {tally.torrents}"
        for label, tally in (
            ("stop", by.stop),
            ("remove", by.remove),
            ("remove with files", by.remove_with_content),
            ("super seed", by.super_seeding),
            ("action unknown", by.unknown),
        )
        if tally.torrents
    )
    at_goal = f"; at the goal: {acts}" if acts else ""
    return f"{name}: {_tally_text(usage.total)}{detail}{at_goal}{shared}"


def _limit_text(name: str, limit: Limit) -> str:
    if limit.state != "set" or limit.value is None:
        return f"{name} {'no limit' if limit.state == 'none' else 'unknown'}"
    shown = f"{limit.value:g}" if name == "ratio" else duration_text(limit.value)
    share = f" ({limit.share * 100:.0f}%)" if limit.share is not None else ""
    return f"{name} {shown}{share}"


def goal_line(goal: Goal) -> str:
    """A goal in a line: its status and, for each limit, what it is and how far the torrent is."""
    head = goal.status.replace("_", " ")
    if goal.status == "reached":
        head += " (may only stop it)"
    if goal.progress is not None:
        head += f" {goal.progress * 100:.0f}%"
    if goal.nearest is not None:
        head += f", nearest {goal.nearest.replace('_', ' ')}"
    if all(limit.state == "none" for limit in (goal.ratio, goal.seeding_time, goal.inactive_time)):
        return f"goal {head}; no limits"
    limits = ", ".join(
        (
            _limit_text("ratio", goal.ratio),
            _limit_text("seeding time", goal.seeding_time),
            _limit_text("inactive time", goal.inactive_time),
        )
    )
    return f"goal {head}; {limits}"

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
tracker name, not a hostname: it is shown, masked only as any text is. Category names go through
the masker with nothing declared.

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
from collections.abc import Callable, Iterable, Iterator, Mapping
from datetime import UTC, datetime
from typing import Any, ClassVar, Final
from urllib.parse import unquote, urlsplit

from pydantic import Field, field_validator

from mcparr import download_code
from mcparr.kinds.common import PagedInput, check_cancelled, redacted, text, whole
from mcparr.masking_policy import ValueKind
from mcparr.safety import masker
from mcparr.safety.redact import current_held
from mcparr.safety.shown import hides
from mcparr.safety.urls import Budget, OverBudget, readings, url_literals
from mcparr.tools.registry import ToolItem, ToolOutput

_HOST: Final = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*[a-z0-9-]{1,63}")
_LONGEST_HOST: Final = 253  # characters: DNS allows no longer name

type UrlsOf = Callable[[Mapping[str, Any], Budget], Iterator[str]]
type Build = Callable[[Mapping[str, Any], masker.Declared | None], Torrent]
type TextsOf = Callable[[Mapping[str, Any]], Iterable[object]]


# --- the output models ----------------------------------------------------------------------------


class DownloadInput(PagedInput):
    """A list of torrents that can be narrowed to one download by its code."""

    download: str | None = Field(
        default=None,
        min_length=1,
        max_length=download_code.LENGTH + len(download_code.PREFIX),
        pattern=download_code.PATTERN.pattern,
        description="Only this download, by its code (the `download` field of a queue or history "
        "of Sonarr or Radarr, or of a list of another client). The same code is the same download "
        "in every app.",
    )

    @field_validator("download", mode="before")
    @classmethod
    def _is_a_code(cls, value: object) -> object:
        if value is not None and not download_code.is_code(value):
            raise ValueError(
                "download: not a download code. Give a `download` value an app returned: "
                f"{download_code.PREFIX} and {download_code.LENGTH} letters or digits"
            )
        return value


class Torrent(ToolItem):
    name: str | None
    download: str | None = Field(
        default=None,
        description="A code for this download, the same in every app that has it: the same code in"
        " a queue or history of Sonarr or Radarr means the same download. Not the torrent's hash.",
    )
    category: str | None
    state: str | None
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
        return "\n".join(lines)


class Categories(ToolOutput):
    """A client's category names (its labels). A kind subclasses it and names itself in ``kind``."""

    kind: ClassVar[str]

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


def unix_time(value: object) -> str | None:
    """A Unix time in seconds a client reports, as ISO 8601 in UTC; -1 and 0 mean never, and any
    other value that is no real time is None."""
    seconds = whole(value)
    if seconds is None or not _EARLIEST <= seconds <= _LATEST:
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

_OVER: Final = (
    "Every torrent name, category and tracker host is hidden: the answer holds more than MCParr "
    "can mask in one call (over {cap} tracker values, or values, names or URLs too long or too "
    "costly to read, or more than {seconds} seconds of work, which a busy machine reaches "
    "sooner), and a name masked with only some of them could show the rest. A smaller limit or "
    "a category may avoid this."
)


class _Late(Exception):
    """The call's time (:data:`DEADLINE`) is up."""


def _now() -> float:
    return time.monotonic()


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


def project(
    kind: str,
    listed: list[Any],
    limit: int,
    *,
    urls: UrlsOf,
    build: Build,
    texts: TextsOf,
) -> tuple[list[Torrent], str | None]:
    """The torrents shown, and the note if they are hidden. ``urls`` gives a torrent's tracker
    URLs, ``build`` makes a :class:`Torrent` of a client's torrent and what was declared (None:
    the answer is over the limits, so its masked fields are the redaction marker), and ``texts``
    gives the texts of a torrent that must be at most :data:`MAX_NAME` characters. Runs in a worker
    thread: the declaring and the masking are CPU work that no other request waits for (#352)."""
    deadline = _now() + DEADLINE
    shown_items = [i for i in listed[:limit] if isinstance(i, dict)]
    declared: masker.Declared | None = None
    if not any(isinstance(v, str) and len(v) > MAX_NAME for i in shown_items for v in texts(i)):
        declared = declare(listed, MAX_DECLARED, urls, deadline=deadline)
    shown: list[Torrent] = []
    if declared is not None:
        try:
            # The build is one step, and the first of the texts would make it: it is made and
            # timed here.
            declared.masker(frozenset(), current_held())
            for i in shown_items:
                _check(deadline)
                shown.append(build(i, declared))
            _check(deadline)
        except _Late:
            declared = None
    if declared is None:
        shown = [build(i, None) for i in shown_items]
    note = _OVER.format(cap=f"{MAX_DECLARED:,}", seconds=f"{DEADLINE:g}")
    return shown, note if declared is None else None

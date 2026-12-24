"""qBittorrent (PRD sections 4 and 5): transfer totals, torrents and categories, after a login.

qBittorrent's WebUI API (``src/webui``, read 2026-12-16 at tags release-4.6.7 to release-5.3.0
and master 0d3d240) needs a session: ``POST /api/v2/auth/login`` with the form fields
``username`` and ``password``. A success answers 200 with a session cookie (``SID`` up to 5.1,
``QBT_SID_<port>`` from 5.2). A refused credential answers 200 ``Fails.`` up to 5.1 and 401 from
5.2; an address banned after repeated failures answers 403. A refusal is stored and not retried
until the credential changes or the administrator confirms a retry, under any name or address
(PRD rule R1, :mod:`mcparr.outbound.login`).

From 5.2 the credential may be an API key instead (``webapplication.cpp``, ``BEARER_AUTH`` and
``apiKeySessionInitialize``; ``utils/apikey.cpp``: ``qbt_`` and 28 letters or digits). It is sent
as ``Authorization: Bearer`` on every read, and no login is made: a key session needs none, and
``auth/*`` is refused to one. A wrong key starts no session, so the read is refused: 403 in the
releases read (5.2.0 to 5.3.1), 401 on master after them. Either way it is not counted as a failed
login, so it cannot get MCParr's address banned. Versions before 5.2 ignore the header (they count
failures only in ``auth/login``) and refuse the read with 403.

The reads, each a report of the session's state:

- ``GET /api/v2/app/version``: the version, for the status check;
- ``GET /api/v2/transfer/info``: speeds, totals, limits, DHT nodes, connection status;
- ``GET /api/v2/torrents/info``: torrents, newest first, with a filter, a category and a limit
  (applied after sorting, so the newest come back);
- ``GET /api/v2/torrents/count``: how many torrents there are, when no filter is asked for;
- ``GET /api/v2/torrents/categories``: the categories.

Never on the list: anything that changes a torrent (pause, stop, resume, delete, recheck,
reannounce, set a category or a limit), ``app/preferences`` (which holds credentials), search
(which runs search plugins against websites), RSS, and ``sync``. Never returned: a torrent's
magnet link and tracker URL (each can hold a passkey: only the tracker's host is returned), its
hash, paths, comment and creator, and a category's save path.

Text in a torrent list goes through the shared masker (:mod:`mcparr.safety.masker`, #333). For
each call that lists torrents, every torrent's ``tracker`` and every ``tr=`` of its ``magnet_uri``
(percent-encoded once inside the link, so decoded first), the torrent read past the limit too, is
read by :func:`mcparr.safety.urls.url_literals` with its passkeys: the password of a URL, the value
of a parameter named as a credential's, and every path segment and parameter value of 16 or more
characters, or of 8 or more with a letter and a digit. The user name of a URL (3 characters or
more) is declared as a ``user_name``, which the operator's setting can show. Each is masked, in
any encoding the owner pinned on #333, in every torrent's name and category. A tracker's host is a
tracker name, not a hostname: it is shown, masked only as any text is. Category names go through
the masker with nothing declared.

The declaring and the masking run in a worker thread of :data:`POOL`, so a large answer does not
hold up the server's other requests (#352), and stop at the next URL or name when the call is
cancelled. One call declares at most :data:`MAX_DECLARED` values, of :data:`MAX_CHARS` characters
in all, :data:`MAX_VALUE` in one, of which at most :data:`MAX_ORDINARY` are punctuation and
:data:`MAX_DEAR` are others that are not plain; it reads URLs of at most
:data:`mcparr.safety.urls.MAX_URL` and at most :data:`MAX_SCAN` in cost
(:class:`mcparr.safety.urls.Budget`); a name or category is at most :data:`MAX_NAME` characters;
and it works at most :data:`DEADLINE` seconds. Past any, no name can be masked with every value,
and one masked with only some would show the rest, so every torrent's name, category and tracker
host in that call is the redaction marker alone, and the result says why (``note``). States,
sizes and times are shown as before.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import math
import re
import secrets
import time
from collections.abc import Iterable, Iterator, Mapping
from datetime import UTC, datetime
from enum import StrEnum
from functools import lru_cache
from typing import Any, Final
from urllib.parse import unquote, urlsplit

import anyio
from pydantic import Field

from mcparr.config import KindSchema
from mcparr.kinds.base import Probe, ServiceKind, clean_version
from mcparr.kinds.common import (
    InstanceInput,
    PagedInput,
    as_dict,
    as_list,
    check_cancelled,
    choose_instance,
    flag,
    get_json,
    masking,
    number,
    read,
    redacted,
    text,
    unexpected,
    whole,
    word,
)
from mcparr.kinds.servarr import NoOptions
from mcparr.masking_policy import ValueKind
from mcparr.outbound.client import Response, ServiceClient
from mcparr.outbound.login import LoginForm, LoginRejected
from mcparr.outbound.rules import BodyKind, RequestList, RequestRule
from mcparr.safety import masker
from mcparr.safety.redact import current_held
from mcparr.safety.shown import hides
from mcparr.safety.urls import Budget, OverBudget, readings, url_literals
from mcparr.tools.registry import ToolContext, ToolItem, ToolOutput, ToolSpec

KIND: Final = "qbittorrent"
_COOKIE_NAME: Final = re.compile(r"SID|QBT_SID_[0-9]{1,5}")
_COOKIE_VALUE: Final = re.compile(r"[A-Za-z0-9+/=_.-]{1,256}")
_HOST: Final = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*[a-z0-9-]{1,63}")
_LONGEST_HOST: Final = 253  # characters: DNS allows no longer name
# 2000-01-01 to 2100-01-01: a Unix time outside these is not a real time (qBittorrent sends -1 or
# 0 for never).
_EARLIEST: Final = 946684800
_LATEST: Final = 4102444800

_log = logging.getLogger(__name__)
_API_KEY: Final = re.compile(r"qbt_[A-Za-z0-9]{28}")

SCHEMA: Final = KindSchema(
    name=KIND,
    credential_parts=frozenset({"username", "password", "api_key"}),
    required_parts=frozenset(),
    options=NoOptions,
    alternative_parts=(frozenset({"username", "password"}), frozenset({"api_key"})),
)

REQUESTS: Final = RequestList(
    kind=KIND,
    rules=(
        RequestRule(
            "login",
            "POST",
            "/api/v2/auth/login",
            body=BodyKind.FORM,
            free_body=frozenset({"username", "password"}),
        ),
        RequestRule("version", "GET", "/api/v2/app/version"),
        RequestRule("transfer", "GET", "/api/v2/transfer/info"),
        RequestRule(
            "torrents",
            "GET",
            "/api/v2/torrents/info",
            fixed_query={"sort": "added_on", "reverse": "true"},
            free_query=frozenset({"filter", "category", "limit"}),
        ),
        RequestRule("count", "GET", "/api/v2/torrents/count"),
        RequestRule("categories", "GET", "/api/v2/torrents/categories"),
    ),
)


def _session(response: Response) -> str | None:
    """The session cookie of a successful login, or LoginRejected for ``Fails.``."""
    if response.content.strip() == b"Fails.":
        raise LoginRejected
    for header in response.headers.get_list("set-cookie"):
        name, _, rest = header.partition("=")
        value = rest.split(";", 1)[0]
        if _COOKIE_NAME.fullmatch(name.strip()) and _COOKIE_VALUE.fullmatch(value):
            return f"{name.strip()}={value}"
    return None


LOGIN: Final = LoginForm(
    rule="login",
    fields=lambda c: {"username": c["username"], "password": c["password"]},
    session=_session,
    parts=frozenset({"username", "password"}),
)


# This process's own key, so that the warning's cache holds an HMAC of a malformed key, never the
# key, which is a credential.
_WARNED_KEY: Final = secrets.token_bytes(32)


@lru_cache(maxsize=32)
def _warn_malformed(digest: bytes) -> None:
    """Say once per distinct key (``digest`` is its HMAC), not on every client build, that it is
    not sent."""
    _log.warning(
        "qbittorrent api_key is not sent: it is not qbt_ and 28 letters or digits, the shape "
        "qBittorrent issues"
    )


def headers(credentials: Mapping[str, str]) -> Mapping[str, str]:
    """An API key, as a bearer token; a username and password log in instead. A key that is not
    the shape qBittorrent issues is not sent: the read is refused (403), and the log says why."""
    key = credentials.get("api_key")
    if key is None:
        return {}
    if not _API_KEY.fullmatch(key):
        _warn_malformed(
            hmac.new(_WARNED_KEY, key.encode("utf-8", "surrogatepass"), hashlib.sha256).digest()
        )
        return {}
    return {"Authorization": f"Bearer {key}"}


async def probe(client: ServiceClient) -> Probe:
    response = await client.send("version")
    try:
        version = response.content.decode("ascii").strip()
    except UnicodeDecodeError:
        raise ValueError("not a version") from None
    return Probe(version=clean_version(version))


def _time(value: object) -> str | None:
    """A Unix time qBittorrent reports, as ISO 8601 in UTC; -1 and 0 mean never."""
    seconds = whole(value)
    if seconds is None or not _EARLIEST <= seconds <= _LATEST:
        return None
    return datetime.fromtimestamp(seconds, tz=UTC).isoformat().replace("+00:00", "Z")


def _host_of(value: object) -> str | None:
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


def _tracker_host(value: object, declared: masker.Declared | None) -> str | None:
    """Only the host of a tracker URL (see :func:`_host_of`)."""
    host = _host_of(value)
    return None if host is None else _text("torrent.tracker", host, declared)


# --- qbittorrent_transfer -------------------------------------------------------------------------


class Transfer(ToolOutput):
    instance: str
    connection_status: str | None
    download_speed: int | None
    upload_speed: int | None
    downloaded_session: int | None
    uploaded_session: int | None
    download_limit: int | None
    upload_limit: int | None
    dht_nodes: int | None

    def text(self) -> str:
        return (
            f"{KIND} {self.instance}: {self.connection_status or 'unknown'}, "
            f"down {self.download_speed} B/s, up {self.upload_speed} B/s, "
            f"{self.dht_nodes} DHT nodes"
        )


async def transfer(context: ToolContext, arguments: InstanceInput) -> Transfer:
    instance = choose_instance(context, KIND, arguments.instance)
    data = as_dict(await read(context, instance, "transfer"), KIND, instance)
    return Transfer(
        instance=instance,
        connection_status=word(data.get("connection_status")),
        download_speed=whole(data.get("dl_info_speed")),
        upload_speed=whole(data.get("up_info_speed")),
        downloaded_session=whole(data.get("dl_info_data")),
        uploaded_session=whole(data.get("up_info_data")),
        download_limit=whole(data.get("dl_rate_limit")),
        upload_limit=whole(data.get("up_rate_limit")),
        dht_nodes=whole(data.get("dht_nodes")),
    )


# --- qbittorrent_torrents -------------------------------------------------------------------------


class TorrentFilter(StrEnum):
    """Values of ``filter`` that every version from 4.6 to 5.3 accepts.

    ``paused`` and ``resumed`` (up to 4.6) became ``stopped`` and ``running`` in 5.0; an unknown
    value lists every torrent, so none of the four is offered.
    """

    ALL = "all"
    DOWNLOADING = "downloading"
    SEEDING = "seeding"
    COMPLETED = "completed"
    ACTIVE = "active"
    INACTIVE = "inactive"
    STALLED = "stalled"
    STALLED_UPLOADING = "stalled_uploading"
    STALLED_DOWNLOADING = "stalled_downloading"
    CHECKING = "checking"
    MOVING = "moving"
    ERRORED = "errored"


class TorrentsInput(PagedInput):
    filter: TorrentFilter = Field(default=TorrentFilter.ALL, description="Which torrents")
    category: str | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        pattern=r"^[^\x00-\x1f\x7f]+$",
        description="Only torrents in this category",
    )


class Torrent(ToolItem):
    name: str | None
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
    """A page of torrents. ``total`` is known only when no filter or category was asked for:
    qBittorrent counts every torrent, and a filtered count would mean reading them all. ``note``
    says why every name, category and tracker host is hidden, when the answer holds more tracker
    values than one call can mask (:data:`MAX_DECLARED`)."""

    items_field = "items"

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
        lines = [f"{KIND} {self.instance}: {self.returned}{of} torrents"]
        if self.note is not None:
            lines.append(self.note)
        for t in self.items:
            progress = f"{t.progress * 100:.0f}%" if t.progress is not None else "?"
            lines.append(f"{t.name} [{t.state}] {progress}, ratio {t.ratio}, {t.tracker or ''}")
        return "\n".join(lines)


# A magnet link's tracker parameter: ``tr``, or ``tr.1``, ``tr.2`` for the numbered form.
_TRACKER_PARAM: Final = re.compile(r"tr(?:\.[0-9]+)?", re.IGNORECASE)
# A parameter of a magnet link: what stands between ``&`` and ``;`` (an empty one holds nothing).
_MAGNET_PAIR: Final = re.compile(r"[^&;]+")


def _tracker_urls(item: Mapping[str, Any], budget: Budget) -> Iterator[str]:
    """The tracker URLs of one torrent: its ``tracker`` and every ``tr=`` of its magnet link. A
    ``tr=`` value is percent-encoded once inside the link, so it is decoded (as UTF-8 and as
    Latin-1) to the URL it holds. What is read is spent from ``budget``."""
    tracker = item.get("tracker")
    if isinstance(tracker, str):
        yield tracker
    magnet = item.get("magnet_uri")
    if not isinstance(magnet, str):
        return
    _, _, query = magnet.partition("?")
    for found in _MAGNET_PAIR.finditer(query):
        budget.charge(len(found.group()) + 500)
        name, _, raw = found.group().partition("=")
        if raw and _TRACKER_PARAM.fullmatch(name):
            budget.admit(raw)
            budget.charge(10 * len(raw) + 500)
            forms = readings(raw, unquote)
            yield from forms[1:] or forms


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
POOL: Final = anyio.CapacityLimiter(2)  # the threads that declare and mask (#352)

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


def _declared(
    listed: Iterable[Any], cap: int, *, scan: int | None = None, deadline: float = math.inf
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
            for url in _tracker_urls(item, budget):
                if url in read:
                    continue
                read.add(url)
                _check(deadline)
                if named and (host := _host_of(url)) is not None:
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


def _torrent(item: Mapping[str, Any], declared: masker.Declared | None) -> Torrent:
    """One torrent; with no ``declared`` (the answer was over the cap), its name, category and
    tracker host are the redaction marker."""
    return Torrent(
        name=_text("torrent.name", item.get("name"), declared),
        category=_text("torrent.category", item.get("category"), declared),
        state=word(item.get("state")),
        progress=number(item.get("progress")),
        ratio=number(item.get("ratio")),
        size=whole(item.get("size")),
        seeding_time=whole(item.get("seeding_time")),
        added=_time(item.get("added_on")),
        completed=_time(item.get("completion_on")),
        last_activity=_time(item.get("last_activity")),
        tracker=_tracker_host(item.get("tracker"), declared),
        private=flag(item.get("private")),
    )


def _text(field: str, value: object, declared: masker.Declared | None) -> str | None:
    if declared is None:
        return redacted(KIND, field, value)
    return text(KIND, field, value, declared=declared)


def _project(listed: list[Any], limit: int) -> tuple[list[Torrent], str | None]:
    """The torrents shown, and the note if they are hidden. Runs in a worker thread: the declaring
    and the masking are CPU work that no other request waits for (#352)."""
    deadline = _now() + DEADLINE
    shown_items = [i for i in listed[:limit] if isinstance(i, dict)]
    declared: masker.Declared | None = None
    if not any(
        isinstance(v, str) and len(v) > MAX_NAME
        for i in shown_items
        for v in (i.get("name"), i.get("category"))
    ):
        declared = _declared(listed, MAX_DECLARED, deadline=deadline)
    shown: list[Torrent] = []
    if declared is not None:
        try:
            # The build is one step, and the first of the texts would make it: it is made and
            # timed here.
            declared.masker(frozenset(), current_held())
            for i in shown_items:
                _check(deadline)
                shown.append(_torrent(i, declared))
            _check(deadline)
        except _Late:
            declared = None
    if declared is None:
        shown = [_torrent(i, None) for i in shown_items]
    note = _OVER.format(cap=f"{MAX_DECLARED:,}", seconds=f"{DEADLINE:g}")
    return shown, note if declared is None else None


async def torrents(context: ToolContext, arguments: TorrentsInput) -> Torrents:
    instance = choose_instance(context, KIND, arguments.instance)
    # One more than asked for tells whether some were left, without reading every torrent.
    query: dict[str, str | int] = {"filter": arguments.filter.value, "limit": arguments.limit + 1}
    if arguments.category is not None:
        query["category"] = arguments.category
    unfiltered = arguments.filter is TorrentFilter.ALL and arguments.category is None
    client = context.client(instance)  # one client, so one login, for both reads
    try:
        listed = as_list(await get_json(client, "torrents", query=query), KIND, instance)
        counted = await get_json(client, "count") if unfiltered else None
    finally:
        await client.aclose()
    # The thread runs in a copy of this task's context, so it sees the values held for the call,
    # and a user name it notes is noted in the same set (#300).
    projected, note = await masking(POOL, _project, listed, arguments.limit)
    return Torrents(
        instance=instance,
        total=whole(counted),
        returned=len(projected),
        truncated=len(listed) > arguments.limit,
        items=projected,
        note=note,
    )


# --- qbittorrent_categories -----------------------------------------------------------------------


class Categories(ToolOutput):
    instance: str
    categories: list[str]

    def text(self) -> str:
        return f"{KIND} {self.instance}: {len(self.categories)} categories\n" + "\n".join(
            self.categories
        )


async def categories(context: ToolContext, arguments: InstanceInput) -> Categories:
    instance = choose_instance(context, KIND, arguments.instance)
    data = await read(context, instance, "categories")
    if not isinstance(data, dict):
        raise unexpected(KIND, instance)
    nothing = masker.Declared()
    names = (text(KIND, "category.name", name, declared=nothing) for name in sorted(data))
    return Categories(instance=instance, categories=[n for n in names if n is not None])


TOOLS: Final = (
    ToolSpec(
        name="qbittorrent_transfer",
        title="qBittorrent transfer",
        description=(
            "qBittorrent's connection status, current speeds, session totals, limits and DHT nodes."
        ),
        service=KIND,
        input_model=InstanceInput,
        output_model=Transfer,
        run=transfer,
        requests=("transfer",),
    ),
    ToolSpec(
        name="qbittorrent_torrents",
        title="qBittorrent torrents",
        description=(
            "Torrents, newest first: name, category, state, progress, ratio, size, seeding time, "
            "times and the tracker's host. The total is given only without a filter or category. "
            "Never a tracker URL, magnet link, hash or path. An answer that is more than one call "
            "can mask (many or long tracker values, a name or URL that is too long, or over 10 "
            "seconds of work) hides every name, category and host, and says so in `note`."
        ),
        service=KIND,
        input_model=TorrentsInput,
        output_model=Torrents,
        run=torrents,
        requests=("torrents", "count"),
    ),
    ToolSpec(
        name="qbittorrent_categories",
        title="qBittorrent categories",
        description="qBittorrent's category names. Never their save paths.",
        service=KIND,
        input_model=InstanceInput,
        output_model=Categories,
        run=categories,
        requests=("categories",),
    ),
)

QBITTORRENT: Final = ServiceKind(
    values=frozenset(
        {ValueKind.ADDRESS, ValueKind.EMAIL, ValueKind.USER_NAME, ValueKind.TRACKER_NAME}
    ),
    schema=SCHEMA,
    request_list=REQUESTS,
    probe=probe,
    probe_requests=("version",),
    tools=TOOLS,
    login=LOGIN,
    headers=headers,
)

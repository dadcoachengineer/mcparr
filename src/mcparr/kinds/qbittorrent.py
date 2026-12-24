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

Seeding goals (#453) come from the same ``torrents/info`` answer, with no request of their own:
``max_ratio``, ``max_seeding_time`` (minutes) and ``max_inactive_seeding_time`` (minutes) are the
limits that apply to a torrent, -1 meaning none (``docs/services.md`` gives the source). Nothing
here changes, stops or removes a torrent, and qBittorrent is asked nothing it was not before.

Text in a torrent list goes through the shared masker (:mod:`mcparr.safety.masker`, #333), by the
code the torrent clients share (:mod:`mcparr.kinds.torrents`, where its limits are described):
qBittorrent gives it each torrent's ``tracker`` and every ``tr=`` of its ``magnet_uri``, with the
user name of each tracker URL declared as a ``user_name``.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import math
import re
import secrets
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from datetime import UTC, datetime
from enum import StrEnum
from functools import lru_cache
from typing import Any, Final

import anyio
from pydantic import Field

from mcparr.config import KindSchema
from mcparr.kinds import torrents as tq
from mcparr.kinds.base import Probe, ServiceKind, clean_version
from mcparr.kinds.common import (
    InstanceInput,
    PagedInput,
    as_dict,
    as_list,
    choose_instance,
    flag,
    get_json,
    masking,
    number,
    read,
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
from mcparr.safety.urls import Budget
from mcparr.tools.registry import ToolContext, ToolOutput, ToolSpec

KIND: Final = "qbittorrent"
_COOKIE_NAME: Final = re.compile(r"SID|QBT_SID_[0-9]{1,5}")
_COOKIE_VALUE: Final = re.compile(r"[A-Za-z0-9+/=_.-]{1,256}")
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
    past_goal: bool = Field(
        default=False,
        description=(
            "Only torrents past their goal (goal.status reached). qBittorrent cannot filter by "
            "goal, so every torrent that matches the other arguments is read and the first "
            "`limit` that are past their goal are shown; `total` is not given."
        ),
    )


class Torrent(tq.Torrent):
    """A torrent with its seeding goal (see :class:`mcparr.kinds.torrents.Goal`)."""

    goal: tq.Goal


class Torrents(tq.Torrents):
    """A page of torrents. ``total`` is known only when no filter, category or ``past_goal`` was
    asked for: qBittorrent counts every torrent, and a filtered count would mean reading them all.
    Each torrent's ``goal`` gives its limits (ratio, seeding time and inactive time, null told from
    "no limit"), how much of its goal it has reached and which limit is nearest. A torrent that a
    tool such as qbit_manage holds at "no limit" until its own rules are met has no goal here.
    ``note`` says why every name, category and tracker host is hidden, when the answer holds more
    tracker values than one call can mask (:data:`MAX_DECLARED`)."""

    kind = KIND
    # The shared page's items are its own ``Torrent``: this one adds ``goal``. The registry wants
    # a ``list`` here, which mypy takes as invariant, so the narrowing is allowed.
    items: list[Torrent]  # type: ignore[assignment]

    def detail(self, torrent: tq.Torrent) -> str:
        return tq.goal_line(torrent.goal) if isinstance(torrent, Torrent) else ""


def _tracker_urls(item: Mapping[str, Any], budget: Budget) -> Iterator[str]:
    """The tracker URLs of one torrent: its ``tracker`` and every ``tr=`` of its magnet link
    (:func:`mcparr.kinds.torrents.magnet_trackers`)."""
    tracker = item.get("tracker")
    if isinstance(tracker, str):
        yield tracker
    magnet = item.get("magnet_uri")
    if isinstance(magnet, str):
        yield from tq.magnet_trackers(magnet, budget)


POOL: Final = anyio.CapacityLimiter(2)  # the threads that declare and mask (#352)


def _declared(
    listed: Iterable[Any], cap: int, *, scan: int | None = None, deadline: float = math.inf
) -> masker.Declared | None:
    """The sensitive values of every tracker URL of every torrent in the answer, the one read past
    the limit too (:func:`mcparr.kinds.torrents.declare`)."""
    return tq.declare(listed, cap, _tracker_urls, scan=scan, deadline=deadline)


# What a torrent's ``state`` says of where it is. A finished torrent is one whose wanted files are
# all downloaded (libtorrent's ``finished`` or ``seeding``), and only those, unless forced, have
# their limits checked (``processShareLimits`` in 4.6.7, ``processTorrentShareLimits`` in 5.3.1).
# A torrent that is being checked or moved, or has an error or missing files, shows a state that
# does not say whether it is finished, so it is not guessed.
_SEEDING_STATES: Final = frozenset({"uploading", "stalledUP", "queuedUP", "pausedUP", "stoppedUP"})
_DOWNLOADING_STATES: Final = frozenset(
    {
        "downloading",
        "metaDL",
        "forcedMetaDL",
        "stalledDL",
        "queuedDL",
        "pausedDL",
        "stoppedDL",
        "forcedDL",
    }
)
_MODES: Final[Mapping[str, tq.GoalMode]] = {"MatchAny": "any", "MatchAll": "all"}
_ACTIONS: Final[Mapping[str, tq.GoalAction]] = {
    "Stop": "stop",
    "Remove": "remove",
    "RemoveWithContent": "remove_with_content",
    "EnableSuperSeeding": "super_seeding",
}
_MINUTE: Final = 60


def _now() -> float:
    return time.time()


def _phase(state: object) -> tq.Phase:
    if state == "forcedUP":
        return "forced"
    if state in _SEEDING_STATES:
        return "seeding"
    if state in _DOWNLOADING_STATES:
        return "downloading"
    return "unchecked"


def _mode(item: Mapping[str, Any]) -> tq.GoalMode | None:
    """Match any (the first limit met) or all. Up to 4.6.7 there is no such field and the first
    limit met is the goal; where the field is there and not one of the two known words, none."""
    if "share_limits_mode" not in item:
        return "any"
    mode = item.get("share_limits_mode")
    return _MODES.get(mode) if isinstance(mode, str) else None


def _action(item: Mapping[str, Any]) -> tq.GoalAction | None:
    """What qBittorrent does at the goal: in a list that says so (5.x), else null, since up to
    4.6.7 it is a global setting that only ``app/preferences`` holds, which is not on the list."""
    action = item.get("share_limit_action")
    return _ACTIONS.get(action) if isinstance(action, str) else None


def _goal(item: Mapping[str, Any], now: float) -> tq.Goal:
    """A torrent's goal from the fields ``torrents/info`` gives: ``max_ratio``,
    ``max_seeding_time`` and ``max_inactive_seeding_time`` (minutes, the limit that applies, the
    global or category one where the torrent has none of its own), against ``ratio``,
    ``seeding_time`` (seconds) and the time since ``last_activity``."""
    ratio = number(item.get("ratio"))
    if ratio is not None and ratio == -1:
        ratio = math.inf  # 5.x writes an infinite ratio (uploaded, nothing downloaded) as -1
    elif ratio is not None and ratio < 0:
        ratio = None
    seeding = whole(item.get("seeding_time"))
    last = whole(item.get("last_activity"))
    return tq.assess(
        _phase(item.get("state")),
        mode=_mode(item),
        action=_action(item),
        ratio=(tq.read_limit(item.get("max_ratio")), ratio),
        seeding_time=(
            tq.read_limit(item.get("max_seeding_time"), seconds_per_unit=_MINUTE),
            seeding if seeding is not None and seeding >= 0 else None,
        ),
        inactive_time=(
            tq.read_limit(item.get("max_inactive_seeding_time"), seconds_per_unit=_MINUTE),
            max(int(now) - last, 0) if last is not None and _EARLIEST <= last <= _LATEST else None,
        ),
    )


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
        tracker=tq.tracker_host(KIND, item.get("tracker"), declared),
        private=flag(item.get("private")),
        goal=_goal(item, _now()),
    )


def _text(field: str, value: object, declared: masker.Declared | None) -> str | None:
    return tq.field(KIND, field, value, declared)


def _project(
    listed: list[Any], limit: int, keep: Callable[[Mapping[str, Any]], bool] | None = None
) -> tuple[list[Torrent], str | None]:
    """The torrents shown, and the note if they are hidden (:func:`mcparr.kinds.torrents.project`).
    Runs in a worker thread."""
    return tq.project(
        KIND,
        listed,
        limit,
        urls=_tracker_urls,
        build=_torrent,
        texts=lambda item: (item.get("name"), item.get("category")),
        keep=keep,
    )


def _project_past_goal(listed: list[Any], limit: int) -> tuple[list[Torrent], str | None, int]:
    """:func:`_project` for only the torrents past their goal, and how many there are in all.
    Runs in a worker thread."""
    now = _now()
    reached = {id(i): _goal(i, now).status == "reached" for i in listed if isinstance(i, dict)}
    shown, note = _project(listed, limit, lambda item: reached.get(id(item), False))
    return shown, note, sum(reached.values())


async def torrents(context: ToolContext, arguments: TorrentsInput) -> Torrents:
    instance = choose_instance(context, KIND, arguments.instance)
    # One more than asked for tells whether some were left, without reading every torrent. To pick
    # those past their goal every torrent is read, so no limit is sent.
    query: dict[str, str | int] = {"filter": arguments.filter.value}
    if not arguments.past_goal:
        query["limit"] = arguments.limit + 1
    if arguments.category is not None:
        query["category"] = arguments.category
    unfiltered = (
        arguments.filter is TorrentFilter.ALL
        and arguments.category is None
        and not arguments.past_goal
    )
    client = context.client(instance)  # one client, so one login, for both reads
    try:
        listed = as_list(await get_json(client, "torrents", query=query), KIND, instance)
        counted = await get_json(client, "count") if unfiltered else None
    finally:
        await client.aclose()
    # The thread runs in a copy of this task's context, so it sees the values held for the call,
    # and a user name it notes is noted in the same set (#300).
    matched: int | None = None
    if arguments.past_goal:
        projected, note, matched = await masking(POOL, _project_past_goal, listed, arguments.limit)
    else:
        projected, note = await masking(POOL, _project, listed, arguments.limit)
    return Torrents(
        instance=instance,
        total=whole(counted),
        returned=len(projected),
        truncated=(matched if matched is not None else len(listed)) > arguments.limit,
        items=projected,
        note=note,
    )


# --- qbittorrent_categories -----------------------------------------------------------------------


class Categories(tq.CategoryUsage):
    """qBittorrent's category names (``categories``), and for all torrents together (``overall``)
    and for each category (``by_category``, "no category" its own entry, largest first) how many
    torrents there are and their size in bytes, split into goal reached, goal not reached yet, no
    goal, still downloading (not finished) and not checked. A torrent counts once, in its own
    category exactly: a subcategory (``tv/4k``) is not added to its parent (``tv``). Sizes are
    qBittorrent's ``size``, the files chosen for download, and ``completed`` is what of that is
    downloaded. The sizes are an upper bound (``caution``). A torrent that a tool such as
    qbit_manage holds at "no limit" until its own rules are met has no goal here, so it is counted
    under ``no_goal``."""

    kind = KIND


def _row(item: Mapping[str, Any], now: float) -> tq.Row:
    category = item.get("category")
    return tq.Row(
        category=category if isinstance(category, str) and category else None,
        status=_goal(item, now).status,
        size=whole(item.get("size")),
        completed=whole(item.get("completed")),
        files=tq.files_key(item.get("content_path"), item.get("name"), item.get("size")),
    )


def _usage(
    categories: Mapping[str, Any], listed: list[Any], now: float
) -> tuple[tq.Usage, list[tq.Usage], int, int]:
    """The usage of every torrent and of each category, and how many entries were not torrents.
    Runs in a worker thread, as the torrent list does."""
    rows = [_row(item, now) for item in listed if isinstance(item, dict)]
    overall, by_category, not_shown = tq.usage_of(
        rows,
        (name for name in categories if isinstance(name, str)),
        lambda name: next(iter(tq.category_names(KIND, [name])), None),
    )
    return overall, by_category, not_shown, len(listed) - len(rows)


async def categories(context: ToolContext, arguments: InstanceInput) -> Categories:
    instance = choose_instance(context, KIND, arguments.instance)
    client = context.client(instance)  # one client, so one login, for both reads
    try:
        data = await get_json(client, "categories")
        # Every torrent, with no filter or limit: the sizes are of all of them.
        listed = as_list(await get_json(client, "torrents"), KIND, instance)
    finally:
        await client.aclose()
    if not isinstance(data, dict):
        raise unexpected(KIND, instance)
    overall, by_category, not_shown, unreadable = await masking(POOL, _usage, data, listed, _now())
    return Categories(
        instance=instance,
        categories=tq.category_names(KIND, sorted(data)),
        overall=overall,
        by_category=by_category,
        categories_not_shown=not_shown,
        unreadable=unreadable,
        caution=tq.CAUTION,
    )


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
            "times and the tracker's host, and each one's goal: its ratio, seeding time and "
            "inactive time limits (no limit told from not known), how much of the goal is reached "
            'and which limit is nearest. A torrent that qbit_manage holds at "no limit" until '
            "its own rules are met has no goal in qBittorrent. `past_goal` shows only torrents "
            "past their goal. The total is given only without a filter, category or past_goal. "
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
        description=(
            "qBittorrent's category names, and for all torrents and for each category (and for "
            "no category) how many torrents there are and how much space they hold, in bytes: "
            "past their goal, short of it, with no goal, still downloading. A torrent counts "
            "once, in its own category; a subcategory is not added to its parent. The sizes are "
            "an upper bound on what is held, never what removing would free (hard-linked and "
            "cross-seeded files count each time, snapshots and a recycle bin keep space); how "
            'many torrents share files is given. A torrent that qbit_manage holds at "no '
            'limit" until its own rules are met has no goal in qBittorrent and counts as none. '
            "Never a save path."
        ),
        service=KIND,
        input_model=InstanceInput,
        output_model=Categories,
        run=categories,
        requests=("categories", "torrents"),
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

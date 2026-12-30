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
- ``GET /api/v2/torrents/categories``: the categories;
- ``GET /api/v2/log/main``: qBittorrent's own log, as it holds it in memory (``qbittorrent_log``,
  #481; see :func:`log`), which reads ``torrents/info`` too, to mask its messages (#661);
- ``GET /api/v2/torrents/tags``: the tag names, for the preview of a change of tags.

Never on the list, which is for reading: anything that changes a torrent. The two changes MCParr
can make, to a torrent's category and tags, have rules of their own in
:mod:`mcparr.writes.actions.qbittorrent`, off until the owner switches them on. No tool or action
pauses, stops, resumes, deletes, rechecks or reannounces. Also never: ``app/preferences`` (which
holds credentials), search (which runs search plugins against websites), RSS, ``sync``, and
``log/peers`` (the addresses of other people's peers and why each was blocked). Never returned: a
torrent's magnet link and tracker URL (each can hold a passkey: only the tracker's host is
returned), its hash, paths, comment and creator, and a category's save path.

Seeding goals (#453) come from the same ``torrents/info`` answer, with no request of their own:
``max_ratio``, ``max_seeding_time`` (minutes) and ``max_inactive_seeding_time`` (minutes) are the
limits that apply to a torrent, -1 meaning none (``docs/services.md`` gives the source). Nothing
here changes, stops or removes a torrent.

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
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextvars import ContextVar
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from enum import StrEnum
from functools import lru_cache
from typing import Any, Final, Literal, Self

import anyio
import httpx
from pydantic import Field

from mcparr import download_code, left_out, reasons
from mcparr.config import KindSchema
from mcparr.kinds import standing as words
from mcparr.kinds import torrents as tq
from mcparr.kinds.base import Probe, ServiceKind
from mcparr.kinds.common import (
    MESSAGE_LENGTH,
    DownloadInput,
    InstanceInput,
    app_version,
    as_app_dict,
    check_cancelled,
    choose_instance,
    flag,
    get_json,
    get_response_json,
    masking,
    number,
    read,
    read_rows,
    redacted,
    text,
    unexpected,
    unfenced,
    whole,
    word,
)
from mcparr.kinds.docker import _DURATION_PATTERN, _TIME_PATTERN, since_seconds
from mcparr.kinds.servarr import NoOptions
from mcparr.masking_policy import ValueKind
from mcparr.outbound.client import Response, ResponseTooLarge, ServiceClient, ServiceError
from mcparr.outbound.login import LoginAnswerUnexpected, LoginForm, LoginRejected
from mcparr.outbound.rules import BodyKind, RequestList, RequestRule
from mcparr.safety import masker
from mcparr.safety.fence import TRUNCATION_MARKER
from mcparr.safety.markers import SENTINEL
from mcparr.safety.redact import REDACTED
from mcparr.safety.urls import Budget
from mcparr.tools.registry import (
    FREE_TEXT,
    NotFound,
    Refused,
    TooLarge,
    ToolContext,
    ToolError,
    ToolInput,
    ToolItem,
    ToolOutput,
    ToolSpec,
)

KIND: Final = "qbittorrent"
_COOKIE_NAME: Final = re.compile(r"SID|QBT_SID_[0-9]{1,5}")
_COOKIE_VALUE: Final = re.compile(r"[A-Za-z0-9+/=_.-]{1,256}")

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
        RequestRule(
            "log",
            "GET",
            "/api/v2/log/main",
            # ``normal`` is pinned off: it never leaves qBittorrent (see LEFT_OUT below).
            fixed_query={"normal": "false"},
            free_query=frozenset({"info", "warning", "critical"}),
        ),
        # For qbittorrent_change_tags alone: whether a tag it adds is a new one.
        RequestRule("tags", "GET", "/api/v2/torrents/tags"),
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
    # No session cookie: qBittorrent's own word ("Ok.") or its empty answer, when it asks for no
    # login from this address. Any other answer (a proxy's page, with HTTP 200) is not qBittorrent's
    # and is no acceptance (#515).
    if response.content.strip() not in (b"Ok.", b""):
        raise LoginAnswerUnexpected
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
        raise unexpected(KIND, client.instance) from None
    return Probe(version=app_version(version, KIND, client.instance))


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


# Every answer of ``transfer/info`` has these (qBittorrent's ``TransferController``, since 4.1).
_TRANSFER_KEYS: Final = ("connection_status", "dl_info_speed", "up_info_speed")


async def transfer(context: ToolContext, arguments: InstanceInput) -> Transfer:
    instance = choose_instance(context, KIND, arguments.instance)
    data = as_app_dict(await read(context, instance, "transfer"), KIND, instance, *_TRANSFER_KEYS)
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


class TorrentsInput(DownloadInput):
    narrows = ("download", "filter", "category", "past_goal")
    pages_by = "offset"
    offset: int = Field(default=0, ge=0, le=1_000_000, description="Torrents to skip")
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
            "`limit` that are past their goal, from the `offset`-th, are shown; `total` is not "
            "given."
        ),
    )


# qBittorrent's own state words (``state`` of ``/torrents/info``, 4.x and 5.x, whose ``stopped``
# replaced ``paused``) and the shared word for where a torrent stands
# (:mod:`mcparr.kinds.standing`).
# ``stalledUP`` is a finished torrent with nobody to upload to, which is seeding and no fault;
# ``stalledDL`` is a download nobody has the data for.
STANDING: Final[dict[str, words.Standing]] = {
    "error": "failed",
    "missingfiles": "failed",
    "uploading": "seeding",
    "forcedup": "seeding",
    "stalledup": "seeding",
    "pausedup": "paused",
    "stoppedup": "paused",
    "pauseddl": "paused",
    "stoppeddl": "paused",
    "queuedup": "queued",
    "queueddl": "queued",
    "checkingup": "checking",
    "checkingdl": "checking",
    "checkingresumedata": "checking",
    "allocating": "waiting",
    "metadl": "waiting",
    "forcedmetadl": "waiting",
    "downloading": "downloading",
    "forceddl": "downloading",
    "stalleddl": "stalled",
    "moving": "moving",
}


class Torrent(tq.Torrent):
    """A torrent with its seeding goal (see :class:`mcparr.kinds.torrents.Goal`)."""

    goal: tq.Goal


class Torrents(tq.Torrents):
    """A page of torrents. ``total`` is known only when no filter, category or ``past_goal`` was
    asked for: qBittorrent counts every torrent, and a filtered count would mean reading them all.
    Each torrent's ``goal`` gives its limits (ratio, seeding time and inactive time, null told from
    "no limit"), how much of its goal it has reached and which limit is nearest. A goal is only
    the limits set in qBittorrent, not a tracker's own rules. A limit it cannot measure says why,
    and the goal is not called reached then. A torrent that a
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


def _phase(state: object) -> tq.Phase:
    if not isinstance(state, str):
        return "unchecked"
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


# The clock the inactive time is measured by: the ``Date`` header of qBittorrent's own answer, so
# that a skew between this machine and qBittorrent's does not move it. Set by the tool for the
# worker thread that builds the answer (it runs in a copy of the call's context).
_CLOCK: Final[ContextVar[float | None]] = ContextVar("qbittorrent_clock", default=None)
_SKEW: Final = 120  # seconds the answer's Date may differ from this machine's clock
_YEAR_MINUTES: Final = 525_600  # 4.6.7 does not act on a time limit once the time is past this


def _now() -> float:
    return time.time()


def clock_of(headers: httpx.Headers) -> float | None:
    """qBittorrent's time, from the ``Date`` header of its answer (``responseserialization.cpp``
    writes it on every answer, read at 5.3.1). A proxy in front (nginx, so Nginx Proxy Manager)
    writes a ``Date`` of its own, so it is trusted only within :data:`_SKEW` seconds of this
    machine's clock: then both clocks agree, and a third would have to be wrong the same way. None
    where it is missing, not a date, has no zone, or is further off, so that nothing is measured
    from a clock that is not known."""
    value = headers.get("date")
    if value is None or len(value) > 100:
        return None
    try:
        moment = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if moment.tzinfo is None:
        return None
    seen = moment.timestamp()
    return seen if abs(seen - _now()) <= _SKEW else None


def _goal(item: Mapping[str, Any], clock: float | None) -> tq.Goal:
    """A torrent's goal from the fields ``torrents/info`` gives: ``max_ratio``,
    ``max_seeding_time`` and ``max_inactive_seeding_time`` (minutes, the limit that applies, the
    global or category one where the torrent has none of its own), against ``ratio``,
    ``seeding_time`` (seconds) and the time since ``last_activity`` at qBittorrent's ``clock``.

    "Reached" is said only where qBittorrent itself would act. So a value that qBittorrent would
    not compare, or that this tool cannot measure, is left unmeasured with its reason:

    - a ratio of -1 (5.x writes an infinite one so, but nothing here tells it from another);
    - an inactive limit of a torrent that was never active: qBittorrent then writes the time it
      was added as ``last_activity`` and its own check never meets the limit;
    - a time past 525,600 minutes where the list has no ``share_limit_action`` (4.6.7, whose
      check ignores such a time; 5.3.1 does not);
    - an inactive time with no clock, or a last activity after it.
    """
    four = "share_limit_action" not in item
    ratio = number(item.get("ratio"))
    ratio_now: float | tq.Unmeasured | None = ratio
    if ratio is not None and ratio < 0:
        ratio_now = "ratio_unknown"
    seeding = whole(item.get("seeding_time"))
    seeding_now: float | tq.Unmeasured | None = None
    if seeding is not None and seeding >= 0:
        seeding_now = "over_a_year" if four and seeding // _MINUTE >= _YEAR_MINUTES else seeding
    last = tq.real_seconds(item.get("last_activity"))
    added = tq.real_seconds(item.get("added_on"))
    inactive_now: float | tq.Unmeasured | None = None
    if last is not None:
        if added is None:
            inactive_now = None
        elif last <= added:
            inactive_now = "never_active"
        elif clock is None or last > clock:
            inactive_now = "no_clock"
        else:
            # Less the most the two clocks may differ, so that a difference never makes a goal
            # reached too early.
            idle = max(int(clock) - last - _SKEW, 0)
            inactive_now = "over_a_year" if four and idle // _MINUTE >= _YEAR_MINUTES else idle
    return tq.assess(
        _phase(item.get("state")),
        mode=_mode(item),
        action=_action(item),
        ratio=(tq.read_limit(item.get("max_ratio")), ratio_now),
        seeding_time=(
            tq.read_limit(item.get("max_seeding_time"), seconds_per_unit=_MINUTE),
            seeding_now,
        ),
        inactive_time=(
            tq.read_limit(item.get("max_inactive_seeding_time"), seconds_per_unit=_MINUTE),
            inactive_now,
        ),
    )


# The fields of a torrent that are read, when every torrent is read as the answer arrives: the
# rest of each (paths, hashes, comment) is dropped at once, so a library of thousands is held as
# a few hundred bytes each.
_KEEP: Final = frozenset(
    {
        "name",
        "hash",
        "category",
        "state",
        "progress",
        "ratio",
        "size",
        "completed",
        "seeding_time",
        "added_on",
        "completion_on",
        "last_activity",
        "tracker",
        "magnet_uri",
        "private",
        "content_path",
        "max_ratio",
        "max_seeding_time",
        "max_inactive_seeding_time",
        "share_limits_mode",
        "share_limit_action",
    }
)


def is_torrent(item: object) -> bool:
    """Whether an entry of the torrent list is read as a torrent: its values are declared."""
    return isinstance(item, dict) and ("hash" in item or "name" in item)


async def _read_all(
    client: ServiceClient, query: Mapping[str, str | int] | None
) -> tuple[list[dict[str, Any]], int, httpx.Headers]:
    """Every torrent, read as the answer arrives (up to 128 MiB, where a whole answer is read to
    16 MiB): its fields in :data:`_KEEP`, the number of entries that were not torrents, and the
    answer's headers."""
    kept: list[dict[str, Any]] = []
    odd = 0

    def take(item: Any) -> None:
        nonlocal odd
        if is_torrent(item):
            kept.append({k: v for k, v in item.items() if k in _KEEP})
        else:
            odd += 1

    headers = await client.send_each("torrents", take, query=query)
    if odd and not kept:  # no torrent among them: not an empty list (#540)
        raise unexpected(client.kind, client.instance)
    left_out.note(odd)
    return kept, odd, headers


def _torrent(item: Mapping[str, Any], declared: masker.Declared | None) -> Torrent:
    """One torrent; with no ``declared`` (the answer was over the cap), its name, category and
    tracker host are the redaction marker."""
    return Torrent(
        name=_text(
            "torrent.name", download_code.hide(item.get("name"), item.get("hash")), declared
        ),
        download=download_code.code(item.get("hash")),
        category=_text("torrent.category", item.get("category"), declared),
        state=word(item.get("state")),
        standing=words.from_state(item.get("state"), STANDING),
        progress=number(item.get("progress")),
        ratio=number(item.get("ratio")),
        size=whole(item.get("size")),
        seeding_time=whole(item.get("seeding_time")),
        added=tq.unix_time(item.get("added_on")),
        completed=tq.unix_time(item.get("completion_on")),
        last_activity=tq.unix_time(item.get("last_activity")),
        tracker=tq.tracker_host(KIND, item.get("tracker"), declared),
        private=flag(item.get("private")),
        goal=_goal(item, _CLOCK.get()),
    )


def _hash(item: object) -> object:
    return item.get("hash") if isinstance(item, dict) else None


def _text(field: str, value: object, declared: masker.Declared | None) -> str | None:
    return tq.field(KIND, field, value, declared)


def _project(
    listed: list[Any],
    limit: int,
    keep: Callable[[Mapping[str, Any]], bool] | None = None,
    start: int = 0,
    reads_less: tuple[bool, bool] = (True, True),
) -> tuple[list[Torrent], str | None]:
    """The torrents shown, and the note if they are hidden (:func:`mcparr.kinds.torrents.project`).
    ``reads_less`` is its ``limit_reads_less`` and ``category_reads_less``. Runs in a worker
    thread."""
    return tq.project(
        KIND,
        listed,
        limit,
        urls=_tracker_urls,
        build=_torrent,
        texts=lambda item: (item.get("name"), item.get("category")),
        keep=keep,
        start=start,
        limit_reads_less=reads_less[0],
        category_reads_less=reads_less[1],
    )


def _project_past_goal(
    listed: list[Any],
    limit: int,
    start: int,
    chosen: Callable[[Mapping[str, Any]], bool],
    reads_less: tuple[bool, bool] = (True, True),
) -> tuple[list[Torrent], str | None, int]:
    """:func:`_project` for only the torrents past their goal, and how many there are in all.
    Runs in a worker thread."""
    clock = _CLOCK.get()
    reached = {
        id(i): chosen(i) and _goal(i, clock).status == "reached"
        for i in listed
        if isinstance(i, dict)
    }
    shown, note = _project(
        listed, limit, lambda item: reached.get(id(item), False), start, reads_less
    )
    return shown, note, sum(reached.values())


async def torrents(context: ToolContext, arguments: TorrentsInput) -> Torrents:
    instance = choose_instance(context, KIND, arguments.instance)
    # One more than asked for tells whether some were left, without reading every torrent. To pick
    # those past their goal, or the one that has a download code, or to start later than the
    # first, every torrent is read, so no limit is sent, and the page is cut here. qBittorrent
    # has an ``offset`` of its own (``torrents/info``, in the WebUI API pages for 4.1 and 5.0),
    # but in the source of 5.1.2 one of the list's size or more starts again at the first
    # torrent, and a filtered list has no count to tell where its end is. So it is not sent, and
    # no page past the end repeats the first (docs/services.md).
    query: dict[str, str | int] = {"filter": arguments.filter.value}
    read_all = arguments.past_goal or arguments.download is not None or arguments.offset > 0
    if not read_all:
        query["limit"] = arguments.limit + 1
    if arguments.category is not None:
        query["category"] = arguments.category
    unfiltered = (
        arguments.filter is TorrentFilter.ALL and arguments.category is None and not read_all
    )
    client = context.client(instance)  # one client, so one login, for both reads
    try:
        if read_all:
            listed, _, headers = await _read_all(client, query)
        else:
            answer, headers = await get_response_json(client, "torrents", query=query)
            listed = read_rows(answer, KIND, instance, "hash", "name")
        counted = await get_json(client, "count") if unfiltered else None
    finally:
        await client.aclose()
    wanted = listed
    if arguments.download is not None:
        # A code can't be turned back into a hash, so the torrents are read and each one's code is
        # compared: the one that has it is the answer. The others stay in ``listed``, so that
        # their tracker values are masked in its name too (#661).
        wanted = [t for t in listed if download_code.is_for(arguments.download, _hash(t))]
    chosen = {id(t) for t in wanted}

    def is_wanted(item: Mapping[str, Any]) -> bool:
        return id(item) in chosen

    # The thread runs in a copy of this task's context, so it sees the values held for the call,
    # and a user name it notes is noted in the same set (#300); the clock goes the same way.
    matched: int | None = None
    # What would make qBittorrent's answer smaller, for the advice of a note that hides names.
    reads_less = (not read_all, arguments.category is None)
    reset = _CLOCK.set(clock_of(headers))
    try:
        if arguments.past_goal:
            projected, note, matched = await masking(
                POOL,
                _project_past_goal,
                listed,
                arguments.limit,
                arguments.offset,
                is_wanted,
                reads_less,
            )
        else:
            projected, note = await masking(
                POOL, _project, listed, arguments.limit, is_wanted, arguments.offset, reads_less
            )
    finally:
        _CLOCK.reset(reset)
    return Torrents(
        instance=instance,
        # With a download code, or past the first page, every torrent was read, so the number that
        # has it is exact.
        total=len(wanted) if read_all and not arguments.past_goal else whole(counted),
        returned=len(projected),
        truncated=(matched if matched is not None else len(wanted))
        > (arguments.offset + arguments.limit if read_all else arguments.limit),
        items=projected,
        note=note
        if arguments.download is None
        else tq.lookup_note(note, category_helps=arguments.category is None),
    )


# --- qbittorrent_categories -----------------------------------------------------------------------


class Categories(tq.CategoryUsage):
    """qBittorrent's category names (``categories``), and for all torrents together (``overall``)
    and for each category (``by_category``, "no category" its own entry, largest first) how many
    torrents there are and their size in bytes, split into goal reached, goal not reached yet, no
    goal, still downloading (not finished) and not checked. A torrent counts once, in its own
    category exactly: a subcategory (``tv/4k``) is not added to its parent (``tv``). Sizes are
    qBittorrent's ``size``, the files chosen for download, and ``completed`` is what of that is
    downloaded. The names are masked as ``qbittorrent_torrents`` masks them, with the tracker
    values of every torrent; ``note`` says so when they are all hidden instead. The sizes are an
    upper bound (``caution``). A torrent that a tool such as qbit_manage holds at "no limit" until
    its own rules are met has no goal here, so it is counted under ``no_goal``."""

    kind = KIND


def _row(item: Mapping[str, Any], clock: float | None) -> tq.Row:
    category = item.get("category")
    goal = _goal(item, clock)
    return tq.Row(
        category=category if isinstance(category, str) and category else None,
        status=goal.status,
        size=whole(item.get("size")),
        completed=whole(item.get("completed")),
        files=tq.files_key(item.get("content_path"), item.get("name"), item.get("size")),
        action=goal.action,
    )


def _usage(
    categories: Mapping[str, Any], listed: list[dict[str, Any]], clock: float | None
) -> tuple[list[str], tuple[tq.Usage, list[tq.Usage], int], str | None]:
    """The category names, the usage of every torrent and of each category, and the note if the
    names are hidden (:func:`mcparr.kinds.torrents.mask_categories`). Runs in a worker thread,
    as the torrent list does."""
    known = [name for name in categories if isinstance(name, str)]
    held = [c for item in listed if isinstance(c := item.get("category"), str) and c]
    shown, note = tq.mask_categories(KIND, [*sorted(known), *held], listed, _tracker_urls)
    usage = tq.usage_of((_row(item, clock) for item in listed), known, shown.get)
    return [n for name in sorted(known) if (n := shown[name]) is not None], usage, note


async def categories(context: ToolContext, arguments: InstanceInput) -> Categories:
    instance = choose_instance(context, KIND, arguments.instance)
    client = context.client(instance)  # one client, so one login, for both reads
    try:
        data = await get_json(client, "categories")
        if not isinstance(data, dict):
            raise unexpected(KIND, instance)
        try:
            # Every torrent, with no filter or limit, read as it arrives: the sizes are of all.
            listed, unreadable, headers = await _read_all(client, None)
        except ResponseTooLarge:
            listed, unreadable, headers = None, 0, httpx.Headers()
    finally:
        await client.aclose()
    if listed is None:
        # More than MCParr reads: no sizes, and no name, since the values of the torrents' tracker
        # addresses are not known.
        hidden = [n for name in sorted(data) if (n := tq.field(KIND, "category.name", name, None))]
        return Categories(
            instance=instance,
            categories=hidden,
            overall=None,
            by_category=[],
            categories_not_shown=0,
            unreadable=0,
            caution=tq.CAUTION,
            sizes_note=tq.SIZES_NOT_READ,
            note=tq.NAMES_HIDDEN if hidden else None,
        )
    reset = _CLOCK.set(clock_of(headers))
    try:
        names, usage, note = await masking(POOL, _usage, data, listed, _CLOCK.get())
    finally:
        _CLOCK.reset(reset)
    return Categories(
        instance=instance,
        categories=names,
        overall=usage[0],
        by_category=usage[1],
        categories_not_shown=usage[2],
        unreadable=unreadable,
        caution=tq.CAUTION,
        note=note,
    )


# --- qbittorrent_log ------------------------------------------------------------------------------

# qBittorrent keeps its last 20,000 messages in memory, every severity together
# (``MAX_LOG_MESSAGES`` in ``src/base/logger.h``, a ``boost::circular_buffer_space_optimized``), and
# ``log/main`` answers all of them at the severities asked for: it has no limit, offset or text
# filter, so the page is cut here. The numbers of a message (``id``) count up from 0 for as long as
# the process runs and start anew with it. Read at release-4.6.7, release-5.1.2, release-5.3.0 and
# master (``src/webui/api/logcontroller.cpp``, ``src/base/logger.cpp``): the same in all four.
MEMORY_MESSAGES: Final = 20_000
# What of one message is kept to be shown (a message is shown to MESSAGE_LENGTH characters).
MAX_MESSAGE_CHARS: Final = 4096
LOG_LINES: Final = 500
# With ``contains``, one call masks and searches at most this many messages (of the 20,000), from
# the newest after ``offset``, in a worker thread: about 0.14 ms a message measured on a laptop. A
# page leads on from the place where it stopped, so no message is masked twice for one search.
SEARCH_MAX: Final = 10_000
# What holds the interpreter: none of the messages (one takes 0.1 to 0.4 ms) but the thread, which
# runs on for the interpreter's switch interval (5 ms) at a time and keeps the event loop and every
# other call waiting for it again and again. So after this much work the search sleeps for the rest.
# Measured with a small call beside a search of 10,000 messages: the loop lagged 6.8 ms on
# average and 24 ms at most, a small call took 20 ms; with 3 ms of work and 1 ms of rest, 1.3 ms
# and 3 ms, and 4 ms; the search took 1.99 s in place of 1.38 s.
SEARCH_WORK: Final = 0.003
SEARCH_REST: Final = 0.001
_TYPES: Final[Mapping[int, str]] = {2: "info", 4: "warning", 8: "critical"}
# qBittorrent's fourth severity, ``normal`` (type 1), is never asked for. It holds the everyday
# messages: a torrent added, removed or resumed, and the command line of an external program, which
# is whatever the owner wrote and can hold a secret. Masking that line by its backticks fails for
# some of qBittorrent's translations (see the docs), so it is not read at all. Other tools answer
# what the everyday messages tell.
NORMAL_TYPE: Final = 1
LEFT_OUT: Final = (
    "Everyday messages (qBittorrent's normal level) are left out, so this log is not complete."
)


class LogLevel(StrEnum):
    """The lowest severity wanted: that one and every severity above it (info, warning and
    critical). The normal severity cannot be asked for."""

    INFO = "info"
    WARNING = "warning"
    CRITICAL = "critical"


_ORDER: Final = (LogLevel.INFO, LogLevel.WARNING, LogLevel.CRITICAL)


def _levels(floor: LogLevel) -> dict[str, bool]:
    """The three switches of ``log/main`` a request may set, for a lowest severity. ``normal`` is
    fixed off by the request rule."""
    at = _ORDER.index(floor)
    return {level.value: _ORDER.index(level) >= at for level in _ORDER}


class LogInput(InstanceInput):
    narrows = ("contains",)
    pages_by = "offset"
    level: LogLevel = Field(
        default=LogLevel.WARNING,
        description="The lowest severity to read, and every one above it: critical, warning "
        "(the default: warnings and critical messages, which hold what went wrong), info (adds "
        "what qBittorrent reports of itself, such as the address and port it listens on). "
        "Everyday messages (normal) cannot be read",
    )
    limit: int = Field(
        default=100,
        ge=1,
        le=LOG_LINES,
        description="How many of the newest messages to read, at that severity and since the "
        "time asked for. With contains, how many of the matches",
    )
    offset: int = Field(
        default=0,
        ge=0,
        le=MEMORY_MESSAGES - 1,
        description="Newest messages to skip (with contains too: messages, not matches), to read "
        "older ones: the next_offset of an answer, the place where the last page stopped. The "
        "log grows between two calls, so a newer message shifts the rest and one may come "
        "twice (its id says)",
    )
    since: str | None = Field(
        default=None,
        max_length=40,
        pattern=f"^(?:{_DURATION_PATTERN}|{_TIME_PATTERN})$",
        description="Only messages from this time on: a duration back from now (90s, 30m, 2h, 1d, "
        "1h30m; at most 366 days) or a time with its zone (2026-12-24T06:00:00Z)",
    )
    contains: str | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        json_schema_extra={FREE_TEXT: True},
        description="Only the messages whose text, as it is shown here, holds this text, in any "
        "letter case: from the newest after `offset` on, at most 10,000 messages at that severity "
        "and since the time asked for are searched in one call, to the `limit`-th match, and "
        "`searched` says how many were. `next_offset` leads on. A plain text, no pattern. A "
        "value that is hidden can't be found by it: [REDACTED] can",
    )


class LogMessage(ToolItem):
    id: int = Field(description="qBittorrent's number of the message: counts up while it runs")
    time: str | None
    level: Literal["info", "warning", "critical"] | None
    text: str | None


class Log(ToolOutput):
    """qBittorrent's own log as it holds it in memory (its last 20,000 messages, every severity
    together), which is not its log file: it starts anew each time qBittorrent restarts, and
    older messages are dropped as new ones come. Oldest first. Only the severities from `level`
    up are read. Tracker announce errors are not written to it: a torrent's tracker list holds
    them, and MCParr does not read it, since a tracker's address holds a passkey. A user name
    tried at a failed WebAPI login is never shown. The command line of an external program is
    hidden where qBittorrent writes it between backticks, as a second guard: it is a message of the
    `normal` level, which is never read, so everyday messages (a torrent added, removed or
    resumed) are left out and the log is not complete. Each message is masked with the tracker
    values of every torrent qBittorrent has now, as ``qbittorrent_torrents`` masks a name; ``note``
    says so where every text is hidden instead. A torrent removed since its message was written
    has left no values to hide."""

    cut_field = "lines"
    newest_last = True
    counts_offset_rows = True

    instance: str
    level: LogLevel
    lines: list[LogMessage] = Field(description="Oldest first")
    truncated: bool = Field(description="True if older messages are not shown, to fit the result")
    offset: int = Field(
        default=0,
        exclude_if=lambda value: value == 0,
        description="The newest messages that were skipped: the `offset` asked for",
    )
    messages: int = Field(
        description="How many messages qBittorrent holds now at this severity and since the "
        "time asked for: the whole count, exact for this moment, not only the page"
    )
    next_offset: int | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="The `offset` to ask with to read on, to the messages older than these; "
        "absent when there are none",
    )
    since: str | None = Field(description="The time since was read as, in UTC, to the second")
    searched: int | None = Field(
        description="With contains, how many messages were masked and searched in this call, the "
        "newest first after `offset` (at most 10,000, to the last match of the page). Null "
        "without it"
    )
    search_stopped: Literal["page", "bound", "time"] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Why the call stopped before the oldest message, where it says so: with "
        "contains `page` (the page was full) or `bound` (a call searches at most 10,000 "
        "messages), and with it or without `time` (masking the messages took too long). The older "
        "messages are then not searched or read yet: `next_offset` leads on. Absent otherwise",
    )
    note: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="About the torrent list, whose tracker values the messages are masked with: "
        "why every message's text is hidden, when it could not be read or used, or how many of "
        "its entries could not be read",
    )
    places: list[int] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Internal, and never in an answer: with contains, how far from the newest "
        "message read (0) each message returned stood, so that a cut leads on from the right one",
    )
    # Dropped from the answer last, so the size check still counts it (as docker_logs does).
    hidden_fields = ("places",)
    memory_note: str = Field(
        description="What this log is: qBittorrent's memory of it, not its log file"
    )

    def first(self, count: int) -> Self:
        """The newest ``count`` messages: ``next_offset`` leads on from the oldest of them, so that
        every message cut is read again, none skipped. With a search the messages between matches
        were searched, so the place of each (``places``) says where to lead on from."""
        shorter = super().first(count)
        every = self.places
        if every is None or len(every) != len(self.lines):
            every = list(range(len(self.lines) - 1, -1, -1))
        ranks = every[-count:] if count > 0 else []
        return shorter.model_copy(
            update={
                "next_offset": self.offset + ranks[0] + 1 if ranks else None,
                "places": ranks if self.places is not None else None,
            }
        )

    def offset_rows_total(self) -> int | None:
        # ``messages`` is exact and counts what ``offset`` counts. With a search, how many older
        # messages match is not known, so a cut claims none.
        return self.messages if self.searched is None else None

    def past_end_note(self, arguments: ToolInput) -> str | None:
        # ``messages`` is exact and counts what ``offset`` counts, a search or not (#599).
        if self.offset <= 0 or self.lines or self.offset < self.messages:
            return None
        since = f", since {self.since}" if self.since else ""
        return (
            f"No message is at offset={self.offset} or after: there are {self.messages} at "
            f"{self.level.value} and above{since}."
        )

    def read_on_unsure(self) -> bool:
        # ``messages`` is exact, so a page of a plain read that has an older one says so. A search
        # stops at its last match, so the next page may hold none.
        return self.next_offset is not None and self.searched is not None

    def unsure_words(self) -> str:
        return "the next page may hold no match"

    def text(self) -> str:
        what = "matching messages" if self.searched is not None else "messages"
        head = f"{KIND} {self.instance}: {len(self.lines)} {what} of {self.messages} at "
        head += f"{self.level.value} and above"
        if self.since:
            head += f", since {self.since}"
        if self.offset:
            head += f", after the newest {self.offset}"
        if self.searched is not None:
            head += f", {self.searched} searched"
        if self.truncated:
            head += " (older messages not shown)"
        body = [f"{m.time or '?'} {m.level or '-'}: {m.text or ''}" for m in self.lines]
        return "\n".join([head, *self.own_notes(), *body])

    def own_notes(self) -> list[str]:
        notes = [self.memory_note, LEFT_OUT]
        if self.note is not None:
            notes.append(self.note)
        if self.search_stopped == "time":
            done = self.searched if self.searched is not None else len(self.lines)
            newest = "message" if done == 1 else f"{done:,} messages"
            notes.append(
                f"Stopped after the newest {newest}: masking took too long. The older ones are "
                "not read yet: `next_offset` leads on."
            )
        elif self.search_stopped == "page":
            notes.append(
                f"Searched {self.searched:,} messages, the newest after the offset, and stopped "
                "there because the page was full: the older ones are not searched yet."
            )
        elif self.search_stopped == "bound":
            notes.append(
                f"Searched {self.searched:,} messages, the newest after the offset: the most one "
                "call searches. The older ones are not searched yet. Raise `level` or set "
                "`since` to leave fewer to search."
            )
        return notes


MEMORY_NOTE: Final = (
    "This is qBittorrent's memory of its log, its last "
    f"{MEMORY_MESSAGES:,} messages, and not its log file: it starts anew when qBittorrent "
    "restarts, so a message from before a restart is gone."
)

LINES_HIDDEN: Final = (
    "Every message's text is hidden: the torrent list is more than MCParr reads or can mask in "
    "one call, or took too long, and a message masked with only some of its tracker values could "
    "show the rest."
)
LINES_UNREAD: Final = (
    "Every message's text is hidden: MCParr could not read the torrent list, whose tracker values "
    "it masks the messages with."
)


def _skipped(torrents: int) -> str | None:
    """The note on entries of the torrent list that could not be read, so hide nothing."""
    if not torrents:
        return None
    entries = "1 entry" if torrents == 1 else f"{torrents:,} entries"
    return (
        f"Left out of the torrent list: {entries} that could not be read as a torrent, so any "
        "tracker values there are not hidden in the messages."
    )


# An address as it stands in a message: a marker the masker put in its place, an IPv4 address, or an
# IPv6 one (also the IPv4-mapped form Qt writes, ``::ffff:198.51.100.7``) with an optional zone.
_ADDRESS: Final = (
    r"(?:\[REDACTED[^\]]*\]|\d{1,3}(?:\.\d{1,3}){3}|[0-9A-Fa-f.]*:[0-9A-Fa-f:.]+(?:%[\w.-]+)?)"
)
# What stands between two fields of a sentence: white space and the comma, semicolon and enumeration
# comma of English, Chinese, Japanese, Arabic and Persian.
_SEPARATOR: Final = r"[\s,\uff0c;\uff1b\u060c\u061b\u3001]+"
# A failed WebAPI login names the address it came from and, last, the user name that was tried
# (``WebAPI login failure. Reason: ..., IP: %2, username: %3``). That name is whatever was typed
# into the field, a password put there by mistake as likely as a user name, and it is in no held
# set. In each of the 48 translations of the two sentences that qBittorrent 5.1.2 ships it is the
# last argument, after the address, a separator and a short label with a colon, in the sentence's
# own language. So the rule is that, and not the English words: the address, a separator, a label
# that starts with a letter and holds no digit, a colon, and what follows to the end.
_TRIED_NAME: Final = re.compile(
    rf"(?P<head>{_ADDRESS}{_SEPARATOR}[^\W\d_][^\d:\uff1a,;\[\]]{{1,39}}[:\uff1a]\s*)(?P<tried>.+)\Z",
    re.DOTALL,
)
_LOGIN_FAILURE: Final = re.compile(
    r"(?P<head>WebAPI login failure\..*?, username: )(?P<tried>.+)\Z", re.DOTALL
)


# What follows the address in a line that fails to bind (``Unable to bind to IP: %1, port: %2.
# Reason: %3``, the web interface's and the embedded tracker's): a port, a stop (Japanese puts a
# word after the port first, Norwegian has a comma), a label of its own with a colon, and the
# reason. The login rule above fits it too, since it ends in a label, so this says which lines it
# is not: they answer "why can't it listen". A name typed into a failed login has this form only
# if somebody typed it so.
_BIND_TAIL: Final = re.compile(
    r"\d{1,5}[^\d:\uff1a]{0,60}?[.,;\u3002\uff0c\uff0e\u06d4\u0964]\s*[^\W\d_][^\d:\uff1a]{0,39}[:\uff1a]\s*\S.*\Z",
    re.DOTALL,
)


def _is_bind(masked: str, found: re.Match[str]) -> bool:
    """True if what ``_TRIED_NAME`` found is a failure to bind, not a failed login. By its build:
    the tail has the form of :data:`_BIND_TAIL`, and no digit stands before the address. A failed
    login (not a banned one) says its attempt count there, in every translation; a bind line
    says nothing with a digit. So a typed name shaped like a bind line is hidden in the first
    form, in any language, and in the English second form (the first rule); it shows only in
    the translated second form, which a typed name has to match in full to be shown."""
    if re.search(r"\d", masked[: found.start("head")]):
        return False
    return _BIND_TAIL.match(found["tried"]) is not None


def _after_masking(masked: str) -> str:
    """A pass over a message the masker has read, which may only put a marker in place of a run.

    - The user name tried at a failed WebAPI login (see :data:`_TRIED_NAME`), not the port and
      the reason of a line that fails to bind (:func:`_is_bind`).
    - A command line, as a second guard. qBittorrent logs the command of an external program at
      its ``normal`` level (``Running external program. Torrent: "x". Command: `...` ``, and its
      failure), which is never read, so it cannot reach here. A version may log it at another
      level, and it is whatever the owner wrote: a token or a password after ``-p``, or in a
      variable before the program's name, which no pattern can tell. So what stands between the
      first backtick and the last is hidden (the backticks kept), or all to the end if there is
      one only (a cut line). The words around it show: a warning that names a program in
      backticks (``Failed to find `python3` executable``) keeps its path.
    """
    for rule in (_LOGIN_FAILURE, _TRIED_NAME):
        found = rule.search(masked)
        if found is not None and not (rule is _TRIED_NAME and _is_bind(masked, found)):
            masked = masked[: found.start("tried")] + REDACTED
            break
    first = masked.find("`")
    if first >= 0:
        last = masked.rfind("`")
        if last > first:
            return masked[: first + 1] + REDACTED + masked[last:]
        return masked[: first + 1] + REDACTED
    return masked


def _searchable(shown: str | None) -> str:
    """The text of a message as an assistant reads it, for a search: the masked text, escapes
    undone, the cut notice and a marker's number left out, in one letter case. Never raw text."""
    plain = unfenced(shown).replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
    plain = plain.removesuffix(TRUNCATION_MARKER)
    plain = SENTINEL.sub(
        lambda m: REDACTED if m.group(2) == "^" else f"[REDACTED-{m.group(1)}]", plain
    )
    return plain.casefold()


def _message(item: Mapping[str, Any], declared: masker.Declared | None) -> LogMessage:
    """One message; with no ``declared`` (the torrents' values are not known), its text is the
    redaction marker."""
    raw = str(item.get("message", ""))
    if declared is None:
        shown = redacted(KIND, "log.line", raw)
    else:
        shown = text(
            KIND,
            "log.line",
            raw[:MAX_MESSAGE_CHARS],
            max_length=MESSAGE_LENGTH,
            declared=declared,
            then=_after_masking,
            # A value that MCParr's own cut left 2 characters or more of is masked; at most
            # 1 character of it can show.
            edge="end" if len(raw) > MAX_MESSAGE_CHARS else None,
            edge_least=2,
        )
    return LogMessage(
        id=int(item["id"]),
        time=tq.unix_time(item.get("timestamp")),
        level=_TYPES.get(item["type"]),  # type: ignore[arg-type]
        text=shown,
    )


def _window(
    kept: Sequence[Mapping[str, Any]],
    offset: int,
    limit: int,
    contains: str | None,
    torrents: list[dict[str, Any]] | None,
) -> tuple[
    list[LogMessage],
    list[int] | None,
    int,
    bool,
    int | None,
    Literal["page", "bound", "time"] | None,
    bool,
]:
    """The page, oldest first and masked: the ``limit`` newest of ``kept`` after the ``offset``
    newest. Also, with ``contains``, the place of each message from the newest read; how many
    messages were read (all of them for a plain page, and for a search, up to its last match, at
    most :data:`SEARCH_MAX`); whether an older one is left; how many a search searched (None
    without one); why it stopped before the oldest (``page``, ``bound`` or ``time``); and whether
    the tracker values of ``torrents`` could be used.

    Each message is masked with those values, as the torrent list masks a name (#661,
    :func:`mcparr.kinds.torrents.list_values`). With ``torrents`` None (not read), or values past
    the list's limits, every text is the redaction marker. Reading the values and masking share
    the list's :data:`~mcparr.kinds.torrents.DEADLINE`: once it is past, no further message is
    masked, and ``next_offset`` leads on from the last one that was (at least one is).

    With ``contains`` the messages are masked newest first and their shown text searched, and the
    search stops at the ``limit``-th match, so the next page, which begins after it, masks no
    message twice. Runs in a worker thread."""
    end = len(kept) - offset
    deadline = tq.deadline_from_now()
    declared = None
    if torrents is not None and end > 0:
        declared = tq.list_values(torrents, _tracker_urls, (), deadline)
    needle = None if contains is None else contains.casefold()
    count = limit if needle is None else SEARCH_MAX
    found: list[LogMessage] = []
    places: list[int] = []
    scanned = 0
    late = False
    last = time.perf_counter()
    for rank, index in enumerate(range(end - 1, max(end - 1 - count, -1), -1)):
        check_cancelled()  # a cancelled call frees its thread at the next message
        if declared is not None and rank and tq.late(deadline):
            late = True
            break
        if time.perf_counter() - last >= SEARCH_WORK:
            time.sleep(SEARCH_REST)  # others get the interpreter: see SEARCH_WORK
            last = time.perf_counter()
        scanned = rank + 1
        message = _message(kept[index], declared)
        if needle is None or needle in _searchable(message.text):
            found.append(message)
            places.append(rank)
            if len(found) == limit:
                break
    older = end - scanned > 0
    stopped: Literal["page", "bound", "time"] | None = None
    if late:
        stopped = "time"
    elif older and needle is not None:
        stopped = "page" if len(found) == limit else "bound"
    found.reverse()
    places.reverse()
    hidden = declared is None
    if needle is None:
        return found, None, scanned, older, None, stopped, hidden
    return found, places, scanned, older, scanned, stopped, hidden


async def log(context: ToolContext, arguments: LogInput) -> Log:
    """The newest ``limit`` messages of qBittorrent's log at ``level`` and above, since the time
    asked for, after the newest ``offset``. One request for the log: qBittorrent answers every
    message it holds at those severities (at most 20,000), so the count is exact, and the page is
    cut here. Where there is a message to show, one more reads every torrent for its tracker
    values (:func:`_window`)."""
    instance = choose_instance(context, KIND, arguments.instance)
    since = None if arguments.since is None else since_seconds(arguments.since, datetime.now(UTC))
    rows: list[dict[str, Any]] = []
    odd = 0

    def take(item: Any) -> None:
        nonlocal odd
        if (
            isinstance(item, dict)
            and isinstance(item.get("id"), int)
            and not isinstance(item.get("id"), bool)
            and item.get("type") in _TYPES
            and isinstance(item.get("message"), str)
        ):
            rows.append(
                {
                    "id": item["id"],
                    "type": item["type"],
                    "timestamp": item.get("timestamp"),
                    "message": item["message"][: MAX_MESSAGE_CHARS + 1],
                }
            )
        elif not (isinstance(item, dict) and item.get("type") == NORMAL_TYPE):
            odd += 1  # a normal message is left out, not odd: it was asked not to come

    wanted = {
        t
        for t, name in _TYPES.items()
        if _ORDER.index(LogLevel(name)) >= _ORDER.index(arguments.level)
    }
    torrents: list[dict[str, Any]] | None = None
    unread_torrents = 0
    unread = LINES_HIDDEN
    client = context.client(instance)  # one client, so one login, for both reads
    try:
        await client.send_each("log", take, query=_levels(arguments.level))
    except ResponseTooLarge:
        raise TooLarge(
            f"{KIND} instance {instance!r}: its log is more than MCParr reads; "
            "ask for a higher severity with `level`"
        ) from None
    except ServiceError as error:
        if error.status == 404:
            raise NotFound(
                f"{KIND} instance {instance!r}: this qBittorrent has no log route (HTTP 404); "
                "it may be too old, a proxy in front of it may pass no `log/main`, or another "
                "program may hold its web port (if qBittorrent could not open it, the reason "
                "stands in the container's log: docker_logs, if this container is on its list)"
            ) from None
        if error.status == 403:
            raise Refused(
                f"{KIND} instance {instance!r}: this login or key may not read the log (HTTP 403)"
            ) from None
        if error.code in (reasons.UNREACHABLE, reasons.TIMED_OUT) or (
            error.status is not None and error.status >= 500
        ):
            raise ServiceError(
                KIND,
                instance,
                f"{error.reason}. If qBittorrent could not open its web port (another program "
                "may hold it), it has no web interface and this log cannot be read: the reason "
                "stands in the container's log (docker_logs, if this container is on its list)",
                status=error.status,
                code=error.code,
            ) from None
        raise
    else:
        if odd and not rows:  # no message among them: not an empty log
            raise unexpected(KIND, instance)
        left_out.note(odd)
        rows = sorted((r for r in rows if r["type"] in wanted), key=lambda r: r["id"])
        if since is not None:
            # ``timestamp`` is whole seconds since the epoch in every release read, whatever its
            # comment in the controller says.
            rows = [r for r in rows if isinstance(r["timestamp"], int) and r["timestamp"] >= since]
        # The torrents are read, after the log, for their tracker values alone: a message can
        # quote a torrent's name (#661). Where they can't be, no text is shown.
        if len(rows) > arguments.offset:
            try:
                # Counted apart: the answer's "left out" line would read as of log messages.
                with left_out.counting():
                    torrents, unread_torrents, _ = await _read_all(client, None)
            except ResponseTooLarge:
                pass
            except (ServiceError, ToolError):
                unread = LINES_UNREAD
    finally:
        await client.aclose()
    messages, places, read, older, searched, stopped, hidden = await masking(
        POOL, _window, rows, arguments.offset, arguments.limit, arguments.contains, torrents
    )
    return Log(
        instance=instance,
        level=arguments.level,
        lines=messages,
        truncated=False,
        offset=arguments.offset,
        messages=len(rows),
        next_offset=arguments.offset + read if older else None,
        since=None
        if since is None
        else datetime.fromtimestamp(since, tz=UTC).isoformat().replace("+00:00", "Z"),
        searched=searched,
        search_stopped=stopped,
        # Also where a search finds nothing.
        note=(unread if hidden else _skipped(unread_torrents)) if read else None,
        places=places,
        memory_note=MEMORY_NOTE,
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
            "Torrents, newest first: name, category, state (qBittorrent's own word) and "
            "standing (the same words as the other download clients: queued behind a limit, "
            "stalled with no data coming in, paused, checking, failed), progress, ratio, size, "
            "seeding time, "
            "times and the tracker's host, and each one's goal: its ratio, seeding time and "
            "inactive time limits (no limit told from not known), how much of the goal is reached "
            "and which limit is nearest. A goal is only the limits set in qBittorrent, not a "
            "tracker's own rules (a minimum seeding time), and reaching it may only stop the "
            "torrent. A limit that cannot be measured says why, and the goal is not called "
            'reached then. A torrent that qbit_manage holds at "no limit" until its own rules '
            "are met has no goal in qBittorrent. `past_goal` shows only torrents "
            "past their goal. The total is given without a filter, category or past_goal, and "
            "with `download` or an `offset`. `offset` skips that many torrents, newest first, to "
            "read on; a torrent added meanwhile shifts the rest by one, so one may come twice or "
            "be missed. `download` is a code for the torrent (not its hash): the same code in a "
            "queue or history of Sonarr or Radarr means the same download, and the `download` "
            "argument lists that one, with its total. "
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
        name="qbittorrent_log",
        title="qBittorrent log",
        description=(
            "qBittorrent's own log, newest last, as it keeps it in memory (its last 20,000 "
            "messages, not its log file): a port it cannot open for torrents or for the embedded "
            "tracker, a torrent with an "
            "error or missing files, a failed save, a failed WebAPI login, an external program "
            "that did not run. It starts anew each time qBittorrent restarts. By default only "
            "warnings and critical messages (`level` says more: info holds the address and port "
            "it listens on and its external address). `since`, `contains` (searches, as shown "
            "here, up to 10,000 messages a call from the newest after `offset`, to the "
            "`limit`-th match; `searched` says how many were searched and `next_offset` is "
            "where to go on from), `limit` and `offset` (the "
            "next_offset of an answer reads older messages; `messages` counts every one at that "
            "severity; if qBittorrent restarts between two pages its ids begin again at 0 and "
            "the pages no longer fit, so start anew from offset 0). With its web port taken "
            "qBittorrent has no web interface: this tool then cannot reach it, and the reason "
            "(`WebUI: Unable to bind ... port`) stands in docker_logs (if this container is on its "
            "list), not here. "
            "Tracker announce errors are not in this log. A message names a torrent by its name, "
            "never its hash, so it has no `download` code. Never the user name tried at a failed "
            "login, whatever the settings. Everyday messages (normal: a torrent added, removed or "
            "resumed, an external program run) are left out, so this log is not complete; as a "
            "second guard, a command line is hidden where it stands between backticks. "
            "Tracker addresses with a passkey, addresses and a login are hidden as in any text "
            "from an app. The torrents are read too, to hide their trackers' passkeys and user "
            "names where a message quotes one; where that can't be done every message's text is "
            "hidden, and `note` says so. Never the list of peers qBittorrent blocked."
        ),
        service=KIND,
        input_model=LogInput,
        output_model=Log,
        run=log,
        requests=("log", "torrents"),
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
            "many torrents share files is given. A goal is only the limits set in qBittorrent, "
            "not a tracker's own rules (a minimum seeding time): removing a torrent early can "
            "cost the account. Reaching it may only stop the torrent; where qBittorrent says "
            "(5.x), the torrents past their goal are split by what happens. A torrent that "
            'qbit_manage holds at "no limit" until its own rules are met has no goal in '
            "qBittorrent and counts as none. Never a save path."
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

"""Transmission (PRD sections 4 and 5): transfer totals, torrents and labels, read-only.

Transmission's RPC (``libtransmission/rpc-server.cc`` and ``rpcimpl.cc``, ``docs/rpc-spec.md``, read
2026-12-24 at commit 4c99ee7 of main and at tag 4.0.6, with 3.00 for the oldest names) is one path,
``POST /transmission/rpc``, whose body names the method. Every request on the list below pins the
whole body: the method, the key ``fields`` and every field name in it. A tool gives no argument
that reaches the body but one, the path of ``free-space``, and that is the download folder that
``session-get`` gave in the same call. So none of ``torrent-add``, ``torrent-remove``,
``torrent-set``, ``torrent-start``, ``torrent-stop``, ``torrent-verify``, ``torrent-reannounce``,
``torrent-set-location``, ``session-set``, ``session-close``, ``blocklist-update`` (which fetches
a list from the internet), ``port-test`` (which asks an outside host to connect back),
``queue-move-*`` or ``group-set`` can be sent: the login of an RPC server can do all of them.

**The protocol.** The form in use is the old one (``session-get``, ``torrent-get``, camelCase and
kebab-case names, ``result`` and ``arguments``), which Transmission 3.00 (RPC 16, where labels
began) to 4.1.x accept: 4.1.0 added JSON-RPC 2.0 and snake_case, and keeps the old form working
but deprecated (``docs/rpc-spec.md``, top note; ``tr_rpc_request_exec_impl``, which converts a
request that has no ``jsonrpc`` key). Nothing was run against a server: whether a later release
drops the old form is the main open question (docs/services.md). A failure comes with HTTP 200 and
a ``result`` that is not ``success``; the tools check it.

**Sign-in.** It is off by default (``rpc-authentication-required``). With it on, the server checks
the credential before anything else: a wrong or missing one is answered 401 (``handle_request``),
and a good one reaches the session id check, which answers 409 with ``X-Transmission-Session-Id``.
So an instance has a login that is a user name and password, or none. When it has one, the first
request of a call is the ``login`` rule, which the server answers 409 with the id: that is the
login's answer, the id is taken and the reads go with it (:mod:`mcparr.outbound.client`). A 401 is a
rejection: it is stored and the credential is never sent again by itself, since with
``anti-brute-force-enabled`` the server refuses everybody after 100 failures in all, and a request
with no credential counts too. An instance with no credential that the server asks for gets a 401 on
each call, which counts for the server: say so (docs/services.md).

**Free space** is asked for the one path ``session-get`` gave as ``download-dir``, and only its free
bytes are read (``size-bytes``): never the path, which is not returned.

**Trackers.** ``trackers[].announce`` and ``scrape`` can hold a passkey, in the path and in the
query. They are read to be declared (see :mod:`mcparr.kinds.torrents`) and only the host of the
first tracker is returned, as qBittorrent does. A torrent's ``errorString`` is tracker text and can
repeat a URL: it is masked with those values and fenced.

**Labels.** A torrent has any number of them and Transmission forbids a comma in one
(``make_labels``). ``category`` is all of them, joined with ``", "``; the ``category`` argument
matches one of them exactly.

``hashString`` is requested to make the torrent's download code (:mod:`mcparr.download_code`) and
to find it by that code, and is never returned.

Never requested: ``peers``, ``files``, ``downloadDir``, ``torrentFile``,
``magnetLink``, ``comment``, ``creator``, ``trackerList`` and ``trackerStats``, and, from
``session-get``, the folders, script names, ``blocklist-url``, ``default-trackers`` and every proxy
setting (it is asked for the named fields below only).
"""

from __future__ import annotations

import base64
import re
from collections.abc import Iterable, Iterator, Mapping
from enum import StrEnum
from typing import Any, Final

import anyio
from pydantic import Field

from mcparr import download_code
from mcparr.config import KindSchema
from mcparr.kinds import standing as words
from mcparr.kinds import torrents as tq
from mcparr.kinds.base import Probe, ServiceKind, clean_version
from mcparr.kinds.common import (
    DownloadInput,
    InstanceInput,
    as_dict,
    as_list,
    choose_instance,
    flag,
    get_json,
    masking,
    message,
    number,
    unexpected,
    whole,
)
from mcparr.kinds.servarr import NoOptions
from mcparr.masking_policy import ValueKind
from mcparr.outbound.client import ResponseTooLarge, ServiceClient, ServiceError
from mcparr.outbound.login import LoginForm, SessionHandshake
from mcparr.outbound.rules import BodyKind, FreeStr, JsonPin, RequestList, RequestRule
from mcparr.safety import masker
from mcparr.safety.urls import Budget
from mcparr.tools.registry import (
    AppError,
    Refused,
    TooLarge,
    ToolContext,
    ToolError,
    ToolOutput,
    ToolSpec,
)

KIND: Final = "transmission"
PATH: Final = "/transmission/rpc"
# The RPC version that brought labels (Transmission 3.00).
LABELS_FROM: Final = 16
# How long a call waits for ``free-space``, which only adds a line to the transfer's answer.
FREE_SPACE_SECONDS: Final = 5.0
# Most distinct labels a call returns.
MAX_LABELS: Final = 500

SCHEMA: Final = KindSchema(
    name=KIND,
    credential_parts=frozenset({"username", "password"}),
    required_parts=frozenset(),
    options=NoOptions,
    together_parts=frozenset({"username", "password"}),
)

# --- the request list -----------------------------------------------------------------------------

# What each ``torrent-get`` asks for: the fields of the answer, and nothing else. The four ``seed``
# fields and the two session fields of the same kind are read for the tool that will report each
# torrent's own limit (#453); no tool returns them yet.
TORRENT_FIELDS: Final = (
    "name",
    "hashString",
    "status",
    "percentDone",
    "uploadRatio",
    "sizeWhenDone",
    "secondsSeeding",
    "addedDate",
    "doneDate",
    "activityDate",
    "labels",
    "isPrivate",
    "error",
    "errorString",
    "isStalled",
    "trackers",
    "seedRatioMode",
    "seedRatioLimit",
    "seedIdleMode",
    "seedIdleLimit",
)
SESSION_FIELDS: Final = (
    "version",
    "rpc-version",
    "alt-speed-enabled",
    "alt-speed-down",
    "alt-speed-up",
    "speed-limit-down",
    "speed-limit-down-enabled",
    "speed-limit-up",
    "speed-limit-up-enabled",
    "seedRatioLimit",
    "seedRatioLimited",
    "idle-seeding-limit",
    "idle-seeding-limit-enabled",
    "download-dir",
    "units",
)
# A path as ``free-space`` takes it: one folder of the download folder's own (``session-get``),
# absolute on either system, with no control character.
_PATH: Final = r"[^\x00-\x1f\x7f]{1,4096}"
_PATH_RE: Final = re.compile(_PATH)


def _call(method: str, **arguments: JsonPin) -> dict[str, JsonPin]:
    body: dict[str, JsonPin] = {"method": method}
    if arguments:
        body["arguments"] = arguments
    return body


REQUESTS: Final = RequestList(
    kind=KIND,
    rules=(
        # The login is the cheapest read: a server with a password answers it 409 and the id.
        RequestRule(
            "login",
            "POST",
            PATH,
            body=BodyKind.JSON,
            json_body=_call("session-get", fields=("version",)),
        ),
        RequestRule(
            "session",
            "POST",
            PATH,
            body=BodyKind.JSON,
            json_body=_call("session-get", fields=SESSION_FIELDS),
        ),
        RequestRule("stats", "POST", PATH, body=BodyKind.JSON, json_body=_call("session-stats")),
        RequestRule(
            "torrents",
            "POST",
            PATH,
            body=BodyKind.JSON,
            json_body=_call("torrent-get", fields=TORRENT_FIELDS),
        ),
        RequestRule(
            "labels",
            "POST",
            PATH,
            body=BodyKind.JSON,
            # The trackers too: their values are masked in the labels (#661).
            json_body=_call("torrent-get", fields=("labels", "trackers")),
        ),
        RequestRule(
            "free_space",
            "POST",
            PATH,
            body=BodyKind.JSON,
            json_body=_call("free-space", path=FreeStr("path", _PATH, 4096)),
        ),
    ),
)

HANDSHAKE: Final = SessionHandshake("X-Transmission-Session-Id")
LOGIN: Final = LoginForm(
    rule="login",
    fields=lambda _: {},
    session=lambda _: None,
    parts=frozenset({"username", "password"}),
)


def headers(credentials: Mapping[str, str]) -> Mapping[str, str]:
    """HTTP Basic with the user name and password, if the instance has them: Transmission asks for
    none by default."""
    if "username" not in credentials or "password" not in credentials:
        return {}
    pair = f"{credentials['username']}:{credentials['password']}".encode()
    return {"Authorization": f"Basic {base64.b64encode(pair).decode('ascii')}"}


# --- reading an answer ----------------------------------------------------------------------------


async def _ask(
    client: ServiceClient, rule: str, *, body: Mapping[str, str] | None = None
) -> dict[str, Any]:
    """The ``arguments`` of the answer to ``rule``. An answer whose ``result`` is not ``success``
    (Transmission answers every failure with HTTP 200) is an error, with its text fenced."""
    try:
        answer = as_dict(await get_json(client, rule, body=body), KIND, client.instance)
    except ServiceError as error:
        if error.status == 401 and not client.can_sign_in:
            raise Refused(
                f"{KIND} instance {client.instance!r}: Transmission asks for a user name and "
                "password, and this instance has none"
            ) from None
        raise
    result = answer.get("result")
    if result != "success":
        if not isinstance(result, str):
            raise unexpected(KIND, client.instance)
        raise AppError(
            f"{KIND} instance {client.instance!r}: Transmission refused the request: "
            f"{message(KIND, 'result', result)}"
        )
    arguments = answer.get("arguments")
    return {} if arguments is None else as_dict(arguments, KIND, client.instance)


def _bytes(value: object) -> int | None:
    count = whole(value)
    return count if count is not None and count >= 0 else None


# --- transmission_transfer ------------------------------------------------------------------------


class Transfer(ToolOutput):
    """Transmission's current speeds and totals. ``connection_status`` and ``dht_nodes`` are null:
    Transmission reports neither. Speeds are bytes a second. ``download_limit`` and
    ``upload_limit`` are the limits in force, in bytes a second, 0 for none: the alternative
    speeds when ``alt_speed_enabled``, else the speed limit if it is on. ``default_ratio_limit`` is
    null when no default seed ratio is set, and ``free_space`` is null when Transmission could not
    tell the free bytes of its download folder, which is never returned."""

    instance: str
    connection_status: str | None
    download_speed: int | None
    upload_speed: int | None
    downloaded_session: int | None
    uploaded_session: int | None
    download_limit: int | None
    upload_limit: int | None
    dht_nodes: int | None
    alt_speed_enabled: bool | None
    alt_download_limit: int | None
    alt_upload_limit: int | None
    torrent_count: int | None
    active_torrent_count: int | None
    paused_torrent_count: int | None
    default_ratio_limit: float | None
    free_space: int | None

    def text(self) -> str:
        return (
            f"{KIND} {self.instance}: down {self.download_speed} B/s, up {self.upload_speed} B/s, "
            f"{self.torrent_count} torrents ({self.active_torrent_count} active, "
            f"{self.paused_torrent_count} paused)"
        )


def _per_second(kilo: object, unit: int) -> int | None:
    """A speed Transmission gives in kilobytes a second, in bytes a second (``unit`` is its
    ``units.speed-bytes``: 1000 for kB, 1024 for KiB)."""
    count = _bytes(kilo)
    return None if count is None else count * unit


def _limit(session: Mapping[str, Any], direction: str, unit: int) -> int | None:
    """The limit in force, in bytes a second: the alternative one while that mode is on, else the
    speed limit if it is on, else 0."""
    if session.get("alt-speed-enabled") is True:
        return _per_second(session.get(f"alt-speed-{direction}"), unit)
    enabled = session.get(f"speed-limit-{direction}-enabled")
    if enabled is not True:
        return 0 if enabled is False else None
    return _per_second(session.get(f"speed-limit-{direction}"), unit)


def _speed_unit(session: Mapping[str, Any]) -> int:
    units = session.get("units")
    base = units.get("speed-bytes") if isinstance(units, dict) else None
    return base if base in (1000, 1024) else 1000


async def _free_space(client: ServiceClient, folder: object) -> int | None:
    """The free bytes of the download folder ``session-get`` gave, or None if it gave none that
    ``free-space`` can take or Transmission could not tell."""
    if not isinstance(folder, str) or _PATH_RE.fullmatch(folder) is None:
        return None
    # A folder on a network mount that hangs must not use up the call's time: the free space is
    # then unknown (null) and the rest of the answer is given.
    with anyio.move_on_after(FREE_SPACE_SECONDS):
        try:
            answer = await _ask(client, "free_space", body={"path": folder})
        except (ToolError, ServiceError):
            return None
        return _bytes(answer.get("size-bytes"))
    return None


async def transfer(context: ToolContext, arguments: InstanceInput) -> Transfer:
    instance = choose_instance(context, KIND, arguments.instance)
    client = context.client(instance)
    try:
        session = await _ask(client, "session")
        stats = await _ask(client, "stats")
        free = await _free_space(client, session.get("download-dir"))
    finally:
        await client.aclose()
    unit = _speed_unit(session)
    current = stats.get("current-stats")
    current = current if isinstance(current, dict) else {}
    limited = session.get("seedRatioLimited") is True
    return Transfer(
        instance=instance,
        connection_status=None,
        download_speed=_bytes(stats.get("downloadSpeed")),
        upload_speed=_bytes(stats.get("uploadSpeed")),
        downloaded_session=_bytes(current.get("downloadedBytes")),
        uploaded_session=_bytes(current.get("uploadedBytes")),
        download_limit=_limit(session, "down", unit),
        upload_limit=_limit(session, "up", unit),
        dht_nodes=None,
        alt_speed_enabled=flag(session.get("alt-speed-enabled")),
        alt_download_limit=_per_second(session.get("alt-speed-down"), unit),
        alt_upload_limit=_per_second(session.get("alt-speed-up"), unit),
        torrent_count=_bytes(stats.get("torrentCount")),
        active_torrent_count=_bytes(stats.get("activeTorrentCount")),
        paused_torrent_count=_bytes(stats.get("pausedTorrentCount")),
        default_ratio_limit=number(session.get("seedRatioLimit")) if limited else None,
        free_space=free,
    )


# --- transmission_torrents ------------------------------------------------------------------------

# Transmission's own words for ``status`` 0 to 6 (docs/rpc-spec.md, ``status``).
STATES: Final = (
    "stopped",
    "queued to verify",
    "verifying",
    "queued to download",
    "downloading",
    "queued to seed",
    "seeding",
)


class TorrentFilter(StrEnum):
    """Which torrents: those in a state (Transmission's words), or those with an error. Transmission
    has no filter of its own: MCParr reads every torrent and picks."""

    ALL = "all"
    STOPPED = "stopped"
    QUEUED_TO_VERIFY = "queued to verify"
    VERIFYING = "verifying"
    QUEUED_TO_DOWNLOAD = "queued to download"
    DOWNLOADING = "downloading"
    QUEUED_TO_SEED = "queued to seed"
    SEEDING = "seeding"
    ERRORED = "errored"


class TorrentsInput(DownloadInput):
    pages_by = "offset"
    filter: TorrentFilter = Field(default=TorrentFilter.ALL, description="Which torrents")
    category: str | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        pattern=r"^[^\x00-\x1f\x7f,]+$",
        description="Only torrents with this label",
    )
    offset: int = Field(default=0, ge=0, le=1_000_000, description="Torrents to skip")


class Torrent(tq.Torrent):
    """A torrent. ``error`` is Transmission's own text for a tracker warning or error or a local
    one (disk full, no data found), null when it has none."""

    error: str | None = Field(
        description="Transmission's own text for a tracker warning, a tracker error or a local "
        "error, with every secret hidden; null when the torrent has none. A local error can name "
        "a folder or file: those paths are hidden where the owner masks file paths for "
        "Transmission (Tools and Masking), and shown otherwise, as the default does."
    )


class Torrents(tq.Torrents):
    """A page of torrents, newest first. ``total`` is the number that match, exactly. ``category``
    is all of a torrent's labels, joined with ", ". ``state`` is Transmission's word for its status.
    ``ratio`` is null when Transmission has none: -1 (nothing uploaded and no size to divide by) or
    -2 (infinite: something uploaded and no size). A time of 0 is null. ``size`` and ``progress``
    are null for a magnet link whose metadata has not arrived (Transmission says 0 for both).
    ``note`` says why every name, category, error and tracker host is hidden, when the answer
    holds more tracker values than one call can mask
    (:data:`mcparr.kinds.torrents.MAX_DECLARED`)."""

    kind = KIND
    # The shared page's items are its own ``Torrent``: this one adds ``error``. The registry wants
    # a ``list`` here, which mypy takes as invariant, so the narrowing is allowed.
    items: list[Torrent]  # type: ignore[assignment]


def _tracker_urls(item: Mapping[str, Any], budget: Budget) -> Iterator[str]:
    """Every announce and scrape URL of one torrent: each can hold a passkey."""
    trackers = item.get("trackers")
    if not isinstance(trackers, list):
        return
    for tracker in trackers:
        if isinstance(tracker, dict):
            for key in ("announce", "scrape"):
                url = tracker.get(key)
                if isinstance(url, str) and url:
                    yield url


def _labels(item: Mapping[str, Any]) -> list[str]:
    labels = item.get("labels")
    if not isinstance(labels, list):
        return []
    return [label for label in labels if isinstance(label, str) and label]


def _state(status: object) -> str | None:
    index = whole(status)
    return STATES[index] if index is not None and 0 <= index < len(STATES) else None


# The shared word (:mod:`mcparr.kinds.standing`) for each of Transmission's ``status`` values.
_STANDING: Final[tuple[words.Standing, ...]] = (
    "paused",
    "queued",
    "checking",
    "queued",
    "downloading",
    "queued",
    "seeding",
)
# ``error`` 3 is a local error (disk full, no data found), which stops the torrent; 1 and 2 are a
# tracker's warning or error, and the torrent runs on.
_LOCAL_ERROR: Final = 3


def _standing(item: Mapping[str, Any]) -> words.Standing | None:
    """Where a torrent stands, in the shared words. ``isStalled`` is Transmission's own flag for a
    torrent that is running and moving no data; it makes a download stalled."""
    if whole(item.get("error")) == _LOCAL_ERROR:
        return "failed"
    index = whole(item.get("status"))
    if index is None or not 0 <= index < len(_STANDING):
        return None
    if _STANDING[index] == "downloading" and flag(item.get("isStalled")):
        return "stalled"
    return _STANDING[index]


def _ratio(value: object) -> float | None:
    """The ratio, or None for -1 (not known) and -2 (infinite)."""
    ratio = number(value)
    return ratio if ratio is not None and ratio >= 0 else None


def _fraction(value: object) -> float | None:
    done = number(value)
    return done if done is not None and 0 <= done <= 1 else None


def _announce(item: Mapping[str, Any]) -> str | None:
    """The announce URL of the first tracker that has a host, in Transmission's own order."""
    trackers = item.get("trackers")
    for tracker in trackers if isinstance(trackers, list) else ():
        url = tracker.get("announce") if isinstance(tracker, dict) else None
        if tq.host_of(url) is not None:
            return str(url)
    return None


def _errored(item: Mapping[str, Any]) -> bool:
    code = whole(item.get("error"))
    return code is not None and code != 0


def _torrent(item: Mapping[str, Any], declared: masker.Declared | None) -> Torrent:
    """One torrent; with no ``declared`` (the answer was over the cap), its name, category, error
    and tracker host are the redaction marker."""
    labels = ", ".join(_labels(item))
    # A magnet link whose metadata has not arrived has no size yet: 0 bytes, 0 percent. Neither is
    # a fact about the torrent, so both are null.
    no_size = whole(item.get("sizeWhenDone")) == 0
    return Torrent(
        name=tq.field(
            KIND,
            "torrent.name",
            download_code.hide(item.get("name"), item.get("hashString")),
            declared,
        ),
        download=download_code.code(item.get("hashString")),
        category=tq.field(KIND, "torrent.category", labels, declared),
        state=_state(item.get("status")),
        standing=_standing(item),
        progress=None if no_size else _fraction(item.get("percentDone")),
        ratio=_ratio(item.get("uploadRatio")),
        size=None if no_size else _bytes(item.get("sizeWhenDone")),
        seeding_time=_bytes(item.get("secondsSeeding")),
        added=tq.unix_time(item.get("addedDate")),
        completed=tq.unix_time(item.get("doneDate")),
        last_activity=tq.unix_time(item.get("activityDate")),
        tracker=tq.tracker_host(KIND, _announce(item), declared),
        private=flag(item.get("isPrivate")),
        error=tq.field(KIND, "torrent.error", item.get("errorString"), declared)
        if _errored(item)
        else None,
    )


POOL: Final = anyio.CapacityLimiter(2)  # the threads that declare and mask (#352)


def _project(listed: list[Any], limit: int) -> tuple[list[Torrent], str | None]:
    """The torrents shown, and the note if they are hidden (:func:`mcparr.kinds.torrents.project`).
    Runs in a worker thread."""
    shown, note = tq.project(
        KIND,
        listed,
        limit,
        urls=_tracker_urls,
        build=_torrent,
        texts=lambda item: (item.get("name"), ", ".join(_labels(item)), item.get("errorString")),
        # Every torrent is read whatever the arguments are.
        limit_reads_less=False,
        category_reads_less=False,
    )
    return [t for t in shown if isinstance(t, Torrent)], note


def _matches(item: Mapping[str, Any], arguments: TorrentsInput) -> bool:
    if arguments.filter is TorrentFilter.ERRORED:
        wanted = _errored(item)
    else:
        wanted = arguments.filter is TorrentFilter.ALL or _state(item.get("status")) == (
            arguments.filter.value
        )
    if arguments.download is not None and not download_code.is_for(
        arguments.download, item.get("hashString")
    ):
        return False
    return wanted and (arguments.category is None or arguments.category in _labels(item))


def _newest_first(item: Mapping[str, Any]) -> int:
    return -(whole(item.get("addedDate")) or 0)


async def torrents(context: ToolContext, arguments: TorrentsInput) -> Torrents:
    instance = choose_instance(context, KIND, arguments.instance)
    client = context.client(instance)
    try:
        answer = await _ask(client, "torrents")
    finally:
        await client.aclose()
    every = [t for t in as_list(answer.get("torrents"), KIND, instance) if isinstance(t, dict)]
    matched = sorted((t for t in every if _matches(t, arguments)), key=_newest_first)
    page = matched[arguments.offset : arguments.offset + arguments.limit]
    # Every torrent read is declared (a passkey of one is masked in the name of another), the page
    # first: the shared projection shows the first ``limit`` of what it is given.
    shown_ids = {id(t) for t in page}
    rest = [t for t in every if id(t) not in shown_ids]
    projected, note = await masking(POOL, _project, [*page, *rest], len(page))
    return Torrents(
        instance=instance,
        total=len(matched),
        returned=len(projected),
        truncated=arguments.offset + len(page) < len(matched),
        items=projected,
        note=note if arguments.download is None else tq.lookup_note(note),
    )


# --- transmission_categories ----------------------------------------------------------------------


class Categories(tq.Categories):
    """The distinct labels of the torrents, sorted. They are masked as ``transmission_torrents``
    masks them, with the tracker values of every torrent; ``note`` says so when they are all
    hidden instead."""

    kind = KIND
    note: str | None = Field(default=None, exclude_if=lambda value: value is None)

    def text(self) -> str:
        if self.note is None:
            return super().text()
        # Before the list, so that a text that is cut keeps it.
        head, _, names = super().text().partition("\n")
        return "\n".join((head, self.note, names))


def _label_names(listed: Iterable[Any]) -> list[str]:
    names: set[str] = set()
    for item in listed:
        if isinstance(item, dict):
            names.update(label for label in _labels(item) if len(label) <= tq.MAX_NAME)
    return sorted(names)


async def categories(context: ToolContext, arguments: InstanceInput) -> Categories:
    instance = choose_instance(context, KIND, arguments.instance)
    client = context.client(instance)
    try:
        answer = await _ask(client, "labels")
    except ResponseTooLarge:
        raise TooLarge(
            f"{KIND} instance {instance!r}: the labels and trackers of its torrents are more than "
            "MCParr reads in one answer, so the labels are not listed. The trackers are read to "
            "hide their passkeys. transmission_torrents reads more of each torrent and fails too; "
            "transmission_transfer still works."
        ) from None
    finally:
        await client.aclose()
    listed = as_list(answer.get("torrents"), KIND, instance)
    names = _label_names(listed)
    if len(names) > MAX_LABELS:
        raise TooLarge(
            f"{KIND} instance {instance!r}: it has more than {MAX_LABELS} distinct labels"
        )
    shown, note = await masking(POOL, tq.mask_categories, KIND, names, listed, _tracker_urls)
    return Categories(
        instance=instance,
        categories=[n for name in names if (n := shown[name]) is not None],
        note=note,
    )


# --- the status check -----------------------------------------------------------------------------


async def probe(client: ServiceClient) -> Probe:
    session = await _ask(client, "session")
    long = session.get("version")
    if not isinstance(long, str):
        raise ValueError("not a version")
    version = clean_version(long.split(" ", 1)[0])
    rpc = whole(session.get("rpc-version"))
    note = (
        "Transmission is older than 3.0: it has no labels, so every category is empty"
        if rpc is not None and rpc < LABELS_FROM
        else None
    )
    return Probe(version=version, note=note)


TOOLS: Final = (
    ToolSpec(
        name="transmission_transfer",
        title="Transmission transfer",
        description=(
            "Transmission's current speeds, session totals, the speed limits in force and whether "
            "alternative speeds are on, torrent counts, the default seed ratio and the free bytes "
            "of its download folder. Never a path."
        ),
        service=KIND,
        input_model=InstanceInput,
        output_model=Transfer,
        run=transfer,
        requests=("session", "stats", "free_space"),
    ),
    ToolSpec(
        name="transmission_torrents",
        title="Transmission torrents",
        description=(
            "Torrents, newest first: name, labels (as category), state (Transmission's own "
            "word) and standing (the same words as the other download clients: queued, stalled "
            "with no data coming in, paused, checking, failed), progress, ratio, size, "
            "seeding time, times, the tracker's host and the error Transmission reports. The total "
            "is exact. `download` is a code for the torrent (not its hash): the same code in a "
            "queue or history of Sonarr or Radarr means the same download, and the `download` "
            "argument lists that one. Never a tracker URL, magnet link, hash or peer. The error "
            "can name a folder "
            "or file, unless the owner hides file paths. An answer that is more than one call can "
            "mask (many or long tracker values, a name or URL that is too long, or over 10 "
            "seconds of work) hides every name, category, error and host, and "
            "says so in `note`."
        ),
        service=KIND,
        input_model=TorrentsInput,
        output_model=Torrents,
        run=torrents,
        requests=("torrents",),
    ),
    ToolSpec(
        name="transmission_categories",
        title="Transmission labels",
        description="The distinct labels of Transmission's torrents.",
        service=KIND,
        input_model=InstanceInput,
        output_model=Categories,
        run=categories,
        requests=("labels",),
    ),
)

TRANSMISSION: Final = ServiceKind(
    values=frozenset(
        {
            ValueKind.ADDRESS,
            ValueKind.EMAIL,
            ValueKind.USER_NAME,
            ValueKind.FILE_PATH,
            ValueKind.TRACKER_NAME,
        }
    ),
    schema=SCHEMA,
    request_list=REQUESTS,
    probe=probe,
    probe_requests=("session",),
    tools=TOOLS,
    login=LOGIN,
    handshake=HANDSHAKE,
    headers=headers,
)

__all__ = ["TRANSMISSION"]

"""Deluge (PRD sections 4 and 5): transfer, torrents and labels, through the Web UI's JSON-RPC.

Deluge's Web UI (``deluge/ui/web``, read 2026-12-24 at tags deluge-2.0.5 and deluge-2.2.0 and at
develop e5b6f57; 1.x is not supported) takes every call as ``POST /json`` with
``{"method", "params", "id"}`` and answers HTTP 200 with ``result`` and ``error``, whatever went
wrong. ``error.code`` is 1 for "not authenticated", 2 for an unknown method, 3 to 5 for a failed
call (``json_api.py``). The web part reaches the daemon (``core.*``, ``daemon.*``, ``label.*``);
with no daemon connected its calls can hang, so every tool asks ``web.connected`` first and says,
if the answer is no, that the web UI has no daemon. MCParr never connects one.

**The login** is ``auth.login`` with the password as the one item of ``params`` (``auth.py``). It
answers ``result: true`` and a ``_session_id`` cookie, or ``result: false`` for a wrong password,
also with HTTP 200. A refusal is stored and never sent again until the credential changes or the
administrator confirms a retry (PRD rule R1, :mod:`mcparr.outbound.login`). **Every login gives an
administrator's session** (``AUTH_LEVEL_ADMIN``, ``auth.py``), so the request list below is all
that keeps MCParr to reads. Each login also stores a session in the Web UI's own config file, so
the cookie is kept and reused: its end is the cookie's ``Expires`` less the answer's ``Date``
(``session_timeout`` in the Web UI's config, 3600 seconds by default, ``server.py``), counted from
MCParr's clock, and the shared client logs in a minute before it. Deluge moves a session's end
forward with every request it makes, so MCParr's is the earlier of the two. A session Deluge no
longer holds answers HTTP 200 and ``error.code`` 1: the shared client then sends one login and the
read once more (:attr:`mcparr.outbound.login.LoginForm.ended_answer`); a second such answer is an
error and no further login is sent for a minute.

**The request list** pins every request's whole body: the method, ``params`` and the ``id``. Only
the login's password is free. So no argument of any tool reaches ``core.remove_torrent``,
``core.set_config``, ``core.get_config``, ``core.get_proxy`` (it gives the proxy password),
``web.connect``, ``web.update_ui`` (it gives the external address), ``web.add_torrents``,
``daemon.shutdown`` or a plugin's method: the list names no other method, and a request that is not
one of its ten bodies exactly is refused before it is sent. ``core.get_torrents_status`` names its
keys, since an empty list of them gives every field, files and peers included: what an answer holds
beyond the keys asked for is cut away before anything reads it.

The reads, each from a ``POST /json``:

- ``auth.login``: the login;
- ``web.connected``: whether a daemon is behind the Web UI (a local method, no daemon call);
- ``daemon.get_version``: the version, for the status check;
- ``core.get_session_status`` (named keys), ``core.get_config_values`` (named keys),
  ``core.get_free_space`` (no argument: the download folder), ``core.is_session_paused``: the
  transfer;
- ``core.get_torrents_status`` with an empty filter and named keys: the torrents;
- ``core.get_enabled_plugins`` and ``label.get_labels``: whether the Label plugin is on, and its
  names, which are masked with the values of the torrents' read above (Deluge keeps answering
  ``label.get_labels`` with the old names after the plugin is turned off, so the enabled plugins
  decide).

Never returned: a torrent's hash (the key of Deluge's answer, read to make its download code,
:mod:`mcparr.download_code`), tracker URLs (which carry passkeys: ``trackers`` is read only to
declare them, and ``tracker_host`` is shown as a tracker name), paths, ``files``, ``peers`` and the
external address. ``message`` and ``tracker_status`` are free text that can quote a URL with a key:
they are read, and returned as a torrent's ``error`` (for a torrent in Error, or one whose tracker
says an error) only through the shared masker, which hides the keys of the torrent's own tracker
links and every link's key, host and path (#531, #444, #476). Text in a torrent list goes through
the shared masker by the code the torrent clients share (:mod:`mcparr.kinds.torrents`, where its
limits are described).
"""

from __future__ import annotations

import json
import math
import re
import time
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from enum import StrEnum
from typing import Any, Final

import anyio
from pydantic import Field

from mcparr import download_code, reasons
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
    number,
    read_keyed,
    unexpected,
    whole,
    word,
)
from mcparr.kinds.servarr import NoOptions
from mcparr.masking_policy import ValueKind
from mcparr.outbound.client import (
    Response,
    ResponseTooLarge,
    ServiceClient,
    ServiceError,
)
from mcparr.outbound.login import (
    LoginAnswerUnexpected,
    LoginForm,
    LoginRejected,
    Session,
)
from mcparr.outbound.rules import BodyKind, FreeStr, RequestList, RequestRule
from mcparr.safety import masker
from mcparr.safety.urls import Budget
from mcparr.tools.registry import AppError, ToolContext, ToolError, ToolOutput, ToolSpec

KIND: Final = "deluge"
PATH: Final = "/json"
# Deluge cannot cut its list, so one call reads every torrent with its trackers: 5,000 torrents of
# 3 trackers are 5.3 MB, of 20 are 26 MB and of 60 are 74 MB (measured on made-up fixtures of 1.1 kB
# a torrent and 0.28 kB a tracker), and the answer takes about 7 times its size in memory. The
# default of 16 MiB would refuse a library of more than about 10 trackers a torrent.
MAX_RESPONSE: Final = 48 * 1024 * 1024

# 2000-01-01 to 2100-01-01: a Unix time outside these is not a real time (Deluge sends 0 for a
# torrent that never completed and -1 for a transfer that never was).
_EARLIEST: Final = 946684800
_LATEST: Final = 4102444800

# The session's cookie: a SHA-256 in hex and the sum of its characters' codes, 4 digits
# (``auth.py``, ``_create_session``, in 2.0.5 and 2.2.0).
_COOKIE: Final = re.compile(r"_session_id=[0-9a-f]{64}[0-9]{3,6}")
_LOGIN_PASSWORD: Final = FreeStr("password", r"(?s).+", max_length=1024)
# A host as Deluge's ``tracker_host`` writes it: a registered name or an IPv4 address.
_PLAIN_HOST: Final = re.compile(r"[A-Za-z0-9.-]{1,253}")

# The keys of each call. ``core.get_torrents_status`` and ``core.get_session_status`` give every
# value with an empty list, so the lists are never empty (``core.py``). ``trackers`` is read only to
# declare what its URLs hold.
TORRENT_KEYS: Final = (
    "name",
    "state",
    "progress",
    "ratio",
    "total_size",
    "seeding_time",
    "time_added",
    "completed_time",
    "time_since_transfer",
    "tracker_host",
    "private",
    "label",
    "message",
    "tracker_status",
    "trackers",
)
SESSION_KEYS: Final = (
    "payload_download_rate",
    "payload_upload_rate",
    "dht.dht_nodes",
    "net.has_incoming_connections",
    "net.recv_payload_bytes",
    "net.sent_payload_bytes",
)
CONFIG_KEYS: Final = (
    "max_download_speed",
    "max_upload_speed",
    "stop_seed_at_ratio",
    "stop_seed_ratio",
    "remove_seed_at_ratio",
)

# The ``id`` of each request, so an answer is known to be to it.
IDS: Final = {
    "login": 1,
    "connected": 2,
    "version": 3,
    "torrents": 4,
    "session": 5,
    "free_space": 6,
    "paused": 7,
    "config": 8,
    "labels": 9,
    "plugins": 10,
}


def _rule(name: str, method: str, params: list[Any]) -> RequestRule:
    return RequestRule(
        name,
        "POST",
        PATH,
        body=BodyKind.JSON,
        json_body={"method": method, "params": params, "id": IDS[name]},
    )


SCHEMA: Final = KindSchema(
    name=KIND,
    credential_parts=frozenset({"password"}),
    required_parts=frozenset({"password"}),
    options=NoOptions,
)

REQUESTS: Final = RequestList(
    kind=KIND,
    rules=(
        _rule("login", "auth.login", [_LOGIN_PASSWORD]),
        _rule("connected", "web.connected", []),
        _rule("version", "daemon.get_version", []),
        _rule("torrents", "core.get_torrents_status", [{}, list(TORRENT_KEYS), False]),
        _rule("session", "core.get_session_status", [list(SESSION_KEYS)]),
        _rule("free_space", "core.get_free_space", []),
        _rule("paused", "core.is_session_paused", []),
        _rule("config", "core.get_config_values", [list(CONFIG_KEYS)]),
        _rule("labels", "label.get_labels", []),
        _rule("plugins", "core.get_enabled_plugins", []),
    ),
)

_NO_DAEMON: Final = (
    "Deluge's web UI has no daemon connected, so it can list nothing. MCParr never connects one: "
    "connect a daemon in the web UI's Connection Manager."
)
_NO_LABELS: Final = (
    "Deluge's Label plugin is not enabled, so no torrent has a label. Enable it in the web UI's "
    "Plugins to see labels."
)
_HUNG: Final = (
    "timed out; the web UI's daemon may have gone away since it said it was connected, and "
    "nothing was sent again"
)
_NO_VERSION_ONE: Final = "Deluge 1.x is not supported: MCParr reads Deluge 2.0 to 2.2."

_now = time.time


# --- the login --------------------------------------------------------------------------------


def _envelope(content: bytes, expected: int) -> Mapping[str, Any]:
    """The JSON-RPC answer ``content``, as a mapping that is the answer to request ``expected``."""
    try:
        body = json.loads(content)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise LoginAnswerUnexpected from None
    if not isinstance(body, dict) or body.get("id") != expected:
        raise LoginAnswerUnexpected
    return body


def _lifetime(headers: Any, cookie: str) -> float | None:
    """When a session with this ``Set-Cookie`` ends by MCParr's clock: the cookie's ``Expires``
    less the answer's own ``Date`` (both Deluge's clock) from now. None if there is no ``Expires``
    or it is not a time after the ``Date``."""
    expires = next(
        (
            a.partition("=")[2].strip()
            for a in cookie.split(";")[1:]
            if a.strip().lower()[:8] == "expires="
        ),
        None,
    )
    if expires is None:
        return None
    try:
        ends = parsedate_to_datetime(expires).timestamp()
        said = headers.get("date")
        began = parsedate_to_datetime(said).timestamp() if said else _now()
    except (TypeError, ValueError, OverflowError, IndexError):
        return None
    seconds = ends - began
    return _now() + seconds if math.isfinite(seconds) and seconds > 0 else None


def _session(response: Response) -> Session | None:
    """The session of a login: ``result: true`` and a ``_session_id`` cookie. ``result: false`` is
    a wrong password (HTTP 200 as well): LoginRejected. Any other answer is no login's."""
    result = _envelope(response.content, IDS["login"]).get("result")
    if result is False:
        raise LoginRejected
    if result is not True:
        raise LoginAnswerUnexpected
    for header in response.headers.get_list("set-cookie"):
        found = header.split(";", 1)[0].strip()
        if _COOKIE.fullmatch(found):
            return Session(found, _lifetime(response.headers, header))
    return None


def _ended(response: Response) -> bool:
    """Whether a read's answer is Deluge's "not authenticated" (``error.code`` 1)."""
    if len(response.content) > 4096:
        return False  # a refusal is a few dozen bytes
    try:
        body = json.loads(response.content)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return False
    error = body.get("error") if isinstance(body, dict) else None
    return isinstance(error, dict) and error.get("code") == 1 and type(error.get("code")) is int


LOGIN: Final = LoginForm(
    rule="login",
    fields=lambda c: {"password": c["password"]},
    session=_session,
    parts=frozenset({"password"}),
    rejected_statuses=frozenset(),  # Deluge refuses a password by ``result``, never by a status
    ended_answer=_ended,
    session_required=True,
    backoff_seconds=60.0,
    rules=frozenset(rule.name for rule in REQUESTS.rules if rule.name != "login"),
)


# --- calls --------------------------------------------------------------------------------------


class _UnknownMethod(Exception):
    """Deluge answered code 2: it has no such method."""


async def _parsed(client: ServiceClient, rule: str, *, threaded: bool) -> Any:
    """The JSON of the answer to ``rule``; a big one is parsed in a worker thread, so the other
    calls MCParr serves are not held for the seconds it takes."""
    if not threaded:
        return await get_json(client, rule)
    response = await client.send(rule)
    try:
        return await masking(POOL, json.loads, response.content)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise unexpected(client.kind, client.instance) from None


async def _call(
    client: ServiceClient, rule: str, *, allow_unknown: bool = False, threaded: bool = False
) -> Any:
    """The ``result`` of the call ``rule``, once it is an answer to that call and holds no error."""
    try:
        body = await _parsed(client, rule, threaded=threaded)
    except ServiceError as failed:
        if failed.code != reasons.TIMED_OUT or rule == "connected":
            raise
        # Deluge's web UI answered "connected" and then its daemon went away: the call that
        # reaches for it hangs. It is not sent again; the client's time limit ended it.
        raise ServiceError(
            client.kind, client.instance, _HUNG, failed.status, code=failed.code
        ) from None
    if not isinstance(body, dict) or body.get("id") != IDS[rule]:
        raise unexpected(client.kind, client.instance)
    error = body.get("error")
    if error is None:
        return body.get("result")
    code = error.get("code") if isinstance(error, dict) else None
    if allow_unknown and code == 2 and type(code) is int:
        raise _UnknownMethod
    if not isinstance(error, dict) or isinstance(code, bool) or not isinstance(code, int):
        raise unexpected(client.kind, client.instance)
    # Deluge's own text may hold a path or an exception: only its code is said.
    raise AppError(
        f"{client.kind} instance {client.instance!r}: Deluge answered an error (code {code})"
    )


async def _daemon(client: ServiceClient) -> None:
    """Stop, in plain words, if the web UI has no daemon: a call that reaches for one can hang."""
    connected = await _call(client, "connected")
    if not isinstance(connected, bool):
        raise unexpected(client.kind, client.instance)
    if not connected:
        raise AppError(f"{client.kind} instance {client.instance!r}: {_NO_DAEMON}")


async def probe(client: ServiceClient) -> Probe:
    connected = await _call(client, "connected")
    if not isinstance(connected, bool):
        raise ValueError("not an answer")
    if not connected:
        return Probe(version=None, problem=_NO_DAEMON)
    version = await _call(client, "version")
    if not isinstance(version, str):
        raise ValueError("not a version")
    clean = clean_version(version.strip())
    major = re.match(r"([0-9]+)\.([0-9]+)", version)
    if major is None:
        return Probe(version=clean)
    seen = (int(major.group(1)), int(major.group(2)))
    if seen < (2, 0):
        return Probe(version=clean, problem=_NO_VERSION_ONE)
    if seen > (2, 2):
        return Probe(version=clean, note="Read against Deluge 2.0 to 2.2; this is a newer one.")
    return Probe(version=clean)


def _time(value: object) -> str | None:
    """A Unix time Deluge reports, as ISO 8601 in UTC; 0 and -1 mean never."""
    seconds = number(value)
    if seconds is None or not _EARLIEST <= seconds <= _LATEST:
        return None
    return datetime.fromtimestamp(int(seconds), tz=UTC).isoformat().replace("+00:00", "Z")


def _rate(value: object) -> int | None:
    """A rate or a count Deluge reports as a number that may be a float."""
    found = number(value)
    return None if found is None or found < 0 else int(found)


def _limit(value: object) -> int | None:
    """A speed limit in bytes per second: Deluge keeps KiB/s, hands the value to libtorrent, and
    there 0 means unlimited, as does -1 in Deluge: both are null (no limit), not "0 B/s"."""
    found = number(value)
    return None if found is None or found <= 0 else int(found * 1024)


# --- deluge_transfer ----------------------------------------------------------------------------


class Transfer(ToolOutput):
    """Deluge's session: speeds, session totals, limits, free space and the seed limit that every
    torrent starts with. Speed limits are bytes per second, none (-1 in Deluge) is null."""

    instance: str
    connection_status: str | None
    download_speed: int | None
    upload_speed: int | None
    downloaded_session: int | None
    uploaded_session: int | None
    download_limit: int | None
    upload_limit: int | None
    dht_nodes: int | None
    session_paused: bool | None
    free_space: int | None
    default_stop_at_ratio: bool | None
    default_stop_ratio: float | None
    default_remove_at_ratio: bool | None

    def text(self) -> str:
        paused = ", session paused" if self.session_paused else ""
        return (
            f"{KIND} {self.instance}: {self.connection_status or 'unknown'}{paused}, "
            f"down {self.download_speed} B/s, up {self.upload_speed} B/s, "
            f"{self.dht_nodes} DHT nodes"
        )


def _connection(value: object) -> str | None:
    found = number(value)
    if found is None:
        return None
    return "incoming connections" if found else "no incoming connections"


async def transfer(context: ToolContext, arguments: InstanceInput) -> Transfer:
    instance = choose_instance(context, KIND, arguments.instance)
    client = context.client(instance)  # one client, so one login, for every call
    try:
        await _daemon(client)
        session = as_dict(await _call(client, "session"), KIND, instance)
        config = as_dict(await _call(client, "config"), KIND, instance)
        free = whole(await _call(client, "free_space"))
        paused = flag(await _call(client, "paused"))
    finally:
        await client.aclose()
    ratio = number(config.get("stop_seed_ratio"))
    return Transfer(
        instance=instance,
        connection_status=_connection(session.get("net.has_incoming_connections")),
        download_speed=_rate(session.get("payload_download_rate")),
        upload_speed=_rate(session.get("payload_upload_rate")),
        downloaded_session=_rate(session.get("net.recv_payload_bytes")),
        uploaded_session=_rate(session.get("net.sent_payload_bytes")),
        download_limit=_limit(config.get("max_download_speed")),
        upload_limit=_limit(config.get("max_upload_speed")),
        dht_nodes=_rate(session.get("dht.dht_nodes")),
        session_paused=paused,
        free_space=None if free is None or free < 0 else free,  # -1: the folder is not readable
        default_stop_at_ratio=flag(config.get("stop_seed_at_ratio")),
        default_stop_ratio=None if ratio is None or ratio < 0 else ratio,
        default_remove_at_ratio=flag(config.get("remove_seed_at_ratio")),
    )


# --- deluge_torrents ----------------------------------------------------------------------------


class TorrentState(StrEnum):
    """Deluge's own torrent states (``deluge.common.TORRENT_STATE``)."""

    ALL = "all"
    ALLOCATING = "Allocating"
    CHECKING = "Checking"
    DOWNLOADING = "Downloading"
    SEEDING = "Seeding"
    PAUSED = "Paused"
    ERROR = "Error"
    QUEUED = "Queued"
    MOVING = "Moving"


class TorrentsInput(DownloadInput):
    pages_by = "offset"
    offset: int = Field(default=0, ge=0, le=1_000_000, description="How many torrents to skip")
    state: TorrentState = Field(default=TorrentState.ALL, description="Which torrents")
    category: str | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        pattern=r"^[^\x00-\x1f\x7f]+$",
        description="Only torrents with this label (Deluge's Label plugin)",
    )


class Torrent(tq.Torrent):
    """A torrent. ``error`` is Deluge's own text for it (``message`` for a torrent in Error, or
    ``tracker_status`` where it says an error), null when it has none."""

    error: str | None = Field(
        description="Deluge's own text for a torrent in Error, or for a tracker that says an "
        "error, with every secret hidden (a tracker link in it is masked, and a path or host "
        "follows the owner's masking setting); null when the torrent has none"
    )


# Deluge's own state words (``deluge.common.TORRENT_STATE``) and the shared word for where a
# torrent stands (:mod:`mcparr.kinds.standing`).
STANDING: Final[dict[str, words.Standing]] = {
    "allocating": "waiting",
    "checking": "checking",
    "downloading": "downloading",
    "seeding": "seeding",
    "paused": "paused",
    "error": "failed",
    "queued": "queued",
    "moving": "moving",
}


def _standing(item: Mapping[str, Any]) -> words.Standing | None:
    """Where a torrent stands, in the shared words. Deluge never gives ``stalled``: its numbers
    (``num_peers``, ``download_payload_rate``) are a snapshot, so a torrent just added or
    resumed has no peer yet and would read stalled, and nothing read says how long a torrent has
    had none (``time_since_transfer`` is the time since data last moved, and how it behaves across
    a pause was not read). So a download is ``downloading`` and no more."""
    return words.from_state(item.get("state"), STANDING)


def _error(item: Mapping[str, Any]) -> object:
    """Deluge's text for a torrent's error: ``message`` for one in Error, and a tracker's status
    where it says an error. Never the free text of another torrent's or an OK."""
    if item.get("state") == "Error":
        message = item.get("message")
        return message if isinstance(message, str) and message.strip() else None
    status = item.get("tracker_status")
    if isinstance(status, str) and status.strip().casefold().startswith("error"):
        return status
    return None


class Torrents(tq.Torrents):
    """A page of torrents, newest first, of every torrent Deluge holds: Deluge cannot cut its
    list, so ``total`` is exact. ``state`` is Deluge's word, and with the whole session paused
    (``session_paused``) every torrent reads Paused. ``progress`` is a fraction, null for a torrent
    in Error (Deluge reports 100 there). ``note`` says why every name, label and tracker host is
    hidden, when the answer holds more tracker values than one call can mask, and when the Label
    plugin is off."""

    kind = KIND
    # The shared page's items are its own ``Torrent``: this one adds ``error``. The registry wants
    # a ``list`` here, which mypy takes as invariant, so the narrowing is allowed.
    items: list[Torrent]  # type: ignore[assignment]
    session_paused: bool | None


def _tracker_urls(item: Mapping[str, Any], budget: Budget) -> Iterator[str]:
    """The tracker URLs of one torrent: each ``url`` of its ``trackers``."""
    trackers = item.get("trackers")
    if not isinstance(trackers, list):
        return
    for tracker in trackers:
        url = tracker.get("url") if isinstance(tracker, dict) else None
        if isinstance(url, str):
            yield url


_LOCKS: Final[dict[str, anyio.Lock]] = {}


def _lock(instance: str) -> anyio.Lock:
    """The lock of ``instance``'s whole-library read."""
    return _LOCKS.setdefault(instance, anyio.Lock())


POOL: Final = anyio.CapacityLimiter(2)  # the threads that declare and mask (#352)


def _text(field: str, value: object, declared: masker.Declared | None) -> str | None:
    return tq.field(KIND, field, value, declared)


def _host(value: object, declared: masker.Declared | None) -> str | None:
    """Deluge's ``tracker_host``, a name or an address with no scheme or path."""
    if not isinstance(value, str) or _PLAIN_HOST.fullmatch(value) is None:
        return None
    return tq.tracker_host(KIND, f"//{value}", declared)


def _progress(item: Mapping[str, Any]) -> float | None:
    """Deluge's 0 to 100 as a fraction. A torrent in Error reads 100 there, which says nothing, and
    one that is Moving reports the share of its files moved, not of the download."""
    found = number(item.get("progress"))
    if found is None or item.get("state") in ("Error", "Moving"):
        return None
    return min(1.0, max(0.0, found / 100))


def _torrent(item: Mapping[str, Any], declared: masker.Declared | None, now: float) -> Torrent:
    """One torrent; with no ``declared`` (the answer was over the cap), its name, label and tracker
    host are the redaction marker."""
    ratio = number(item.get("ratio"))
    size = whole(item.get("total_size"))
    quiet = number(item.get("time_since_transfer"))
    seeding = whole(item.get("seeding_time"))
    return Torrent(
        name=_text("torrent.name", item.get("name"), declared),
        download=item.get("download"),
        category=_text("torrent.category", item.get("label"), declared),
        state=word(item.get("state")),
        standing=_standing(item),
        progress=_progress(item),
        ratio=None if ratio is None or ratio < 0 else ratio,  # -1 is Deluge's "no data yet"
        size=None if not size or size < 0 else size,  # 0 until Deluge has the torrent's metadata
        seeding_time=None if seeding is None or seeding < 0 else seeding,
        added=_time(item.get("time_added")),
        completed=_time(item.get("completed_time")),
        last_activity=None if quiet is None or quiet < 0 else _time(now - quiet),
        tracker=_host(item.get("tracker_host"), declared),
        private=flag(item.get("private")),
        error=_text("torrent.error", _error(item), declared),
    )


def _project(listed: list[Any], limit: int, now: float) -> tuple[list[Torrent], str | None]:
    """The torrents shown, and the note if they are hidden. Runs in a worker thread."""
    return tq.project(
        KIND,
        listed,
        limit,
        urls=_tracker_urls,
        build=lambda item, declared: _torrent(item, declared, now),
        texts=lambda item: (item.get("name"), item.get("label"), _error(item)),
        # Every torrent is read whatever the arguments are.
        limit_reads_less=False,
        category_reads_less=False,
    )


def _keep(item: Mapping[str, Any]) -> dict[str, Any]:
    """One torrent cut to the keys asked for, and each tracker to its ``url``: an entry also holds
    ``last_error``, ``message`` and ``endpoints``, free text that can repeat a URL."""
    kept = {n: item[n] for n in TORRENT_KEYS if n in item}
    trackers = kept.get("trackers")
    if isinstance(trackers, list):
        kept["trackers"] = [
            {"url": t["url"]}
            for t in trackers
            if isinstance(t, dict) and isinstance(t.get("url"), str)
        ]
    return kept


def _identified(item: dict[str, Any], key: str) -> dict[str, Any]:
    """``item`` with its download code, and its name without the hash (its key in Deluge's answer),
    which a torrent has as a name until Deluge has its metadata."""
    item["download"] = download_code.code(key)
    if "name" in item:
        item["name"] = download_code.hide(item["name"], key)
    return item


def _cut(listed: object, instance: str) -> list[dict[str, Any]]:
    """The torrents of Deluge's answer (its hash is the key and is dropped), newest first, each cut
    to the keys asked for."""
    found = read_keyed(listed, KIND, instance, *TORRENT_KEYS)
    items = [
        (number(v.get("time_added")) or 0.0, k, _identified(_keep(v), k)) for k, v in found.items()
    ]
    items.sort(key=lambda item: (-item[0], item[1]))
    return [item[2] for item in items]


async def _library(client: ServiceClient, instance: str) -> list[dict[str, Any]]:
    """Every torrent, newest first, each cut to the keys asked for. A list of every torrent is up
    to 48 MiB and about seven times that in memory while it is parsed and cut: one such read at a
    time for each instance."""
    async with _lock(instance):
        answer = await _call(client, "torrents", threaded=True)
        return await masking(POOL, _cut, answer, instance)


def _has_label(item: Mapping[str, Any], wanted: str | None, state: TorrentState) -> bool:
    if wanted is not None and item.get("label") != wanted:
        return False
    return state is TorrentState.ALL or item.get("state") == state.value


async def torrents(context: ToolContext, arguments: TorrentsInput) -> Torrents:
    instance = choose_instance(context, KIND, arguments.instance)
    client = context.client(instance)  # one client, so one login, for every call
    try:
        await _daemon(client)
        paused = flag(await _call(client, "paused"))
        listed = await _library(client, instance)
    finally:
        await client.aclose()
    now = _now()
    matching = [
        i
        for i in listed
        if _has_label(i, arguments.category, arguments.state)
        and (arguments.download is None or i.get("download") == arguments.download)
    ]
    page = matching[arguments.offset : arguments.offset + arguments.limit]
    # Every torrent declares its tracker URLs' values, the page's first, since a name on the page
    # can quote a tracker of one that is not.
    on_page = {id(i) for i in page}
    ordered = [*page, *(i for i in listed if id(i) not in on_page)]
    projected, note = await masking(POOL, _project, ordered, len(page), now)
    if arguments.download is not None:
        note = tq.lookup_note(note)
    plugin = bool(listed) and not any("label" in i for i in listed)
    notes = [n for n in (note, _NO_LABELS if plugin else None) if n is not None]
    return Torrents(
        instance=instance,
        total=len(matching),
        returned=len(projected),
        truncated=arguments.offset + len(page) < len(matching),
        items=projected,
        note=" ".join(notes) or None,
        session_paused=paused,
    )


# --- deluge_categories --------------------------------------------------------------------------


class Categories(tq.Categories):
    """Deluge's label names (the Label plugin's), masked as ``deluge_torrents`` masks them, with
    the tracker values of every torrent. ``note`` says so if the plugin is off, or if the names are
    all hidden instead."""

    kind = KIND
    note: str | None = None

    def text(self) -> str:
        if self.note is None:
            return super().text()
        # Before the list, so that a text that is cut keeps it.
        head, _, names = super().text().partition("\n")
        return "\n".join((head, self.note, names))


async def categories(context: ToolContext, arguments: InstanceInput) -> Categories:
    instance = choose_instance(context, KIND, arguments.instance)
    client = context.client(instance)
    try:
        await _daemon(client)
        # Deluge keeps answering label.get_labels with the old labels after the plugin is turned
        # off (a running 2.2.0 with made-up data), so the enabled plugins say whether it is on.
        enabled = as_list(await _call(client, "plugins"), KIND, instance)
        if "Label" not in enabled:
            return Categories(instance=instance, categories=[], note=_NO_LABELS)
        try:
            answer = as_list(await _call(client, "labels", allow_unknown=True), KIND, instance)
        except _UnknownMethod:
            return Categories(instance=instance, categories=[], note=_NO_LABELS)
        names = sorted(map(str, answer))
        # The torrents are read for their tracker values alone (#661). Where they can't be, no
        # name is shown.
        listed: list[dict[str, Any]] = []
        unread: str | None = None
        if names:
            try:
                listed = await _library(client, instance)
            except ResponseTooLarge:
                unread = tq.NAMES_HIDDEN
            except (ServiceError, ToolError):
                unread = tq.NAMES_UNREAD
    finally:
        await client.aclose()
    if unread is None:
        shown, note = await masking(POOL, tq.mask_categories, KIND, names, listed, _tracker_urls)
    else:
        shown = {name: tq.field(KIND, "category.name", name, None) for name in names}
        note = unread
    return Categories(
        instance=instance,
        categories=[n for name in names if (n := shown[name]) is not None],
        note=note,
    )


TOOLS: Final = (
    ToolSpec(
        name="deluge_transfer",
        title="Deluge transfer",
        description=(
            "Deluge's connection status, current speeds, session totals, speed limits, free space "
            "in the download folder, whether the whole session is paused, and the seed limit "
            "every torrent starts with."
        ),
        service=KIND,
        input_model=InstanceInput,
        output_model=Transfer,
        run=transfer,
        requests=("connected", "session", "config", "free_space", "paused"),
    ),
    ToolSpec(
        name="deluge_torrents",
        title="Deluge torrents",
        description=(
            "Torrents, newest first: name, label, state (Deluge's own word) and standing (the same "
            "words as the other download clients: queued, paused, checking, failed), progress, "
            "ratio, size, seeding time, "
            "times, the tracker's host and the error Deluge reports (its own text for a torrent "
            "in Error, or a tracker's error, masked: a link with a key in it is hidden, and a "
            "path follows the owner's setting). The total is exact. `download` is a code for the "
            "torrent (not its hash): the same code in a queue or history of Sonarr or Radarr means"
            " the same download, and the `download` argument lists that one. Never a tracker URL, "
            "hash or peer. An answer that is more than one call can mask (many or long tracker "
            "values, a name, error or URL that is too long, or over 10 seconds of work) hides "
            "every name, label, error and host, and says so in `note`. Deluge does not tell a "
            "torrent that is stalled from one that is downloading (`standing` is never "
            "`stalled`), and this tool gives no speed or peers for a torrent: `last_activity` "
            "and the overall rate in deluge_transfer are the hints. `last_activity` is the last "
            "transfer in either direction, down or up; null means none yet."
        ),
        service=KIND,
        input_model=TorrentsInput,
        output_model=Torrents,
        run=torrents,
        requests=("connected", "paused", "torrents"),
    ),
    ToolSpec(
        name="deluge_categories",
        title="Deluge labels",
        description=(
            "Deluge's label names (the Label plugin's). Never any other setting. The torrents are "
            "read to hide their trackers' passkeys and user names in the names; where that can't "
            "be done every name is hidden, and `note` says so."
        ),
        service=KIND,
        input_model=InstanceInput,
        output_model=Categories,
        run=categories,
        requests=("connected", "plugins", "labels", "torrents"),
    ),
)

DELUGE: Final = ServiceKind(
    values=frozenset(
        {
            ValueKind.ADDRESS,
            ValueKind.EMAIL,
            ValueKind.FILE_PATH,
            ValueKind.USER_NAME,
            ValueKind.TRACKER_NAME,
        }
    ),
    schema=SCHEMA,
    request_list=REQUESTS,
    probe=probe,
    probe_requests=("connected", "version"),
    tools=TOOLS,
    login=LOGIN,
    max_response_bytes=MAX_RESPONSE,
)

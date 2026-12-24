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
from collections.abc import Iterable, Iterator, Mapping
from enum import StrEnum
from functools import lru_cache
from typing import Any, Final

import anyio
from pydantic import Field

from mcparr import download_code
from mcparr.config import KindSchema
from mcparr.kinds import torrents as tq
from mcparr.kinds.base import Probe, ServiceKind, clean_version
from mcparr.kinds.common import (
    InstanceInput,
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
from mcparr.kinds.torrents import Torrent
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


class TorrentsInput(tq.DownloadInput):
    filter: TorrentFilter = Field(default=TorrentFilter.ALL, description="Which torrents")
    category: str | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        pattern=r"^[^\x00-\x1f\x7f]+$",
        description="Only torrents in this category",
    )


class Torrents(tq.Torrents):
    """A page of torrents. ``total`` is known only when no filter or category was asked for:
    qBittorrent counts every torrent, and a filtered count would mean reading them all. ``note``
    says why every name, category and tracker host is hidden, when the answer holds more tracker
    values than one call can mask (:data:`MAX_DECLARED`)."""

    kind = KIND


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
        progress=number(item.get("progress")),
        ratio=number(item.get("ratio")),
        size=whole(item.get("size")),
        seeding_time=whole(item.get("seeding_time")),
        added=tq.unix_time(item.get("added_on")),
        completed=tq.unix_time(item.get("completion_on")),
        last_activity=tq.unix_time(item.get("last_activity")),
        tracker=tq.tracker_host(KIND, item.get("tracker"), declared),
        private=flag(item.get("private")),
    )


def _hash(item: object) -> object:
    return item.get("hash") if isinstance(item, dict) else None


def _text(field: str, value: object, declared: masker.Declared | None) -> str | None:
    return tq.field(KIND, field, value, declared)


def _project(listed: list[Any], limit: int) -> tuple[list[Torrent], str | None]:
    """The torrents shown, and the note if they are hidden (:func:`mcparr.kinds.torrents.project`).
    Runs in a worker thread."""
    return tq.project(
        KIND,
        listed,
        limit,
        urls=_tracker_urls,
        build=_torrent,
        texts=lambda item: (item.get("name"), item.get("category")),
    )


async def torrents(context: ToolContext, arguments: TorrentsInput) -> Torrents:
    instance = choose_instance(context, KIND, arguments.instance)
    # One more than asked for tells whether some were left, without reading every torrent.
    query: dict[str, str | int] = {"filter": arguments.filter.value}
    if arguments.download is None:
        query["limit"] = arguments.limit + 1
    if arguments.category is not None:
        query["category"] = arguments.category
    unfiltered = (
        arguments.filter is TorrentFilter.ALL
        and arguments.category is None
        and arguments.download is None
    )
    client = context.client(instance)  # one client, so one login, for both reads
    try:
        listed = as_list(await get_json(client, "torrents", query=query), KIND, instance)
        counted = await get_json(client, "count") if unfiltered else None
    finally:
        await client.aclose()
    if arguments.download is not None:
        # A code can't be turned back into a hash, so the torrents are read and each one's code is
        # compared: the one that has it is the answer.
        listed = [t for t in listed if download_code.is_for(arguments.download, _hash(t))]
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


class Categories(tq.Categories):
    kind = KIND


async def categories(context: ToolContext, arguments: InstanceInput) -> Categories:
    instance = choose_instance(context, KIND, arguments.instance)
    data = await read(context, instance, "categories")
    if not isinstance(data, dict):
        raise unexpected(KIND, instance)
    return Categories(instance=instance, categories=tq.category_names(KIND, sorted(data)))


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
            "times and the tracker's host. The total is given only without a filter, category or "
            "download. `download` is a code for the torrent (not its hash): the same code in a "
            "queue or history of Sonarr or Radarr means the same download, and the `download` "
            "argument lists that one. "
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

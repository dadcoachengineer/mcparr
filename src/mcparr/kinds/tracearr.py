"""Tracearr (issue #391): what is playing, play history, what was watched, and rule violations.

Tracearr (read 2026-12-24 at v3.4.0, ``apps/server/src/routes/publicV2/`` and
``routes/publicV2.openapi.ts``; AGPL-3.0, read for facts only: paths, field names and values, and
nothing copied. ``publicV2/`` is the same in v3.3.3) watches Plex, Jellyfin and Emby servers. Its
public API v2 answers under ``[<base path>]/api/v2/public/``, every route a GET behind
``authenticatePublicApi`` (``plugins/auth.ts``).

**One key reaches more than this.** Tracearr has no read-only key, and the same key is accepted by
its v1 public API, which has ``POST /api/v1/public/streams/:id/terminate``. MCParr's request list
holds GET under ``/api/v2/public/`` only, each path exact, and the one id a path takes is checked
by ``{id:uuid}``, so no tool, argument or crafted id can reach a POST, a v1 path or any other path.
The version is read from v2 (``GET /servers`` answers ``tracearr_version``), so v1's ``/health``,
the one place v1 would have been needed, is not on the list.

Requests, each confirmed in the files named:

- ``GET /servers`` (the probe, and ``tracearr_status``; ``servers.ts``): Tracearr's own database
  and the health its poller cached in Redis. A server is never contacted.
- ``GET /streams`` (``streams.ts``): the sessions Tracearr cached, with their identity from its
  database. ``summary`` is never sent.
- ``GET /history`` (``history.ts``, ``shared.ts``): Tracearr's database. Only the filters named
  below are sent; ``media_id`` and ``rating_key``, which resolve a title, are not.
- ``GET /watched-media`` (``watchedMedia.ts``) and ``GET /top-media`` (``topMedia.ts``): Tracearr's
  database and a cache in its own Redis.
- ``GET /violations`` and ``GET /violations/{id}`` (``violations.ts``): its database.

None of them asks a media server, an indexer, a tracker, a metadata provider or a news server (PRD
R1): the ``fetch`` calls in ``services/imageProxy.ts`` serve the image proxy, which the URL
builders ``buildPosterUrl`` and ``buildAvatarUrl`` only point at, and no route here calls it.

The key goes in ``Authorization: Bearer <key>`` (``authenticatePublicApi``), never in a URL.
Tracearr refuses a key that does not start with ``trr_pub_`` and one that is not an owner's.

Violations: ``data`` is free-form and holds, for a session rule, the client's ``ipAddress`` and
the session's ``mediaTitle``. It is never returned. What is named: the rule's name, its severity,
when, the user, and for each condition that matched, a fixed phrase for its ``field`` (a closed
list in ``packages/shared/src/automations/conditions.ts``), its operator, and its threshold and
actual value only for a field that is a number. A condition on a country, an address range, a
client, a user or a library gives its phrase and no value. Tracearr's v2 schema has no location.

The key is limited per minute (240 unless the owner changed ``publicApiRateLimitPerMinute``;
``publicV2/rateLimitCache.ts``), by one budget for every v2 route. Each tool sends one request.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from enum import StrEnum
from typing import Any, Final, Self

from pydantic import Field, model_validator

from mcparr.kinds.base import Probe, ServiceKind, clean_version
from mcparr.kinds.common import (
    InstanceInput,
    as_dict,
    as_list,
    choose_instance,
    get_json,
    number,
    plain_word,
    text,
    when,
    whole,
    word,
)
from mcparr.kinds.servarr import schema
from mcparr.masking_policy import ValueKind
from mcparr.outbound.client import ServiceClient, ServiceError
from mcparr.outbound.rules import RequestList, RequestRule
from mcparr.safety import masker
from mcparr.safety.shown import declare, declared_names
from mcparr.safety.urls import url_literals
from mcparr.tools.registry import ToolContext, ToolItem, ToolOutput, ToolSpec

KIND: Final = "tracearr"
MAX_SESSIONS: Final = 100
MAX_SERVERS: Final = 50
MAX_PAGE: Final = 100
DEFAULT_PAGE: Final = 25
RATE_LIMIT: Final = 240

SCHEMA: Final = schema(KIND)
_API: Final = "/api/v2/public"

REQUESTS: Final = RequestList(
    kind=KIND,
    rules=(
        RequestRule("servers", "GET", f"{_API}/servers"),
        RequestRule("streams", "GET", f"{_API}/streams"),
        RequestRule(
            "history",
            "GET",
            f"{_API}/history",
            free_query=frozenset(
                {
                    "pageSize",
                    "cursor",
                    "user_id",
                    "media_type",
                    "watched",
                    "since",
                    "until",
                    "imdb_id",
                    "tmdb_id",
                    "tvdb_id",
                }
            ),
        ),
        RequestRule(
            "watched",
            "GET",
            f"{_API}/watched-media",
            free_query=frozenset({"pageSize", "cursor", "user_id", "media_type", "min_state"}),
        ),
        RequestRule(
            "top",
            "GET",
            f"{_API}/top-media",
            free_query=frozenset({"pageSize", "cursor", "media_type", "days", "sort"}),
        ),
        RequestRule(
            "violations",
            "GET",
            f"{_API}/violations",
            free_query=frozenset(
                {"pageSize", "cursor", "user_id", "severity", "acknowledged", "since", "until"}
            ),
        ),
        RequestRule("violation", "GET", f"{_API}/violations/{{id:uuid}}"),
    ),
)

# --- arguments -----------------------------------------------------------------------------------

_UUID: Final = r"^[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}$"
_CURSOR: Final = re.compile(r"[A-Za-z0-9_=-]{1,512}")
_DAY: Final = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_UUID_VALUE: Final = re.compile(_UUID)

_MOMENT: Final = (
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}"
    r"(T[0-9]{2}:[0-9]{2}(:[0-9]{2}(\.[0-9]{1,6})?)?(Z|[+-][0-9]{2}:[0-9]{2}))?$"
)


def _user_id(description: str = "A Tracearr user id, from an earlier result") -> Any:
    return Field(default=None, pattern=_UUID, max_length=36, description=description)


def _moment(description: str) -> Any:
    return Field(default=None, pattern=_MOMENT, max_length=40, description=description)


class PageInput(InstanceInput):
    limit: int = Field(
        default=DEFAULT_PAGE, ge=1, le=MAX_PAGE, description=f"Most items (1 to {MAX_PAGE})"
    )
    cursor: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z0-9_=-]{1,512}$",
        max_length=512,
        description="next_cursor of the last result, to read the page after it",
    )


# --- the answer of Tracearr ---------------------------------------------------------------------


def _clear(error: ServiceError, rule: str = "") -> ServiceError:
    """A refused request, said as what it means. Tracearr's own message is not repeated."""
    reasons = {
        400: "Tracearr refused the arguments as invalid",
        401: "Tracearr refused the API key: it is wrong, was replaced in Tracearr's settings, "
        "or is not a key from there",
        403: "the API key is not an owner account's, which Tracearr's public API needs",
        404: "Tracearr has no such route or record: check the URL, including any base path, "
        "and that Tracearr is a release with public API v2",
        429: f"Tracearr's limit on requests for this key is reached ({RATE_LIMIT} a minute "
        "unless its owner changed it); wait a minute and ask again. Each tool here sends "
        "one request",
    }
    reason = reasons.get(error.status) if error.status is not None else None
    if rule == "violation" and error.status == 404:
        # violations.ts answers 404 for an id it has none of, and for one an owner dismissed.
        reason = "Tracearr has no violation with that id, or it was dismissed"
    if reason is None:
        return error
    return ServiceError(error.kind, error.instance, reason, error.status)


async def _get(
    context: ToolContext,
    instance: str,
    rule: str,
    *,
    path: Mapping[str, str] | None = None,
    query: Mapping[str, str | int] | None = None,
) -> Any:
    client = context.client(instance)
    try:
        return await get_json(client, rule, path=path, query=query)
    except ServiceError as error:
        raise _clear(error, rule) from None
    finally:
        await client.aclose()


def headers(credentials: Mapping[str, str]) -> Mapping[str, str]:
    return {"Authorization": f"Bearer {credentials['api_key']}"}


def _rows(value: object, instance: str) -> tuple[list[dict[str, Any]], str | None]:
    """The records of a cursor page (``data``) and its ``meta.nextCursor``, if it has a usable
    one."""
    page = as_dict(value, KIND, instance)
    rows = [r for r in as_list(page.get("data"), KIND, instance) if isinstance(r, dict)]
    meta = page.get("meta")
    cursor = meta.get("nextCursor") if isinstance(meta, dict) else None
    ok = isinstance(cursor, str) and _CURSOR.fullmatch(cursor) is not None
    return rows, cursor if ok and isinstance(cursor, str) else None


def _query(arguments: PageInput) -> dict[str, str | int]:
    query: dict[str, str | int] = {"pageSize": arguments.limit}
    if arguments.cursor is not None:
        query["cursor"] = arguments.cursor
    return query


def _identity(value: object) -> str | None:
    """An id a client passes back, as Tracearr wrote it, if it is a UUID."""
    if isinstance(value, str) and _UUID_VALUE.fullmatch(value):
        return word(value, max_length=36, identifier=True)
    return None


def _seconds(value: object) -> int | None:
    """Whole seconds of a length in milliseconds."""
    ms = number(value)
    return None if ms is None or ms < 0 or ms > 1e12 else int(ms // 1000)


def _count(value: object) -> int | None:
    found = whole(value)
    return found if found is not None and found >= 0 else None


def _percent(value: object) -> float | None:
    found = number(value)
    return None if found is None or found < 0 else min(round(found, 1), 100.0)


def _day(value: object) -> str | None:
    return value if isinstance(value, str) and _DAY.fullmatch(value) else None


def _flag(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


_DECISION_WORDS: Final = {"directplay": "direct play", "copy": "copy", "transcode": "transcode"}


def _decision(item: Mapping[str, Any]) -> str | None:
    """One word for how the stream is played, as Tautulli says it: transcode if either track is
    transcoded, else copy if either is copied, else direct play."""
    both = {_DECISION_WORDS.get(str(item.get(k))) for k in ("video_decision", "audio_decision")}
    if "transcode" in both or item.get("is_transcode") is True:
        return "transcode"
    if "copy" in both:
        return "copy"
    return "direct play" if "direct play" in both else None


def _decision_word(value: object) -> str | None:
    return word(_DECISION_WORDS.get(str(value)), max_length=20)


def _urls_of(item: Mapping[str, Any]) -> list[str]:
    """The addresses a record holds and the tools never return: an avatar, a poster."""
    user = item.get("user")
    inner = user if isinstance(user, dict) else {}
    found = [
        item.get(name)
        for name in ("user_thumb", "user_avatar_url", "thumb_path", "poster_url", "thumb_url")
    ] + [inner.get(name) for name in ("thumb_url", "avatar_url")]
    return [v for v in found if isinstance(v, str) and v]


def _read(url: str) -> list[masker.Literal]:
    """What an address that is never returned holds that must stay hidden (a token in its
    query). A path with no scheme is read as a path on a made-up host."""
    whole_url = url if "://" in url else f"http://x{'' if url.startswith('/') else '/'}{url}"
    return list(url_literals(whole_url))


def _calls_declared(rows: Sequence[Mapping[str, Any]], names: Sequence[object]) -> masker.Declared:
    """What a call read and declares sensitive: its users' display names (shown or hidden by the
    setting, see :func:`declare`), the credentials in the avatar and poster addresses it does not
    return, and the client address a violation records and never returns (an address is hidden by
    its shape too)."""
    declare(ValueKind.DISPLAY_NAME, names)
    found: set[masker.Literal] = set()
    for row in rows:
        for url in _urls_of(row):
            found.update(_read(url))
        data = row.get("data")
        ip = data.get("ipAddress") if isinstance(data, dict) else None
        if isinstance(ip, str) and ip.strip():
            found.add(masker.Literal(ip, masker.Category.ADDRESS))
    held = declared_names()
    if held is not None:
        found.update(held.literals)
    return masker.Declared(tuple(sorted(found, key=lambda lit: (lit.value, lit.category))))


def _user_names(rows: list[dict[str, Any]]) -> list[object]:
    out: list[object] = []
    for row in rows:
        user = row.get("user")
        out.append(user.get("username") if isinstance(user, dict) else row.get("username"))
    return out


class CursorPage(ToolOutput):
    """A page of a list that Tracearr pages by cursor: it has no total."""

    instance: str
    returned: int
    truncated: bool = Field(description="True if Tracearr has more, from next_cursor")
    next_cursor: str | None = Field(description="Pass as cursor to read the page after this one")

    def first(self, count: int) -> Self:
        # What was cut off is not what next_cursor leads to, so no cursor is given.
        return super().first(count).model_copy(update={"next_cursor": None})


# --- tracearr_status ------------------------------------------------------------------------------


class Server(ToolItem):
    name: str | None = Field(description="The media server's name in Tracearr")
    type: str | None = Field(description="plex, jellyfin or emby")
    status: str | None = Field(description="up, down or unknown, from Tracearr's own checks")
    reason: str | None = Field(description="Why Tracearr thinks it is down, if it does")
    historical: bool | None = Field(description="True for a server kept only for its history")
    active_streams: int | None
    version: str | None = Field(description="The media server's version")


class Status(ToolOutput):
    instance: str
    version: str | None = Field(description="Tracearr's version")
    server_count: int
    down_count: int
    servers: list[Server]
    more_servers: bool

    def text(self) -> str:
        lines = [
            f"{KIND} {self.instance}: version {self.version or 'unknown'}, "
            f"{self.server_count} media servers ({self.down_count} down)"
        ]
        for s in self.servers:
            streams = f", {s.active_streams} streams" if s.active_streams else ""
            lines.append(f"{s.name or '?'} ({s.type or '?'}): {s.status or '?'}{streams}")
        return "\n".join(lines)


def _server(item: Mapping[str, Any], declared: masker.Declared) -> Server:
    return Server(
        name=text(KIND, "server.name", item.get("server_name"), max_length=100, declared=declared),
        type=word(item.get("server_type"), max_length=20),
        status=word(item.get("status"), max_length=20),
        reason=text(KIND, "server.reason", item.get("reason"), max_length=200, declared=declared),
        historical=_flag(item.get("historical")),
        active_streams=_count(item.get("active_streams")),
        version=clean_version(item.get("version")),
    )


def _servers(value: object, instance: str) -> tuple[list[dict[str, Any]], str | None]:
    found = as_dict(value, KIND, instance)
    rows = [r for r in as_list(found.get("data"), KIND, instance) if isinstance(r, dict)]
    return rows, clean_version(found.get("tracearr_version"))


async def probe(client: ServiceClient) -> Probe:
    try:
        value = await get_json(client, "servers")
    except ServiceError as error:
        raise _clear(error) from None
    rows, version = _servers(value, client.instance)
    live = [r for r in rows if r.get("historical") is not True]
    down = sum(1 for r in live if r.get("status") == "down")
    note = f"{down} of {len(live)} media servers are down" if down else None
    return Probe(version=version, note=note)


async def status(context: ToolContext, arguments: InstanceInput) -> Status:
    instance = choose_instance(context, KIND, arguments.instance)
    rows, version = _servers(await _get(context, instance, "servers"), instance)
    declared = _calls_declared([], [])
    live = [r for r in rows if r.get("historical") is not True]
    return Status(
        instance=instance,
        version=version,
        server_count=len(rows),
        down_count=sum(1 for r in live if r.get("status") == "down"),
        servers=[_server(r, declared) for r in rows[:MAX_SERVERS]],
        more_servers=len(rows) > MAX_SERVERS,
    )


# --- tracearr_streams ----------------------------------------------------------------------------


class Session(ToolItem):
    user: str | None = Field(description="The user's display name in Tracearr")
    title: str | None
    show: str | None = Field(description="The show for an episode, the artist for a track")
    media_type: str | None
    state: str | None = Field(description="playing or paused")
    progress_percent: float | None
    transcode_decision: str | None = Field(description="direct play, copy or transcode")
    video_decision: str | None
    audio_decision: str | None
    transcode_reasons: list[str] = Field(
        description="Why the media server transcodes, in its own words"
    )
    source_resolution: str | None = Field(description="The file's resolution, such as 1080p")
    product: str | None = Field(description="The app playing it")
    bandwidth_kbps: int | None
    live: bool | None = Field(description="True for live TV")
    server: str | None
    server_type: str | None


class Streams(ToolOutput):
    instance: str
    stream_count: int
    direct_play: int | None
    direct_stream: int | None
    transcode: int | None
    total_bandwidth_kbps: int | None = Field(
        description="The streams' bitrates added up, of all, not only those shown"
    )
    sessions: list[Session]
    more_sessions: bool

    def text(self) -> str:
        lines = [
            f"{KIND} {self.instance}: {self.stream_count} streams "
            f"({self.direct_play or 0} direct play, {self.direct_stream or 0} direct stream, "
            f"{self.transcode or 0} transcode)"
        ]
        for s in self.sessions:
            what = f"{s.show} - {s.title}" if s.show else (s.title or "(unknown)")
            progress = (
                "live"
                if s.live
                else f"{s.progress_percent if s.progress_percent is not None else '?'}%"
            )
            why = f"; {', '.join(s.transcode_reasons)}" if s.transcode_reasons else ""
            lines.append(
                f"{s.user or '?'}: {what} ({s.state or '?'}, {progress}, "
                f"{s.transcode_decision or '?'}{why})"
            )
        return "\n".join(lines)


def _reasons(info: object, declared: masker.Declared) -> list[str]:
    found = info.get("reasons") if isinstance(info, dict) else None
    if not isinstance(found, list):
        return []
    shown = (
        text(KIND, "session.transcode_reason", r, max_length=100, declared=declared)
        for r in found[:5]
    )
    return [s for s in shown if s is not None]


def _show(item: Mapping[str, Any], media_type: str | None) -> object:
    if media_type == "track":
        return item.get("artist_name")
    return item.get("show_title") if media_type == "episode" else None


def _session(item: Mapping[str, Any], declared: masker.Declared) -> Session:
    media_type = plain_word(item.get("media_type"), max_length=20)
    duration = number(item.get("duration_ms"))
    progress = number(item.get("progress_ms"))
    percent = (
        _percent(progress * 100 / duration)
        if progress is not None and duration is not None and duration > 0
        else None
    )
    return Session(
        user=text(KIND, "session.user", item.get("username"), max_length=100, declared=declared),
        title=text(KIND, "session.title", item.get("media_title"), declared=declared),
        show=text(KIND, "session.show", _show(item, media_type), declared=declared),
        media_type=word(media_type, max_length=20),
        state=word(item.get("state"), max_length=20),
        progress_percent=None if media_type == "live" else percent,
        transcode_decision=_decision(item),
        video_decision=_decision_word(item.get("video_decision")),
        audio_decision=_decision_word(item.get("audio_decision")),
        transcode_reasons=_reasons(item.get("transcode_info"), declared),
        source_resolution=word(item.get("resolution"), max_length=20),
        product=text(
            KIND, "session.product", item.get("product"), max_length=100, declared=declared
        ),
        bandwidth_kbps=_count(item.get("bitrate")),
        live=None if media_type is None else media_type == "live",
        server=text(
            KIND, "session.server", item.get("server_name"), max_length=100, declared=declared
        ),
        server_type=word(item.get("server_type"), max_length=20),
    )


async def streams(context: ToolContext, arguments: InstanceInput) -> Streams:
    instance = choose_instance(context, KIND, arguments.instance)
    found = as_dict(await _get(context, instance, "streams"), KIND, instance)
    items = [i for i in as_list(found.get("data", []), KIND, instance) if isinstance(i, dict)]
    summary = found.get("summary")
    counts = summary if isinstance(summary, dict) else {}
    declared = _calls_declared(items, _user_names(items))
    total = _count(counts.get("total"))
    rates = [b for b in (_count(i.get("bitrate")) for i in items) if b is not None]
    return Streams(
        instance=instance,
        stream_count=total if total is not None else len(items),
        direct_play=_count(counts.get("direct_plays")),
        direct_stream=_count(counts.get("direct_streams")),
        transcode=_count(counts.get("transcodes")),
        total_bandwidth_kbps=sum(rates) if rates or not items else None,
        sessions=[_session(i, declared) for i in items[:MAX_SESSIONS]],
        more_sessions=len(items) > MAX_SESSIONS,
    )


# --- tracearr_history ----------------------------------------------------------------------------


class Media(StrEnum):
    MOVIE = "movie"
    EPISODE = "episode"
    TRACK = "track"
    LIVE = "live"


class HistoryInput(PageInput):
    media_type: Media | None = Field(default=None, description="Only plays of this media type")
    watched: bool | None = Field(
        default=None, description="True for plays to the watched mark, false for those short of it"
    )
    since: str | None = _moment("Only plays from then on: a date (UTC) or an ISO 8601 time")
    until: str | None = _moment("Only plays up to then")
    user_id: str | None = _user_id()
    imdb_id: str | None = Field(default=None, pattern=r"^tt[0-9]{1,10}$", max_length=12)
    tmdb_id: int | None = Field(default=None, ge=1, le=2_000_000_000)
    tvdb_id: int | None = Field(default=None, ge=1, le=2_000_000_000)


class Play(ToolItem):
    started: str | None
    stopped: str | None
    play_seconds: int | None = Field(description="Time played, pauses left out")
    user: str | None = Field(description="The user's display name in Tracearr")
    user_id: str | None = Field(description="Tracearr's id for the user, to filter by")
    title: str | None
    show: str | None = Field(description="The show for an episode, the artist for a track")
    media_type: str | None
    year: int | None
    season: int | None
    episode: int | None
    percent_complete: float | None
    watched: bool | None = Field(description="True if it was played to Tracearr's watched mark")
    transcode_decision: str | None
    product: str | None
    live: bool | None = Field(description="True if the play was live TV")
    server: str | None
    server_type: str | None
    imdb_id: str | None
    tmdb_id: int | None
    tvdb_id: int | None


class History(CursorPage):
    items_field = "items"

    items: list[Play]

    def text(self) -> str:
        more = "; more follows" if self.truncated else ""
        lines = [f"{KIND} {self.instance}: {self.returned} plays{more}"]
        for p in self.items:
            how = (
                "live"
                if p.live
                else f"{p.percent_complete if p.percent_complete is not None else '?'}%"
            )
            title = f"{p.show} - {p.title}" if p.show else (p.title or "(unknown)")
            lines.append(f"{p.started or '?'}: {p.user or '?'} played {title} ({how})")
        return "\n".join(lines)


def _imdb(value: object) -> str | None:
    return word(value, max_length=12) if isinstance(value, str) and value[:2] == "tt" else None


def _play(item: Mapping[str, Any], declared: masker.Declared) -> Play:
    media_type = plain_word(item.get("media_type"), max_length=20)
    numbered = media_type == "episode"
    user = item.get("user")
    inner = user if isinstance(user, dict) else {}
    return Play(
        started=when(item.get("started_at")),
        stopped=when(item.get("stopped_at")),
        play_seconds=_seconds(item.get("duration_ms")),
        user=text(KIND, "play.user", inner.get("username"), max_length=100, declared=declared),
        user_id=_identity(inner.get("id")),
        title=text(KIND, "play.title", item.get("media_title"), declared=declared),
        show=text(KIND, "play.show", _show(item, media_type), declared=declared),
        media_type=word(media_type, max_length=20),
        year=_count(item.get("year")),
        season=_count(item.get("season_number")) if numbered else None,
        episode=_count(item.get("episode_number")) if numbered else None,
        percent_complete=None if media_type == "live" else _percent(item.get("percent_complete")),
        watched=None if media_type == "live" else _flag(item.get("watched")),
        transcode_decision=_decision(item),
        product=text(KIND, "play.product", item.get("product"), max_length=100, declared=declared),
        live=None if media_type is None else media_type == "live",
        server=text(
            KIND, "play.server", item.get("server_name"), max_length=100, declared=declared
        ),
        server_type=word(item.get("server_type"), max_length=20),
        imdb_id=_imdb(item.get("imdb_id")),
        tmdb_id=_count(item.get("tmdb_id")),
        tvdb_id=_count(item.get("tvdb_id")),
    )


async def history(context: ToolContext, arguments: HistoryInput) -> History:
    instance = choose_instance(context, KIND, arguments.instance)
    query = _query(arguments)
    filters: dict[str, str | int | None] = {
        "media_type": None if arguments.media_type is None else arguments.media_type.value,
        "watched": None if arguments.watched is None else str(arguments.watched).lower(),
        "since": arguments.since,
        "until": arguments.until,
        "user_id": arguments.user_id,
        "imdb_id": arguments.imdb_id,
        "tmdb_id": arguments.tmdb_id,
        "tvdb_id": arguments.tvdb_id,
    }
    query.update({k: v for k, v in filters.items() if v is not None})
    rows, cursor = _rows(await _get(context, instance, "history", query=query), instance)
    declared = _calls_declared(rows, _user_names(rows))
    plays = [_play(r, declared) for r in rows[: arguments.limit]]
    return History(
        instance=instance,
        returned=len(plays),
        truncated=cursor is not None,
        next_cursor=cursor,
        items=plays,
    )


# --- tracearr_watched ----------------------------------------------------------------------------


class View(StrEnum):
    WATCHED = "watched"
    TOP = "top"


class TitleType(StrEnum):
    MOVIE = "movie"
    SHOW = "show"
    EPISODE = "episode"


class State(StrEnum):
    WATCHED = "watched"
    PARTIAL = "partial"


class Sort(StrEnum):
    PLAYS = "plays"
    WATCH_TIME = "watch_time"
    VIEWERS = "viewers"


class WatchedInput(PageInput):
    view: View = Field(
        default=View.WATCHED,
        description="watched: the titles that have been watched (or started). "
        "top: the most played titles of the last days",
    )
    media_type: TitleType = Field(
        default=TitleType.MOVIE, description="episode is for the watched view only"
    )
    min_state: State | None = Field(
        default=None, description="Watched view: partial also lists titles started, not finished"
    )
    user_id: str | None = _user_id("Watched view: only what this Tracearr user watched")
    days: int | None = Field(
        default=None, ge=1, le=365, description="Top view: the last this many days (default 30)"
    )
    sort: Sort | None = Field(
        default=None, description="Top view: rank by plays (default), watch_time or viewers"
    )

    @model_validator(mode="after")
    def _fits_its_view(self) -> Self:
        top = self.view is View.TOP
        if top and (self.min_state is not None or self.user_id is not None):
            raise ValueError("min_state and user_id are for the watched view only")
        if not top and (self.days is not None or self.sort is not None):
            raise ValueError("days and sort are for the top view only")
        if top and self.media_type is TitleType.EPISODE:
            raise ValueError("the top view lists movies or shows")
        return self


class Title(ToolItem):
    title: str | None
    show: str | None = Field(description="The show of an episode")
    media_type: str | None
    year: int | None
    season: int | None
    episode: int | None
    imdb_id: str | None
    tmdb_id: int | None
    tvdb_id: int | None
    watched_state: str | None = Field(description="watched or partial (watched view)")
    plays: int | None
    last_watched: str | None = Field(description="The last UTC day with activity")
    episodes_watched: int | None = Field(description="For a show: distinct episodes watched")
    episode_count: int | None = Field(description="For a show: episodes on the server")
    watch_seconds: int | None = Field(description="Top view: time watched in the window")
    viewers: int | None = Field(description="Top view: people with a play in the window")


class Watched(CursorPage):
    items_field = "items"

    view: str
    items: list[Title]

    def text(self) -> str:
        more = "; more follows" if self.truncated else ""
        lines = [f"{KIND} {self.instance}: {self.returned} titles ({self.view}){more}"]
        for t in self.items:
            what = f"{t.show} - {t.title}" if t.show else (t.title or "(unknown)")
            lines.append(
                f"{what}: {t.plays if t.plays is not None else '?'} plays, "
                f"last {t.last_watched or '?'}"
            )
        return "\n".join(lines)


def _title(item: Mapping[str, Any], declared: masker.Declared) -> Title:
    watch = _seconds(item.get("watch_time_ms"))
    return Title(
        title=text(KIND, "title.title", item.get("title"), declared=declared),
        show=text(KIND, "title.show", item.get("show_title"), declared=declared),
        media_type=word(item.get("media_type"), max_length=20),
        year=_count(item.get("year")),
        season=_count(item.get("season_number")),
        episode=_count(item.get("episode_number")),
        imdb_id=_imdb(item.get("imdb_id")),
        tmdb_id=_count(item.get("tmdb_id")),
        tvdb_id=_count(item.get("tvdb_id")),
        watched_state=word(item.get("watched_state"), max_length=20),
        plays=_count(item.get("plays")),
        last_watched=_day(item.get("last_watched_day")),
        episodes_watched=_count(item.get("episodes_watched")),
        episode_count=_count(item.get("episode_count")),
        watch_seconds=watch,
        viewers=_count(item.get("unique_users")),
    )


async def watched(context: ToolContext, arguments: WatchedInput) -> Watched:
    instance = choose_instance(context, KIND, arguments.instance)
    query = _query(arguments)
    query["media_type"] = arguments.media_type.value
    top = arguments.view is View.TOP
    if top:
        query["days"] = arguments.days if arguments.days is not None else 30
        query["sort"] = (arguments.sort or Sort.PLAYS).value
    else:
        if arguments.min_state is not None:
            query["min_state"] = arguments.min_state.value
        if arguments.user_id is not None:
            query["user_id"] = arguments.user_id
    rows, cursor = _rows(
        await _get(context, instance, "top" if top else "watched", query=query), instance
    )
    declared = _calls_declared([], [])
    titles = [_title(r, declared) for r in rows[: arguments.limit]]
    return Watched(
        instance=instance,
        view=arguments.view.value,
        returned=len(titles),
        truncated=cursor is not None,
        next_cursor=cursor,
        items=titles,
    )


# --- tracearr_violations -------------------------------------------------------------------------

# What each condition field a rule can test means, in words. The fields are the closed list in
# Tracearr's ``conditions.ts``; one it adds later is "another condition".
_KINDS: Final = {
    "concurrent_streams": "too many streams at once",
    "active_session_distance_km": "streams far apart (km)",
    "travel_speed_kmh": "impossible travel speed (km/h)",
    "unique_ips_in_window": "many different networks in a period",
    "unique_devices_in_window": "many different devices in a period",
    "inactive_days": "account unused for days",
    "downloads_in_window": "many downloads in a period",
    "download_bytes_in_window": "a lot downloaded in a period (bytes)",
    "current_pause_minutes": "paused for minutes now",
    "total_pause_minutes": "paused for minutes in all",
    "source_resolution": "resolution of the file",
    "output_resolution": "resolution being sent",
    "source_dynamic_range": "dynamic range of the file",
    "source_video_codec": "video codec of the file",
    "is_transcoding": "a transcode",
    "is_transcode_downgrade": "a transcode to a lower quality",
    "is_subtitle_burn_in": "subtitles burned into the picture",
    "source_bitrate_mbps": "bitrate of the file (Mbps)",
    "user_id": "a particular user",
    "trust_score": "the user's trust score",
    "account_age_days": "age of the account in days",
    "device_type": "a type of device",
    "client_name": "a particular app",
    "platform": "a platform",
    "is_local_network": "a local or outside network",
    "country": "a country",
    "ip_in_range": "an address range",
    "server_id": "a particular media server",
    "media_type": "a type of media",
    "season_number": "a season number",
    "episode_number": "an episode number",
    "library_item_type": "a type of library item",
    "library_name": "a particular library",
    "resolution_after": "resolution after a sync",
    "dynamic_range_after": "dynamic range after a sync",
    "video_codec_after": "video codec after a sync",
    "audio_channels_after": "audio channels after a sync",
    "file_size_after": "file size after a sync",
}
# Fields whose threshold and actual value are numbers that say nothing about a place, an address,
# a person or a library: these two are returned, for the others the phrase alone.
_NUMERIC: Final = frozenset(
    {
        "concurrent_streams",
        "active_session_distance_km",
        "travel_speed_kmh",
        "unique_ips_in_window",
        "unique_devices_in_window",
        "inactive_days",
        "downloads_in_window",
        "download_bytes_in_window",
        "current_pause_minutes",
        "total_pause_minutes",
        "source_bitrate_mbps",
        "trust_score",
        "account_age_days",
    }
)
_OPERATORS: Final = {
    "eq": "is",
    "neq": "is not",
    "gt": "more than",
    "gte": "at least",
    "lt": "less than",
    "lte": "at most",
    "in": "is one of",
    "not_in": "is none of",
    "contains": "contains",
    "not_contains": "does not contain",
}
MAX_CONDITIONS: Final = 10
MAX_ACTIONS: Final = 20


class Severity(StrEnum):
    LOW = "low"
    WARNING = "warning"
    HIGH = "high"


class ViolationsInput(PageInput):
    violation_id: str | None = Field(
        default=None,
        pattern=_UUID,
        max_length=36,
        description="One violation, with the actions Tracearr took; no other argument",
    )
    severity: Severity | None = None
    acknowledged: bool | None = Field(
        default=None, description="True for those an owner acknowledged, false for the rest"
    )
    since: str | None = _moment("Only violations from then on: a date (UTC) or an ISO 8601 time")
    until: str | None = _moment("Only violations up to then")
    user_id: str | None = _user_id()

    @model_validator(mode="after")
    def _one_or_a_list(self) -> Self:
        if self.violation_id is not None and (
            self.severity is not None
            or self.acknowledged is not None
            or self.since is not None
            or self.until is not None
            or self.user_id is not None
            or self.cursor is not None
            or "limit" in self.model_fields_set
        ):
            raise ValueError("violation_id takes no other argument but instance")
        return self


class Condition(ToolItem):
    kind: str = Field(description="What the rule tested, in words")
    operator: str | None = Field(description="How the value was compared with the limit")
    threshold: float | None = Field(description="The limit, for a field that is a number")
    actual: float | None = Field(description="What Tracearr measured, for a field that is a number")


class Action(ToolItem):
    type: str | None = Field(description="What Tracearr did, such as kill_stream")
    success: bool | None
    skipped: bool | None
    skip_reason: str | None
    error_message: str | None
    executed: str | None


class Violation(ToolItem):
    id: str | None
    severity: str | None
    created: str | None
    acknowledged: bool
    acknowledged_at: str | None
    user: str | None = Field(description="The user's display name in Tracearr")
    user_id: str | None
    rule: str | None = Field(description="The rule's name, as the owner wrote it")
    kinds: list[str] = Field(
        description="In words, the kinds of condition that matched: what kind of rule was hit. "
        "Empty if Tracearr recorded none (older violations)"
    )
    conditions: list[Condition]
    server: str | None
    server_type: str | None
    actions: list[Action] | None = Field(description="Only for one violation (violation_id)")


class Violations(CursorPage):
    items_field = "items"

    items: list[Violation]

    def text(self) -> str:
        more = "; more follows" if self.truncated else ""
        lines = [f"{KIND} {self.instance}: {self.returned} violations{more}"]
        for v in self.items:
            hit = "; ".join(v.kinds) if v.kinds else "kind not recorded"
            lines.append(
                f"{v.created or '?'}: {v.user or '?'}, rule {v.rule or '?'} "
                f"({v.severity or '?'}): {hit}"
            )
        return "\n".join(lines)


def _number_text(value: object) -> float | None:
    found = number(value)
    return found if found is not None and abs(found) < 1e15 else None


def _conditions(data: object) -> list[tuple[str, Condition]]:
    """The conditions of ``data.evidence`` that matched, each with its field's phrase."""
    evidence = data.get("evidence") if isinstance(data, dict) else None
    found: list[tuple[str, Condition]] = []
    for group in evidence[:20] if isinstance(evidence, list) else []:
        entries = group.get("conditions") if isinstance(group, dict) else None
        for entry in entries[:20] if isinstance(entries, list) else []:
            if not isinstance(entry, dict) or entry.get("matched") is not True:
                continue
            field = entry.get("field")
            known = isinstance(field, str) and field in _KINDS
            phrase = _KINDS[field] if known and isinstance(field, str) else "another condition"
            numeric = known and field in _NUMERIC
            operator = entry.get("operator")
            found.append(
                (
                    phrase,
                    Condition(
                        kind=phrase,
                        operator=_OPERATORS.get(operator) if isinstance(operator, str) else None,
                        threshold=_number_text(entry.get("threshold")) if numeric else None,
                        actual=_number_text(entry.get("actual")) if numeric else None,
                    ),
                )
            )
    return found[:MAX_CONDITIONS]


def _action(item: Mapping[str, Any], declared: masker.Declared) -> Action:
    return Action(
        type=word(item.get("type"), max_length=40),
        success=_flag(item.get("success")),
        skipped=_flag(item.get("skipped")),
        skip_reason=text(
            KIND, "action.skip_reason", item.get("skip_reason"), max_length=200, declared=declared
        ),
        error_message=text(
            KIND,
            "action.error_message",
            item.get("error_message"),
            max_length=200,
            declared=declared,
        ),
        executed=when(item.get("executed_at")),
    )


def _violation(item: Mapping[str, Any], declared: masker.Declared) -> Violation:
    user = item.get("user")
    inner = user if isinstance(user, dict) else {}
    rule = item.get("rule")
    named = rule.get("name") if isinstance(rule, dict) else None
    server = item.get("server")
    where = server if isinstance(server, dict) else {}
    hits = _conditions(item.get("data"))
    acted = item.get("actions")
    return Violation(
        id=_identity(item.get("id")),
        severity=word(item.get("severity"), max_length=20),
        created=when(item.get("created_at")),
        acknowledged=item.get("acknowledged_at") is not None,
        acknowledged_at=when(item.get("acknowledged_at")),
        user=text(KIND, "violation.user", inner.get("username"), max_length=100, declared=declared),
        user_id=_identity(inner.get("id")),
        rule=text(KIND, "violation.rule", named, max_length=100, declared=declared),
        kinds=list(dict.fromkeys(phrase for phrase, _ in hits)),
        conditions=[c for _, c in hits],
        server=text(KIND, "violation.server", where.get("name"), max_length=100, declared=declared),
        server_type=word(where.get("type"), max_length=20),
        actions=(
            [_action(a, declared) for a in acted[:MAX_ACTIONS] if isinstance(a, dict)]
            if isinstance(acted, list)
            else None
        ),
    )


async def violations(context: ToolContext, arguments: ViolationsInput) -> Violations:
    instance = choose_instance(context, KIND, arguments.instance)
    if arguments.violation_id is not None:
        one = as_dict(
            await _get(context, instance, "violation", path={"id": arguments.violation_id}),
            KIND,
            instance,
        )
        declared = _calls_declared([one], _user_names([one]))
        return Violations(
            instance=instance,
            returned=1,
            truncated=False,
            next_cursor=None,
            items=[_violation(one, declared)],
        )
    query = _query(arguments)
    filters: dict[str, str | None] = {
        "severity": None if arguments.severity is None else arguments.severity.value,
        "acknowledged": None
        if arguments.acknowledged is None
        else str(arguments.acknowledged).lower(),
        "since": arguments.since,
        "until": arguments.until,
        "user_id": arguments.user_id,
    }
    query.update({k: v for k, v in filters.items() if v is not None})
    rows, cursor = _rows(await _get(context, instance, "violations", query=query), instance)
    declared = _calls_declared(rows, _user_names(rows))
    found = [_violation(r, declared) for r in rows[: arguments.limit]]
    return Violations(
        instance=instance,
        returned=len(found),
        truncated=cursor is not None,
        next_cursor=cursor,
        items=found,
    )


TOOLS: Final = (
    ToolSpec(
        name="tracearr_status",
        title="Tracearr status",
        description=(
            "Tracearr's version and the media servers (Plex, Jellyfin, Emby) it watches: each "
            "one's name, whether Tracearr thinks it is up or down and why, its version and how "
            "many streams it has. No addresses."
        ),
        service=KIND,
        input_model=InstanceInput,
        output_model=Status,
        run=status,
        requests=("servers",),
    ),
    ToolSpec(
        name="tracearr_streams",
        title="Tracearr streams",
        description=(
            "What is playing now, as Tracearr sees it, on every media server it watches: the "
            "counts of direct play, direct stream and transcode and, for each stream, the user's "
            "display name, the title, its state and progress, how it is played and, when "
            "transcoded, the reasons the media server gives. No addresses, device names or "
            "locations."
        ),
        service=KIND,
        input_model=InstanceInput,
        output_model=Streams,
        run=streams,
        requests=("streams",),
    ),
    ToolSpec(
        name="tracearr_history",
        title="Tracearr history",
        description=(
            "Play history from Tracearr, newest first: when, who (display name), what, for how "
            "long and how far, and how it was played. Filter by Tracearr user id (from an "
            "earlier result), media type, a time range, watched or not, or a TMDB, TVDB or IMDB "
            "id. One page a call: pass next_cursor as cursor for the next."
        ),
        service=KIND,
        input_model=HistoryInput,
        output_model=History,
        run=history,
        requests=("history",),
    ),
    ToolSpec(
        name="tracearr_watched",
        title="Tracearr watched",
        description=(
            "What has been watched, from Tracearr: view watched lists the movies, shows or "
            "episodes with plays (or, with min_state partial, those started), for everyone or "
            "one Tracearr user, with their TMDB, TVDB and IMDB ids to match against Radarr and "
            "Sonarr; view top ranks movies or shows by plays, time watched or viewers over the "
            "last days."
        ),
        service=KIND,
        input_model=WatchedInput,
        output_model=Watched,
        run=watched,
        requests=("watched", "top"),
    ),
    ToolSpec(
        name="tracearr_violations",
        title="Tracearr violations",
        description=(
            "Rule violations Tracearr recorded, newest first: the rule's name, severity, the "
            "user's display name and, in words, what kind of rule was hit (too many streams at "
            "once, impossible travel, many devices, and so on) with the limit and the measured "
            "value where they are numbers. With violation_id, one violation and what Tracearr "
            "did about it. Never an address, a location or the raw evidence."
        ),
        service=KIND,
        input_model=ViolationsInput,
        output_model=Violations,
        run=violations,
        requests=("violations", "violation"),
    ),
)

TRACEARR: Final = ServiceKind(
    values=frozenset(
        {ValueKind.ADDRESS, ValueKind.EMAIL, ValueKind.USER_NAME, ValueKind.DISPLAY_NAME}
    ),
    schema=SCHEMA,
    request_list=REQUESTS,
    probe=probe,
    probe_requests=("servers",),
    headers=headers,
    tools=TOOLS,
)

"""Tautulli (PRD sections 4 and 5): what is playing, play history, and the libraries.

Tautulli (read 2026-12-16 at v2.19.2, ``plexpy/api2.py`` and ``plexpy/webserve.py``; GPL-3.0, read
for facts only) answers every call at ``[<http_root>]/api/v2``, the operation in its ``cmd``
parameter: reads and deletes alike (``delete_history``, ``sql``, ``restart``). So each request on
the list is pinned by its ``cmd`` (PRD R1), and the parameters that would change what a read does
are pinned too. The key is sent in the ``X-Api-Key`` header, which Tautulli reads before an
``apikey`` parameter (``api2.py`` ``_api_validate``; from v2.18.0), so it is never in a URL. There
is one key, and it can call every command: Tautulli has no read-only key, and a mobile device
token is as strong.

- ``get_tautulli_info`` (the probe): Tautulli's version, from constants in its own process.
- ``get_activity``: the sessions Tautulli reads from Plex (``/status/sessions``) as it answers,
  cached for two seconds, with each session's item from Plex (``/library/metadata/<key>``), which
  Tautulli keeps as a file in its own cache folder. If a session's user is not yet in Tautulli's
  database, Tautulli refreshes its user list from plex.tv first (``users.py``, ``get_details``): an
  exception PRD R1 names.
- ``get_history``: Tautulli's own database, newest first, ungrouped, without live sessions. The
  media types it takes are a closed list without ``collection`` and ``playlist``, the two with
  which it would ask Plex for an item's children.
- ``get_libraries_table``: Tautulli's own database (its last library refresh), never
  ``get_libraries``, which asks Plex for every library's counts.

Live TV (read from ``pmsconnect.py``, ``webserve.py`` and ``datafactory.py``): a session and a play
have ``live``, 1 if Plex's session says ``live="1"`` and 0 otherwise, so Tautulli's 0 includes a
session Plex said nothing about. A session also has ``channel_title`` and ``channel_call_sign``,
which Tautulli reads from its item's media and may leave empty. A live play's ``percent_complete``
is set to 100 and its watched status to 1, so MCParr returns neither for it. History rows carry
``live`` but no channel, and the ``media_type`` filter takes ``live``.

Never returned: addresses (``ip_address``, ``ip_address_public``), machine ids, user ids, user
names, emails, avatars, file paths, Plex's server id, and Tautulli's host name. A device's name
(``player``) is returned, and hidden unless the Device names setting shows it.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Final

from pydantic import Field

from mcparr import person_code
from mcparr.kinds.base import Probe, ServiceKind, clean_version
from mcparr.kinds.common import (
    NOT_SHOWN_AS_PLAYED,
    InstanceInput,
    Paged,
    PagedInput,
    as_dict,
    as_list,
    choose_instance,
    device_text,
    get_json,
    marked,
    number,
    plain_word,
    read,
    text,
    whole,
    word,
)
from mcparr.kinds.servarr import OffsetInput, schema
from mcparr.masking_policy import ValueKind
from mcparr.outbound.client import ServiceClient
from mcparr.outbound.rules import RequestList, RequestRule
from mcparr.safety.shown import declare, fixed
from mcparr.tools.registry import AppError, ToolContext, ToolItem, ToolOutput, ToolSpec

KIND: Final = "tautulli"
MAX_SESSIONS: Final = 100

SCHEMA: Final = schema(KIND)
_API: Final = "/api/v2"

REQUESTS: Final = RequestList(
    kind=KIND,
    rules=(
        RequestRule("info", "GET", _API, fixed_query={"cmd": "get_tautulli_info"}),
        RequestRule("activity", "GET", _API, fixed_query={"cmd": "get_activity"}),
        RequestRule(
            "history",
            "GET",
            _API,
            fixed_query={
                "cmd": "get_history",
                "grouping": "0",
                "include_activity": "0",
                "order_column": "date",
                "order_dir": "desc",
            },
            free_query=frozenset({"length", "media_type", "start"}),
        ),
        RequestRule(
            "libraries",
            "GET",
            _API,
            fixed_query={
                "cmd": "get_libraries_table",
                "order_column": "section_name",
                "order_dir": "asc",
                "start": "0",
            },
            free_query=frozenset({"length"}),
        ),
    ),
)


def headers(credentials: Mapping[str, str]) -> Mapping[str, str]:
    return {"X-Api-Key": credentials["api_key"]}


def _data(value: object, instance: str) -> object:
    """The ``data`` of Tautulli's envelope; an answer that is not a success is an error.

    Tautulli's message is not repeated: it is the service's text, and adds nothing a status lacks.
    """
    response = as_dict(as_dict(value, KIND, instance).get("response"), KIND, instance)
    if response.get("result") != "success":
        raise AppError(f"{KIND} instance {instance!r}: Tautulli answered with an error")
    return response.get("data")


async def probe(client: ServiceClient) -> Probe:
    data = as_dict(_data(await get_json(client, "info"), client.instance), KIND, client.instance)
    return Probe(version=clean_version(data.get("tautulli_version")))


def _int(value: object) -> int | None:
    """A whole number, as Tautulli sends many: a JSON number or a string of digits."""
    if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 15:
        return int(value)
    found = whole(value)
    return found if found is None or found >= 0 else None


def _epoch(value: object) -> str | None:
    """A time Tautulli keeps in Unix seconds (a number or a string of digits), as ISO 8601 UTC."""
    seconds = _int(value)
    if seconds is None or seconds > 32503680000:  # the year 3000
        return None
    return datetime.fromtimestamp(seconds, UTC).isoformat().replace("+00:00", "Z")


def _fraction(value: object) -> float | None:
    """A percentage, as a number or a string of digits: at most 100, since Tautulli reports more
    when a view's offset passes the media's duration."""
    found = _int(value) if isinstance(value, str) else number(value)
    return None if found is None or found < 0 else float(min(found, 100))


_PROFILE: Final = re.compile(r"[0-9A-Za-z][0-9A-Za-z. ]{0,39}")


def _profile(value: object) -> str | None:
    """A quality profile (``Original``, ``1.5 Mbps 480p``, ``0.096 Mbps``: ``common.py``)."""
    return fixed(value if isinstance(value, str) and _PROFILE.fullmatch(value) else None)


def _media_type(value: object) -> str | None:
    """As Tautulli wrote it, to compare: what is shown is ``word()`` of it."""
    return plain_word(value, max_length=20)


# --- tautulli_activity ---------------------------------------------------------------------------


class Session(ToolItem):
    user: str | None = Field(description="The user's display name in Tautulli")
    person: str | None = Field(description=person_code.DESCRIPTION)
    title: str | None
    show: str | None = Field(description="The show for an episode, the artist for a track")
    media_type: str | None
    state: str | None = Field(description="playing, paused or buffering")
    progress_percent: float | None
    transcode_decision: str | None = Field(description="direct play, copy or transcode")
    quality_profile: str | None
    video_resolution: str | None
    product: str | None = Field(description="The Plex app playing it")
    device: str | None = Field(description="The device's name, hidden unless Masking shows it")
    location: str | None = Field(description="lan or wan")
    bandwidth_kbps: int | None
    live: bool | None = Field(
        description="True for live TV. False if Tautulli says 0, which it also does when Plex did "
        "not say. None if Tautulli gives neither"
    )
    channel: str | None = Field(description="The live TV channel's name, if Tautulli has it")
    channel_call_sign: str | None


class Activity(ToolOutput):
    instance: str
    stream_count: int
    live_count: int = Field(
        description="Streams Tautulli marks as live TV, of all, not only those shown"
    )
    live_unknown: int = Field(description="Streams for which Tautulli gives neither yes nor no")
    direct_play: int | None
    direct_stream: int | None
    transcode: int | None
    total_bandwidth_kbps: int | None
    sessions: list[Session]
    more_sessions: bool

    def text(self) -> str:
        live = f"{self.live_count} live, " if self.live_count else ""
        lines = [
            f"{KIND} {self.instance}: {self.stream_count} streams "
            f"({live}{self.direct_play or 0} direct play, "
            f"{self.direct_stream or 0} direct stream, "
            f"{self.transcode or 0} transcode)"
        ]
        for s in self.sessions:
            what = f"{s.show} - {s.title}" if s.show else (s.title or "(unknown)")
            if s.live and s.channel:
                what += f" on {s.channel}"
            progress = (
                "live"
                if s.live
                else f"{s.progress_percent if s.progress_percent is not None else '?'}%"
            )
            lines.append(
                f"{s.user or '?'}: {what} ({s.state or '?'}, {progress}, "
                f"{s.transcode_decision or '?'})"
            )
        return "\n".join(lines)


def _session(item: Mapping[str, Any]) -> Session:
    media_type = _media_type(item.get("media_type"))
    show = item.get("grandparent_title") if media_type in ("episode", "track") else None
    live = marked(item.get("live"))
    return Session(
        user=text(KIND, "session.user", item.get("friendly_name"), max_length=100),
        person=person_code.code("plex", item.get("user_id")),
        title=text(KIND, "session.title", item.get("title")),
        show=text(KIND, "session.show", show),
        media_type=word(media_type, max_length=20),
        state=word(item.get("state"), max_length=20),
        # A live stream has no place in a file: its progress says nothing.
        progress_percent=None if live else _fraction(item.get("progress_percent")),
        transcode_decision=word(item.get("transcode_decision"), max_length=20),
        quality_profile=_profile(item.get("quality_profile")),
        video_resolution=word(item.get("stream_video_resolution"), max_length=20),
        product=text(KIND, "session.product", item.get("product"), max_length=100),
        device=device_text(KIND, "session.device", item.get("player"), max_length=100),
        location=word(item.get("location"), max_length=10),
        bandwidth_kbps=_int(item.get("bandwidth")),
        live=live,
        channel=text(KIND, "session.channel", item.get("channel_title"), max_length=100),
        channel_call_sign=text(
            KIND, "session.channel_call_sign", item.get("channel_call_sign"), max_length=100
        ),
    )


async def activity(context: ToolContext, arguments: InstanceInput) -> Activity:
    instance = choose_instance(context, KIND, arguments.instance)
    data = _data(await read(context, instance, "activity"), instance)
    # Tautulli answers {} when it cannot reach Plex.
    found = as_dict(data, KIND, instance)
    items = [i for i in as_list(found.get("sessions", []), KIND, instance) if isinstance(i, dict)]
    count = _int(found.get("stream_count"))
    marks = [marked(i.get("live")) for i in items]
    declare(ValueKind.DISPLAY_NAME, (i.get("friendly_name") for i in items))
    return Activity(
        instance=instance,
        stream_count=count if count is not None else len(items),
        live_count=marks.count(True),
        live_unknown=marks.count(None),
        direct_play=_int(found.get("stream_count_direct_play")),
        direct_stream=_int(found.get("stream_count_direct_stream")),
        transcode=_int(found.get("stream_count_transcode")),
        total_bandwidth_kbps=_int(found.get("total_bandwidth")),
        sessions=[_session(i) for i in items[:MAX_SESSIONS]],
        more_sessions=len(items) > MAX_SESSIONS,
    )


# --- tautulli_history ----------------------------------------------------------------------------


class Media(StrEnum):
    MOVIE = "movie"
    EPISODE = "episode"
    TRACK = "track"
    LIVE = "live"


class HistoryInput(OffsetInput):
    narrows = ("media_type",)
    media_type: Media | None = Field(default=None, description="Only plays of this media type")


class Play(ToolItem):
    date: str | None = Field(description="When it was last played (UTC)")
    started: str | None
    stopped: str | None
    play_seconds: int | None = Field(description="Time played, pauses left out")
    paused_seconds: int | None
    user: str | None = Field(description="The user's display name in Tautulli")
    person: str | None = Field(description=person_code.DESCRIPTION)
    title: str | None = Field(description="The full title: show, episode and so on")
    media_type: str | None
    year: int | None
    season: int | None
    episode: int | None
    percent_complete: float | None
    watched: bool | None = Field(description="True if it was played to Tautulli's watched mark")
    transcode_decision: str | None
    product: str | None
    device: str | None = Field(description="The device's name, hidden unless Masking shows it")
    location: str | None
    live: bool | None = Field(
        description="True if the play was live TV. False if Tautulli says 0, which it also does "
        "when Plex did not say. None if Tautulli gives neither"
    )


class History(Paged):
    items_field = "items"

    items: list[Play]

    def text(self) -> str:
        lines = [f"{KIND} {self.instance}: {self.returned} of {self.total} plays"]
        for p in self.items:
            how = (
                "live"
                if p.live
                else f"{p.percent_complete if p.percent_complete is not None else '?'}%"
            )
            lines.append(
                f"{p.date or '?'}: {p.user or '?'} played {p.title or '(unknown)'} ({how})"
            )
        return "\n".join(lines)


def _play(item: Mapping[str, Any]) -> Play:
    media_type = _media_type(item.get("media_type"))
    numbered = media_type in ("episode", "track")
    watched = number(item.get("watched_status"))
    live = marked(item.get("live"))
    return Play(
        date=_epoch(item.get("date")),
        started=_epoch(item.get("started")),
        stopped=_epoch(item.get("stopped")),
        # ``duration`` is the older name of ``play_duration``, which Tautulli still writes too.
        play_seconds=_int(item.get("play_duration", item.get("duration"))),
        paused_seconds=_int(item.get("paused_counter")),
        user=text(KIND, "play.user", item.get("friendly_name"), max_length=100),
        person=person_code.code("plex", item.get("user_id")),
        title=text(KIND, "play.title", item.get("full_title")),
        media_type=word(media_type, max_length=20),
        year=_int(item.get("year")),
        season=_int(item.get("parent_media_index")) if numbered else None,
        episode=_int(item.get("media_index")) if numbered else None,
        # Tautulli writes 100 and "watched" for every live play, whatever was watched.
        percent_complete=None if live else _fraction(item.get("percent_complete")),
        watched=None if live or watched is None else watched >= 1,
        transcode_decision=word(item.get("transcode_decision"), max_length=20),
        product=text(KIND, "play.product", item.get("product"), max_length=100),
        device=device_text(KIND, "play.device", item.get("player"), max_length=100),
        location=word(item.get("location"), max_length=10),
        live=live,
    )


def _table(value: object, instance: str) -> tuple[list[dict[str, Any]], int]:
    """The rows and total of one of Tautulli's tables (``data`` and ``recordsFiltered``)."""
    table = as_dict(value, KIND, instance)
    rows = [r for r in as_list(table.get("data"), KIND, instance) if isinstance(r, dict)]
    total = whole(table.get("recordsFiltered"))
    return rows, max(total if total is not None else 0, len(rows))


async def history(context: ToolContext, arguments: HistoryInput) -> History:
    instance = choose_instance(context, KIND, arguments.instance)
    query: dict[str, str | int] = {"start": arguments.offset, "length": arguments.limit}
    if arguments.media_type is not None:
        query["media_type"] = arguments.media_type.value
    rows, total = _table(
        _data(await read(context, instance, "history", query=query), instance), instance
    )
    declare(ValueKind.DISPLAY_NAME, (r.get("friendly_name") for r in rows[: arguments.limit]))
    plays = [_play(r) for r in rows[: arguments.limit]]
    total = max(total, arguments.offset + len(plays))
    return History(
        instance=instance,
        total=total,
        returned=len(plays),
        truncated=total > arguments.offset + len(plays),
        items=plays,
    )


# --- tautulli_libraries --------------------------------------------------------------------------


class Library(ToolItem):
    section_id: int | None
    name: str | None
    type: str | None = Field(description="movie, show, artist or photo")
    count: int | None = Field(description="Movies, shows, artists or photo albums")
    parent_count: int | None = Field(description="Seasons or albums")
    child_count: int | None = Field(description="Episodes or tracks")
    plays: int | None
    played_seconds: int | None
    last_played: str | None = Field(description="The title played last")
    last_accessed: str | None = Field(description="When it was played last (UTC)")
    active: bool | None


class Libraries(Paged):
    items_field = "items"

    items: list[Library]

    def text(self) -> str:
        lines = [f"{KIND} {self.instance}: {self.returned} of {self.total} libraries"]
        for lib in self.items:
            lines.append(
                f"{lib.name or '?'} ({lib.type or '?'}): "
                f"{lib.count if lib.count is not None else '?'} items, "
                f"{lib.plays if lib.plays is not None else '?'} plays"
            )
        return "\n".join(lines)


def _library(row: Mapping[str, Any]) -> Library:
    active = _int(row.get("is_active"))
    return Library(
        section_id=_int(row.get("section_id")),
        name=text(KIND, "library.name", row.get("section_name"), max_length=100),
        type=word(row.get("section_type"), max_length=20),
        count=_int(row.get("count")),
        parent_count=_int(row.get("parent_count")),
        child_count=_int(row.get("child_count")),
        plays=_int(row.get("plays")),
        played_seconds=_int(row.get("duration")),
        last_played=text(KIND, "library.last_played", row.get("last_played")),
        last_accessed=_epoch(row.get("last_accessed")),
        active=None if active is None else active == 1,
    )


async def libraries(context: ToolContext, arguments: PagedInput) -> Libraries:
    instance = choose_instance(context, KIND, arguments.instance)
    data = _data(
        await read(context, instance, "libraries", query={"length": arguments.limit}), instance
    )
    rows, total = _table(data, instance)
    found = [_library(r) for r in rows[: arguments.limit]]
    return Libraries(
        instance=instance,
        total=total,
        returned=len(found),
        truncated=total > len(found),
        items=found,
    )


TOOLS: Final = (
    ToolSpec(
        name="tautulli_activity",
        title="Tautulli activity",
        description=(
            "What Plex is streaming now, as Tautulli sees it: the stream counts and, for each "
            "stream, the user's display name, the title, its state and progress, whether it is "
            "direct played or transcoded, and whether it is live TV (false also when Plex "
            "did not say) with the channel's name and call sign when it has them, and a count of "
            "live streams. No addresses or emails; a device's name is hidden unless Masking shows "
            "it. For the live TV side, pair it with threadfin_status. " + person_code.SENTENCE
        ),
        service=KIND,
        input_model=InstanceInput,
        output_model=Activity,
        run=activity,
        requests=("activity",),
    ),
    ToolSpec(
        name="tautulli_history",
        title="Tautulli history",
        description=(
            "Plex play history from Tautulli's database, newest first: when, who (display name), "
            "what, for how long and how far, and whether it was live TV, optionally of one media "
            "type (live included). `offset` reads further back: a play that ends meanwhile "
            "shifts the rest, so one may come twice. "
            + NOT_SHOWN_AS_PLAYED
            + " "
            + person_code.SENTENCE
        ),
        service=KIND,
        input_model=HistoryInput,
        output_model=History,
        run=history,
        requests=("history",),
    ),
    ToolSpec(
        name="tautulli_libraries",
        title="Tautulli libraries",
        description=(
            "Plex's libraries as Tautulli last stored them: their item counts, plays, time "
            "played, and the title played last."
        ),
        service=KIND,
        input_model=PagedInput,
        output_model=Libraries,
        run=libraries,
        requests=("libraries",),
    ),
)

TAUTULLI: Final = ServiceKind(
    values=frozenset(
        {
            ValueKind.ADDRESS,
            ValueKind.EMAIL,
            ValueKind.USER_NAME,
            ValueKind.DISPLAY_NAME,
            ValueKind.DEVICE_NAME,
        }
    ),
    schema=SCHEMA,
    request_list=REQUESTS,
    probe=probe,
    probe_requests=("info",),
    headers=headers,
    tools=TOOLS,
)

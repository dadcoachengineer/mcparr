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
  which it would ask Plex for an item's children (``rating_key`` with either asks Plex). It is
  narrowed in SQL by ``rating_key`` (the item played: a movie, an episode, a track),
  ``parent_rating_key`` (its season or album), ``grandparent_rating_key`` (its show or artist),
  and ``user_id``. Its ``search`` is a ``LIKE '%text%'`` over user name, address, platform,
  product, player and title, so it is never sent: any count or page that depended on it would
  say which hidden address or device name matches. A title text is matched by MCParr on the
  plays it reads (a budget of plays and of time), and only on the title. A history without
  ``user_id`` leaves out archived users' plays (v2.19.2, ``datafactory.py``).
- ``get_users``: Tautulli's own users table (``users.py``, no request to Plex or plex.tv), only
  to find the ``user_id`` whose person code an argument gave. Its names and emails are never
  returned.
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
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Final, Self

import anyio
from pydantic import Field, field_validator

from mcparr import person_code
from mcparr.kinds.base import Probe, ServiceKind, clean_version
from mcparr.kinds.common import (
    NOT_SHOWN_AS_PLAYED,
    InstanceInput,
    Paged,
    PagedInput,
    PersonCode,
    as_dict,
    as_list,
    check_cancelled,
    choose_instance,
    device_text,
    get_json,
    marked,
    masking,
    number,
    plain_word,
    read,
    searchable,
    text,
    whole,
    word,
)
from mcparr.kinds.plex import RatingKey
from mcparr.kinds.servarr import MAX_OFFSET, OffsetInput, schema
from mcparr.masking_policy import ValueKind
from mcparr.outbound.client import ServiceClient
from mcparr.outbound.rules import RequestList, RequestRule
from mcparr.safety.shown import declare, fixed
from mcparr.tools.registry import (
    FREE_TEXT,
    AppError,
    BadArguments,
    ToolContext,
    ToolItem,
    ToolOutput,
    ToolSpec,
)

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
            free_query=frozenset(
                {
                    "grandparent_rating_key",
                    "length",
                    "media_type",
                    "parent_rating_key",
                    "rating_key",
                    "start",
                    "user_id",
                }
            ),
        ),
        RequestRule("users", "GET", _API, fixed_query={"cmd": "get_users"}),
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


# What ``searched`` ends with when no filter narrowed the history.
NO_FILTER: Final = ", no filter"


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


_SEARCH_MAX: Final = 100
_PERSON_FILTER: Final = (
    "Only this person's plays, by the `person` code of an earlier answer of any app (never an id "
    "or a name). A code no user in Tautulli's list has is an error, not an empty answer"
)


class HistoryInput(OffsetInput):
    narrows = (
        "rating_key",
        "grandparent_rating_key",
        "parent_rating_key",
        "search",
        "person",
        "media_type",
    )
    # A history can hold many thousand plays: its offset goes as far as the history does.
    offset: int = Field(
        default=0,
        ge=0,
        le=MAX_OFFSET,
        description="Plays to skip before the first one read, newest first (with a title text: "
        "plays of that history, not matches). To read on, pass the next_offset of the answer",
    )
    media_type: Media | None = Field(default=None, description="Only plays of this media type")
    rating_key: RatingKey | None = Field(
        default=None,
        description="Only plays of this item (a movie, an episode, a track), by the rating_key "
        "that plex_item, Seerr and other tools give, as a number or its text. A play stays "
        "under the key the item had then",
    )
    parent_rating_key: RatingKey | None = Field(
        default=None, description="Only plays of items in this season or album, by its rating_key"
    )
    grandparent_rating_key: RatingKey | None = Field(
        default=None,
        description="Only plays of items in this show or by this artist, by its rating_key: "
        "every episode of a show",
    )
    search: str | None = Field(
        default=None,
        min_length=1,
        max_length=_SEARCH_MAX,
        json_schema_extra={FREE_TEXT: True},
        description="Only plays whose title holds this text, in any case, among the newest plays "
        "that fit the other filters (the answer says how far back it read). With it `offset` "
        "counts plays of that history, not matches. For a title whose rating_key you lack or "
        "Plex has changed",
    )
    person: PersonCode | None = Field(default=None, description=_PERSON_FILTER)

    @field_validator("search")
    @classmethod
    def _plain_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        found = value.strip()
        if not found or any(ord(c) < 32 or ord(c) == 127 for c in found):
            raise ValueError("search: give some text of a title, without control characters")
        return found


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
    # Where the play stands in Tautulli's list: what ``offset`` counts.
    index: int | None = Field(default=None, exclude=True)


def _plays(count: int) -> str:
    return f"{count} play" if count == 1 else f"{count} plays"


class History(Paged):
    items_field = "items"

    total: int = Field(
        description="Plays in Tautulli's history for the filters other than a title text. With a "
        "title text it is NOT the number of matches: those are `returned` (of the `scanned` plays "
        "read for this page)"
    )
    searched: str = Field(
        description="What was asked of Tautulli's history: the plays it lists, narrowed by "
        "these filters. An empty answer that is complete (see notes) means none of THESE "
        "plays is in Tautulli, which is not that nobody watched it"
    )
    next_offset: int | None = Field(
        description="The offset that reads on from the last play read, or null at the end"
    )
    scanned: int = Field(
        description="Plays of Tautulli's answer read for this page, counted from `offset`; "
        "where the page was cut for size, those before next_offset"
    )
    oldest_scanned: str | None = Field(
        description="The date of the oldest play read (UTC); null where a cut for size makes it "
        "not known"
    )
    items: list[Play]
    # What the call asked and met, for the notes: not part of the answer.
    offset_read: int = Field(default=0, exclude=True)
    key_filter: bool = Field(default=False, exclude=True)
    title_filter: bool = Field(default=False, exclude=True)
    person_filter: bool = Field(default=False, exclude=True)
    text_filter: bool = Field(default=False, exclude=True)
    short: bool = Field(default=False, exclude=True)
    time_up: bool = Field(default=False, exclude=True)

    def first(self, count: int) -> Self:
        """Cut to ``count`` plays: reading on starts at the first play cut, and what was read is
        what stands before it (its oldest date is then not known)."""
        shorter = super().first(count)
        places = [p.index for p in self.items[count:]]
        if not places or any(place is None for place in places):
            return shorter.model_copy(update={"next_offset": None})
        cut = min(p for p in places if p is not None)
        return shorter.model_copy(
            update={
                "next_offset": cut,
                "scanned": max(cut - self.offset_read, 0),
                "oldest_scanned": None,
            }
        )

    def _span(self) -> str:
        """The plays read, by their place in the history: ``plays 13 to 21 of 40``."""
        first, last = self.offset_read + 1, self.offset_read + self.scanned
        return f"plays {first} to {last} of {self.total}" if last >= first else "no play read"

    def own_notes(self) -> list[str]:
        said: list[str] = []
        unread = self.left_out or 0
        if unread:
            said.append(
                f"{_plays(unread)} of Tautulli's answer could not be read: whether any of them "
                "matches is not known."
            )
        if self.short:
            said.append(
                f"Tautulli lists {self.total} plays but gave fewer: whether the rest match is "
                "not known."
            )
        if self.returned == 0 and self.next_offset is None and not unread and not self.short:
            if self.offset_read == 0:
                said.append(
                    f"No play matched ({self.searched}) among the {_plays(self.total)} Tautulli "
                    "lists for the other filters. That is what Tautulli recorded: not what Plex "
                    "played before Tautulli ran or while it kept no history for a user."
                )
            elif self.searched.endswith(NO_FILTER):
                # Nothing was matched: the offset is simply past the plays Tautulli lists, or
                # Tautulli counts more plays than it gives.
                if self.offset_read >= (self.total or 0):
                    said.append(
                        f"No play is at offset={self.offset_read} or after: Tautulli lists "
                        f"{self.total}."
                    )
                else:
                    said.append(
                        f"Tautulli gave no play from offset={self.offset_read} on, though it "
                        f"counts {self.total}."
                    )
            else:
                said.append(
                    f"No play matched ({self.searched}) from offset {self.offset_read} on. "
                    "Plays before that offset were not read in this answer."
                )
        if self.text_filter:
            back = f", back to {self.oldest_scanned}" if self.oldest_scanned else ""
            said.append(
                f"The title text was matched on {self._span()} in the history{back}"
                + (
                    ", and the time for reading ran out."
                    if self.time_up
                    else "; plays after those are not read."
                    if self.next_offset is not None
                    else "."
                )
            )
        if self.key_filter:
            said.append(
                "A rating_key finds only plays recorded under that key. Plex gives an item a new "
                "key when it is added again, and earlier plays stay under the old one: if this "
                "is empty or short, search by the title as well."
            )
        if self.title_filter and not self.person_filter:
            said.append(
                "Tautulli lists no plays of users it has archived unless `person` names them."
            )
        return said

    def text(self) -> str:
        so_far = " so far" if self.next_offset is not None else ""
        head = (
            f"{self.returned} matches{so_far}, in {self._span()}"
            if self.text_filter
            else f"{self.returned} of {self.total} plays"
        )
        lines = [f"{KIND} {self.instance}: {head} ({self.searched})"]
        for p in self.items:
            how = (
                "live"
                if p.live
                else f"{p.percent_complete if p.percent_complete is not None else '?'}%"
            )
            lines.append(
                f"{p.date or '?'}: {p.user or '?'} played {p.title or '(unknown)'} ({how})"
            )
        lines.extend(self.own_notes())
        return "\n".join(lines)


def _play(item: Mapping[str, Any], index: int | None = None) -> Play:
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
        index=index,
    )


def _table(value: object, instance: str) -> tuple[list[dict[str, Any]], int]:
    """The rows and total of one of Tautulli's tables (``data`` and ``recordsFiltered``)."""
    table = as_dict(value, KIND, instance)
    rows = [r for r in as_list(table.get("data"), KIND, instance) if isinstance(r, dict)]
    total = whole(table.get("recordsFiltered"))
    return rows, max(total if total is not None else 0, len(rows))


def _page(value: object, instance: str) -> tuple[list[Any], int]:
    """Every row Tautulli gave, readable or not, and its total (at least the rows given)."""
    table = as_dict(value, KIND, instance)
    rows = as_list(table.get("data"), KIND, instance)
    total = whole(table.get("recordsFiltered"))
    return rows, max(total if total is not None and total >= 0 else 0, len(rows))


async def _person_user_id(context: ToolContext, instance: str, person: str) -> str:
    """The Tautulli ``user_id`` whose person code is ``person``, from Tautulli's own users table.
    A code that no user listed has is an error: an empty history would read as "never watched",
    and a user Tautulli no longer lists (``get_users`` leaves out removed users) may still have
    plays."""
    users = [
        u
        for u in as_list(_data(await read(context, instance, "users"), instance), KIND, instance)
        if isinstance(u, dict)
    ]
    declare(ValueKind.DISPLAY_NAME, (u.get("friendly_name") for u in users))
    found = {
        str(u["user_id"])
        for u in users
        if person_code.code("plex", u.get("user_id")) == person and "user_id" in u
    }
    if not found:
        raise BadArguments(
            "person: no user Tautulli lists has that code. It may be a "
            "person Tautulli does not list (a removed user), or of another media server: this is "
            "not an answer that they never watched. Search by title instead, and read the "
            "display names of the plays"
        )
    if len(found) > 1:
        raise BadArguments("person: more than one Tautulli user has that code")
    return found.pop()


def _searched(arguments: HistoryInput) -> str:
    given = [
        f"{name} {value}"
        for name, value in (
            ("media_type", arguments.media_type.value if arguments.media_type else None),
            ("rating_key", arguments.rating_key),
            ("parent_rating_key", arguments.parent_rating_key),
            ("grandparent_rating_key", arguments.grandparent_rating_key),
            ("person", arguments.person),
        )
        if value is not None
    ]
    if arguments.search is not None:
        given.append(f"title holds {arguments.search!r}")
    return "all plays" + (": " + ", ".join(given) if given else NO_FILTER)


# A title text is matched by MCParr on plays it reads in requests of this many rows, until this many
# plays are read or this many seconds have passed: the rest is read on with ``next_offset``.
SCAN_CHUNK: Final = 2500
SCAN_PLAYS: Final = 7500
SCAN_SECONDS: Final = 20.0
POOL: Final = anyio.CapacityLimiter(2)  # the threads that mask titles
# Titles are masked, to match what the answer shows, in a thread and in batches of this many, so
# that the time is checked between them. A single request is bounded by the client's own timeout.
MASK_BATCH: Final = 250


def _shown_titles(rows: list[Any]) -> list[str | None]:
    """Each row's title as the answer would show it (masked), in one case: None for a row that is
    not readable or has no title text."""
    shown: list[str | None] = []
    for row in rows:
        check_cancelled()  # a cancelled call frees its thread at the next title
        shown.append(
            searchable(text(KIND, "play.title", row.get("full_title")))
            if isinstance(row, dict) and isinstance(row.get("full_title"), str)
            else None
        )
    return shown


async def history(context: ToolContext, arguments: HistoryInput) -> History:
    instance = choose_instance(context, KIND, arguments.instance)
    query: dict[str, str | int] = {}
    if arguments.media_type is not None:
        query["media_type"] = arguments.media_type.value
    for name in ("rating_key", "parent_rating_key", "grandparent_rating_key"):
        if (key := getattr(arguments, name)) is not None:
            query[name] = str(key)
    if arguments.person is not None:
        query["user_id"] = await _person_user_id(context, instance, arguments.person)
    wanted = None if arguments.search is None else arguments.search.casefold()
    position = arguments.offset
    total = 0
    scanned = unread = 0
    oldest: object = None
    found: list[tuple[int, dict[str, Any]]] = []
    next_offset: int | None = None
    short = time_up = False
    stop = time.monotonic() + SCAN_SECONDS
    size = arguments.limit if wanted is None else SCAN_CHUNK
    while True:
        rows, total = _page(
            _data(
                await read(
                    context,
                    instance,
                    "history",
                    query={**query, "start": position, "length": size},
                ),
                instance,
            ),
            instance,
        )
        rows = rows[:size]
        consumed = len(rows)
        full = False
        if wanted is None:
            for n, row in enumerate(rows):
                if isinstance(row, dict):
                    oldest = row.get("date", oldest)
                    found.append((position + n, row))
                else:
                    unread += 1
        else:
            declare(
                ValueKind.DISPLAY_NAME,
                (r.get("friendly_name") for r in rows if isinstance(r, dict)),
            )
            consumed = 0
            for start in range(0, len(rows), MASK_BATCH):
                batch = rows[start : start + MASK_BATCH]
                shown = await masking(POOL, _shown_titles, batch)
                for n, (row, title) in enumerate(zip(batch, shown, strict=True), start):
                    consumed = n + 1
                    if not isinstance(row, dict) or title is None:
                        unread += 1  # a play with no title text is not a no
                        continue
                    oldest = row.get("date", oldest)
                    if wanted in title:
                        found.append((position + n, row))
                        if len(found) == arguments.limit:
                            full = True
                            break
                if full:
                    break
                if time.monotonic() > stop and consumed < len(rows):
                    time_up = True
                    break
        position += consumed
        scanned += consumed
        if wanted is None or full:
            next_offset = position if position < total and consumed else None
            break
        if time_up:
            next_offset = position if position < total else None
            break
        if len(rows) < size or position >= total:  # the end of what Tautulli gave
            short = position < total
            break
        if scanned >= SCAN_PLAYS or time.monotonic() > stop:
            time_up = scanned < SCAN_PLAYS
            next_offset = position if position < total else None
            break
    declare(ValueKind.DISPLAY_NAME, (r.get("friendly_name") for _, r in found))
    plays = [_play(r, n) for n, r in found]
    return History(
        instance=instance,
        total=total,
        returned=len(plays),
        truncated=next_offset is not None,
        searched=_searched(arguments),
        next_offset=next_offset,
        scanned=scanned,
        oldest_scanned=_epoch(oldest),
        items=plays,
        left_out=unread or None,
        offset_read=arguments.offset,
        key_filter=any(
            getattr(arguments, n) is not None
            for n in ("rating_key", "parent_rating_key", "grandparent_rating_key")
        ),
        title_filter=any(
            getattr(arguments, n) is not None
            for n in ("rating_key", "parent_rating_key", "grandparent_rating_key", "search")
        ),
        person_filter=arguments.person is not None,
        text_filter=wanted is not None,
        short=short,
        time_up=time_up,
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
            "what, for how long and how far, and whether it was live TV. To ask whether a title "
            "was watched, do not read it all: give `rating_key` (a movie or episode, from "
            "plex_item), `grandparent_rating_key` (a whole show) or `parent_rating_key` (a "
            "season), or `search` for a title you have no key for or whose key Plex changed; add "
            "`person` (the code of an earlier answer) for one person, and `media_type`. An empty "
            "answer says what was searched. `offset` reads further back: a play that ends "
            "meanwhile shifts the rest, so one may come twice. "
            + NOT_SHOWN_AS_PLAYED
            + " "
            + person_code.SENTENCE
        ),
        service=KIND,
        input_model=HistoryInput,
        output_model=History,
        run=history,
        requests=("history", "users"),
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

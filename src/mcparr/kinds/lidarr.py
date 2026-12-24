"""Lidarr (issue #392): status, queue, history, missing, calendar and one artist.

Every request reads Lidarr's own stored state, through its v1 API with an ``X-Api-Key`` header.
Confirmed in Lidarr's source (``src/Lidarr.Api.V1`` and ``src/NzbDrone.Core`` at commit f602526,
read 2026-12-24; see docs/services.md for each request):

- ``GET /api/v1/system/status`` and ``GET /api/v1/health``: build information, and the results
  of Lidarr's last health checks (``Results()``, not a new check);
- ``GET /api/v1/queue``: the tracked downloads Lidarr already holds in memory, and its pending
  releases, with the ones it cannot match to an artist (``includeUnknownArtistItems``);
- ``GET /api/v1/history``, ``GET /api/v1/history/since``, ``GET /api/v1/wanted/missing``,
  ``GET /api/v1/calendar``, ``GET /api/v1/artist``, ``GET /api/v1/artist/{id}`` and
  ``GET /api/v1/album``: database reads.

``/api/v1/artist/{id:int}`` takes a whole number only, so ``/api/v1/artist/lookup`` (a metadata
provider search) can never match it. No ``command``, ``release``, ``search``, ``indexer``,
``downloadclient``, ``config``, ``log``, ``blocklist`` or ``wanted/cutoff`` route is on the list.

Lidarr's answers carry fields MCParr never returns: the artist's ``path`` and ``rootFolderPath``,
a queue row's ``outputPath`` and ``downloadId``, and a history row's ``data`` (download and info
URLs, a path). Each result is projected field by field.
"""

from __future__ import annotations

import heapq
import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Annotated, Any, Final, Self

from pydantic import Field, field_validator, model_validator

from mcparr.kinds.base import ServiceKind
from mcparr.kinds.common import (
    InstanceInput,
    Paged,
    PagedInput,
    as_dict,
    as_list,
    choose_instance,
    flag,
    fold,
    message,
    number,
    read,
    read_each,
    records,
    text,
    when,
    whole,
    word,
)
from mcparr.kinds.servarr import (
    Status,
    headers,
    probe,
    quality,
    read_status,
    schema,
    status_messages,
)
from mcparr.masking_policy import ValueKind
from mcparr.outbound.rules import RequestList, RequestRule
from mcparr.safety.shown import declare
from mcparr.tools.registry import (
    FREE_TEXT,
    MAX_STRING_LENGTH,
    ToolContext,
    ToolError,
    ToolItem,
    ToolOutput,
    ToolSpec,
)

KIND: Final = "lidarr"
MAX_ITEMS: Final = 10
MAX_ALBUMS: Final = 50
MAX_OFFSET: Final = 10_000


SCHEMA: Final = schema(KIND)

_PAGE = {"page": "1"}
_WITH = {"includeArtist": "true", "includeAlbum": "true"}
REQUESTS: Final = RequestList(
    kind=KIND,
    rules=(
        RequestRule("status", "GET", "/api/v1/system/status"),
        RequestRule("health", "GET", "/api/v1/health"),
        RequestRule(
            "queue",
            "GET",
            "/api/v1/queue",
            fixed_query={**_PAGE, **_WITH, "includeUnknownArtistItems": "true"},
            free_query=frozenset({"pageSize"}),
        ),
        RequestRule(
            "history",
            "GET",
            "/api/v1/history",
            fixed_query={
                **_PAGE,
                **_WITH,
                "includeTrack": "true",
                "sortKey": "date",
                "sortDirection": "descending",
            },
            free_query=frozenset({"pageSize", "eventType", "artistIds"}),
        ),
        RequestRule(
            "history_since",
            "GET",
            "/api/v1/history/since",
            fixed_query={**_WITH, "includeTrack": "true"},
            free_query=frozenset({"date", "eventType"}),
        ),
        RequestRule(
            "missing",
            "GET",
            "/api/v1/wanted/missing",
            fixed_query={
                "includeArtist": "true",
                "monitored": "true",
                "sortKey": "releaseDate",
                "sortDirection": "descending",
            },
            free_query=frozenset({"page", "pageSize"}),
        ),
        RequestRule(
            "calendar",
            "GET",
            "/api/v1/calendar",
            fixed_query={"includeArtist": "true", "unmonitored": "false"},
            free_query=frozenset({"start", "end"}),
        ),
        RequestRule("library", "GET", "/api/v1/artist"),
        RequestRule("artist", "GET", "/api/v1/artist/{id:int}"),
        RequestRule("albums", "GET", "/api/v1/album", free_query=frozenset({"artistId"})),
    ),
)


# --- shared projections ---------------------------------------------------------------------------


class AlbumRef(ToolItem):
    artist_id: int | None
    artist: str | None
    album_id: int | None
    album: str | None


def _object(value: object) -> Mapping[str, Any] | None:
    return value if isinstance(value, dict) else None


def _album_ref(record: Mapping[str, Any], album: Mapping[str, Any] | None) -> AlbumRef:
    """The artist and album of a row. ``album`` is the album's own object: the row itself for a
    wanted or calendar row, its ``album`` for a queue or history row."""
    artist = _object(record.get("artist"))
    return AlbumRef(
        artist_id=whole(record.get("artistId")),
        artist=text(KIND, "artist.name", artist.get("artistName")) if artist else None,
        album_id=whole(album.get("id")) if album else whole(record.get("albumId")),
        album=text(KIND, "album.title", album.get("title")) if album else None,
    )


def _ref_text(ref: AlbumRef) -> str:
    return f"{ref.artist or '(unknown artist)'}: {ref.album or '(unknown album)'}"


def _tracks(statistics: object) -> tuple[int | None, int | None]:
    """The tracks of an album, and those with a file (an album's ``statistics``)."""
    stats = _object(statistics) or {}
    return whole(stats.get("trackCount")), whole(stats.get("trackFileCount"))


# --- lidarr_status --------------------------------------------------------------------------------


async def status(context: ToolContext, arguments: InstanceInput) -> Status:
    return await read_status(context, KIND, arguments)


# --- lidarr_queue ---------------------------------------------------------------------------------


class QueueItem(ToolItem):
    release: str | None
    unknown: bool
    item: AlbumRef
    status: str | None
    tracked_status: str | None
    tracked_state: str | None
    protocol: str | None
    quality: str | None
    size_bytes: float | None
    left_bytes: float | None
    estimated_completion: str | None
    added: str | None
    download_client: str | None
    indexer: str | None
    tracks: int | None
    tracks_with_files: int | None
    error: str | None
    messages: list[str]


class Queue(Paged):
    items_field = "items"

    items: list[QueueItem]

    def text(self) -> str:
        lines = [f"{KIND} {self.instance}: {self.returned} of {self.total} queued"]
        for q in self.items:
            state = q.tracked_state or q.status or "?"
            what = f"unknown to Lidarr: {q.release}" if q.unknown else _ref_text(q.item)
            lines.append(f"{state}: {what}")
        return "\n".join(lines)


def _is_unknown(record: Mapping[str, Any]) -> bool:
    """A row Lidarr cannot match to an artist: it has no artist and no artist id."""
    return _object(record.get("artist")) is None and whole(record.get("artistId")) is None


async def queue(context: ToolContext, arguments: PagedInput) -> Queue:
    instance = choose_instance(context, KIND, arguments.instance)
    data = await read(context, instance, "queue", query={"pageSize": arguments.limit})
    items, total = records(data, KIND, instance)
    declare(ValueKind.TRACKER_NAME, (item.get("indexer") for item in items))
    projected = [
        QueueItem(
            release=text(KIND, "queue.title", item.get("title")),
            unknown=_is_unknown(item),
            item=_album_ref(item, _object(item.get("album"))),
            status=word(item.get("status")),
            tracked_status=word(item.get("trackedDownloadStatus")),
            tracked_state=word(item.get("trackedDownloadState")),
            protocol=word(item.get("protocol")),
            quality=quality(item.get("quality")),
            size_bytes=number(item.get("size")),
            left_bytes=number(item.get("sizeleft")),
            estimated_completion=when(item.get("estimatedCompletionTime")),
            added=when(item.get("added")),
            download_client=text(KIND, "queue.download_client", item.get("downloadClient")),
            indexer=text(KIND, "queue.indexer", item.get("indexer")),
            tracks=whole(item.get("trackFileCount")),
            tracks_with_files=whole(item.get("trackHasFileCount")),
            error=message(KIND, "queue.error", item.get("errorMessage")),
            messages=status_messages(KIND, item.get("statusMessages")),
        )
        for item in items[: arguments.limit]
    ]
    return Queue(
        instance=instance,
        total=total,
        returned=len(projected),
        truncated=total > len(projected),
        items=projected,
    )


# --- lidarr_history -------------------------------------------------------------------------------


class HistoryEvent(StrEnum):
    """Lidarr's ``EntityHistoryEventType`` (src/NzbDrone.Core/History/EntityHistory.cs); 0 is
    ``unknown`` and is not offered."""

    GRABBED = "grabbed"
    ARTIST_FOLDER_IMPORTED = "artistFolderImported"
    TRACK_FILE_IMPORTED = "trackFileImported"
    DOWNLOAD_FAILED = "downloadFailed"
    TRACK_FILE_DELETED = "trackFileDeleted"
    TRACK_FILE_RENAMED = "trackFileRenamed"
    ALBUM_IMPORT_INCOMPLETE = "albumImportIncomplete"
    DOWNLOAD_IMPORTED = "downloadImported"
    TRACK_FILE_RETAGGED = "trackFileRetagged"
    DOWNLOAD_IGNORED = "downloadIgnored"


_EVENT_IDS: Final = {event: n for n, event in enumerate(HistoryEvent, start=1)}
_SINCE: Final = re.compile(r"\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}:\d{2}Z)?")
_TIME: Final = "%Y-%m-%dT%H:%M:%SZ"


class HistoryInput(PagedInput):
    event: HistoryEvent | None = Field(default=None, description="Only events of this type")
    since: (
        Annotated[
            str,
            Field(
                pattern=r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}:\d{2}Z)?$",
                max_length=20,
                description="Only events from this UTC date (2026-12-01) or time "
                "(2026-12-01T08:00:00Z) on, newest first",
            ),
        ]
        | None
    ) = None
    artist_id: (
        Annotated[
            int,
            Field(ge=1, le=2_147_483_647, description="Only this artist's events (Lidarr's id)"),
        ]
        | None
    ) = None

    @field_validator("since")
    @classmethod
    def _real_time(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not _SINCE.fullmatch(value):
            raise ValueError("since: give a date such as 2026-12-01")
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise ValueError("since: not a real date or time") from None
        return parsed.replace(tzinfo=UTC).strftime(_TIME)


class HistoryItem(ToolItem):
    date: str | None
    event: str | None
    release: str | None
    item: AlbumRef
    track: str | None
    quality: str | None


class History(Paged):
    items_field = "items"

    items: list[HistoryItem]

    def text(self) -> str:
        lines = [f"{KIND} {self.instance}: {self.returned} of {self.total} history events"]
        lines.extend(f"{h.date} {h.event}: {_ref_text(h.item)}" for h in self.items)
        return "\n".join(lines)


def _history_item(item: Mapping[str, Any]) -> HistoryItem:
    track = _object(item.get("track"))
    return HistoryItem(
        date=when(item.get("date")),
        event=word(item.get("eventType")),
        release=text(KIND, "history.source_title", item.get("sourceTitle")),
        item=_album_ref(item, _object(item.get("album"))),
        track=text(KIND, "track.title", track.get("title")) if track else None,
        quality=quality(item.get("quality")),
    )


def _declare_indexers(rows: list[dict[str, Any]]) -> None:
    """The indexer names a history row's ``data`` holds, which are never returned."""
    declare(
        ValueKind.TRACKER_NAME,
        (d.get("indexer") for d in (_object(r.get("data")) for r in rows) if d is not None),
    )


def _instant(value: object) -> datetime:
    shown = when(value)
    return (
        datetime.fromisoformat(shown.replace("Z", "+00:00"))
        if shown
        else datetime.min.replace(tzinfo=UTC)
    )


async def _stream(
    context: ToolContext, instance: str, rule: str, on_element: Any, query: Mapping[str, Any]
) -> None:
    """``read_each`` for a rule with a query: each element of the answer's array goes to
    ``on_element`` as it arrives."""
    client = context.client(instance)
    try:
        await client.send_each(rule, on_element, query=query)
    finally:
        await client.aclose()


async def history(context: ToolContext, arguments: HistoryInput) -> History:
    instance = choose_instance(context, KIND, arguments.instance)
    if arguments.since is None:
        query: dict[str, int | str] = {"pageSize": arguments.limit}
        if arguments.event is not None:
            query["eventType"] = _EVENT_IDS[arguments.event]
        if arguments.artist_id is not None:
            query["artistIds"] = arguments.artist_id
        data = await read(context, instance, "history", query=query)
        items, total = records(data, KIND, instance)
        rows = items[: arguments.limit]
    else:
        # Lidarr answers this with every event from the date on, oldest first, in one array
        # that has no paging: it is read as it arrives, and only the newest rows are kept.
        since_query: dict[str, int | str] = {"date": arguments.since}
        if arguments.event is not None:
            since_query["eventType"] = arguments.event.value
        kept: list[tuple[datetime, int, dict[str, Any]]] = []
        seen = 0

        def take(entry: Any) -> None:
            nonlocal seen
            if not isinstance(entry, dict):
                return
            if (
                arguments.artist_id is not None
                and whole(entry.get("artistId")) != arguments.artist_id
            ):
                return
            seen += 1
            row = (_instant(entry.get("date")), seen, entry)
            if len(kept) < arguments.limit:
                heapq.heappush(kept, row)
            else:
                heapq.heappushpop(kept, row)

        await _stream(context, instance, "history_since", take, since_query)
        total = seen
        rows = [row for _, _, row in sorted(kept, key=lambda r: (r[0], r[1]), reverse=True)]
    _declare_indexers(rows)
    projected = [_history_item(row) for row in rows]
    return History(
        instance=instance,
        total=total,
        returned=len(projected),
        truncated=total > len(projected),
        items=projected,
    )


# --- lidarr_missing -------------------------------------------------------------------------------


class MissingInput(PagedInput):
    offset: Annotated[
        int,
        Field(ge=0, le=MAX_OFFSET, description="Albums to skip from the newest, to read on"),
    ] = 0


class MissingItem(ToolItem):
    item: AlbumRef
    release_date: str | None
    last_search: str | None
    tracks: int | None
    tracks_with_files: int | None


class Missing(Paged):
    items_field = "items"

    offset: int
    items: list[MissingItem]

    def text(self) -> str:
        lines = [
            f"{KIND} {self.instance}: {self.returned} of {self.total} missing albums"
            + (f" from {self.offset}" if self.offset else "")
        ]
        lines.extend(f"{m.release_date}: {_ref_text(m.item)}" for m in self.items)
        return "\n".join(lines)


def _paging(offset: int, limit: int) -> tuple[int, int, int]:
    """The ``page``, ``pageSize`` and rows to skip that read ``limit`` rows from ``offset``.

    Lidarr pages by number. An offset that is a multiple of the limit is a page of its own; any
    other is read from the first page, with a page size that reaches it, and cut here."""
    if offset % limit == 0:
        return offset // limit + 1, limit, 0
    return 1, offset + limit, offset


async def missing(context: ToolContext, arguments: MissingInput) -> Missing:
    instance = choose_instance(context, KIND, arguments.instance)
    page, size, skip = _paging(arguments.offset, arguments.limit)
    data = await read(context, instance, "missing", query={"page": page, "pageSize": size})
    items, total = records(data, KIND, instance)
    projected = []
    for item in items[skip : skip + arguments.limit]:
        tracks, with_files = _tracks(item.get("statistics"))
        projected.append(
            MissingItem(
                item=_album_ref(item, item),
                release_date=when(item.get("releaseDate")),
                last_search=when(item.get("lastSearchTime")),
                tracks=tracks,
                tracks_with_files=with_files,
            )
        )
    return Missing(
        instance=instance,
        total=total,
        returned=len(projected),
        truncated=total > arguments.offset + len(projected),
        offset=arguments.offset,
        items=projected,
    )


# --- lidarr_calendar ------------------------------------------------------------------------------


class CalendarInput(PagedInput):
    days_back: Annotated[int, Field(ge=0, le=60, description="Days before today to include")] = 0
    days_ahead: Annotated[int, Field(ge=0, le=60, description="Days after today to include")] = 7


class CalendarItem(ToolItem):
    item: AlbumRef
    release_date: str | None
    monitored: bool | None
    tracks: int | None
    tracks_with_files: int | None


class Calendar(Paged):
    items_field = "items"

    start: str
    end: str
    items: list[CalendarItem]

    def text(self) -> str:
        lines = [f"{KIND} {self.instance}: {self.returned} of {self.total} albums releasing"]
        for c in self.items:
            have = f" ({c.tracks_with_files}/{c.tracks} tracks)" if c.tracks else ""
            lines.append(f"{c.release_date}: {_ref_text(c.item)}{have}")
        return "\n".join(lines)


async def calendar(context: ToolContext, arguments: CalendarInput) -> Calendar:
    instance = choose_instance(context, KIND, arguments.instance)
    today = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    start = (today - timedelta(days=arguments.days_back)).strftime(_TIME)
    end = (today + timedelta(days=arguments.days_ahead + 1)).strftime(_TIME)
    data = await read(context, instance, "calendar", query={"start": start, "end": end})
    items = [item for item in as_list(data, KIND, instance) if isinstance(item, dict)]
    projected = []
    for item in items[: arguments.limit]:
        tracks, with_files = _tracks(item.get("statistics"))
        projected.append(
            CalendarItem(
                item=_album_ref(item, item),
                release_date=when(item.get("releaseDate")),
                monitored=flag(item.get("monitored")),
                tracks=tracks,
                tracks_with_files=with_files,
            )
        )
    return Calendar(
        instance=instance,
        start=start,
        end=end,
        total=len(items),
        returned=len(projected),
        truncated=len(items) > len(projected),
        items=projected,
    )


# --- lidarr_item ----------------------------------------------------------------------------------


class ItemInput(InstanceInput):
    id: Annotated[int, Field(ge=1, le=2_147_483_647, description="Lidarr's artist id")] | None = (
        None
    )
    name: (
        Annotated[
            str,
            Field(
                min_length=1,
                max_length=MAX_STRING_LENGTH,
                description="Part of an artist name, matched in Lidarr's own library only",
                json_schema_extra={FREE_TEXT: True},
            ),
        ]
        | None
    ) = None
    albums: bool = Field(
        default=False, description="Also list the artist's albums (needs the id), newest first"
    )

    @model_validator(mode="after")
    def _one(self) -> Self:
        if (self.id is None) == (self.name is None):
            raise ValueError("give either id or name")
        if self.albums and self.id is None:
            raise ValueError("albums needs the artist's id")
        return self


class AlbumItem(ToolItem):
    id: int | None
    title: str | None
    album_type: str | None
    release_date: str | None
    monitored: bool | None
    tracks: int | None
    tracks_with_files: int | None
    size_on_disk_bytes: float | None


class Artist(ToolItem):
    id: int | None
    name: str | None
    type: str | None
    status: str | None
    monitored: bool | None
    foreign_artist_id: str | None
    albums: int | None
    tracks: int | None
    tracks_with_files: int | None
    size_on_disk_bytes: float | None
    added: str | None
    album_list: list[AlbumItem] | None
    album_list_total: int | None


class Items(ToolOutput):
    items_field = "items"

    instance: str
    total: int
    returned: int
    truncated: bool
    items: list[Artist]

    def text(self) -> str:
        lines = [f"{KIND} {self.instance}: {self.returned} of {self.total} artists"]
        for a in self.items:
            have = f", {a.tracks_with_files}/{a.tracks} tracks" if a.tracks else ""
            lines.append(f"{a.id}: {a.name}, {a.status}{have}")
        return "\n".join(lines)


def _album(item: Mapping[str, Any]) -> AlbumItem:
    tracks, with_files = _tracks(item.get("statistics"))
    stats = _object(item.get("statistics")) or {}
    return AlbumItem(
        id=whole(item.get("id")),
        title=text(KIND, "album.title", item.get("title")),
        album_type=word(item.get("albumType")),
        release_date=when(item.get("releaseDate")),
        monitored=flag(item.get("monitored")),
        tracks=tracks,
        tracks_with_files=with_files,
        size_on_disk_bytes=number(stats.get("sizeOnDisk")),
    )


def _artist(
    item: Mapping[str, Any], albums: list[Mapping[str, Any]] | None = None, total: int = 0
) -> Artist:
    stats = _object(item.get("statistics")) or {}
    return Artist(
        id=whole(item.get("id")),
        name=text(KIND, "artist.name", item.get("artistName")),
        type=word(item.get("artistType")),
        status=word(item.get("status")),
        monitored=flag(item.get("monitored")),
        foreign_artist_id=word(item.get("foreignArtistId"), identifier=True),
        albums=whole(stats.get("albumCount")),
        tracks=whole(stats.get("trackCount")),
        tracks_with_files=whole(stats.get("trackFileCount")),
        size_on_disk_bytes=number(stats.get("sizeOnDisk")),
        added=when(item.get("added")),
        album_list=None if albums is None else [_album(a) for a in albums],
        album_list_total=None if albums is None else total,
    )


def _matches(item: Mapping[str, Any], wanted: str) -> bool:
    # ArtistResource has no alternate titles: the name and the sort name are what Lidarr holds.
    names = [item.get("artistName"), item.get("sortName")]
    return any(isinstance(n, str) and wanted in fold(n) for n in names)


def _slim(entry: Mapping[str, Any]) -> dict[str, Any]:
    """The few fields of an album that are read, so a long list costs little to keep."""
    keys = ("id", "title", "albumType", "releaseDate", "monitored", "statistics")
    return {key: entry.get(key) for key in keys}


async def item(context: ToolContext, arguments: ItemInput) -> Items:
    instance = choose_instance(context, KIND, arguments.instance)
    if arguments.id is not None:
        one = as_dict(
            await read(context, instance, "artist", path={"id": arguments.id}), KIND, instance
        )
        listed: list[Mapping[str, Any]] | None = None
        listed_total = 0
        if arguments.albums:
            every: list[dict[str, Any]] = []

            def keep(entry: Any) -> None:
                if isinstance(entry, dict):
                    every.append(_slim(entry))

            await _stream(context, instance, "albums", keep, {"artistId": arguments.id})
            every.sort(key=lambda a: _instant(a.get("releaseDate")), reverse=True)
            listed, listed_total = list(every[:MAX_ALBUMS]), len(every)
        projected = [_artist(one, listed, listed_total)]
        matched = 1
    else:
        wanted = fold(arguments.name or "")
        if not wanted.strip():
            raise ToolError(
                "name: give at least one letter, digit or other mark that is not a space"
            )
        # The whole library is read, one entry at a time: only the first matches are kept.
        found: list[Mapping[str, Any]] = []
        matched = 0

        def take(entry: Any) -> None:
            nonlocal matched
            if isinstance(entry, dict) and _matches(entry, wanted):
                matched += 1
                if len(found) < MAX_ITEMS:
                    found.append(entry)

        await read_each(context, instance, "library", take)
        projected = [_artist(a) for a in found]
    return Items(
        instance=instance,
        total=matched,
        returned=len(projected),
        truncated=matched > len(projected),
        items=projected,
    )


TOOLS: Final = (
    ToolSpec(
        name="lidarr_status",
        title="Lidarr status",
        description="Lidarr's version and the results of its last health checks.",
        service=KIND,
        input_model=InstanceInput,
        output_model=Status,
        run=status,
        requests=("status", "health"),
    ),
    ToolSpec(
        name="lidarr_queue",
        title="Lidarr queue",
        description=(
            "Downloads Lidarr is tracking: release, artist, album, state, progress and errors, "
            "as Lidarr last saw them. A download Lidarr cannot match to an artist in its "
            "library is listed too, with unknown true and its messages."
        ),
        service=KIND,
        input_model=PagedInput,
        output_model=Queue,
        run=queue,
        requests=("queue",),
    ),
    ToolSpec(
        name="lidarr_history",
        title="Lidarr history",
        description=(
            "Lidarr's history, newest first: grabs, imports, failures, deletions. Narrow it "
            "with an event type, an artist id, or a date to read events from. A date reads "
            "every event since then, and a long span of a busy library can be too large."
        ),
        service=KIND,
        input_model=HistoryInput,
        output_model=History,
        run=history,
        requests=("history", "history_since"),
    ),
    ToolSpec(
        name="lidarr_missing",
        title="Lidarr missing albums",
        description=(
            "Monitored albums that have been released and have a track without a file, newest "
            "first, so a partly downloaded album is listed. Read on with offset."
        ),
        service=KIND,
        input_model=MissingInput,
        output_model=Missing,
        run=missing,
        requests=("missing",),
    ),
    ToolSpec(
        name="lidarr_calendar",
        title="Lidarr calendar",
        description="Monitored albums releasing in a window around today.",
        service=KIND,
        input_model=CalendarInput,
        output_model=Calendar,
        run=calendar,
        requests=("calendar",),
    ),
    ToolSpec(
        name="lidarr_item",
        title="Lidarr artist",
        description=(
            "One artist by Lidarr's id, or artists whose name holds the given text, matched in "
            "Lidarr's own library (never a metadata search). With the id, albums true also "
            "lists the artist's albums. A name search reads the whole library, so on a very "
            "large one (over 128 MiB of JSON) use the id instead."
        ),
        service=KIND,
        input_model=ItemInput,
        output_model=Items,
        run=item,
        requests=("library", "artist", "albums"),
    ),
)

LIDARR: Final = ServiceKind(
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
    probe_requests=("status",),
    headers=headers,
    tools=TOOLS,
)

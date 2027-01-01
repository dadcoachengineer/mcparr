"""Lidarr (issue #392): status, queue, history, missing, calendar and one artist.

Every request reads Lidarr's own stored state, through its v1 API with an ``X-Api-Key`` header.
Confirmed in Lidarr's source (``src/Lidarr.Api.V1`` and ``src/NzbDrone.Core`` at commit f602526,
read 2026-12-24; see docs/services.md for each request):

- ``GET /api/v1/system/status`` and ``GET /api/v1/health``: build information, and the results
  of Lidarr's last health checks (``Results()``, not a new check);
- ``GET /api/v1/queue``: the tracked downloads Lidarr already holds in memory, and its pending
  releases, with the ones it cannot match to an artist (``includeUnknownArtistItems``);
- ``GET /api/v1/diskspace`` and ``GET /api/v1/rootfolder``: the disks the app sees (fixed and
  network drives, ``DiskSpaceService``) and its root folders, with their free space;
- ``GET /api/v1/history``, ``GET /api/v1/wanted/missing``,
  ``GET /api/v1/calendar``, ``GET /api/v1/artist``, ``GET /api/v1/artist/{id}`` and
  ``GET /api/v1/album``: database reads.

``/api/v1/artist/{id:int}`` takes a whole number only, so ``/api/v1/artist/lookup`` (a metadata
provider search) can never match it. Of ``command`` only the read of one by its id is on the
list. No ``release``, ``search``, ``indexer``, ``downloadclient``, ``config``, ``log``,
``blocklist`` or ``wanted/cutoff`` route is on it.

Lidarr's answers carry fields MCParr never returns: the artist's ``path`` and ``rootFolderPath``,
a queue row's ``outputPath`` and ``downloadId``, and a history row's ``data`` (download and info
URLs, a path). Each result is projected field by field.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Annotated, Any, Final, Literal, Self

import anyio
from pydantic import Field, model_validator

from mcparr import download_code
from mcparr.kinds import library as lib
from mcparr.kinds.base import ServiceKind
from mcparr.kinds.common import (
    InstanceInput,
    Paged,
    PagedInput,
    as_app_dict,
    choose_instance,
    flag,
    fold,
    message,
    number,
    read,
    read_each,
    read_rows,
    records,
    text,
    when,
    whole,
    word,
)
from mcparr.kinds.servarr import (
    PLAYS_ELSEWHERE,
    REASON_DESCRIPTION,
    OffsetInput,
    ReadQueue,
    SinceInput,
    Status,
    Storage,
    Unmatched,
    filtered_window,
    headers,
    history_window,
    moment,
    narrow_queue,
    probe,
    quality,
    queue_note,
    queue_rows,
    read_places,
    read_status,
    read_storage,
    read_warnings,
    read_window,
    reason,
    records_sorted,
    schema,
    shown_range,
    status_messages,
    unmatched,
)
from mcparr.masking_policy import ValueKind
from mcparr.outbound.client import ResponseTooLarge, ServiceClient
from mcparr.outbound.rules import RequestList, RequestRule
from mcparr.tools.registry import (
    FREE_TEXT,
    MAX_STRING_LENGTH,
    BadArguments,
    ToolContext,
    ToolInput,
    ToolItem,
    ToolOutput,
    ToolSpec,
    UnexpectedAnswer,
)

KIND: Final = "lidarr"
MAX_ITEMS: Final = 10
MAX_ALBUMS: Final = 50
QUEUE_ROWS: Final = 500

ArtistId = Annotated[int, Field(ge=1, le=2_147_483_647)]
AlbumId = Annotated[int, Field(ge=1, le=2_147_483_647)]


SCHEMA: Final = schema(KIND)

_PAGE = {"page": "1"}
_WITH = {"includeArtist": "true", "includeAlbum": "true"}
REQUESTS: Final = RequestList(
    kind=KIND,
    rules=(
        RequestRule("status", "GET", "/api/v1/system/status"),
        # Read by the search actions alone, to see how the command they sent ended.
        RequestRule("command", "GET", "/api/v1/command/{id:int}"),
        RequestRule("health", "GET", "/api/v1/health"),
        RequestRule(
            "queue",
            "GET",
            "/api/v1/queue",
            fixed_query={**_PAGE, **_WITH, "includeUnknownArtistItems": "true"},
            free_query=frozenset({"pageSize", "artistIds"}),
        ),
        RequestRule("queue_status", "GET", "/api/v1/queue/status"),
        RequestRule(
            "history",
            "GET",
            "/api/v1/history",
            fixed_query={
                **_WITH,
                "includeTrack": "true",
                "sortKey": "date",
                "sortDirection": "descending",
            },
            free_query=frozenset({"page", "pageSize", "eventType", "artistIds"}),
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
        RequestRule("diskspace", "GET", "/api/v1/diskspace"),
        RequestRule("rootfolder", "GET", "/api/v1/rootfolder"),
        # Read by the actions that change tags or a quality profile alone.
        RequestRule("tags", "GET", "/api/v1/tag"),
        RequestRule("quality_profiles", "GET", "/api/v1/qualityprofile"),
        RequestRule("metadata_profiles", "GET", "/api/v1/metadataprofile"),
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


class QueueInput(OffsetInput):
    narrows = ("artist_id", "album_id")
    artist_id: ArtistId | None = Field(
        default=None, description="Only downloads of this artist, by Lidarr's artist id"
    )
    album_id: AlbumId | None = Field(
        default=None, description="Only downloads of this album, by Lidarr's album id"
    )


class QueueItem(ToolItem):
    release: str | None
    unknown: bool
    download: str | None = Field(description=download_code.DESCRIPTION)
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


class Queue(ReadQueue):
    items_field = "items"

    known_total: int | None
    unknown_total: int | None
    items: list[QueueItem]
    offset: int = Field(default=0, exclude_if=lambda value: value == 0)
    note: str | None = Field(default=None, exclude_if=lambda value: value is None)
    unmatched: Unmatched | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="With an artist or album given: the downloads Lidarr cannot match to an "
        "artist, which such a list never holds (`known_total` and `unknown_total` are null)",
    )

    def text(self) -> str:
        head = (
            f"{KIND} {self.instance}: {self.returned} of {self.total} queued"
            f"{shown_range(self.returned, self.offset)}"
        )
        if self.unmatched is None and self.unknown_total is None:
            head += f" (not counted: more than {QUEUE_ROWS} rows are queued)"
        elif self.unmatched is None and self.unknown_total:
            head += (
                f" ({self.known_total} known to Lidarr, {self.unknown_total} not recognized by it)"
            )
        lines = [head]
        if self.note:
            lines.append(self.note)
        if self.unmatched is not None:
            lines.append(self.unmatched.note)
        for q in self.items:
            state = q.tracked_state or q.status or "?"
            what = (
                f"not recognized by Lidarr: {q.release or '(no title)'}"
                if q.unknown
                else _ref_text(q.item)
            )
            lines.append(f"{state}: {what}")
        return "\n".join(lines)


def _is_unknown(record: Mapping[str, Any]) -> bool:
    """A row Lidarr cannot match to an artist: it has no artist and no artist id."""
    return _object(record.get("artist")) is None and whole(record.get("artistId")) is None


def _wanted(arguments: QueueInput) -> Callable[[Mapping[str, Any]], bool] | None:
    artist, album = arguments.artist_id, arguments.album_id
    if artist is None and album is None:
        return None

    def keep(row: Mapping[str, Any]) -> bool:
        nested = _object(row.get("album"))
        album_id = whole(row.get("albumId"))
        if album_id is None and nested is not None:
            album_id = whole(nested.get("id"))
        return (artist is None or whole(row.get("artistId")) == artist) and (
            album is None or album_id == album
        )

    return keep


async def queue(context: ToolContext, arguments: QueueInput) -> Queue:
    instance = choose_instance(context, KIND, arguments.instance)
    # One request for up to QUEUE_ROWS rows, so that every count below is of the rows read.
    query: dict[str, str | int] = {"pageSize": QUEUE_ROWS}
    if arguments.artist_id is not None:
        # Lidarr filters its queue by artist from 3.1.0.4875 (`artistIds` is not in the queue of
        # 2.0.7.3711, read at the tags). An older one ignores the parameter, so the rows are
        # checked below as well.
        query["artistIds"] = arguments.artist_id
    items, total = await queue_rows(context, instance, KIND, query)
    read_count, read_total = len(items), total
    keep = _wanted(arguments)
    items, total, partial = narrow_queue(items, total, keep, app_filters=arguments.album_id is None)
    projected = [
        QueueItem(
            release=text(
                KIND, "queue.title", download_code.hide(item.get("title"), item.get("downloadId"))
            ),
            unknown=_is_unknown(item),
            download=download_code.code(item.get("downloadId")),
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
        for item in items[arguments.offset : arguments.offset + arguments.limit]
    ]
    counted = total <= len(items) and not partial and keep is None
    unknown_total = sum(1 for item in items if _is_unknown(item)) if counted else None
    return Queue(
        instance=instance,
        total=total,
        returned=len(projected),
        truncated=total > arguments.offset + len(projected) or partial,
        offset=arguments.offset,
        read_rows=len(items) if partial or read_total > read_count else None,
        known_total=total - unknown_total if unknown_total is not None else None,
        unknown_total=unknown_total,
        items=projected,
        note=queue_note(
            "Lidarr",
            partial=partial,
            read=read_count,
            total=read_total,
            native="artist_id",
            given=arguments.artist_id is not None,
            rows=QUEUE_ROWS,
        ),
        unmatched=await unmatched(context, instance, "Lidarr", "artist") if keep else None,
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
_TIME: Final = "%Y-%m-%dT%H:%M:%SZ"
_EPOCH: Final = datetime.min.replace(tzinfo=UTC)


# A history row is about 17 KB with its artist, album and track, so a page of 500 is about 8.5 MB
# and an offset that is not a multiple of the limit reads two: over the 16 MiB held at once.
MAX_HISTORY_PAGE: Final = 250


class HistoryInput(SinceInput):
    limit: Annotated[
        int,
        Field(
            ge=1, le=MAX_HISTORY_PAGE, description=f"Most items to return (1 to {MAX_HISTORY_PAGE})"
        ),
    ] = 50
    event: HistoryEvent | None = Field(default=None, description="Only events of this type")
    artist_id: ArtistId | None = Field(
        default=None, description="Only events of this artist, by Lidarr's artist id"
    )


class HistoryItem(ToolItem):
    date: str | None
    event: str | None
    release: str | None
    download: str | None = Field(description=download_code.DESCRIPTION)
    item: AlbumRef
    track: str | None
    quality: str | None
    reason: str | None = Field(
        default=None, exclude_if=lambda value: value is None, description=REASON_DESCRIPTION
    )


class History(Paged):
    counts_offset_rows = True
    items_field = "items"

    total: int | None  # type: ignore[assignment]  # None: more rows may follow, none counted
    items: list[HistoryItem]
    offset: int = Field(default=0, exclude_if=lambda value: value == 0)
    order_unproven: bool = Field(default=False, exclude_if=lambda value: not value)

    def past_end_note(self, arguments: ToolInput) -> str | None:
        # With ``since`` the total is not known, and the text says what an empty page means.
        return None if self.total is None else super().past_end_note(arguments)

    def text(self) -> str:
        if self.total is None and self.returned == 0 and self.offset > 0:
            return (
                f"{KIND} {self.instance}: nothing at offset {self.offset} (the list ends before "
                "it, or no more events are newer than since)"
            )
        seen = self.offset + self.returned
        count = f"more than {seen}" if self.total is None else str(self.total)
        lines = [
            f"{KIND} {self.instance}: {self.returned} of {count} history events"
            f"{shown_range(self.returned, self.offset)}"
        ]
        lines.extend(self.own_notes())
        lines.extend(f"{h.date} {h.event}: {_ref_text(h.item)}" for h in self.items)
        return "\n".join(lines)

    def own_notes(self) -> list[str]:
        if not self.order_unproven:
            return []
        return [
            "(the app did not say how it sorts and the dates do not show the order, so the "
            "list is read as newest first without proof)"
        ]


def _history_item(item: Mapping[str, Any]) -> HistoryItem:
    track = _object(item.get("track"))
    return HistoryItem(
        date=when(item.get("date")),
        event=word(item.get("eventType")),
        release=text(
            KIND,
            "history.source_title",
            download_code.hide(item.get("sourceTitle"), item.get("downloadId")),
        ),
        download=download_code.code(item.get("downloadId")),
        item=_album_ref(item, _object(item.get("album"))),
        track=text(KIND, "track.title", track.get("title")) if track else None,
        quality=quality(item.get("quality")),
        reason=reason(KIND, item),
    )


async def history(context: ToolContext, arguments: HistoryInput) -> History:
    instance = choose_instance(context, KIND, arguments.instance)
    extra: dict[str, int] = {}
    if arguments.event is not None:
        extra["eventType"] = _EVENT_IDS[arguments.event]
    if arguments.artist_id is not None:
        extra["artistIds"] = arguments.artist_id

    unproven: list[bool] = []

    async def fetch(page: int, size: int) -> tuple[list[dict[str, Any]], int]:
        query: dict[str, int] = {"page": page, "pageSize": size, **extra}
        answer = await read(context, instance, "history", query=query)
        return records_sorted(
            answer, KIND, instance, key="date", direction="descending", unproven=unproven
        )

    wanted = arguments.artist_id
    rows, total = await history_window(
        fetch,
        arguments.offset,
        arguments.limit,
        since=moment(arguments.since),
        holds=None if wanted is None else lambda row: row.get("artistId") == wanted,
        cannot_filter="Lidarr did not filter its history by artist: it answered for other "
        "artists too",
    )
    projected = [_history_item(row) for row in rows[: arguments.limit]]
    return History(
        instance=instance,
        total=total,
        returned=len(projected),
        truncated=(total is None and bool(projected))
        or (total is not None and arguments.offset + len(projected) < total),
        order_unproven=bool(unproven),
        offset=arguments.offset,
        items=projected,
    )


# --- lidarr_missing -------------------------------------------------------------------------------


class MissingItem(ToolItem):
    item: AlbumRef
    release_date: str | None
    last_search: str | None
    tracks: int | None
    tracks_with_files: int | None


class MissingInput(OffsetInput):
    artist_id: ArtistId | None = Field(
        default=None, description="Only albums of this artist, by Lidarr's artist id"
    )
    name: (
        Annotated[
            str,
            Field(
                min_length=1,
                max_length=MAX_STRING_LENGTH,
                description="Only albums of artists whose name holds this text",
                json_schema_extra={FREE_TEXT: True},
            ),
        ]
        | None
    ) = None


class Missing(Paged):
    counts_offset_rows = True
    items_field = "items"

    items: list[MissingItem]
    offset: int = Field(default=0, exclude_if=lambda value: value == 0)

    def text(self) -> str:
        lines = [
            f"{KIND} {self.instance}: {self.returned} of {self.total} missing albums"
            f"{shown_range(self.returned, self.offset)}"
            f"{' (none match, or nothing is missing)' if self.total == 0 else ''}"
        ]
        lines.extend(f"{m.release_date}: {_ref_text(m.item)}" for m in self.items)
        return "\n".join(lines)


def _slim_missing(record: dict[str, Any]) -> dict[str, Any]:
    """The fields of a wanted album that ``lidarr_missing`` reads, with the artist's name and id
    only, so a list of 10,000 costs little to keep."""
    artist = _object(record.get("artist")) or {}
    stats = _object(record.get("statistics")) or {}
    return {
        "id": record.get("id"),
        "artistId": record.get("artistId"),
        "title": record.get("title"),
        "releaseDate": record.get("releaseDate"),
        "lastSearchTime": record.get("lastSearchTime"),
        "artist": {"artistName": artist.get("artistName")} if artist else None,
        "statistics": {
            "trackCount": stats.get("trackCount"),
            "trackFileCount": stats.get("trackFileCount"),
        },
    }


async def missing(context: ToolContext, arguments: MissingInput) -> Missing:
    instance = choose_instance(context, KIND, arguments.instance)

    async def fetch(page: int, size: int) -> tuple[list[dict[str, Any]], int]:
        query: dict[str, int] = {"page": page, "pageSize": size}
        return records(await read(context, instance, "missing", query=query), KIND, instance)

    if arguments.artist_id is None and arguments.name is None:
        items, total = await read_window(fetch, arguments.offset, arguments.limit)
    else:
        wanted = fold(arguments.name or "x")
        if not wanted.strip():
            raise BadArguments(
                "name: give at least one letter, digit or other mark that is not a space"
            )

        def keep(record: dict[str, Any]) -> bool:
            if arguments.artist_id is not None and record.get("artistId") != arguments.artist_id:
                return False
            artist = record.get("artist")
            return arguments.name is None or (isinstance(artist, dict) and _matches(artist, wanted))

        items, total = await filtered_window(
            fetch, keep, arguments.offset, arguments.limit, shrink=_slim_missing
        )
    projected = []
    for item in items[: arguments.limit]:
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
        truncated=arguments.offset + len(projected) < total,
        offset=arguments.offset,
        items=projected,
    )


# --- lidarr_calendar ------------------------------------------------------------------------------


class CalendarInput(PagedInput):
    narrows = ("days_back", "days_ahead")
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
    items = read_rows(data, KIND, instance, "id", "title")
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
    narrows = ("id", "name", "album")
    id: Annotated[int, Field(ge=1, le=2_147_483_647, description="Lidarr's artist id")] | None = (
        None
    )
    album: (
        Annotated[
            str,
            Field(
                min_length=1,
                max_length=MAX_STRING_LENGTH,
                description="Part of an album title, matched in the albums Lidarr already holds "
                "(its own library only); gives each matching album with its artist",
                json_schema_extra={FREE_TEXT: True},
            ),
        ]
        | None
    ) = None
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
        if sum(v is not None for v in (self.id, self.name, self.album)) != 1:
            raise ValueError("give either id, name or album")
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


class AlbumSearchInfo(ToolItem):
    albums_read: int = Field(description="How many of Lidarr's albums were read for this search")
    complete: bool = Field(
        description="True if every album Lidarr listed was read. False means an album not listed "
        "may still be there: not found is then not proven"
    )
    stopped_by: Literal["time", "size"] | None = Field(
        description="Why the read stopped early: its time limit or its size limit; null if it did "
        "not"
    )
    unreadable: int = Field(description="Albums whose title could not be read, so not matched")
    read_seconds_ago: int = Field(
        description="How old the album list is: MCParr keeps one for a minute, so an album added "
        "since is not in it"
    )


class Items(ToolOutput):
    items_field = "items"

    instance: str
    total: int = Field(description="Artists that match, or with `album` the albums that match")
    returned: int
    truncated: bool
    items: list[Artist]
    album_search: AlbumSearchInfo | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Only for an `album` search: how much of Lidarr's album list was read",
    )

    def text(self) -> str:
        if self.album_search is None:
            head = f"{self.returned} of {self.total} artists"
            if self.total == 0:  # only a name matches nothing: an id not there is an error
                head = "no artist matches the name"
            lines = [f"{KIND} {self.instance}: {head}"]
        else:
            lines = [f"{KIND} {self.instance}: {self.total} matching albums"]
        lines.extend(self.own_notes())
        for a in self.items:
            have = f", {a.tracks_with_files}/{a.tracks} tracks" if a.tracks else ""
            lines.append(f"{a.id}: {a.name}, {a.status}{have}")
            lines.extend(
                f"  album {b.id}: {b.title} ({(b.release_date or '?')[:4]}), "
                f"{b.tracks_with_files}/{b.tracks} tracks with files"
                for b in a.album_list or []
                if self.album_search is not None
            )
        return "\n".join(lines)

    def own_notes(self) -> list[str]:
        info = self.album_search
        if info is None:
            return []
        return album_notes(
            info.albums_read, info.stopped_by, info.unreadable, self.total, info.read_seconds_ago
        )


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


# --- an album by its title ------------------------------------------------------------------------

ALBUM_SECONDS: Final = 8.0
CLOSE_SECONDS: Final = 5.0
# What a read of the album list leaves in the process, in memory only, so that the next question
# about an album does not make Lidarr write the list out again.
ALBUM_KEEP_SECONDS: Final = 60.0
MAX_KEPT_ALBUMS: Final = 20_000
MAX_KEPT_INSTANCES: Final = 4


def _clock() -> float:
    return time.monotonic()


def album_bound_note(read: int, stopped_by: str | None, unreadable: int = 0) -> str:
    if stopped_by is None:
        why = f"{unreadable} albums had no title MCParr could read"
    else:
        why = f"up to its {'time' if stopped_by == 'time' else 'size'} limit"
    return (
        f"Only {read} of Lidarr's albums were read ({why}): an album that is not listed "
        "may still be in Lidarr, so not found is not proven. Use lidarr_item with the artist's "
        "id and albums true to read one artist's albums."
    )


def album_notes(
    read: int, stopped_by: str | None, unreadable: int, matched: int, age: float
) -> list[str]:
    """What a reader must know to take a missing album as missing."""
    if stopped_by is not None or unreadable:
        return [album_bound_note(read, stopped_by, unreadable)]
    if not matched and age >= 1:
        return [album_age_note(age)]
    return []


def album_age_note(age: float) -> str:
    return (
        f"Lidarr's album list was read {round(age)} s ago: an album added since is not in it, "
        "so not found holds for that moment."
    )


class _OutOfTime(Exception):
    """Raised by the album reader past its time limit, to end a read that parses a long answer
    without waiting for the network."""


@dataclass(frozen=True, slots=True)
class _Row:
    """What a match needs of one album, as Lidarr sent it: masked when an answer is made."""

    folded: str
    title: str
    album_id: int | None
    artist_id: int | None
    artist_name: str | None
    foreign_artist_id: object
    foreign_album_id: object
    album_type: object
    release_date: object
    monitored: object
    tracks: int | None
    with_files: int | None
    size: object


@dataclass(frozen=True)
class _Snapshot:
    rows: tuple[_Row, ...]
    read: int
    unreadable: int
    stopped_by: Literal["time", "size"] | None
    at: float


@dataclass(frozen=True)
class AlbumHit:
    """An album of Lidarr's whose title holds the text, with the artist it belongs to."""

    rank: int
    album: AlbumItem
    artist_id: int | None
    artist_name: str | None
    foreign_artist_id: str | None
    foreign_album_id: str | None


@dataclass(frozen=True)
class AlbumSearch:
    hits: list[AlbumHit]
    matched: int
    read: int
    unreadable: int
    stopped_by: Literal["time", "size"] | None
    age: float = 0.0

    @property
    def complete(self) -> bool:
        return self.stopped_by is None and self.unreadable == 0

    def notes(self) -> list[str]:
        return album_notes(self.read, self.stopped_by, self.unreadable, self.matched, self.age)


class _Flight:
    """A read of one instance's album list that is under way, shared by every call that comes
    while it runs."""

    def __init__(self) -> None:
        self.done = anyio.Event()
        self.result: _Snapshot | None = None
        self.error: Exception | None = None


_KEPT: dict[tuple[str, str], _Snapshot] = {}
_FLIGHTS: dict[tuple[str, str], _Flight] = {}


def forget_albums() -> None:
    """Drop every kept album list: the server calls it when it stops, and tests between tests."""
    _KEPT.clear()


def _keep(key: tuple[str, str], snapshot: _Snapshot) -> None:
    now = _clock()
    for old in [k for k, v in _KEPT.items() if k[0] == key[0] or now - v.at >= ALBUM_KEEP_SECONDS]:
        del _KEPT[old]
    # A list that stopped early is read again by the next call, which may get further.
    if snapshot.stopped_by is not None or len(snapshot.rows) > MAX_KEPT_ALBUMS:
        return
    while len(_KEPT) >= MAX_KEPT_INSTANCES:
        del _KEPT[min(_KEPT, key=lambda k: _KEPT[k].at)]
    _KEPT[key] = snapshot


_BRACKETS = re.compile(r"[\(\[][^()\[\]]*[\)\]]")


def _rank(title: str, wanted: str) -> int:
    """0 for the title itself, 1 for it with a bracketed edition, 2 for a title that holds it."""
    if title.strip() == wanted:
        return 0
    if _BRACKETS.sub("", title).strip() == wanted:
        return 1
    return 2


def _row(entry: Mapping[str, Any]) -> _Row | None:
    title = entry.get("title")
    if not isinstance(title, str):
        return None
    artist = _object(entry.get("artist")) or {}
    tracks, with_files = _tracks(entry.get("statistics"))
    stats = _object(entry.get("statistics")) or {}
    artist_name = artist.get("artistName")
    return _Row(
        folded=fold(title),
        title=title,
        album_id=whole(entry.get("id")),
        artist_id=whole(entry.get("artistId")) or whole(artist.get("id")),
        artist_name=artist_name if isinstance(artist_name, str) else None,
        foreign_artist_id=artist.get("foreignArtistId"),
        foreign_album_id=entry.get("foreignAlbumId"),
        album_type=entry.get("albumType"),
        release_date=entry.get("releaseDate"),
        monitored=entry.get("monitored"),
        tracks=tracks,
        with_files=with_files,
        size=stats.get("sizeOnDisk"),
    )


def _hit(row: _Row, rank: int) -> AlbumHit:
    return AlbumHit(
        rank=rank,
        album=AlbumItem(
            id=row.album_id,
            title=text(KIND, "album.title", row.title),
            album_type=word(row.album_type),
            release_date=when(row.release_date),
            monitored=flag(row.monitored),
            tracks=row.tracks,
            tracks_with_files=row.with_files,
            size_on_disk_bytes=number(row.size),
        ),
        artist_id=row.artist_id,
        artist_name=text(KIND, "artist.name", row.artist_name),
        foreign_artist_id=word(row.foreign_artist_id, identifier=True),
        foreign_album_id=word(row.foreign_album_id, identifier=True),
    )


def _year(row: _Row) -> int:
    head = (when(row.release_date) or "")[:4]
    return int(head) if head.isascii() and head.isdigit() else 0


async def _read_albums(client: ServiceClient) -> _Snapshot:
    """Lidarr's whole album list (``GET /api/v1/album`` with no filter, a database read), read as
    it arrives, one album at a time. It ends at its time limit or at the client's size limit, and
    says so: what was not read is not known."""
    rows: list[_Row] = []
    read = unreadable = 0
    due = time.monotonic() + ALBUM_SECONDS

    def take(entry: Any) -> None:
        nonlocal read, unreadable
        if time.monotonic() > due:
            raise _OutOfTime
        row = _row(entry) if isinstance(entry, dict) else None
        if row is None or row.album_id is None:
            unreadable += 1
            return
        read += 1
        rows.append(row)

    stopped: Literal["time", "size"] | None = None
    with anyio.move_on_after(ALBUM_SECONDS) as scope:
        try:
            await client.send_each("albums", take)
        except ResponseTooLarge:
            stopped = "size"
        except _OutOfTime:
            stopped = "time"
    if scope.cancelled_caught:
        stopped = "time"
    if unreadable and not read:
        # Not one album could be read: the answer is not what Lidarr sends, and no list at all
        # must not read as an empty one.
        raise UnexpectedAnswer("lidarr: the album list is not in the expected shape")
    return _Snapshot(tuple(rows), read, unreadable, stopped, _clock())


async def _snapshot(context: ToolContext, instance: str) -> _Snapshot:
    """The album list of ``instance``: the one kept for a minute, the read another call has under
    way, or a read of its own. A kept list belongs to the instance, its address and its
    credential as they are now (the client's fingerprint)."""
    client = context.client(instance)
    try:
        key = (instance, client.fingerprint())
        while True:
            kept = _KEPT.get(key)
            if kept is not None and _clock() - kept.at < ALBUM_KEEP_SECONDS:
                return kept
            flight = _FLIGHTS.get(key)
            if flight is None:
                break
            await flight.done.wait()
            if flight.error is not None:
                # A call that waited gets the error of the read it waited for, as it would have
                # got its own a moment later, and Lidarr, which is failing, is asked once.
                raise flight.error
            if flight.result is not None:
                return flight.result
            # The call that read it was cancelled: read it here.
        flight = _FLIGHTS[key] = _Flight()
        try:
            flight.result = await _read_albums(client)
            _keep(key, flight.result)
            return flight.result
        except Exception as error:
            flight.error = error
            raise
        finally:
            del _FLIGHTS[key]
            flight.done.set()
    finally:
        with anyio.move_on_after(CLOSE_SECONDS, shield=True):
            await client.aclose()


async def find_albums(context: ToolContext, instance: str, wanted: str, limit: int) -> AlbumSearch:
    """The albums Lidarr holds whose title holds ``wanted``: the best ``limit`` of them (by how
    near the title is, then newest, then id), and how many there were."""
    folded = fold(wanted)
    snapshot = await _snapshot(context, instance)
    found = [(_rank(r.folded, folded), r) for r in snapshot.rows if folded in r.folded]
    found.sort(key=lambda f: (f[0], -_year(f[1]), f[1].album_id or 0))
    return AlbumSearch(
        hits=[_hit(r, rank) for rank, r in found[:limit]],
        matched=len(found),
        read=snapshot.read,
        unreadable=snapshot.unreadable,
        stopped_by=snapshot.stopped_by,
        age=_clock() - snapshot.at,
    )


async def item(context: ToolContext, arguments: ItemInput) -> Items:
    instance = choose_instance(context, KIND, arguments.instance)
    if arguments.id is not None:
        one = as_app_dict(
            await read(context, instance, "artist", path={"id": arguments.id}),
            KIND,
            instance,
            "id",
            "artistName",
            "title",
        )
        listed: list[Mapping[str, Any]] | None = None
        listed_total = 0
        if arguments.albums:
            every: list[dict[str, Any]] = []

            def keep_slim(entry: Any) -> None:
                if isinstance(entry, dict):
                    every.append(_slim(entry))

            # Read as it arrives, one album at a time: an artist's albums can be 2,000 at 17 KB.
            await read_each(
                context,
                instance,
                "albums",
                keep_slim,
                query={"artistId": arguments.id},
                rows=("id",),
            )
            every.sort(key=lambda a: moment(a.get("releaseDate")) or _EPOCH, reverse=True)
            listed, listed_total = list(every[:MAX_ALBUMS]), len(every)
        projected = [_artist(one, listed, listed_total)]
        matched = 1
    elif arguments.album is not None:
        return await _item_by_album(context, instance, arguments.album)
    else:
        wanted = fold(arguments.name or "")
        if not wanted.strip():
            raise BadArguments(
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

        await read_each(context, instance, "library", take, rows=("id", "artistName"))
        projected = [_artist(a) for a in found]
    return Items(
        instance=instance,
        total=matched,
        returned=len(projected),
        truncated=matched > len(projected),
        items=projected,
    )


async def _item_by_album(context: ToolContext, instance: str, title: str) -> Items:
    if not fold(title).strip():
        raise BadArguments(
            "album: give at least one letter, digit or other mark that is not a space"
        )
    searched = await find_albums(context, instance, title, MAX_ITEMS)
    # An album with no artist id is its own entry: nothing says which artist it belongs to.
    grouped: dict[tuple[int | None, int], list[AlbumHit]] = {}
    for place, hit in enumerate(searched.hits):
        grouped.setdefault((hit.artist_id, 0 if hit.artist_id else place), []).append(hit)
    artists = [
        Artist(
            id=artist_id,
            name=hits[0].artist_name,
            type=None,
            status=None,
            monitored=None,
            foreign_artist_id=hits[0].foreign_artist_id,
            albums=None,
            tracks=None,
            tracks_with_files=None,
            size_on_disk_bytes=None,
            added=None,
            album_list=[h.album for h in hits],
            album_list_total=len(hits),
        )
        for (artist_id, _), hits in grouped.items()
    ]
    shown = len(searched.hits)
    return Items(
        instance=instance,
        total=searched.matched,
        returned=len(artists),
        truncated=searched.matched > shown,
        items=artists,
        album_search=AlbumSearchInfo(
            albums_read=searched.read,
            complete=searched.complete,
            stopped_by=searched.stopped_by,
            unreadable=searched.unreadable,
            read_seconds_ago=round(searched.age),
        ),
    )


# --- lidarr_artists -------------------------------------------------------------------------------


class ArtistsInput(lib.LibraryInput):
    pass


class ArtistRow(ToolItem):
    id: int | None
    name: str | None
    status: str | None
    monitored: bool | None
    albums: int | None
    tracks: int | None
    tracks_with_files: int | None
    size_on_disk_bytes: float | None
    added: str | None = Field(description="When Lidarr got the artist (UTC)")


class ArtistList(lib.LibraryPage):
    items: list[ArtistRow]

    def text(self) -> str:
        lines = [f"{KIND} {self.instance}: {lib.header_text(self, 'artists')}"]
        for r in self.items:
            gib = (
                f"{r.size_on_disk_bytes / lib.GIB:.1f} GiB" if r.size_on_disk_bytes else "no files"
            )
            lines.append(
                f"{r.id}: {r.name}, {r.tracks_with_files}/{r.tracks} tracks, {gib}, "
                f"added {(r.added or '?')[:10]}"
            )
        lines.extend(self.own_notes())
        return "\n".join(lines)


def _artist_row(entry: Mapping[str, Any]) -> lib.Row:
    stats = _object(entry.get("statistics")) or {}
    with_files = whole(stats.get("trackFileCount"))
    return lib.Row(
        title=lib.sort_title(entry, "sortName", "artistName"),
        size=number(stats.get("sizeOnDisk")),
        added=when(entry.get("added")),
        has_file=None if with_files is None else with_files > 0,
        resolution=None,
        entry=(
            entry.get("id"),
            entry.get("artistName"),
            entry.get("status"),
            entry.get("monitored"),
            stats.get("albumCount"),
            stats.get("trackCount"),
            stats.get("trackFileCount"),
        ),
    )


def _artist_page_row(row: lib.Row) -> ArtistRow:
    artist_id, name, status, monitored, albums, tracks, with_files = row.entry
    return ArtistRow(
        id=whole(artist_id),
        name=text(KIND, "artist.name", name),
        status=word(status),
        monitored=flag(monitored),
        albums=whole(albums),
        tracks=whole(tracks),
        tracks_with_files=whole(with_files),
        size_on_disk_bytes=row.size,
        added=row.added,
    )


async def artists(context: ToolContext, arguments: ArtistsInput) -> ArtistList:
    instance = choose_instance(context, KIND, arguments.instance)
    rows = await lib.read_library(context, instance, _artist_row, ("id", "artistName"))
    chosen = lib.select(rows, arguments)
    shown = [_artist_page_row(r) for r in chosen.page]
    return ArtistList(
        instance=instance,
        library_total=chosen.library_total,
        total=chosen.total,
        matching_size_bytes=chosen.size_bytes,
        offset=arguments.offset,
        returned=len(shown),
        truncated=chosen.next_offset is not None,
        next_offset=chosen.next_offset,
        unclear=chosen.unclear or None,
        not_stated=chosen.not_stated or None,
        items=shown,
    )


UNLISTED: Final = (
    "A root folder is on none of the disks Lidarr lists, so its size is not known here; "
    "another arr's storage tool may have it."
)


# --- lidarr_storage -------------------------------------------------------------------------------


async def storage(context: ToolContext, arguments: InstanceInput) -> Storage:
    return await read_storage(context, KIND, arguments, unlisted=UNLISTED)


TOOLS: Final = (
    ToolSpec(
        name="lidarr_status",
        title="Lidarr status",
        description=(
            "Lidarr's version and the warnings and errors it reports about itself (an update "
            "available, an indexer failing, a missing folder): where to look when asked why "
            "the app is red or whether it is healthy."
        ),
        service=KIND,
        input_model=InstanceInput,
        output_model=Status,
        run=status,
        requests=("status", "health"),
    ),
    ToolSpec(
        name="lidarr_storage",
        title="Lidarr storage",
        description=(
            "How full is the disk, is there room, why is storage red? Percent used, used, "
            "free and size of each disk Lidarr sees, and its root folders, led by the free "
            "space of each root folder, lowest first (a folder that is 'not accessible, or no "
            "answer in time' may only have been slow). Mounts of one file system are one disk. The "
            "figures are what Lidarr sees for the disk its artist folders are on, and say "
            "nothing of snapshots or a recycle bin on the storage behind it. Lidarr lists "
            "fixed and network drives, so a share its folders are on has its size here. "
            "Another app on the same disk shows the same figures: do not add them up."
        ),
        service=KIND,
        input_model=InstanceInput,
        output_model=Storage,
        run=storage,
        requests=("diskspace", "rootfolder"),
    ),
    ToolSpec(
        name="lidarr_queue",
        title="Lidarr queue",
        description=(
            "Downloads Lidarr is tracking: release, artist, album, state, progress and errors, "
            "as Lidarr last saw them. Downloads it does not recognize (added to the client by "
            "hand, or a release it could not match to an artist) are listed too, with `unknown` "
            "true and Lidarr's messages. `known_total` and `unknown_total` say how many rows "
            "are which (null when more than 500 are queued). `download` is a code for the "
            "download: the same code means the same download in every app that lists it, such as "
            "the torrent in a client's list; pass it to the download client's tool (its "
            "`download` argument) to see why the download is slow or stuck. The artist and "
            "album ids are in `item`, and `artist_id` or `album_id` narrows the queue to one "
            "artist or album, so there is no need to read it all. "
            "`offset` reads on, but only through the first 500 rows MCParr reads; a queue can "
            "change between two pages, so a row may be missed or come twice."
        ),
        service=KIND,
        input_model=QueueInput,
        output_model=Queue,
        run=queue,
        requests=("queue", "queue_status"),
    ),
    ToolSpec(
        name="lidarr_history",
        title="Lidarr history",
        description=(
            "Lidarr's history, newest first: grabs, imports, failures, deletions. `event`, "
            "`since` (an ISO date or time) and `artist_id` narrow it, and `offset` reads the "
            "next page (at most 250 events a page). With `since`, `total` is null while the page "
            "ends before any older row, since more may follow. Events of a deleted artist or "
            "album are not listed, and are not in `total`. Each event has `download` (a code for "
            "the download, the same in every app that lists it). A failed or ignored download, "
            "or a deleted file, gives `reason`: the app's own words for why, when it has them. "
            "The text of an incomplete import (`albumImportIncomplete`) is not returned: "
            "lidarr_queue gives the messages of a download that is waiting to be imported."
        ),
        service=KIND,
        input_model=HistoryInput,
        output_model=History,
        run=history,
        requests=("history",),
    ),
    ToolSpec(
        name="lidarr_missing",
        title="Lidarr missing albums",
        description=(
            "Monitored albums that have been released and have a track without a file, newest "
            "first, so a partly downloaded album is listed. `offset` reads the next page; "
            "`artist_id` or `name` (part of an artist name) keeps one artist's albums. For an "
            "album that is downloading, give its `artist_id` to lidarr_queue to see the state, "
            "the error and the `download` code."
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
        name="lidarr_artists",
        title="Lidarr artists",
        description=(
            "Lidarr's whole artist library as a list, filtered and sorted, with the totals of "
            "the whole filter: how many artists match and how much space they take. Ask it for "
            "what takes the most space (`sort`=size), what was added in a period (`added_since`, "
            "`added_before`) or artists with no track files (`has_file`=false). Each row: "
            "Lidarr's id, name, status, albums, tracks and those with files, size on disk, when "
            "Lidarr got it. Read from Lidarr's own library, never a search. " + lib.NOT_PLAYED
        ),
        service=KIND,
        input_model=ArtistsInput,
        output_model=ArtistList,
        run=artists,
        requests=("library",),
    ),
    ToolSpec(
        name="lidarr_item",
        title="Lidarr artist",
        description=(
            "One artist by Lidarr's id, or artists whose name holds the given text, matched in "
            "Lidarr's own library (never a metadata search). With the id, albums true also "
            "lists the artist's albums. A name search reads the whole library, so on a very "
            "large one (over 128 MiB of JSON) use the id instead. `album` (part of a title) "
            "gives the albums Lidarr holds with that title, each with its artist's id: it reads "
            "Lidarr's whole album list, which is large, and says if it stopped before the end, "
            "when an album that is not listed may still be there. " + PLAYS_ELSEWHERE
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
    warnings=read_warnings,
    places=read_places,
    place_requests=("rootfolder",),
    warning_requests=("health",),
    warnings_tool="lidarr_status",
    headers=headers,
    tools=TOOLS,
)

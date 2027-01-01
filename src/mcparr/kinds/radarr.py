"""Radarr (PRD sections 4 and 5): status, queue, history, missing, calendar and one movie.

Every request reads Radarr's own stored state, through its v3 API with an ``X-Api-Key`` header.
Confirmed in Radarr's source (``src/Radarr.Api.V3``, branch ``develop``, commit 517efb8, read
2026-12-16):

- ``GET /api/v3/system/status`` and ``GET /api/v3/health`` (cached results, no new check);
- ``GET /api/v3/queue``: the tracked downloads Radarr holds in memory, never a download client call
  (and, with ``includeUnknownMovieItems=true``, those it has matched to no movie: a filter on it);
- ``GET /api/v3/history``, ``GET /api/v3/wanted/missing``, ``GET /api/v3/calendar``,
  ``GET /api/v3/movie`` and ``GET /api/v3/movie/{id}``: database reads.

``/api/v3/movie/{id:int}`` takes a whole number only, so ``/api/v3/movie/lookup`` (a TMDB search)
can never match it. A history record's ``data`` is never returned: it can hold a release's download
URL, which may carry an indexer key or a passkey.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Annotated, Any, Final, Self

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
    file_name,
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
)

KIND: Final = "radarr"
MAX_ITEMS: Final = 10
QUEUE_ROWS: Final = 500

MovieId = Annotated[int, Field(ge=1, le=2_147_483_647)]

SCHEMA: Final = schema(KIND)

_PAGE = {"page": "1"}
REQUESTS: Final = RequestList(
    kind=KIND,
    rules=(
        RequestRule("status", "GET", "/api/v3/system/status"),
        # Read by the search actions alone, to see how the command they sent ended.
        RequestRule("command", "GET", "/api/v3/command/{id:int}"),
        RequestRule("health", "GET", "/api/v3/health"),
        RequestRule(
            "queue",
            "GET",
            "/api/v3/queue",
            fixed_query={**_PAGE, "includeMovie": "true"},
            free_query=frozenset({"pageSize", "includeUnknownMovieItems", "movieIds"}),
        ),
        RequestRule("queue_status", "GET", "/api/v3/queue/status"),
        RequestRule(
            "history",
            "GET",
            "/api/v3/history",
            fixed_query={
                "includeMovie": "true",
                "sortKey": "date",
                "sortDirection": "descending",
            },
            free_query=frozenset({"page", "pageSize", "eventType", "movieIds"}),
        ),
        RequestRule(
            "missing",
            "GET",
            "/api/v3/wanted/missing",
            fixed_query={
                "monitored": "true",
                "sortKey": "movieMetadata.sortTitle",
                "sortDirection": "ascending",
            },
            free_query=frozenset({"page", "pageSize"}),
        ),
        RequestRule(
            "calendar",
            "GET",
            "/api/v3/calendar",
            fixed_query={"unmonitored": "false"},
            free_query=frozenset({"start", "end"}),
        ),
        RequestRule("diskspace", "GET", "/api/v3/diskspace"),
        RequestRule("rootfolder", "GET", "/api/v3/rootfolder"),
        # Read by the actions that change tags or a quality profile alone.
        RequestRule("tags", "GET", "/api/v3/tag"),
        RequestRule("quality_profiles", "GET", "/api/v3/qualityprofile"),
        RequestRule("library", "GET", "/api/v3/movie"),
        RequestRule("movie", "GET", "/api/v3/movie/{id:int}"),
    ),
)


class MovieRef(ToolItem):
    title: str | None
    year: int | None


def _movie_ref(value: object) -> MovieRef:
    if not isinstance(value, dict):
        return MovieRef(title=None, year=None)
    return MovieRef(
        title=text(KIND, "movie.title", value.get("title")), year=whole(value.get("year"))
    )


def _ref_text(ref: MovieRef) -> str:
    year = f" ({ref.year})" if ref.year else ""
    return f"{ref.title or '(unknown movie)'}{year}"


# --- radarr_status --------------------------------------------------------------------------------


async def status(context: ToolContext, arguments: InstanceInput) -> Status:
    return await read_status(context, KIND, arguments)


# --- radarr_queue ---------------------------------------------------------------------------------


class QueueInput(OffsetInput):
    narrows = ("movie_id",)
    movie_id: MovieId | None = Field(
        default=None, description="Only downloads of this movie, by Radarr's movie id"
    )


class QueueItem(ToolItem):
    release: str | None
    unknown: bool
    movie_id: int | None
    download: str | None = Field(description=download_code.DESCRIPTION)
    movie: MovieRef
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
        description="With a movie given: the downloads Radarr cannot match to a title, which "
        "such a list never holds (`known_total` and `unknown_total` are null)",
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
                f" ({self.known_total} known to Radarr, {self.unknown_total} not recognized by it)"
            )
        lines = [head]
        if self.note:
            lines.append(self.note)
        if self.unmatched is not None:
            lines.append(self.unmatched.note)
        for q in self.items:
            state = q.tracked_state or q.status or "?"
            what = (
                f"not recognized by Radarr: {q.release or '(no title)'}"
                if q.unknown
                else _ref_text(q.movie)
            )
            lines.append(f"{state}: {what}")
        return "\n".join(lines)


def _unknown(item: Mapping[str, Any]) -> bool:
    """A download the app tracks but has matched to nothing in its library: no movie id, and
    no movie (``QueueResourceMapper``: ``movieId`` is the matched movie's id, or null)."""
    return item.get("movieId") is None and not isinstance(item.get("movie"), dict)


def _wanted(arguments: QueueInput) -> Callable[[Mapping[str, Any]], bool] | None:
    wanted = arguments.movie_id
    if wanted is None:
        return None
    return lambda row: whole(row.get("movieId")) == wanted


async def queue(context: ToolContext, arguments: QueueInput) -> Queue:
    instance = choose_instance(context, KIND, arguments.instance)
    # One request for up to QUEUE_ROWS rows, so that every count below is of the rows read.
    query: dict[str, str | int] = {"pageSize": QUEUE_ROWS, "includeUnknownMovieItems": "true"}
    if arguments.movie_id is not None:
        # Radarr filters its queue by movie from 5.2.0.8250 (`movieIds` is not in the queue of
        # 5.1.0.8172, read at the tags). An older one ignores the parameter, so the rows are
        # checked below as well.
        query["movieIds"] = arguments.movie_id
    items, total = await queue_rows(context, instance, KIND, query)
    read_count, read_total = len(items), total
    keep = _wanted(arguments)
    items, total, partial = narrow_queue(items, total, keep, app_filters=True)
    projected = [
        QueueItem(
            release=text(
                KIND, "queue.title", download_code.hide(item.get("title"), item.get("downloadId"))
            ),
            unknown=_unknown(item),
            movie_id=whole(item.get("movieId")),
            download=download_code.code(item.get("downloadId")),
            movie=_movie_ref(item.get("movie")),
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
            error=message(KIND, "queue.error", item.get("errorMessage")),
            messages=status_messages(KIND, item.get("statusMessages")),
        )
        for item in items[arguments.offset : arguments.offset + arguments.limit]
    ]
    counted = total <= len(items) and not partial and keep is None
    unknown_total = sum(1 for item in items if _unknown(item)) if counted else None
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
            "Radarr",
            partial=partial,
            read=read_count,
            total=read_total,
            native="movie_id",
            given=arguments.movie_id is not None,
            rows=QUEUE_ROWS,
        ),
        unmatched=await unmatched(context, instance, "Radarr", "title") if keep else None,
    )


# --- radarr_history -------------------------------------------------------------------------------


class HistoryEvent(StrEnum):
    """Radarr's ``MovieHistoryEventType`` (src/NzbDrone.Core/History/History.cs)."""

    GRABBED = "grabbed"
    DOWNLOAD_FOLDER_IMPORTED = "downloadFolderImported"
    DOWNLOAD_FAILED = "downloadFailed"
    MOVIE_FILE_DELETED = "movieFileDeleted"
    MOVIE_FOLDER_IMPORTED = "movieFolderImported"
    MOVIE_FILE_RENAMED = "movieFileRenamed"
    DOWNLOAD_IGNORED = "downloadIgnored"


# Radarr's numbers skip the values Sonarr's types used (2 and 5).
_EVENT_IDS: Final = {
    HistoryEvent.GRABBED: 1,
    HistoryEvent.DOWNLOAD_FOLDER_IMPORTED: 3,
    HistoryEvent.DOWNLOAD_FAILED: 4,
    HistoryEvent.MOVIE_FILE_DELETED: 6,
    HistoryEvent.MOVIE_FOLDER_IMPORTED: 7,
    HistoryEvent.MOVIE_FILE_RENAMED: 8,
    HistoryEvent.DOWNLOAD_IGNORED: 9,
}


class HistoryInput(SinceInput):
    event: HistoryEvent | None = Field(default=None, description="Only events of this type")
    movie_id: MovieId | None = Field(
        default=None, description="Only events of this movie, by Radarr's movie id"
    )


class HistoryItem(ToolItem):
    date: str | None
    event: str | None
    release: str | None
    movie_id: int | None
    download: str | None = Field(description=download_code.DESCRIPTION)
    movie: MovieRef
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
        lines.extend(f"{h.date} {h.event}: {_ref_text(h.movie)}" for h in self.items)
        return "\n".join(lines)

    def own_notes(self) -> list[str]:
        if not self.order_unproven:
            return []
        return [
            "(the app did not say how it sorts and the dates do not show the order, so the "
            "list is read as newest first without proof)"
        ]


async def history(context: ToolContext, arguments: HistoryInput) -> History:
    instance = choose_instance(context, KIND, arguments.instance)
    extra: dict[str, int] = {}
    if arguments.event is not None:
        extra["eventType"] = _EVENT_IDS[arguments.event]
    if arguments.movie_id is not None:
        extra["movieIds"] = arguments.movie_id

    unproven: list[bool] = []

    async def fetch(page: int, size: int) -> tuple[list[dict[str, Any]], int]:
        query: dict[str, int] = {"page": page, "pageSize": size, **extra}
        answer = await read(context, instance, "history", query=query)
        return records_sorted(
            answer, KIND, instance, key="date", direction="descending", unproven=unproven
        )

    wanted = arguments.movie_id
    items, total = await history_window(
        fetch,
        arguments.offset,
        arguments.limit,
        since=moment(arguments.since),
        holds=None if wanted is None else lambda row: row.get("movieId") == wanted,
        cannot_filter="Radarr 5.2 and later can filter its history by movie; this one answered "
        "for other movies too",
    )
    projected = [
        HistoryItem(
            date=when(item.get("date")),
            event=word(item.get("eventType")),
            release=text(
                KIND,
                "history.source_title",
                download_code.hide(item.get("sourceTitle"), item.get("downloadId")),
            ),
            movie_id=whole(item.get("movieId")),
            download=download_code.code(item.get("downloadId")),
            movie=_movie_ref(item.get("movie")),
            quality=quality(item.get("quality")),
            reason=reason(KIND, item),
        )
        for item in items[: arguments.limit]
    ]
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


# --- shared movie projection ----------------------------------------------------------------------


class Movie(ToolItem):
    id: int | None
    title: str | None
    year: int | None
    status: str | None
    monitored: bool | None
    has_file: bool | None
    available: bool | None
    studio: str | None
    tmdb_id: int | None
    imdb_id: str | None
    in_cinemas: str | None
    digital_release: str | None
    physical_release: str | None
    size_on_disk_bytes: float | None
    added: str | None
    last_search: str | None


def _movie(item: Mapping[str, Any]) -> Movie:
    return Movie(
        id=whole(item.get("id")),
        title=text(KIND, "movie.title", item.get("title")),
        year=whole(item.get("year")),
        status=word(item.get("status")),
        monitored=flag(item.get("monitored")),
        has_file=flag(item.get("hasFile")),
        available=flag(item.get("isAvailable")),
        studio=text(KIND, "movie.studio", item.get("studio")),
        tmdb_id=whole(item.get("tmdbId")),
        imdb_id=word(item.get("imdbId"), identifier=True),
        in_cinemas=when(item.get("inCinemas")),
        digital_release=when(item.get("digitalRelease")),
        physical_release=when(item.get("physicalRelease")),
        size_on_disk_bytes=number(item.get("sizeOnDisk")),
        added=when(item.get("added")),
        last_search=when(item.get("lastSearchTime")),
    )


def _movie_line(m: Movie) -> str:
    have = "have it" if m.has_file else "missing"
    return f"{m.id}: {m.title} ({m.year}), {m.status}, {have}"


# --- radarr_missing -------------------------------------------------------------------------------


class MissingInput(OffsetInput):
    movie_id: MovieId | None = Field(
        default=None, description="Only this movie, by Radarr's movie id"
    )
    title: (
        Annotated[
            str,
            Field(
                min_length=1,
                max_length=MAX_STRING_LENGTH,
                description="Only movies whose title holds this text",
                json_schema_extra={FREE_TEXT: True},
            ),
        ]
        | None
    ) = None


class Missing(Paged):
    counts_offset_rows = True
    items_field = "items"

    items: list[Movie]
    offset: int = Field(default=0, exclude_if=lambda value: value == 0)

    def text(self) -> str:
        lines = [
            f"{KIND} {self.instance}: {self.returned} of {self.total} missing movies"
            f"{shown_range(self.returned, self.offset)}"
            f"{' (none match, or nothing is missing)' if self.total == 0 else ''}"
        ]
        lines.extend(_movie_line(m) for m in self.items)
        return "\n".join(lines)


async def missing(context: ToolContext, arguments: MissingInput) -> Missing:
    instance = choose_instance(context, KIND, arguments.instance)

    async def fetch(page: int, size: int) -> tuple[list[dict[str, Any]], int]:
        query: dict[str, int] = {"page": page, "pageSize": size}
        return records(await read(context, instance, "missing", query=query), KIND, instance)

    if arguments.movie_id is None and arguments.title is None:
        items, total = await read_window(fetch, arguments.offset, arguments.limit)
    else:
        wanted = fold(arguments.title or "x")
        if not wanted.strip():
            raise BadArguments(
                "title: give at least one letter, digit or other mark that is not a space"
            )

        def keep(record: dict[str, Any]) -> bool:
            if arguments.movie_id is not None and record.get("id") != arguments.movie_id:
                return False
            return arguments.title is None or _matches(record, wanted)

        items, total = await filtered_window(fetch, keep, arguments.offset, arguments.limit)
    projected = [_movie(item) for item in items[: arguments.limit]]
    return Missing(
        instance=instance,
        total=total,
        returned=len(projected),
        truncated=arguments.offset + len(projected) < total,
        offset=arguments.offset,
        items=projected,
    )


# --- radarr_calendar ------------------------------------------------------------------------------


class CalendarInput(PagedInput):
    narrows = ("days_back", "days_ahead")
    days_back: Annotated[int, Field(ge=0, le=60, description="Days before today to include")] = 0
    days_ahead: Annotated[int, Field(ge=0, le=60, description="Days after today to include")] = 14


class Calendar(Paged):
    items_field = "items"

    start: str
    end: str
    items: list[Movie]

    def text(self) -> str:
        lines = [f"{KIND} {self.instance}: {self.returned} of {self.total} movies releasing"]
        for m in self.items:
            dates = ", ".join(
                f"{label} {value[:10]}"
                for label, value in (
                    ("cinemas", m.in_cinemas),
                    ("digital", m.digital_release),
                    ("physical", m.physical_release),
                )
                if value
            )
            lines.append(f"{_movie_line(m)}; {dates}")
        return "\n".join(lines)


async def calendar(context: ToolContext, arguments: CalendarInput) -> Calendar:
    instance = choose_instance(context, KIND, arguments.instance)
    today = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    start = (today - timedelta(days=arguments.days_back)).strftime("%Y-%m-%dT%H:%M:%SZ")
    end = (today + timedelta(days=arguments.days_ahead + 1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    data = await read(context, instance, "calendar", query={"start": start, "end": end})
    items = read_rows(data, KIND, instance, "id", "title")
    projected = [_movie(item) for item in items[: arguments.limit]]
    return Calendar(
        instance=instance,
        start=start,
        end=end,
        total=len(items),
        returned=len(projected),
        truncated=len(items) > len(projected),
        items=projected,
    )


# --- radarr_item ----------------------------------------------------------------------------------


class ItemInput(InstanceInput):
    narrows = ("id", "title")
    id: Annotated[int, Field(ge=1, le=2_147_483_647, description="Radarr's movie id")] | None = None
    title: (
        Annotated[
            str,
            Field(
                min_length=1,
                max_length=MAX_STRING_LENGTH,
                description="Part of a movie title, matched in Radarr's own library only",
                json_schema_extra={FREE_TEXT: True},
            ),
        ]
        | None
    ) = None

    @model_validator(mode="after")
    def _one(self) -> Self:
        if (self.id is None) == (self.title is None):
            raise ValueError("give either id or title")
        return self


class MovieItem(Movie):
    file_name: str | None = Field(
        description="The movie's file name, never its folders: the name tdarr_file takes to find "
        "the file in Tdarr. Null when Radarr holds no file for the movie"
    )
    file_size_bytes: float | None
    file_quality: str | None


def _movie_item(item: Mapping[str, Any]) -> MovieItem:
    nested = item.get("movieFile")
    stored: Mapping[str, Any] = nested if isinstance(nested, dict) else {}
    named = file_name(KIND, stored.get("relativePath"))
    if named is None:
        named = file_name(KIND, stored.get("path"))
    return MovieItem(
        **_movie(item).model_dump(),
        file_name=named,
        file_size_bytes=number(stored.get("size")),
        file_quality=quality(stored.get("quality")),
    )


class Items(ToolOutput):
    items_field = "items"

    instance: str
    total: int
    returned: int
    truncated: bool
    items: list[MovieItem]

    def text(self) -> str:
        head = f"{self.returned} of {self.total} movies"
        if self.total == 0:  # only a title matches nothing: an id that is not there is an error
            head = "no movie matches the title"
        lines = [f"{KIND} {self.instance}: {head}"]
        lines.extend(
            _movie_line(m) + (f", file {m.file_name}" if m.file_name else "") for m in self.items
        )
        return "\n".join(lines)


def _matches(item: Mapping[str, Any], wanted: str) -> bool:
    titles = [item.get("title"), item.get("sortTitle"), item.get("originalTitle")]
    alternates = item.get("alternateTitles")
    if isinstance(alternates, list):
        titles.extend(a.get("title") for a in alternates if isinstance(a, dict))
    return any(isinstance(t, str) and wanted in fold(t) for t in titles)


async def item(context: ToolContext, arguments: ItemInput) -> Items:
    instance = choose_instance(context, KIND, arguments.instance)
    if arguments.id is not None:
        one = await read(context, instance, "movie", path={"id": arguments.id})
        found, matched = [as_app_dict(one, KIND, instance, "id", "title")], 1
    else:
        wanted = fold(arguments.title or "")
        if not wanted.strip():
            raise BadArguments(
                "title: give at least one letter, digit or other mark that is not a space"
            )
        # The whole library is read, one entry at a time: only the first matches are kept.
        found, matched = [], 0

        def take(entry: Any) -> None:
            nonlocal matched
            if isinstance(entry, dict) and _matches(entry, wanted):
                matched += 1
                if len(found) < MAX_ITEMS:
                    found.append(entry)

        await read_each(context, instance, "library", take, rows=("id", "title"))
    projected = [_movie_item(m) for m in found]
    return Items(
        instance=instance,
        total=matched,
        returned=len(projected),
        truncated=matched > len(projected),
        items=projected,
    )


# --- radarr_movies --------------------------------------------------------------------------------


class MoviesInput(lib.LibraryInput):
    narrows = (*lib.LibraryInput.narrows, "resolution")
    resolution: int | None = Field(
        default=None,
        ge=144,
        le=4320,
        description="Only movies whose file has this resolution in Radarr's quality, such as 2160 "
        "for 4K, 1080 or 720. It is the quality Radarr gave the file (from its name and what was "
        "grabbed), not a measure of the picture; a movie with no file is never matched",
    )


class MovieRow(ToolItem):
    id: int | None
    title: str | None
    year: int | None
    monitored: bool | None
    has_file: bool | None
    size_on_disk_bytes: float | None
    quality: str | None = Field(description="The quality of its file, as Radarr names it")
    resolution: int | None = Field(description="The quality's resolution: 2160, 1080, 720...")
    added: str | None = Field(description="When Radarr got the movie (UTC)")
    tmdb_id: int | None


class Movies(lib.LibraryPage):
    items: list[MovieRow]

    def text(self) -> str:
        lines = [f"{KIND} {self.instance}: {lib.header_text(self, 'movies')}"]
        for m in self.items:
            gib = f"{m.size_on_disk_bytes / lib.GIB:.1f} GiB" if m.size_on_disk_bytes else "no file"
            lines.append(
                f"{m.id}: {m.title} ({m.year}), {m.quality or 'no quality'}, {gib}, "
                f"added {(m.added or '?')[:10]}"
            )
        lines.extend(self.own_notes())
        return "\n".join(lines)


def _movie_row(entry: Mapping[str, Any]) -> lib.Row:
    nested = entry.get("movieFile")
    stored: Mapping[str, Any] = nested if isinstance(nested, dict) else {}
    known = stored.get("quality")
    deep = known.get("quality") if isinstance(known, dict) else None
    resolution = whole(deep.get("resolution")) if isinstance(deep, dict) else None
    return lib.Row(
        title=lib.sort_title(entry, "sortTitle", "title"),
        size=number(entry.get("sizeOnDisk")),
        added=when(entry.get("added")),
        has_file=flag(entry.get("hasFile")),
        resolution=resolution if resolution is not None and resolution > 0 else None,
        entry=(
            entry.get("id"),
            entry.get("title"),
            entry.get("year"),
            entry.get("monitored"),
            entry.get("tmdbId"),
            deep.get("name") if isinstance(deep, dict) else None,
        ),
    )


def _movie_page_row(row: lib.Row) -> MovieRow:
    movie_id, title, year, monitored, tmdb_id, named = row.entry
    return MovieRow(
        id=whole(movie_id),
        title=text(KIND, "movie.title", title),
        year=whole(year),
        monitored=flag(monitored),
        has_file=row.has_file,
        size_on_disk_bytes=row.size,
        quality=word(named, max_length=60),
        resolution=row.resolution,
        added=row.added,
        tmdb_id=whole(tmdb_id),
    )


async def movies(context: ToolContext, arguments: MoviesInput) -> Movies:
    instance = choose_instance(context, KIND, arguments.instance)
    rows = await lib.read_library(context, instance, _movie_row, ("id", "title"))
    chosen = lib.select(rows, arguments, resolution=arguments.resolution)
    shown = [_movie_page_row(r) for r in chosen.page]
    return Movies(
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
    "A root folder is on none of the disks Radarr lists, so its size is not known here; "
    "another arr's storage tool may have it."
)


# --- radarr_storage --------------------------------------------------------------------------


async def storage(context: ToolContext, arguments: InstanceInput) -> Storage:
    return await read_storage(context, KIND, arguments, unlisted=UNLISTED)


TOOLS: Final = (
    ToolSpec(
        name="radarr_status",
        title="Radarr status",
        description=(
            "Radarr's version and the warnings and errors it reports about itself (an update "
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
        name="radarr_storage",
        title="Radarr storage",
        description=(
            "How full is the disk, is there room, why is storage red? Percent used, used, "
            "free and size of each disk Radarr sees, and its root folders, led by the free "
            "space of each root folder, lowest first (a folder that is 'not accessible, or no "
            "answer in time' may only have been slow). Mounts of one file system are one disk. The "
            "figures are what Radarr sees for the disk its movie folders are on, and say "
            "nothing of snapshots or a recycle bin on the storage behind it. Radarr lists "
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
        name="radarr_queue",
        title="Radarr queue",
        description=(
            "Downloads Radarr is tracking: release, movie, state, progress and errors, as "
            "Radarr last saw them. Downloads it does not recognize (added to the client by hand, "
            "or a release it could not match to a movie) are listed too, with `unknown` true "
            "and Radarr's messages. `known_total` and `unknown_total` say how many rows "
            "are which (null when more than 500 are queued). `movie_id` is Radarr's id, and "
            "narrows the queue to one movie, so there is no need to read it all. `download` is a "
            "code for the download: pass it to the download client's tool (its `download` "
            "argument) to see why the download is slow or stuck; the same code is the same "
            "download in every app that lists it. "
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
        name="radarr_history",
        title="Radarr history",
        description=(
            "Radarr's history, newest first: grabs, imports, failures, deletions. `since` (an "
            "ISO date or time) and `movie_id` narrow it, and `offset` reads the next page. "
            "Each event has `movie_id` and `download` (a code for the download, the same in "
            "every app that lists it). A failed or ignored download, or a deleted file, gives "
            "`reason`: the app's own words for why, when it has them. "
            "With `since`, `total` is null while the page ends before any older row, "
            "since more may follow."
        ),
        service=KIND,
        input_model=HistoryInput,
        output_model=History,
        run=history,
        requests=("history",),
    ),
    ToolSpec(
        name="radarr_missing",
        title="Radarr missing movies",
        description=(
            "Monitored movies without a file, by title. `offset` reads the next page; `movie_id` "
            "or `title` (part of a title) keeps the movies that match. For a movie that is "
            "downloading, give its `movie_id` to radarr_queue to see the state, the error and "
            "the `download` code."
        ),
        service=KIND,
        input_model=MissingInput,
        output_model=Missing,
        run=missing,
        requests=("missing",),
    ),
    ToolSpec(
        name="radarr_calendar",
        title="Radarr calendar",
        description="Monitored movies with a cinema, digital or physical release around today.",
        service=KIND,
        input_model=CalendarInput,
        output_model=Calendar,
        run=calendar,
        requests=("calendar",),
    ),
    ToolSpec(
        name="radarr_movies",
        title="Radarr movies",
        description=(
            "Radarr's whole movie library as a list, filtered and sorted, with the totals of "
            "the whole filter: how many movies match and how much space they take. Ask it for "
            "what is in 4K (`resolution`=2160), what takes the most space (`sort`=size), what "
            "was added in a period (`added_since`, `added_before`), or movies with no file "
            "(`has_file`=false). Each row: Radarr's id, title, year, quality and resolution of "
            "its file, size on disk, when Radarr got it. Read from Radarr's own library, never "
            "a search. " + lib.NOT_PLAYED
        ),
        service=KIND,
        input_model=MoviesInput,
        output_model=Movies,
        run=movies,
        requests=("library",),
    ),
    ToolSpec(
        name="radarr_item",
        title="Radarr movie",
        description=(
            "One movie by Radarr's id, or movies whose title holds the given text, matched in "
            "Radarr's own library (never a TMDB search). A title search reads the whole "
            "library, so on a very large one (over 128 MiB of JSON) use the id instead. Also gives "
            "the movie's file name (never its folders), size and quality; pass that name to "
            "tdarr_file to find the file in Tdarr. " + PLAYS_ELSEWHERE
        ),
        service=KIND,
        input_model=ItemInput,
        output_model=Items,
        run=item,
        requests=("library", "movie"),
    ),
)

RADARR: Final = ServiceKind(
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
    warnings_tool="radarr_status",
    headers=headers,
    tools=TOOLS,
)

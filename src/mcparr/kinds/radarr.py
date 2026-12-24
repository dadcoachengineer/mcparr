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

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Annotated, Any, Final, Self

from pydantic import Field, model_validator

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
    Newest,
    OffsetInput,
    SinceInput,
    Status,
    Storage,
    filtered_window,
    headers,
    moment,
    probe,
    quality,
    read_status,
    read_storage,
    read_window,
    schema,
    shown_range,
    status_messages,
    stream_list,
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

KIND: Final = "radarr"
MAX_ITEMS: Final = 10

MovieId = Annotated[int, Field(ge=1, le=2_147_483_647)]

SCHEMA: Final = schema(KIND)

_PAGE = {"page": "1"}
REQUESTS: Final = RequestList(
    kind=KIND,
    rules=(
        RequestRule("status", "GET", "/api/v3/system/status"),
        RequestRule("health", "GET", "/api/v3/health"),
        RequestRule(
            "queue",
            "GET",
            "/api/v3/queue",
            fixed_query={**_PAGE, "includeMovie": "true"},
            free_query=frozenset({"pageSize", "includeUnknownMovieItems"}),
        ),
        RequestRule(
            "history",
            "GET",
            "/api/v3/history",
            fixed_query={
                "includeMovie": "true",
                "sortKey": "date",
                "sortDirection": "descending",
            },
            free_query=frozenset({"page", "pageSize", "eventType"}),
        ),
        RequestRule(
            "history_since",
            "GET",
            "/api/v3/history/since",
            fixed_query={"includeMovie": "true"},
            free_query=frozenset({"date", "eventType"}),
        ),
        RequestRule(
            "history_movie",
            "GET",
            "/api/v3/history/movie",
            fixed_query={"includeMovie": "true"},
            free_query=frozenset({"movieId", "eventType"}),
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


class QueueItem(ToolItem):
    release: str | None
    unknown: bool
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


class Queue(Paged):
    items_field = "items"

    known_total: int
    unknown_total: int
    items: list[QueueItem]

    def text(self) -> str:
        head = f"{KIND} {self.instance}: {self.returned} of {self.total} queued"
        if self.unknown_total:
            head += (
                f" ({self.known_total} known to Radarr, {self.unknown_total} not recognized by it)"
            )
        lines = [head]
        for q in self.items:
            state = q.tracked_state or q.status or "?"
            what = f"not recognized by Radarr: {q.release}" if q.unknown else _ref_text(q.movie)
            lines.append(f"{state}: {what}")
        return "\n".join(lines)


def _unknown(item: Mapping[str, Any]) -> bool:
    """A download the app tracks but has matched to nothing in its library: no movie id, and
    no movie (``QueueResourceMapper``: ``movieId`` is the matched movie's id, or null)."""
    return item.get("movieId") is None and not isinstance(item.get("movie"), dict)


async def _unknown_total(
    context: ToolContext, instance: str, total: int, shown: list[dict[str, Any]]
) -> int:
    """How many of the ``total`` queued downloads the app does not recognize. A page that holds
    the whole queue is counted as it is. Else the queue is asked once more, for one record and
    without those downloads, and its total is the number of the others."""
    if total <= len(shown):
        return sum(1 for item in shown if _unknown(item))
    asked: dict[str, str | int] = {"pageSize": 1, "includeUnknownMovieItems": "false"}
    _, recognized = records(await read(context, instance, "queue", query=asked), KIND, instance)
    return max(total - min(recognized, total), 0)


async def queue(context: ToolContext, arguments: PagedInput) -> Queue:
    instance = choose_instance(context, KIND, arguments.instance)
    query: dict[str, str | int] = {"pageSize": arguments.limit, "includeUnknownMovieItems": "true"}
    items, total = records(await read(context, instance, "queue", query=query), KIND, instance)
    declare(ValueKind.TRACKER_NAME, (item.get("indexer") for item in items))
    projected = [
        QueueItem(
            release=text(KIND, "queue.title", item.get("title")),
            unknown=_unknown(item),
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
        for item in items[: arguments.limit]
    ]
    unknown_total = await _unknown_total(context, instance, total, items[: arguments.limit])
    return Queue(
        instance=instance,
        total=total,
        returned=len(projected),
        truncated=total > len(projected),
        known_total=total - unknown_total,
        unknown_total=unknown_total,
        items=projected,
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
    movie: MovieRef
    quality: str | None


class History(Paged):
    items_field = "items"

    items: list[HistoryItem]
    offset: int = Field(default=0, exclude_if=lambda value: value == 0)

    def text(self) -> str:
        lines = [
            f"{KIND} {self.instance}: {self.returned} of {self.total} history events"
            f"{shown_range(self.returned, self.offset)}"
        ]
        lines.extend(f"{h.date} {h.event}: {_ref_text(h.movie)}" for h in self.items)
        return "\n".join(lines)


def _slim_event(record: Mapping[str, Any]) -> dict[str, Any]:
    """What the projection reads of a history record, so a long list kept in memory stays small."""
    movie = record.get("movie")
    return {
        "id": record.get("id"),
        "date": record.get("date"),
        "eventType": record.get("eventType"),
        "sourceTitle": record.get("sourceTitle"),
        "quality": record.get("quality"),
        "movie": {"title": movie.get("title"), "year": movie.get("year")}
        if isinstance(movie, dict)
        else None,
    }


async def _events_since(
    context: ToolContext, instance: str, arguments: HistoryInput, event: dict[str, int]
) -> tuple[list[dict[str, Any]], int]:
    """History from the app's lists that answer whole (``/history/since``, ``/history/movie``),
    read as they arrive, newest first from ``offset``, and how many there are."""
    newest = Newest(arguments.offset, arguments.limit)
    start = moment(arguments.since)

    def take(entry: Any) -> None:
        if not isinstance(entry, dict):
            return
        date = moment(entry.get("date"))
        if start is not None and (date is None or date < start):
            return
        newest.add(date, entry.get("id"), _slim_event(entry))

    if arguments.movie_id is not None:
        # The movie's own list has no date to start at: the start is applied above.
        await stream_list(
            context, instance, "history_movie", take, {"movieId": arguments.movie_id, **event}
        )
    else:
        query: dict[str, str | int] = {"date": arguments.since or "", **event}
        await stream_list(context, instance, "history_since", take, query)
    return newest.window(), newest.count


async def history(context: ToolContext, arguments: HistoryInput) -> History:
    instance = choose_instance(context, KIND, arguments.instance)
    event: dict[str, int] = {}
    if arguments.event is not None:
        event["eventType"] = _EVENT_IDS[arguments.event]
    if arguments.since is None and arguments.movie_id is None:

        async def fetch(page: int, size: int) -> tuple[list[dict[str, Any]], int]:
            query: dict[str, int] = {"page": page, "pageSize": size, **event}
            return records(await read(context, instance, "history", query=query), KIND, instance)

        items, total = await read_window(fetch, arguments.offset, arguments.limit)
    else:
        items, total = await _events_since(context, instance, arguments, event)
    projected = [
        HistoryItem(
            date=when(item.get("date")),
            event=word(item.get("eventType")),
            release=text(KIND, "history.source_title", item.get("sourceTitle")),
            movie=_movie_ref(item.get("movie")),
            quality=quality(item.get("quality")),
        )
        for item in items[: arguments.limit]
    ]
    return History(
        instance=instance,
        total=total,
        returned=len(projected),
        truncated=arguments.offset + len(projected) < total,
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
    items_field = "items"

    items: list[Movie]
    offset: int = Field(default=0, exclude_if=lambda value: value == 0)

    def text(self) -> str:
        lines = [
            f"{KIND} {self.instance}: {self.returned} of {self.total} missing movies"
            f"{shown_range(self.returned, self.offset)}"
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
            raise ToolError(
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
    items = [item for item in as_list(data, KIND, instance) if isinstance(item, dict)]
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


class Items(ToolOutput):
    items_field = "items"

    instance: str
    total: int
    returned: int
    truncated: bool
    items: list[Movie]

    def text(self) -> str:
        lines = [f"{KIND} {self.instance}: {self.returned} of {self.total} movies"]
        lines.extend(_movie_line(m) for m in self.items)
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
        found, matched = [as_dict(one, KIND, instance)], 1
    else:
        wanted = fold(arguments.title or "")
        if not wanted.strip():
            raise ToolError(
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

        await read_each(context, instance, "library", take)
    projected = [_movie(m) for m in found]
    return Items(
        instance=instance,
        total=matched,
        returned=len(projected),
        truncated=matched > len(projected),
        items=projected,
    )


# --- radarr_storage --------------------------------------------------------------------------


async def storage(context: ToolContext, arguments: InstanceInput) -> Storage:
    return await read_storage(context, KIND, arguments)


TOOLS: Final = (
    ToolSpec(
        name="radarr_status",
        title="Radarr status",
        description=(
            "Radarr's version and its own health warnings, such as an update, a failing indexer "
            "or a missing folder."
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
            "How full is the disk, is there room, why is storage red? Percent used, used, free and "
            "size of each disk Radarr sees, the fullest first, and the state of its root folders. "
            "The figures are what Radarr sees for the disk its movie folders are on, also over a "
            "network share, and say nothing of snapshots or a recycle bin on the storage behind "
            "it. Another app on the same disk shows the same figures: do not add them up."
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
            "and Radarr's messages; `known_total` and `unknown_total` say how many are which."
        ),
        service=KIND,
        input_model=PagedInput,
        output_model=Queue,
        run=queue,
        requests=("queue",),
    ),
    ToolSpec(
        name="radarr_history",
        title="Radarr history",
        description=(
            "Radarr's history, newest first: grabs, imports, failures, deletions. `since` (an ISO "
            "date or time) and `movie_id` narrow it, and `offset` reads the next page."
        ),
        service=KIND,
        input_model=HistoryInput,
        output_model=History,
        run=history,
        requests=("history", "history_since", "history_movie"),
    ),
    ToolSpec(
        name="radarr_missing",
        title="Radarr missing movies",
        description=(
            "Monitored movies without a file, by title. `offset` reads the next page; `movie_id` "
            "or `title` (part of a title) keeps the movies that match."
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
        name="radarr_item",
        title="Radarr movie",
        description=(
            "One movie by Radarr's id, or movies whose title holds the given text, matched in "
            "Radarr's own library (never a TMDB search). A title search reads the whole "
            "library, so on a very large one (over 128 MiB of JSON) use the id instead."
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
    headers=headers,
    tools=TOOLS,
)

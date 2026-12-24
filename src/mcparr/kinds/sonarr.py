"""Sonarr (PRD sections 4 and 5): status, queue, history, missing, calendar and one series.

Every request reads Sonarr's own stored state, through its v3 API with an ``X-Api-Key`` header.
Confirmed in Sonarr's source (``src/Sonarr.Api.V3``, branch ``develop``, read 2026-12-16):

- ``GET /api/v3/system/status`` and ``GET /api/v3/health``: build information, and the results
  of Sonarr's last health checks (``Results()``, not a new check);
- ``GET /api/v3/queue``: the tracked downloads Sonarr already holds in memory (and, with
  ``includeUnknownSeriesItems=true``, those it has matched to no series: a filter on that list);
- ``GET /api/v3/history``, ``GET /api/v3/wanted/missing``, ``GET /api/v3/calendar``,
  ``GET /api/v3/series`` and ``GET /api/v3/series/{id}``: database reads.

``/api/v3/series/{id:int}`` takes a whole number only, so ``/api/v3/series/lookup`` (a TVDB search)
can never match it. No ``command``, ``release``, ``indexer`` or ``lookup`` route is on the list.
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

KIND: Final = "sonarr"
MAX_ITEMS: Final = 10

SeriesId = Annotated[int, Field(ge=1, le=2_147_483_647)]


SCHEMA: Final = schema(KIND)

_PAGE = {"page": "1"}
_WITH_SERIES = {"includeSeries": "true", "includeEpisode": "true"}
REQUESTS: Final = RequestList(
    kind=KIND,
    rules=(
        RequestRule("status", "GET", "/api/v3/system/status"),
        RequestRule("health", "GET", "/api/v3/health"),
        RequestRule(
            "queue",
            "GET",
            "/api/v3/queue",
            fixed_query={**_PAGE, "includeSeries": "true", "includeEpisode": "true"},
            free_query=frozenset({"pageSize", "includeUnknownSeriesItems"}),
        ),
        RequestRule(
            "history",
            "GET",
            "/api/v3/history",
            fixed_query={
                "includeSeries": "true",
                "includeEpisode": "true",
                "sortKey": "date",
                "sortDirection": "descending",
            },
            free_query=frozenset({"page", "pageSize", "eventType"}),
        ),
        RequestRule(
            "history_since",
            "GET",
            "/api/v3/history/since",
            fixed_query=_WITH_SERIES,
            free_query=frozenset({"date", "eventType"}),
        ),
        RequestRule(
            "history_series",
            "GET",
            "/api/v3/history/series",
            fixed_query=_WITH_SERIES,
            free_query=frozenset({"seriesId", "eventType"}),
        ),
        RequestRule(
            "missing",
            "GET",
            "/api/v3/wanted/missing",
            fixed_query={
                "includeSeries": "true",
                "monitored": "true",
                "sortKey": "episodes.airDateUtc",
                "sortDirection": "descending",
            },
            free_query=frozenset({"page", "pageSize"}),
        ),
        RequestRule(
            "calendar",
            "GET",
            "/api/v3/calendar",
            fixed_query={"includeSeries": "true", "unmonitored": "false"},
            free_query=frozenset({"start", "end"}),
        ),
        RequestRule("diskspace", "GET", "/api/v3/diskspace"),
        RequestRule("rootfolder", "GET", "/api/v3/rootfolder"),
        RequestRule("library", "GET", "/api/v3/series"),
        RequestRule("series", "GET", "/api/v3/series/{id:int}"),
    ),
)


# --- shared projections ---------------------------------------------------------------------------


class EpisodeRef(ToolItem):
    series: str | None
    season: int | None
    episode: int | None
    title: str | None


def _episode(record: Mapping[str, Any]) -> EpisodeRef:
    nested = record.get("episode")
    episode: Mapping[str, Any] = nested if isinstance(nested, dict) else record
    series = record.get("series")
    return EpisodeRef(
        series=text(KIND, "series.title", series.get("title"))
        if isinstance(series, dict)
        else None,
        season=whole(episode.get("seasonNumber")),
        episode=whole(episode.get("episodeNumber")),
        title=text(KIND, "episode.title", episode.get("title")),
    )


def _ref_text(ref: EpisodeRef) -> str:
    number_text = ""
    if ref.season is not None and ref.episode is not None:
        number_text = f" S{ref.season:02d}E{ref.episode:02d}"
    title = f" {ref.title}" if ref.title else ""
    return f"{ref.series or '(unknown series)'}{number_text}{title}"


# --- sonarr_status --------------------------------------------------------------------------------


async def status(context: ToolContext, arguments: InstanceInput) -> Status:
    return await read_status(context, KIND, arguments)


# --- sonarr_queue ---------------------------------------------------------------------------------


class QueueItem(ToolItem):
    release: str | None
    unknown: bool
    item: EpisodeRef
    status: str | None
    tracked_status: str | None
    tracked_state: str | None
    protocol: str | None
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
                f" ({self.known_total} known to Sonarr, {self.unknown_total} not recognized by it)"
            )
        lines = [head]
        for q in self.items:
            state = q.tracked_state or q.status or "?"
            what = f"not recognized by Sonarr: {q.release}" if q.unknown else _ref_text(q.item)
            lines.append(f"{state}: {what}")
        return "\n".join(lines)


def _unknown(item: Mapping[str, Any]) -> bool:
    """A download the app tracks but has matched to nothing in its library: no series id, and
    no series (``QueueResourceMapper``: ``seriesId`` is the matched series's id, or null)."""
    return item.get("seriesId") is None and not isinstance(item.get("series"), dict)


async def _unknown_total(
    context: ToolContext, instance: str, total: int, shown: list[dict[str, Any]]
) -> int:
    """How many of the ``total`` queued downloads the app does not recognize. A page that holds
    the whole queue is counted as it is. Else the queue is asked once more, for one record and
    without those downloads, and its total is the number of the others."""
    if total <= len(shown):
        return sum(1 for item in shown if _unknown(item))
    asked: dict[str, str | int] = {"pageSize": 1, "includeUnknownSeriesItems": "false"}
    _, recognized = records(await read(context, instance, "queue", query=asked), KIND, instance)
    return max(total - min(recognized, total), 0)


async def queue(context: ToolContext, arguments: PagedInput) -> Queue:
    instance = choose_instance(context, KIND, arguments.instance)
    query: dict[str, str | int] = {"pageSize": arguments.limit, "includeUnknownSeriesItems": "true"}
    items, total = records(await read(context, instance, "queue", query=query), KIND, instance)
    declare(ValueKind.TRACKER_NAME, (item.get("indexer") for item in items))
    projected = [
        QueueItem(
            release=text(KIND, "queue.title", item.get("title")),
            unknown=_unknown(item),
            item=_episode(item),
            status=word(item.get("status")),
            tracked_status=word(item.get("trackedDownloadStatus")),
            tracked_state=word(item.get("trackedDownloadState")),
            protocol=word(item.get("protocol")),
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


# --- sonarr_history -------------------------------------------------------------------------------


class HistoryEvent(StrEnum):
    """Sonarr's ``EpisodeHistoryEventType`` (src/NzbDrone.Core/History/EpisodeHistory.cs)."""

    GRABBED = "grabbed"
    SERIES_FOLDER_IMPORTED = "seriesFolderImported"
    DOWNLOAD_FOLDER_IMPORTED = "downloadFolderImported"
    DOWNLOAD_FAILED = "downloadFailed"
    EPISODE_FILE_DELETED = "episodeFileDeleted"
    EPISODE_FILE_RENAMED = "episodeFileRenamed"
    DOWNLOAD_IGNORED = "downloadIgnored"


_EVENT_IDS: Final = {event: n for n, event in enumerate(HistoryEvent, start=1)}


class HistoryInput(SinceInput):
    event: HistoryEvent | None = Field(default=None, description="Only events of this type")
    series_id: SeriesId | None = Field(
        default=None, description="Only events of this series, by Sonarr's series id"
    )


class HistoryItem(ToolItem):
    date: str | None
    event: str | None
    release: str | None
    item: EpisodeRef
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
        lines.extend(f"{h.date} {h.event}: {_ref_text(h.item)}" for h in self.items)
        return "\n".join(lines)


def _slim_event(record: Mapping[str, Any]) -> dict[str, Any]:
    """What the projection reads of a history record, so a long list kept in memory stays small."""
    series = record.get("series")
    episode = record.get("episode")
    return {
        "id": record.get("id"),
        "date": record.get("date"),
        "eventType": record.get("eventType"),
        "sourceTitle": record.get("sourceTitle"),
        "quality": record.get("quality"),
        "series": {"title": series.get("title")} if isinstance(series, dict) else None,
        "episode": {key: episode.get(key) for key in ("seasonNumber", "episodeNumber", "title")}
        if isinstance(episode, dict)
        else None,
    }


async def _events_since(
    context: ToolContext, instance: str, arguments: HistoryInput, event: dict[str, int]
) -> tuple[list[dict[str, Any]], int]:
    """History from the app's lists that answer whole (``/history/since``, ``/history/series``),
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

    if arguments.series_id is not None:
        # The series' own list has no date to start at: the start is applied above.
        await stream_list(
            context, instance, "history_series", take, {"seriesId": arguments.series_id, **event}
        )
    else:
        await stream_list(
            context, instance, "history_since", take, {"date": arguments.since, **event}
        )
    return newest.window(), newest.count


async def history(context: ToolContext, arguments: HistoryInput) -> History:
    instance = choose_instance(context, KIND, arguments.instance)
    event: dict[str, int] = {}
    if arguments.event is not None:
        event["eventType"] = _EVENT_IDS[arguments.event]
    if arguments.since is None and arguments.series_id is None:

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
            item=_episode(item),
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


# --- sonarr_missing -------------------------------------------------------------------------------


class MissingInput(OffsetInput):
    series_id: SeriesId | None = Field(
        default=None, description="Only episodes of this series, by Sonarr's series id"
    )
    title: (
        Annotated[
            str,
            Field(
                min_length=1,
                max_length=MAX_STRING_LENGTH,
                description="Only episodes of series whose title holds this text",
                json_schema_extra={FREE_TEXT: True},
            ),
        ]
        | None
    ) = None


class MissingItem(ToolItem):
    item: EpisodeRef
    air_date: str | None
    last_search: str | None


class Missing(Paged):
    items_field = "items"

    items: list[MissingItem]
    offset: int = Field(default=0, exclude_if=lambda value: value == 0)

    def text(self) -> str:
        lines = [
            f"{KIND} {self.instance}: {self.returned} of {self.total} missing episodes"
            f"{shown_range(self.returned, self.offset)}"
        ]
        lines.extend(f"{m.air_date}: {_ref_text(m.item)}" for m in self.items)
        return "\n".join(lines)


async def missing(context: ToolContext, arguments: MissingInput) -> Missing:
    instance = choose_instance(context, KIND, arguments.instance)

    async def fetch(page: int, size: int) -> tuple[list[dict[str, Any]], int]:
        query: dict[str, int] = {"page": page, "pageSize": size}
        return records(await read(context, instance, "missing", query=query), KIND, instance)

    if arguments.series_id is None and arguments.title is None:
        items, total = await read_window(fetch, arguments.offset, arguments.limit)
    else:
        wanted = fold(arguments.title or "x")
        if not wanted.strip():
            raise ToolError(
                "title: give at least one letter, digit or other mark that is not a space"
            )

        def keep(record: dict[str, Any]) -> bool:
            if arguments.series_id is not None and record.get("seriesId") != arguments.series_id:
                return False
            series = record.get("series")
            return arguments.title is None or (
                isinstance(series, dict) and _matches(series, wanted)
            )

        items, total = await filtered_window(fetch, keep, arguments.offset, arguments.limit)
    projected = [
        MissingItem(
            item=_episode(item),
            air_date=when(item.get("airDateUtc")),
            last_search=when(item.get("lastSearchTime")),
        )
        for item in items[: arguments.limit]
    ]
    return Missing(
        instance=instance,
        total=total,
        returned=len(projected),
        truncated=arguments.offset + len(projected) < total,
        offset=arguments.offset,
        items=projected,
    )


# --- sonarr_calendar ------------------------------------------------------------------------------


class CalendarInput(PagedInput):
    days_back: Annotated[int, Field(ge=0, le=60, description="Days before today to include")] = 0
    days_ahead: Annotated[int, Field(ge=0, le=60, description="Days after today to include")] = 7


class CalendarItem(ToolItem):
    item: EpisodeRef
    air_date: str | None
    has_file: bool | None
    monitored: bool | None


class Calendar(Paged):
    items_field = "items"

    start: str
    end: str
    items: list[CalendarItem]

    def text(self) -> str:
        lines = [f"{KIND} {self.instance}: {self.returned} of {self.total} episodes airing"]
        for c in self.items:
            have = " (have it)" if c.has_file else ""
            lines.append(f"{c.air_date}: {_ref_text(c.item)}{have}")
        return "\n".join(lines)


async def calendar(context: ToolContext, arguments: CalendarInput) -> Calendar:
    instance = choose_instance(context, KIND, arguments.instance)
    today = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    start = (today - timedelta(days=arguments.days_back)).strftime("%Y-%m-%dT%H:%M:%SZ")
    end = (today + timedelta(days=arguments.days_ahead + 1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    data = await read(context, instance, "calendar", query={"start": start, "end": end})
    items = [item for item in as_list(data, KIND, instance) if isinstance(item, dict)]
    projected = [
        CalendarItem(
            item=_episode(item),
            air_date=when(item.get("airDateUtc")),
            has_file=flag(item.get("hasFile")),
            monitored=flag(item.get("monitored")),
        )
        for item in items[: arguments.limit]
    ]
    return Calendar(
        instance=instance,
        start=start,
        end=end,
        total=len(items),
        returned=len(projected),
        truncated=len(items) > len(projected),
        items=projected,
    )


# --- sonarr_item ----------------------------------------------------------------------------------


class ItemInput(InstanceInput):
    id: Annotated[int, Field(ge=1, le=2_147_483_647, description="Sonarr's series id")] | None = (
        None
    )
    title: (
        Annotated[
            str,
            Field(
                min_length=1,
                max_length=MAX_STRING_LENGTH,
                description="Part of a series title, matched in Sonarr's own library only",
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


class Series(ToolItem):
    id: int | None
    title: str | None
    year: int | None
    status: str | None
    monitored: bool | None
    network: str | None
    tvdb_id: int | None
    imdb_id: str | None
    seasons: int | None
    episodes: int | None
    episodes_with_files: int | None
    size_on_disk_bytes: float | None
    added: str | None
    next_airing: str | None
    previous_airing: str | None


class Items(ToolOutput):
    items_field = "items"

    instance: str
    total: int
    returned: int
    truncated: bool
    items: list[Series]

    def text(self) -> str:
        lines = [f"{KIND} {self.instance}: {self.returned} of {self.total} series"]
        for s in self.items:
            have = f", {s.episodes_with_files}/{s.episodes} episodes" if s.episodes else ""
            lines.append(f"{s.id}: {s.title} ({s.year}), {s.status}{have}")
        return "\n".join(lines)


def _series(item: Mapping[str, Any]) -> Series:
    nested = item.get("statistics")
    stats: Mapping[str, Any] = nested if isinstance(nested, dict) else {}
    return Series(
        id=whole(item.get("id")),
        title=text(KIND, "series.title", item.get("title")),
        year=whole(item.get("year")),
        status=word(item.get("status")),
        monitored=flag(item.get("monitored")),
        network=text(KIND, "series.network", item.get("network")),
        tvdb_id=whole(item.get("tvdbId")),
        imdb_id=word(item.get("imdbId"), identifier=True),
        seasons=whole(stats.get("seasonCount")),
        episodes=whole(stats.get("episodeCount")),
        episodes_with_files=whole(stats.get("episodeFileCount")),
        size_on_disk_bytes=number(stats.get("sizeOnDisk")),
        added=when(item.get("added")),
        next_airing=when(item.get("nextAiring")),
        previous_airing=when(item.get("previousAiring")),
    )


def _matches(item: Mapping[str, Any], wanted: str) -> bool:
    titles = [item.get("title"), item.get("sortTitle")]
    alternates = item.get("alternateTitles")
    if isinstance(alternates, list):
        titles.extend(a.get("title") for a in alternates if isinstance(a, dict))
    return any(isinstance(t, str) and wanted in fold(t) for t in titles)


async def item(context: ToolContext, arguments: ItemInput) -> Items:
    instance = choose_instance(context, KIND, arguments.instance)
    if arguments.id is not None:
        one = await read(context, instance, "series", path={"id": arguments.id})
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
    projected = [_series(s) for s in found]
    return Items(
        instance=instance,
        total=matched,
        returned=len(projected),
        truncated=matched > len(projected),
        items=projected,
    )


# --- sonarr_storage --------------------------------------------------------------------------


async def storage(context: ToolContext, arguments: InstanceInput) -> Storage:
    return await read_storage(context, KIND, arguments)


TOOLS: Final = (
    ToolSpec(
        name="sonarr_status",
        title="Sonarr status",
        description=(
            "Sonarr's version and its own health warnings, such as an update, a failing indexer "
            "or a missing folder."
        ),
        service=KIND,
        input_model=InstanceInput,
        output_model=Status,
        run=status,
        requests=("status", "health"),
    ),
    ToolSpec(
        name="sonarr_storage",
        title="Sonarr storage",
        description=(
            "How full is the disk, is there room, why is storage red? Percent used, used, free and "
            "size of each disk Sonarr sees, the fullest first, and the state of its root folders. "
            "The figures are what Sonarr sees for the disk its series folders are on, also over a "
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
        name="sonarr_queue",
        title="Sonarr queue",
        description=(
            "Downloads Sonarr is tracking: release, episode, state, progress and errors, as "
            "Sonarr last saw them. Downloads it does not recognize (added to the client by hand, "
            "or a release it could not match to a series) are listed too, with `unknown` true "
            "and Sonarr's messages; `known_total` and `unknown_total` say how many are which."
        ),
        service=KIND,
        input_model=PagedInput,
        output_model=Queue,
        run=queue,
        requests=("queue",),
    ),
    ToolSpec(
        name="sonarr_history",
        title="Sonarr history",
        description=(
            "Sonarr's history, newest first: grabs, imports, failures, deletions. `since` (an ISO "
            "date or time) and `series_id` narrow it, and `offset` reads the next page."
        ),
        service=KIND,
        input_model=HistoryInput,
        output_model=History,
        run=history,
        requests=("history", "history_since", "history_series"),
    ),
    ToolSpec(
        name="sonarr_missing",
        title="Sonarr missing episodes",
        description=(
            "Monitored episodes that have aired without a file, newest first. `offset` reads the "
            "next page; `series_id` or `title` (part of a series title) keeps one series' episodes."
        ),
        service=KIND,
        input_model=MissingInput,
        output_model=Missing,
        run=missing,
        requests=("missing",),
    ),
    ToolSpec(
        name="sonarr_calendar",
        title="Sonarr calendar",
        description="Monitored episodes airing in a window around today.",
        service=KIND,
        input_model=CalendarInput,
        output_model=Calendar,
        run=calendar,
        requests=("calendar",),
    ),
    ToolSpec(
        name="sonarr_item",
        title="Sonarr series",
        description=(
            "One series by Sonarr's id, or series whose title holds the given text, matched in "
            "Sonarr's own library (never a TVDB search). A title search reads the whole "
            "library, so on a very large one (over 128 MiB of JSON) use the id instead."
        ),
        service=KIND,
        input_model=ItemInput,
        output_model=Items,
        run=item,
        requests=("library", "series"),
    ),
)

SONARR: Final = ServiceKind(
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

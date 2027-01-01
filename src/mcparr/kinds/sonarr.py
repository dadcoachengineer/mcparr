"""Sonarr (PRD sections 4 and 5): status, queue, history, missing, calendar and one series.

Every request reads Sonarr's own stored state, through its v3 API with an ``X-Api-Key`` header.
Confirmed in Sonarr's source (``src/Sonarr.Api.V3``, branch ``develop``, read 2026-12-16):

- ``GET /api/v3/system/status`` and ``GET /api/v3/health``: build information, and the results
  of Sonarr's last health checks (``Results()``, not a new check);
- ``GET /api/v3/queue``: the tracked downloads Sonarr already holds in memory (and, with
  ``includeUnknownSeriesItems=true``, those it has matched to no series: a filter on that list);
- ``GET /api/v3/history``, ``GET /api/v3/wanted/missing``, ``GET /api/v3/calendar``,
  ``GET /api/v3/series`` and ``GET /api/v3/series/{id}``: database reads;
- ``GET /api/v3/episode`` with ``seriesId``, ``seasonNumber`` and ``includeEpisodeFile=true``
  (``Sonarr.Api.V3/Episodes/EpisodeController.cs``, ``GetEpisodes``, read 2026-12-24): the stored
  episodes of one season (``IEpisodeService.GetEpisodesBySeason``, a query on the Episodes table),
  each with its stored file (``EpisodeFileResource``, a mapping of the EpisodeFiles row, its
  quality and its custom formats scored from rules Sonarr already holds). It asks no indexer and
  no metadata provider: ``EpisodeControllerWithSignalR.MapToResource`` only joins stored rows. Its
  other routes (``PUT`` to change monitoring) are not on the list. ``/api/v3/episodefile`` reads
  stored rows as well (``EpisodeFileController.GetEpisodeFiles``), but is not used: the episode
  answer already holds each file, and ``episodefile`` by series would read every season.

What ``sonarr_series`` filters by, confirmed at tag ``v4.0.20.3014`` (GPL-3.0, read for facts
only; ``docs/services.md`` links the files): a series' ``status`` is one of four values
(``SeriesStatusType``), and its ``statistics`` are sums over all its seasons, specials included
(``SeriesStatisticsRepository``): ``totalEpisodeCount`` all episodes, ``episodeFileCount`` those
with a file, ``episodeCount`` those with a file or that are monitored and have aired. The list
(``SeriesController.AllSeries``) sends no ``statistics`` for a series with no episodes, while the
read of one series sends zeros.

``/api/v3/series/{id:int}`` takes a whole number only, so ``/api/v3/series/lookup`` (a TVDB search)
can never match it. No ``release``, ``indexer`` or ``lookup`` route is on the list, and of
``command`` only the read of one by its id.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Annotated, Any, Final, Literal, Self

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
    MAX_OFFSET,
    PLAYS_ELSEWHERE,
    REASON_DESCRIPTION,
    Offset,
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
from mcparr.outbound.client import ServiceError
from mcparr.outbound.rules import RequestList, RequestRule
from mcparr.tools import fit
from mcparr.tools.registry import (
    FREE_TEXT,
    MAX_STRING_LENGTH,
    BadArguments,
    ToolContext,
    ToolError,
    ToolInput,
    ToolItem,
    ToolOutput,
    ToolSpec,
    UnexpectedAnswer,
)

KIND: Final = "sonarr"
MAX_ITEMS: Final = 10
QUEUE_ROWS: Final = 500

SeriesId = Annotated[int, Field(ge=1, le=2_147_483_647)]
EpisodeId = Annotated[int, Field(ge=1, le=2_147_483_647)]

MAX_SEASON: Final = 10_000
EPISODE_LIMIT: Final = 100
DEFAULT_EPISODES: Final = 50
# What one page of episodes may take of the result (the rest is left out, and said to be).
EPISODE_BUDGET: Final = fit.LINES_BUDGET
# The episodes of one season that are read and sorted; a season has no more in practice.
MAX_SEASON_EPISODES: Final = 20_000


SCHEMA: Final = schema(KIND)

_PAGE = {"page": "1"}
_WITH_SERIES = {"includeSeries": "true", "includeEpisode": "true"}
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
            fixed_query={**_PAGE, "includeSeries": "true", "includeEpisode": "true"},
            free_query=frozenset({"pageSize", "includeUnknownSeriesItems", "seriesIds"}),
        ),
        RequestRule("queue_status", "GET", "/api/v3/queue/status"),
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
            free_query=frozenset({"page", "pageSize", "eventType", "seriesIds"}),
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
        # Read by the actions that change tags or a quality profile alone.
        RequestRule("tags", "GET", "/api/v3/tag"),
        RequestRule("quality_profiles", "GET", "/api/v3/qualityprofile"),
        RequestRule("library", "GET", "/api/v3/series"),
        RequestRule("series", "GET", "/api/v3/series/{id:int}"),
        RequestRule(
            "episodes",
            "GET",
            "/api/v3/episode",
            fixed_query={"includeEpisodeFile": "true"},
            free_query=frozenset({"seriesId", "seasonNumber"}),
        ),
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


class QueueInput(OffsetInput):
    narrows = ("series_id", "episode_id", "season")
    series_id: SeriesId | None = Field(
        default=None, description="Only downloads of this series, by Sonarr's series id"
    )
    episode_id: EpisodeId | None = Field(
        default=None, description="Only downloads of this episode, by Sonarr's episode id"
    )
    season: Annotated[int, Field(ge=0, le=MAX_SEASON)] | None = Field(
        default=None,
        description="Only downloads of this season number (0 is specials); needs series_id",
    )

    @model_validator(mode="after")
    def _season_of_a_series(self) -> Self:
        if self.season is not None and self.series_id is None:
            raise ValueError("season: give series_id too, as a season number is of one series")
        return self


class QueueItem(ToolItem):
    release: str | None
    unknown: bool
    series_id: int | None
    episode_id: int | None
    download: str | None = Field(description=download_code.DESCRIPTION)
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
        description="With a series, episode or season given: the downloads Sonarr cannot match "
        "to a title, which such a list never holds (`known_total` and `unknown_total` are null)",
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
                f" ({self.known_total} known to Sonarr, {self.unknown_total} not recognized by it)"
            )
        lines = [head]
        if self.note:
            lines.append(self.note)
        if self.unmatched is not None:
            lines.append(self.unmatched.note)
        for q in self.items:
            state = q.tracked_state or q.status or "?"
            what = (
                f"not recognized by Sonarr: {q.release or '(no title)'}"
                if q.unknown
                else _ref_text(q.item)
            )
            lines.append(f"{state}: {what}")
        return "\n".join(lines)


def _unknown(item: Mapping[str, Any]) -> bool:
    """A download the app tracks but has matched to nothing in its library: no series id, and
    no series (``QueueResourceMapper``: ``seriesId`` is the matched series's id, or null)."""
    return item.get("seriesId") is None and not isinstance(item.get("series"), dict)


def _wanted(arguments: QueueInput) -> Callable[[Mapping[str, Any]], bool] | None:
    """The rows one series, episode or season keeps; None when the queue is not narrowed."""
    series, episode, season = arguments.series_id, arguments.episode_id, arguments.season
    if series is None and episode is None:
        return None

    def keep(row: Mapping[str, Any]) -> bool:
        return (
            (series is None or whole(row.get("seriesId")) == series)
            and (episode is None or whole(row.get("episodeId")) == episode)
            and (season is None or _season_of(row) == season)
        )

    return keep


def _season_of(row: Mapping[str, Any]) -> int | None:
    nested = row.get("episode")
    own = whole(row.get("seasonNumber"))
    if own is not None or not isinstance(nested, dict):
        return own
    return whole(nested.get("seasonNumber"))


async def queue(context: ToolContext, arguments: QueueInput) -> Queue:
    instance = choose_instance(context, KIND, arguments.instance)
    # One request for up to QUEUE_ROWS rows, so that every count below is of the rows read.
    query: dict[str, str | int] = {"pageSize": QUEUE_ROWS, "includeUnknownSeriesItems": "true"}
    if arguments.series_id is not None:
        # Sonarr filters its queue by series from 4.0.0.741 (`seriesIds` is not in the queue of
        # 3.0.10.1567, read at the tags). An older one ignores the parameter, so the rows are
        # checked below as well.
        query["seriesIds"] = arguments.series_id
    items, total = await queue_rows(context, instance, KIND, query)
    read_count, read_total = len(items), total
    keep = _wanted(arguments)
    items, total, partial = narrow_queue(
        items,
        total,
        keep,
        app_filters=arguments.episode_id is None and arguments.season is None,
    )
    projected = [
        QueueItem(
            release=text(
                KIND, "queue.title", download_code.hide(item.get("title"), item.get("downloadId"))
            ),
            unknown=_unknown(item),
            series_id=whole(item.get("seriesId")),
            episode_id=whole(item.get("episodeId")),
            download=download_code.code(item.get("downloadId")),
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
            "Sonarr",
            partial=partial,
            read=read_count,
            total=read_total,
            native="series_id",
            given=arguments.series_id is not None,
            rows=QUEUE_ROWS,
        ),
        unmatched=await unmatched(context, instance, "Sonarr", "title") if keep else None,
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
    series_id: int | None
    episode_id: int | None
    download: str | None = Field(description=download_code.DESCRIPTION)
    item: EpisodeRef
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


async def history(context: ToolContext, arguments: HistoryInput) -> History:
    instance = choose_instance(context, KIND, arguments.instance)
    extra: dict[str, int] = {}
    if arguments.event is not None:
        extra["eventType"] = _EVENT_IDS[arguments.event]
    if arguments.series_id is not None:
        extra["seriesIds"] = arguments.series_id

    unproven: list[bool] = []

    async def fetch(page: int, size: int) -> tuple[list[dict[str, Any]], int]:
        query: dict[str, int] = {"page": page, "pageSize": size, **extra}
        answer = await read(context, instance, "history", query=query)
        return records_sorted(
            answer, KIND, instance, key="date", direction="descending", unproven=unproven
        )

    wanted = arguments.series_id
    items, total = await history_window(
        fetch,
        arguments.offset,
        arguments.limit,
        since=moment(arguments.since),
        holds=None if wanted is None else lambda row: row.get("seriesId") == wanted,
        cannot_filter="Sonarr 4.0 and later can filter its history by series; this one answered "
        "for other seriess too",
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
            series_id=whole(item.get("seriesId")),
            episode_id=whole(item.get("episodeId")),
            download=download_code.code(item.get("downloadId")),
            item=_episode(item),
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
    counts_offset_rows = True
    items_field = "items"

    items: list[MissingItem]
    offset: int = Field(default=0, exclude_if=lambda value: value == 0)

    def text(self) -> str:
        lines = [
            f"{KIND} {self.instance}: {self.returned} of {self.total} missing episodes"
            f"{shown_range(self.returned, self.offset)}"
            f"{' (none match, or nothing is missing)' if self.total == 0 else ''}"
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
            raise BadArguments(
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
    narrows = ("days_back", "days_ahead")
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
    items = read_rows(data, KIND, instance, "id", "title")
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
    narrows = ("id", "title")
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

    episodes: bool = Field(
        default=False,
        description="Also list the episodes of one season of the series, with each episode's "
        "file name, size and quality. Needs one series: give id, or a title that matches one",
    )
    season: Annotated[int, Field(ge=0, le=MAX_SEASON)] | None = Field(
        default=None,
        description="With episodes: the season number (0 is specials). The newest season if "
        "left out",
    )
    offset: Offset = 0
    limit: Annotated[int, Field(ge=1, le=EPISODE_LIMIT)] = DEFAULT_EPISODES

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
    tmdb_id: int | None
    imdb_id: str | None
    seasons: int | None
    episodes: int | None
    episodes_with_files: int | None
    size_on_disk_bytes: float | None
    added: str | None
    next_airing: str | None
    previous_airing: str | None


class SeasonEpisode(ToolItem):
    id: int | None
    season: int | None
    number: int | None
    title: str | None
    air_date: str | None
    monitored: bool | None
    has_file: bool | None
    file_name: str | None = Field(
        description="The episode's file name, never its folders: the name tdarr_file takes to "
        "find the file in Tdarr. Null when Sonarr holds no file for the episode"
    )
    file_size_bytes: float | None
    file_quality: str | None
    tvdb_id: int | None
    download: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="For an episode with no file that Sonarr has queued: "
        + download_code.DESCRIPTION
        + " Pass its series_id and episode_id to sonarr_queue for the whole row",
    )
    queue_state: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="The state of the episode's queued download (Sonarr's trackedDownloadState)",
    )
    queue_status: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="The health of the episode's queued download (Sonarr's trackedDownloadStatus)",
    )
    queue_error: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="The error Sonarr gives for the episode's queued download",
    )
    queue_rows: int | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="How many downloads are queued for the episode, when more than one; the one "
        "shown is the one with an error or a warning, else the first",
    )


class SeasonEpisodes(ToolItem):
    season: int
    total: int = Field(description="Episodes Sonarr holds for the season")
    offset: int
    returned: int
    truncated: bool
    next_offset: int | None = Field(description="The offset of the next page, null at the end")
    items: list[SeasonEpisode]
    queue_note: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Why the queue fields of the episodes may be empty or incomplete, when the "
        "queue could not be read or holds more rows than were read, or that episodes not shown "
        "have a queued download with a problem",
    )
    problems_not_shown: list[int] = Field(
        default_factory=list,
        exclude_if=lambda value: not value,
        description="Episode ids (at most 20) of episodes not shown, to keep the answer short, "
        "that have a queued download with an error or a warning: ask with `offset` for them",
    )


class Items(ToolOutput):
    items_field = "items"

    instance: str
    total: int
    returned: int
    truncated: bool
    items: list[Series]
    season_episodes: SeasonEpisodes | None = Field(
        description="With episodes: one page of the season's episodes, in episode order. Null "
        "when episodes were not asked for, or no single series matched"
    )
    note: str | None

    def text(self) -> str:
        head = f"{self.returned} of {self.total} series"
        if self.total == 0:  # only a title matches nothing: an id that is not there is an error
            head = "no series matches the title"
        lines = [f"{KIND} {self.instance}: {head}"]
        for s in self.items:
            have = ""
            if s.episodes is not None and s.episodes_with_files is not None:
                have = f", {s.episodes_with_files}/{s.episodes} episodes"
            state = _series_state(s.status, s.monitored)
            lines.append(f"{s.id}: {s.title} ({s.year}){state}{have}")
        if self.note:
            lines.append(self.note)
        page = self.season_episodes
        if page is not None:
            lines.append(
                f"season {page.season}: {page.returned} of {page.total} episodes"
                + shown_range(page.returned, page.offset)
            )
            for e in page.items:
                lines.append(_season_episode_line(e))
        return "\n".join(lines)


def _series_state(status: str | None, monitored: bool | None) -> str:
    """A series line's status and, only where Sonarr says so, that it is not monitored."""
    said = f", {status}" if status else ""
    return said + (", not monitored" if monitored is False else "")


def _season_episode_line(e: SeasonEpisode) -> str:
    number_text = (
        f"S{e.season:02d}E{e.number:02d}" if e.season is not None and e.number is not None else "?"
    )
    have = f" {e.file_name}" if e.file_name else " (no file)"
    return f"{e.id}: {number_text} {e.title or ''}{have}"


# What Sonarr's read of one series answers for a series with no episodes.
_NO_EPISODES: Final = {
    "episodeCount": 0,
    "episodeFileCount": 0,
    "totalEpisodeCount": 0,
    "sizeOnDisk": 0,
}


def _listed(entry: dict[str, Any]) -> dict[str, Any]:
    """An entry of the series list, with its zeros where it has no episodes: the list leaves
    ``statistics`` out for such a series (see above). Not for the read of one series."""
    if "statistics" in entry:
        return entry
    return {**entry, "statistics": _NO_EPISODES}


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
        tmdb_id=whole(item.get("tmdbId")),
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
        found = [_listed(entry) for entry in found]
    page: SeasonEpisodes | None = None
    note: str | None = None
    if arguments.episodes:
        # Before any text is made: the queue it reads declares the indexer names of its rows.
        if matched == 1 and len(found) == 1:
            page = await _season_page(context, instance, found[0], arguments)
        elif matched > 1:
            note = (
                f"{matched} series match: give the id of one of them, with episodes, to list "
                "its episodes"
            )
    projected = [_series(s) for s in found]
    return Items(
        instance=instance,
        total=matched,
        returned=len(projected),
        truncated=matched > len(projected),
        items=projected,
        season_episodes=page,
        note=note,
    )


def _newest_season(series: Mapping[str, Any]) -> int:
    seasons = series.get("seasons")
    numbers = (
        [
            n
            for entry in seasons
            if isinstance(entry, dict) and (n := whole(entry.get("seasonNumber"))) is not None
        ]
        if isinstance(seasons, list)
        else []
    )
    if not numbers:
        raise BadArguments("season: Sonarr lists no seasons for this series, so give the season")
    return max(numbers)


def _stored_episode(record: Mapping[str, Any]) -> dict[str, Any]:
    """The fields of an episode record that are kept to sort and page it: the rest is dropped as
    each one is read, so a season of many episodes costs the memory of its names."""
    nested = record.get("episodeFile")
    stored: Mapping[str, Any] = nested if isinstance(nested, dict) else {}
    kept = {key: record.get(key) for key in _EPISODE_KEYS}
    kept["episodeFile"] = {
        key: stored.get(key) for key in ("relativePath", "path", "size", "quality")
    }
    return kept


_EPISODE_KEYS: Final = (
    "id",
    "seriesId",
    "seasonNumber",
    "episodeNumber",
    "title",
    "airDateUtc",
    "monitored",
    "hasFile",
    "tvdbId",
)


def _season_episode(record: Mapping[str, Any]) -> SeasonEpisode:
    stored = record["episodeFile"]
    named = file_name(KIND, stored.get("relativePath"))
    if named is None:
        named = file_name(KIND, stored.get("path"))
    return SeasonEpisode(
        id=whole(record.get("id")),
        season=whole(record.get("seasonNumber")),
        number=whole(record.get("episodeNumber")),
        title=text(KIND, "episode.title", record.get("title")),
        air_date=when(record.get("airDateUtc")),
        monitored=flag(record.get("monitored")),
        has_file=flag(record.get("hasFile")),
        file_name=named,
        file_size_bytes=number(stored.get("size")),
        file_quality=quality(stored.get("quality")),
        tvdb_id=whole(record.get("tvdbId")),
    )


def _trouble(row: Mapping[str, Any]) -> int:
    """How much a queue row needs a look: an error first, then a warning, then the rest."""
    tracked = row.get("trackedDownloadStatus")
    broken = row.get("status") == "failed" or row.get("trackedDownloadState") == (
        "downloadClientUnavailable"
    )
    if tracked == "error" or broken or row.get("errorMessage"):
        return 0
    return 1 if tracked == "warning" else 2


QUEUE_UNREAD: Final = "the queue could not be read, so the queue fields of these episodes are empty"
QUEUE_PARTIAL: Final = (
    "the queue holds more than {rows} rows, so some downloads of this series may be missing here"
)


async def _read_queue(
    context: ToolContext, instance: str, series_id: int, window: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]] | None, int, str | None]:
    """The queue rows of this series, read before any text of the answer is made so that the
    indexer names in them are declared first: one more read, and none when every episode of the
    page has a file. If the read fails the answer goes on without it, with a note: the list never
    depended on it."""
    if not any(flag(r.get("hasFile")) is False and whole(r.get("id")) is not None for r in window):
        return None, 0, None
    query: dict[str, str | int] = {"pageSize": QUEUE_ROWS, "seriesIds": series_id}
    try:
        rows, total = await queue_rows(context, instance, KIND, query)
    except (ServiceError, ToolError):
        return None, 0, QUEUE_UNREAD
    return rows, total, None


def _problems_not_shown(
    rows: list[dict[str, Any]] | None, series_id: int, hidden: list[dict[str, Any]]
) -> list[int]:
    """The ids (at most 20) of the episodes cut from a page whose queued download has a problem:
    an episode that needs a look is never the one that is dropped without a word."""
    if rows is None or not hidden:
        return []
    cut = {whole(r.get("id")) for r in hidden}
    found = {
        episode
        for row in rows
        if whole(row.get("seriesId")) == series_id
        and (episode := whole(row.get("episodeId"))) is not None
        and episode in cut
        and _trouble(row) < 2
    }
    return sorted(found)[:20]


def _queued(
    series_id: int, shown: list[SeasonEpisode], rows: list[dict[str, Any]], total: int
) -> tuple[list[SeasonEpisode], str | None]:
    """The shown episodes that have no file, with the state and download code of their queued
    download. It saves a person two calls (the whole queue, then the client's list)."""
    wanted = {e.id for e in shown if e.has_file is False and e.id is not None}
    queued: dict[int, list[Mapping[str, Any]]] = {}
    for row in rows:
        episode = whole(row.get("episodeId"))
        if episode is not None and episode in wanted and whole(row.get("seriesId")) == series_id:
            queued.setdefault(episode, []).append(row)
    out: list[SeasonEpisode] = []
    for entry in shown:
        found: list[Mapping[str, Any]] = queued.get(entry.id, []) if entry.id is not None else []
        if not found:
            out.append(entry)
            continue
        # The row that has a problem comes first; of equal rows, the first the app listed.
        worst = min(found, key=_trouble)
        out.append(
            entry.model_copy(
                update={
                    "download": download_code.code(worst.get("downloadId")),
                    "queue_state": word(worst.get("trackedDownloadState")),
                    "queue_status": word(worst.get("trackedDownloadStatus")),
                    "queue_error": message(KIND, "queue.error", worst.get("errorMessage")),
                    "queue_rows": len(found) if len(found) > 1 else None,
                }
            )
        )
    return out, QUEUE_PARTIAL.format(rows=QUEUE_ROWS) if total > len(rows) else None


async def _season_page(
    context: ToolContext, instance: str, series: Mapping[str, Any], arguments: ItemInput
) -> SeasonEpisodes:
    """One page of one season's episodes, in episode order, from one request (``episodes``)."""
    series_id = whole(series.get("id"))
    if series_id is None:
        raise UnexpectedAnswer(f"{KIND} instance {instance!r}: the series has no id")
    season = arguments.season if arguments.season is not None else _newest_season(series)
    kept: list[dict[str, Any]] = []
    seen = 0

    def take(entry: Any) -> None:
        nonlocal seen
        if not isinstance(entry, dict) or whole(entry.get("seasonNumber")) != season:
            return
        if whole(entry.get("seriesId")) not in (None, series_id):
            return
        seen += 1
        if len(kept) < MAX_SEASON_EPISODES:
            kept.append(_stored_episode(entry))

    client = context.client(instance)
    try:
        await client.send_each(
            "episodes", take, query={"seriesId": series_id, "seasonNumber": season}, rows=("id",)
        )
    finally:
        await client.aclose()
    kept.sort(
        key=lambda r: (
            whole(r.get("episodeNumber")) is None,
            whole(r.get("episodeNumber")) or 0,
            whole(r.get("id")) or 0,
        )
    )
    window = kept[arguments.offset : arguments.offset + arguments.limit]
    queue_read, queue_total, queue_unread = await _read_queue(context, instance, series_id, window)
    shown: list[SeasonEpisode] = []
    budget = EPISODE_BUDGET
    for record in window:
        row = _season_episode(record)
        cost = len(json.dumps(row.model_dump(mode="json"))) + 2
        if cost > budget:
            break
        budget -= cost
        shown.append(row)
    shown, queue_note = (
        _queued(series_id, shown, queue_read, queue_total)
        if queue_read is not None
        else (shown, queue_unread)
    )
    end = arguments.offset + len(shown)
    problems = _problems_not_shown(queue_read, series_id, window[len(shown) :])
    if problems:
        said = (
            f"{len(problems)} episodes not shown to keep the answer short have a queued download "
            f"with an error or a warning (episode ids {', '.join(map(str, problems))}); "
            f"ask with offset={end} to read on"
        )
        queue_note = f"{queue_note}. {said}" if queue_note else said
    return SeasonEpisodes(
        season=season,
        total=seen,
        offset=arguments.offset,
        returned=len(shown),
        truncated=end < seen,
        next_offset=end if end < len(kept) and end <= MAX_OFFSET else None,
        items=shown,
        queue_note=queue_note,
        problems_not_shown=problems,
    )


# --- sonarr_series --------------------------------------------------------------------------------


# Sonarr's ``SeriesStatusType``, as its API writes it.
SeriesStatus = Literal["continuing", "ended", "upcoming", "deleted"]


class SeriesInput(lib.LibraryInput):
    narrows = (*lib.LibraryInput.narrows, "status", "monitored", "complete")

    status: SeriesStatus | None = Field(default=None, description="Only series of this status")
    monitored: bool | None = Field(
        default=None,
        description="true: only series Sonarr monitors; false: only those it does not",
    )
    complete: bool | None = Field(
        default=None,
        description="true: only complete series, as the tool's description says; false: only "
        "those that are not",
    )

    @model_validator(mode="before")
    @classmethod
    def _no_quality(cls, data: Any) -> Any:
        if isinstance(data, dict) and "resolution" in data:
            raise ValueError(
                "resolution: Sonarr's series list carries no quality of the files, so there is "
                "no resolution filter for series; radarr_movies has one for movies"
            )
        return data


class SeriesRow(ToolItem):
    id: int | None
    title: str | None
    year: int | None
    status: str | None
    monitored: bool | None
    seasons: int | None
    episodes: int | None
    episodes_with_files: int | None
    episodes_not_counted: int | None = Field(
        description="Episodes not in `episodes`: no file, and not monitored, not aired yet or "
        "with no air date"
    )
    size_on_disk_bytes: float | None
    added: str | None = Field(description="When Sonarr got the series (UTC)")
    tvdb_id: int | None


NOT_COUNTED: Final = (
    "Episodes not counted have no file, and are not monitored, have not aired yet or have no "
    "air date."
)


def _episode_counts(row: SeriesRow) -> str:
    if row.episodes is None or row.episodes_with_files is None:
        return "episode counts not stated"
    said = f"{row.episodes_with_files}/{row.episodes} episodes"
    if row.episodes_not_counted:
        said += f" ({row.episodes_not_counted} more not counted)"
    return said


class SeriesList(lib.LibraryPage):
    items: list[SeriesRow]

    def text(self) -> str:
        lines = [f"{KIND} {self.instance}: {lib.header_text(self, 'series')}"]
        for r in self.items:
            gib = (
                f"{r.size_on_disk_bytes / lib.GIB:.1f} GiB" if r.size_on_disk_bytes else "no files"
            )
            lines.append(
                f"{r.id}: {r.title} ({r.year}){_series_state(r.status, r.monitored)}, "
                f"{_episode_counts(r)}, {gib}, added {(r.added or '?')[:10]}"
            )
        lines.extend(self.own_notes())
        return "\n".join(lines)

    def own_notes(self) -> list[str]:
        said = super().own_notes()
        if any(r.episodes_not_counted for r in self.items):
            said.append(NOT_COUNTED)
        return said


def _series_row(listed: dict[str, Any]) -> lib.Row:
    entry = _listed(listed)
    nested = entry.get("statistics")
    stats: Mapping[str, Any] = nested if isinstance(nested, dict) else {}
    with_files = whole(stats.get("episodeFileCount"))
    return lib.Row(
        title=lib.sort_title(entry, "sortTitle", "title"),
        size=number(stats.get("sizeOnDisk")),
        added=when(entry.get("added")),
        has_file=None if with_files is None else with_files > 0,
        resolution=None,
        entry=(
            entry.get("id"),
            entry.get("title"),
            entry.get("year"),
            entry.get("status"),
            entry.get("monitored"),
            entry.get("tvdbId"),
            stats.get("seasonCount"),
            stats.get("episodeCount"),
            stats.get("episodeFileCount"),
            stats.get("totalEpisodeCount"),
        ),
    )


def _not_counted(counted: object, every: object) -> int | None:
    """The episodes Sonarr did not count, or None where its numbers do not say."""
    counted, every = whole(counted), whole(every)
    if counted is None or every is None or not 0 <= counted <= every:
        return None
    return every - counted


def _complete(row: lib.Row) -> bool | None:
    """Sonarr counts at least one episode of the series and each one it counts has a file; None
    where one of its three numbers is missing or they contradict each other."""
    *_, counted, with_files, every = row.entry
    counted, with_files = whole(counted), whole(with_files)
    if counted is None or with_files is None or _not_counted(counted, every) is None:
        return None
    if not 0 <= with_files <= counted:
        return None
    return counted > 0 and with_files == counted


def _series_filters(arguments: SeriesInput) -> list[lib.Also]:
    """The filters of Sonarr's own that were asked for."""
    asked: list[lib.Also] = []
    if arguments.status is not None:

        def status(row: lib.Row) -> bool | None:
            said = row.entry[3]
            return said == arguments.status if isinstance(said, str) and said else None

        asked.append(("status", status))
    if arguments.monitored is not None:

        def monitored(row: lib.Row) -> bool | None:
            said = flag(row.entry[4])
            return None if said is None else said == arguments.monitored

        asked.append(("monitored", monitored))
    if arguments.complete is not None:

        def complete(row: lib.Row) -> bool | None:
            said = _complete(row)
            return None if said is None else said == arguments.complete

        asked.append(("complete", complete))
    return asked


def _series_page_row(row: lib.Row) -> SeriesRow:
    series_id, title, year, status, monitored, tvdb_id, seasons, episodes, with_files, every = (
        row.entry
    )
    return SeriesRow(
        id=whole(series_id),
        title=text(KIND, "series.title", title),
        year=whole(year),
        status=word(status),
        monitored=flag(monitored),
        seasons=whole(seasons),
        episodes=whole(episodes),
        episodes_with_files=whole(with_files),
        episodes_not_counted=_not_counted(episodes, every),
        size_on_disk_bytes=row.size,
        added=row.added,
        tvdb_id=whole(tvdb_id),
    )


async def series_list(context: ToolContext, arguments: SeriesInput) -> SeriesList:
    instance = choose_instance(context, KIND, arguments.instance)
    rows = await lib.read_library(context, instance, _series_row, ("id", "title"))
    chosen = lib.select(rows, arguments, also=_series_filters(arguments))
    shown = [_series_page_row(r) for r in chosen.page]
    return SeriesList(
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
    "Sonarr lists fixed drives only, so a network share is not in its list and has no size here; "
    "another arr's storage tool (Radarr's) may have it."
)


# --- sonarr_storage --------------------------------------------------------------------------


async def storage(context: ToolContext, arguments: InstanceInput) -> Storage:
    return await read_storage(context, KIND, arguments, unlisted=UNLISTED)


TOOLS: Final = (
    ToolSpec(
        name="sonarr_status",
        title="Sonarr status",
        description=(
            "Sonarr's version and the warnings and errors it reports about itself (an update "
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
        name="sonarr_storage",
        title="Sonarr storage",
        description=(
            "How full is the disk, is there room, why is storage red? Percent used, used, "
            "free and size of each disk Sonarr sees, and its root folders, led by the free "
            "space of each root folder, lowest first (a folder that is 'not accessible, or no "
            "answer in time' may only have been slow). Mounts of one file system are one disk. The "
            "figures are what Sonarr sees for the disk its series folders are on, and say "
            "nothing of snapshots or a recycle bin on the storage behind it. Sonarr lists "
            "fixed drives only: a network share is not among its disks, and then only the "
            "free space of its root folder is known (Radarr's storage tool may have the "
            "share's size). Another app on the same disk shows the same figures: do not add "
            "them up."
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
            "and Sonarr's messages. `known_total` and `unknown_total` say how many rows "
            "are which (null when more than 500 are queued). A row is one episode: a "
            "season pack gives a row for each episode. "
            "`series_id` and `episode_id` are Sonarr's ids, and either narrows the queue to one "
            "series or episode (`season` too, with a series), so there is no need to read it "
            "all. `download` is a code for the download: pass it to the download client's tool "
            "(its `download` argument) to see why the download is slow or stuck; the same code "
            "is the same download in every app that lists it. "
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
        name="sonarr_history",
        title="Sonarr history",
        description=(
            "Sonarr's history, newest first: grabs, imports, failures, deletions. `since` (an "
            "ISO date or time) and `series_id` narrow it, and `offset` reads the next page. "
            "Each event has `series_id`, `episode_id` and `download` (a code for the download, "
            "the same in every app that lists it). A failed or ignored download, or a deleted "
            "file, gives `reason`: the app's own words for why, when it has them. "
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
        name="sonarr_missing",
        title="Sonarr missing episodes",
        description=(
            "Monitored episodes that have aired without a file, newest first. `offset` reads the "
            "next page; `series_id` or `title` (part of a series title) keeps one series' "
            "episodes. For an episode that is downloading, give its `series_id` to "
            "sonarr_queue to see the state, the error and the `download` code."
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
        name="sonarr_series",
        title="Sonarr series",
        description=(
            "Sonarr's whole series library as a list, filtered and sorted, with the totals of "
            "the whole filter: how many series match and how much space they take. Ask it for "
            "what takes the most space (`sort`=size), what was added in a period (`added_since`, "
            "`added_before`) or series with no episode files (`has_file`=false). `status`, "
            "`monitored` and `complete` filter too. Complete: Sonarr counts at least one "
            "episode, and each one it counts has a file. It counts an episode that has a file, "
            "or is monitored and has aired, specials too. Each row: Sonarr's id, title, year, "
            "status, monitored, seasons, episodes counted, those with files and those not "
            "counted, size on disk, when Sonarr got it. It has no quality or resolution: "
            "Sonarr's series list does not carry the quality of its files. Read from Sonarr's "
            "own library, never a search. " + lib.NOT_PLAYED
        ),
        service=KIND,
        input_model=SeriesInput,
        output_model=SeriesList,
        run=series_list,
        requests=("library",),
    ),
    ToolSpec(
        name="sonarr_item",
        title="Sonarr series details",
        description=(
            "One series by Sonarr's id, or series whose title holds the given text, matched in "
            "Sonarr's own library (never a TVDB search). A title search reads the whole "
            "library, so on a very large one (over 128 MiB of JSON) use the id instead. With "
            "`episodes` true it also lists one season's episodes (the newest unless `season` is "
            "given), a page at a time (`offset`, `limit`): each episode's id, number, title, air "
            "date, monitored flag, whether the file is there, its file name (never folders), size "
            "and quality, and TVDB id. An episode with no file that Sonarr has queued also gives "
            "its `download` code, `queue_state`, `queue_status` and `queue_error` (see "
            "sonarr_queue for the whole row). "
            "Pass a file name to tdarr_file to find the file in Tdarr. " + PLAYS_ELSEWHERE
        ),
        service=KIND,
        input_model=ItemInput,
        output_model=Items,
        run=item,
        requests=("library", "series", "episodes", "queue"),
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
    warnings=read_warnings,
    places=read_places,
    place_requests=("rootfolder",),
    warning_requests=("health",),
    warnings_tool="sonarr_status",
    headers=headers,
    tools=TOOLS,
)

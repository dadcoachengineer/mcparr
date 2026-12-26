"""Bazarr (PRD sections 4 and 5): health, subtitles wanted, and subtitle history.

Every request reads Bazarr's own database, through its API (``bazarr/api``, branch ``master``,
commit 5406d98, read 2026-12-16) with an ``X-API-KEY`` header (``bazarr/api/utils.py``,
``authenticate``):

- ``GET /api/system/health``: ``get_health_issues()``, which reads the root folders' stored state,
  the languages profiles and the settings;
- ``GET /api/episodes/wanted`` and ``GET /api/movies/wanted``: items with missing subtitles, newest
  first, paged by ``start`` and ``length``;
- ``GET /api/episodes/history`` and ``GET /api/movies/history``: subtitle events, newest first.

``start`` and ``length`` are read by the handlers (``wanted.py`` and ``history.py`` of each) as
integers and used only as a SQL ``LIMIT`` and ``OFFSET`` of a read, with ``length`` above 0
(``length`` of 0 or less returns everything, so MCParr always sends one of 1 or more). The list of
wanted items is ordered by its media id, newest first, a unique key, and the history by its
``timestamp``, newest first (not unique: two events of one second may swap between two pages). A
page past the end holds no rows, and ``total`` is a count with the same conditions as the rows
(``select count`` after the same ``where``), so it is the same on every page.

Not on the list: ``GET /api/system/status``, which asks Sonarr and Radarr for their versions as it
answers, so Bazarr's own version is not reported; ``/api/providers/*``, which searches subtitle
providers; and ``/api/system/settings``, which holds credentials.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from enum import StrEnum
from typing import Any, Final

from pydantic import Field

from mcparr.kinds.base import AppWarning, Probe, ServiceKind
from mcparr.kinds.common import (
    InstanceInput,
    Paged,
    as_app_dict,
    as_dict,
    as_list,
    choose_instance,
    flag,
    get_json,
    message,
    read,
    read_rows,
    text,
    whole,
    word,
)
from mcparr.kinds.servarr import OffsetInput, schema, shown_range
from mcparr.masking_policy import ValueKind
from mcparr.outbound.client import ServiceClient
from mcparr.outbound.rules import RequestList, RequestRule
from mcparr.safety.shown import fixed
from mcparr.tools.registry import ToolContext, ToolItem, ToolOutput, ToolSpec

KIND: Final = "bazarr"
_EPISODE_NUMBER: Final = re.compile(r"([0-9]{1,4})x([0-9]{1,5})")
_LANGUAGE_CODE: Final = re.compile(r"[a-z]{2,3}(?:-[A-Za-z]{2,4})?")
_LOCAL_TIME: Final = re.compile(r"[0-9][0-9/.:, -]{4,30}")

SCHEMA: Final = schema(KIND)

REQUESTS: Final = RequestList(
    kind=KIND,
    rules=(
        RequestRule("health", "GET", "/api/system/health"),
        RequestRule(
            "episodes_wanted",
            "GET",
            "/api/episodes/wanted",
            free_query=frozenset({"start", "length"}),
        ),
        RequestRule(
            "movies_wanted",
            "GET",
            "/api/movies/wanted",
            free_query=frozenset({"start", "length"}),
        ),
        RequestRule(
            "episodes_history",
            "GET",
            "/api/episodes/history",
            free_query=frozenset({"start", "length"}),
        ),
        RequestRule(
            "movies_history",
            "GET",
            "/api/movies/history",
            free_query=frozenset({"start", "length"}),
        ),
    ),
)


def headers(credentials: Mapping[str, str]) -> Mapping[str, str]:
    return {"X-API-KEY": credentials["api_key"]}


async def probe(client: ServiceClient) -> Probe:
    """Bazarr's health answers only with a valid key; its version is not read (see above)."""
    as_app_dict(await get_json(client, "health"), KIND, client.instance, "data")
    return Probe(version=None)


async def read_warnings(client: ServiceClient) -> list[AppWarning]:
    """Bazarr's health issues for ``stack_health`` (#450). Bazarr gives no level, so each is a
    warning."""
    data = as_dict(await get_json(client, "health"), KIND, client.instance)
    return [
        AppWarning(
            "warning",
            issue["object"] if isinstance(issue.get("object"), str) else None,
            issue["issue"] if isinstance(issue.get("issue"), str) else None,
        )
        for issue in as_list(data.get("data"), KIND, client.instance)
        # One of Bazarr's own has an issue text (#506): another entry is no warning.
        if isinstance(issue, dict) and isinstance(issue.get("issue"), str)
    ]


class Media(StrEnum):
    EPISODES = "episodes"
    MOVIES = "movies"


class MediaInput(OffsetInput):
    narrows = ("media",)
    media: Media = Field(default=Media.EPISODES, description="Episodes (from Sonarr) or movies")


def _page(value: object, instance: str, *keys: str) -> tuple[list[dict[str, Any]], int]:
    """A page's rows: each holds one of ``keys``, which every row of that list has (#540)."""
    page = as_dict(value, KIND, instance)
    items = read_rows(page.get("data"), KIND, instance, *keys)
    total = whole(page.get("total"))
    return items, max(total if total is not None else 0, len(items))


class Language(ToolItem):
    name: str | None
    code: str | None
    forced: bool | None
    hearing_impaired: bool | None


def _code(value: object) -> str | None:
    """An ISO 639 language code, as Bazarr keeps it (``en``, ``pt-BR``)."""
    return value if isinstance(value, str) and _LANGUAGE_CODE.fullmatch(value) else None


def _language(value: object) -> Language | None:
    if not isinstance(value, dict):
        return None
    return Language(
        name=word(value.get("name")),
        code=_code(value.get("code2")),
        forced=flag(value.get("forced")),
        hearing_impaired=flag(value.get("hi")),
    )


def _languages(value: object) -> list[Language]:
    found = (_language(v) for v in (value if isinstance(value, list) else []))
    return [language for language in found if language is not None]


class Item(ToolItem):
    series: str | None
    season: int | None
    episode: int | None
    title: str | None


def _item(record: Mapping[str, Any], media: Media) -> Item:
    if media is Media.MOVIES:
        return Item(
            series=None,
            season=None,
            episode=None,
            title=text(KIND, "movie.title", record.get("title")),
        )
    number = record.get("episode_number")
    match = _EPISODE_NUMBER.fullmatch(number) if isinstance(number, str) else None
    return Item(
        series=text(KIND, "series.title", record.get("seriesTitle")),
        season=int(match.group(1)) if match else None,
        episode=int(match.group(2)) if match else None,
        title=text(KIND, "episode.title", record.get("episodeTitle")),
    )


def _item_text(item: Item) -> str:
    number = ""
    if item.season is not None and item.episode is not None:
        number = f" S{item.season:02d}E{item.episode:02d}"
    title = f" {item.title}" if item.title and item.series else (item.title or "")
    return f"{item.series or ''}{number}{title}".strip() or "(unknown)"


# --- bazarr_status --------------------------------------------------------------------------------


class HealthIssue(ToolItem):
    object: str | None
    issue: str | None


class Status(ToolOutput):
    instance: str
    health: list[HealthIssue]

    def text(self) -> str:
        lines = [f"{KIND} {self.instance}: {len(self.whole().health)} health issues"]
        lines.extend(f"{h.object or ''}: {h.issue or ''}" for h in self.health)
        return "\n".join(lines)


async def status(context: ToolContext, arguments: InstanceInput) -> Status:
    instance = choose_instance(context, KIND, arguments.instance)
    data = as_dict(await read(context, instance, "health"), KIND, instance)
    issues = [i for i in as_list(data.get("data"), KIND, instance) if isinstance(i, dict)]
    return Status(
        instance=instance,
        health=[
            HealthIssue(
                object=message(KIND, "health.object", issue.get("object")),
                issue=message(KIND, "health.issue", issue.get("issue")),
            )
            for issue in issues
        ],
    )


# --- bazarr_wanted --------------------------------------------------------------------------------


class WantedItem(ToolItem):
    item: Item
    missing: list[Language]


class Wanted(Paged):
    counts_offset_rows = True
    items_field = "items"

    media: Media
    items: list[WantedItem]
    offset: int = Field(default=0, exclude_if=lambda value: value == 0)

    def text(self) -> str:
        lines = [
            f"{KIND} {self.instance}: {self.returned} of {self.total} {self.media.value} "
            "missing subtitles"
            f"{shown_range(self.returned, self.offset)}"
        ]
        for w in self.items:
            missing = ", ".join(m.code or m.name or "?" for m in w.missing)
            lines.append(f"{_item_text(w.item)}: {missing}")
        return "\n".join(lines)


async def wanted(context: ToolContext, arguments: MediaInput) -> Wanted:
    instance = choose_instance(context, KIND, arguments.instance)
    rule = f"{arguments.media.value}_wanted"
    data = await read(
        context,
        instance,
        rule,
        query={"start": arguments.offset, "length": arguments.limit},
    )
    items, total = _page(data, instance, "missing_subtitles", "sonarrEpisodeId", "radarrId")
    projected = [
        WantedItem(
            item=_item(item, arguments.media),
            missing=_languages(item.get("missing_subtitles")),
        )
        for item in items[: arguments.limit]
    ]
    return Wanted(
        instance=instance,
        media=arguments.media,
        total=total,
        returned=len(projected),
        truncated=arguments.offset + len(projected) < total,
        offset=arguments.offset,
        items=projected,
    )


# --- bazarr_history -------------------------------------------------------------------------------


class HistoryItem(ToolItem):
    item: Item
    when: str | None
    time: str | None
    action: int | None
    description: str | None
    language: Language | None
    provider: str | None
    score: str | None
    upgradable: bool | None


class History(Paged):
    items_field = "items"
    total_bounds_rows = True

    media: Media
    items: list[HistoryItem]
    offset: int = Field(default=0, exclude_if=lambda value: value == 0)

    def text(self) -> str:
        lines = [
            f"{KIND} {self.instance}: {self.returned} of {self.total} {self.media.value} "
            "subtitle events"
            f"{shown_range(self.returned, self.offset)}"
        ]
        for h in self.items:
            language = h.language.code if h.language else None
            lines.append(f"{h.when or h.time or ''}: {_item_text(h.item)} {language or ''}".strip())
        return "\n".join(lines)


def _local_time(value: object) -> str | None:
    """Bazarr's ``parsed_timestamp``: the time in its server's locale, digits and separators."""
    return fixed(value if isinstance(value, str) and _LOCAL_TIME.fullmatch(value) else None)


def _score(value: object) -> str | None:
    return fixed(
        value if isinstance(value, str) and re.fullmatch(r"[0-9.]{1,8}%?", value) else None
    )


async def history(context: ToolContext, arguments: MediaInput) -> History:
    instance = choose_instance(context, KIND, arguments.instance)
    rule = f"{arguments.media.value}_history"
    data = await read(
        context,
        instance,
        rule,
        query={"start": arguments.offset, "length": arguments.limit},
    )
    items, total = _page(data, instance, "timestamp", "action", "description")
    projected = [
        HistoryItem(
            item=_item(item, arguments.media),
            when=word(item.get("timestamp")),
            time=_local_time(item.get("parsed_timestamp")),
            action=whole(item.get("action")),
            description=message(KIND, "history.description", item.get("description")),
            language=_language(item.get("language")),
            provider=word(item.get("provider")),
            score=_score(item.get("score")),
            upgradable=flag(item.get("upgradable")),
        )
        for item in items[: arguments.limit]
    ]
    return History(
        instance=instance,
        media=arguments.media,
        total=total,
        returned=len(projected),
        truncated=arguments.offset + len(projected) < total,
        offset=arguments.offset,
        items=projected,
    )


TOOLS: Final = (
    ToolSpec(
        name="bazarr_status",
        title="Bazarr status",
        description=(
            "Bazarr's health issues, the warnings it reports about itself: root folders it cannot "
            "reach, languages profile problems; where to look when asked why Bazarr is red. "
            "Bazarr's version is not read, because its status request asks Sonarr and Radarr."
        ),
        service=KIND,
        input_model=InstanceInput,
        output_model=Status,
        run=status,
        requests=("health",),
    ),
    ToolSpec(
        name="bazarr_wanted",
        title="Bazarr wanted subtitles",
        description=(
            "Episodes or movies missing subtitles, and the languages missing, newest first."
        ),
        service=KIND,
        input_model=MediaInput,
        output_model=Wanted,
        run=wanted,
        requests=("episodes_wanted", "movies_wanted"),
    ),
    ToolSpec(
        name="bazarr_history",
        title="Bazarr history",
        description=(
            "Bazarr's subtitle history for episodes or movies, newest first: what was downloaded, "
            "upgraded or removed, from which provider. Entries of the same second can change "
            "places between two pages."
        ),
        service=KIND,
        input_model=MediaInput,
        output_model=History,
        run=history,
        requests=("episodes_history", "movies_history"),
    ),
)

BAZARR: Final = ServiceKind(
    values=frozenset(
        {ValueKind.ADDRESS, ValueKind.EMAIL, ValueKind.USER_NAME, ValueKind.FILE_PATH}
    ),
    schema=SCHEMA,
    request_list=REQUESTS,
    probe=probe,
    probe_requests=("health",),
    warnings=read_warnings,
    warning_requests=("health",),
    warnings_tool="bazarr_status",
    headers=headers,
    tools=TOOLS,
)

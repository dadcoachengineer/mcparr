"""Prowlarr (PRD sections 4 and 5): status, indexers and history, never anything that reaches one.

Every request reads Prowlarr's own stored state, through its v1 API with an ``X-Api-Key`` header.
Confirmed in Prowlarr's source (``src/Prowlarr.Api.V1``, branch ``develop``, commit c7e3205, read
2026-12-16):

- ``GET /api/v1/system/status`` and ``GET /api/v1/health`` (cached results, no new check);
- ``GET /api/v1/indexer``: the stored indexer definitions (``IndexerFactory.All()``), which never
  contacts an indexer (for a Cardigann indexer whose definition file is missing, Prowlarr fetches
  the definition from its own definitions server, not from the indexer);
- ``GET /api/v1/indexerstatus``: the stored failure state of indexers that have failed;
- ``GET /api/v1/history``: a database read.

This is why PRD rule R1 exists: no search (``/api/v1/search``), no indexer test or action, and no
newznab or download route (``/api/v1/indexer/{id}/newznab``, ``/{id}/api``, ``/{id}/download``) is
on the list. An indexer's ``fields`` (its settings, where a key, a cookie or a user name can be
kept), its URLs, and a history record's ``Url``, ``InfoUrl`` and ``Host`` are never returned.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import Any, Final

from pydantic import Field

from mcparr.kinds.base import ServiceKind
from mcparr.kinds.common import (
    InstanceInput,
    Paged,
    as_list,
    choose_instance,
    flag,
    get_json,
    number,
    read_rows,
    records,
    text,
    when,
    whole,
    word,
)
from mcparr.kinds.servarr import (
    OffsetInput,
    Status,
    headers,
    probe,
    read_status,
    read_warnings,
    read_window,
    schema,
    shown_range,
)
from mcparr.masking_policy import ValueKind
from mcparr.outbound.rules import RequestList, RequestRule
from mcparr.safety.shown import declare
from mcparr.tools.registry import ToolContext, ToolItem, ToolSpec

KIND: Final = "prowlarr"

SCHEMA: Final = schema(KIND)

REQUESTS: Final = RequestList(
    kind=KIND,
    rules=(
        RequestRule("status", "GET", "/api/v1/system/status"),
        RequestRule("health", "GET", "/api/v1/health"),
        RequestRule("indexers", "GET", "/api/v1/indexer"),
        RequestRule("indexer_status", "GET", "/api/v1/indexerstatus"),
        RequestRule(
            "history",
            "GET",
            "/api/v1/history",
            fixed_query={"sortKey": "date", "sortDirection": "descending"},
            free_query=frozenset({"page", "pageSize", "eventType"}),
        ),
    ),
)


# --- prowlarr_status ------------------------------------------------------------------------------


async def status(context: ToolContext, arguments: InstanceInput) -> Status:
    return await read_status(context, KIND, arguments)


# --- prowlarr_indexers ----------------------------------------------------------------------------


class Indexer(ToolItem):
    id: int | None
    name: str | None
    protocol: str | None
    privacy: str | None
    enabled: bool | None
    priority: int | None
    disabled_until: str | None
    most_recent_failure: str | None
    initial_failure: str | None


class Indexers(Paged):
    counts_offset_rows = True
    items_field = "items"

    items: list[Indexer]

    def text(self) -> str:
        failing = sum(1 for i in self.whole().items if i.most_recent_failure)
        lines = [f"{KIND} {self.instance}: {self.total} indexers, {failing} with failures"]
        for i in self.items:
            state = "enabled" if i.enabled else "disabled"
            failure = f", failed {i.most_recent_failure}" if i.most_recent_failure else ""
            until = f", disabled until {i.disabled_until}" if i.disabled_until else ""
            lines.append(f"{i.name} ({i.protocol}, priority {i.priority}): {state}{failure}{until}")
        return "\n".join(lines)


async def indexers(context: ToolContext, arguments: OffsetInput) -> Indexers:
    instance = choose_instance(context, KIND, arguments.instance)
    client = context.client(instance)
    try:
        listed = read_rows(await get_json(client, "indexers"), KIND, instance, "id")
        failures = as_list(await get_json(client, "indexer_status"), KIND, instance)
    finally:
        await client.aclose()
    state: dict[int, Mapping[str, Any]] = {}
    for entry in failures:
        if isinstance(entry, dict) and (indexer_id := whole(entry.get("indexerId"))) is not None:
            state[indexer_id] = entry
    items = listed
    declare(ValueKind.TRACKER_NAME, (i.get("name") for i in items))
    projected = []
    for item in items[arguments.offset : arguments.offset + arguments.limit]:
        indexer_id = whole(item.get("id"))
        failure = state.get(indexer_id, {}) if indexer_id is not None else {}
        projected.append(
            Indexer(
                id=indexer_id,
                name=text(KIND, "indexer.name", item.get("name")),
                protocol=word(item.get("protocol")),
                privacy=word(item.get("privacy")),
                enabled=flag(item.get("enable")),
                priority=whole(item.get("priority")),
                disabled_until=when(failure.get("disabledTill")),
                most_recent_failure=when(failure.get("mostRecentFailure")),
                initial_failure=when(failure.get("initialFailure")),
            )
        )
    return Indexers(
        instance=instance,
        total=len(items),
        returned=len(projected),
        truncated=len(items) > arguments.offset + len(projected),
        items=projected,
    )


# --- prowlarr_history -----------------------------------------------------------------------------


class HistoryEvent(StrEnum):
    """Prowlarr's ``HistoryEventType`` (src/NzbDrone.Core/History/History.cs)."""

    RELEASE_GRABBED = "releaseGrabbed"
    INDEXER_QUERY = "indexerQuery"
    INDEXER_RSS = "indexerRss"
    INDEXER_AUTH = "indexerAuth"
    INDEXER_INFO = "indexerInfo"


_EVENT_IDS: Final = {event: n for n, event in enumerate(HistoryEvent, start=1)}


class HistoryInput(OffsetInput):
    narrows = ("event",)
    event: HistoryEvent | None = Field(default=None, description="Only events of this type")


class HistoryItem(ToolItem):
    date: str | None
    event: str | None
    successful: bool | None
    indexer_id: int | None
    indexer: str | None
    source: str | None
    query: str | None
    query_type: str | None
    results: int | None
    elapsed_ms: float | None
    release: str | None


class History(Paged):
    counts_offset_rows = True
    items_field = "items"

    items: list[HistoryItem]
    offset: int = Field(default=0, exclude_if=lambda value: value == 0)

    def text(self) -> str:
        lines = [
            f"{KIND} {self.instance}: {self.returned} of {self.total} history events"
            f"{shown_range(self.returned, self.offset)}"
        ]
        for h in self.items:
            outcome = "ok" if h.successful else "failed"
            subject = h.release or h.query or ""
            lines.append(f"{h.date} {h.event} {h.indexer or h.indexer_id} {outcome}: {subject}")
        return "\n".join(lines)


def _count(value: object) -> int | None:
    """A count Prowlarr keeps as text in a history record's ``data``."""
    if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 9:
        return int(value)
    return None


def _elapsed(value: object) -> float | None:
    if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 9:
        return number(int(value))
    return None


async def history(context: ToolContext, arguments: HistoryInput) -> History:
    instance = choose_instance(context, KIND, arguments.instance)
    extra: dict[str, int] = {}
    if arguments.event is not None:
        extra["eventType"] = _EVENT_IDS[arguments.event]
    client = context.client(instance)

    async def fetch(page: int, size: int) -> tuple[list[dict[str, Any]], int]:
        query: dict[str, int] = {"page": page, "pageSize": size, **extra}
        return records(await get_json(client, "history", query=query), KIND, instance)

    try:
        # Prowlarr pages by page number (``HistoryController``), so an offset that is not a
        # multiple of the page size reads the page it falls in and the next, and cuts from them.
        items, total = await read_window(fetch, arguments.offset, arguments.limit)
        listed = as_list(await get_json(client, "indexers"), KIND, instance)
    finally:
        await client.aclose()
    names = {
        indexer_id: item.get("name")
        for item in listed
        if isinstance(item, dict) and (indexer_id := whole(item.get("id"))) is not None
    }
    declare(ValueKind.TRACKER_NAME, names.values())
    projected = []
    for item in items[: arguments.limit]:
        raw = item.get("data")
        # Prowlarr writes these keys as ``Query``, ``GrabTitle``...; its API sends them camelCase
        # (``DictionaryKeyPolicy`` in STJson.cs), so they are matched without regard to case.
        # Only these keys are read: never url, infoUrl or host.
        data: Mapping[str, Any] = (
            {k.casefold(): v for k, v in raw.items() if isinstance(k, str)}
            if isinstance(raw, dict)
            else {}
        )
        indexer_id = whole(item.get("indexerId"))
        projected.append(
            HistoryItem(
                date=when(item.get("date")),
                event=word(item.get("eventType")),
                successful=flag(item.get("successful")),
                indexer_id=indexer_id,
                indexer=text(
                    KIND, "indexer.name", names.get(indexer_id) if indexer_id is not None else None
                ),
                source=text(KIND, "history.source", data.get("source")),
                query=text(KIND, "history.query", data.get("query")),
                query_type=word(data.get("querytype")),
                results=_count(data.get("queryresults")),
                elapsed_ms=_elapsed(data.get("elapsedtime")),
                release=text(KIND, "history.grab_title", data.get("grabtitle")),
            )
        )
    return History(
        instance=instance,
        total=total,
        returned=len(projected),
        truncated=arguments.offset + len(projected) < total,
        offset=arguments.offset,
        items=projected,
    )


TOOLS: Final = (
    ToolSpec(
        name="prowlarr_status",
        title="Prowlarr status",
        description=(
            "Prowlarr's version and the warnings and errors it reports about itself (an update "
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
        name="prowlarr_indexers",
        title="Prowlarr indexers",
        description=(
            "Each indexer as Prowlarr has it stored: name, protocol, enabled, priority, and its "
            "stored failure state. Never its settings, and no indexer is contacted."
        ),
        service=KIND,
        input_model=OffsetInput,
        output_model=Indexers,
        run=indexers,
        requests=("indexers", "indexer_status"),
    ),
    ToolSpec(
        name="prowlarr_history",
        title="Prowlarr history",
        description=(
            "Prowlarr's history, newest first: queries, RSS syncs and grabs, by indexer, with "
            "their outcome. Never the request URLs."
        ),
        service=KIND,
        input_model=HistoryInput,
        output_model=History,
        run=history,
        requests=("history", "indexers"),
    ),
)

PROWLARR: Final = ServiceKind(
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
    warning_requests=("health",),
    warnings_tool="prowlarr_status",
    headers=headers,
    tools=TOOLS,
)

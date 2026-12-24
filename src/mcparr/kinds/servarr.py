"""What Sonarr and Radarr share (and Prowlarr's status): the v3 API's credential, status and health.

Each app takes its API key in the ``X-Api-Key`` header; none has a read-only key, so the key MCParr
holds could write, and only the request list keeps it to reads (PRD R1, R2). ``/system/status``
reports build information and ``/health`` the results of the app's last health checks
(``HealthCheckService.Results()``, which runs no check).
"""

from __future__ import annotations

import heapq
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import Annotated, Any, Final

from pydantic import BaseModel, ConfigDict, Field, field_validator

from mcparr.config import KindSchema
from mcparr.kinds.base import Probe, clean_version
from mcparr.kinds.common import (
    InstanceInput,
    PagedInput,
    as_dict,
    as_list,
    choose_instance,
    get_json,
    message,
    when,
    word,
)
from mcparr.outbound.client import ServiceClient
from mcparr.outbound.rules import Scalar
from mcparr.tools.registry import ToolContext, ToolError, ToolItem, ToolOutput

MAX_STATUS_MESSAGES: Final = 5
MAX_OFFSET: Final = 10_000
MAX_SCAN: Final = 10_000
SCAN_PAGE: Final = 500


class NoOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")


def schema(kind: str) -> KindSchema:
    return KindSchema(
        name=kind,
        credential_parts=frozenset({"api_key"}),
        required_parts=frozenset({"api_key"}),
        options=NoOptions,
    )


def headers(credentials: Mapping[str, str]) -> Mapping[str, str]:
    return {"X-Api-Key": credentials["api_key"]}


async def probe(client: ServiceClient) -> Probe:
    data = await get_json(client, "status")
    return Probe(version=data.get("version") if isinstance(data, dict) else None)


class HealthIssue(ToolItem):
    source: str | None
    type: str | None
    message: str | None


class Status(ToolOutput):
    instance: str
    version: str | None
    branch: str | None
    start_time: str | None
    health: list[HealthIssue]

    def text(self) -> str:
        lines = [
            f"{self.instance}: version {self.version or 'unknown'}, "
            f"{len(self.health)} health issues"
        ]
        lines.extend(f"{h.type or 'issue'}: {h.message or ''}" for h in self.health)
        return "\n".join(lines)


async def read_status(context: ToolContext, kind: str, arguments: InstanceInput) -> Status:
    """The ``status`` and ``health`` requests, projected: no paths, URL base or auth method."""
    instance = choose_instance(context, kind, arguments.instance)
    client = context.client(instance)
    try:
        system = as_dict(await get_json(client, "status"), kind, instance)
        checks = as_list(await get_json(client, "health"), kind, instance)
    finally:
        await client.aclose()
    return Status(
        instance=instance,
        version=clean_version(system.get("version")),
        branch=word(system.get("branch")),
        start_time=when(system.get("startTime")),
        health=[
            HealthIssue(
                source=word(check.get("source"), max_length=80),
                type=word(check.get("type")),
                message=message(kind, "health.message", check.get("message")),
            )
            for check in checks
            if isinstance(check, dict)
        ],
    )


def status_messages(kind: str, value: object) -> list[str]:
    """A queue item's status messages, each redacted and fenced, at most five."""
    out: list[str] = []
    for entry in value if isinstance(value, list) else []:
        if not isinstance(entry, dict):
            continue
        lines = entry.get("messages")
        for line in lines if isinstance(lines, list) else []:
            projected = message(kind, "queue.message", line)
            if projected is not None and len(out) < MAX_STATUS_MESSAGES:
                out.append(projected)
    return out


def quality(value: object) -> str | None:
    """The quality name of a queue or history record (``quality.quality.name``)."""
    if isinstance(value, dict) and isinstance(value.get("quality"), dict):
        return word(value["quality"].get("name"), max_length=60)
    return None


# --- paging by offset, and reads that answer a whole list -----------------------------------------

# A date, or a date and a time with seconds, a fraction and a zone as options.
_ISO: Final = r"^\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}(:\d{2}(\.\d{1,6})?)?)?(Z|[+-]\d{2}:\d{2})?$"

Offset = Annotated[
    int,
    Field(
        ge=0,
        le=MAX_OFFSET,
        description=(
            "Items to skip before the first one returned. To read the next page, pass the number "
            "already read; stop when it reaches the total"
        ),
    ),
]


class OffsetInput(PagedInput):
    offset: Offset = 0


class SinceInput(OffsetInput):
    """A list that can also start at a time: ``since`` is an ISO 8601 date or time."""

    since: str | None = Field(
        default=None,
        max_length=40,
        pattern=_ISO,
        description="Only events at or after this ISO 8601 date or time (UTC when it has no zone)",
    )

    @field_validator("since")
    @classmethod
    def _iso(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normal = when(value)
        if normal is None:
            raise ValueError("since: give an ISO 8601 date or time, such as 2026-12-01")
        return normal


def moment(value: object) -> datetime | None:
    """A time a service reports, as a datetime in UTC, or None if it is not one."""
    normal = when(value)
    return None if normal is None else datetime.fromisoformat(normal)


def shown_range(returned: int, offset: int) -> str:
    """``""`` for a first page, else the place of the items in the list: `` (items 51 to 100)``."""
    if offset == 0 or returned == 0:
        return ""
    return f" (items {offset + 1} to {offset + returned})"


type Page = tuple[list[dict[str, Any]], int]


async def read_window(
    fetch: Callable[[int, int], Awaitable[Page]], offset: int, limit: int
) -> Page:
    """``limit`` records from ``offset`` of a list the app pages by page number and size, and its
    total. ``fetch(page, size)`` returns one page (pages start at 1). An offset that is not a
    multiple of ``limit`` takes the page it falls in and the next, so no request is larger than
    ``limit`` and the pages read stay those the app itself cuts."""
    index, skip = divmod(offset, limit)
    items, total = await fetch(index + 1, limit)
    if skip and len(items) >= limit and total > (index + 1) * limit:
        more, total = await fetch(index + 2, limit)
        items = [*items, *more]
    return items[skip : skip + limit], total


async def filtered_window(
    fetch: Callable[[int, int], Awaitable[Page]],
    keep: Callable[[dict[str, Any]], bool],
    offset: int,
    limit: int,
) -> Page:
    """``limit`` records from ``offset`` among those of a paged list that ``keep`` accepts, and how
    many it accepts, for a list the app can not filter itself. The whole list is read, in pages of
    :data:`SCAN_PAGE`, so one of more than :data:`MAX_SCAN` records is refused. A record seen on
    two pages (a list whose order moved between two requests) counts once, by its ``id``."""
    items, total = await fetch(1, SCAN_PAGE)
    if total > MAX_SCAN:
        raise ToolError(
            f"{total} records are too many to filter (at most {MAX_SCAN}): "
            "read it by offset, with no filter"
        )
    matched: list[dict[str, Any]] = []
    seen: set[int] = set()
    page = 1
    while True:
        for record in items:
            identifier = record.get("id")
            if isinstance(identifier, int) and not isinstance(identifier, bool):
                if identifier in seen:
                    continue
                seen.add(identifier)
            if keep(record):
                matched.append(record)
        if len(items) < SCAN_PAGE or page * SCAN_PAGE >= total:
            break
        page += 1
        items, _ = await fetch(page, SCAN_PAGE)
    return matched[offset : offset + limit], len(matched)


async def stream_list(
    context: ToolContext,
    instance: str,
    rule: str,
    on_element: Callable[[Any], None],
    query: Mapping[str, Scalar],
) -> None:
    """Send ``rule`` with ``query``, whose answer is a JSON array, and pass each element to
    ``on_element`` as it arrives, keeping none of them."""
    client = context.client(instance)
    try:
        await client.send_each(rule, on_element, query=query)
    finally:
        await client.aclose()


class Newest:
    """The newest records of a list read in any order, by date and then id (the order the apps'
    own history lists use: newest first), with a count of every record offered. It keeps at most
    ``offset + limit`` records."""

    def __init__(self, offset: int, limit: int) -> None:
        self._size = offset + limit
        self._offset = offset
        self._limit = limit
        self._heap: list[tuple[datetime, int, int, dict[str, Any]]] = []
        self.count = 0

    def add(self, date: datetime | None, identifier: object, record: dict[str, Any]) -> None:
        self.count += 1
        number = (
            identifier if isinstance(identifier, int) and not isinstance(identifier, bool) else 0
        )
        entry = (date or datetime.min.replace(tzinfo=UTC), number, self.count, record)
        if len(self._heap) < self._size:
            heapq.heappush(self._heap, entry)
        else:
            heapq.heappushpop(self._heap, entry)

    def window(self) -> list[dict[str, Any]]:
        ordered = sorted(self._heap, reverse=True)
        return [entry[3] for entry in ordered[self._offset : self._offset + self._limit]]

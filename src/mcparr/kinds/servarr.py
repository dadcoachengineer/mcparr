"""What the Servarr kinds share: the credential, status and health of Sonarr's and Radarr's v3 API,
Lidarr's and Prowlarr's v1.

Each app takes its API key in the ``X-Api-Key`` header; none has a read-only key, so the key MCParr
holds could write: the request list keeps the read tools to reads, and what an action may send is a
list of its own (PRD R1, R2). ``/system/status`` reports build information and ``/health`` the
results of the app's last health checks (``HealthCheckService.Results()``, which runs no check).
"""

from __future__ import annotations

import itertools
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping
from datetime import datetime
from typing import Annotated, Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from mcparr import download_code, left_out, reasons
from mcparr.config import KindSchema
from mcparr.kinds.base import AppWarning, Place, Probe, clean_version
from mcparr.kinds.common import (
    NO_PLAY_DATA,
    InstanceInput,
    Paged,
    PagedInput,
    as_app_dict,
    as_dict,
    as_list,
    choose_instance,
    flag,
    get_json,
    masked_plain,
    message,
    number,
    other_app,
    read,
    read_rows,
    records,
    text,
    when,
    whole,
    word,
)
from mcparr.masking_policy import ValueKind
from mcparr.outbound.client import ServiceClient, ServiceError
from mcparr.safety.shown import declare
from mcparr.tools.registry import (
    TooLarge,
    ToolContext,
    ToolError,
    ToolInput,
    ToolItem,
    ToolOutput,
    UnexpectedAnswer,
)
from mcparr.words import noun

MAX_STATUS_MESSAGES: Final = 5
# The largest ``offset`` of a list that is read by page number or sliced in MCParr: Sonarr counts
# its pages from a SQL ``OFFSET (Page - 1) * PageSize`` with no cap (``BasicRepository.cs``, v4;
# Radarr, Lidarr and Prowlarr share it, not read separately), so a history of 20,000 rows is read
# to its end. A
# list with a limit of its own says it where it stands (qBittorrent's log, Docker's 2,000 lines).
MAX_OFFSET: Final = 1_000_000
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
    data = as_app_dict(await get_json(client, "status"), client.kind, client.instance, "version")
    if (wrong := other_app(data.get("appName"), client.kind)) is not None:
        return Probe(version=None, problem=wrong, reason=reasons.UNEXPECTED_ANSWER)
    return Probe(version=clean_version(data.get("version")))


async def read_warnings(client: ServiceClient) -> list[AppWarning]:
    """The app's health list for ``stack_health`` (#450): the results of its last checks, no new
    check. Only ``error`` is an error; ``warning``, ``notice`` and a type this does not know are
    warnings, and ``ok`` is nothing."""
    checks = as_list(await get_json(client, "health"), client.kind, client.instance)
    found: list[AppWarning] = []
    left_out.note(sum(not isinstance(check, dict) for check in checks))
    for check in checks:
        # An entry of the app's own has a type and a message (Sonarr, Radarr, Prowlarr and Lidarr's
        # ``HealthResource``): anything else is not one of its checks, and no warning (#506).
        if (
            not isinstance(check, dict)
            or not isinstance(check.get("type"), str)
            or not isinstance(check.get("message"), str)
            or check["type"] == "ok"
        ):
            continue
        level: Literal["warning", "error"] = "error" if check.get("type") == "error" else "warning"
        source, text = check.get("source"), check.get("message")
        found.append(
            AppWarning(
                level,
                source if isinstance(source, str) else None,
                text if isinstance(text, str) else None,
            )
        )
    return found


async def read_places(client: ServiceClient) -> list[Place]:
    """The app's root folders and the free space of each, for a snapshot (#537): the same two
    requests as its storage tool, and no more. A folder the app says is not accessible, or that
    gives no free space, is left out."""
    folders = read_rows(await get_json(client, "rootfolder"), client.kind, client.instance, "path")
    found: list[Place] = []
    for entry in folders:
        path, free = entry.get("path"), number(entry.get("freeSpace"))
        if (
            not isinstance(path, str)
            or free is None
            or free < 0
            or entry.get("accessible") is False
        ):
            continue
        found.append(Place(path, int(free)))
    return found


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
            f"{len(self.whole().health)} health issues"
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
    left_out.note(sum(not isinstance(check, dict) for check in checks))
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


PLAYS_ELSEWHERE: Final = (
    NO_PLAY_DATA + " tautulli_history, plex_item, jellyfin_item and emby_item say whether "
    "anyone has played a title."
)


REASON_DESCRIPTION: Final = (
    "Why the app recorded this event, in its own words, when it says: the message of a failed or "
    "ignored download, or the reason a file was deleted. Absent when the event has none"
)

# The history events that carry a reason, with the key of the record's ``data`` that holds it
# (confirmed in each app's ``HistoryService``, ``develop`` branch, read 2026-12-24: Sonarr, Radarr
# and Lidarr add ``Message`` for ``downloadFailed`` and ``downloadIgnored`` and ``Reason`` for a
# deleted file, ``Reason`` being a ``DeleteMediaFileReason`` name). The rest of ``data`` is never
# read: it holds the release's download link, which can carry an API key.
_REASON_KEYS: Final = {"downloadfailed": "message", "downloadignored": "message"}
_DELETED_SUFFIX: Final = "filedeleted"


# A bare name is declared as well as one that ends in a group in parentheses ("X (Prowlarr)", the
# name Prowlarr gives an indexer it syncs), and only if what is left is this long: a shorter one
# would hide an ordinary word. A name of fewer characters than WHOLE_WORD_BELOW is hidden only as a
# whole word anyway.
MIN_BARE_NAME: Final = 3
_TRAILING_GROUP: Final = re.compile(r"(.+?)\s*\([^()]*\)\s*")


def tracker_names(values: Iterable[object]) -> list[str]:
    """The names to declare for these indexer names: each as it is, and without a trailing group
    in parentheses where that leaves a name of at least MIN_BARE_NAME characters."""
    out: list[str] = []
    for value in values:
        if not isinstance(value, str):
            continue
        out.append(value)
        found = _TRAILING_GROUP.fullmatch(value)
        if found is not None and len(bare := found.group(1).strip()) >= MIN_BARE_NAME:
            out.append(bare)
    return out


def declare_indexers(rows: Iterable[Mapping[str, Any]]) -> None:
    """The indexer names of queue and history rows (a queue row's ``indexer``, a history row's
    ``data.indexer``), declared as tracker names so that any text of the answer that says one hides
    it when the owner hides tracker names. Every read of rows goes through :func:`queue_rows` or
    :func:`history_window`, which call this, so a tool cannot forget it."""
    names: list[object] = []
    for row in rows:
        names.append(row.get("indexer"))
        data = row.get("data")
        if isinstance(data, dict):
            names.extend(
                v for k, v in data.items() if isinstance(k, str) and k.casefold() == "indexer"
            )
    declare(ValueKind.TRACKER_NAME, tracker_names(names))


async def queue_rows(
    context: ToolContext, instance: str, kind: str, query: Mapping[str, str | int]
) -> tuple[list[dict[str, Any]], int]:
    """The rows of an app's queue and the app's count, with their indexers declared."""
    rows, total = records(await read(context, instance, "queue", query=query), kind, instance)
    declare_indexers(rows)
    return rows, total


def reason(kind: str, record: Mapping[str, Any]) -> str | None:
    """The reason a history record gives for its event, masked and cut like any app text."""
    event = record.get("eventType")
    data = record.get("data")
    if not isinstance(event, str) or not isinstance(data, dict):
        return None
    folded = event.casefold()
    key = "reason" if folded.endswith(_DELETED_SUFFIX) else _REASON_KEYS.get(folded)
    if key is None:
        return None
    for name, value in data.items():
        if isinstance(name, str) and name.casefold() == key:
            return message(
                kind, "history.reason", download_code.hide(value, record.get("downloadId"))
            )
    return None


def narrow_queue(
    items: list[dict[str, Any]],
    total: int,
    keep: Callable[[Mapping[str, Any]], bool] | None,
    *,
    app_filters: bool,
) -> tuple[list[dict[str, Any]], int, bool]:
    """A queue read for one title: the rows that ``keep`` holds, their count, and whether rows
    may have been missed.

    The app filters by series, movie or artist itself (``app_filters``: nothing else is asked),
    and the rows are checked again here, since an older app ignores a parameter it does not know.
    With every row read, the count is of the kept rows. With rows left unread, the app's own count
    stands only when it filtered (nothing was dropped here); else the count is of what was read,
    and the answer says it may miss rows."""
    if keep is None:
        return items, total, False
    kept = [item for item in items if keep(item)]
    if total <= len(items):
        return kept, len(kept), False
    if app_filters and len(kept) == len(items):
        return kept, total, False
    return kept, len(kept), True


BEYOND_NOTE: Final = "MCParr reads the first {rows} rows of the queue. The other {other} {how}."


def queue_note(
    app: str, *, partial: bool, read: int, total: int, native: str, given: bool, rows: int = 500
) -> str | None:
    """What a queue's reader says of the rows it cannot reach, so that no page leads to nothing.

    With a filter the app lacks (``partial``) the rows searched are the first ``rows``. Else, where
    the app counts more rows than were read, the others are out of reach of ``offset`` too: they
    can be asked for with ``native`` (the filter the app applies itself), unless it is already
    given, and then they cannot be reached."""
    if partial:
        return PARTIAL_NOTE.format(rows=rows, app=app)
    if total <= read:
        return None
    other = total - read
    # The app may have matched some rows to no series, movie or artist, and no filter returns
    # those; MCParr cannot tell which of the rows it did not read are such.
    owner = native.removesuffix("_id")
    how = (
        "cannot be reached"
        if given
        else f"can be reached with `{native}`, except any the app has matched to no {owner}"
    )
    return BEYOND_NOTE.format(rows=read, other=other, how=how)


class Unmatched(ToolItem):
    """What a filtered queue leaves out: the downloads the app cannot match to a title."""

    count: int | None = Field(
        description="How many queued downloads the app cannot match to a title, none of them in "
        "this list; null when that could not be read"
    )
    note: str


async def unmatched(context: ToolContext, instance: str, app: str, what: str) -> Unmatched:
    """The count of downloads ``app`` cannot match to a ``what``, which a queue narrowed to one
    title never lists: ``unknownCount`` of ``queue/status`` (``QueueStatusController``: the entries
    of the in-memory queue with no series, movie or artist, read at ``develop``, 2026-12-24). It
    is never 0 unless the app said 0."""
    count: int | None = None
    try:
        answer = as_dict(await read(context, instance, "queue_status"), app.lower(), instance)
        count = whole(answer.get("unknownCount"))
    except (ServiceError, ToolError):
        count = None
    if count is None:
        note = (
            f"{app} may have downloads it can't match to a {what}: they aren't in this list, and "
            "how many could not be read. Read the queue without a filter to see them"
        )
    elif count == 0:
        note = f"{app} has no downloads it can't match to a {what}"
    else:
        noun = "download" if count == 1 else "downloads"
        verb = "isn't" if count == 1 else "aren't"
        note = (
            f"{count} {noun} that {app} can't match to a {what} {verb} in this list; read the "
            "queue without a filter to see them"
        )
    return Unmatched(count=count, note=note)


PARTIAL_NOTE: Final = (
    "The queue holds more than {rows} rows and this filter is applied here, not by {app}, so "
    "only the first {rows} rows were searched: there may be more for this title"
)


def quality(value: object) -> str | None:
    """The quality name of a queue or history record (``quality.quality.name``)."""
    if isinstance(value, dict) and isinstance(value.get("quality"), dict):
        return word(value["quality"].get("name"), max_length=60)
    return None


FILE_NAME_LENGTH: Final = 300
MAX_STORED_PATH: Final = 4096


def file_name(kind: str, value: object) -> str | None:
    """A stored file's name: the last part of its path (``relativePath``, else ``path``), never a
    folder. The whole path is masked first and its last part taken after, so a held value that a
    separator splits is hidden whole and no piece of it is left in the name. The name is text from
    the app (R4, R5) and takes the shared masker like any other. It has no separator, so the
    file-paths setting, which finds a path by its shape, leaves it as it is, as it leaves a name
    in ``tdarr_*``. The same last part is what ``tdarr_file`` takes (``file_name``)."""
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_STORED_PATH:
        return None
    parts = [part for part in re.split(r"[\\/]", masked_plain(value)) if part.strip()]
    return text(kind, "file.name", parts[-1], max_length=FILE_NAME_LENGTH) if parts else None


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


class ReadQueue(Paged):
    """A queue that MCParr reads in one request of at most ``QUEUE_ROWS`` rows: ``offset`` reaches
    only those, and the rest is asked for with the app's own filter (the queue's ``note`` says
    which)."""

    counts_offset_rows = True
    read_rows: int | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="How many rows of the queue MCParr read, which is as far as `offset` reaches; "
        "absent where it read them all",
    )

    def reach(self, arguments: ToolInput) -> int | None:
        return self.read_rows


class OffsetInput(PagedInput):
    pages_by = "offset"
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


def records_sorted(
    value: object,
    kind: str,
    instance: str,
    *,
    key: str,
    direction: str,
    unproven: list[bool] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """The records and total of a page (see :func:`records`), after checking the page's own
    ``sortKey`` and ``sortDirection``: Radarr replaces a sort key it does not know with another,
    saying so only in its answer, and a list read as newest first must be one. If either is
    stated, both must be, and right. If neither is, the rows' own dates must not run the wrong
    way; when they prove nothing (under two dates, or all equal) ``unproven`` gets a ``True``."""
    page = as_dict(value, kind, instance)
    got_key, got_direction = page.get("sortKey"), page.get("sortDirection")
    rows, total = records(page, kind, instance)
    if got_key is None and got_direction is None:
        dates = [d for row in rows if (d := moment(row.get(key)))]
        ordered = all(a >= b for a, b in itertools.pairwise(dates))
        if ordered and rows and unproven is not None and len(set(dates)) < 2:
            unproven.append(True)
    else:
        ordered = (
            isinstance(got_key, str)
            and isinstance(got_direction, str)
            and got_key.casefold() == key.casefold()
            and got_direction.casefold() == direction.casefold()
        )
    if not ordered:
        raise UnexpectedAnswer(
            f"{kind} instance {instance!r}: the list did not come sorted by {key}, {direction}, "
            "so it is not read as newest first"
        )
    return rows, total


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
        items = _dedupe([*items, *more])
    return items[skip : skip + limit], total


async def filtered_window(
    fetch: Callable[[int, int], Awaitable[Page]],
    keep: Callable[[dict[str, Any]], bool],
    offset: int,
    limit: int,
    *,
    shrink: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> Page:
    """``limit`` records from ``offset`` among those of a paged list that ``keep`` accepts, and how
    many it accepts, for a list the app can not filter itself. The whole list is read, in pages of
    :data:`SCAN_PAGE`, so one of more than :data:`MAX_SCAN` records is refused. A record seen on
    two pages (a list whose order moved between two requests) counts once, by its ``id``. ``shrink``
    cuts each record kept to what the caller reads, so a long list of large records (an album with
    its artist, about 17 KB) costs the memory of the small ones."""
    items, total = await fetch(1, SCAN_PAGE)
    if total > MAX_SCAN:
        raise TooLarge(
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
                matched.append(record if shrink is None else shrink(record))
        if len(items) < SCAN_PAGE or page * SCAN_PAGE >= total:
            break
        page += 1
        items, _ = await fetch(page, SCAN_PAGE)
    return matched[offset : offset + limit], len(matched)


def _dedupe(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``rows`` with a second sight of one ``id`` left out (a list that moved between two pages)."""
    seen: set[int] = set()
    kept: list[dict[str, Any]] = []
    for row in rows:
        identifier = row.get("id")
        if isinstance(identifier, int) and not isinstance(identifier, bool):
            if identifier in seen:
                continue
            seen.add(identifier)
        kept.append(row)
    return kept


async def history_window(
    fetch: Callable[[int, int], Awaitable[Page]],
    offset: int,
    limit: int,
    *,
    since: datetime | None,
    holds: Callable[[dict[str, Any]], bool] | None,
    cannot_filter: str,
) -> tuple[list[dict[str, Any]], int | None]:
    """One page of a history the app lists newest first, with the rows older than ``since``
    dropped, and the total where it is known. The total is the app's own when there is no
    ``since``; with one it is exact (``offset`` plus the rows kept) when the page reached a row
    older than ``since`` or the end of the list, and None otherwise: more rows may follow.
    ``holds`` says whether a row is of the title asked for: an app that does not know the
    parameter that filters by it answers for every title, and then ``cannot_filter`` is the
    error's message."""
    rows, total = await read_window(fetch, offset, limit)
    declare_indexers(rows)
    if holds is not None and not all(holds(row) for row in rows):
        raise UnexpectedAnswer(cannot_filter)
    if since is None:
        return rows, total
    kept: list[dict[str, Any]] = []
    older = False
    for row in rows:
        date = moment(row.get("date"))
        if date is not None and date < since:
            older = True
            break
        kept.append(row)
    if not kept and offset > 0:
        # Nothing to count from: rows before this offset are not read, and the list may end
        # before it or hold fewer matches than it.
        return kept, None
    if older or offset + len(rows) >= total:
        return kept, offset + len(kept)
    return kept, None


# --- storage: the disks an app sees and its root folders ----------------------------------------

MAX_DISKS: Final = 64
MAX_PATHS: Final = 8
_UNITS: Final = ("B", "KiB", "MiB", "GiB", "TiB", "PiB")


def readable(size: float | None) -> str | None:
    """``size`` bytes in binary units with one decimal: ``3.2 TiB``."""
    if size is None:
        return None
    value = float(size)
    for unit in _UNITS[:-1]:
        if abs(value) < 1024:
            return f"{value:.0f} B" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} {_UNITS[-1]}"


class Space(ToolItem):
    """What a disk holds, by the plain numbers and in readable units."""

    size_bytes: float | None
    used_bytes: float | None
    free_bytes: float | None
    percent_used: float | None
    size: str | None
    used: str | None
    free: str | None


def _space(size: object, free: object) -> dict[str, Any]:
    total, available = number(size), number(free)
    used = max(total - available, 0.0) if total is not None and available is not None else None
    percent = min(round(used / total * 100, 1), 100.0) if used is not None and total else None
    return {
        "size_bytes": total,
        "used_bytes": used,
        "free_bytes": available,
        "percent_used": percent,
        "size": readable(total),
        "used": readable(used),
        "free": readable(available),
    }


class Disk(Space):
    """One file system. The app lists a mount point for each folder it sees, and several of them
    can be one file system: those rows have the same size and free space and are one disk here."""

    disk: int
    mounts: int
    paths: list[str]
    label: str | None
    holds_root_folder: bool


def _none(value: object) -> bool:
    return value is None


class RootFolder(ToolItem):
    """A root folder has a free space and, in Sonarr and Radarr, no size, so its disk, where it is
    on a disk the app lists, gives the size. An app that brings its own total (Lidarr's
    ``totalSpace``) gives ``size_bytes``, ``used_percent`` and ``size`` here, and the folder needs
    no disk; those three are left out of the result when there is none."""

    id: int | None
    path: str | None
    accessible: bool | None
    free_bytes: float | None
    free: str | None
    disk: int | None
    size_bytes: float | None = Field(default=None, exclude_if=_none)
    used_percent: float | None = Field(default=None, exclude_if=_none)
    size: str | None = Field(default=None, exclude_if=_none)


class Storage(ToolOutput):
    instance: str
    disks: list[Disk]
    root_folders: list[RootFolder]
    root_folders_total: int
    truncated: bool
    note: str | None

    def _percent(self, disk: Disk) -> str:
        return "?" if disk.percent_used is None else f"{disk.percent_used}%"

    def _disk_line(self, d: Disk) -> str:
        where = ", ".join(d.paths)
        if d.mounts > 1:
            where = f"{d.mounts} folders on one file system: {where}"
        return (
            f"{self._percent(d)} used: disk {d.disk} ({where}), {d.used or '?'} used, "
            f"{d.free or '?'} free of {d.size or '?'}"
        )

    def _unknown(self, r: RootFolder) -> str | None:
        """What is not known of a root folder's place, or None when its free space is read."""
        if r.accessible is False:
            return f"root folder {r.id}: not accessible, or no answer in time"
        if r.free is None:
            return f"root folder {r.id}: no free space reported"
        return None

    def first_line(self) -> str:
        """What the app reports for the root folders' own free space, which is a fact, lowest
        first, and a folder without an answer before all of them. A disk's figures are added only
        to a folder the disk was matched to by path and by free space; else its size is not
        known. At most three folders are named, and the rest counted."""
        parts: list[str] = []
        known = [r for r in self.root_folders if self._unknown(r) is None]
        unknown = [u for r in self.root_folders if (u := self._unknown(r)) is not None]
        named_unknown = unknown[:3]
        parts.extend(named_unknown)
        named_known = known[: 3 - len(named_unknown)]
        for r in named_known:
            disk = next((d for d in self.disks if d.disk == r.disk), None)
            if r.size is not None:
                parts.append(
                    f"root folder {r.id} has {r.free} free ({r.used_percent}% used of {r.size})"
                )
            elif disk is None:
                parts.append(f"root folder {r.id} has {r.free} free, its size is not known")
            else:
                parts.append(
                    f"root folder {r.id} has {r.free} free, on disk {disk.disk} "
                    f"({self._percent(disk)} used of {disk.size or '?'})"
                )
        if more := len(unknown) - len(named_unknown):
            parts.append(f"and {more} more with no answer")
        if more := len(known) - len(named_known):
            parts.append(f"and {more} more {noun(more, 'root folder')}, with more free space")
        if more := self.root_folders_total - len(self.root_folders):
            parts.append(f"and {more} more {noun(more, 'root folder')} not shown")
        if not known:
            none = "no root folder is listed; " if not self.root_folders else ""
            if self.disks:
                top = self.disks[0]
                parts.append(
                    f"{none}the disk that holds the media is not known; the fullest disk is "
                    f"{self._percent(top)} used (disk {top.disk})"
                )
            else:
                parts.append(f"{none}no disks listed")
        return f"{self.instance}: " + "; ".join(parts)

    def text(self) -> str:
        lines = [self.first_line()]
        if self.note:
            lines.append(self.note)
        lines.extend(self._sentences()[:1])
        lines.extend(self._disk_line(d) for d in self.disks)
        for r in self.root_folders:
            state = (
                "not accessible, or no answer in time"
                if r.accessible is False
                else f"{r.free or '?'} free"
            )
            where = f" on disk {r.disk}" if r.disk is not None else ""
            lines.append(f"root folder {r.id} {r.path or ''}{where}: {state}".replace("  ", " "))
        lines.extend(self._sentences()[1:])
        return "\n".join(lines)

    def _sentences(self) -> list[str]:
        said = [
            "Figures are what the app sees for the disk its folders are on, also over a network "
            "share where it lists one, and say nothing of snapshots or a recycle bin behind it. "
            "Another app on the same disk shows the same figures: do not add them up."
        ]
        if self.truncated:
            said.append(f"Only the first {MAX_DISKS} of each list are shown.")
        return said

    def own_notes(self) -> list[str]:
        return self._sentences()


_WINDOWS: Final = re.compile(r"^(?:[A-Za-z]:[\\/]|[A-Za-z]:$|\\\\)")


def _folder(path: str) -> str:
    """``path`` with one kind of separator and none at its end, its case as it is."""
    return path.replace("\\", "/").rstrip("/")


def _holds(mount: str, path: str) -> bool:
    """Whether ``path`` is the mount point or inside it, at a separator. A Windows path (a drive
    letter or a share) is compared without regard to case; any other, with it."""
    root, folder = _folder(mount), _folder(path)
    if _WINDOWS.match(mount) or _WINDOWS.match(path):
        root, folder = root.casefold(), folder.casefold()
    return folder == root or folder.startswith(root + "/")


def _sized(folder: RootFolder, total: object) -> RootFolder:
    """``folder`` with the size its own app reported. A total that is missing, 0 or smaller than
    the free space counts for nothing: the folder then has no size of its own."""
    size, free = number(total), folder.free_bytes
    if size is None or free is None or size <= 0 or size < free:
        return folder
    used = size - free
    return folder.model_copy(
        update={
            "size_bytes": size,
            "used_percent": min(round(used / size * 100, 1), 100.0),
            "size": readable(size),
        }
    )


async def read_storage(
    context: ToolContext, kind: str, arguments: InstanceInput, *, unlisted: str
) -> Storage:
    """The ``diskspace`` and ``rootfolder`` requests, projected. A root folder's unmapped folders,
    which the app lists beside it, are never read. Rows of one size and free space are one disk,
    numbered in the order the app lists them, so two disks can be told apart when their paths are
    hidden. The disks that hold a root folder come first, each group fullest first; a root folder
    is on the disk of the longest mount point that holds it (and not on ``/`` where the free space
    differs). ``unlisted`` is the ``note`` of an answer with a root folder that is on no listed disk
    and has no size of its own; any other answer has none."""
    instance = choose_instance(context, kind, arguments.instance)
    rows = read_rows(await read(context, instance, "diskspace"), kind, instance, "path")
    folders = read_rows(await read(context, instance, "rootfolder"), kind, instance, "path")
    groups: list[list[dict[str, Any]]] = []
    where: dict[tuple[float, float], int] = {}
    for row in rows:
        size, free = number(row.get("totalSpace")), number(row.get("freeSpace"))
        key = (size, free) if size is not None and free is not None else None
        if key is not None and key in where:
            groups[where[key]].append(row)
            continue
        if key is not None:
            where[key] = len(groups)
        groups.append([row])
    roots: list[tuple[dict[str, Any], int | None]] = []
    for entry in folders:
        path, free = entry.get("path"), number(entry.get("freeSpace"))
        best: tuple[int, int] | None = None
        for index, group in enumerate(groups):
            for row in group:
                mount = row.get("path")
                if isinstance(path, str) and isinstance(mount, str) and _holds(mount, path):
                    length = len(_folder(mount))
                    best = (length, index) if best is None or length > best[0] else best
        if best is not None:
            # A match by path alone is not believed: the disk's free space must be the folder's,
            # within 0.1 percent of the disk's size (a download between the two reads).
            first = groups[best[1]][0]
            size, held = number(first.get("totalSpace")), number(first.get("freeSpace"))
            close = (
                free is not None and held is not None and abs(held - free) <= 0.001 * (size or 0.0)
            )
            if not close:
                best = None
        roots.append((entry, None if best is None else best[1]))
    holding = {index for _, index in roots if index is not None}
    disks = [
        Disk(
            disk=index + 1,
            mounts=len(group),
            paths=[
                shown
                for row in group[:MAX_PATHS]
                if (shown := text(kind, "disk.path", row.get("path"), max_length=200)) is not None
            ],
            label=next(
                (
                    shown
                    for row in group
                    if (shown := text(kind, "disk.label", row.get("label"), max_length=80))
                ),
                None,
            ),
            holds_root_folder=index in holding,
            **_space(group[0].get("totalSpace"), group[0].get("freeSpace")),
        )
        for index, group in enumerate(groups[:MAX_DISKS])
    ]
    disks.sort(
        key=lambda d: (
            not d.holds_root_folder,
            -(-1.0 if d.percent_used is None else d.percent_used),
            d.disk,
        )
    )
    pairs = [
        (
            _sized(
                RootFolder(
                    id=whole(entry.get("id")),
                    path=text(kind, "rootfolder.path", entry.get("path"), max_length=200),
                    accessible=flag(entry.get("accessible")),
                    free_bytes=number(entry.get("freeSpace")),
                    free=readable(number(entry.get("freeSpace"))),
                    disk=None if index is None or index >= MAX_DISKS else index + 1,
                ),
                entry.get("totalSpace"),
            ),
            index is None,
        )
        for entry, index in roots
    ]
    built = [folder for folder, _ in pairs]
    # The folders that no disk the app lists holds. A folder on a listed disk beyond the limit of
    # disks shown has no ``disk`` either, and is not one of these.
    on_none = {id(folder) for folder, none in pairs if none}
    # Those without an answer first, then the least free space, so that the fullest are among the
    # first few and are never cut off by the limit.
    built.sort(
        key=lambda r: (
            not (r.accessible is False or r.free_bytes is None),
            0.0 if r.free_bytes is None else r.free_bytes,
            -1 if r.id is None else r.id,
        )
    )
    kept = built[:MAX_DISKS]
    # A folder that is on no listed disk, answered, with a free space and no size of its own
    # (Lidarr's ``totalSpace``): its size is not known. One that has its size, one that did not
    # answer, and one on a disk beyond the limit are not "unlisted".
    loose = any(
        id(r) in on_none and r.accessible is not False and r.free is not None and r.size is None
        for r in kept
    )
    return Storage(
        instance=instance,
        disks=disks,
        root_folders=kept,
        root_folders_total=len(built),
        truncated=len(groups) > MAX_DISKS or len(built) > MAX_DISKS,
        note=unlisted if loose else None,
    )

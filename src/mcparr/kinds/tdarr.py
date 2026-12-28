"""Tdarr (PRD sections 4 and 5): its nodes and their workers, and each library's queue and stats.

Tdarr's server is closed source. This module is grounded in Tdarr's own OpenAPI document for
``3.12.00`` (what the server serves at ``GET /api/v2/public/api-docs/json``, kept in
``OrellBuehler/tdarr-mcp``, MIT), Tdarr's documentation (docs.tdarr.io: API, authentication), and
two public clients read for facts only: Homarr's Tdarr integration (Apache-2.0) and
``homeylab/tdarr-exporter`` (MIT). Most of Tdarr's answers have no documented shape, so every
field is read leniently, and a field that is missing or of the wrong type is reported as unknown.

The API key goes in the ``x-api-key`` header. It is optional: authentication is on by default for
installs from ``3.00.00``, and can be turned off, when no key is needed. A key is not scoped: it
can call every endpoint, so only the request list keeps MCParr to reads (R1, R2).

- ``GET /api/v2/status``: the server's version. It needs no key, so the probe then sends
  ``GET /api/v2/get-nodes``, which does, to check the key.
- ``GET /api/v2/get-nodes``: the connected nodes, keyed by node id, each with its worker limits
  and its workers, its engine (``nodeEngine``; Tdarr 3.11.00 sends no node version, so ``version``
  is read from ``nodeVersion`` only if an older Tdarr sends it), and its schedule (worker limits
  by hour) and whether that is on. Tdarr lists
  only connected nodes: a node that is not listed is offline. Node addresses, the node's
  ``config`` and process ids are never read into a result, and of a worker's file only its name
  is kept.
- ``POST /api/v2/cruddb`` with ``data.collection`` pinned to ``LibrarySettingsJSONDB`` and
  ``data.mode`` to ``getAll``: the libraries, of which only the id, the name, the Process Library
  setting and the schedule (the hours in which workers take its files) are kept; or with
  ``data.collection`` pinned to ``FileJSONDB``, ``data.mode`` to ``getById`` and only
  ``data.docID`` free: one file's record, by its path (``tdarr_file``, and the check that a
  suspect's file is still there). No other collection or mode can be sent: ``cruddb`` also
  inserts, updates and removes, and other collections hold users, API keys and settings.
- ``POST /api/v2/cruddb`` with ``data.collection`` pinned to ``SettingsGlobalJSONDB``,
  ``data.mode`` to ``getById`` and ``data.docID`` to ``globalsettings``: the server's settings,
  of which only ``pauseAllNodes`` (Pause all nodes) is read (#643). Tdarr's developer gives the
  request and the field in https://github.com/HaveAGitGat/Tdarr/issues/1247. It is not copied to
  the nodes: their ``nodePaused`` stays false while all are paused.
- ``POST /api/v2/search-db`` with ``data.string`` free and ``data.greaterThanGB`` and
  ``data.lessThanGB`` pinned (0 and 10000, the bounds Tdarr's own clients send): a search of the
  file database by the text of a path, in the ``3.12.00`` document ("For searching the file
  database", marked old, with the status tables as its newer form, which hold no search over every
  file). It is the only search over all files, and its description is that it only reads. Its
  answer is an array of whole file records, so ``tdarr_file`` sends only the longest plain run of a
  name, and keeps the records whose own last part is that name or has its stem (#498).
- ``POST /api/v2/stats/get-pies`` with ``data.libraryId`` (since ``2.24.01``): one library's file
  counts by transcode and health-check status, codec, container and resolution. Tdarr lists only
  the categories that hold at least one file.
- ``POST /api/v2/client/status-tables`` with ``data.opts.table`` pinned to ``table3`` (transcode
  error or cancelled) or ``table6`` (health-check error or cancelled), ``data.start`` to 0,
  ``data.filters`` and ``data.sorts`` to empty arrays, and only ``data.pageSize`` free: the files
  whose last transcode or health check failed, in Tdarr's order. The same endpoint rewrites every
  file record when its ``opts`` hold ``setAll`` and ``updatedObj``, and another ``clientType``
  in its path can act on workers, so both are pinned.
- ``POST /api/v2/client/status-tables`` with ``data.opts.table`` pinned to ``table5`` (health
  check passed), ``data.sorts`` pinned to exactly ``[{"id": "lastHealthCheckDate", "desc":
  true}]``, ``data.filters`` to an empty array, and only ``data.start`` and ``data.pageSize``
  free: the healthy files, newest check first, for ``tdarr_missing_video``.
- ``POST /api/v2/list-footprintId-reports`` with ``data.footprintId``: the file names of one file's
  job reports, ``<footprint>()<version>()<kind>()<jobId>()<start>.txt`` (as Tdarr's own plugins
  read them, ``Tdarr_Plugins``). ``GET /api/v2/job-reports/{jobId}`` (in the ``3.12.00``
  document): one report's text, and its job record (outcome, start and end).

Tdarr's release log (https://tdarr.io/download) says 3.10.00 added an "Error Reason" column to
the two tables, and a 3.11 install's rows keep it as ``transcodeErrorReason`` (``table3``) and
``healthCheckErrorReason`` (``table6``): a failure's error is that reason when the row has one.
Else it is the last line of its latest report of the check that failed (or its latest report, when
no report's name gives a check) that names the reason: Tdarr's lines that only point elsewhere or
name the file do not count when a line that names the reason stands above them (#442). None when
that job succeeded or its outcome is ``Not required``, or the file has no report of that check.
Flow names are not read: they are in ``FlowsJSONDB``, beside each flow plugin's inputs, which
can hold another app's API key.

A file being transcoded or health-checked keeps its ``Queued`` status, and no answer says which
library a worker's file is in, so the queue reports processing per instance, from the workers.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import unicodedata
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from functools import cache
from typing import Annotated, Any, Final, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

import anyio
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator, model_validator

from mcparr import left_out
from mcparr.config import KindSchema
from mcparr.kinds.base import Probe, ServiceKind, clean_version
from mcparr.kinds.common import (
    MESSAGE_LENGTH,
    InstanceInput,
    as_app_dict,
    as_dict,
    as_list,
    choose_instance,
    flag,
    get_json,
    masked_plain,
    number,
    plain_word,
    read_members,
    read_rows,
    stepped_text,
    text,
    unexpected,
    word,
)
from mcparr.kinds.servarr import MAX_OFFSET, OffsetInput
from mcparr.masking_policy import ValueKind
from mcparr.outbound.client import ResponseTooLarge, ServiceClient, ServiceError
from mcparr.outbound.rules import BodyKind, RequestList, RequestRule
from mcparr.safety.encoded import margin
from mcparr.safety.fence import _cut, fence, one_line
from mcparr.safety.masker import MARKERS, Span, _laid, held_masker, marked, merged
from mcparr.safety.redact import HELD_MARK, REDACTED, current_held
from mcparr.tools import fit
from mcparr.tools.registry import (
    FREE_TEXT,
    MAX_MEMORY_VALUE,
    MAX_STRING_LENGTH,
    BadArguments,
    NotFound,
    ToolContext,
    ToolError,
    ToolItem,
    ToolOutput,
    ToolSpec,
    UnexpectedAnswer,
)

KIND: Final = "tdarr"
_log = logging.getLogger(__name__)


@cache
def _known_zones() -> frozenset[str]:
    return frozenset(available_timezones())


def _zone_name(value: str | None) -> str | None:
    """An IANA time zone this system knows, such as ``America/Chicago`` (#268): spelled exactly as
    the time zone database names it, as a file system that ignores case would load another."""
    if value is None:
        return None
    try:
        if value not in _known_zones():
            raise ZoneInfoNotFoundError(value)
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise ValueError(
            "not a time zone this system knows: give an IANA name such as America/Chicago"
        ) from None
    return value


class Options(BaseModel):
    model_config = ConfigDict(extra="forbid")

    time_zone: Annotated[
        str | None,
        Field(
            min_length=1,
            max_length=64,
            pattern=r"^[A-Za-z0-9_+-]{1,32}(?:/[A-Za-z0-9_+-]{1,32}){0,2}$",
            title="Time zone",
            description=(
                "IANA name such as America/Chicago; the zone Tdarr's server clock uses. Without "
                "it, tdarr_queue and tdarr_nodes cannot tell which hour of a schedule is now"
            ),
        ),
        AfterValidator(_zone_name),
    ] = None


SCHEMA: Final = KindSchema(
    name=KIND,
    credential_parts=frozenset({"api_key"}),
    required_parts=frozenset(),
    options=Options,
)

REQUESTS: Final = RequestList(
    kind=KIND,
    rules=(
        RequestRule("status", "GET", "/api/v2/status"),
        RequestRule("nodes", "GET", "/api/v2/get-nodes"),
        RequestRule(
            "libraries",
            "POST",
            "/api/v2/cruddb",
            body=BodyKind.JSON,
            fixed_body={"data.collection": "LibrarySettingsJSONDB", "data.mode": "getAll"},
        ),
        RequestRule(
            "file",
            "POST",
            "/api/v2/cruddb",
            body=BodyKind.JSON,
            fixed_body={"data.collection": "FileJSONDB", "data.mode": "getById"},
            free_body=frozenset({"data.docID"}),
        ),
        # One record, pinned whole; only its pauseAllNodes is read (#643).
        RequestRule(
            "pause_all",
            "POST",
            "/api/v2/cruddb",
            body=BodyKind.JSON,
            fixed_body={
                "data.collection": "SettingsGlobalJSONDB",
                "data.mode": "getById",
                "data.docID": "globalsettings",
            },
        ),
        RequestRule(
            "search",
            "POST",
            "/api/v2/search-db",
            body=BodyKind.JSON,
            fixed_body={"data.greaterThanGB": 0, "data.lessThanGB": 10000},
            free_body=frozenset({"data.string"}),
        ),
        RequestRule(
            "pies",
            "POST",
            "/api/v2/stats/get-pies",
            body=BodyKind.JSON,
            free_body=frozenset({"data.libraryId"}),
        ),
        *(
            RequestRule(
                name,
                "POST",
                "/api/v2/client/status-tables",
                body=BodyKind.JSON,
                fixed_body={"data.start": 0, "data.opts.table": table},
                free_body=frozenset({"data.pageSize"}),
                empty_arrays=frozenset({"data.filters", "data.sorts"}),
            )
            for name, table in (("failed_transcodes", "table3"), ("failed_health_checks", "table6"))
        ),
        # The healthy table (table5), newest health check first, a page at a time (#118).
        RequestRule(
            "healthy",
            "POST",
            "/api/v2/client/status-tables",
            body=BodyKind.JSON,
            fixed_body={"data.opts.table": "table5"},
            free_body=frozenset({"data.start", "data.pageSize"}),
            empty_arrays=frozenset({"data.filters"}),
            fixed_arrays={"data.sorts": ({"id": "lastHealthCheckDate", "desc": True},)},
        ),
        RequestRule(
            "reports",
            "POST",
            "/api/v2/list-footprintId-reports",
            body=BodyKind.JSON,
            free_body=frozenset({"data.footprintId"}),
        ),
        RequestRule("report", "GET", "/api/v2/job-reports/{job_id}"),
    ),
)

MAX_NODES: Final = 50
MAX_JOBS: Final = 64
MAX_LIBRARIES: Final = 50
MAX_CATEGORIES: Final = 50
MAX_FAILED: Final = 25
MAX_REPORTS: Final = 10
MAX_LINES: Final = 500
# Only the end of a long report is searched for an error, or returned.
MAX_SCANNED_LINES: Final = 5000
# The report lines of one tdarr_job result, in bytes of JSON: the server refuses a result over
# 256 KiB, and the rest of it (ten jobs, each with an error line of at most 500 characters) fits
# in what is left.
LINES_BUDGET: Final = fit.LINES_BUDGET
# tdarr_failed stops reading job reports this long before its call's deadline, so a slow Tdarr
# still returns the files it listed, with the reports not read counted as unavailable (#65).
REPORTS_MARGIN_SECONDS: Final = 10.0
# The longest the read of Pause all nodes may take: the rest of the answer is not held up for it.
PAUSE_SECONDS: Final = 10.0

WORKER_TYPES: Final = ("transcodecpu", "transcodegpu", "healthcheckcpu", "healthcheckgpu")

_ID: Final = re.compile(r"[A-Za-z0-9_-]{1,64}")
# A node's engine, a short tag such as "rust" (Tdarr 3.11.00): anything else is not reported.
_ENGINE: Final = re.compile(r"[a-z0-9-]{1,32}")
MAX_PATH: Final = 1024
MAX_PATH_ARGUMENT: Final = 200
# A file's path as Tdarr keys its record: from a root (/, a drive such as C:\ or C:/, or a network
# share \\server\share), with no control character (Unicode's Cc: C0, DEL and C1). Format
# characters (Cf) are taken: file names hold them (an emoji's zero-width joiner).
_ROOTED: Final = re.compile(r"(?:/|[A-Za-z]:[\\/]|\\\\)[^\x00-\x1f\x7f-\x9f]*")
_REPORT_NAME: Final = re.compile(
    r"(?P<footprint>[A-Za-z0-9_-]{1,64})\(\)[A-Za-z0-9._-]{1,40}\(\)(?P<kind>[A-Za-z0-9_-]{1,40})"
    r"\(\)(?P<job>[A-Za-z0-9_-]{1,64})\(\)(?P<start>[0-9]{1,16})\.txt"
)
_ERROR: Final = re.compile(r"\b(?:error|errors|failed|failure)\b", re.IGNORECASE)
_ETA: Final = re.compile(r"[0-9]{1,4}(?::[0-9]{2}){1,2}")
# What a report line can carry that docs/services.md rules out, reduced before it is returned:
# Tdarr's own file record, the job, node and worker that wrote the line, and folder paths.
_FILE_RECORD: Final = re.compile(r"fileVfileVersionLogJSONString:.*", re.DOTALL)
_RECORD_LEFT: Final = "[Tdarr's file record left out]"
# Every repeat is bounded, so a hostile line costs time linear in its length. This is read on a
# masked line (see _Report), so a name may hold a marker, which is written with brackets: one
# stands for a whole part of the name, and a name's own brackets still end it.
_MASKED: Final = r"\[REDACTED[^\[\]\n]{0,40}\]"
_NAME: Final = rf"(?:[^\[\]\n]|{_MASKED}){{0,128}}"
_WRITER: Final = re.compile(
    rf"(?:(?:(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{{1,64}}|{_MASKED}):)?"
    rf"Node\[{_NAME}\]:Worker\[{_NAME}\]:\s*"
)
# A masked run may take the name's end with it ("Node[token=" and a value as far as the next
# space): what is left of the name is dropped with it.
_NAMED: Final = re.compile(rf"\b(Node|Worker)\[(?:{_NAME}\]|[^\[\]\n]{{0,128}}{_MASKED}(?!\]))")
# The node or worker a job is sent to, which Tdarr names after the colon, to the line's end (#130).
_SENT_TO: Final = re.compile(r"(sending job to (?:Node relay|worker):).*", re.IGNORECASE)
# A node's configuration, which Tdarr writes as JSON near the start of a job: left out to the line's
# end, from the line's first "{" before it (or from "nodeName" when none comes before), once node
# names are blanked, so none of theirs is taken (#130).
_NODE_CONFIG: Final = '"nodeName"'
NODE_CONFIG_LEFT_OUT: Final = "[Tdarr's node configuration left out]"
# A flow function's source, which a flow's report writes as a JSON string under a "code" key that
# starts its line (#131): one that reads as source, starting with a comment or holding an escaped
# line break, is left out with the rest of its line. A "code" inside a line, as in an error
# object's {"code":"ECONNREFUSED"}, one that holds no escaped line break and starts with no
# comment, and one that is not a string, such as an exit code, are kept.
_FLOW_CODE: Final = re.compile(
    r'^(\s{0,64}"code"\s{0,8}:\s{0,8})"(?=//|/\*|(?:[^"\\\n]|\\[^n]){0,4096}\\n).*'
)
FLOW_CODE_LEFT_OUT: Final = "[a flow function's code left out]"
# A job record's status that says it succeeded ("Transcode success", "Success", "Successfully
# transcoded"): its error is none. Other words that start with "success" ("Successes") are not.
_CANCELLED: Final = re.compile(r"\bcancell?ed\b", re.IGNORECASE)
_SUCCEEDED: Final = re.compile(r"\bsuccess(?:ful(?:ly)?)?\b", re.IGNORECASE)
# ... unless the status anywhere negates it or names a failure ("Not successful", "No success",
# "Did not complete successfully", "Failed to transcode successfully").
_NOT_SUCCEEDED: Final = re.compile(
    r"\b(?:not?|never|fail(?:s|ed|ures?)?|errors?|cancell?ed)\b", re.IGNORECASE
)
# A job record's status that says the job had nothing to do: "Not required", Tdarr's outcome when
# a flow decides a file needs no transcode (#150). Its error is none too; only that whole status.
_NOT_REQUIRED: Final = re.compile(r"\s*not\s+required\s*", re.IGNORECASE)
# A path in double quotes may hold an apostrophe or an escaped character; in single quotes, not.
# An escaped quote never opens one, so no two attempts scan the same text: each stops at the next
# quote that is not escaped, which either closes it or opens the next.
_DOUBLE_QUOTED_PATH: Final = re.compile(r'(?<!\\)"((?:[A-Za-z]:)?[\\/](?:[^"\\\n]|\\.)*)"')
_SINGLE_QUOTED_PATH: Final = re.compile(r"'((?:[A-Za-z]:)?[\\/][^'\n]*)'")
# An unquoted path's folders: after a root (/, \, C:\ or C:/, a network \\server\ or //server/,
# or a \\?\ prefix), each part up to its separators, when a last part follows. A space ends it.
_FOLDERS: Final = re.compile(
    r"(?<![\w.:/\\-])(?:\\\\\?\\(?:[A-Za-z]:\\)?|[A-Za-z]:[\\/]|[\\/]{1,2})"
    r"(?:[^\s\\/\"<>]+[\\/]+)+(?=[^\s\\/\"<>])"
)
# A report line is cut to this before it is reduced; far more than the 500 characters returned.
MAX_LINE_CHARS: Final = 2048
# The most of a report's line that is shown.
REPORT_LINE_LENGTH: Final = 500
# Epoch times later than this are taken as milliseconds: in seconds it is the year 5138.
_MILLISECONDS: Final = 10**11
_EARLIEST: Final = datetime(2000, 1, 1, tzinfo=UTC).timestamp()
_LATEST: Final = datetime(2100, 1, 1, tzinfo=UTC).timestamp()


def headers(credentials: Mapping[str, str]) -> Mapping[str, str]:
    key = credentials.get("api_key")
    return {"x-api-key": key} if key else {}


async def probe(client: ServiceClient) -> Probe:
    status = as_app_dict(await get_json(client, "status"), KIND, client.instance, "version")
    as_dict(await get_json(client, "nodes"), KIND, client.instance)
    return Probe(version=clean_version(status.get("version")))


# --- projecting Tdarr's values


def _id(value: object) -> str | None:
    return value if isinstance(value, str) and _ID.fullmatch(value) else None


def _count(value: object) -> int | None:
    """A count, which some installs send as a float such as ``847.0``."""
    found = number(value)
    if found is None or found < 0 or found != math.floor(found) or found >= 2**53:
        return None
    return int(found)


def _seconds(value: object) -> float | None:
    """An epoch time in seconds or milliseconds (Tdarr's unit is not documented), in seconds."""
    found = number(value)
    if found is None:
        return None
    seconds = found / 1000 if found >= _MILLISECONDS else found
    return seconds if _EARLIEST <= seconds < _LATEST else None


def _iso(seconds: float | None) -> str | None:
    if seconds is None:
        return None
    return datetime.fromtimestamp(seconds, UTC).isoformat().replace("+00:00", "Z")


def _epoch(value: object) -> str | None:
    """An epoch time in seconds or milliseconds, as ISO 8601."""
    return _iso(_seconds(value))


def _percent(value: object) -> float | None:
    found = number(value)
    return None if found is None else round(min(max(found, 0.0), 100.0), 2)


def _obj(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


# A path's separators, as a worker's file path is split for its last part.
_SEPARATOR: Final = re.compile(r"[/\\]")
_NOT_SEPARATOR: Final = re.compile(r"[^/\\]")
# The markers a cut never splits.
_WHOLE: Final = MARKERS
# The most a file's name shows, as text() cuts any name.
_NAME_LENGTH: Final = 300


def _in_a_path(raw: str, place: int) -> bool:
    """Whether the words before ``place`` can be a folder's name with spaces in it: a separator is
    before them, and no colon or double quote after it, which end a path (``X-Api-Key: ``)."""
    last = max(raw.rfind("/", 0, place), raw.rfind("\\", 0, place))
    return last >= 0 and not any(sign in raw[last:place] for sign in ':"')


def _cuts_a_path(raw: str, shown: str) -> bool:
    """Whether ``shown``, ``raw`` masked, has a run that took a path's separator and starts inside
    a part, not at its start: a last part read from ``shown`` would run back into the part before
    the separator, a folder (#134). A folder's name can hold a space, so a run after one counts
    where a path goes on to it (see :func:`_in_a_path`); the value of a header does not, though it
    goes on to the line's end and takes a path with it. Where the runs of ``raw`` cannot be told,
    it does."""
    if "[REDACTED" not in shown or _SEPARATOR.search(raw) is None:
        return False
    laid = _laid(raw, shown)
    if laid is None:
        return True
    return any(
        start > 0
        and _NOT_SEPARATOR.match(raw[start - 1])
        and _SEPARATOR.search(raw, start, end)
        and (not raw[start - 1].isspace() or _in_a_path(raw, start))
        for start, end, _ in laid
    )


def _file_name(value: object) -> str | None:
    """The last part of a worker's file path: its folders are never reported. Each held value in
    the whole path is taken out first, so none a separator splits is left in the part kept (#134);
    the part is masked, and the step and the call's setting are laid over it."""
    if not isinstance(value, str):
        return None
    last = _last_part_marked(one_line(value))
    if not last:
        return None
    shown, cut = stepped_text(KIND, last, masked_plain(last), _NAME_LENGTH)
    return fence(KIND, "worker.file", shown, max_length=_NAME_LENGTH, whole=_WHOLE, cut=cut)


# --- schedules (#268, #293)
#
# A library's schedule is 168 hour slots, each named "<Day>:<HH>-<HH+1>" and on when "checked",
# listed from "Sun:00-01" to "Sat:23-00"; a node's is 24, each named "<HH>-<HH+1>" with a worker
# limit per type, used while the node's "scheduleEnabled" is on. The library's slot names were read
# from a Tdarr 3.11.00 install (#293): Thursday is "Thur", and a day's last slot ends at "00", as
# in "Sun:23-00", not "24". A node's last slot is taken to be "23-00" the same way, which is
# inferred, not seen: that install had no node schedule on. "Thu" and an end of "24", the names
# first assumed (#268), are taken too, as each still names one slot. A slot is found by its name,
# never by its place in the list, and a schedule not in exactly this shape is not reported, with a
# note saying which check failed. Tdarr reads the hours by its server's clock, whose time zone no
# read-only answer gives: it is the instance's time_zone option, and without it which hour is now
# is unknown. DAYS are the day names MCParr reports, not Tdarr's.

DAYS: Final = ("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat")
_SLOT_DAYS: Final = {day: index for index, day in enumerate(DAYS)} | {"Thur": 4}
_LIBRARY_SLOT: Final = re.compile(rf"({'|'.join(_SLOT_DAYS)}):([01][0-9]|2[0-3])-([0-9]{{2}})")
_NODE_SLOT: Final = re.compile(r"([01][0-9]|2[0-3])-([0-9]{2})")
# A slot's name in a note: a valid one is at most 10 characters ("Thur:23-00").
_SLOT_NAME_LENGTH: Final = 20
WEEK_HOURS: Final = 7 * 24
# Every zone's offset from UTC is a whole number of quarter hours, so an hour of the server's
# clock always starts at a quarter hour in UTC. A schedule that changes at all changes within a
# week, unless the hour it changes in is skipped when clocks go forward: then it is a week later,
# just under two weeks from now (a library off only Sunday 02:00-03:00 in Chicago, asked at 03:00
# the Sunday before 14 March 2027, next goes off on 21 March). Two weeks covers that.
_STEP: Final = timedelta(minutes=15)
_STEPS: Final = 14 * 24 * 4
LIBRARY_SCHEDULE_UNREADABLE: Final = (
    "Tdarr's schedule for this library is missing or not in the expected shape, so it is not "
    "reported"
)
NODE_SCHEDULE_UNREADABLE: Final = (
    "Tdarr's schedule for this node is missing or not in the expected shape, so it is not reported"
)
NODE_ZONE_UNKNOWN: Final = (
    "which hour of each schedule is now is unknown until the instance's time_zone is set"
)
NODE_SCHEDULE_UNKNOWN: Final = "Tdarr did not say whether this node's schedule is on"
PROCESS_LIBRARY_UNKNOWN: Final = "Tdarr did not say whether Process Library is on for this library"
ZONE_UNKNOWN: Final = "whether this hour is on is unknown until the instance's time_zone is set"


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class Clock:
    """Now, and the zone of Tdarr's server clock when the instance's options give one."""

    now: datetime
    zone: ZoneInfo | None

    @property
    def zone_name(self) -> str | None:
        return None if self.zone is None else self.zone.key

    def next_change[T](self, key: Callable[[datetime], T]) -> tuple[datetime, T] | None:
        """The first time, by the server's clock, when ``key`` of that time differs from now's,
        and its ``key`` then; None when it does not within two weeks, or the zone is unknown.
        """
        if self.zone is None:
            return None
        current = key(self.now.astimezone(self.zone))
        moment = self.now.replace(minute=self.now.minute // 15 * 15, second=0, microsecond=0)
        for _ in range(_STEPS):
            moment += _STEP
            local = moment.astimezone(self.zone)
            if (found := key(local)) != current:
                return local, found
        return None


def _clock(context: ToolContext, instance: str) -> Clock:
    options = context.options(instance)
    zone = options.time_zone if isinstance(options, Options) else None
    return Clock(now=_now(), zone=None if zone is None else ZoneInfo(zone))


def _week_slot(local: datetime) -> int:
    """A time's slot in a library's schedule: 0 is Sunday 00:00-01:00, as Tdarr's list starts."""
    return (local.weekday() + 1) % 7 * 24 + local.hour


def _hours(start: int, end: int) -> str:
    return f"{start:02d}:00-{end:02d}:00"


def _day_time(local: datetime) -> str:
    return f"{DAYS[(local.weekday() + 1) % 7]} {local:%H:%M}"


def _slot_hour(start: str, end: str) -> int | None:
    """A slot's hour, when it ends the hour after it starts: hour 23 ends at 00 or 24."""
    hour = int(start)
    return hour if int(end) == hour + 1 or (hour == 23 and end == "00") else None


def _slot_name(field: str, name: str) -> str:
    """A slot's name from Tdarr, for a note: untrusted, so short, redacted and fenced (R4, R5)."""
    # Only a name that is not empty is given, so text() never gives None here.
    return text(KIND, field, name, max_length=_SLOT_NAME_LENGTH) or fence(KIND, field, "")


def _unreadable(lead: str, why: str) -> str:
    return f"{lead}: {why}"


def _slot_list(value: object, count: int) -> list[object] | str:
    """A schedule's list of slots, or which check it failed."""
    if value is None:
        return "it is missing"
    if not isinstance(value, list):
        return "it is not a list"
    if len(value) != count:
        return f"it has {len(value)} slots, not {count}"
    return value


def _library_slots(value: object) -> tuple[bool, ...] | str:
    """A library's 168 slots, on or off, from Sunday 00:00; unless every slot is named once,
    which check failed, holding no value from the schedule but fenced slot names."""
    entries = _slot_list(value, WEEK_HOURS)
    if isinstance(entries, str):
        return entries
    slots: dict[int, bool] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            return "a slot is not an object"
        name = entry.get("_id")
        if not isinstance(name, str) or name == "":
            return "a slot's name is missing or not text"
        found = _LIBRARY_SLOT.fullmatch(name)
        hour = None if found is None else _slot_hour(found[2], found[3])
        if found is None or hour is None:
            return (
                f"a slot is named {_slot_name('library.slot', name)}, which is not a day and hour"
            )
        index = _SLOT_DAYS[found[1]] * 24 + hour
        if index in slots:
            return f"slot {_slot_name('library.slot', name)} appears twice"
        checked = entry.get("checked")
        if not isinstance(checked, bool):
            return f"the checked of slot {_slot_name('library.slot', name)} is not true or false"
        slots[index] = checked
    return tuple(slots[index] for index in range(WEEK_HOURS))


def _off_ranges(day: tuple[bool, ...]) -> list[str]:
    """One day's hours that are off, as ranges such as 17:00-23:00."""
    ranges: list[str] = []
    hour = 0
    while hour < 24:
        if day[hour]:
            hour += 1
            continue
        end = hour
        while end < 24 and not day[end]:
            end += 1
        ranges.append(_hours(hour, end))
        hour = end
    return ranges


class LibrarySchedule(ToolItem):
    time_zone: str | None = Field(
        description="The instance's time_zone option, the zone of Tdarr's server clock; null "
        "when it is not set, and then which hour is now is unknown"
    )
    off_slots: int = Field(
        description="How many of the week's 168 hours are outside this library's schedule: in "
        "them Tdarr's workers take none of its files"
    )
    off_hours: list[str] = Field(
        description="Those hours by Tdarr's server clock, as each day's ranges, such as "
        "Mon 17:00-23:00"
    )
    every_day: list[str] | None = Field(
        description="The off ranges, such as 17:00-23:00, when every day has the same ones; "
        "otherwise null"
    )
    on_now: bool | None = Field(
        description="Whether this hour is in the schedule; null when the time zone is unknown"
    )
    slot_now: str | None = Field(
        description="This hour by Tdarr's server clock, such as Mon 17:00-18:00; null when the "
        "time zone is unknown"
    )
    next_change: str | None = Field(
        description="When on_now next flips, by Tdarr's server clock (ISO 8601 with its offset); "
        "null when it never does or the time zone is unknown"
    )
    next_change_utc: str | None = Field(description="The same time in UTC")


def _library_schedule(slots: tuple[bool, ...], clock: Clock) -> LibrarySchedule:
    days = [_off_ranges(slots[day * 24 : day * 24 + 24]) for day in range(7)]
    on_now = slot_now = None
    change = None
    if clock.zone is not None:
        local = clock.now.astimezone(clock.zone)
        on_now = slots[_week_slot(local)]
        slot_now = f"{DAYS[_week_slot(local) // 24]} {_hours(local.hour, local.hour + 1)}"
        if len(set(slots)) > 1:
            change = clock.next_change(lambda moment: slots[_week_slot(moment)])
    return LibrarySchedule(
        time_zone=clock.zone_name,
        off_slots=slots.count(False),
        off_hours=[f"{DAYS[day]} {hours}" for day in range(7) for hours in days[day]],
        every_day=days[0] if all(day == days[0] for day in days) else None,
        on_now=on_now,
        slot_now=slot_now,
        next_change=None if change is None else change[0].isoformat(),
        next_change_utc=None if change is None else _iso(change[0].timestamp()),
    )


def _schedule_text(schedule: LibrarySchedule | None, note: str | None) -> str:
    """A library's schedule, for its line in the queue's text."""
    if schedule is None:
        return "; schedule not readable" if note else ""
    if schedule.off_slots == 0:
        return "; schedule always on"
    if schedule.off_slots == WEEK_HOURS:
        return "; outside its schedule all week"
    if schedule.every_day is not None:
        off = f"{', '.join(schedule.every_day)} every day"
    else:
        off = ", ".join(schedule.off_hours)
    if schedule.on_now is None:
        return f"; schedule off {off}"
    state = "in its schedule now" if schedule.on_now else "outside its schedule now"
    if schedule.next_change is not None and schedule.next_change_utc is not None:
        local = datetime.fromisoformat(schedule.next_change)
        utc = datetime.fromisoformat(schedule.next_change_utc)
        state += f" until {_day_time(local)} ({_day_time(utc)} UTC)"
    return f"; {state}; schedule off {off}"


class WorkerLimit(ToolItem):
    type: str = Field(description="transcodecpu, transcodegpu, healthcheckcpu or healthcheckgpu")
    limit: int


class ScheduleBlock(ToolItem):
    hours: str = Field(description="Hours by Tdarr's server clock, such as 17:00-23:00")
    limits: list[WorkerLimit]


class NodeSchedule(ToolItem):
    time_zone: str | None = Field(
        description="The instance's time_zone option, the zone of Tdarr's server clock; null "
        "when it is not set, and then which hour is now is unknown"
    )
    blocks: list[ScheduleBlock] = Field(
        description="The schedule's worker limits through the day, hours with the same limits "
        "together"
    )
    slot_now: str | None = Field(
        description="This hour by Tdarr's server clock, such as 17:00-18:00; null when the "
        "time zone is unknown"
    )
    limits_now: list[WorkerLimit] | None = Field(
        description="The schedule's limits for this hour; null when the time zone is unknown. "
        "Tdarr's current worker limits are in workers"
    )
    next_change: str | None = Field(
        description="When the schedule's limits next change, by Tdarr's server clock (ISO 8601 "
        "with its offset); null when they never do or the time zone is unknown"
    )
    next_change_utc: str | None = Field(description="The same time in UTC")
    limits_next: list[WorkerLimit] | None = Field(description="The limits from then")


type _Limits = tuple[int, ...]


def _node_slots(value: object) -> tuple[_Limits, ...] | str:
    """A node's 24 slots, each its limit per worker type (in WORKER_TYPES' order), from 00:00;
    unless every slot is named once with a limit for every type, which check failed, holding no
    value from the schedule but fenced slot names."""
    entries = _slot_list(value, 24)
    if isinstance(entries, str):
        return entries
    slots: dict[int, _Limits] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            return "a slot is not an object"
        name = entry.get("_id")
        if not isinstance(name, str) or name == "":
            return "a slot's name is missing or not text"
        found = _NODE_SLOT.fullmatch(name)
        hour = None if found is None else _slot_hour(found[1], found[2])
        if found is None or hour is None:
            return f"a slot is named {_slot_name('node.slot', name)}, which is not an hour"
        if hour in slots:
            return f"slot {_slot_name('node.slot', name)} appears twice"
        limits = tuple(_count(entry.get(kind)) for kind in WORKER_TYPES)
        if None in limits:
            return (
                f"a worker limit of slot {_slot_name('node.slot', name)} is missing or not a "
                "whole number"
            )
        slots[hour] = tuple(limit for limit in limits if limit is not None)
    return tuple(slots[hour] for hour in range(24))


def _limits(limits: _Limits) -> list[WorkerLimit]:
    return [
        WorkerLimit(type=kind, limit=limit)
        for kind, limit in zip(WORKER_TYPES, limits, strict=True)
    ]


def _node_schedule(slots: tuple[_Limits, ...], clock: Clock) -> NodeSchedule:
    blocks: list[ScheduleBlock] = []
    start = 0
    for hour in range(1, 25):
        if hour == 24 or slots[hour] != slots[start]:
            blocks.append(ScheduleBlock(hours=_hours(start, hour), limits=_limits(slots[start])))
            start = hour
    slot_now = limits_now = None
    change = None
    if clock.zone is not None:
        hour = clock.now.astimezone(clock.zone).hour
        slot_now = _hours(hour, hour + 1)
        limits_now = _limits(slots[hour])
        if len(set(slots)) > 1:
            change = clock.next_change(lambda moment: slots[moment.hour])
    return NodeSchedule(
        time_zone=clock.zone_name,
        blocks=blocks,
        slot_now=slot_now,
        limits_now=limits_now,
        next_change=None if change is None else change[0].isoformat(),
        next_change_utc=None if change is None else _iso(change[0].timestamp()),
        limits_next=None if change is None else _limits(change[1]),
    )


def _limits_text(limits: list[WorkerLimit]) -> str:
    return ", ".join(f"{limit.type} {limit.limit}" for limit in limits)


def _node_schedule_text(
    enabled: bool | None, schedule: NodeSchedule | None, note: str | None
) -> list[str]:
    """A node's schedule, as a line under the node in the text: none when it is off."""
    if enabled is None:
        return ["  schedule unknown"] if note else []
    if not enabled:
        return []
    if schedule is None:
        return ["  schedule on, not readable"] if note else []
    if schedule.limits_now is None:
        return ["  schedule on"]
    line = (
        f"  schedule on: now ({schedule.slot_now} server time) {_limits_text(schedule.limits_now)}"
    )
    if schedule.next_change is not None and schedule.next_change_utc is not None:
        local = datetime.fromisoformat(schedule.next_change)
        utc = datetime.fromisoformat(schedule.next_change_utc)
        line += f", until {local:%H:%M} ({utc:%H:%M} UTC)"
    return [line]


# --- nodes


class WorkerCount(ToolItem):
    type: str = Field(description="transcodecpu, transcodegpu, healthcheckcpu or healthcheckgpu")
    limit: int | None = Field(description="How many workers of this type the node may run")
    active: int = Field(description="How many workers of this type are working now")


class Job(ToolItem):
    worker_type: str | None
    job_type: str | None = Field(description="transcode or healthcheck, as Tdarr reports it")
    job_id: str | None
    footprint_id: str | None = Field(description="The file's footprint id, for tdarr_job")
    status: str | None = Field(description="The worker's status, such as Transcoding")
    file: str | None = Field(description="The name of the file being worked on, without folders")
    percentage: float | None
    fps: float | None
    eta: str | None = Field(description="Time left, as Tdarr reports it (h:mm:ss)")
    started: str | None


class Node(ToolItem):
    node_id: str | None
    name: str | None
    version: str | None = Field(
        description="The node's version, only when Tdarr sends one: Tdarr 3.11 does not (see "
        "engine); the server's version is in stack_health"
    )
    engine: str | None = Field(
        description="The node's engine as Tdarr 3.11 reports it, such as rust; null when absent"
    )
    paused: bool | None = Field(
        description="The node's own pause switch. False does not mean the node takes work: see "
        "all_nodes_paused"
    )
    workers: list[WorkerCount]
    jobs: list[Job]
    jobs_truncated: bool
    schedule_enabled: bool | None = Field(
        description="Whether the node's schedule (its worker limits by hour) is on; null when "
        "Tdarr does not say, and then whether it is on is unknown (see schedule_note)"
    )
    schedule: NodeSchedule | None = Field(
        description="The node's schedule, while it is on; null when it is off, not known to be "
        "on, or not readable"
    )
    schedule_note: str | None = Field(
        description="Why the schedule is not reported: Tdarr does not say whether it is on, or "
        "it is on and not readable"
    )


ALL_PAUSED: Final = "All nodes are paused: Tdarr's Pause all nodes is on"
ALL_PAUSED_UNKNOWN: Final = "Whether Tdarr's Pause all nodes is on: unknown"
WORKER_NODES_PAUSED: Final = "Every node with workers is paused by its own switch"
WORKER_NODES_UNKNOWN: Final = "Whether every node with workers is paused by its own switch: unknown"
_ALL_PAUSED_FIELD: Final = (
    "Tdarr's Pause all nodes setting, which each node's paused does not show: true when it is on; "
    "null when unknown, which does not mean off"
)


def _all_paused_notes(all_paused: bool | None) -> list[str]:
    if all_paused is None:
        return [ALL_PAUSED_UNKNOWN]
    return [ALL_PAUSED] if all_paused else []


class Nodes(ToolOutput):
    """Tdarr lists only connected nodes, so every node here is online."""

    instance: str
    all_nodes_paused: bool | None = Field(description=_ALL_PAUSED_FIELD)
    nodes: list[Node]
    total: int
    truncated: bool

    def text(self) -> str:
        lines = [f"{self.instance}: {self.total} connected nodes"]
        for node in self.nodes:
            busy = ", ".join(
                f"{w.type} {w.active}/{'?' if w.limit is None else w.limit}" for w in node.workers
            )
            if self.all_nodes_paused:
                own = " and by its own switch" if node.paused else ""
                state = f" (paused by Pause all nodes{own})"
            else:
                state = " (paused)" if node.paused else ""
            about = (f", engine {node.engine}" if node.engine else "") + (
                f", version {node.version}" if node.version else ", version unknown"
            )
            lines.append(f"{node.name or node.node_id or 'node'}{state}{about}: {busy}")
            lines.extend(
                _node_schedule_text(node.schedule_enabled, node.schedule, node.schedule_note)
            )
            lines.extend(
                f"  {j.job_type or 'job'} {j.percentage}% {j.file or ''}" for j in node.jobs
            )
        lines.extend(self.own_notes())
        return "\n".join(lines)

    def own_notes(self) -> list[str]:
        notes = _all_paused_notes(self.all_nodes_paused)
        timed = [node.schedule for node in self.nodes if node.schedule is not None]
        if not timed:
            return notes
        zone = timed[0].time_zone
        return [
            *notes,
            f"Schedule times are Tdarr's server clock ({zone})"
            if zone
            else f"Schedule times are Tdarr's server clock: {NODE_ZONE_UNKNOWN}",
        ]


def _busy_workers(node: dict[str, Any]) -> list[dict[str, Any]]:
    """A node's workers that are working now: Tdarr lists idle ones too, marked ``idle``."""
    return [
        worker
        for worker in _obj(node.get("workers")).values()
        if isinstance(worker, dict) and worker.get("idle") is not True
    ]


def _job(worker: dict[str, Any]) -> Job:
    job = _obj(worker.get("job"))
    worker_type = worker.get("workerType")
    eta = worker.get("ETA")
    return Job(
        worker_type=worker_type if worker_type in WORKER_TYPES else None,
        job_type=word(job.get("type")),
        job_id=_id(job.get("jobId")),
        footprint_id=_id(job.get("footprintId")),
        status=word(worker.get("status"), max_length=60),
        file=_file_name(worker.get("file")),
        percentage=_percent(worker.get("percentage")),
        fps=number(worker.get("fps")),
        eta=eta if isinstance(eta, str) and _ETA.fullmatch(eta) else None,
        started=_epoch(job.get("start")),
    )


def _engine(value: object) -> str | None:
    return value if isinstance(value, str) and _ENGINE.fullmatch(value) else None


def _node(node: dict[str, Any], clock: Clock) -> Node:
    busy = _busy_workers(node)
    limits = _obj(node.get("workerLimits"))
    enabled = flag(node.get("scheduleEnabled"))
    slots = _node_slots(node.get("schedule")) if enabled else None
    unreadable = _unreadable(NODE_SCHEDULE_UNREADABLE, slots) if isinstance(slots, str) else None
    return Node(
        node_id=_id(node.get("_id")),
        name=text(KIND, "node.name", node.get("nodeName"), max_length=100),
        # Older Tdarr may send "nodeVersion"; its source is not confirmed. Tdarr 3.11.00 sends none.
        version=clean_version(node.get("nodeVersion")),
        engine=_engine(node.get("nodeEngine")),
        paused=flag(node.get("nodePaused")),
        workers=[
            WorkerCount(
                type=kind,
                limit=_count(limits.get(kind)),
                active=sum(1 for w in busy if w.get("workerType") == kind),
            )
            for kind in WORKER_TYPES
        ],
        jobs=[_job(w) for w in busy[:MAX_JOBS]],
        jobs_truncated=len(busy) > MAX_JOBS,
        schedule_enabled=enabled,
        schedule=_node_schedule(slots, clock) if isinstance(slots, tuple) else None,
        schedule_note=NODE_SCHEDULE_UNKNOWN if enabled is None else unreadable,
    )


# A node's record always holds its id and its name (``_id``, ``nodeName``): either one is read as
# the record of a node. Tdarr is closed source, so no other key is relied on (#540).
_NODE_KEYS: Final = ("_id", "nodeName")


async def _read_nodes(client: ServiceClient) -> list[dict[str, Any]]:
    return read_members(await get_json(client, "nodes"), KIND, client.instance, *_NODE_KEYS)


def _pause_all(value: object) -> bool | None:
    """``pauseAllNodes``: false is not paused; true, ``"manual"`` and ``"cache"`` are paused;
    anything else, a missing value too, is unknown. As read from a Tdarr 3.11.00 install, except
    ``"cache"``, which is from its page's code."""
    if value is False:
        return False
    return True if value is True or value in ("manual", "cache") else None


async def _read_pause_all(client: ServiceClient) -> bool | None:
    """Whether Pause all nodes is on; None when it cannot be read within
    :data:`PAUSE_SECONDS`, and then one log line says why, by the reason's type alone. The record
    holds other settings: nothing else of it leaves this function."""
    paused: bool | None = None
    reason = "TimeoutError"
    with anyio.move_on_after(PAUSE_SECONDS):
        try:
            answer = await get_json(client, "pause_all")
        except (ServiceError, UnexpectedAnswer) as error:
            reason = type(error).__name__
        else:
            paused = _pause_all(_obj(answer).get("pauseAllNodes"))
            reason = "no known value"
    if paused is None:
        _log.warning(
            "tdarr instance %s: Pause all nodes could not be read (%s)", client.instance, reason
        )
    return paused


async def nodes(context: ToolContext, arguments: InstanceInput) -> Nodes:
    instance = choose_instance(context, KIND, arguments.instance)
    client = context.client(instance)
    try:
        found = await _read_nodes(client)
        all_paused = await _read_pause_all(client)
    finally:
        await client.aclose()
    clock = _clock(context, instance)
    return Nodes(
        instance=instance,
        all_nodes_paused=all_paused,
        nodes=[_node(node, clock) for node in found[:MAX_NODES]],
        total=len(found),
        truncated=len(found) > MAX_NODES,
    )


# --- libraries and their pie stats


class LibraryInput(InstanceInput):
    narrows = ("library",)
    library: str | None = Field(
        default=None,
        max_length=MAX_STRING_LENGTH,
        description="One library to read, by its id or its name (case ignored), matched against "
        "Tdarr's stored libraries; every library when left out. An exact id is matched before "
        "any name. A name more than one library has is refused with their ids, so that one id "
        "can be given instead",
        json_schema_extra={FREE_TEXT: True},
    )


class Library(ToolItem):
    library_id: str
    name: str | None
    process_library: bool | None = None
    slots: tuple[bool, ...] | None = None
    schedule_note: str | None = None


def _library(library_id: str, entry: dict[str, Any]) -> Library:
    """A library's id, name, Process Library setting and schedule, of all its settings."""
    slots = _library_slots(entry.get("schedule"))
    return Library(
        library_id=library_id,
        name=text(KIND, "library.name", entry.get("name")),
        process_library=flag(entry.get("processLibrary")),
        slots=slots if isinstance(slots, tuple) else None,
        schedule_note=(
            _unreadable(LIBRARY_SCHEDULE_UNREADABLE, slots) if isinstance(slots, str) else None
        ),
    )


async def _libraries(client: ServiceClient, wanted: str | None) -> list[Library]:
    """The libraries to read: the one asked for, or all of them."""
    answer = read_rows(await get_json(client, "libraries"), KIND, client.instance, "_id")
    found: list[tuple[Library, object]] = []
    for entry in answer:
        if (library_id := _id(entry.get("_id"))) is None:
            left_out.note(1)
            continue
        found.append((_library(library_id, entry), entry.get("name")))
    if wanted is None:
        return [library for library, _ in found]
    by_id = [library for library, _ in found if library.library_id == wanted]
    if by_id:
        return by_id[:1]
    chosen = [
        library
        for library, raw in found
        if isinstance(raw, str) and raw.casefold() == wanted.casefold()
    ]
    if not chosen:
        raise NotFound(f"{KIND} instance {client.instance!r} has no library with that id or name")
    if len(chosen) > 1:
        ids = ", ".join(library.library_id for library in chosen[:MAX_LIBRARIES])
        more = ", ..." if len(chosen) > MAX_LIBRARIES else ""
        raise BadArguments(
            f"{KIND} instance {client.instance!r} has {len(chosen)} libraries with that name "
            f"(case ignored): give one of their ids instead: {ids}{more}"
        )
    return chosen


async def _pies(client: ServiceClient, library: Library) -> dict[str, Any]:
    answer = as_dict(
        await get_json(client, "pies", body={"data.libraryId": library.library_id}),
        KIND,
        client.instance,
    )
    return as_dict(answer.get("pieStats"), KIND, client.instance)


def _section(value: object, key: str) -> object:
    """A key of an object, its case ignored: clients disagree on ``healthcheck``'s spelling."""
    if not isinstance(value, dict):
        return None
    return next((item for name, item in value.items() if name.casefold() == key), None)


class Category(ToolItem):
    name: str = Field(description="A value as Tdarr reports it; other for one it does not name")
    files: int


def _categories(value: object) -> list[Category]:
    """Tdarr's ``[{name, value}]`` counts, largest first; a missing category means none."""
    counts: dict[str, int] = {}
    for entry in value if isinstance(value, list) else []:
        if not isinstance(entry, dict) or (files := _count(entry.get("value"))) is None:
            continue
        name = word(entry.get("name"), max_length=60) or "other"
        counts[name] = counts.get(name, 0) + files
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    kept, rest = ranked[:MAX_CATEGORIES], ranked[MAX_CATEGORIES:]
    if rest:
        merged = dict(kept)
        merged["other"] = merged.get("other", 0) + sum(files for _, files in rest)
        kept = sorted(merged.items(), key=lambda item: (-item[1], item[0]))
    return [Category(name=name, files=files) for name, files in kept]


class Read:
    """What one call read: each chosen library with its pie stats, and the connected nodes."""

    def __init__(self, instance: str) -> None:
        self.instance = instance
        self.chosen = 0
        self.stats: list[tuple[Library, dict[str, Any]]] = []
        self.nodes: list[dict[str, Any]] = []
        self.all_paused: bool | None = None


async def _read(context: ToolContext, arguments: LibraryInput, *, with_nodes: bool) -> Read:
    found = Read(choose_instance(context, KIND, arguments.instance))
    client = context.client(found.instance)
    try:
        chosen = await _libraries(client, arguments.library)
        found.chosen = len(chosen)
        for library in chosen[:MAX_LIBRARIES]:
            found.stats.append((library, await _pies(client, library)))
        if with_nodes:
            found.nodes = await _read_nodes(client)
            found.all_paused = await _read_pause_all(client)
    finally:
        await client.aclose()
    return found


# --- the queue


class Statuses(ToolItem):
    queued: int = Field(description="Files waiting, including those being worked on now")
    held: int
    error: int
    cancelled: int


class LibraryQueue(ToolItem):
    library_id: str
    name: str | None
    files: int | None
    transcode: Statuses
    health_check: Statuses
    process_library: bool | None = Field(
        description="Tdarr's Process Library setting: while it is off, Tdarr's workers take "
        "none of this library's files; null when Tdarr does not say (see process_library_note)"
    )
    process_library_note: str | None = Field(
        description="Why process_library is null: Tdarr did not say whether it is on"
    )
    schedule: LibrarySchedule | None = Field(
        description="The library's schedule: the hours in which Tdarr's workers take its files"
    )
    schedule_note: str | None = Field(description="Why the schedule is not reported")


class Processing(ToolItem):
    transcode: int
    health_check: int


class Queue(ToolOutput):
    instance: str
    libraries: list[LibraryQueue]
    processing: Processing = Field(
        description="Files being worked on now, on all connected nodes: Tdarr does not say "
        "which library a worker's file is in"
    )
    all_nodes_paused: bool | None = Field(description=_ALL_PAUSED_FIELD)
    worker_nodes_paused: bool | None = Field(
        description="True when every connected node with a worker limit above zero is paused by "
        "its own switch; false when one of them is not, or no node has such a limit; null when "
        "Tdarr does not say"
    )
    total: int
    truncated: bool

    def text(self) -> str:
        lines = [
            f"{self.instance}: {self.processing.transcode} transcoding, "
            f"{self.processing.health_check} health-checking now"
        ]
        lines.extend(
            f"{q.name or q.library_id}: transcode {q.transcode.queued} queued, "
            f"{q.transcode.error} failed; health check {q.health_check.queued} queued, "
            f"{q.health_check.error} failed"
            + {False: "; Process Library off", None: "; Process Library unknown"}.get(
                q.process_library, ""
            )
            + _schedule_text(q.schedule, q.schedule_note)
            for q in self.libraries
        )
        lines.extend(self.own_notes())
        return "\n".join(lines)

    def own_notes(self) -> list[str]:
        notes = _all_paused_notes(self.all_nodes_paused)
        if self.worker_nodes_paused:
            notes.append(WORKER_NODES_PAUSED)
        elif self.worker_nodes_paused is None and not self.all_nodes_paused:
            notes.append(WORKER_NODES_UNKNOWN)
        timed = [q.schedule for q in self.libraries if q.schedule and q.schedule.off_slots > 0]
        if not timed:
            return notes
        zone = timed[0].time_zone
        return [
            *notes,
            f"Schedule times are Tdarr's server clock ({zone})"
            if zone
            else f"Schedule times are Tdarr's server clock: {ZONE_UNKNOWN}",
        ]


_TRANSCODE_NAMES: Final = {
    "queued": "queued",
    "hold": "held",
    "transcode error": "error",
    "transcode cancelled": "cancelled",
    "cancelled": "cancelled",
}
_HEALTH_NAMES: Final = {
    "queued": "queued",
    "hold": "held",
    "error": "error",
    "cancelled": "cancelled",
}


def _statuses(value: object, names: Mapping[str, str]) -> Statuses:
    counts = {"queued": 0, "held": 0, "error": 0, "cancelled": 0}
    for entry in value if isinstance(value, list) else []:
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
            continue
        field = names.get(entry["name"].strip().casefold())
        files = _count(entry.get("value"))
        if field is not None and files is not None:
            counts[field] += files
    return Statuses(**counts)


def _processing(found: list[dict[str, Any]]) -> Processing:
    busy = [worker.get("workerType") for node in found for worker in _busy_workers(node)]
    return Processing(
        transcode=sum(1 for t in busy if t in ("transcodecpu", "transcodegpu")),
        health_check=sum(1 for t in busy if t in ("healthcheckcpu", "healthcheckgpu")),
    )


def _worker_nodes_paused(found: list[dict[str, Any]]) -> bool | None:
    """Whether every node that has workers is paused by its own switch; None when that cannot be
    told.

    A node with a worker limit above zero has workers. With none above zero, a limit that is
    missing or unreadable means it may have workers; only all four limits read as zero mean it has
    none. A missing type counts as unknown: no answer seen leaves one out, and the ``nodes.json``
    test data of ``homeylab/tdarr-exporter`` (read for facts only; not confirmed to be recorded)
    states all four, the zeros too. A node with any limit above zero is not affected."""
    has_workers = False
    may_have = False
    unknown = False
    for node in found:
        limits = [_count(_obj(node.get("workerLimits")).get(kind)) for kind in WORKER_TYPES]
        paused = flag(node.get("nodePaused"))
        if any(limits):
            if paused is False:
                return False
            has_workers = True
        elif None in limits:
            may_have = True
        else:
            continue
        unknown = unknown or not paused
    if unknown:
        return None
    if has_workers:
        return True
    return None if may_have else False


async def queue(context: ToolContext, arguments: LibraryInput) -> Queue:
    found = await _read(context, arguments, with_nodes=True)
    clock = _clock(context, found.instance)
    return Queue(
        instance=found.instance,
        libraries=[
            LibraryQueue(
                library_id=library.library_id,
                name=library.name,
                files=_count(pies.get("totalFiles")),
                transcode=_statuses(_section(pies.get("status"), "transcode"), _TRANSCODE_NAMES),
                health_check=_statuses(_section(pies.get("status"), "healthcheck"), _HEALTH_NAMES),
                process_library=library.process_library,
                process_library_note=(
                    PROCESS_LIBRARY_UNKNOWN if library.process_library is None else None
                ),
                schedule=None if library.slots is None else _library_schedule(library.slots, clock),
                schedule_note=library.schedule_note,
            )
            for library, pies in found.stats
        ],
        processing=_processing(found.nodes),
        all_nodes_paused=found.all_paused,
        worker_nodes_paused=_worker_nodes_paused(found.nodes),
        total=found.chosen,
        truncated=found.chosen > len(found.stats),
    )


# --- the stats


class LibraryStats(ToolItem):
    library_id: str
    name: str | None
    files: int | None
    transcodes: int | None = Field(description="Transcodes Tdarr has counted, deleted files too")
    health_checks: int | None = Field(description="Health checks Tdarr has counted")
    space_saved_gb: float | None = Field(description="Space transcoding has saved, in GB")
    transcode_status: list[Category] = Field(
        description="Files by their transcode decision, such as Transcode success or Not required"
    )
    health_check_status: list[Category]
    video_codecs: list[Category]
    video_containers: list[Category]
    video_resolutions: list[Category]
    audio_codecs: list[Category]
    audio_containers: list[Category]


class Stats(ToolOutput):
    instance: str
    libraries: list[LibraryStats]
    total: int
    truncated: bool

    def text(self) -> str:
        lines = [f"{self.instance}: {len(self.libraries)} of {self.total} libraries"]
        for s in self.libraries:
            codecs = ", ".join(f"{c.name} {c.files}" for c in s.video_codecs[:5])
            lines.append(f"{s.name or s.library_id}: {s.files} files; {codecs}")
        return "\n".join(lines)


def _library_stats(library: Library, pies: dict[str, Any]) -> LibraryStats:
    status, video, audio = pies.get("status"), pies.get("video"), pies.get("audio")
    return LibraryStats(
        library_id=library.library_id,
        name=library.name,
        files=_count(pies.get("totalFiles")),
        transcodes=_count(pies.get("totalTranscodeCount")),
        health_checks=_count(pies.get("totalHealthCheckCount")),
        space_saved_gb=number(pies.get("sizeDiff")),
        transcode_status=_categories(_section(status, "transcode")),
        health_check_status=_categories(_section(status, "healthcheck")),
        video_codecs=_categories(_section(video, "codecs")),
        video_containers=_categories(_section(video, "containers")),
        video_resolutions=_categories(_section(video, "resolutions")),
        audio_codecs=_categories(_section(audio, "codecs")),
        audio_containers=_categories(_section(audio, "containers")),
    )


async def stats(context: ToolContext, arguments: LibraryInput) -> Stats:
    found = await _read(context, arguments, with_nodes=False)
    return Stats(
        instance=found.instance,
        libraries=[_library_stats(library, pies) for library, pies in found.stats],
        total=found.chosen,
        truncated=found.chosen > len(found.stats),
    )


# --- job reports


@dataclass(frozen=True)
class ReportName:
    """One job report, as its file name gives it."""

    name: str
    kind: str
    job_id: str
    started: float | None


async def _report_names(client: ServiceClient, footprint: str) -> list[ReportName]:
    """One file's job reports, latest first; a name not in Tdarr's form, or of another file, is
    left out."""
    answer = as_list(
        await get_json(client, "reports", body={"data.footprintId": footprint}),
        KIND,
        client.instance,
    )
    found: list[ReportName] = []
    in_form = 0
    for name in answer:
        matched = _REPORT_NAME.fullmatch(name) if isinstance(name, str) else None
        in_form += matched is not None
        if matched is None or matched["footprint"] != footprint:
            continue
        found.append(
            ReportName(name, matched["kind"], matched["job"], _seconds(int(matched["start"])))
        )
    if answer and in_form == 0:  # no name is in Tdarr's form: not "no reports" (#540)
        raise unexpected(KIND, client.instance)
    left_out.note(len(answer) - in_form)
    return sorted(found, key=lambda r: r.started or 0.0, reverse=True)


async def _report(client: ServiceClient, job_id: str) -> dict[str, Any]:
    answer = await get_json(client, "report", path={"job_id": job_id})
    return as_dict(answer, KIND, client.instance)


def _last_part(path: str) -> str:
    """The last part of ``path``: a file's name, or a folder's own name."""
    parts = [part for part in re.split(r"[\\/]", path) if part]
    return parts[-1] if parts else ""


def _succeeded(outcome: str) -> bool:
    """Whether a job's status says it succeeded."""
    return _SUCCEEDED.search(outcome) is not None and _NOT_SUCCEEDED.search(outcome) is None


def _no_error(outcome: str | None) -> bool:
    """Whether a job's status says it succeeded or is ``Not required``: such a job has no error."""
    return outcome is not None and (
        _succeeded(outcome) or _NOT_REQUIRED.fullmatch(outcome) is not None
    )


# The most characters of report lines masked as one text.
_BLOCK_CHARS: Final = 60_000
# A report line that can hold what a tool looks for in it, as written: the masker only takes text
# out of a line, so a line without it is not looked at.
_AN_ERROR: Final = re.compile("error|fail|unknown|unrecognized", re.IGNORECASE)
# What a line must hold to name a reason: an error or a failure, or ffmpeg's words for a missing
# encoder, decoder or filter or an option it does not know ("Unknown encoder 'x'"), which say
# neither (#442). A reason in other words that says neither is not found.
_ERROR_WORDS: Final = re.compile(
    r"\b(?:error|errors|failed|failure)\b"
    r"|\bunknown (?:encoder|decoder|filter)\b|\bunrecognized option\b",
    re.IGNORECASE,
)
# The same without "failure", which ffmpeg's codecs write at the end of a chain of lines whose
# first says what went wrong ("error while decoding MB 17 16" ... "mmco: unref short failure"):
# a line that says only that is the answer where no other line names a reason, as before (#442).
_NAMES_A_REASON: Final = re.compile(
    r"\b(?:error|errors|failed)\b"
    r"|\bunknown (?:encoder|decoder|filter)\b|\bunrecognized option\b",
    re.IGNORECASE,
)
# A line gives way only if it is recognized as a whole, never because a piece of it looks like a
# count or a statistic: in doubt it stays a cause, as a closing line shown by mistake is a smaller
# harm than a cause lost (#442).
#
# A count of nothing is a complete clause, from the start of the line or after ``;``, ``,`` or
# ``(`` to the next of them, ``)`` or the end: ``0 decode errors``, ``0 errors``, ``errors=0``,
# ``Errors: 0``, ``no errors``, ``finished without any errors``. The rest of the line is judged as
# written, so ``Process exited with code 0 but failed to write output`` and ``0 frames decoded; 3
# decode errors`` are what they say. Every repeat is bounded, so a line costs time linear in its
# length.
_CLAUSE_END: Final = re.compile(r"([;,()])")
_WORD: Final = r"(?:(?!error|fail)[A-Za-z-]{1,20}\s+)"
_NOTHING: Final = re.compile(
    r"\s*(?:"
    r"0+\s+(?:[A-Za-z-]{1,20}\s+){0,2}errors?"
    r"|errors?\s*[=:]\s*0+"
    rf"|{_WORD}{{0,3}}(?:no|without(?:\s+any)?|zero)\s+{_WORD}{{0,2}}errors?"
    r")\s*\.?\s*",
    re.IGNORECASE,
)
# ffmpeg's and HandBrake's closing statistics, which name no reason when a line above says what
# failed, whatever number they hold (#442): a line that is one of these forms from end to end.
# From the sources, read for facts only: ffmpeg 4.4 to 8.0 (``fftools``: ``Input file #0 (x):``,
# ``Input stream #0:0 (video): N packets read (B bytes); N frames decoded; N decode errors``,
# ``Total: N packets (B bytes) demuxed``, ``Output stream ...: N frames encoded ...; N packets
# muxed (B bytes)``, ``video:NkB audio:NkB ... muxing overhead: N%``, ``Exiting normally,
# received signal N.``, the ``frame= ... size= ... time=`` progress line) and HandBrake
# (``Encode done!``, ``HandBrake has exited.``, ``libhb: work result = N``, ``Finished work at:``).
_N: Final = r"[0-9]{1,20}"
_COUNT: Final = (
    rf"(?:{_N} frames decoded(?: \({_N} samples\))?|{_N} packets read \({_N} bytes\)"
    rf"|{_N} decode errors|{_N} frames encoded(?: \(from {_N} frames decoded\))?"
    rf"|{_N} packets muxed(?: \({_N} bytes\))?|{_N} packets \({_N} bytes\) (?:de)?muxed)"
)
_STATISTICS: Final = re.compile(
    r"(?:[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:.]{1,16}Z\s+)?\s*(?:"
    rf"(?:(?:Input|Output) (?:file|stream) #{_N}(?::{_N})?(?: \([^\n]{{0,300}}\))?:|Total:)"
    rf"(?:\s*{_COUNT}(?:\s*;\s*{_COUNT})*\s*;?)?"
    rf"|{_COUNT}(?:\s*;\s*{_COUNT})*\s*;?"
    r"|video:\S{1,20} audio:\S{1,20}(?: subtitle:\S{1,20})?(?: other streams:\S{1,20})?"
    r"(?: global headers:\S{1,20})? muxing overhead: \S{1,20}"
    rf"|Exiting normally, received signal {_N}\."
    r"|frame=\s{0,16}[0-9]{1,20}(?:\s+[A-Za-z_]{1,20}=\s{0,16}\S{1,40}){1,20}"
    rf"|Encode done!|Rip done!|HandBrake has exited\.|libhb: work result = {_N}"
    r"|Finished work at: [^\n]{0,80}"
    r")\s*",
    re.IGNORECASE,
)


def _without_counts(text: str) -> str:
    """``text`` with each clause that is a count of nothing taken out (see :data:`_NOTHING`)."""
    parts = _CLAUSE_END.split(text)
    return "".join(
        " " if i % 2 == 0 and _NOTHING.fullmatch(part) is not None else part
        for i, part in enumerate(parts)
    )


def _says(pattern: re.Pattern[str], text: str) -> bool:
    """Whether ``text`` holds ``pattern``'s words, a count of nothing taken out first."""
    return pattern.search(_without_counts(text)) is not None


def _weak(text: str) -> bool:
    """Whether a line only points elsewhere, names the file, or is a closing statistic."""
    return _POINTS_ELSEWHERE.search(text) is not None or _STATISTICS.fullmatch(text) is not None


# A codec's own line in ffmpeg's log, ``[eac3 @ 0x55d0c4a8e000] error decoding the audio block``,
# and the address in it, which says nothing and is left out of the detail (#362).
_CODEC_LINE: Final = re.compile(r"\s{0,8}\[[A-Za-z0-9_,.:#-]{1,40} @ 0x[0-9A-Fa-f]{1,16}\]")
_ADDRESS: Final = re.compile(r" @ 0x[0-9A-Fa-f]{1,16}\]")
# A line that points elsewhere or names the file, which a line naming the reason above it beats
# (#442): Tdarr's "Check sections above" and "Error encountered when processing <file>", the
# line that says a check was detected, the plugin cycle's JSON, ffmpeg's own command line (its
# ``-v error`` is a setting), and Tdarr's step lines with nothing else in them (``[-error-]``,
# ``[Step W07] [C1] Worker [-error-]``, ``[Step W09] [-error-] Job end``).
_POINTS_ELSEWHERE: Final = re.compile(
    r"\bCheck sections above\b|\bError encountered when processing\b"
    r"|\bdetected when processing file\b|\bpluginCycleLogJSONString:"
    r"|\s-(?:v|loglevel)\s+(?:error|fatal|quiet|panic)\b"
    r"|\A(?:\s|\[-error-\]|\[Step [A-Za-z0-9]{1,4}\]|\[C[0-9]{1,3}\]|Worker|Job end"
    r"|[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:.]{1,16}Z)*\Z",
    re.IGNORECASE,
)
# A line with the word that says nothing: the heading ``Worker config [-error-]:`` with nothing
# after it, which Tdarr writes last for a job that a plugin failed, and a plugin's setting
# (``"error": true``) (#439).
_SAYS_NOTHING: Final = re.compile(
    r"\bWorker config \[-error-\]:?\s*\Z|\A\s*(?:\S+Z\s+)?\"error\":\s*(?:true|false),?\s*\Z",
    re.IGNORECASE,
)


def _may_name_an_error(raw: str) -> bool:
    return _says(_AN_ERROR, raw) and _SAYS_NOTHING.search(raw) is None


def _a_record(raw: str) -> bool:
    """Whether a line, as written, may hold an ffmpeg progress record."""
    return "frame=" in raw and "fps=" in raw


_HELD_UP_TEXT: Final = "Too many packets buffered for output stream"


def _left(line: str) -> str:
    """What :func:`_reduced` keeps of ``line``, once held values are removed."""
    line = _FILE_RECORD.sub(_RECORD_LEFT, line)
    line = _WRITER.sub("", line)
    line = _NAMED.sub(r"\1[]", line)
    named = line.find(_NODE_CONFIG)
    if named != -1:
        opened = line.find("{", 0, named)
        line = line[: opened if opened != -1 else named] + NODE_CONFIG_LEFT_OUT
    line = _FLOW_CODE.sub(rf"\1{FLOW_CODE_LEFT_OUT}", line)
    line = _SENT_TO.sub(r"\1", line)
    line = _DOUBLE_QUOTED_PATH.sub(lambda m: f'"{_last_part(m[1])}"', line)
    line = _SINGLE_QUOTED_PATH.sub(lambda m: f"'{_last_part(m[1])}'", line)
    return _FOLDERS.sub("", line)


# ffmpeg's progress line, as a health check or transcode writes it to the report:
# "frame= 8206 fps=593 q=-0.0 Lsize=N/A time=00:21:46.05 bitrate=N/A speed=94.3x". Each field is
# found on its own, with bounded patterns, so a line that repeats them costs no more than its
# length. A time with a seventh decimal, or a minute or second of 60, is not one.
_FRAMES: Final = re.compile(r"\bframe=\s{0,16}([0-9]{1,10})\b")
_RATE: Final = re.compile(r"\bfps=")
_TIME: Final = re.compile(
    r"\btime=\s{0,16}([0-9]{1,4}):([0-5][0-9]):([0-5][0-9](?:\.[0-9]{1,6})?)(?![0-9.])"
)
# ffmpeg's warning that a stream's packets piled up waiting for the output's other streams
# (fftools' pre-muxing queue). A progress record's frame= counts the first video stream's packets
# the muxer accepted while its time= is the furthest any stream reached, so with this warning a
# low frame count can be the check's own, not the file's (#174).
_HELD_UP: Final = re.compile(r"Too many packets buffered for output stream")


@dataclass(frozen=True)
class Decoded:
    """What the last ffmpeg progress line of a report says was decoded."""

    frames: int
    seconds: float | None
    # The report holds ffmpeg's warning that the check's output was held up (#174).
    held_up: bool = False

    @property
    def rate(self) -> float | None:
        if self.seconds is None or self.seconds <= 0:
            return None
        return round(self.frames / self.seconds, 2)


# What stands between two lines of a text masked as one: a line that ends in a key ("token=") would
# otherwise take the first word of the line after it as its value, and so hide what the reduction
# of that line looks for.
_BETWEEN: Final = "\n#\n"


def _masked_lines(lines: Sequence[str]) -> list[str]:
    """``lines``, none holding a line break, masked as one text with no last step: each line's
    masked text. Where the masker hides the text whole, or joins two of its lines, each half of
    ``lines`` is masked in turn, so that a line is hidden whole only where it is the text by
    itself."""
    plains = masked_plain(_BETWEEN.join(lines), lines=True).split(_BETWEEN)
    if len(plains) == len(lines):
        return plains
    if len(lines) == 1:
        return [REDACTED]
    half = len(lines) // 2
    return _masked_lines(lines[:half]) + _masked_lines(lines[half:])


class _Report:
    """The last :data:`MAX_SCANNED_LINES` lines of a job's report, each as the tool shows it, made
    when it is first asked for. A line is masked with the lines asked for with it, as one text, and
    then cut to :data:`MAX_LINE_CHARS` and reduced (see :func:`_left`): the masker sees all of a
    line before any of it is dropped, so a value the reduction would split is hidden whole. A line
    with nothing left is not one: it is left out and not counted (#133, #134, #300). Each line is
    kept in two forms: its answer, with no last step, from which every pick is made (the error
    line, the progress record), and the text shown, which has the step, the call's setting and the
    numbers laid over the answer, within :data:`REPORT_LINE_LENGTH` (#379)."""

    def __init__(self, report: dict[str, Any]) -> None:
        body = report.get("text")
        held = current_held()
        # A line is read as far past its cut as a held value's longest form, for the masker to see
        # a value that crosses the cut. Where the line is longer, the last characters read are
        # left out, as far as that form: a value that crosses where the reading stops.
        self._edge = margin(held) if held is not None and held.values else 0
        raw = body.splitlines()[-MAX_SCANNED_LINES:] if isinstance(body, str) else []
        limit = MAX_LINE_CHARS + self._edge
        self._cut = [len(line) > limit for line in raw]
        # Tdarr's file record is dropped before the masker reads the line, as a shape that the
        # record runs on from (an address glued to it) is not read as one otherwise.
        self._raw = [one_line(_FILE_RECORD.sub(_RECORD_LEFT, line[:limit])) for line in raw]
        self._answer: list[str | None] = [None] * len(raw)
        self._shown: list[str | None] = [None] * len(raw)
        self._cut_shown = [False] * len(raw)
        self._left_of_raw: dict[int, str] = {}
        # Where a line is hidden whole: what it said is not known, so no earlier line stands in.
        self._hidden: set[int] = set()

    def _fill(self, wanted: Sequence[int]) -> None:
        """Make the lines at ``wanted`` that are not made, in blocks of one text."""
        block: list[int] = []
        size = 0
        for i in wanted:
            if self._shown[i] is not None:
                continue
            if not self._raw[i].strip():
                self._answer[i] = self._shown[i] = ""
                continue
            if block and size + len(self._raw[i]) + 1 > _BLOCK_CHARS:
                self._read(block)
                block, size = [], 0
            block.append(i)
            size += len(self._raw[i]) + 1
        if block:
            self._read(block)

    def _read(self, block: Sequence[int]) -> None:
        for i, plain in zip(block, _masked_lines([self._raw[i] for i in block]), strict=True):
            raw = self._raw[i]
            left = self._left_of_raw[i] = _left(raw)
            if plain.strip() == REDACTED or (_cuts_a_path(raw, plain) and left != raw):
                self._answer[i] = self._shown[i] = REDACTED
                self._hidden.add(i)
                continue
            if self._cut[i]:
                plain = plain[: _cut(plain, max(0, len(plain) - self._edge), _WHOLE)]
            if len(plain) > MAX_LINE_CHARS:
                plain = plain[: _cut(plain, MAX_LINE_CHARS, _WHOLE)]
            answer = _left(plain).strip()
            self._answer[i] = answer
            self._shown[i] = ""
            if answer:
                # The step and the setting are laid over the answer, which is the line as the
                # reduction leaves it: ``left`` stands for the text it was made from.
                self._shown[i], self._cut_shown[i] = stepped_text(
                    KIND, left.strip(), answer, REPORT_LINE_LENGTH
                )
                self._cut_shown[i] = self._cut_shown[i] or self._cut[i]

    def prepare(self, wanted: int) -> None:
        """Make, in one text, the lines a job is most likely to show: the last ``wanted`` and one
        more, and the last few that may name an error or hold a progress record. Fewer texts are
        masked than when each is asked for in turn."""
        found: set[int] = set()
        for test, count in ((None, wanted + 1), (_may_name_an_error, 4), (_a_record, 4)):
            taken = 0
            for at in range(len(self._raw) - 1, -1, -1):
                if taken == count:
                    break
                raw = self._raw[at]
                if raw.strip() and (test is None or test(raw)):
                    found.add(at)
                    taken += 1
        self._fill(sorted(found))

    def line(self, i: int) -> str:
        """The line at ``i``, fenced as it is shown: it is one of :meth:`indexes`."""
        self._fill([i])
        return fence(
            KIND,
            "report.line",
            self._shown[i] or "",
            max_length=REPORT_LINE_LENGTH,
            cut=self._cut_shown[i],
        )

    def cost(self, i: int) -> int:
        """What the line at ``i`` costs in a result: what it costs shown, what it costs fenced
        with no last step, or before it is masked, whichever is most (see :func:`_job_report`)."""
        left = (
            self._left_of_raw[i]
            if len(self._raw[i]) <= MAX_LINE_CHARS
            else _left(self._raw[i][:MAX_LINE_CHARS])
        )
        unmasked = fence(KIND, "report.line", left.strip(), max_length=REPORT_LINE_LENGTH)
        unstepped = fence(
            KIND, "report.line", self._answer[i] or "", max_length=REPORT_LINE_LENGTH, whole=_WHOLE
        )
        shown = self.line(i)
        return max(len(json.dumps(x)) for x in (shown, unmasked, unstepped)) + 2

    def indexes(self, test: Callable[[str], object] | None = None, batch: int = 4) -> Iterator[int]:
        """Where the lines that are left stand, the last first. Only a line whose text as written
        passes ``test`` is made, ``batch`` at a time, twice as many at each turn."""
        at = len(self._raw)
        while at > 0:
            picked: list[int] = []
            while at > 0 and len(picked) < batch:
                at -= 1
                if self._raw[at].strip() and (test is None or test(self._raw[at])):
                    picked.append(at)
            self._fill(picked[::-1])
            for i in picked:
                if self._answer[i]:
                    yield i
            batch = min(2 * batch, 256)

    def last(self, count: int) -> tuple[list[int], bool]:
        """Where the last ``count`` lines stand, first first, and whether a line comes before.
        Once ``count`` are found, one line at a time is made to tell it."""
        found: list[int] = []
        at = len(self._raw)
        batch = count
        while at > 0:
            picked: list[int] = []
            while at > 0 and len(picked) < batch:
                at -= 1
                if self._raw[at].strip():
                    picked.append(at)
            self._fill(picked[::-1])
            kept = [i for i in picked if self._answer[i]]
            for i in kept:
                if len(found) == count:
                    return found[::-1], True
                found.append(i)
            batch = max(count - len(found), 1) if kept else min(2 * batch, 256)
        return found[::-1], False

    def all(self) -> list[str]:
        self._fill(range(len(self._raw)))
        return [line for line in self._shown if line]

    def error(self, strong_only: bool = False) -> str | None:
        """The last line that names the reason of a failure, and says more than that there was
        one: a line that only points elsewhere or names the file (see :data:`_POINTS_ELSEWHERE`),
        a closing statistic (see :data:`_STATISTICS`), or one that says only "failure" (see
        :data:`_NAMES_A_REASON`) does not count when a line that names the reason stands above
        it, and is the answer otherwise (#442). With ``strong_only``, None unless a line names
        the reason."""
        _, found, strong = self._pick()
        return found if strong or not strong_only else None

    def _pick(self) -> tuple[int | None, str | None, bool]:
        """Where the line :meth:`error` gives stands, the line, and whether it names the reason
        and is no pointer or statistic."""
        pointer: tuple[int, str] | None = None
        for i in self.indexes(_may_name_an_error):
            # A hidden line is judged as written: it is the answer, not an earlier one.
            text = self._raw[i] if i in self._hidden else self._answer[i] or ""
            if not _says(_ERROR_WORDS, text):
                continue
            if i in self._hidden:
                found = fence(KIND, "report.error", REDACTED, max_length=MESSAGE_LENGTH)
            else:
                found = fence(
                    KIND,
                    "report.error",
                    self._shown[i] or "",
                    max_length=MESSAGE_LENGTH,
                    cut=self._cut_shown[i],
                )
            if _says(_NAMES_A_REASON, text) and not _weak(text):
                return i, found, True
            pointer = pointer or (i, found)
        if pointer is None:
            return None, None, False
        return pointer[0], pointer[1], False

    def detail(self) -> str | None:
        """The codec's own line that stands above :meth:`error`'s line and names a reason, as
        ``[eac3 @ 0x...] error decoding the audio block``, without its address: which decoder
        failed and why (#362). None when there is none."""
        at, _, _ = self._pick()
        if at is None:
            return None
        for i in self.indexes(lambda raw: _CODEC_LINE.match(raw) is not None):
            if i >= at or i in self._hidden:
                continue
            answer = self._answer[i] or ""
            if _CODEC_LINE.match(answer) is None or not _says(_NAMES_A_REASON, answer):
                continue
            shown = _ADDRESS.sub("]", self._shown[i] or "", count=1)
            return fence(
                KIND,
                "report.line",
                shown,
                max_length=MESSAGE_LENGTH,
                cut=self._cut_shown[i],
            )
        return None

    def whole(self) -> tuple[str | None, bool]:
        """The one line of a text that Tdarr itself kept as a failure's reason, as the tool shows
        it: masked and reduced as a report line is, and whether it only points elsewhere or is a
        statistic (see :func:`_weak`); None where nothing is left (#442)."""
        for i in self.indexes():
            text = self._raw[i] if i in self._hidden else self._answer[i] or ""
            shown = fence(
                KIND,
                "report.error",
                self._shown[i] or "",
                max_length=MESSAGE_LENGTH,
                cut=self._cut_shown[i],
            )
            return shown, _weak(text)
        return None, False

    def decoded(self) -> Decoded | None:
        """The frame count and decoded time of the last ffmpeg progress record: from a line's last
        ``frame=`` to its end, holding ``fps=`` as ffmpeg's does (so a plugin's own ``frame=`` is
        not one). Its time is None if that record has none (``time=N/A``): a time is never taken
        from an earlier record on the same line. A number that a hidden value follows is not
        read."""
        for i in self.indexes(_a_record):
            if i in self._hidden:
                # The last progress line is hidden: it gives no numbers, nor does an earlier one.
                return None
            line = self._answer[i] or ""
            record = next(reversed(list(_FRAMES.finditer(line))), None)
            if record is None or not _RATE.search(line, record.end()):
                continue
            if line.startswith("[REDACTED", record.end()):
                # A value hidden where the number goes on: not read, nor is an earlier record.
                return None
            found = _TIME.search(line, record.end())
            seconds = None
            if found is not None and not line.startswith("[REDACTED", found.end()):
                hours, minutes, rest = found.groups()
                seconds = round(int(hours) * 3600 + int(minutes) * 60 + float(rest), 2)
            # Anywhere in the report: one that holds two ffmpeg runs is flagged if either was.
            held_up = any(
                _HELD_UP.search(self._answer[j] or "")
                for j in self.indexes(lambda raw: _HELD_UP_TEXT in raw)
            )
            return Decoded(int(record[1]), seconds, held_up)
        return None


def _lines(report: dict[str, Any]) -> list[str]:
    """The end of a report's text as the tool shows it (see :class:`_Report`)."""
    return _Report(report).all()


def _report_decoded(report: dict[str, Any]) -> Decoded | None:
    return _Report(report).decoded()


def _report_error(report: dict[str, Any], strong_only: bool = False) -> str | None:
    return _Report(report).error(strong_only)


# The reason Tdarr 3.10.00 and later keeps in a failed file's row, by the check that failed (#442).
_REASON_KEYS: Final = {
    "transcode": "transcodeErrorReason",
    "health_check": "healthCheckErrorReason",
}


def _row_reason(check: str, row: Mapping[str, Any], status: str | None) -> tuple[str | None, bool]:
    """The reason Tdarr keeps in a failed file's row, masked and reduced as a report line is, and
    cut where one is, and whether it only points elsewhere (the report may name a better one);
    None when the row has none, or nothing of it is left, or its status says no error: a job that
    succeeded or was not required, or was cancelled, whose reason may be an earlier job's."""
    value = row.get(_REASON_KEYS[check])
    if not isinstance(value, str) or not value.strip():
        return None, False
    if _no_error(status) or (status is not None and _CANCELLED.search(status)):
        return None, False
    return _Report({"text": " ".join(value.splitlines())}).whole()


# --- the failed files


class Check(StrEnum):
    TRANSCODE = "transcode"
    HEALTH_CHECK = "health_check"


_TABLES: Final = {
    Check.TRANSCODE: ("failed_transcodes", "TranscodeDecisionMaker", "lastTranscodeDate"),
    Check.HEALTH_CHECK: ("failed_health_checks", "HealthCheck", "lastHealthCheckDate"),
}


class FailedInput(InstanceInput):
    narrows = ("check",)
    check: Check | None = Field(
        default=None, description="Only failed transcodes, or only failed health checks"
    )
    limit: int = Field(
        default=10, ge=1, le=MAX_FAILED, description=f"Most files to return (1 to {MAX_FAILED})"
    )


class FailedFile(ToolItem):
    check: Check
    file: str | None = Field(description="The file's name, without folders")
    library_id: str | None
    library: str | None
    status: str | None = Field(
        description="As Tdarr reports it: Transcode error, Transcode cancelled, Error or Cancelled"
    )
    failed_at: str | None = Field(description="When the transcode or health check last ran")
    footprint_id: str | None = Field(description="The file's footprint id, for tdarr_job")
    error: str | None = Field(
        description="The reason Tdarr keeps in the file's row (Tdarr 3.10.00 and later), when it "
        "has one. Else the last line of the file's latest job report of the check that failed, "
        "or of its latest report when no report's name gives a check, that names the reason: a "
        'line that only points elsewhere ("Check sections above") or names the file does not '
        "count when a better line stands above it. Null when that job's outcome says it "
        "succeeded or is Not required, or when the file has no report of that check, or when "
        "its report could not be read, or was not read before the call ran out of time (counted "
        "in reports_unavailable)"
    )


class Failed(ToolOutput):
    items_field = "files"

    instance: str
    files: list[FailedFile]
    total: int
    returned: int
    truncated: bool
    reports_unavailable: int = Field(
        description="Files whose job report could not be read, or was not read before the call "
        "ran out of time, and so have no error line"
    )

    def text(self) -> str:
        lines = [f"{self.instance}: {self.total} failed files, {self.returned} shown"]
        if self.reports_unavailable:
            lines[0] += (
                f"; {self.reports_unavailable} files' reports not read or unreadable, "
                "so no error line"
            )
        lines.extend(
            f"{f.check.value} {f.status or 'failed'}: {f.file or 'file'}: {f.error or ''}"
            for f in self.files
        )
        return "\n".join(lines)


def _failed_file(
    check: Check, row: dict[str, Any], names: Mapping[str, str | None]
) -> tuple[float | None, FailedFile, bool]:
    _, status_key, date_key = _TABLES[check]
    library_id = _id(row.get("DB"))
    when = _seconds(row.get(date_key))
    reason, weak = _row_reason(check.value, row, plain_word(row.get(status_key), max_length=60))
    return (
        when,
        FailedFile(
            check=check,
            file=_file_name(row.get("file")),
            library_id=library_id,
            library=names.get(library_id) if library_id is not None else None,
            status=word(row.get(status_key), max_length=60),
            failed_at=_iso(when),
            footprint_id=_id(row.get("footprintId")),
            error=reason,
        ),
        weak,
    )


def _check_of(kind: str) -> Check | None:
    """Which check a report name's kind is, ``transcode`` or ``healthcheck`` with case, ``-``
    and ``_`` ignored (a report name's kind holds no spaces), or None if it is neither. Tdarr
    does not document the spelling; one installation's report names all used these two, in
    lower case (#137)."""
    letters = re.sub(r"[_-]", "", kind.lower())
    return {"transcode": Check.TRANSCODE, "healthcheck": Check.HEALTH_CHECK}.get(letters)


async def _error_of(
    client: ServiceClient, footprint: str, check: Check, strong_only: bool = False
) -> str | None:
    """The error line of a file's latest job report of the check that failed (#137), or of its
    latest report when no report's kind can be read; None when there is no such report, or when
    that job's outcome says it succeeded or is ``Not required``."""
    names = await _report_names(client, footprint)
    if any(_check_of(name.kind) is not None for name in names):
        names = [name for name in names if _check_of(name.kind) is check]
    if not names:
        return None
    report = await _report(client, names[0].job_id)
    outcome = plain_word(_obj(report.get("jobRecord")).get("status"), max_length=60)
    if _no_error(outcome):
        return None
    return await anyio.to_thread.run_sync(_report_error, report, strong_only)


async def failed(context: ToolContext, arguments: FailedInput) -> Failed:
    instance = choose_instance(context, KIND, arguments.instance)
    checks = [arguments.check] if arguments.check is not None else list(Check)
    client = context.client(instance)
    rows: list[tuple[float | None, FailedFile, bool]] = []
    total = 0
    unavailable = 0
    try:
        names = {lib.library_id: lib.name for lib in await _libraries(client, None)}
        for check in checks:
            answer = as_dict(
                await get_json(client, _TABLES[check][0], body={"data.pageSize": arguments.limit}),
                KIND,
                instance,
            )
            items = [r for r in as_list(answer.get("array"), KIND, instance) if isinstance(r, dict)]
            total += max(_count(answer.get("totalCount")) or 0, len(items))
            rows.extend(_failed_file(check, row, names) for row in items)
        # Newest first; a file with no readable time last.
        rows.sort(key=lambda row: (row[0] is not None, row[0] or 0.0), reverse=True)
        chosen = [(found, weak) for _, found, weak in rows[: arguments.limit]]
        files: list[FailedFile] = []
        # The reports are read one file at a time, until shortly before the call's deadline; the
        # files whose report was not read by then are returned without an error line (#65).
        stop = anyio.current_effective_deadline() - REPORTS_MARGIN_SECONDS
        with anyio.move_on_at(stop):
            for found, weak in chosen:
                if anyio.current_time() >= stop:
                    break
                # A row's reason is the error, unless it only points elsewhere: then a line of
                # the report that names the reason beats it.
                if (found.error is None or weak) and found.footprint_id is not None:
                    try:
                        error = await _error_of(client, found.footprint_id, found.check, weak)
                        if error is not None:
                            found = found.model_copy(update={"error": error})
                    except (ToolError, ServiceError):
                        unavailable += found.error is None
                files.append(found)
        late = chosen[len(files) :]
        unavailable += sum(
            1 for found, _ in late if found.error is None and found.footprint_id is not None
        )
        files.extend(found for found, _ in late)
    finally:
        await client.aclose()
    return Failed(
        instance=instance,
        files=files,
        total=total,
        returned=len(files),
        truncated=total > len(files),
        reports_unavailable=unavailable,
    )


# --- one file's jobs


class JobInput(InstanceInput):
    footprint_id: str = Field(
        pattern=r"^[A-Za-z0-9_-]{1,64}$",
        max_length=64,
        description="The file's footprint id, as tdarr_failed or tdarr_nodes give it",
    )
    jobs: int = Field(
        default=3,
        ge=1,
        le=MAX_REPORTS,
        description=f"Most jobs to read, latest first (1 to {MAX_REPORTS})",
    )
    lines: int = Field(
        default=50,
        ge=1,
        le=MAX_LINES,
        description=f"Most lines to return from the end of each job's report (1 to {MAX_LINES})",
    )


class JobReport(ToolItem):
    job_id: str
    kind: str | None = Field(description="The job's kind, as the report's name gives it")
    outcome: str | None = Field(description="The job's status, as Tdarr records it")
    running: bool | None
    started: str | None
    ended: str | None
    error: str | None = Field(
        description=(
            "The last line of the report that names the reason of an error or a failure: a line "
            'that only points elsewhere ("Check sections above") or names the file does not '
            "count when a better line stands above it; null for a job whose outcome says it "
            "succeeded or is Not required"
        )
    )
    detail: str | None = Field(
        description="The codec's own line above the error line that names a reason, without its "
        "address, as `[eac3] error decoding the audio block` (which decoder failed and why); "
        "null when there is none, or for a job whose outcome says it succeeded or is Not required"
    )
    frames: int | None = Field(
        description="Video frames decoded, from the last ffmpeg progress line of the report; "
        "null if it has none"
    )
    decoded_seconds: float | None = Field(
        description="The running time that line says was reached (its time=)"
    )
    implied_fps: float | None = Field(
        description="frames / decoded_seconds. Far below the file's frame rate means the running "
        "time went on without the frames: missing or sparse video, or a progress record that "
        "undercounts; some video also has a low or variable rate"
    )
    lines: list[str] = Field(
        description="The end of the job's report, redacted; fewer than asked for when the "
        "result would be too large, the latest job's lines kept first"
    )
    lines_truncated: bool


class Jobs(ToolOutput):
    instance: str
    footprint_id: str
    jobs: list[JobReport]
    total: int
    truncated: bool

    def text(self) -> str:
        lines = [f"{self.instance}: {self.total} job reports for {self.footprint_id}"]
        lines.extend(
            f"{j.job_id} {j.kind or ''} {j.outcome or 'unknown'} {j.started or ''}"
            f"{_decoded_text(j)}: {j.error or ''}"
            for j in self.jobs
        )
        return "\n".join(lines)


def _decoded_text(job: JobReport) -> str:
    if job.frames is None:
        return ""
    seconds = "?" if job.decoded_seconds is None else f"{job.decoded_seconds:.2f}"
    rate = "" if job.implied_fps is None else f", {job.implied_fps:.2f} fps"
    return f" ({job.frames} frames in {seconds} s{rate})"


def _job_report(
    name: ReportName, report: dict[str, Any], wanted: int, budget: list[int]
) -> JobReport:
    """One job, with at most ``wanted`` lines from the end of its report, while ``budget[0]``
    (bytes of JSON left for lines in this result) lasts. A line is charged what it costs fenced
    before it is masked, or what it costs masked if that is more, so a job never leaves a later
    job more room than the text before masking would."""
    record = _obj(report.get("jobRecord"))
    outcome = plain_word(record.get("status"), max_length=60)
    lines = _Report(report)
    lines.prepare(wanted)
    decoded = lines.decoded()
    stand, more = lines.last(wanted)
    shown: list[str] = []
    for i in reversed(stand):
        # A report line is never blank (see _Report), so it is always fenced text.
        line = lines.line(i)
        cost = lines.cost(i)
        if cost > budget[0]:
            break
        budget[0] -= cost
        shown.append(line)
    shown.reverse()
    return JobReport(
        job_id=name.job_id,
        kind=word(name.kind),
        outcome=word(outcome, max_length=60),
        running=flag(report.get("isJobRunning")),
        started=_epoch(record.get("start")) or _iso(name.started),
        ended=_epoch(record.get("end")),
        # A job that succeeded, or was not required, has no error, though its report may name
        # one in passing (#131, #150).
        error=None if _no_error(outcome) else lines.error(),
        detail=None if _no_error(outcome) else lines.detail(),
        frames=decoded.frames if decoded is not None else None,
        decoded_seconds=decoded.seconds if decoded is not None else None,
        implied_fps=decoded.rate if decoded is not None else None,
        lines=shown,
        lines_truncated=more or len(shown) < len(stand),
    )


async def jobs(context: ToolContext, arguments: JobInput) -> Jobs:
    instance = choose_instance(context, KIND, arguments.instance)
    client = context.client(instance)
    try:
        names = await _report_names(client, arguments.footprint_id)
        budget = [LINES_BUDGET]
        found = []
        for name in names[: arguments.jobs]:
            report = await _report(client, name.job_id)
            wanted = arguments.lines
            job = await anyio.to_thread.run_sync(_job_report, name, report, wanted, budget)
            found.append(job)
    finally:
        await client.aclose()
    return Jobs(
        instance=instance,
        footprint_id=arguments.footprint_id,
        jobs=found,
        total=len(names),
        truncated=len(names) > len(found),
    )


# --- health checks that decoded too few frames, library-wide (#118, #188)

# The healthy table is read newest first, a page at a time: a row is a whole file record (about 2
# to 15 KB, mostly probe data), so pages are small and each call reads a bounded number of them.
HEALTHY_PAGE: Final = 20
# Each page is read from this many rows before where the last one stopped. A file that leaves the
# table above that place (deleted, or failing a new check) moves every later row up by one, and
# would otherwise be skipped; rows already judged cost nothing more than being read.
PAGE_OVERLAP: Final = 10
MAX_HEALTHY_PAGES: Final = 10
NO_HEADWAY: Final = (
    "this call judged no file and ended, by row number, no further through Tdarr's healthy "
    "table than it began: files left the table above the scan, or Tdarr returns files checked "
    "at the same moment in a different order on each read. Call again; if this keeps happening "
    "while no files leave the table, it is the order"
)
MAX_NEW_FILES: Final = 50
MAX_SUSPECTS: Final = 100
# Of one file's health-check reports, latest first, at most this many are read to find the latest
# successful one.
MAX_CHECK_REPORTS: Final = 2
MAX_STORED_NAME: Final = 255
# Codecs of a still image (cover art), which is never the video track.
_STILL_IMAGES: Final = frozenset({"png", "mjpeg", "jpeg", "jpg", "bmp", "gif", "webp", "tiff"})
# mkvmerge's statistics tag, alone or with a language suffix (NUMBER_OF_FRAMES-eng).
_FRAME_TAG: Final = re.compile(r"NUMBER_OF_FRAMES(?:-.{1,32})?", re.IGNORECASE)
_DECIMAL: Final = re.compile(r"[0-9]{1,10}")
_RATIONAL: Final = re.compile(r"([0-9]{1,9})/([0-9]{1,9})")
_FILE_KEY: Final = "file:"
_SCAN_KEY: Final = "scan"


class Unjudged(StrEnum):
    NO_REPORT = "no_health_check_report"
    NO_SUCCESS = "no_successful_check"
    NO_PROGRESS = "no_progress_line"
    NO_EXPECTED = "nothing_to_compare"
    UNREADABLE = "report_unreadable"


# Refusals about the key, the proxy or the rate: they are about every file, so a scan stops.
_STOPS: Final = frozenset({401, 403, 407, 429})
_PROGRESS_KEY: Final = "progress"

_UNJUDGED: Final = frozenset(reason.value for reason in Unjudged)


class MissingVideoInput(OffsetInput):
    narrows = ("frame_percent_below", "rate_percent_below")
    files: int = Field(
        default=20,
        ge=1,
        le=MAX_NEW_FILES,
        description="Most newly checked files to judge in this call, each costing two or three "
        f"requests to Tdarr (1 to {MAX_NEW_FILES})",
    )
    frame_percent_below: int = Field(
        default=98,
        ge=1,
        le=100,
        description="A file is a suspect when its decoded frames are below this percentage of "
        "its release's frame count (the NUMBER_OF_FRAMES tag): video missing anywhere in the "
        "file, or a health check that stopped early",
    )
    rate_percent_below: int = Field(
        default=90,
        ge=1,
        le=100,
        description="A file is a suspect when the frames decoded per second of running time are "
        "below this percentage of its video stream's frame rate: the clock ran on without the "
        "frames",
    )
    limit: int = Field(
        default=25,
        ge=1,
        le=MAX_SUSPECTS,
        description=f"Most suspects to return (1 to {MAX_SUSPECTS}); each one listed costs "
        "a request to Tdarr, to check it still has the file",
    )
    offset: Annotated[
        int,
        Field(
            ge=0,
            le=MAX_OFFSET,
            description="Suspects to skip, lowest ratio first. After the first page nothing new is "
            "judged: it reads the suspects among the files judged so far, so the pages of one "
            "scan do not move under it",
        ),
    ] = 0


class Suspect(ToolItem):
    file: str | None = Field(description="The file's name, without folders")
    library_id: str | None
    library: str | None
    footprint_id: str = Field(description="The file's footprint id, for tdarr_job")
    checked_at: str | None = Field(description="When its health check last passed")
    job_id: str | None = Field(
        description="The health check whose report gave the numbers: one of the jobs tdarr_job "
        "lists for footprint_id (tdarr_job takes the footprint id, not this)"
    )
    frames: int = Field(description="Video frames that health check decoded")
    decoded_seconds: float | None
    stream_fps: float | None = Field(
        description="The video stream's frame rate, from Tdarr's probe"
    )
    tagged_frames: int | None = Field(
        description="The frame count the release's NUMBER_OF_FRAMES tag gives, from Tdarr's probe"
    )
    frame_ratio: float | None = Field(description="frames / tagged_frames")
    rate_ratio: float | None = Field(description="(frames / decoded_seconds) / stream_fps")
    check_held_up: bool | None = Field(
        description="Whether that health check's report says ffmpeg held its output up (too "
        "many packets buffered): its frames are counted as the muxer accepts them, so a low "
        "count can then be the check's, not the file's. Null for a file judged by an MCParr "
        "before 0.2.6, until its next check"
    )


class MissingVideo(ToolOutput):
    items_field = "suspects"

    instance: str
    suspects: list[Suspect] = Field(
        description="Suspects among every file judged so far, lowest ratio first: files whose "
        "latest successful health check decoded too few frames. A suspect, not a verdict: a "
        "check that stopped early, a progress record that undercounts, or video with a low or "
        "variable frame rate can look the same as missing video; play the file to confirm"
    )
    total_suspects: int
    returned: int
    truncated: bool
    offset: int = Field(default=0, exclude_if=lambda value: value == 0)
    judged: int = Field(description="Files judged so far, on this call and earlier ones")
    judged_now: int = Field(
        description="Files this call looked at: each is judged, or counted in not_judged when "
        "it could not be (no report, no successful check, an unreadable report), so this can be "
        "more than the files newly judged"
    )
    requests_sent: int = Field(description="Requests this call sent to Tdarr, one at a time")
    not_judged: dict[Unjudged, int] = Field(
        description="Files that could not be judged, by reason: an empty suspect list with many "
        "of these is not a clean library"
    )
    healthy_files: int | None = Field(description="Files in Tdarr's healthy table now")
    rows_unreadable: int = Field(
        description="Rows of the healthy table this call passed over: no footprint id or no "
        "check date in Tdarr's form, or not a file record at all"
    )
    scan_complete: bool = Field(
        description="Whether this pass reached the end of Tdarr's healthy table; if not, call "
        "again: the scan goes on where this call stopped. Files checked after the pass began are "
        "read by the next one"
    )
    stopped_by: str | None = Field(
        description="Why this call stopped early: a request to Tdarr failed, MCParr could not "
        "keep what it judged, or the scan made no headway in Tdarr's table. A later call goes on "
        "from where this one stopped. Also set, with the scan complete, when checking a suspect "
        "failed (the rest are listed unchecked) or a gone suspect could not be forgotten"
    )

    def text(self) -> str:
        unjudged = sum(self.not_judged.values())
        lines = [
            f"{self.instance}: {self.total_suspects} suspects of {self.judged} files judged in "
            f"all, {unjudged} not judged; this call looked at {self.judged_now} "
            f"file{'' if self.judged_now == 1 else 's'}, "
            + (
                f"reading the files judged so far (suspects {self.offset + 1} on)"
                if self.offset
                else "scan complete"
                if self.scan_complete
                else "scan goes on: call again"
            )
        ]
        lines.extend(
            f"{s.file or s.footprint_id}: {s.frames} frames"
            + (f", {s.frame_ratio:.3f} of the tag" if s.frame_ratio is not None else "")
            + (f", {s.rate_ratio:.3f} of the rate" if s.rate_ratio is not None else "")
            + (", check held up (too many packets buffered)" if s.check_held_up else "")
            for s in self.suspects
        )
        lines.extend(self.own_notes())
        return "\n".join(lines)

    def own_notes(self) -> list[str]:
        said = []
        if self.offset:
            said.append(
                "Nothing new is judged on a page after the first: this reads the files judged by "
                "earlier calls. Ask for the first page to go on with the scan."
            )
        if self.suspects:
            said.append(
                "Each is a health check that decoded too few frames, not proof of damage: play "
                "the file to confirm."
            )
        return said


def _video_stream(row: dict[str, Any]) -> dict[str, Any] | None:
    """The first video stream of Tdarr's stored probe that is not a still image (cover art)."""
    streams = _obj(row.get("ffProbeData")).get("streams")
    for stream in streams if isinstance(streams, list) else []:
        if not isinstance(stream, dict) or stream.get("codec_type") != "video":
            continue
        codec = stream.get("codec_name")
        if isinstance(codec, str) and codec.lower() in _STILL_IMAGES:
            continue
        if _obj(stream.get("disposition")).get("attached_pic") == 1:
            continue
        return stream
    return None


def _stream_rate(stream: dict[str, Any]) -> float | None:
    """A stream's average frame rate (``24000/1001``), or its base rate; None if neither is one
    from 1 to 1000."""
    for key in ("avg_frame_rate", "r_frame_rate"):
        found = _RATIONAL.fullmatch(str(stream.get(key) or ""))
        if found is not None and int(found[2]) > 0:
            rate = int(found[1]) / int(found[2])
            if 1 <= rate <= 1000:
                return round(rate, 4)
    return None


def _tagged_frames(stream: dict[str, Any]) -> int | None:
    """The frame count of the stream's ``NUMBER_OF_FRAMES`` tag, the exact key before one with a
    language suffix; None if there is none, as in a stored probe that dropped the tag."""
    tags = _obj(stream.get("tags"))
    keys = sorted(
        (k for k in tags if isinstance(k, str) and _FRAME_TAG.fullmatch(k)),
        key=lambda k: (len(k), k),
    )
    for key in keys:
        value = tags[key]
        if isinstance(value, str) and _DECIMAL.fullmatch(value) and int(value) > 0:
            return int(value)
    return None


def _check_date(row: dict[str, Any]) -> int | None:
    value = row.get("lastHealthCheckDate")
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value < 2**53:
        return None
    return value


def _file_path(value: object) -> str | None:
    """``value`` if it is a file's path as Tdarr keys its record: rooted, at most
    :data:`MAX_PATH` characters, no control character, and no ``.`` or ``..`` part."""
    if not isinstance(value, str) or not 0 < len(value) <= MAX_PATH or not _ROOTED.fullmatch(value):
        return None
    if any(part in {".", ".."} for part in re.split(r"[/\\]", value)):
        return None
    return value


def _holds_a_value(value: str) -> list[Span]:
    """The values the call holds in ``value``, as the masker finds them, none of them noted."""
    held = current_held()
    if held is None or not held.values:
        return []
    return held_masker(held).spans(value)


def _last_part_from(value: str, spans: list[Span]) -> int:
    """Where the last part of ``value`` starts: a separator inside a held value is not one."""
    start = done = 0
    for span in merged(spans):
        for found in _SEPARATOR.finditer(value, done, span.start):
            start = found.end()
        done = span.end
    for found in _SEPARATOR.finditer(value, done):
        start = found.end()
    return start


def _stored_path(value: object) -> str | None:
    """A file's path to keep, only to ask Tdarr later whether it still has the file: never
    returned, and not kept when it holds a value MCParr hides."""
    path = _file_path(value)
    return path if path is not None and not _holds_a_value(path) else None


class _NotARecord(Exception):
    """A lookup's answer that is neither ``path``'s record nor an empty one."""


def _file_record(content: bytes, path: str) -> dict[str, Any] | None:
    """``path``'s record from a lookup's answer, or None for an empty answer, ``null`` or ``{}``
    (taken as no record: Tdarr's documentation does not say how a missing one comes back).
    Anything else, another file's record included, raises :class:`_NotARecord`."""
    if not content.strip():
        return None
    try:
        answer = json.loads(content)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise _NotARecord from None
    if answer is None or answer == {}:
        return None
    if isinstance(answer, dict) and answer.get("_id") == path:
        return answer
    raise _NotARecord


async def _present(client: ServiceClient, path: str) -> bool | None:
    """Whether Tdarr still has a file record under ``path``: False for an empty answer, ``null``
    or ``{}``, None for one that says neither (another file's record keeps the suspect)."""
    response = await client.send("file", body={"data.docID": path})
    try:
        return _file_record(response.content, path) is not None
    except _NotARecord:
        return None


def _last_part_marked(value: str) -> str:
    """The last part of ``value``, with each held value in the whole path replaced by
    :data:`HELD_MARK`, and never a folder: where a held value starts inside a part and runs on
    through a separator, the mark alone, as the part would run back into the folder. A user name is
    noted from the part kept (#300)."""
    spans = _holds_a_value(value)
    if not spans:
        return _SEPARATOR.split(value)[-1]
    held = current_held()
    shown = marked(value, spans, HELD_MARK)
    cut = _cuts_a_path(value, shown.replace(HELD_MARK, REDACTED))
    from_at = 0 if cut else _last_part_from(value, spans)
    if held is not None:
        held.note_values(span.watched for span in spans if span.watched and span.end > from_at)
    if cut:
        return HELD_MARK
    return _SEPARATOR.split(shown)[-1]


def _stored_name(value: object) -> str | None:
    """A file's name to keep: its last part, with each held value in the whole path replaced by
    :data:`HELD_MARK`, and never a folder: the mark is shown as a marker where the name is."""
    if not isinstance(value, str):
        return None
    return _last_part_marked(value)[:MAX_STORED_NAME] or None


def _about_the_file(error: ServiceError) -> bool:
    """Whether a request about one file failed for that file alone (a 4xx other than for the
    key or the rate, or an answer too large to read), so the scan can count the file as unreadable
    and go on; any other failure stops it."""
    if isinstance(error, ResponseTooLarge):
        return True
    return error.status is not None and 400 <= error.status < 500 and error.status not in _STOPS


async def _judged(
    client: ServiceClient, footprint: str, sent: list[int]
) -> tuple[str | None, Decoded | None, Unjudged | None]:
    """The job and decode totals of a file's latest successful health check, or why there are
    none. A report Tdarr no longer has (404) or cannot be read is unreadable; any other failure is
    raised, to stop the scan where it is."""
    sent[0] += 1
    try:
        names = await _report_names(client, footprint)
    except ToolError:
        return None, None, Unjudged.UNREADABLE
    except ServiceError as error:
        if not _about_the_file(error):
            raise
        return None, None, Unjudged.UNREADABLE
    checks = [name for name in names if _check_of(name.kind) is Check.HEALTH_CHECK]
    if not checks:
        return None, None, Unjudged.NO_REPORT
    for name in checks[:MAX_CHECK_REPORTS]:
        sent[0] += 1
        try:
            report = await _report(client, name.job_id)
        except ServiceError as error:
            if not _about_the_file(error):
                raise
            return name.job_id, None, Unjudged.UNREADABLE
        except ToolError:
            return name.job_id, None, Unjudged.UNREADABLE
        outcome = plain_word(_obj(report.get("jobRecord")).get("status"), max_length=60)
        if outcome is None or not _succeeded(outcome):
            continue
        decoded = await anyio.to_thread.run_sync(_report_decoded, report)
        if decoded is None:
            return name.job_id, None, Unjudged.NO_PROGRESS
        return name.job_id, decoded, None
    return None, None, Unjudged.NO_SUCCESS


def _entry(
    row: dict[str, Any],
    date: int,
    job: str | None,
    decoded: Decoded | None,
    reason: Unjudged | None,
) -> dict[str, object]:
    stream = _video_stream(row)
    rate = _stream_rate(stream) if stream is not None else None
    tagged = _tagged_frames(stream) if stream is not None else None
    if reason is None and rate is None and tagged is None:
        reason = Unjudged.NO_EXPECTED
    entry: dict[str, object] = {
        "date": date,
        "file": _stored_name(row.get("file")),
        "path": _stored_path(row.get("_id")),
        "library": _id(row.get("DB")),
        "job": job,
        "frames": decoded.frames if decoded is not None else None,
        "seconds": decoded.seconds if decoded is not None else None,
        "held_up": decoded.held_up if decoded is not None else None,
        "rate": rate,
        "tagged": tagged,
        "reason": reason.value if reason is not None else None,
    }
    if len(json.dumps(entry, separators=(",", ":")).encode()) > MAX_MEMORY_VALUE:
        # A long path of characters JSON escapes: kept without it, so the file is still judged.
        entry["path"] = None
    return entry


def _ratios(entry: Mapping[str, object]) -> tuple[float | None, float | None]:
    frames, seconds = entry.get("frames"), entry.get("seconds")
    rate, tagged = entry.get("rate"), entry.get("tagged")
    if not isinstance(frames, int) or isinstance(frames, bool):
        return None, None
    by_tag = round(frames / tagged, 4) if isinstance(tagged, int) and tagged > 0 else None
    by_rate = None
    if (
        isinstance(seconds, int | float)
        and seconds > 0
        and isinstance(rate, int | float)
        and rate > 0
    ):
        by_rate = round(frames / seconds / rate, 4)
    return by_tag, by_rate


def _suspect(
    footprint: str, entry: Mapping[str, object], names: Mapping[str, str | None]
) -> Suspect:
    by_tag, by_rate = _ratios(entry)
    library = entry.get("library")
    library_id = _id(library)
    frames = entry.get("frames")
    seconds, rate, tagged, job = (entry.get(k) for k in ("seconds", "rate", "tagged", "job"))
    return Suspect(
        file=text(KIND, "file", entry.get("file")),
        library_id=library_id,
        library=names.get(library_id) if library_id is not None else None,
        footprint_id=footprint,
        checked_at=_epoch(entry.get("date")),
        job_id=_id(job),
        frames=frames if isinstance(frames, int) else 0,
        decoded_seconds=float(seconds) if isinstance(seconds, int | float) else None,
        stream_fps=float(rate) if isinstance(rate, int | float) else None,
        tagged_frames=tagged if isinstance(tagged, int) else None,
        frame_ratio=by_tag,
        rate_ratio=by_rate,
        check_held_up=held if isinstance(held := entry.get("held_up"), bool) else None,
    )


@dataclass
class _Scan:
    """Where the pass through the healthy table is, kept in the tool's memory between calls and
    taken only from Tdarr's answers: the row offset to read next, the newest check date the pass
    started from, the check date of the last dated row it went past, and a mark of the last row it
    went past (:func:`_mark`)."""

    offset: int = 0
    newest: int | None = None
    last: int | None = None
    after: str | None = None
    done: bool = False

    def kept(self) -> dict[str, int | str]:
        found = {"offset": self.offset, "newest": self.newest, "last": self.last}
        kept: dict[str, int | str] = {k: v for k, v in found.items() if v is not None}
        if self.after is not None:
            kept["after"] = self.after
        return kept

    def went_past(self, rows: list[object], start: int) -> bool:
        """Whether the page read from ``start`` may begin below rows this pass has not read: more
        files left the table above it than the overlap covers. Rows are newest first, so the page
        is safe to read on from when it holds the last row the pass went past (every row not yet
        read is after that row), or a row checked later than the last date the pass went past
        (every row not yet read is checked no later, so after it). In a table that does not
        change, the last row passed is always in the overlap; any other page steps back, which
        costs only reading again."""
        if start == 0:
            return False
        if self.after is not None and any(_mark(r) == self.after for r in rows):
            return False
        last = self.last
        return last is None or not any(
            isinstance(r, dict) and (d := _check_date(r)) is not None and d > last for r in rows
        )

    def passed(self, row: object, date: int | None) -> None:
        """Note that the pass went past ``row``, checked at ``date`` if it has one."""
        self.offset += 1
        self.after = _mark(row)
        if date is not None:
            self.last = date


def _mark(row: object) -> str:
    """A fixed-length mark for a row of the healthy table: a hash of its key, the file's path
    (Tdarr keys every file record by it), or of the whole row if it has none or is not an object.
    Only the mark is kept, never the path."""
    key = row.get("_id") if isinstance(row, dict) else None
    source = key if isinstance(key, str) else json.dumps(row, sort_keys=True, default=str)
    return hashlib.sha256(source.encode("utf-8", "surrogatepass")).hexdigest()[:32]


_MARK: Final = re.compile(r"[0-9a-f]{32}")


def _pass_of(value: object) -> _Scan:
    found = _obj(value)
    offset = _row_number(found.get("offset"))
    if offset is None:
        return _Scan()
    return _Scan(
        offset,
        _check_date({"lastHealthCheckDate": found.get("newest")}),
        _check_date({"lastHealthCheckDate": found.get("last")}),
        after if isinstance(after := found.get("after"), str) and _MARK.fullmatch(after) else None,
    )


def _row_number(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 10**7:
        return value
    return None


async def missing_video(context: ToolContext, arguments: MissingVideoInput) -> MissingVideo:
    instance = choose_instance(context, KIND, arguments.instance)
    memory = context.memory(instance)
    kept = {
        key.removeprefix(_FILE_KEY): value
        for key, value in (await memory.read(_FILE_KEY)).items()
        if isinstance(value, dict) and _ID.fullmatch(key.removeprefix(_FILE_KEY))
    }
    state = await memory.read(_SCAN_KEY)
    through = _check_date({"lastHealthCheckDate": _obj(state.get(_SCAN_KEY)).get("through")})
    scan = _pass_of((await memory.read(_PROGRESS_KEY)).get(_PROGRESS_KEY))
    began = scan.offset
    # With an offset the call only pages what is judged: no scan, so no suspect moves meanwhile.
    scanning = arguments.offset == 0
    judged_now = unreadable = counted = 0
    failure: str | None = None
    # Suspects are checked unless Tdarr failed while the scan read it.
    checking = True
    sent = [1]
    total: int | None = None
    client = context.client(instance)
    try:
        names = {lib.library_id: lib.name for lib in await _libraries(client, None)}
        for _ in range(MAX_HEALTHY_PAGES if scanning else 0):
            start = max(0, scan.offset - PAGE_OVERLAP)
            sent[0] += 1
            try:
                answer = as_dict(
                    await get_json(
                        client,
                        "healthy",
                        body={"data.start": start, "data.pageSize": HEALTHY_PAGE},
                    ),
                    KIND,
                    instance,
                )
            except ServiceError as error:
                failure, checking = str(error), False
                break
            total = _count(answer.get("totalCount"))
            listed = as_list(answer.get("array"), KIND, instance)
            if scan.went_past(listed, start):
                # Step back a page; rows already judged cost nothing.
                scan.offset = max(0, start - HEALTHY_PAGE + PAGE_OVERLAP)
                continue
            scan.offset = start
            stopped = False
            for row in listed:
                if not isinstance(row, dict):
                    # Not a file record: passed and counted, as a row with no id or date is.
                    if scan.offset >= counted:
                        unreadable += 1
                        counted = scan.offset + 1
                    scan.passed(row, None)
                    continue
                date = _check_date(row)
                if scan.newest is None and date is not None:
                    scan.newest = date
                # Rows are newest first: one checked no later than the end of the last full pass
                # was seen then, and so is every row after it.
                if through is not None and date is not None and date <= through:
                    scan.done = stopped = True
                    break
                footprint = _id(row.get("footprintId"))
                if footprint is None or date is None:
                    # Counted once a call, though overlapping pages read it again.
                    if scan.offset >= counted:
                        unreadable += 1
                        counted = scan.offset + 1
                    scan.passed(row, date)
                    continue
                if _obj(kept.get(footprint)).get("date") == date:
                    scan.passed(row, date)
                    continue
                if judged_now >= arguments.files:
                    stopped = True
                    break
                try:
                    job, decoded, reason = await _judged(client, footprint, sent)
                except ServiceError as error:
                    # Tdarr failing: stop here, so the next call judges this file again.
                    failure, checking = str(error), False
                    stopped = True
                    break
                entry = _entry(row, date, job, decoded, reason)
                ahead = _Scan(scan.offset, scan.newest, scan.last, scan.after)
                ahead.passed(row, date)
                try:
                    await memory.write(
                        {f"{_FILE_KEY}{footprint}": entry, _PROGRESS_KEY: ahead.kept()}
                    )
                except ToolError as error:
                    # The memory is full, or MCParr's database failed: stop with what was found.
                    failure = str(error)
                    stopped = True
                    break
                kept[footprint] = entry
                judged_now += 1
                scan.passed(row, date)
            if stopped:
                break
            if len(listed) < HEALTHY_PAGE:
                scan.done = True
                break
    finally:
        await client.aclose()
    if scanning and failure is None and not scan.done and judged_now == 0 and scan.offset <= began:
        failure = NO_HEADWAY
    try:
        if not scanning:
            pass
        elif scan.done:
            done: dict[str, object] = {_PROGRESS_KEY: {}}
            if scan.newest is not None:
                done[_SCAN_KEY] = {"through": max(scan.newest, through or 0)}
            await memory.write(done)
        else:
            await memory.write({_PROGRESS_KEY: scan.kept()})
    except ToolError as error:
        failure = failure or str(error)
    not_judged = {reason: 0 for reason in Unjudged}
    suspects: list[tuple[float, Suspect]] = []
    judged = 0
    for footprint, entry in kept.items():
        why = entry.get("reason")
        if why is not None:
            # A reason this version does not know (a later one's) still counts as not judged.
            known = why if isinstance(why, str) and why in _UNJUDGED else Unjudged.UNREADABLE
            not_judged[Unjudged(known)] += 1
            continue
        judged += 1
        by_tag, by_rate = _ratios(entry)
        low = [
            r / limit
            for r, limit in (
                (by_tag, arguments.frame_percent_below / 100),
                (by_rate, arguments.rate_percent_below / 100),
            )
            if r is not None and r < limit
        ]
        if low:
            suspects.append((min(low), _suspect(footprint, entry, names)))
    suspects.sort(key=lambda found: found[0])
    shown: list[Suspect] = []
    gone: list[str] = []
    client = context.client(instance)
    try:
        # A suspect whose file Tdarr no longer has is dropped: one replaced under another path,
        # or removed, leaves the table and would otherwise stay a suspect for good. Unchecked:
        # one whose path was not kept, and all once Tdarr fails or MAX_SUSPECTS are found gone.
        for _, suspect in suspects[arguments.offset :]:
            if len(shown) >= arguments.limit:
                break
            path = _file_path(kept[suspect.footprint_id].get("path"))
            if checking and path is not None and len(gone) < MAX_SUSPECTS:
                sent[0] += 1
                try:
                    present = await _present(client, path)
                except ServiceError as error:
                    # Listed unchecked from here: Tdarr is failing, not the files.
                    failure, checking, present = failure or str(error), False, None
                if present is False:
                    gone.append(suspect.footprint_id)
                    continue
            shown.append(suspect)
    finally:
        await client.aclose()
    if gone:
        try:
            await memory.forget([f"{_FILE_KEY}{footprint}" for footprint in gone])
        except ToolError as error:
            failure = failure or str(error)
    total_suspects = len(suspects) - len(gone)
    return MissingVideo(
        instance=instance,
        suspects=shown,
        total_suspects=total_suspects,
        returned=len(shown),
        truncated=total_suspects > arguments.offset + len(shown),
        offset=arguments.offset,
        judged=judged - len(gone),
        judged_now=judged_now,
        requests_sent=sent[0],
        not_judged=not_judged,
        healthy_files=total,
        rows_unreadable=unreadable,
        scan_complete=scan.done,
        stopped_by=failure,
    )


# --- one file, by its path


# Printable ASCII that JSON writes as it is: all but the double quote and the backslash, which a
# record's JSON holds escaped, and every character past ASCII, which Tdarr may hold in either
# Unicode form (``Caf\u00e9`` as one character or as two).
# Left out as well: the apostrophe, the hyphen and the backtick, which a phone or a tool writes as a
# curly or another sign (see :func:`_same`), so a run never holds a sign that may differ.
_PLAIN_RUN: Final = re.compile(r"[ !#-&(-,.-\[\]-_a-~]+")
MIN_NEEDLE: Final = 4
MIN_NEEDLE_CHARACTERS: Final = 3
MAX_MATCHES: Final = 10
_NOT_A_NAME: Final = re.compile(r"[/\\\x00-\x1f\x7f-\x9f]")
# The endings that Tdarr's containers and the arrs' video files have. An ending is cut from a name
# only when it is one of these, or the container of the record the name is compared with: in
# ``Movie.Name.2020`` the ``2020`` is not an ending.
VIDEO_ENDINGS: Final = frozenset(
    {
        "mkv",
        "mp4",
        "m4v",
        "avi",
        "mov",
        "wmv",
        "flv",
        "webm",
        "ts",
        "m2ts",
        "mts",
        "mpg",
        "mpeg",
        "vob",
        "ogv",
        "ogm",
        "divx",
        "3gp",
        "asf",
        "rm",
        "rmvb",
    }
)


_SIGNS: Final = str.maketrans(
    {
        **dict.fromkeys("\u2018\u2019\u201a\u201b\u2032\u00b4`", "'"),
        **dict.fromkeys("\u201c\u201d\u201e\u201f\u2033", '"'),
        **dict.fromkeys("\u2010\u2011\u2012\u2013\u2014\u2015\u2212", "-"),
    }
)


def _same(value: str) -> str:
    """``value`` as two names are compared: in one Unicode form, ignoring case, and with the
    curly apostrophes and quotes and the long dashes as the straight sign and the hyphen (a phone
    types the curly ones). Only the comparison reads this: no name is shown by it."""
    return unicodedata.normalize("NFC", value).translate(_SIGNS).casefold()


def _stem(name: str, container: object = None) -> str:
    """``name`` without its ending (``.mkv``) when that is a video ending, or ``container``."""
    stem, dot, ending = name.rpartition(".")
    known = ending.lower() in VIDEO_ENDINGS or (
        isinstance(container, str) and container != "" and _same(ending) == _same(container)
    )
    return stem if dot and stem and known else name


def _needles(name: str) -> list[str]:
    """The runs a search for ``name`` may send, the longest first and at most two (the second is
    tried when the first finds no file: a name stored in another spelling, ``STRASSE-Film`` for
    ``Straße-Film``, still holds its other run). See :func:`_needle`."""
    composed = unicodedata.normalize("NFC", _stem(name))
    marked = "".join(
        "\n" if i + 1 < len(composed) and unicodedata.combining(composed[i + 1]) else c
        for i, c in enumerate(composed)
    )
    runs = sorted(dict.fromkeys(_PLAIN_RUN.findall(marked)), key=len, reverse=True)
    fit = [
        r
        for r in runs
        if len(r) >= MIN_NEEDLE and sum(c.isalnum() for c in r) >= MIN_NEEDLE_CHARACTERS
    ]
    return fit[:2]


def _needle(name: str) -> str | None:
    """What a search for ``name`` sends: the longest run of ASCII characters in its stem that
    JSON does not escape, with at least :data:`MIN_NEEDLE` characters, of which at least
    :data:`MIN_NEEDLE_CHARACTERS` are letters or digits. Tdarr matches the text, as a whole and
    ignoring case, anywhere in a record's JSON, so every file with the name has this run in its
    record, whichever form its name is stored in, so the run is cut from the name in its composed
    form, and ends before a letter that carries a mark and before an apostrophe, a quote or a
    hyphen. None when no run is long enough."""
    # A letter that carries a mark that has no composed form, or whose mark follows it, ends the
    # run before it: stored composed or decomposed, the run is in both.
    found = _needles(name)
    return found[0] if found else None


class FileInput(InstanceInput):
    narrows = ("file_path", "file_name")
    file_path: str | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_PATH_ARGUMENT,
        pattern=f"^{_ROOTED.pattern}$",
        description="The file's full path as Tdarr knows it, from its root (/, C:\\ or "
        "\\\\server\\share), with no . or .. part",
    )
    file_name: str | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_STRING_LENGTH,
        json_schema_extra={FREE_TEXT: True},
        description="Instead of file_path: the file's name alone (with or without its ending), "
        "as Radarr's and Sonarr's tools and tdarr_failed give it. Several files can match",
    )

    @field_validator("file_path")
    @classmethod
    def _rooted(cls, value: str | None) -> str | None:
        if value is not None and _file_path(value) is None:
            raise ValueError("file_path must be a full path from a root, with no . or .. part")
        return value

    @field_validator("file_name")
    @classmethod
    def _plain_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if _NOT_A_NAME.search(value) or value in {".", ".."}:
            raise ValueError(
                "file_name is a name alone, with no folder and no control character: "
                "give a full path as file_path"
            )
        if _needle(value) is None:
            raise ValueError(
                "MCParr cannot search for this name: it has too few plain ASCII characters "
                f"(at least {MIN_NEEDLE} in a row, {MIN_NEEDLE_CHARACTERS} of them letters or "
                "digits, with no double quote or backslash) to ask Tdarr with. "
                "Give the full path as file_path"
            )
        return value

    @model_validator(mode="after")
    def _one(self) -> Self:
        if (self.file_path is None) == (self.file_name is None):
            raise ValueError("give either file_path or file_name")
        return self


class FileMatch(ToolItem):
    """One of several files that have a name: what tells them apart, never a folder."""

    file: str | None
    library_id: str | None
    library: str | None
    footprint_id: str | None = Field(description="The file's footprint id, for tdarr_job")
    health_check: str | None
    transcode: str | None


class TdarrFile(ToolOutput):
    instance: str
    found: bool = Field(
        description="Whether this answer is one file's record: false when Tdarr has none under "
        "that path (its answer is empty, null or {}) or no file with that name, and when several "
        "files have the name (they are in matches)"
    )
    matched_by: str | None = Field(
        default=None,
        description="With file_name: 'name' when the files' names are the name given, or 'name "
        "without its ending' when only that matched (a transcode can change .avi to .mkv)",
    )
    match_total: int | None = Field(
        default=None, description="With file_name: how many files matched"
    )
    other_endings: int | None = Field(
        default=None,
        description="With file_name, when the name matched itself: how many other files have the "
        "same name with another ending (a transcode can change it); not listed",
    )
    matches: list[FileMatch] = Field(
        default_factory=list,
        description="With file_name, when several files match: up to ten of them. None is "
        "chosen for you: give file_path, or use a footprint_id with tdarr_job",
    )
    file: str | None = Field(description="The file's name, without folders")
    library_id: str | None
    library: str | None
    footprint_id: str | None = Field(description="The file's footprint id, for tdarr_job")
    health_check: str | None = Field(description="Its health-check status, as Tdarr reports it")
    health_checked_at: str | None
    transcode: str | None = Field(description="Its transcode status, as Tdarr reports it")
    transcoded_at: str | None
    video_codec: str | None = Field(description="The video stream's codec, from Tdarr's probe")
    stream_fps: float | None = Field(description="The video stream's frame rate")
    tagged_frames: int | None = Field(
        description="The frame count of the release's NUMBER_OF_FRAMES tag"
    )
    frames: int | None = Field(
        description="Video frames its latest successful health check decoded, as "
        "tdarr_missing_video judged it, when it judged this check"
    )
    frame_ratio: float | None = Field(description="frames / tagged_frames")
    rate_ratio: float | None = Field(description="(frames / decoded seconds) / stream_fps")
    check_held_up: bool | None = Field(
        description="Whether the judged health check's report says ffmpeg held its output up "
        "(too many packets buffered), as on tdarr_missing_video's suspects (#174)"
    )

    def text(self) -> str:
        if self.matches:
            lines = [
                f"{self.instance}: {self.match_total} files match that name"
                f" ({self.matched_by}); none is chosen:"
            ]
            if self.other_endings:
                lines.append(f"{self.other_endings} more have the name with another ending")
            lines.extend(
                f"{m.file}, library {m.library or m.library_id or 'unknown'}, "
                f"health check {m.health_check or 'unknown'}, "
                f"transcode {m.transcode or 'unknown'}, footprint {m.footprint_id or 'unknown'}"
                for m in self.matches
            )
            return "\n".join(lines)
        if not self.found:
            what = "name" if self.match_total is not None else "path"
            return "\n".join(
                [f"{self.instance}: Tdarr has no file with that {what}", *self.own_notes()]
            )
        parts = [
            f"{self.instance}: {self.file or 'file'}",
            f"health check {self.health_check or 'unknown'}",
            f"transcode {self.transcode or 'unknown'}",
        ]
        if self.frames is not None:
            parts.append(f"{self.frames} frames decoded")
        if self.check_held_up:
            parts.append("check held up (too many packets buffered)")
        if self.other_endings:
            parts.append(f"{self.other_endings} more with the name and another ending")
        return ", ".join(parts)

    def own_notes(self) -> list[str]:
        if self.matches or self.found or self.match_total is None:
            return []
        return [
            "If this is a part of a name, give the whole name as sonarr_item or radarr_item "
            "gives it."
        ]


def _no_file(
    instance: str,
    *,
    matched_by: str | None = None,
    total: int | None = None,
    matches: list[FileMatch] | None = None,
    other_endings: int | None = None,
) -> TdarrFile:
    return TdarrFile(
        instance=instance,
        found=False,
        matched_by=matched_by,
        match_total=total,
        other_endings=other_endings,
        matches=matches or [],
        file=None,
        library_id=None,
        library=None,
        footprint_id=None,
        health_check=None,
        health_checked_at=None,
        transcode=None,
        transcoded_at=None,
        video_codec=None,
        stream_fps=None,
        tagged_frames=None,
        frames=None,
        frame_ratio=None,
        rate_ratio=None,
        check_held_up=None,
    )


def _records(content: bytes) -> list[dict[str, Any]]:
    """The records of a search's answer: an array of file records."""
    try:
        answer = json.loads(content)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise _NotARecord from None
    if not isinstance(answer, list):
        raise _NotARecord
    return [record for record in answer if isinstance(record, dict)]


def _named(records: list[dict[str, Any]], name: str) -> tuple[list[dict[str, Any]], str, int]:
    """The records whose file has ``name`` as its last part (in one Unicode form, ignoring case),
    or, when none does, those whose last part has the same stem (``.avi`` and ``.mkv``), with how
    they matched, and, for an exact match, how many other files have the name with another
    ending. The search sends a part of the name, so records of other names come back and are
    dropped here; a record that comes twice is one."""
    exact: list[dict[str, Any]] = []
    other: list[dict[str, Any]] = []
    seen: set[str] = set()
    wanted, wanted_stem = _same(name), _same(_stem(name))
    for record in records:
        path = _file_path(record.get("_id"))
        if path is None or path in seen:
            continue
        seen.add(path)
        last = _last_part(path)
        if _same(last) == wanted:
            exact.append(record)
        elif _same(_stem(last, record.get("container"))) == wanted_stem:
            other.append(record)
    if exact:
        return exact, "name", len(other)
    return other, "name without its ending", 0


def _match(record: Mapping[str, Any], names: Mapping[str, str | None]) -> FileMatch:
    library_id = _id(record.get("DB"))
    return FileMatch(
        file=text(KIND, "file", _stored_name(record.get("file") or record.get("_id"))),
        library_id=library_id,
        library=names.get(library_id) if library_id is not None else None,
        footprint_id=_id(record.get("footprintId")),
        health_check=word(record.get("HealthCheck"), max_length=60),
        transcode=word(record.get("TranscodeDecisionMaker"), max_length=60),
    )


async def tdarr_file(context: ToolContext, arguments: FileInput) -> TdarrFile:
    instance = choose_instance(context, KIND, arguments.instance)
    client = context.client(instance)
    matched_by: str | None = None
    total: int | None = None
    other_endings = 0
    try:
        names = {lib.library_id: lib.name for lib in await _libraries(client, None)}
        path = arguments.file_path
        if arguments.file_name is not None:
            needles = _needles(arguments.file_name)
            if not needles:
                raise BadArguments("file_name: too few plain characters to search for")
            matching: list[dict[str, Any]] = []
            for needle in needles:
                try:
                    found = await client.send("search", body={"data.string": needle})
                except ResponseTooLarge:
                    if needle != needles[-1]:
                        continue  # a narrower run of the name may hold fewer files
                    raise BadArguments(
                        "file_name: too many files hold those words for one answer; "
                        "give the full path as file_path"
                    ) from None
                try:
                    matching, matched_by, other_endings = _named(
                        _records(found.content), arguments.file_name
                    )
                except _NotARecord:
                    raise UnexpectedAnswer(
                        f"{instance}: Tdarr's answer is not a list of files"
                    ) from None
                if matching:
                    break
            total = len(matching)
            if total == 0:
                return _no_file(instance, total=0)
            if total > 1:
                shown = [_match(record, names) for record in matching[:MAX_MATCHES]]
                return _no_file(
                    instance,
                    matched_by=matched_by,
                    total=total,
                    matches=shown,
                    other_endings=other_endings or None,
                )
            path = _file_path(matching[0].get("_id"))
            if path is None:
                raise UnexpectedAnswer(f"{instance}: Tdarr's answer is not a list of files")
        if path is None:
            raise BadArguments("give either file_path or file_name")
        response = await client.send("file", body={"data.docID": path})
    finally:
        await client.aclose()
    try:
        row = _file_record(response.content, path)
    except _NotARecord:
        raise UnexpectedAnswer(f"{instance}: Tdarr's answer is not that file's record") from None
    if row is None:
        return _no_file(instance, matched_by=matched_by, total=total)
    footprint = _id(row.get("footprintId"))
    library_id = _id(row.get("DB"))
    stream = _video_stream(row)
    judged: Mapping[str, object] = {}
    date = _check_date(row)
    if footprint is not None and date is not None:
        kept = _obj(
            (await context.memory(instance).read(f"{_FILE_KEY}{footprint}")).get(
                f"{_FILE_KEY}{footprint}"
            )
        )
        if kept.get("date") == date and kept.get("reason") is None:
            judged = kept
    by_tag, by_rate = _ratios(judged) if judged else (None, None)
    frames = judged.get("frames")
    return TdarrFile(
        instance=instance,
        found=True,
        matched_by=matched_by,
        match_total=total,
        other_endings=other_endings or None,
        file=text(KIND, "file", _stored_name(row.get("file"))),
        library_id=library_id,
        library=names.get(library_id) if library_id is not None else None,
        footprint_id=footprint,
        health_check=word(row.get("HealthCheck"), max_length=60),
        health_checked_at=_epoch(row.get("lastHealthCheckDate")),
        transcode=word(row.get("TranscodeDecisionMaker"), max_length=60),
        transcoded_at=_epoch(row.get("lastTranscodeDate")),
        video_codec=word(stream.get("codec_name"), max_length=40) if stream else None,
        stream_fps=_stream_rate(stream) if stream else None,
        tagged_frames=_tagged_frames(stream) if stream else None,
        frames=frames if isinstance(frames, int) and not isinstance(frames, bool) else None,
        frame_ratio=by_tag,
        rate_ratio=by_rate,
        check_held_up=held if isinstance(held := judged.get("held_up"), bool) else None,
    )


TOOLS: Final = (
    ToolSpec(
        name="tdarr_nodes",
        title="Tdarr nodes",
        description="Tdarr's connected nodes (a node not listed is offline): each one's name, "
        "engine (Tdarr 3.11 reports no node version, only the engine, and the version is null "
        "unless Tdarr sends one; the server's version is in stack_health), whether it is "
        "paused, its workers by type (limit and active), and the jobs "
        "running now, with the file's name, progress and time left; and whether its schedule "
        "(worker limits by hour) is on, with the schedule's limits now and when they next "
        "change, by Tdarr's server clock and in UTC, when the instance's time_zone is set; and "
        "whether Pause all nodes is on.",
        service=KIND,
        input_model=InstanceInput,
        output_model=Nodes,
        run=nodes,
        requests=("nodes", "pause_all"),
    ),
    ToolSpec(
        name="tdarr_queue",
        title="Tdarr queue",
        description="Per Tdarr library, the files queued, held, failed and cancelled, for "
        "transcode and for health check, whether Process Library is on, and its schedule's off "
        "hours (when it is on now and when that next changes, by Tdarr's server clock and in "
        "UTC, when the instance's time_zone is set); and how many files the connected nodes are "
        "working on now, whether Pause all nodes is on, and whether every node with workers is "
        "paused by its own switch.",
        service=KIND,
        input_model=LibraryInput,
        output_model=Queue,
        run=queue,
        requests=("libraries", "pies", "nodes", "pause_all"),
    ),
    ToolSpec(
        name="tdarr_stats",
        title="Tdarr stats",
        description="Per Tdarr library, file counts by transcode decision, health-check status, "
        "video and audio codec, container and resolution, and the space transcoding has saved.",
        service=KIND,
        input_model=LibraryInput,
        output_model=Stats,
        run=stats,
        requests=("libraries", "pies"),
    ),
    ToolSpec(
        name="tdarr_failed",
        title="Tdarr failed files",
        description="Files whose last Tdarr transcode or health check failed or was cancelled: "
        "the first ones Tdarr lists of each, newest first. Each file's name, library, status, "
        "time, footprint id, and why it failed: the reason Tdarr keeps in the file's row (Tdarr "
        "3.10.00 and later), else the last line that names the reason in its latest job report "
        "of the check that failed, or in its latest report when no report's name gives a check. "
        "A slow Tdarr can give a partial answer: the files whose reports were not read in time "
        "have no error line unless their row holds a reason, and are counted in "
        "reports_unavailable.",
        service=KIND,
        input_model=FailedInput,
        output_model=Failed,
        run=failed,
        requests=("libraries", "failed_transcodes", "failed_health_checks", "reports", "report"),
    ),
    ToolSpec(
        name="tdarr_job",
        title="Tdarr job reports",
        description="One file's Tdarr jobs, latest first, by its footprint id: each job's kind, "
        "outcome, start and end, the line of its report that names the reason it failed (and the "
        "codec's own line above it, when there is one), and the end of its report, redacted.",
        service=KIND,
        input_model=JobInput,
        output_model=Jobs,
        run=jobs,
        requests=("reports", "report"),
    ),
    ToolSpec(
        name="tdarr_missing_video",
        title="Tdarr health checks that decoded too few frames",
        description="Files that passed Tdarr's health check but whose latest successful check "
        "decoded too few video frames: fewer than the release's NUMBER_OF_FRAMES tag (video "
        "missing anywhere, or a check that stopped early), or far fewer per second of running "
        "time than the stream's frame rate (the clock ran on without the frames: missing or "
        "sparse video, a progress record that undercounts, or a low or variable rate). A "
        "suspect is about the check's numbers, not proof the file is damaged: play the file to "
        "confirm. Judges the newest checks first, a "
        "few files per call, and remembers what it judged, so a later call reads only newer "
        "checks; call again until the scan is complete. Says how many files it could not judge, "
        "and why. For a suspect's job reports, pass its footprint_id to tdarr_job; a suspect "
        "gives its file's name, not its path, which tdarr_file takes as file_name.",
        service=KIND,
        input_model=MissingVideoInput,
        output_model=MissingVideo,
        run=missing_video,
        requests=("libraries", "healthy", "reports", "report", "file"),
    ),
    ToolSpec(
        name="tdarr_file",
        title="Tdarr file",
        description="One file Tdarr knows, by its full path or by its name alone (the name "
        "radarr_item, sonarr_item, tdarr_failed and tdarr_queue give, with or without its "
        "ending, as a transcode can change it): its name, library, health-check and "
        "transcode status and times, footprint id (for tdarr_job), its video stream's codec, "
        "frame rate and NUMBER_OF_FRAMES tag, and, when tdarr_missing_video judged its latest "
        "health check, the frames that check decoded. Where several files have the name they "
        "are listed, with library and footprint_id, and none is chosen for you.",
        service=KIND,
        input_model=FileInput,
        output_model=TdarrFile,
        run=tdarr_file,
        requests=("libraries", "file", "search"),
    ),
)

TDARR: Final = ServiceKind(
    values=frozenset(
        {ValueKind.ADDRESS, ValueKind.EMAIL, ValueKind.USER_NAME, ValueKind.FILE_PATH}
    ),
    schema=SCHEMA,
    request_list=REQUESTS,
    probe=probe,
    probe_requests=("status", "nodes"),
    headers=headers,
    tools=TOOLS,
)

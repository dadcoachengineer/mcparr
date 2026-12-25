"""Recyclarr (PRD sections 4 and 5): its last sync, read from its log files.

Recyclarr (MIT; read 2026-12-16 at v9.1.0, v8.8.1 and v7.4.0) has no API that MCParr uses: what a
sync did is in its debug log, a text file of one record a line::

    [<time> <LVL>] [<scope>: ]<message>

with ``LVL`` one of VRB, DBG, INF, WRN, ERR, FTL, and string values written as they are (Serilog
Expressions' ``{@m}``). The ``.verbose.log`` beside each debug log holds HTTP bodies: it is never
read. There are two layouts:

- ``logs/server/recyclarr-server_<yyyy-MM-dd_HH-mm-ss>.debug.log`` (v9; ``ServerLogger.cs``), one
  file for each server process, which can hold many sync jobs and other server records. The time
  is ``yyyy-MM-dd HH:mm:ss``. Jobs never overlap (one worker; ``SyncJobQueueRegistration.cs``).
  When a job ends, ``SyncResultLogger`` writes ``Sync job <guid> completed with status <status>``
  and then, for each instance, ``Sync instance <name> (<Sonarr|Radarr>) completed with status
  <status> for job <guid>``, and may then log ``Failed to send notification``. A job's live records
  come before: for each instance, scoped with its name, ``Processing <Sonarr|Radarr> server
  <name>``, the counts, and ``Completed at <date>``. A job that times out, is canceled or faults
  outside its instances logs no job line, only an error naming it (``SyncJobExecution.cs``): that
  ends a job too, reported as such.
- ``logs/cli/recyclarr_<yyyy-MM-dd_HH-mm-ss>.debug.log`` (v7 and v8;
  ``FileLogSinkConfigurator.cs``), one file for each run of a command, so one sync at most. The
  time is ``HH:mm:ss``, so the date comes from the file's name. ``Processing ...`` starts each
  instance (unscoped and at DBG in v7, unscoped up to v8.3, scoped from v8.4, where every record
  of an instance is). A run that ends normally logs ``Cleaning up logs using max files of <n>``;
  one that fails logs ``Exiting due to fatal error`` (and the error's message), and one that is
  stopped, in v7 only, ``Exiting due to signal interrupt``. Nothing in the file says whether an
  instance failed but its ERR records.

The counts are Recyclarr's own messages (``CustomFormatTransactionLogger``,
``QualityProfileLogger``, ``QualitySizeSyncOperation``, the media naming and management
pipelines). ``Completed at`` carries a date in the server's locale, so only the record's own time
is used. Instance names, and warning and error text (which can relay Sonarr's or Radarr's own), are
redacted and fenced.

No log says whether a run was a preview (``sync --preview``, or a v9 job started with preview
through Recyclarr's API; scheduled v9 jobs never are, ``ScheduledSyncTrigger.cs``): a preview is
reported as a sync, with no counts from v8 on, and in v7 with the custom format counts it would
have made (``CustomFormatPreviewPhase.cs``).

The log is split on "\\n" only, so a line separator in a message makes no record. But Serilog writes
the rest of a message that holds a newline as lines of their own, with no prefix: text Recyclarr
relays (an error Sonarr or Radarr returns, an exception's message) that held a newline and a whole
record could add that record. That text comes from the administrator's own services and from the
guides Recyclarr syncs, not from a torrent or a title; a sync's counts and statuses are only as
trustworthy as those.

MCParr lists the ``server`` and ``cli`` folders of the ``logs`` folder the administrator names in
the instance's options (on a read-only mount), reads the end (:data:`TAIL_BYTES`) of the newest
debug logs there, at most :data:`MAX_FILES` in each, and reports the sync that finished last. That
limit is fixed. Recyclarr's own ``LogJanitorSettings.MaxFiles`` defaults to 20, counting
``.debug.log`` and ``.verbose.log`` files together, so ten debug logs (``LogJanitorSettings.cs``
at v9.1.0); with a larger setting, the older syncs are not read.

A v9 server keeps writing to its log between jobs: framework records for each health check (its
image's ``Dockerfile`` sets a ``HEALTHCHECK``, which Docker runs every 30 seconds by default; the
debug log takes the framework's DBG records, ``ServerLoggingRegistration.cs`` and
``ServerLogger.cs``) and, at DBG, each request to Sonarr or Radarr and its response
(``HttpLoggingHandler.cs``). So a job's records can lie far before the end. When a server log's end
holds no job's end, the log is searched back for the last line that ends a job, up to
:data:`SCAN_BYTES` of logs in all and for :data:`SCAN_SECONDS`, and every record that starts in the
:data:`TAIL_BYTES` before that line, and :data:`TAIL_BYTES` from it, are read as the end would be.
A log's end read is shorter than :data:`TAIL_BYTES` when less of :data:`SCAN_BYTES` is left. If
none is found within that bound and the log goes back further, the log shrinks while it is read,
or the records around a line found back are not a sync, the last sync is unknown
(``unknown_reason``): no older log's sync is reported as the last one (#298, #303). An
older server log is read only when the newer ones were searched to their start and hold no job's
end. When a server log's last sync is unknown, the run logs are not read either: the server's sync
could be later than any of them.

A v7 or v8 run's log is searched back the same way, within the same bound, for its last
``Processing`` record (``CompositeSyncPipeline.cs`` at v7.4.0, unscoped at DBG;
``InstanceSyncProcessor.cs`` at v8.8.1, scoped at INF), when its end holds none: a long run logs
each request to Sonarr or Radarr and its response at DBG (``FlurlLoggingEventHandlers.cs`` at
v7.4.0, ``HttpLoggingHandler.cs`` at v8.8.1). The records around that record are read the same way,
with the end; the records between those and the end, if any, are not read, and their length is
reported (``skipped_bytes``, with the end read's first line, which it cuts). If no ``Processing``
record is found within the bound and the log goes back further, the last sync is unknown; an older
run's log is read only when the newer ones were searched to their start and hold none (#305).

A v9 job's problems are the WRN, ERR and FTL records scoped with its instances' names; every
unscoped ``Unexpected sync fault <ref>`` and ``Unexpected sync runner fault <ref>`` record from the
end of the job before to its end (``ServerSyncFaultReporter.cs``, ``SyncJobRunner.cs`` and
``SyncOrchestrator.cs``: an instance's fault is logged unscoped, before its ``Processing`` record
or after its last scoped record); and the records that follow its job line and end with
``for job <guid>`` or ``(job <guid>)`` (``SyncResultLogger.cs``), but not its status lines, which
are reported as statuses. Any other unscoped server record in its window is not the job's. A fault
is logged where it happens and again, by its reference, in the results: it counts once. An
instance with no ``Processing`` record in the window is listed only when its ``Sync instance
<name> completed with fault <ref>`` result names the reference of such a fault record and no
record from the end of the job before to its end is scoped with its name (the scope is pushed just
before ``Processing``, so a scoped record means ``Processing`` was cut off). A job that ends with
no job line has no results, so no such instance is listed for it, but its faults count. A job
that "could not be queued" (``SyncJobLauncher``) is not read as ending a job.

The end read (or the read before a job's end) is :data:`TAIL_BYTES` long, so it can begin in the
middle of a job. Then the records
before it are missing: an instance whose ``Processing`` record was cut is not reported, its
scoped records in the tail are not attributed to it, and ``started`` is the time of the first
``Processing`` record the tail holds. One case can't be told apart: when the tail begins after
such an instance's last scoped record and just before its fault record, it is listed as faulted
and not completed, with no counts.
"""

from __future__ import annotations

import datetime as dt
import os
import re
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from mcparr.config import KindSchema
from mcparr.files import (
    FileReadsStuckError,
    file_names,
    read_at,
    read_in_thread,
    regular_file,
)
from mcparr.kinds.base import Folder, ServiceKind
from mcparr.kinds.common import InstanceInput, choose_instance, text, word
from mcparr.kinds.logtext import lines
from mcparr.masking_policy import ValueKind
from mcparr.tools.registry import ToolContext, ToolError, ToolItem, ToolOutput, ToolSpec, Unreadable
from mcparr.words import counted

KIND: Final = "recyclarr"
TAIL_BYTES: Final = 2 * 1024 * 1024
# How much of the logs, server and run logs together, is searched for a sync from their ends, end
# reads included, in all: about ten days of a v9 server's health-check and request records (#298,
# #305).
SCAN_BYTES: Final = 32 * 1024 * 1024
# How long the logs, server and run logs together, are searched back past their end reads in all
# before the last sync is unknown.
SCAN_SECONDS: Final = 20.0
MAX_ENTRIES: Final = 1000
MAX_FILES: Final = 10  # fixed: half of LogJanitorSettings.MaxFiles' default of 20 (see above)
MAX_INSTANCES: Final = 20
MAX_PROBLEMS: Final = 10

type Source = Literal["server", "cli"]
type Ended = Literal["completed", "fatal", "interrupted", "timed_out", "canceled", "faulted"]
type Level = Literal["warning", "error", "fatal"]
type Unknown = Literal["bound", "changed", "unreadable"]
_LEVELS: Final[dict[str, Level]] = {"WRN": "warning", "ERR": "error", "FTL": "fatal"}
_RANK: Final[dict[Level, int]] = {"fatal": 0, "error": 1, "warning": 2}

_DATE: Final = r"[0-9]{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12][0-9]|3[01])"
_STAMP: Final = rf"({_DATE})_([01][0-9]|2[0-3])-([0-5][0-9])-([0-5][0-9])"
_SERVER_FILE: Final = re.compile(rf"recyclarr-server_{_STAMP}\.debug\.log")
_CLI_FILE: Final = re.compile(rf"recyclarr_{_STAMP}\.debug\.log")
_LEVEL: Final = r"(VRB|DBG|INF|WRN|ERR|FTL)"
_CLOCK: Final = r"((?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9])"
_SERVER_LINE: Final = re.compile(rf"\[({_DATE}) {_CLOCK} {_LEVEL}\] (.*)")
_CLI_LINE: Final = re.compile(rf"\[{_CLOCK} {_LEVEL}\] (.*)")

_GUID: Final = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_JOB: Final = re.compile(rf"Sync job ({_GUID}) completed with status ([A-Za-z]{{1,20}})")
# A record logged with an exception ends with ": <its message>" (LogSetup's template).
_EXCEPTION: Final = r"(?:: .*)?"
_REFERENCE: Final = r"[0-9a-f]{32}"
# An unexpected fault, logged where it happens, unscoped and with its reference
# (ServerSyncFaultReporter.cs and SyncJobRunner.cs at v9.1.0).
_FAULT: Final = re.compile(rf"Unexpected sync (?:runner )?fault ({_REFERENCE}){_EXCEPTION}")
_FAULT_REFERENCE: Final = re.compile(rf"completed with fault ({_REFERENCE})")
# A job that ends without a job line (SyncJobExecution.RunWithTimeLimitAsync).
_UNFINISHED: Final[tuple[tuple[re.Pattern[str], Ended], ...]] = (
    (
        re.compile(
            rf"Sync job {_GUID} exceeded the [0-9.,]{{1,12}}-minute limit "
            rf"\(server\.sync_timeout\) and was canceled \({_REFERENCE}\){_EXCEPTION}"
        ),
        "timed_out",
    ),
    (re.compile(rf"Sync job {_GUID} was canceled \({_REFERENCE}\){_EXCEPTION}"), "canceled"),
    (re.compile(rf"Unexpected sync job fault {_REFERENCE}{_EXCEPTION}"), "faulted"),
)
# A line that ends a job, as bytes, to search a server log back for one without decoding it: the
# line feed before it, then a record whose message is one :func:`_job_end` reads. A line is read
# at most _END_LINE bytes past its start: longer than such a record up to its exception's message,
# and than any Processing record (247 characters at most, each of at most 4 bytes in UTF-8).
_END_LINE: Final = 1024
_END_RECORD: Final = re.compile(
    rb"\n\["
    + f"{_DATE} {_CLOCK} {_LEVEL}".encode()
    + rb"\] (?:"
    + b"|".join(p.pattern.encode() for p in (_JOB, *(u for u, _ in _UNFINISHED)))
    + rb")\r?(?=\n|\Z)"
)
_PROCESSING: Final = re.compile(
    r"(?:(?P<scope>.{1,100}?): )?Processing (?P<service>Sonarr|Radarr) server (?P<name>.{1,100})"
)
# A v7 or v8 run's Processing record, as bytes, to search its log back for one: its scope and
# name have at most 100 characters, so at most 400 bytes. A line it matches is then read whole
# with _PROCESSING (:func:`_is_processing`).
_CLI_PROCESSING: Final = re.compile(
    rb"\n\["
    + f"{_CLOCK} {_LEVEL}".encode()
    + rb"\] (?:[^\n]{1,400}?: )?Processing (?:Sonarr|Radarr) server "
)
_COMPLETED: Final = re.compile(r"Completed at .{1,60}")
_COUNTS: Final = (
    (re.compile(r"Created ([0-9]{1,9}) New Custom Formats"), "custom_formats_created"),
    (re.compile(r"Updated ([0-9]{1,9}) Existing Custom Formats"), "custom_formats_updated"),
    (re.compile(r"Deleted ([0-9]{1,9}) Custom Formats"), "custom_formats_deleted"),
    (re.compile(r"Created ([0-9]{1,9}) Profiles: .*"), "profiles_created"),
    (re.compile(r"Updated ([0-9]{1,9}) Profiles: .*"), "profiles_updated"),
    (
        re.compile(r"Total of ([0-9]{1,9}) sizes were synced for quality definition .+"),
        "sizes_synced",
    ),
)
_UPDATED: Final = {
    "Media naming has been updated": "media_naming_updated",
    "Media management has been updated": "media_management_updated",
}
_ENDED: Final[tuple[tuple[re.Pattern[str], Ended], ...]] = (
    (re.compile(r"Cleaning up logs using max files of [0-9]{1,6}"), "completed"),
    (re.compile(rf"Exiting due to fatal error{_EXCEPTION}"), "fatal"),
    (re.compile(r"Exiting due to signal interrupt"), "interrupted"),
)


class Options(BaseModel):
    model_config = ConfigDict(extra="forbid")

    logs_folder: Annotated[
        str,
        Field(
            min_length=2,
            max_length=1024,
            pattern=r"^/[^\x00-\x1f\x7f]*$",
            title="Logs folder",
            description=(
                "The absolute path of Recyclarr's logs folder on a read-only mount: logs in its "
                "config directory (/config/logs in its container). MCParr reads the debug logs in "
                "its server folder (v9) and cli folder (v7 and v8)"
            ),
        ),
    ]


SCHEMA: Final = KindSchema(
    name=KIND,
    credential_parts=frozenset(),
    required_parts=frozenset(),
    options=Options,
    url_required=False,
)


def paths(options: BaseModel) -> list[Path]:
    if not isinstance(options, Options):
        raise TypeError("not Recyclarr's options")
    return [Folder(options.logs_folder)]


@dataclass(frozen=True)
class _Line:
    time: str  # ISO 8601, Recyclarr's local time
    level: str
    message: str


def _server_lines(content: bytes, cut: bool) -> list[_Line]:
    out = []
    for line in lines(content, cut):
        if (m := _SERVER_LINE.fullmatch(line.removesuffix("\r"))) is not None:
            out.append(_Line(f"{m.group(1)}T{m.group(2)}", m.group(3), m.group(4)))
    return out


def _cli_lines(raw: list[str], began: dt.datetime) -> list[_Line]:
    """Records with no date get the file's: a time earlier than the last one is the next day. A
    record past the last day a date can hold (a log named for 9999-12-31) ends the reading."""
    out = []
    day, last = began.date(), began.time()
    for line in raw:
        if (m := _CLI_LINE.fullmatch(line.removesuffix("\r"))) is None:
            continue
        clock = dt.time.fromisoformat(m.group(1))
        if clock < last:
            try:
                day += dt.timedelta(days=1)
            except OverflowError:
                break
        last = clock
        out.append(_Line(f"{day.isoformat()}T{m.group(1)}", m.group(2), m.group(3)))
    return out


class InstanceSync(ToolItem):
    name: str
    service: Literal["sonarr", "radarr"]
    status: str | None = Field(description="Its status for the job (v9 only)")
    completed: bool = Field(description="True if it logged 'Completed at': its pipelines all ran")
    custom_formats_created: int = 0
    custom_formats_updated: int = 0
    custom_formats_deleted: int = 0
    profiles_created: int = 0
    profiles_updated: int = 0
    sizes_synced: int = Field(default=0, description="Quality sizes changed")
    media_naming_updated: bool = False
    media_management_updated: bool = False
    warnings: int = 0
    errors: int = Field(default=0, description="Errors and fatal errors")


class Problem(ToolItem):
    level: Level
    message: str


class Sync(ToolItem):
    source: Source = Field(description="server: a v9 server log; cli: a v7 or v8 run's log")
    started: str | None = Field(
        description="Recyclarr's local time of the job's first Processing record, if known; if the "
        "end of the log read begins in the middle of a job, of the first one in that part"
    )
    finished: str
    status: str | None = Field(
        description="The job's status (v9 only): Succeeded, Partial, Failed or Blocked"
    )
    ended: Ended | None = Field(
        description="How the run ended. cli: completed (with or without failed instances), fatal "
        "or interrupted (v7), or null if the log does not say. server: timed_out, canceled or "
        "faulted for a job that ended with no status (then status is null), else null"
    )
    instances: list[InstanceSync]
    more_instances: bool
    warnings: int
    errors: int
    problems: list[Problem] = Field(description="Its errors first, then its warnings, as logged")
    more_problems: bool
    skipped_bytes: int = Field(
        default=0,
        description="cli: bytes of a long run's log that were not read, between the part read "
        "around its last Processing record and the first whole line of the end read: counts and "
        "problems there are not counted. 0 if none",
    )


_WHY_UNKNOWN: Final[Mapping[Unknown, str]] = {
    "bound": "a log goes back further than the part of it searched, with no sync in that part",
    "changed": "a log changed while it was read",
    "unreadable": "a log could not be read back to its last sync",
}


class LastRun(ToolOutput):
    instance: str
    last_sync: Sync | None = Field(
        description="The sync that finished last, or null: none found, or not known "
        "(last_sync_known false)"
    )
    last_sync_known: bool = Field(
        description="False if a log's last sync could not be found (unknown_reason says why): "
        "last_sync is null and no older log's sync is reported, since the sync not found could "
        "be the last one"
    )
    unknown_reason: Unknown | None = Field(
        default=None,
        description="Why the last sync is not known, or null if it is. bound: a log was searched "
        "back as far as MCParr searches (32 MiB of logs, 20 seconds) with no sync found, and it "
        "goes back further. changed: a log shrank while it was read. unreadable: the record found "
        "back (a job's end, or a run's last Processing record) was found, but the records "
        "around it could not be read as a sync",
    )
    files_read: int
    searched_bytes: int = Field(description="How much of the logs read was searched for a sync")

    def text(self) -> str:
        if (why := self.unknown_reason) is not None:
            return (
                f"{KIND} {self.instance}: last sync unknown: {_WHY_UNKNOWN[why]} "
                f"({self.searched_bytes} bytes of logs searched in all)"
            )
        if (sync := self.last_sync) is None:
            return f"{KIND} {self.instance}: no sync found in its newest logs"
        state = f"status {sync.status}" if sync.status else f"ended {sync.ended or 'unknown'}"
        out = [
            f"{KIND} {self.instance}: last sync finished {sync.finished} ({state}); "
            f"{counted(sync.warnings, 'warning')}, {counted(sync.errors, 'error')}"
            + (f"; {sync.skipped_bytes} bytes of its log not read" if sync.skipped_bytes else "")
        ]
        for i in sync.instances:
            out.append(
                f"{i.name} ({i.service}): custom formats +{i.custom_formats_created} "
                f"~{i.custom_formats_updated} -{i.custom_formats_deleted}; profiles "
                f"+{i.profiles_created} ~{i.profiles_updated}; sizes {i.sizes_synced}"
                + ("" if i.completed else "; did not complete")
            )
        out.extend(f"{p.level}: {p.message}" for p in sync.problems)
        return "\n".join(out)


@dataclass
class _Instance:
    name: str
    service: Literal["sonarr", "radarr"]
    status: str | None = None
    completed: bool = False
    counts: dict[str, int] = field(default_factory=dict)
    updated: set[str] = field(default_factory=set)
    warnings: int = 0
    errors: int = 0


def _processes(message: str) -> re.Match[str] | None:
    """A ``Processing`` record's match: unscoped (v7 to v8.3) or scoped with its own name."""
    processing = _PROCESSING.fullmatch(message)
    if processing is None or processing.group("scope") not in (None, processing.group("name")):
        return None
    return processing


def _instances(records: list[_Line]) -> dict[str, _Instance]:
    """Each instance's records: those scoped with its name, and (v7) the unscoped records after
    its unscoped ``Processing`` record."""
    found: dict[str, _Instance] = {}
    sizes: list[int] = []
    current: _Instance | None = None
    for record in records:
        if (processing := _processes(record.message)) is not None:
            name = processing.group("name")
            service: Literal["sonarr", "radarr"] = (
                "sonarr" if processing.group("service") == "Sonarr" else "radarr"
            )
            instance = found.setdefault(name, _Instance(name, service))
            if len(name) not in sizes:
                sizes = sorted([*sizes, len(name)], reverse=True)
            # An unscoped Processing (v7) owns the unscoped records after it; a scoped one (v8,
            # v9) owns only its scoped records.
            current = instance if processing.group("scope") is None else None
            continue
        owner, message = _owner(record.message, found, sizes, current)
        if owner is None:
            continue
        if record.level in ("ERR", "FTL"):
            owner.errors += 1
        elif record.level == "WRN":
            owner.warnings += 1
        elif record.level == "INF":
            _count(owner, message)
    return found


def _sizes(names: Iterable[str]) -> list[int]:
    """The lengths of the names, longest first. Of the names of one length, only one can stand at
    a given place in a message, so trying each length, longest first, finds the longest name there
    in time set by the lengths (a name has at most 100 characters), not by how many names there
    are (#275)."""
    return sorted({len(name) for name in names}, reverse=True)


def _owner(
    message: str, found: dict[str, _Instance], sizes: list[int], current: _Instance | None
) -> tuple[_Instance | None, str]:
    """The instance a record belongs to, and its message without the instance's scope. ``sizes``
    is :func:`_sizes` of ``found``."""
    for size in sizes:
        if message.startswith(": ", size) and (instance := found.get(message[:size])) is not None:
            return instance, message[size + 2 :]
    return current, message


def _count(owner: _Instance, message: str) -> None:
    if _COMPLETED.fullmatch(message):
        owner.completed = True
    elif message in _UPDATED:
        owner.updated.add(_UPDATED[message])
    else:
        for pattern, name in _COUNTS:
            if (m := pattern.fullmatch(message)) is not None:
                owner.counts[name] = owner.counts.get(name, 0) + int(m.group(1))
                return


def _problems(records: list[_Line]) -> list[tuple[Level, str]]:
    found = [(_LEVELS[r.level], r.message) for r in records if r.level in _LEVELS]
    return sorted(found, key=lambda p: _RANK[p[0]])  # stable: as logged within a level


def _sync(
    source: Source,
    started: str | None,
    finished: str,
    status: str | None,
    ended: Ended | None,
    instances: dict[str, _Instance],
    records: list[_Line],
) -> Sync:
    problems = _problems(records)
    listed = list(instances.values())
    return Sync(
        source=source,
        started=started,
        finished=finished,
        status=status,
        ended=ended,
        instances=[
            InstanceSync(
                name=text(KIND, "instance.name", i.name, max_length=100) or "",
                service=i.service,
                status=i.status,
                completed=i.completed,
                media_naming_updated="media_naming_updated" in i.updated,
                media_management_updated="media_management_updated" in i.updated,
                warnings=i.warnings,
                errors=i.errors,
                **i.counts,
            )
            for i in listed[:MAX_INSTANCES]
        ],
        more_instances=len(listed) > MAX_INSTANCES,
        warnings=sum(1 for level, _ in problems if level == "warning"),
        errors=sum(1 for level, _ in problems if level != "warning"),
        problems=[
            Problem(level=level, message=text(KIND, "problem.message", m, max_length=300) or "")
            for level, m in problems[:MAX_PROBLEMS]
        ],
        more_problems=len(problems) > MAX_PROBLEMS,
    )


def _job_end(record: _Line) -> tuple[re.Match[str] | None, Ended | None] | None:
    """A record that ends a v9 job: its job line, or a timeout, cancellation or fault."""
    if (job := _JOB.fullmatch(record.message)) is not None:
        return job, None
    for pattern, state in _UNFINISHED:
        if pattern.fullmatch(record.message):
            return None, state
    return None


def parse_server(content: bytes, cut: bool) -> Sync | None:
    """The last sync job in a part of a v9 server log, or None."""
    records = _server_lines(content, cut)
    ends = [(i, e) for i, r in enumerate(records) if (e := _job_end(r)) is not None]
    if not ends:
        return None
    at, (job, ended) = ends[-1]
    # Jobs never overlap, and each instance starts with a Processing record: the job's records
    # run from its first one after the job before ended (which leaves out that job's results, a
    # failed notification and the server's records between jobs) to its end.
    since = ends[-2][0] + 1 if len(ends) > 1 else 0
    first = next((i for i in range(since, at) if _PROCESSING.fullmatch(records[i].message)), at)
    # A job that ended without a job line ended with an error: it is one of the job's.
    last = at if job is not None else at + 1
    live = records[first:last]
    instances = _instances(live)
    sizes = _sizes(instances)
    # A job's own problems are those scoped with an instance's name, every unscoped fault record
    # from the end of the job before to its end (ServerSyncFaultReporter.cs, SyncJobRunner.cs and
    # SyncOrchestrator.cs at v9.1.0: an instance's fault can come before its Processing record or
    # after its Completed record), and the error that ended a job with no job line. Any other
    # unscoped record in its window is the server's (a request log, say).
    picked = [
        (i, records[i])
        for i in range(since, last)
        if (first <= i and _owner(records[i].message, instances, sizes, None)[0] is not None)
        or _FAULT.fullmatch(records[i].message)
    ]
    if job is None and all(i != at for i, _ in picked):
        picked.append((at, records[at]))
    own = [r for _, r in picked]
    after: list[_Line] = []
    if job is not None:
        after = _results(records, since, at, job.group(1), own, instances)
    return _sync(
        "server",
        records[first].time if first < at else None,
        records[at].time,
        None if job is None else word(job.group(2), max_length=20),
        ended,
        instances,
        own + after,
    )


# The shapes of a result record that names an instance (SyncResultLogger.cs): the text before
# the name, and the texts that can follow it.
_CREDITED: Final = (
    ("Sync instance ", (" stopped with ", " completed with fault ")),
    ("Planning outcome for ", (": ",)),
    ("Pipeline outcome for ", ("/",)),
)


def _credit(instances: dict[str, _Instance], sizes: list[int], record: _Line) -> None:
    """Count a result record that names an instance as that instance's: the longest name it holds
    in one of the shapes. ``sizes`` is :func:`_sizes` of ``instances``."""
    message = record.message
    for size in sizes:
        for head, tails in _CREDITED:
            end = len(head) + size
            if (
                message.startswith(head)
                and message.startswith(tails, end)
                and (instance := instances.get(message[len(head) : end])) is not None
            ):
                if record.level == "WRN":
                    instance.warnings += 1
                else:
                    instance.errors += 1
                return


def _results(
    records: list[_Line],
    since: int,
    at: int,
    guid: str,
    own: list[_Line],
    instances: dict[str, _Instance],
) -> list[_Line]:
    """What a job's result records add: instance statuses and the WRN and ERR records that
    follow its job line and name its job id, with the shapes SyncResultLogger.cs writes (v9.1.0).

    A fault is logged once unscoped, with a reference, when it happens (``own`` holds it), and
    again with the same reference in the results: it counts once. An instance with no
    ``Processing`` record in the window is listed only when its own ``Sync instance <name>
    completed with fault <ref>`` result names the reference of an unscoped fault record in the
    job's span, and no record in the span is scoped with its name: the scope is pushed just
    before ``Processing``, so a scoped record means that record was cut off.
    """
    status = re.compile(
        rf"Sync instance (.{{1,100}}) \((Sonarr|Radarr)\) completed with status "
        rf"([A-Za-z]{{1,20}}) for job {guid}"
    )
    faulted = re.compile(
        rf"Sync instance (.{{1,100}}) completed with fault ({_REFERENCE}) for job {guid}"
    )
    # A status line is the job's or an instance's or a pipeline's status, reported elsewhere.
    reported = re.compile(rf".* completed with status [A-Za-z]{{1,20}} for job {guid}")
    result = re.compile(
        rf".* for job {guid}|.*\(job {guid}\)|Sync job {guid} completed with fault {_REFERENCE}"
    )
    seen = {m.group(1) for r in own if (m := _FAULT.fullmatch(r.message)) is not None}
    results = records[at + 1 :]
    services: dict[str, Literal["sonarr", "radarr"]] = {}
    for record in results:
        if (m := status.fullmatch(record.message)) is not None:
            services[m.group(1)] = "sonarr" if m.group(2) == "Sonarr" else "radarr"
    faults = [m.groups() for r in results if (m := faulted.fullmatch(r.message)) is not None]
    scoped = _scopes(records[since:at]) if faults else set()
    for name, ref in faults:
        if name not in instances and name in services and ref in seen and name not in scoped:
            instances[name] = _Instance(name, services[name])
    sizes = _sizes(instances)
    after: list[_Line] = []
    for record in results:
        if (m := status.fullmatch(record.message)) is not None:
            if m.group(1) in instances:
                instances[m.group(1)].status = word(m.group(3), max_length=20)
        elif (
            record.level in _LEVELS
            and result.fullmatch(record.message) is not None
            and reported.fullmatch(record.message) is None
        ):
            found = _FAULT_REFERENCE.search(record.message)
            ref = found.group(1) if found is not None else None
            if ref is not None and ref in seen:
                # Its record is counted already: only the instance it names is credited.
                _credit(instances, sizes, record)
                continue
            if ref is not None:
                seen.add(ref)
            _credit(instances, sizes, record)
            after.append(record)
    return after


def _scopes(records: list[_Line]) -> set[str]:
    """Every name, of at most 100 characters, that a record could be scoped with: each part of
    its message before a ": "."""
    found: set[str] = set()
    for record in records:
        at = record.message.find(": ", 1, 102)
        while at != -1:
            found.add(record.message[:at])
            at = record.message.find(": ", at + 1, 102)
    return found


def parse_cli(content: bytes, cut: bool, began: dt.datetime) -> Sync | None:
    """The sync in a part of a v7 or v8 run's log, or None if the run was no sync."""
    return _cli_sync(lines(content, cut), began, 0)


def _cli_sync(raw: list[str], began: dt.datetime, skipped: int) -> Sync | None:
    """The sync in lines of a v7 or v8 run's log, ``skipped`` bytes of it not read among them."""
    records = _cli_lines(raw, began)
    instances = _instances(records)
    if not instances:
        return None
    ended = next(
        (
            state
            for r in reversed(records)
            for pattern, state in _ENDED
            if pattern.fullmatch(r.message)
        ),
        None,
    )
    sync = _sync("cli", began.isoformat(), records[-1].time, None, ended, instances, records)
    return sync.model_copy(update={"skipped_bytes": skipped}) if skipped else sync


def _began(matched: re.Match[str]) -> dt.datetime | None:
    """The time in a log's name, or None if it is no date (a 30 February)."""
    day, hour, minute, second = matched.groups()
    try:
        return dt.datetime.fromisoformat(f"{day}T{hour}:{minute}:{second}")
    except ValueError:
        return None


def _unreadable(instance: str, error: OSError) -> ToolError:
    """The error names the error's type only: never the path, which is the administrator's."""
    name = type(error).__name__
    return Unreadable(f"{KIND} instance {instance!r}: its logs cannot be read ({name})")


def _newest(instance: str, folder: Path, pattern: re.Pattern[str]) -> list[tuple[str, dt.datetime]]:
    """The newest debug logs in a folder, by the time in their names; none if it is absent."""
    try:
        names = file_names(folder, MAX_ENTRIES)
    except FileNotFoundError:
        return []
    except OSError as error:
        raise _unreadable(instance, error) from None
    dated = [
        (name, began)
        for name in names
        if (m := pattern.fullmatch(name)) is not None and (began := _began(m)) is not None
    ]
    return sorted(dated, key=lambda d: d[1], reverse=True)[:MAX_FILES]


def _last_line(
    fd: int,
    start: int,
    floor: int,
    stop: float,
    wanted: re.Pattern[bytes],
    accept: Callable[[bytes], bool] | None,
) -> tuple[int | None, int, bool]:
    """Where the last line before a log's end read that ``wanted`` matches (and ``accept`` takes,
    if given) starts, how far back the log was searched, and whether it shrank: from ``start``,
    where the end read began (cutting the line there), down to ``floor``, in parts of
    :data:`TAIL_BYTES`, until the monotonic time ``stop``. A part read short means the log shrank
    while it was searched (#303): the search stops before that part.

    One part and the start of the line after it are held at a time, and each line is matched once,
    so the time is linear in the bytes searched (#52).
    """
    high, low = start + 1, start  # a line that starts at the end read's first byte is cut from it
    while low > floor and time.monotonic() < stop:
        low = max(floor, high - TAIL_BYTES)
        # The line feed before the part (data[0], one put there at the file's start) and
        # _END_LINE bytes past it: data[i] is the byte at low - 1 + i.
        data = (
            read_at(fd, low - 1, high - low + 1 + _END_LINE)
            if low > 0
            else b"\n" + read_at(fd, 0, high + _END_LINE)
        )
        if len(data) < high - low + 1:
            return None, min(high, start), True  # the end read was searched whole
        starts: list[int] = []
        for matched in wanted.finditer(data):
            if matched.start() >= high - low:  # a line of the part searched before
                break
            starts.append(matched.start())
        for at in reversed(starts):
            if accept is None or accept(data[at + 1 : at + 1 + _END_LINE].split(b"\n", 1)[0]):
                return low + at, low, False
        high = low
    return None, low, False


def _is_processing(line: bytes) -> bool:
    """Whether a line of a v7 or v8 run's log is an instance's ``Processing`` record."""
    record = _CLI_LINE.fullmatch(line.decode("utf-8", errors="replace").removesuffix("\r"))
    return record is not None and _processes(record.group(3)) is not None


def _whole_lines(part: bytes, at: int) -> bytes:
    """A part read from a log without its last line, which may be cut (and a cut line could read
    as another record), unless that line starts at ``at``, the line it was read for."""
    end = part.rfind(b"\n")
    return part[: end + 1] if end > at else part


def _log(
    path: Path, source: Source, began: dt.datetime, budget: int, stop: float
) -> tuple[Sync | None, int, Unknown | None]:
    """The last sync in a log, how much of it was searched, and why the last sync is not known,
    if it is not: ``bound`` when no sync was found before ``budget`` bytes or ``stop`` and the log
    goes back further, so an earlier one, which could be the last sync, was not read (#298, #305);
    ``changed`` when the log shrank while it was read (#303), with none of the end read counted as
    searched if it shrank then; ``unreadable`` when the line found back (a job's end, or a run's
    last ``Processing`` record) was found but the records read around it are not a sync (#303).

    The end (:data:`TAIL_BYTES`) is read first. If it holds no sync, the log is searched back, and
    every record that starts in the :data:`TAIL_BYTES` before the line found, and
    :data:`TAIL_BYTES` from it, are read:

    - a v9 server log for the last line that ends a job; those are read as the end would be.
    - a v7 or v8 run's log, one run, for its last ``Processing`` record; those are read with the
      end, and the bytes between those and the end's first whole line, if any, are not read
      (``skipped_bytes``).

    Raises OSError.
    """
    server = source == "server"
    with regular_file(path) as fd:
        size = os.fstat(fd).st_size
        floor = max(0, size - budget)
        start = max(floor, size - TAIL_BYTES)
        tail = read_at(fd, start, size - start)
        if len(tail) < size - start:  # the log shrank since its size was read
            return None, 0, "changed"  # none of it was searched
        sync = parse_server(tail, start > 0) if server else parse_cli(tail, start > 0, began)
        if sync is not None or start == 0:
            return sync, size - start, None
        if start == floor:
            return None, size - start, "bound"
        at, low, shrank = (
            _last_line(fd, start, floor, stop, _END_RECORD, None)
            if server
            else _last_line(fd, start, floor, stop, _CLI_PROCESSING, _is_processing)
        )
        if shrank:
            return None, size - low, "changed"
        if at is None:
            return None, size - low, None if low == 0 else "bound"
        # Every record that starts in the TAIL_BYTES before the line: one byte more is read, the
        # line feed that tells whether a record starts there.
        before = max(0, at - TAIL_BYTES - 1)
        # A run's part ends where its end read begins, if it reaches that far.
        joined = not server and at + TAIL_BYTES >= start
        end = start if joined else min(at + TAIL_BYTES, size)
        raw = read_at(fd, before, end - before)
        if len(raw) < end - before:  # the log shrank
            return None, size - low, "changed"
        if server:
            sync = parse_server(_whole_lines(raw, at - before), before > 0)
        elif joined:
            sync = parse_cli(raw + tail, before > 0, began)
        else:
            part = _whole_lines(raw, at - before)
            # Up to where the end read's records begin: its first line is cut, and left out.
            first = tail.find(b"\n") + 1 or len(tail)
            skipped = start + first - before - len(part)
            sync = _cli_sync(lines(part, before > 0) + lines(tail, True), began, skipped)
        return sync, size - low, None if sync is not None else "unreadable"


def find(instance: str, logs: Path) -> tuple[Sync | None, int, int, Unknown | None]:
    """The sync that finished last in the newest logs of both layouts, how many logs were read,
    how many bytes of them were searched, and why the last sync is not known, if it is not (see
    :func:`_log`): then no sync is returned, and no later log is read."""
    try:
        file_names(logs, MAX_ENTRIES)  # the folder itself must be there, a folder, and readable
    except OSError as error:
        raise _unreadable(instance, error) from None
    stop = time.monotonic() + SCAN_SECONDS
    found: list[Sync] = []
    read = searched = 0
    layouts: tuple[tuple[Path, re.Pattern[str], Source], ...] = (
        (logs / "server", _SERVER_FILE, "server"),
        (logs / "cli", _CLI_FILE, "cli"),
    )
    for folder, pattern, source in layouts:
        for name, began in _newest(instance, folder, pattern):
            read += 1
            budget = SCAN_BYTES - searched
            try:
                sync, length, unknown = _log(folder / name, source, began, budget, stop)
            except OSError as error:
                raise _unreadable(instance, error) from None
            searched += length
            if unknown is not None:
                return None, read, searched, unknown
            if sync is not None:
                found.append(sync)
                break
    return max(found, key=lambda s: s.finished, default=None), read, searched, None


async def last_run(context: ToolContext, arguments: InstanceInput) -> LastRun:
    instance = choose_instance(context, KIND, arguments.instance)
    [logs] = context.files(instance)
    try:
        sync, read, searched, unknown = await read_in_thread(find, instance, logs)
    except FileReadsStuckError as error:
        raise _unreadable(instance, error) from None
    return LastRun(
        instance=instance,
        last_sync=sync,
        last_sync_known=unknown is None,
        unknown_reason=unknown,
        files_read=read,
        searched_bytes=searched,
    )


TOOLS: Final = (
    ToolSpec(
        name="recyclarr_last_run",
        title="Recyclarr last run",
        description=(
            "Did Recyclarr's scheduled sync run? Its last sync, from its logs: when it finished "
            "(Recyclarr's local time), "
            "its status, and for each Sonarr or Radarr instance what it synced (custom formats "
            "created, updated and deleted; quality profiles; quality sizes; media naming and "
            "management) and whether it completed; with its warnings and errors. A v9 job that "
            "timed out, was canceled or faulted is reported as such. If a log goes back further "
            "than the part searched (32 MiB of logs in all) with no sync in that part, the last "
            "sync is reported unknown, not an older log's (unknown_reason says why it is "
            "unknown); when a server log's is unknown, no run log's sync is reported either, "
            "since the server's could be later. Recyclarr's logs do not say whether a run was "
            "a preview: one is reported as a sync. MCParr knows when it last ran and not when it "
            "should run (the schedule is not in its logs), so a run that is late cannot be told "
            "from one that is not due."
        ),
        service=KIND,
        input_model=InstanceInput,
        output_model=LastRun,
        run=last_run,
    ),
)

RECYCLARR: Final = ServiceKind(
    values=frozenset(
        {
            ValueKind.ADDRESS,
            ValueKind.EMAIL,
            ValueKind.USER_NAME,
            ValueKind.FILE_PATH,
        }
    ),
    schema=SCHEMA,
    request_list=None,
    probe=None,
    tools=TOOLS,
    paths=paths,
)

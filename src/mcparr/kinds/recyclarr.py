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
  <status> for job <guid>``. A job's live records come before: for each instance, scoped with its
  name, ``Processing <Sonarr|Radarr> server <name>``, the counts, and ``Completed at <date>``.
- ``logs/cli/recyclarr_<yyyy-MM-dd_HH-mm-ss>.debug.log`` (v7 and v8;
  ``FileLogSinkConfigurator.cs``), one file for each run of a command, so one sync at most. The
  time is ``HH:mm:ss``, so the date comes from the file's name. ``Processing ...`` starts each
  instance (unscoped and at DBG in v7, scoped in v8, where every record of an instance is). A run
  that ends normally logs ``Cleaning up logs using max files of <n>``; one that fails logs
  ``Exiting due to fatal error``, and one that is stopped ``Exiting due to signal interrupt``.
  Nothing in the file says whether an instance failed but its ERR records.

The counts are Recyclarr's own messages (``CustomFormatTransactionLogger``,
``QualityProfileLogger``, ``QualitySizeSyncOperation``, the media naming and management
pipelines). ``Completed at`` carries a date in the server's locale, so only the record's own time
is used. Instance names, and warning and error text (which can relay Sonarr's or Radarr's own), are
redacted and fenced.

The log is split on "\\n" only, so a line separator in a message makes no record. But Serilog writes
the rest of a message that holds a newline as lines of their own, with no prefix: text Recyclarr
relays (an error Sonarr or Radarr returns, an exception's message) that held a newline and a whole
record could add that record. That text comes from the administrator's own services and from the
guides Recyclarr syncs, not from a torrent or a title; a sync's counts and statuses are only as
trustworthy as those.

MCParr lists the ``server`` and ``cli`` folders of the ``logs`` folder the administrator names in
the instance's options (on a read-only mount), reads the end (:data:`TAIL_BYTES`) of the newest
debug logs there, at most :data:`MAX_FILES` in each, and reports the sync that finished last.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Final, Literal

import anyio.to_thread
from pydantic import BaseModel, ConfigDict, Field

from mcparr.config import KindSchema
from mcparr.files import file_names, read_tail
from mcparr.kinds.base import ServiceKind
from mcparr.kinds.common import InstanceInput, choose_instance, text, word
from mcparr.kinds.logtext import lines
from mcparr.tools.registry import ToolContext, ToolError, ToolItem, ToolOutput, ToolSpec

KIND: Final = "recyclarr"
TAIL_BYTES: Final = 2 * 1024 * 1024
MAX_ENTRIES: Final = 1000
MAX_FILES: Final = 5
MAX_INSTANCES: Final = 20
MAX_PROBLEMS: Final = 10

type Source = Literal["server", "cli"]
type Ended = Literal["completed", "fatal", "interrupted"]
type Level = Literal["warning", "error", "fatal"]
_LEVELS: Final[dict[str, Level]] = {"WRN": "warning", "ERR": "error", "FTL": "fatal"}
_RANK: Final[dict[Level, int]] = {"fatal": 0, "error": 1, "warning": 2}

_STAMP: Final = r"([0-9]{4}-[0-9]{2}-[0-9]{2})_([0-9]{2})-([0-9]{2})-([0-9]{2})"
_SERVER_FILE: Final = re.compile(rf"recyclarr-server_{_STAMP}\.debug\.log")
_CLI_FILE: Final = re.compile(rf"recyclarr_{_STAMP}\.debug\.log")
_LEVEL: Final = r"(VRB|DBG|INF|WRN|ERR|FTL)"
_CLOCK: Final = r"([0-9]{2}:[0-9]{2}:[0-9]{2})"
_SERVER_LINE: Final = re.compile(rf"\[([0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}) {_CLOCK} {_LEVEL}\] (.*)")
_CLI_LINE: Final = re.compile(rf"\[{_CLOCK} {_LEVEL}\] (.*)")

_GUID: Final = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_JOB: Final = re.compile(rf"Sync job ({_GUID}) completed with status ([A-Za-z]{{1,20}})")
_QUEUED: Final = re.compile(rf"Scheduled sync at .{{1,80}} queued as job ({_GUID})")
# Any record of a job's result (SyncResultLogger) names the job at its end.
_RESULT: Final = re.compile(rf".*(?: for job {_GUID}|\(job {_GUID}\))")
_PROCESSING: Final = re.compile(
    r"(?:(?P<scope>.{1,100}?): )?Processing (?P<service>Sonarr|Radarr) server (?P<name>.{1,100})"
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
    (re.compile(r"Exiting due to fatal error"), "fatal"),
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
    return [Path(options.logs_folder)]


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


def _cli_lines(content: bytes, cut: bool, began: dt.datetime) -> list[_Line]:
    """Records with no date get the file's: a time earlier than the last one is the next day."""
    out = []
    day, last = began.date(), began.time()
    for line in lines(content, cut):
        if (m := _CLI_LINE.fullmatch(line.removesuffix("\r"))) is None:
            continue
        clock = dt.time.fromisoformat(m.group(1))
        if clock < last:
            day += dt.timedelta(days=1)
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
    started: str | None = Field(description="Recyclarr's local time, if known")
    finished: str
    status: str | None = Field(
        description="The job's status (v9 only): Succeeded, Partial, Failed or Blocked"
    )
    ended: Ended | None = Field(
        description="How the run ended (cli only): completed (with or without failed instances), "
        "fatal or interrupted; null if the log does not say"
    )
    instances: list[InstanceSync]
    more_instances: bool
    warnings: int
    errors: int
    problems: list[Problem] = Field(description="Its errors first, then its warnings, as logged")
    more_problems: bool


class LastRun(ToolOutput):
    instance: str
    last_sync: Sync | None = Field(description="The sync that finished last, or null")
    files_read: int

    def text(self) -> str:
        if (sync := self.last_sync) is None:
            return f"{KIND} {self.instance}: no sync found in its newest logs"
        state = f"status {sync.status}" if sync.status else f"ended {sync.ended or 'unknown'}"
        out = [
            f"{KIND} {self.instance}: last sync finished {sync.finished} ({state}); "
            f"{sync.warnings} warnings, {sync.errors} errors"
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


def _instances(records: list[_Line]) -> dict[str, _Instance]:
    """Each instance's records: those scoped with its name, and (v7) the unscoped records after
    its unscoped ``Processing`` record."""
    found: dict[str, _Instance] = {}
    current: _Instance | None = None
    for record in records:
        processing = _PROCESSING.fullmatch(record.message)
        if processing is not None and processing.group("scope") in (None, processing.group("name")):
            name = processing.group("name")
            service: Literal["sonarr", "radarr"] = (
                "sonarr" if processing.group("service") == "Sonarr" else "radarr"
            )
            instance = found.setdefault(name, _Instance(name, service))
            # An unscoped Processing (v7) owns the unscoped records after it; a scoped one (v8,
            # v9) owns only its scoped records.
            current = instance if processing.group("scope") is None else None
            continue
        owner, message = _owner(record.message, found, current)
        if owner is None:
            continue
        if record.level in ("ERR", "FTL"):
            owner.errors += 1
        elif record.level == "WRN":
            owner.warnings += 1
        elif record.level == "INF":
            _count(owner, message)
    return found


def _owner(
    message: str, found: dict[str, _Instance], current: _Instance | None
) -> tuple[_Instance | None, str]:
    """The instance a record belongs to, and its message without the instance's scope."""
    scope, sep, rest = message.partition(": ")
    if sep and scope in found:
        return found[scope], rest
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


def parse_server(content: bytes, cut: bool) -> Sync | None:
    """The last sync job in a part of a v9 server log, or None."""
    records = _server_lines(content, cut)
    ends = [(i, m) for i, r in enumerate(records) if (m := _JOB.fullmatch(r.message)) is not None]
    if not ends:
        return None
    at, job = ends[-1]
    guid = job.group(1)
    # Jobs never overlap: this job's live records are those since the last job ended.
    since = ends[-2][0] + 1 if len(ends) > 1 else 0
    live = [r for r in records[since:at] if _RESULT.fullmatch(r.message) is None]
    instances = _instances(live)
    status = re.compile(
        rf"Sync instance (.{{1,100}}) \((?:Sonarr|Radarr)\) completed with status "
        rf"([A-Za-z]{{1,20}}) for job {guid}"
    )
    for record in records[at + 1 :]:
        if (m := status.fullmatch(record.message)) is not None and m.group(1) in instances:
            instances[m.group(1)].status = word(m.group(2), max_length=20)
    queued = next(
        (r.time for r in live if (m := _QUEUED.fullmatch(r.message)) and m.group(1) == guid), None
    )
    first = next((r.time for r in live if _PROCESSING.fullmatch(r.message)), None)
    return _sync(
        "server",
        queued or first,
        records[at].time,
        word(job.group(2), max_length=20),
        None,
        instances,
        live,
    )


def parse_cli(content: bytes, cut: bool, began: dt.datetime) -> Sync | None:
    """The sync in a part of a v7 or v8 run's log, or None if the run was no sync."""
    records = _cli_lines(content, cut, began)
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
    return _sync("cli", began.isoformat(), records[-1].time, None, ended, instances, records)


def _began(matched: re.Match[str]) -> dt.datetime:
    day, hour, minute, second = matched.groups()
    return dt.datetime.fromisoformat(f"{day}T{hour}:{minute}:{second}")


def _unreadable(instance: str, error: OSError) -> ToolError:
    """The error names the error's type only: never the path, which is the administrator's."""
    name = type(error).__name__
    return ToolError(f"{KIND} instance {instance!r}: its logs cannot be read ({name})")


def _newest(instance: str, folder: Path, pattern: re.Pattern[str]) -> list[re.Match[str]]:
    """The newest debug logs in a folder, by the time in their names; none if it is absent."""
    try:
        names = file_names(folder, MAX_ENTRIES)
    except FileNotFoundError:
        return []
    except OSError as error:
        raise _unreadable(instance, error) from None
    matched = [m for name in names if (m := pattern.fullmatch(name)) is not None]
    return sorted(matched, key=lambda m: m.string, reverse=True)[:MAX_FILES]


def _read(instance: str, folder: Path, name: str) -> tuple[bytes, bool]:
    try:
        return read_tail(folder / name, TAIL_BYTES)
    except OSError as error:
        raise _unreadable(instance, error) from None


def find(instance: str, logs: Path) -> tuple[Sync | None, int]:
    """The sync that finished last in the newest logs of both layouts, and how many were read."""
    try:
        file_names(logs, MAX_ENTRIES)  # the folder itself must be there, a folder, and readable
    except OSError as error:
        raise _unreadable(instance, error) from None
    found: list[Sync] = []
    read = 0
    for folder, pattern in ((logs / "server", _SERVER_FILE), (logs / "cli", _CLI_FILE)):
        for matched in _newest(instance, folder, pattern):
            content, cut = _read(instance, folder, matched.string)
            read += 1
            sync = (
                parse_server(content, cut)
                if pattern is _SERVER_FILE
                else parse_cli(content, cut, _began(matched))
            )
            if sync is not None:
                found.append(sync)
                break
    return max(found, key=lambda s: s.finished, default=None), read


async def last_run(context: ToolContext, arguments: InstanceInput) -> LastRun:
    instance = choose_instance(context, KIND, arguments.instance)
    [logs] = context.files(instance)
    sync, read = await anyio.to_thread.run_sync(find, instance, logs)
    return LastRun(instance=instance, last_sync=sync, files_read=read)


TOOLS: Final = (
    ToolSpec(
        name="recyclarr_last_run",
        title="Recyclarr last run",
        description=(
            "Recyclarr's last sync, from its logs: when it finished (Recyclarr's local time), its "
            "status, and for each Sonarr or Radarr instance what it synced (custom formats "
            "created, updated and deleted; quality profiles; quality sizes; media naming and "
            "management) and whether it completed; with its warnings and errors."
        ),
        service=KIND,
        input_model=InstanceInput,
        output_model=LastRun,
        run=last_run,
    ),
)

RECYCLARR: Final = ServiceKind(
    schema=SCHEMA, request_list=None, probe=None, tools=TOOLS, paths=paths
)

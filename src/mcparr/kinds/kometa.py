"""Kometa (PRD sections 4 and 5): its last finished run, read from its log.

Kometa (MIT; ``kometa.py``, ``modules/logs.py`` and ``modules/log_summary.py``, read 2026-12-16 at
v2.5.5 and v2.2.0; the Report Error path also at v2.0.0 and master) has no API: what it did is in
``logs/meta.log`` in its config directory, in the text format of :mod:`mcparr.kinds.logtext`. Each
run starts a fresh ``meta.log`` and renames the last one to ``meta-1.log`` (up to ``meta-9.log``),
so ``meta.log`` holds the latest run only.

A run is a ``Starting [<HH:MM> |Test |Collections |Libraries ]Run`` separator at its start, and at
its end one separator of four records::

    Finished [<type> ]Run
    Version: <version>[        Newest Version: <version>]
    Start Time: HH:MM:SS YYYY-MM-DD     Finished: HH:MM:SS YYYY-MM-DD     Run Time: <timedelta>

The footer is the last thing a run writes. Just before it, if anything was logged at WARNING or
above, come a ``Warning``, ``Error`` and ``Critical Summary`` (from v2.5.0 after two introduction
lines): rows of ``<count> | <message>``, the message normalised by Kometa. A message can hold a
title, a path or a service's error text, so it is redacted and fenced like any text from a
service.

A logged message cannot pass for these records by holding a line separator (the log is split on
"\\n" only). It can by holding a newline followed by a line that starts with a bar: Kometa writes
that line, and every later line of the same message, with a full prefix of its own
(``modules/logs.py``, ``_log``). So MCParr reads only
the structure Kometa writes at a run's end: a footer that is the file's last record (borders
aside), and the summaries in the unbroken run of summary records just before it. One exception:
a run whose last message before the footer is ``Report Error: <message>`` (Kometa failed while
writing its summaries) has no counts read, and is marked ``report_failed``: what precedes it can
be a stacktrace holding anything. That message can run to several lines, and its later records
carry its first line's file, line and level: the records just before the footer that share the
last one's are all read as one message, and a ``Report Error`` among them counts. A message that
runs past the start of the part read (:data:`TAIL_BYTES`) is reported as failed too, with no
counts: its first line cannot be seen.

MCParr reads the end of ``meta.log`` (:data:`TAIL_BYTES`). If it holds no finished run, a run is
under way (or stopped without finishing): its start is read from the beginning of ``meta.log``
(:data:`HEAD_BYTES`) and the last finished run from the end of ``meta-1.log``, beside it. Both are
in the ``logs`` folder the administrator names in the instance's options, on a read-only mount;
only ``meta.log`` must be there (the interface's Test checks it): a first run has no
``meta-1.log``.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from mcparr.config import KindSchema
from mcparr.files import read_head, read_in_thread, read_tail
from mcparr.kinds.base import ServiceKind, clean_version
from mcparr.kinds.common import InstanceInput, choose_instance, text
from mcparr.kinds.logtext import RUN_TIME, Record, iso, lines, text_record
from mcparr.masking_policy import ValueKind
from mcparr.tools.registry import ToolContext, ToolError, ToolItem, ToolOutput, ToolSpec, Unreadable
from mcparr.words import counted

KIND: Final = "kometa"
CURRENT: Final = "meta.log"
PREVIOUS: Final = "meta-1.log"
TAIL_BYTES: Final = 2 * 1024 * 1024
HEAD_BYTES: Final = 256 * 1024
MAX_PROBLEMS: Final = 20

_TYPE: Final = r"(?:([0-9]{2}:[0-9]{2}|Test|Collections|Libraries) )?"
_STARTING: Final = re.compile(rf"Starting {_TYPE}Run")
_FINISHED: Final = re.compile(rf"Finished {_TYPE}Run")
_VERSION: Final = re.compile(r"Version: ([^ ]{1,64})(?: {8}Newest Version: ([^ ]{1,64}))?")
_CLOCK: Final = r"([0-9]{2}:[0-9]{2}:[0-9]{2}) ([0-9]{4}-[0-9]{2}-[0-9]{2})"
_TIMES: Final = re.compile(
    rf"Start Time: {_CLOCK} {{5}}Finished: {_CLOCK} {{5}}Run Time: ({RUN_TIME})"
)
# A summary's title, centred between runs of the divider character (``--divider``, "=" by
# default); a divider of "|" is stripped with the bars. Any title: a library's summary, the
# overlay and convert summaries, and the three that are counted.
_HEADER: Final = re.compile(
    r"(?:(?P<d>[^\sA-Za-z0-9])(?P=d)* )?(?P<title>[^\s].{0,199}?) Summary(?: (?P=d)+)?"
)
_ROW: Final = re.compile(r"([0-9]{1,9}) \| (.+)")
_REPORT_ERROR: Final = re.compile(r"Report Error:(?: |$)")
_COLUMNS: Final = "Count | Message"
# A border, or a blank line: nothing, or one character repeated.
_BORDER: Final = re.compile(r"(?:(\S)\1*)?")
# The rule under "Count | Message": the divider, a bar, the divider.
_RULE: Final = re.compile(r"(\S)\1*\|\1*")

type RunType = Literal["scheduled", "immediate", "test", "collections", "libraries"]
type Severity = Literal["warning", "error", "critical"]
_SEVERITIES: Final[dict[str, Severity]] = {
    "Warning": "warning",
    "Error": "error",
    "Critical": "critical",
}
_RANK: Final[dict[Severity, int]] = {"critical": 0, "error": 1, "warning": 2}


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
                "The absolute path of Kometa's logs folder on a read-only mount: by default it is "
                "logs in Kometa's config directory (/config/logs in its container). MCParr reads "
                "meta.log and meta-1.log there"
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
        raise TypeError("not Kometa's options")
    # Only the file that must be there: meta-1.log, beside it, comes after a first run.
    return [Path(options.logs_folder) / CURRENT]


def _run_type(matched: re.Match[str]) -> RunType:
    kind = matched.group(1)
    if kind is None:
        return "immediate"
    if kind[0].isdigit():
        return "scheduled"
    return "test" if kind == "Test" else "collections" if kind == "Collections" else "libraries"


class Problem(ToolItem):
    severity: Severity
    count: int
    message: str


class Run(ToolItem):
    type: RunType = Field(
        description=(
            "scheduled (at one of Kometa's run times), immediate (--run), test (--tests), "
            "collections or libraries (only those named)"
        )
    )
    started: str | None
    finished: str
    run_time: str | None = Field(description="H:MM:SS, or 'N days, H:MM:SS'")
    version: str | None
    newest_version: str | None = Field(description="The newest release, when Kometa knew it")
    warnings: int = Field(description="How many warnings the run logged")
    errors: int
    critical: int
    problems: list[Problem] = Field(
        description="The most frequent messages, most severe first, as Kometa summarised them"
    )
    more_problems: bool = Field(description="True if the summary held more messages than these")
    report_failed: bool = Field(
        default=False,
        description="True when the last message before the run's footer is a Report Error, "
        "including one of several lines (Kometa failed while writing its summaries), or when that "
        "message runs past the start of the part of the log read: the counts and messages are "
        "then not read, and show as 0",
    )


class LastRun(ToolOutput):
    instance: str
    last_run: Run | None = Field(description="The last finished run, or null if none was found")
    running: bool = Field(
        description="True if a later run has started and not finished: it is under way, or it "
        "stopped without finishing"
    )
    running_since: str | None = Field(description="When that run started, if known")
    log_missing: bool = Field(
        default=False,
        description="True if meta.log did not exist: a run's rollover has not written its first "
        "record yet, Kometa has not run, or the folder is not Kometa's logs folder. No run is "
        "claimed to be under way",
    )

    def text(self) -> str:
        if (run := self.last_run) is None:
            lines_ = [f"{KIND} {self.instance}: no finished run in its log"]
        else:
            counts = (
                "counts not read"
                if run.report_failed
                else f"{counted(run.warnings, 'warning')}, {counted(run.errors, 'error')}, "
                f"{run.critical} critical"
            )
            lines_ = [
                f"{KIND} {self.instance}: last {run.type} run finished {run.finished}, "
                f"took {run.run_time}; {counts}"
            ]
            lines_.extend(f"{p.severity} x{p.count}: {p.message}" for p in run.problems)
            if run.report_failed:
                lines_.append(
                    "Kometa's report failed while writing its summaries, so its counts are not read"
                )
        if self.log_missing:
            lines_.append("meta.log does not exist yet: no run is known to be under way")
        if self.running:
            lines_.append(f"a run started {self.running_since} and has not finished")
        return "\n".join(lines_)


def _records(content: bytes, cut: bool) -> list[Record]:
    return [r for r in (text_record(line) for line in lines(content, cut)) if r is not None]


def _in_summary(message: str) -> bool:
    """Whether a record is one Kometa writes in its end-of-run summaries."""
    return (
        message == _COLUMNS
        or _BORDER.fullmatch(message) is not None
        or _RULE.fullmatch(message) is not None
        or _HEADER.fullmatch(message) is not None
        or _ROW.fullmatch(message) is not None
    )


def _report_failed(records: list[Record], cut: bool) -> bool:
    """Whether the last message before the footer (its top border aside) is a ``Report Error``.

    Kometa logs that when it fails while writing its summaries. Its stacktrace and any message
    before it can hold anything, so nothing before it is read: not the summaries, and not rows a
    message forged. No Kometa version read (2.0.0 to current) seems able to log it there; the
    flag keeps a future one from being read as clean.

    Its own message can run to several lines, and from a line that starts with a bar each one is
    a record with the first line's source (``modules/logs.py``, ``_log``). So the unbroken run of
    records that share the last one's source is read as one message (or more, logged from the
    same line), and a ``Report Error`` anywhere in it counts. When that run reaches the start of a
    part that began inside the log (``cut``), the message may have started before the read: it is
    reported as failed too, as its first line cannot be seen.
    """
    end = len(records)
    # Borders and blank records (both match _BORDER) hold no message, so they are passed over.
    # When nothing else is left of a part that began inside the log, they can be the later lines
    # of a Report Error whose first line came before the read: that is reported as failed (#292).
    while end > 0 and _BORDER.fullmatch(records[end - 1].message) is not None:
        end -= 1
    if end == 0:
        return cut
    first = end - 1
    while first > 0 and records[first - 1].source == records[end - 1].source:
        first -= 1
    if first == 0 and cut:
        return True
    return any(_REPORT_ERROR.match(r.message) is not None for r in records[first:end])


def _summary_block(records: list[Record]) -> list[Record]:
    """The summaries: the unbroken run of summary records at the end of ``records``.

    It begins after the first record of any other kind: from v2.5.0 the introduction Kometa writes
    before its summaries; before that, a convert summary's last line or a library's table.
    """
    first = len(records)
    while first > 0 and _in_summary(records[first - 1].message):
        first -= 1
    return records[first:]


def _problems(records: list[Record]) -> tuple[dict[Severity, int], list[Problem]]:
    """The totals and rows of the severity summaries in a summary block."""
    totals: dict[Severity, int] = {"warning": 0, "error": 0, "critical": 0}
    rows: list[tuple[Severity, int, str]] = []
    section: Severity | None = None
    for record in records:
        # A row first: one whose message ends in " Summary" (a title can) also fits a header,
        # but a header never starts with a count and a bar.
        if (row := _ROW.fullmatch(record.message)) is not None:
            if section is not None:
                totals[section] += int(row.group(1))
                rows.append((section, int(row.group(1)), row.group(2)))
        elif (header := _HEADER.fullmatch(record.message)) is not None:
            section = _SEVERITIES.get(header.group("title"))
    rows.sort(key=lambda r: _RANK[r[0]])  # stable: Kometa's own order within a severity
    problems = [
        Problem(severity=s, count=n, message=text(KIND, "problem.message", m, max_length=300) or "")
        for s, n, m in rows
    ]
    return totals, problems


def parse(content: bytes, cut: bool) -> Run | None:
    """The last finished run in a part of a log, or None."""
    records = _records(content, cut)
    found = next(
        (
            (i, matched)
            for i in range(len(records) - 1, -1, -1)
            if (matched := _FINISHED.fullmatch(records[i].message)) is not None
        ),
        None,
    )
    if found is None:
        return None
    at, finished = found
    after = records[at + 1 : at + 3]
    if any(_BORDER.fullmatch(r.message) is None for r in records[at + 3 :]):
        return None  # a run's footer is its last record: this one is not a run's end
    version = _VERSION.fullmatch(after[0].message) if after else None
    times = _TIMES.fullmatch(after[1].message) if len(after) > 1 else None
    report_failed = _report_failed(records[:at], cut)
    totals, problems = (
        ({"warning": 0, "error": 0, "critical": 0}, [])
        if report_failed
        else _problems(_summary_block(records[:at]))
    )
    return Run(
        type=_run_type(finished),
        started=f"{times.group(2)}T{times.group(1)}" if times else None,
        finished=f"{times.group(4)}T{times.group(3)}" if times else iso(records[at].time),
        run_time=times.group(5) if times else None,
        version=clean_version(version.group(1)) if version else None,
        newest_version=clean_version(version.group(2)) if version else None,
        warnings=totals["warning"],
        errors=totals["error"],
        critical=totals["critical"],
        problems=problems[:MAX_PROBLEMS],
        more_problems=len(problems) > MAX_PROBLEMS,
        report_failed=report_failed,
    )


def started(content: bytes, cut: bool) -> str | None:
    """When the run at the start of ``meta.log`` started, or None."""
    split = lines(content, False)
    if cut:
        split = split[:-1]  # the read ended inside a line
    for line in split:
        if (record := text_record(line)) is not None and _STARTING.fullmatch(record.message):
            return iso(record.time)
    return None


def _unreadable(instance: str, error: OSError) -> ToolError:
    """The error names the error's type only: never the path, which is the administrator's."""
    name = type(error).__name__
    return Unreadable(f"{KIND} instance {instance!r}: its log cannot be read ({name})")


async def _read(
    instance: str, read: Callable[[Path, int], tuple[bytes, bool]], path: Path, size: int
) -> tuple[bytes, bool]:
    try:
        return await read_in_thread(read, path, size)
    except OSError as error:
        raise _unreadable(instance, error) from None


async def _no_log(instance: str, folder: Path, previous: Path) -> LastRun:
    """``meta.log`` is missing: a run's rollover has not written its first record yet, or Kometa
    has not run. Only a missing folder (a wrong mount) is still an error."""
    try:
        is_folder = await read_in_thread(folder.is_dir)
    except OSError as error:
        raise _unreadable(instance, error) from None
    if not is_folder:
        raise _unreadable(instance, FileNotFoundError())
    try:
        content, cut = await read_in_thread(read_tail, previous, TAIL_BYTES)
    except FileNotFoundError:
        earlier = None
    except OSError as error:
        raise _unreadable(instance, error) from None
    else:
        earlier = parse(content, cut)
    return LastRun(
        instance=instance, last_run=earlier, running=False, running_since=None, log_missing=True
    )


async def last_run(context: ToolContext, arguments: InstanceInput) -> LastRun:
    instance = choose_instance(context, KIND, arguments.instance)
    [current] = context.files(instance)
    previous = current.with_name(PREVIOUS)
    try:
        run = parse(*await read_in_thread(read_tail, current, TAIL_BYTES))
    except FileNotFoundError:
        return await _no_log(instance, current.parent, previous)
    except OSError as error:
        raise _unreadable(instance, error) from None
    if run is not None:
        # A run's meta.log ends with its Finished record; the next run starts a new file.
        return LastRun(instance=instance, last_run=run, running=False, running_since=None)
    since = started(*await _read(instance, read_head, current, HEAD_BYTES))
    try:
        content, cut = await read_in_thread(read_tail, previous, TAIL_BYTES)
    except FileNotFoundError:
        earlier = None  # no meta-1.log yet: this is Kometa's first run
    except OSError as error:
        raise _unreadable(instance, error) from None
    else:
        earlier = parse(content, cut)
    return LastRun(
        instance=instance, last_run=earlier, running=since is not None, running_since=since
    )


TOOLS: Final = (
    ToolSpec(
        name="kometa_last_run",
        title="Kometa last run",
        description=(
            "Did Kometa's scheduled job run? Its last finished run, from its log: its type, "
            "when it started and finished "
            "(Kometa's local time), how long it took, its version, and how many warnings, errors "
            "and critical messages it logged, with the most frequent (report_failed is true "
            "when its last message (all its lines) before the footer is a Report Error, or runs "
            "past the start of the part read: its counts are then not read); and whether a run "
            "is under way. log_missing is true when meta.log does not "
            "exist (a run's rollover has not written its first record yet, Kometa has not run, "
            "or the folder is not Kometa's logs folder): no "
            "run is then claimed to be under way."
        ),
        service=KIND,
        input_model=InstanceInput,
        output_model=LastRun,
        run=last_run,
    ),
)

KOMETA: Final = ServiceKind(
    schema=SCHEMA,
    request_list=None,
    probe=None,
    tools=TOOLS,
    paths=paths,
    values=frozenset(
        {
            ValueKind.ADDRESS,
            ValueKind.EMAIL,
            ValueKind.USER_NAME,
            ValueKind.FILE_PATH,
        }
    ),
)

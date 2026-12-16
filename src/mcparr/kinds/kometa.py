"""Kometa (PRD sections 4 and 5): its last finished run, read from its log.

Kometa (MIT; ``kometa.py``, ``modules/logs.py`` and ``modules/log_summary.py``, read 2026-12-16 at
v2.5.5 and v2.2.0) has no API: what it did is in ``logs/meta.log`` in its config directory, in the
text format of :mod:`mcparr.kinds.logtext`. Each run starts a fresh ``meta.log`` and renames the
last one to ``meta-1.log`` (up to ``meta-9.log``), so ``meta.log`` holds the latest run only.

A run is a ``Starting [<HH:MM> |Test |Collections |Libraries ]Run`` separator at its start, and at
its end one separator of four records::

    Finished [<type> ]Run
    Version: <version>[        Newest Version: <version>]
    Start Time: HH:MM:SS YYYY-MM-DD     Finished: HH:MM:SS YYYY-MM-DD     Run Time: <timedelta>

Just before it, if anything was logged at WARNING or above, an introduction line and then a
``Warning``, ``Error`` and ``Critical Summary``: rows of ``<count> | <message>``, the message
normalised by Kometa. A message can hold a title, a path or a service's error text, so it is
redacted and fenced like any text from a service.

MCParr reads the end of ``meta.log`` (:data:`TAIL_BYTES`). If it holds no finished run, a run is
under way (or stopped without finishing): its start is read from the beginning of ``meta.log``
(:data:`HEAD_BYTES`) and the last finished run from the end of ``meta-1.log``. Both come from the
``logs`` folder the administrator names in the instance's options, on a read-only mount.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Final, Literal

import anyio.to_thread
from pydantic import BaseModel, ConfigDict, Field

from mcparr.config import KindSchema
from mcparr.files import read_head, read_tail
from mcparr.kinds.base import ServiceKind, clean_version
from mcparr.kinds.common import InstanceInput, choose_instance, text
from mcparr.kinds.logtext import RUN_TIME, Record, iso, lines, text_record
from mcparr.tools.registry import ToolContext, ToolError, ToolItem, ToolOutput, ToolSpec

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
_INTRO: Final = "The following errors and warnings were identified during the run."
# A summary's title, centred between runs of the divider character (``--divider``, "=" by
# default); a divider of "|" is stripped with the bars.
_HEADER: Final = re.compile(
    r"(?:(?P<d>[^\sA-Za-z0-9])(?P=d)* )?(?P<title>Warning|Error|Critical|Overlay|Convert) Summary"
    r"(?: (?P=d)+)?"
)
_ROW: Final = re.compile(r"([0-9]{1,9}) \| (.+)")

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
    folder = Path(options.logs_folder)
    return [folder / CURRENT, folder / PREVIOUS]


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


class LastRun(ToolOutput):
    instance: str
    last_run: Run | None = Field(description="The last finished run, or null if none was found")
    running: bool = Field(
        description="True if a later run has started and not finished: it is under way, or it "
        "stopped without finishing"
    )
    running_since: str | None = Field(description="When that run started, if known")

    def text(self) -> str:
        if (run := self.last_run) is None:
            lines_ = [f"{KIND} {self.instance}: no finished run in its log"]
        else:
            lines_ = [
                f"{KIND} {self.instance}: last {run.type} run finished {run.finished}, "
                f"took {run.run_time}; {run.warnings} warnings, {run.errors} errors, "
                f"{run.critical} critical"
            ]
            lines_.extend(f"{p.severity} x{p.count}: {p.message}" for p in run.problems)
        if self.running:
            lines_.append(f"a run started {self.running_since} and has not finished")
        return "\n".join(lines_)


def _records(content: bytes, cut: bool) -> list[Record]:
    return [r for r in (text_record(line) for line in lines(content, cut)) if r is not None]


def _problems(records: list[Record]) -> tuple[dict[Severity, int], list[Problem]]:
    """The totals and rows of the severity summaries in the records before ``Finished``."""
    totals: dict[Severity, int] = {"warning": 0, "error": 0, "critical": 0}
    rows: list[tuple[Severity, int, str]] = []
    section: Severity | None = None
    for record in records:
        if (header := _HEADER.fullmatch(record.message)) is not None:
            section = _SEVERITIES.get(header.group("title"))
        elif section is not None and (row := _ROW.fullmatch(record.message)) is not None:
            totals[section] += int(row.group(1))
            rows.append((section, int(row.group(1)), row.group(2)))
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
    version = _VERSION.fullmatch(after[0].message) if after else None
    times = _TIMES.fullmatch(after[1].message) if len(after) > 1 else None
    # The summary is the records between the run's introduction line and its end, and never
    # reaches back past the run's own start.
    start = max((i for i in range(at) if _STARTING.fullmatch(records[i].message)), default=-1)
    intro = max((i for i in range(start + 1, at) if records[i].message == _INTRO), default=None)
    totals, problems = _problems(records[intro + 1 : at]) if intro is not None else ({}, [])
    return Run(
        type=_run_type(finished),
        started=f"{times.group(2)}T{times.group(1)}" if times else None,
        finished=f"{times.group(4)}T{times.group(3)}" if times else iso(records[at].time),
        run_time=times.group(5) if times else None,
        version=clean_version(version.group(1)) if version else None,
        newest_version=clean_version(version.group(2)) if version else None,
        warnings=totals.get("warning", 0),
        errors=totals.get("error", 0),
        critical=totals.get("critical", 0),
        problems=problems[:MAX_PROBLEMS],
        more_problems=len(problems) > MAX_PROBLEMS,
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
    return ToolError(f"{KIND} instance {instance!r}: its log cannot be read ({name})")


async def _read(
    instance: str, read: Callable[[Path, int], tuple[bytes, bool]], path: Path, size: int
) -> tuple[bytes, bool]:
    try:
        return await anyio.to_thread.run_sync(read, path, size)
    except OSError as error:
        raise _unreadable(instance, error) from None


async def last_run(context: ToolContext, arguments: InstanceInput) -> LastRun:
    instance = choose_instance(context, KIND, arguments.instance)
    current, previous = context.files(instance)
    run = parse(*await _read(instance, read_tail, current, TAIL_BYTES))
    if run is not None:
        # A run's meta.log ends with its Finished record; the next run starts a new file.
        return LastRun(instance=instance, last_run=run, running=False, running_since=None)
    since = started(*await _read(instance, read_head, current, HEAD_BYTES))
    try:
        content, cut = await anyio.to_thread.run_sync(read_tail, previous, TAIL_BYTES)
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
            "Kometa's last finished run, from its log: its type, when it started and finished "
            "(Kometa's local time), how long it took, its version, and how many warnings, errors "
            "and critical messages it logged, with the most frequent; and whether a run is under "
            "way."
        ),
        service=KIND,
        input_model=InstanceInput,
        output_model=LastRun,
        run=last_run,
    ),
)

KOMETA: Final = ServiceKind(schema=SCHEMA, request_list=None, probe=None, tools=TOOLS, paths=paths)

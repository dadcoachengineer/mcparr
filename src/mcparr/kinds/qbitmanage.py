"""qbit_manage (PRD sections 4 and 5): its last finished run, read from its log file.

qbit_manage (MIT; ``qbit_manage.py`` and ``modules/logs.py``, read 2026-12-16 at v4.15.0, v5.0.0
and develop 28776f4) has no API that MCParr uses: what it did is in its log. At the start of a
run it logs ``Starting Run``; at the end, one record per line of::

    Finished Run
    Total <label>: <count>        (one line for each count above zero)
    Executed Commands: <names>    (if any)
    Run Time: H:MM:SS
    Current Time: HH:MM | <n> until the next run at HH:MM    (when scheduled)

in either log format: ``text`` (the default; ``[<time>] [<file>:<line>] [<LEVEL>] | <message> |``,
with separator lines of a divider character) or ``json`` (one object a line, with ``timestamp``
and ``message``). Times are qbit_manage's local time, with no zone.

MCParr reads only the end of the file (:data:`TAIL_BYTES`), from a read-only mount the
administrator names in the instance's options, and returns the last finished run's time, run time
and counts, and whether a run has started since. A count's label can hold a tag name from
qbit_manage's config, so it is redacted and fenced like any text from a service. Nothing else
from the log is returned: no command names, paths, torrent names or messages.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Annotated, Final

from pydantic import BaseModel, ConfigDict, Field

from mcparr.config import KindSchema
from mcparr.files import read_in_thread, read_tail
from mcparr.kinds.base import ServiceKind
from mcparr.kinds.common import InstanceInput, choose_instance, text
from mcparr.kinds.logtext import RUN_TIME, TIME, Record, iso, lines, text_record
from mcparr.masking_policy import ValueKind
from mcparr.tools.registry import ToolContext, ToolItem, ToolOutput, ToolSpec, Unreadable

KIND: Final = "qbitmanage"
TAIL_BYTES: Final = 2 * 1024 * 1024
MAX_COUNTS: Final = 30
# A block is the run's summary: at most one line per count, the commands, the run time, the next
# run and the separators around them.
_MAX_BLOCK_LINES: Final = MAX_COUNTS + 8

_JSON_TIME: Final = re.compile(TIME)
_COUNT: Final = re.compile(r"Total (.{1,100}): ([0-9]{1,12})")
_RUN_TIME: Final = re.compile(rf"Run Time: ({RUN_TIME})")


class Options(BaseModel):
    model_config = ConfigDict(extra="forbid")

    log_file: Annotated[
        str,
        Field(
            min_length=2,
            max_length=1024,
            pattern=r"^/[^\x00-\x1f\x7f]*$",
            title="Log file",
            description=(
                "The absolute path of qbit_manage.log on a read-only mount: by default it is "
                "logs/qbit_manage.log in qbit_manage's config directory"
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
        raise TypeError("not qbit_manage's options")
    return [Path(options.log_file)]


def _record(line: str) -> Record | None:
    """The time and message of one log line, in either format, or None for any other line."""
    if line.startswith("{"):
        try:
            data = json.loads(line)
        except (ValueError, RecursionError):
            return None
        # A line that opens with a brace and parses is a JSON object.
        time, message = data.get("timestamp"), data.get("message")
        if not isinstance(time, str) or not isinstance(message, str):
            return None
        matched = _JSON_TIME.fullmatch(time)
        return Record(matched.group(1), message.strip()) if matched else None
    return text_record(line)


class Count(ToolItem):
    label: str
    count: int


class LastRun(ToolOutput):
    instance: str
    finished: str | None = Field(description="When the last run finished, in qbit_manage's time")
    run_time: str | None = Field(description="How long it took, H:MM:SS")
    counts: list[Count] = Field(description="What it did: only counts above zero are logged")
    running: bool = Field(description="True if a run has started since")
    started: str | None = Field(description="When that run started")
    searched_bytes: int = Field(description="How much of the end of the log was read")

    def text(self) -> str:
        if self.finished is None:
            head = f"{KIND} {self.instance}: no finished run in the end of its log"
        else:
            head = (
                f"{KIND} {self.instance}: last run finished {self.finished}, took {self.run_time}"
            )
        lines = [head]
        lines.extend(f"{c.label}: {c.count}" for c in self.counts)
        if self.running:
            lines.append(f"a run started {self.started} and has not finished")
        return "\n".join(lines)


def _summary(records: list[Record]) -> tuple[str | None, list[Count]]:
    """The run time and counts in the lines after ``Finished Run``."""
    run_time: str | None = None
    counts: list[Count] = []
    for record in records[:_MAX_BLOCK_LINES]:
        if record.message.startswith("Run Time:"):
            # The summary ends here, whatever the value: no later line is this run's.
            matched = _RUN_TIME.fullmatch(record.message)
            run_time = matched.group(1) if matched is not None else None
            break
        if (matched := _COUNT.fullmatch(record.message)) is not None and len(counts) < MAX_COUNTS:
            # The pattern takes at least one character, so text() always fences something.
            label = text(KIND, "count.label", matched.group(1), max_length=100) or ""
            counts.append(Count(label=label, count=int(matched.group(2))))
    return run_time, counts


def parse(
    content: bytes, cut: bool
) -> tuple[Record | None, str | None, list[Count], Record | None]:
    """The last ``Finished Run`` record, its run time and counts, and a later ``Starting Run``."""
    # JSON escapes a newline, and allows the "\r" of a "\r\n" (logtext.lines).
    records = [r for r in (_record(line) for line in lines(content, cut)) if r is not None]
    finished_at = max((i for i, r in enumerate(records) if r.message == "Finished Run"), default=-1)
    started = next(
        (r for r in reversed(records[finished_at + 1 :]) if r.message == "Starting Run"), None
    )
    if finished_at < 0:
        return None, None, [], started
    run_time, counts = _summary(records[finished_at + 1 :])
    return records[finished_at], run_time, counts, started


async def last_run(context: ToolContext, arguments: InstanceInput) -> LastRun:
    instance = choose_instance(context, KIND, arguments.instance)
    [path] = context.files(instance)
    try:
        content, cut = await read_in_thread(read_tail, path, TAIL_BYTES)
    except OSError as error:
        name = type(error).__name__
        raise Unreadable(f"{KIND} instance {instance!r}: its log cannot be read ({name})") from None
    finished, run_time, counts, started = parse(content, cut)
    return LastRun(
        instance=instance,
        finished=iso(finished.time) if finished is not None else None,
        run_time=run_time,
        counts=counts,
        running=started is not None,
        started=iso(started.time) if started is not None else None,
        searched_bytes=len(content),
    )


TOOLS: Final = (
    ToolSpec(
        name="qbitmanage_last_run",
        title="qbit_manage last run",
        description=(
            "Did qbit_manage's scheduled job run? Its last finished run, from its log: when it "
            "finished (its local time), how long it took and what it did (counts above zero), "
            "and whether a run has started since. MCParr knows when it last ran and not when it "
            "should run (the schedule is not in its log), so a run that is late cannot be told "
            "from one that is not due."
        ),
        service=KIND,
        input_model=InstanceInput,
        output_model=LastRun,
        run=last_run,
    ),
)

QBITMANAGE: Final = ServiceKind(
    values=frozenset({ValueKind.ADDRESS, ValueKind.EMAIL, ValueKind.USER_NAME}),
    schema=SCHEMA,
    request_list=None,
    probe=None,
    tools=TOOLS,
    paths=paths,
)

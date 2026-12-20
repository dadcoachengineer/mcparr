"""Kometa: its last finished run, from meta.log (or meta-1.log while a run is under way)."""

from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Any

import pytest
from kind_harness import call, dumped
from pydantic import ValidationError

from mcparr import files
from mcparr.config import Instance
from mcparr.kinds import KINDS
from mcparr.kinds import kometa as km
from mcparr.kinds.kometa import KOMETA, LastRun, Options, paths
from mcparr.tools.registry import ToolError
from mcparr.web import instances as inst

pytestmark = pytest.mark.anyio

WIDTH = 100
SECOND_INTRO = "Search your log for any of the messages below to find where they originated."
FAKE_HEX = "0123456789abcdef0123456789abcdef"


# --- Kometa's log format (modules/logs.py at v2.5.5), rebuilt for the fixtures -----------------


def prefix(time: str, level: str = "INFO", source: str = "kometa.py:758") -> str:
    return f"[{time},412] {'[' + source + ']':<27} {'[' + level + ']':<10} "


def info(time: str, message: str, level: str = "INFO", source: str = "kometa.py:758") -> str:
    """``logger.info``: a message that starts with a bar is written as is, else between bars."""
    if message.startswith("|"):
        return prefix(time, level, source) + f"{message:<{WIDTH - 2}}"
    return prefix(time, level, source) + f"| {message:<{WIDTH - 2}} |"


def logged(time: str, message: str, level: str, source: str) -> list[str]:
    """``_log`` with a message of several lines: its first line is a record, and a later one is
    written after 65 spaces until one starts with a bar. From there each line is a record of its
    own, with the first line's source and level."""
    first, *later = message.split("\n")
    out = [info(time, first, level, source)]
    full = False
    for line in later:
        full = full or line.startswith("|")
        out.append(
            info(time, line, level, source) if full else " " * 65 + f"| {line:<{WIDTH - 2}} |"
        )
    return out


def centered(text: str, sep: str = " ", side_space: bool = True, left: bool = False) -> str:
    if len(text) > WIDTH - 2:
        return text
    space = WIDTH - len(text) - 2
    text = f"{' ' if side_space else sep}{text}{' ' if side_space else sep}"
    if space % 2 == 1:
        text += sep
        space -= 1
    side = space // 2 - 1
    return f"{text}{sep * side}{sep * side}" if left else f"{sep * side}{text}{sep * side}"


def separator(
    time: str,
    text: str | None = None,
    *,
    space: bool = True,
    border: bool = True,
    side_space: bool = True,
    left: bool = False,
    divider: str = "=",
    source: str = "kometa.py:758",
) -> list[str]:
    sep = " " if space else divider
    edge = info(time, f"|{divider * WIDTH}|", source=source)
    out = [edge] if border else []
    if text:
        for part in text.split("\n"):
            middle = centered(part, sep=sep, side_space=side_space, left=left)
            out.append(info(time, f"|{sep}{middle}{sep}|", source=source))
        if border:
            out.append(edge)
    return out


def starting(time: str, kind: str = "05:00 ") -> list[str]:
    return [info(time, "Kometa banner"), *separator(time, f"Starting {kind}Run")]


def summary(time: str, sections: dict[str, list[tuple[int, str]]], divider: str = "=") -> list[str]:
    """The end-of-run summaries (kometa.py, after the run): introduction, then each section."""
    out = [
        *separator(time, space=False, divider=divider),
        info(time, ""),
        info(time, centered("The following errors and warnings were identified during the run.")),
        info(time, centered(SECOND_INTRO)),
        info(time, ""),
    ]
    for title, rows in sections.items():
        out += separator(time, f"{title} Summary", space=False, border=False, divider=divider)
        out += [info(time, ""), info(time, "Count | Message")]
        out += separator(
            time,
            f"{divider * 5}|",
            space=False,
            border=False,
            side_space=False,
            left=True,
            divider=divider,
        )
        out += [info(time, f"{count:>5} | {message}") for count, message in rows]
        out.append(info(time, ""))
    return out


def finished(
    time: str,
    kind: str = "05:00 ",
    *,
    version: str = "Version: 2.5.5        Newest Version: 2.5.6",
    times: str = "Start Time: 05:00:01 2026-12-16     Finished: 05:31:07 2026-12-16     "
    "Run Time: 0:31:06",
) -> list[str]:
    return separator(time, f"Finished {kind}Run\n{version}\n{times}")


PROBLEMS: dict[str, list[tuple[int, str]]] = {
    "Overlay": [(9, "Overlay Error: not counted")],
    "Warning": [(5, "Convert Warning: No TVDb ID Found for Old Show"), (2, "Some warning")],
    "Error": [(3, "Plex Error: no items found")],
    "Critical": [(1, "Config Error: something critical")],
}


def run_log(kind: str = "05:00 ", sections: dict[str, list[tuple[int, str]]] | None = None) -> str:
    lines = [
        *starting("2026-12-16 05:00:01", kind),
        info("2026-12-16 05:10:00", "Processing Movies library"),
        info("2026-12-16 05:10:01", "Plex Error: no items found", level="ERROR"),
        *separator("2026-12-16 05:30:00", "Summary"),
        *separator("2026-12-16 05:30:00", "Movies Summary", space=False, border=False),
        *(summary("2026-12-16 05:31:07", sections) if sections else []),
        *finished("2026-12-16 05:31:07", kind),
    ]
    return "\n".join(lines) + "\n"


def folder(tmp_path: Path, current: str | None, previous: str | None = None) -> Path:
    logs = tmp_path / "logs"
    logs.mkdir(exist_ok=True)
    if current is not None:
        (logs / "meta.log").write_text(current, encoding="utf-8")
    if previous is not None:
        (logs / "meta-1.log").write_text(previous, encoding="utf-8")
    return logs


async def last_run(logs: Path, **arguments: Any) -> LastRun:
    output, _ = await call(KOMETA, "kometa_last_run", {}, arguments, files=[logs / "meta.log"])
    assert isinstance(output, LastRun)
    return output


def fenced(message: str) -> str:
    return f"<<untrusted:kometa.problem.message>>{message}<</>>"


# --- the kind -----------------------------------------------------------------------------------


def test_kometa_is_a_file_kind_with_no_credential() -> None:
    assert KINDS["kometa"] is KOMETA
    assert KOMETA.schema.url_required is False
    assert KOMETA.schema.credential_parts == frozenset()
    assert KOMETA.request_list is None
    assert KOMETA.probe is None
    assert [t.name for t in KOMETA.tools] == ["kometa_last_run"]


def test_meta_log_is_the_path_that_must_be_there() -> None:
    """meta-1.log, beside it, is read too, but a first run has none (the Test checks paths)."""
    assert paths(Options(logs_folder="/mnt/kometa/logs")) == [Path("/mnt/kometa/logs/meta.log")]
    with pytest.raises(TypeError):
        paths(KINDS["qbitmanage"].schema.options(log_file="/x/q.log"))


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"logs_folder": "logs"},
        {"logs_folder": "/"},
        {"logs_folder": "/logs\nmore"},
        {"logs_folder": "/" + "a" * 1024},
        {"logs_folder": "/logs", "extra": 1},
    ],
)
def test_bad_options_are_refused(options: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        Options(**options)


# --- the last run -------------------------------------------------------------------------------


async def test_a_finished_run_is_read_from_meta_log(tmp_path: Path) -> None:
    logs = folder(tmp_path, run_log(sections=PROBLEMS))
    # meta-1.log is not read when meta.log holds a finished run: a FIFO there would hang it.
    os.mkfifo(logs / "meta-1.log")
    output = await last_run(logs)
    assert output.running is False
    assert output.running_since is None
    run = output.last_run
    assert run is not None
    assert run.type == "scheduled"
    assert (run.started, run.finished) == ("2026-12-16T05:00:01", "2026-12-16T05:31:07")
    assert run.run_time == "0:31:06"
    assert (run.version, run.newest_version) == ("2.5.5", "2.5.6")
    assert (run.warnings, run.errors, run.critical) == (7, 3, 1)
    assert [(p.severity, p.count, p.message) for p in run.problems] == [
        ("critical", 1, fenced("Config Error: something critical")),
        ("error", 3, fenced("Plex Error: no items found")),
        ("warning", 5, fenced("Convert Warning: No TVDb ID Found for Old Show")),
        ("warning", 2, fenced("Some warning")),
    ]
    assert run.more_problems is False
    assert "last scheduled run finished 2026-12-16T05:31:07" in output.text()
    assert "7 warnings, 3 errors, 1 critical" in output.text()
    assert "Overlay" not in dumped(output)


@pytest.mark.parametrize(
    ("kind", "shown"),
    [
        ("05:00 ", "scheduled"),
        ("23:59 ", "scheduled"),
        ("", "immediate"),
        ("Test ", "test"),
        ("Collections ", "collections"),
        ("Libraries ", "libraries"),
    ],
)
async def test_each_type_of_run(tmp_path: Path, kind: str, shown: str) -> None:
    output = await last_run(folder(tmp_path, run_log(kind)))
    assert output.last_run is not None
    assert output.last_run.type == shown


@pytest.mark.parametrize("message", ["Finished Weekly Run", "Finished Movies Collection"])
async def test_other_finished_lines_are_not_a_run(tmp_path: Path, message: str) -> None:
    lines = [*starting("2026-12-16 05:00:01"), *separator("2026-12-16 05:01:00", message)]
    output = await last_run(folder(tmp_path, "\n".join(lines)))
    assert output.last_run is None
    assert output.running is True


async def test_a_run_with_nothing_to_report_has_no_problems(tmp_path: Path) -> None:
    output = await last_run(folder(tmp_path, run_log()))
    assert output.last_run is not None
    assert (output.last_run.warnings, output.last_run.errors, output.last_run.critical) == (0, 0, 0)
    assert output.last_run.problems == []


async def test_only_severity_summaries_are_counted(tmp_path: Path) -> None:
    sections = {"Convert": [(4, "Convert Warning: x")], "Overlay": [(6, "Overlay Error: y")]}
    output = await last_run(folder(tmp_path, run_log(sections=sections)))
    assert output.last_run is not None
    assert output.last_run.problems == []
    assert output.last_run.warnings == 0


async def test_summary_lines_before_the_introduction_are_not_counted(tmp_path: Path) -> None:
    """A library named "Error" has an "Error Summary" of its own, in the run's library summary."""
    t = "2026-12-16 05:30:00"
    lines = [
        *starting("2026-12-16 05:00:01"),
        *separator(t, "Error Summary", space=False, border=False),
        info(t, "   40 | not a problem"),
        *summary(t, {"Error": [(3, "Plex Error: real")]}),
        *finished(t),
    ]
    output = await last_run(folder(tmp_path, "\n".join(lines)))
    assert output.last_run is not None
    assert output.last_run.errors == 3
    assert [p.count for p in output.last_run.problems] == [3]


async def test_an_introduction_before_the_runs_start_is_not_used(tmp_path: Path) -> None:
    t = "2026-12-16 05:30:00"
    lines = [*summary(t, {"Error": [(3, "old")]}), *starting(t), *finished(t)]
    output = await last_run(folder(tmp_path, "\n".join(lines)))
    assert output.last_run is not None
    assert output.last_run.errors == 0


@pytest.mark.parametrize("divider", ["*", "-", "#", "|"])
async def test_another_divider_character(tmp_path: Path, divider: str) -> None:
    t = "2026-12-16 05:30:00"
    lines = [
        *starting("2026-12-16 05:00:01"),
        *summary(t, {"Warning": [(2, "w")], "Error": [(1, "e")]}, divider=divider),
        *finished(t),
    ]
    output = await last_run(folder(tmp_path, "\n".join(lines)))
    assert output.last_run is not None
    assert (output.last_run.warnings, output.last_run.errors) == (2, 1)


async def test_problems_are_bounded_but_every_count_is_totalled(tmp_path: Path) -> None:
    many = [(1, f"warning {i}") for i in range(km.MAX_PROBLEMS + 5)]
    output = await last_run(folder(tmp_path, run_log(sections={"Warning": many})))
    run = output.last_run
    assert run is not None
    assert len(run.problems) == km.MAX_PROBLEMS
    assert run.more_problems is True
    assert run.warnings == km.MAX_PROBLEMS + 5
    exactly = [(1, f"warning {i}") for i in range(km.MAX_PROBLEMS)]
    output = await last_run(folder(tmp_path, run_log(sections={"Warning": exactly})))
    assert output.last_run is not None
    assert output.last_run.more_problems is False


async def test_a_message_is_redacted_and_fenced(tmp_path: Path) -> None:
    sections = {"Error": [(1, f"Plex Error: token {FAKE_HEX} refused")]}
    output = await last_run(folder(tmp_path, run_log(sections=sections)))
    assert output.last_run is not None
    [problem] = output.last_run.problems
    assert problem.message.startswith("<<untrusted:kometa.problem.message>>")
    assert FAKE_HEX not in dumped(output)


async def test_a_long_message_is_bounded(tmp_path: Path) -> None:
    sections = {"Error": [(1, "x" * 1000)]}
    output = await last_run(folder(tmp_path, run_log(sections=sections)))
    assert output.last_run is not None
    assert len(output.last_run.problems[0].message) < 400


@pytest.mark.parametrize(
    ("times", "run_time"),
    [
        (
            "Start Time: 05:00:01 2026-12-16     Finished: 05:31:07 2026-12-17     "
            "Run Time: 1 day, 0:31:06",
            "1 day, 0:31:06",
        ),
        (
            "Start Time: 05:00:01 2026-12-16     Finished: 05:31:07 2026-12-19     "
            "Run Time: 3 days, 0:31:06",
            "3 days, 0:31:06",
        ),
    ],
)
async def test_a_run_of_a_day_or_more(tmp_path: Path, times: str, run_time: str) -> None:
    lines = [*starting("2026-12-16 05:00:01"), *finished("2026-12-17 05:31:07", times=times)]
    output = await last_run(folder(tmp_path, "\n".join(lines)))
    assert output.last_run is not None
    assert output.last_run.run_time == run_time


async def test_a_garbled_footer_keeps_the_finish_time_of_its_record(tmp_path: Path) -> None:
    lines = [
        *starting("2026-12-16 05:00:01"),
        *finished("2026-12-16 05:31:07", version="Version: <b>!", times="Start Time: soon"),
    ]
    output = await last_run(folder(tmp_path, "\n".join(lines)))
    run = output.last_run
    assert run is not None
    assert run.finished == "2026-12-16T05:31:07"
    assert (run.started, run.run_time, run.version, run.newest_version) == (None,) * 4


async def test_a_version_with_no_newest(tmp_path: Path) -> None:
    lines = [
        *starting("2026-12-16 05:00:01"),
        *finished("2026-12-16 05:31:07", version="Version: 2.2.0"),
    ]
    output = await last_run(folder(tmp_path, "\n".join(lines)))
    assert output.last_run is not None
    assert (output.last_run.version, output.last_run.newest_version) == ("2.2.0", None)


# --- a run under way ----------------------------------------------------------------------------


def under_way() -> str:
    return "\n".join([*starting("2026-12-16 06:00:01"), info("2026-12-16 06:00:05", "busy")])


async def test_a_run_under_way_reports_the_previous_run(tmp_path: Path) -> None:
    logs = folder(tmp_path, under_way(), previous=run_log(sections=PROBLEMS))
    output = await last_run(logs)
    assert output.running is True
    assert output.running_since == "2026-12-16T06:00:01"
    assert output.last_run is not None
    assert output.last_run.finished == "2026-12-16T05:31:07"
    assert output.last_run.errors == 3
    assert "a run started 2026-12-16T06:00:01 and has not finished" in output.text()


async def test_a_first_run_under_way_has_no_last_run(tmp_path: Path) -> None:
    output = await last_run(folder(tmp_path, under_way()))
    assert (output.running, output.last_run) == (True, None)
    assert "no finished run" in output.text()


async def test_an_empty_meta_log(tmp_path: Path) -> None:
    output = await last_run(folder(tmp_path, ""))
    assert (output.running, output.running_since, output.last_run) == (False, None, None)


async def test_the_start_is_read_only_from_the_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    head = "\n".join(starting("2026-12-16 06:00:01"))
    content = head + "\n" + "x" * 1000
    logs = folder(tmp_path, content)
    monkeypatch.setattr(km, "HEAD_BYTES", len(head) + 5)
    assert (await last_run(logs)).running_since == "2026-12-16T06:00:01"
    # A head that ends inside the starting line does not read that line.
    cut_at = head.rindex("Starting") + 3
    monkeypatch.setattr(km, "HEAD_BYTES", cut_at)
    (logs / "meta.log").write_text(head[:cut_at] + "\n" + "x" * 10, encoding="utf-8")
    assert (await last_run(logs)).running_since is None


async def test_the_start_found_in_a_whole_short_head(tmp_path: Path) -> None:
    """A head that is the whole file keeps its last line."""
    lines = starting("2026-12-16 06:00:01")
    output = await last_run(folder(tmp_path, "\n".join(lines[:3])))
    assert output.running_since == "2026-12-16T06:00:01"


async def test_a_missing_meta_log_is_not_a_run_under_way(tmp_path: Path) -> None:
    logs = folder(tmp_path, None, previous=run_log(sections=PROBLEMS))
    output = await last_run(logs)
    assert output.log_missing is True
    assert (output.running, output.running_since) == (False, None)
    assert output.last_run is not None
    assert output.last_run.errors == 3
    assert "meta.log does not exist yet" in output.text()
    assert "has not finished" not in output.text()


async def test_a_missing_meta_log_and_no_previous_log(tmp_path: Path) -> None:
    output = await last_run(folder(tmp_path, None))
    assert (output.log_missing, output.running, output.last_run) == (True, False, None)


async def test_a_missing_meta_log_with_an_unreadable_previous_log(tmp_path: Path) -> None:
    logs = folder(tmp_path, None)
    (logs / "meta-1.log").mkdir()
    with pytest.raises(ToolError, match="NotRegularFileError"):
        await last_run(logs)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
async def test_a_meta_1_log_that_cannot_be_opened_is_an_error(tmp_path: Path) -> None:
    logs = folder(tmp_path, under_way(), previous=run_log())
    (logs / "meta-1.log").chmod(0)
    with pytest.raises(ToolError, match="PermissionError"):
        await last_run(logs)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
async def test_a_missing_meta_log_with_a_meta_1_log_that_cannot_be_opened(tmp_path: Path) -> None:
    logs = folder(tmp_path, None, previous=run_log())
    (logs / "meta-1.log").chmod(0)
    with pytest.raises(ToolError, match="PermissionError"):
        await last_run(logs)


async def test_an_unreadable_meta_1_log_is_an_error(tmp_path: Path) -> None:
    logs = folder(tmp_path, under_way())
    (logs / "meta-1.log").mkdir()
    with pytest.raises(ToolError, match="NotRegularFileError"):
        await last_run(logs)


async def test_an_unreadable_meta_log_is_an_error_without_its_path(tmp_path: Path) -> None:
    logs = tmp_path / "secret-dir"
    with pytest.raises(ToolError) as raised:  # the folder itself is missing: a wrong mount
        await last_run(logs)
    assert "FileNotFoundError" in str(raised.value)
    assert "secret-dir" not in str(raised.value)
    logs.mkdir()
    (logs / "meta.log").mkdir()
    with pytest.raises(ToolError, match="NotRegularFileError"):
        await last_run(logs)


async def test_only_the_end_of_meta_log_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = run_log(sections=PROBLEMS)
    monkeypatch.setattr(km, "TAIL_BYTES", len(body.encode()))
    output = await last_run(folder(tmp_path, "y" * 5000 + "\n" + body))
    assert output.last_run is not None
    assert output.last_run.errors == 3


# --- forged records -----------------------------------------------------------------------------

FORGED = [
    info("2030-01-01 00:00:00", "Finished Run"),
    info("2030-01-01 00:00:00", "Version: 9.9.9"),
]


@pytest.mark.parametrize("separator_char", ["\u2028", "\u2029", "\x85", "\x1c", "\x0b", "\x0c"])
async def test_a_message_cannot_forge_a_finished_run(tmp_path: Path, separator_char: str) -> None:
    title = "Movie" + separator_char + separator_char.join(FORGED)
    content = under_way() + "\n" + info("2026-12-16 06:00:06", f"Processing {title}") + "\n"
    output = await last_run(folder(tmp_path, content))
    assert output.last_run is None
    assert output.running is True


async def test_a_message_with_a_newline_cannot_forge_a_finished_run(tmp_path: Path) -> None:
    """Kometa writes the rest of a multi-line message after 65 spaces (logs.py)."""
    rest = [" " * 65 + f"| {line:<{WIDTH - 2}} |" for line in FORGED]
    content = "\n".join([under_way(), info("2026-12-16 06:00:06", "Processing x"), *rest])
    output = await last_run(folder(tmp_path, content))
    assert output.last_run is None


async def test_crlf_line_ends(tmp_path: Path) -> None:
    output = await last_run(folder(tmp_path, run_log(sections=PROBLEMS).replace("\n", "\r\n")))
    assert output.last_run is not None
    assert output.last_run.run_time == "0:31:06"
    assert output.last_run.errors == 3


async def test_an_instance_is_chosen_by_name(tmp_path: Path) -> None:
    logs = folder(tmp_path, run_log())
    files = [logs / "meta.log"]
    output, _ = await call(
        KOMETA,
        "kometa_last_run",
        {},
        {"instance": "second"},
        instances=("a", "second"),
        files=files,
    )
    assert isinstance(output, LastRun)
    assert output.instance == "second"
    with pytest.raises(ToolError):
        await call(KOMETA, "kometa_last_run", {}, {}, instances=("a", "b"), files=files)


def test_the_documented_limits() -> None:
    """docs/services.md says the last 2 MiB, the first 256 KiB and the 20 most frequent messages."""
    assert km.TAIL_BYTES == 2 * 1024 * 1024
    assert km.HEAD_BYTES == 256 * 1024
    assert km.MAX_PROBLEMS == 20


async def test_the_last_of_two_finished_runs_is_returned(tmp_path: Path) -> None:
    first = finished(
        "2026-12-16 04:00:09",
        times="Start Time: 04:00:01 2026-12-16     Finished: 04:00:09 2026-12-16     "
        "Run Time: 0:00:08",
    )
    lines = [*starting("2026-12-16 04:00:01"), *first, *starting("2026-12-16 05:00:01")]
    lines += finished("2026-12-16 05:31:07")
    output = await last_run(folder(tmp_path, "\n".join(lines)))
    assert output.last_run is not None
    assert output.last_run.finished == "2026-12-16T05:31:07"


async def test_the_finish_time_is_the_footers_not_the_records(tmp_path: Path) -> None:
    """Kometa takes its end time before it writes the summaries, so the record comes later."""
    lines = [*starting("2026-12-16 05:00:01"), *finished("2026-12-16 05:31:59")]
    output = await last_run(folder(tmp_path, "\n".join(lines)))
    assert output.last_run is not None
    assert output.last_run.finished == "2026-12-16T05:31:07"


async def test_a_head_cut_inside_a_longer_message_is_not_a_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    line = info("2026-12-16 06:00:01", "Starting Run of the Movies library")
    monkeypatch.setattr(km, "HEAD_BYTES", line.index(" of the"))
    output = await last_run(folder(tmp_path, line + "\n" + info("2026-12-16 06:00:02", "busy")))
    assert (output.running, output.running_since) == (False, None)


@pytest.mark.parametrize("between", ["2026 entries were skipped", "7 |", "Processing Movies"])
async def test_summaries_must_end_where_the_footer_begins(tmp_path: Path, between: str) -> None:
    """Kometa writes nothing between its summaries and its footer: rows before another record
    are not the run's summaries."""
    t = "2026-12-16 05:30:00"
    lines = [
        *starting("2026-12-16 05:00:01"),
        *summary(t, {"Error": [(3, "Plex Error: real")]}),
        info(t, between),
        *finished(t),
    ]
    output = await last_run(folder(tmp_path, "\n".join(lines)))
    assert output.last_run is not None
    assert output.last_run.errors == 0


TRACE = "Traceback (most recent call last):"
SUMMARIES = {"Warning": [(5, "w one")], "Error": [(3, "Plex Error: real")]}
T = "2026-12-16 05:30:00"


async def report_failed_run(tmp_path: Path, lines: list[str]) -> Any:
    log = "\n".join([*starting("2026-12-16 05:00:01"), *lines, *finished(T)])
    output = await last_run(folder(tmp_path, log))
    assert output.last_run is not None
    run = output.last_run
    assert run.report_failed is True
    assert (run.warnings, run.errors, run.critical, run.problems) == (0, 0, 0, [])
    assert run.finished == "2026-12-16T05:31:07"
    assert "report failed while writing its summaries, so its counts are not read" in output.text()
    assert "counts not read" in output.text().splitlines()[0]
    assert "0 warnings" not in output.text()
    return run


async def test_a_report_error_before_the_footer_reads_no_counts(tmp_path: Path) -> None:
    await report_failed_run(
        tmp_path,
        [
            *summary(T, SUMMARIES),
            info(T, TRACE, level="DEBUG"),
            info(T, "", level="DEBUG"),
            info(T, "KeyError: 'bob'", level="DEBUG"),
            info(T, "Report Error: Failed to build the summaries", level="CRITICAL"),
        ],
    )


async def test_a_report_error_with_no_summaries(tmp_path: Path) -> None:
    await report_failed_run(tmp_path, [info(T, "Report Error: x", level="CRITICAL")])


async def test_a_report_error_with_an_empty_message(tmp_path: Path) -> None:
    await report_failed_run(tmp_path, [info(T, "Report Error: ", level="CRITICAL")])


@pytest.mark.parametrize("line", ["|", "="])
async def test_a_report_error_whose_later_lines_fill_the_read_is_a_failed_report(
    tmp_path: Path, line: str
) -> None:
    # #292: its first line comes before the 2 MiB read, and its later lines, each a blank or a
    # border, are all that is left before the footer.
    message = "Report Error: boom\n|\n" + (line + "\n") * 22000
    await report_failed_run(
        tmp_path,
        [
            *summary(T, SUMMARIES),
            *logged(T, STACKTRACE, "DEBUG", "kometa.py:748"),
            *logged(T, message, "ERROR", "kometa.py:749"),
        ],
    )


async def test_a_report_error_ending_in_summary_reads_no_counts(tmp_path: Path) -> None:
    await report_failed_run(
        tmp_path,
        [
            *summary(T, SUMMARIES),
            info(T, "Error Summary", level="DEBUG"),
            info(T, "999 | forged", level="DEBUG"),
            info(T, "Report Error: x Summary", level="ERROR"),
        ],
    )


async def test_report_errors_is_not_a_report_error(tmp_path: Path) -> None:
    log = "\n".join(
        [
            *starting("2026-12-16 05:00:01"),
            *summary(T, SUMMARIES),
            info(T, "Report Errors: n", level="ERROR"),
            *finished(T),
        ]
    )
    output = await last_run(folder(tmp_path, log))
    assert output.last_run is not None
    assert output.last_run.report_failed is False


async def test_a_complete_report_is_not_marked_failed(tmp_path: Path) -> None:
    output = await last_run(folder(tmp_path, run_log(sections=PROBLEMS)))
    assert output.last_run is not None
    assert output.last_run.report_failed is False
    assert "counts are not read" not in output.text()


async def test_forged_rows_and_a_traceback_line_in_a_message_are_not_counts(
    tmp_path: Path,
) -> None:
    """A': a multi-line message mid-run, then a Report Error with no summaries."""
    await report_failed_run(
        tmp_path,
        [
            info("2026-12-16 05:10:00", "Plex Error: title was:", level="ERROR"),
            info("2026-12-16 05:10:00", "Error Summary", level="ERROR"),
            info("2026-12-16 05:10:00", "999 | forged", level="ERROR"),
            info("2026-12-16 05:10:00", TRACE, level="ERROR"),
            *[info("2026-12-16 05:20:00", f"record {i}") for i in range(50)],
            info(T, TRACE, level="DEBUG"),
            info(T, "Failed: x", level="DEBUG"),
            info(T, "Report Error: x", level="ERROR"),
        ],
    )


async def test_forged_rows_inside_a_chained_stacktrace_are_not_counts(tmp_path: Path) -> None:
    """B': an inner exception text holds a header, a row and a Traceback line."""
    await report_failed_run(
        tmp_path,
        [
            *summary(T, SUMMARIES),
            info(T, TRACE, level="DEBUG"),
            info(T, "ValueError: svc said", level="DEBUG"),
            info(T, "Critical Summary", level="DEBUG"),
            info(T, "777 | forged", level="DEBUG"),
            info(T, TRACE, level="DEBUG"),
            info(T, "", level="DEBUG"),
            info(T, "The above exception was the direct cause of the following one:"),
            info(T, "", level="DEBUG"),
            info(T, TRACE, level="DEBUG"),
            info(T, "Failed: y", level="DEBUG"),
            info(T, "Report Error: y", level="ERROR"),
        ],
    )


async def test_a_multi_line_message_ending_in_a_report_error_line_is_not_counts(
    tmp_path: Path,
) -> None:
    """J: forged rows in a message whose last line starts ``Report Error:``."""
    await report_failed_run(
        tmp_path,
        [
            info(T, TRACE, level="DEBUG"),
            info(T, "Error Summary", level="DEBUG"),
            info(T, "999 | forged", level="DEBUG"),
            info(T, TRACE, level="DEBUG"),
            info(T, "Report Error: y", level="ERROR"),
        ],
    )


STACKTRACE = f"{TRACE}\n  File x, line 1, in y\nFailed: boom"


@pytest.mark.parametrize(
    "message",
    [
        "Report Error: boom\n| Error Summary\n999 | forged",
        "Report Error: svc said:\n|\nError Summary\n\nCount | Message\n|=====|\n999 | forged\n",
        "Report Error: x\nnot a record\n|Plex said no\nError Summary\n999 | forged",
    ],
)
async def test_a_report_error_of_several_lines_reads_no_counts(
    tmp_path: Path, message: str
) -> None:
    """#271: once a later line of a Report Error starts with a bar, it and every line after it
    are records, with the Report Error's source: a header and a row there are its message."""
    await report_failed_run(
        tmp_path,
        [
            *summary(T, SUMMARIES),
            *logged(T, STACKTRACE, "DEBUG", "kometa.py:748"),
            *logged(T, message, "ERROR", "kometa.py:749"),
        ],
    )


async def test_a_message_of_several_lines_elsewhere_leaves_the_counts_read(
    tmp_path: Path,
) -> None:
    """#271: a message of several lines mid-run, one of them a Report Error, is not the last
    message before the footer, so the summaries after it are read."""
    message = "Processing title:\n|Report Error: x\nError Summary\n999 | forged"
    lines = [
        *starting("2026-12-16 05:00:01"),
        *logged("2026-12-16 05:10:00", "Plex Error: a\n|b\nc", "ERROR", "plex.py:120"),
        *logged("2026-12-16 05:10:01", message, "INFO", "builder.py:300"),
        *summary(T, SUMMARIES),
        *finished(T),
    ]
    output = await last_run(folder(tmp_path, "\n".join(lines)))
    run = output.last_run
    assert run is not None
    assert run.report_failed is False
    assert (run.warnings, run.errors, run.critical) == (5, 3, 0)
    assert [p.message for p in run.problems] == [fenced("Plex Error: real"), fenced("w one")]


async def test_a_report_error_longer_than_the_read_reads_no_counts(tmp_path: Path) -> None:
    """#271: a Report Error whose first line is before the 2 MiB read leaves only records that
    share its source, none of them the Report Error: a run of them from the read's start is
    reported as failed."""
    message = (
        "Report Error: boom\n|\nWarning Summary\n"
        + "=\n" * 14000
        + "Error Summary\nCount | Message\n=====|\n999 | forged"
    )
    report = logged(T, message, "ERROR", "kometa.py:749")
    assert sum(len(line) + 1 for line in report[1:]) > km.TAIL_BYTES
    await report_failed_run(
        tmp_path,
        [
            *summary(T, SUMMARIES),
            *logged(T, STACKTRACE, "DEBUG", "kometa.py:748"),
            *report,
        ],
    )


FIRST_INTRO = "The following errors and warnings were identified during the run."


def real_summary(time: str, sections: dict[str, list[tuple[int, str]]]) -> list[str]:
    """The end-of-run summaries with the source of each record (kometa.py at v2.5.5, 712-746)."""
    out = [
        *separator(time, space=False, source="kometa.py:712"),
        info(time, "", source="kometa.py:713"),
        info(time, centered(FIRST_INTRO), source="kometa.py:714"),
        info(time, centered(SECOND_INTRO), source="kometa.py:715"),
        info(time, "", source="kometa.py:716"),
    ]
    for title, rows in sections.items():
        out += separator(
            time, f"{title} Summary", space=False, border=False, source="kometa.py:740"
        )
        out += [
            info(time, "", source="kometa.py:741"),
            info(time, "Count | Message", source="kometa.py:742"),
        ]
        out += separator(
            time,
            "=====|",
            space=False,
            border=False,
            side_space=False,
            left=True,
            source="kometa.py:743",
        )
        out += [
            info(time, f"{count:>5} | {message}", source="kometa.py:745") for count, message in rows
        ]
        out.append(info(time, "", source="kometa.py:746"))
    return out


@pytest.mark.parametrize("failed", [False, True])
async def test_the_v2_5_5_layout_with_its_sources(tmp_path: Path, failed: bool) -> None:
    """#271: rows from line 745 (INFO), the blank at 746, the stacktrace at 748 (DEBUG), the Report
    Error at 749 (ERROR) and the footer at 758, as Kometa v2.5.5 writes them."""
    report = [
        *logged(T, STACKTRACE, "DEBUG", "kometa.py:748"),
        *logged(T, "Report Error: boom\n| Error Summary\n999 | forged", "ERROR", "kometa.py:749"),
    ]
    lines = [
        *starting("2026-12-16 05:00:01"),
        *real_summary(T, SUMMARIES),
        *(report if failed else []),
        *finished(T),
    ]
    output = await last_run(folder(tmp_path, "\n".join(lines)))
    run = output.last_run
    assert run is not None
    assert run.report_failed is failed
    counts = (0, 0, 0) if failed else (5, 3, 0)
    assert (run.warnings, run.errors, run.critical) == counts
    assert len(run.problems) == (0 if failed else 2)


async def test_an_is_dir_failure_is_an_unreadable_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def stuck(*_: object) -> bool:
        raise files.FileReadsStuckError("too many file reads are under way")

    logs = folder(tmp_path, None)
    monkeypatch.setattr(Path, "is_dir", stuck)
    with pytest.raises(ToolError, match="FileReadsStuckError"):
        await last_run(logs)


def old_summary(time: str) -> list[str]:
    """The end-of-run summaries before v2.5.0 (kometa.py at v2.2.0): no introduction."""
    out = [*separator(time, "Overlay Errors Summary", space=False, border=False)]
    out += [
        info(time, ""),
        info(time, "No Items found for 2 Overlays: ['4K', 'HDR']"),
        info(time, ""),
    ]
    out += separator(time, "Convert Summary", space=False, border=False)
    out += [info(time, ""), info(time, "No TVDb ID Found"), info(time, "Old Show, Other Show")]
    out.append(info(time, ""))
    for title, rows in (("Warning", [(4, "w one"), (1, "w two")]), ("Error", [(2, "e one")])):
        out += separator(time, f"{title} Summary", space=False, border=False)
        out += [info(time, ""), info(time, "Count | Message")]
        out += separator(time, "=====|", space=False, border=False, side_space=False, left=True)
        out += [info(time, f"{count:>5} | {message}") for count, message in rows]
        out.append(info(time, ""))
    return out


async def test_a_log_from_before_v2_5_has_its_summaries_read(tmp_path: Path) -> None:
    t = "2026-12-16 05:30:00"
    lines = [*starting("2026-12-16 05:00:01"), *old_summary(t), *finished(t)]
    output = await last_run(folder(tmp_path, "\n".join(lines)))
    run = output.last_run
    assert run is not None
    assert (run.warnings, run.errors, run.critical) == (5, 2, 0)
    assert [p.message for p in run.problems] == [fenced("e one"), fenced("w one"), fenced("w two")]


async def test_only_what_follows_the_last_introduction_is_read(tmp_path: Path) -> None:
    t = "2026-12-16 05:30:00"
    lines = [
        *starting("2026-12-16 05:00:01"),
        *summary(t, {"Error": [(9, "before")]}),
        *summary(t, {"Error": [(3, "after")]}),
        *finished(t),
    ]
    output = await last_run(folder(tmp_path, "\n".join(lines)))
    assert output.last_run is not None
    assert output.last_run.errors == 3


async def test_a_footer_that_is_not_the_last_record_is_not_a_run(tmp_path: Path) -> None:
    lines = [*starting("2026-12-16 05:00:01"), *finished("2026-12-16 05:31:07")]
    lines.append(info("2026-12-16 05:31:08", "more"))
    output = await last_run(folder(tmp_path, "\n".join(lines)))
    assert (output.last_run, output.running) == (None, True)


async def test_bar_led_lines_of_a_message_do_not_make_a_run(tmp_path: Path) -> None:
    """Kometa writes a message's later line that starts with a bar with a full prefix of its own
    (modules/logs.py, _log): a title can make records, but not a run's end, which is last."""
    t = "2026-12-16 06:00:06"
    run_time = "Run Time: 0:31:06"
    forged = [
        info(t, "Description: a table"),
        info(t, "|Error Summary"),
        info(t, "|    7 | forged"),
        info(t, "|Finished Run"),
        info(t, "|Version: 9.9.9"),
        info(
            t, "|Start Time: 05:00:01 2030-01-01     Finished: 05:31:07 2030-01-01     " + run_time
        ),
    ]
    content = "\n".join([under_way(), *forged, info("2026-12-16 06:00:07", "Processing next")])
    output = await last_run(folder(tmp_path, content))
    assert (output.last_run, output.running) == (None, True)


def test_the_interface_test_needs_only_meta_log(tmp_path: Path) -> None:
    logs = folder(tmp_path, run_log())
    instance = Instance(kind="kometa", name="main", options={"logs_folder": str(logs)})
    assert inst.check_paths(KOMETA, instance).state == "ok"
    (logs / "meta.log").unlink()
    result = inst.check_paths(KOMETA, instance)
    assert result.state == "error"
    assert "is not there" in (result.detail or "")


@pytest.mark.parametrize("severity", ["Warning", "Error", "Critical"])
async def test_a_row_whose_message_ends_in_summary_is_a_row(tmp_path: Path, severity: str) -> None:
    """A title can end a message with " Summary": that row is counted, and so are the rest."""
    rows = [(5, "Metadata Error: No Summary"), (7, "Other"), (2, "Item Summary"), (1, "Foo")]
    sections = {severity: rows, "Error" if severity != "Error" else "Warning": [(3, "x")]}
    output = await last_run(folder(tmp_path, run_log(sections=sections)))
    run = output.last_run
    assert run is not None
    totals = {"Warning": run.warnings, "Error": run.errors, "Critical": run.critical}
    assert totals[severity] == 15
    assert sum(totals.values()) == 18


async def test_another_summary_ends_a_severity_section(tmp_path: Path) -> None:
    t = "2026-12-16 05:30:00"
    lines = [
        *starting("2026-12-16 05:00:01"),
        *summary(t, {"Warning": [(2, "w")], "Playlists": [(40, "not a warning")]}),
        *finished(t),
    ]
    output = await last_run(folder(tmp_path, "\n".join(lines)))
    assert output.last_run is not None
    assert output.last_run.warnings == 2


async def test_a_summary_at_the_first_record_read_is_read(tmp_path: Path) -> None:
    t = "2026-12-16 05:30:00"
    lines = [
        *separator(t, "Error Summary", space=False, border=False),
        info(t, "    3 | e"),
        *finished(t),
    ]
    output = await last_run(folder(tmp_path, "\n".join(lines)))
    assert output.last_run is not None
    assert output.last_run.errors == 3


async def test_too_many_stuck_reads_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #186: with every read place taken, the tool fails at once.
    monkeypatch.setattr(files, "_reads", threading.BoundedSemaphore(1))
    files._reads.acquire()
    with pytest.raises(ToolError, match="FileReadsStuckError"):
        await last_run(folder(tmp_path, under_way()))


class _Places:
    """A stand-in for the read places that grants ``count`` reads and then refuses."""

    def __init__(self, count: int) -> None:
        self.count = count

    def acquire(self, blocking: bool = True) -> bool:
        self.count -= 1
        return self.count >= 0

    def release(self) -> None:
        pass


async def test_the_previous_log_is_read_through_the_capped_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #186: meta.log's tail and head are read, then meta-1.log is the third read.
    monkeypatch.setattr(files, "_reads", _Places(2))
    with pytest.raises(ToolError, match="FileReadsStuckError"):
        await last_run(folder(tmp_path, under_way()))

"""qbit_manage: its last finished run, from the end of its log, in either log format."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

import pytest
from kind_harness import call, dumped
from pydantic import ValidationError

from mcparr import files
from mcparr.kinds import KINDS
from mcparr.kinds import qbitmanage as qbm
from mcparr.kinds.qbitmanage import QBITMANAGE, LastRun, Options, paths
from mcparr.tools.registry import ToolError

pytestmark = pytest.mark.anyio

WIDTH = 100
COUNTS = [
    "Total Torrents Categorized: 4",
    "Total Torrents Tagged: 12",
    "Total noHL Torrents Tagged: 3",
    "Total Unregistered Torrents Removed: 1",
]


def text_line(time: str, message: str, *, level: str = "INFO", separator: bool = False) -> str:
    """A line as qbit_manage's text formatter writes it to its log file (modules/logs.py)."""
    prefix = f"[{time},123] {'[qbit_manage.py:580]':<27} {'[' + level + ']':<10} "
    if separator:
        return prefix + f"{'|' + message.center(WIDTH - 2) + '|':<{WIDTH - 2}}"
    return prefix + f"| {message:<{WIDTH - 2}} |"


def text_block(time: str, lines: list[str]) -> list[str]:
    border = text_line(time, "=" * WIDTH, separator=True)
    return [border, *(text_line(time, line, separator=True) for line in lines), border]


def json_line(time: str, message: str) -> str:
    return json.dumps(
        {
            "timestamp": f"{time},123",
            "level": "INFO",
            "logger": "qBit Manage",
            "source": "logs.py:199",
            "message": message,
        }
    )


def finished(counts: list[str], run_time: str = "0:00:12") -> list[str]:
    return [
        "Finished Run",
        *counts,
        "Executed Commands: cat_update, tag_update, rem_unregistered",
        f"Run Time: {run_time}",
        "Current Time: 10:00 | 30 Minutes until the next run at 10:30",
    ]


def text_log() -> str:
    lines = [
        *text_block("2026-12-16 09:00:00", ["Starting Run"]),
        text_line("2026-12-16 09:00:01", "Torrent: Old.Show.S01 tagged noHL in /data/torrents"),
        *text_block("2026-12-16 09:00:09", finished(["Total Torrents Tagged: 99"], "0:00:09")),
        *text_block("2026-12-16 09:30:00", ["Starting Run"]),
        text_line("2026-12-16 09:30:02", "Torrent: New.Show.S02 category tv"),
        text_line("2026-12-16 09:30:03", "Total Torrents Tagged: 77"),
        *text_block("2026-12-16 09:30:12", finished(COUNTS)),
        text_line("2026-12-16 09:30:13", "Webhook sent"),
        text_line("2026-12-16 09:30:14", "Total Torrents Deleted: 55"),
    ]
    return "\n".join(lines) + "\n"


def json_log() -> str:
    lines = [
        json_line("2026-12-16 09:00:00", "Starting Run"),
        *(json_line("2026-12-16 09:00:09", m) for m in finished(["Total Torrents Tagged: 99"])),
        json_line("2026-12-16 09:30:00", "Starting Run"),
        json_line("2026-12-16 09:30:02", "Torrent: New.Show.S02 category tv"),
        *(json_line("2026-12-16 09:30:12", m) for m in finished(COUNTS)),
    ]
    return "\n".join(lines) + "\n"


def write(tmp_path: Path, content: str | bytes) -> Path:
    path = tmp_path / "qbit_manage.log"
    if isinstance(content, str):
        path.write_text(content, encoding="utf-8")
    else:
        path.write_bytes(content)
    return path


async def last_run(path: Path, **arguments: Any) -> LastRun:
    output, _ = await call(QBITMANAGE, "qbitmanage_last_run", {}, arguments, files=[path])
    assert isinstance(output, LastRun)
    return output


def fenced(label: str) -> str:
    return f"<<untrusted:qbitmanage.count.label>>{label}<</>>"


# --- the kind -----------------------------------------------------------------------------------


def test_qbit_manage_is_a_file_kind_with_no_credential() -> None:
    assert KINDS["qbitmanage"] is QBITMANAGE
    assert QBITMANAGE.request_list is None
    assert QBITMANAGE.probe is None
    assert QBITMANAGE.schema.url_required is False
    assert QBITMANAGE.schema.credential_parts == frozenset()
    assert [t.name for t in QBITMANAGE.tools] == ["qbitmanage_last_run"]
    assert QBITMANAGE.tools[0].requests == ()


def test_the_log_file_is_the_one_path_it_reads() -> None:
    options = Options(log_file="/logs/qbit_manage.log")
    assert paths(options) == [Path("/logs/qbit_manage.log")]
    from mcparr.kinds.servarr import NoOptions

    with pytest.raises(TypeError):
        paths(NoOptions())


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"log_file": "logs/qbit_manage.log"},
        {"log_file": "/"},
        {"log_file": "/logs/qbit\nmanage.log"},
        {"log_file": "/logs/qbit\x00.log"},
        {"log_file": "/" + "x" * 1024},
        {"log_file": "/logs/qbit_manage.log", "extra": 1},
    ],
)
def test_bad_options_are_refused(options: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        Options.model_validate(options)


# --- qbitmanage_last_run ------------------------------------------------------------------------


@pytest.mark.parametrize("log", [text_log, json_log], ids=["text", "json"])
async def test_the_last_finished_run_is_returned(tmp_path: Path, log: Any) -> None:
    content = log()
    output = await last_run(write(tmp_path, content))
    assert output.model_dump() == {
        "instance": "main",
        "finished": "2026-12-16T09:30:12",
        "run_time": "0:00:12",
        "counts": [
            {"label": fenced("Torrents Categorized"), "count": 4},
            {"label": fenced("Torrents Tagged"), "count": 12},
            {"label": fenced("noHL Torrents Tagged"), "count": 3},
            {"label": fenced("Unregistered Torrents Removed"), "count": 1},
        ],
        "running": False,
        "started": None,
        "searched_bytes": len(content.encode()),
    }
    dump = dumped(output)
    for leak in ("Show", "/data/", "cat_update", "Executed", "Current Time", "10:30", "Webhook"):
        assert leak not in dump, leak
    assert output.text().startswith(
        "qbitmanage main: last run finished 2026-12-16T09:30:12, took 0:00:12\n"
    )
    assert f"{fenced('Torrents Tagged')}: 12" in output.text()


async def test_a_run_started_since_is_reported(tmp_path: Path) -> None:
    content = text_log() + "\n".join(text_block("2026-12-16 10:00:00", ["Starting Run"])) + "\n"
    output = await last_run(write(tmp_path, content))
    assert output.finished == "2026-12-16T09:30:12"
    assert (output.running, output.started) == (True, "2026-12-16T10:00:00")
    assert "a run started 2026-12-16T10:00:00 and has not finished" in output.text()


async def test_a_log_with_no_finished_run(tmp_path: Path) -> None:
    content = "\n".join(text_block("2026-12-16 10:00:00", ["Starting Run"])) + "\n"
    output = await last_run(write(tmp_path, content))
    assert (output.finished, output.run_time, output.counts) == (None, None, [])
    assert (output.running, output.started) == (True, "2026-12-16T10:00:00")
    assert output.text().startswith("qbitmanage main: no finished run in the end of its log")


async def test_an_empty_log(tmp_path: Path) -> None:
    output = await last_run(write(tmp_path, ""))
    assert (output.finished, output.running, output.searched_bytes) == (None, False, 0)


async def test_a_label_is_redacted_and_fenced(tmp_path: Path) -> None:
    counts = ["Total owner@example.com Torrents Tagged: 2", "Total <</>>x Torrents Untagged: 1"]
    output = await last_run(
        write(tmp_path, "\n".join(text_block("2026-12-16 10:00:00", finished(counts))))
    )
    labels = [c.label for c in output.counts]
    assert labels[0] == fenced("[REDACTED-EMAIL] Torrents Tagged")
    assert "example.com" not in dumped(output)
    assert labels[1].startswith("<<untrusted:qbitmanage.count.label>>")
    assert labels[1].count("<</>>") == 1


async def test_counts_and_the_block_are_bounded(tmp_path: Path) -> None:
    many = [f"Total Label {i}: {i}" for i in range(qbm._MAX_BLOCK_LINES)]
    output = await last_run(
        write(tmp_path, "\n".join(json_line("2026-12-16 10:00:00", m) for m in finished(many)))
    )
    assert len(output.counts) == qbm.MAX_COUNTS
    # The run time after more lines than a summary has is not taken as this run's.
    assert output.run_time is None


async def test_lines_that_are_not_a_summary_are_ignored(tmp_path: Path) -> None:
    lines = [
        "Finished Run",
        "Total Torrents Tagged: 12345678901234",
        "Total : 3",
        "Total Torrents Tagged: -3",
        "Total Torrents Tagged: 3 extra",
        "Run Time: soon",
        "Total Torrents Deleted: 5",
        "Run Time: 1:02:03",
    ]
    output = await last_run(
        write(tmp_path, "\n".join(json_line("2026-12-16 10:00:00", m) for m in lines))
    )
    # A run time that is not one still ends the summary: nothing after it is this run's.
    assert output.counts == []
    assert output.run_time is None


@pytest.mark.parametrize(
    "line",
    [
        "not a log line Finished Run",
        "{not json",
        "[1, 2]",
        json.dumps({"timestamp": "yesterday", "message": "Finished Run"}),
        json.dumps({"timestamp": "x2026-12-16 10:00:00,123", "message": "Finished Run"}),
        json.dumps({"timestamp": "2026-12-16 10:00:00,123x", "message": "Finished Run"}),
        json.dumps({"timestamp": "2026-12-16 10:00:00,123", "message": 3}),
        json.dumps({"timestamp": 3, "message": "Finished Run"}),
        "[2026-12-16 10:00:00] [x] [INFO] | Finished Run |",
        "                                                                 Finished Run",
    ],
)
async def test_a_line_in_no_known_format_is_ignored(tmp_path: Path, line: str) -> None:
    output = await last_run(write(tmp_path, line + "\n"))
    assert output.finished is None


async def test_only_the_end_of_a_large_log_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(qbm, "TAIL_BYTES", 4096)
    old = "\n".join(text_block("2026-12-16 08:00:00", finished(["Total Torrents Tagged: 1"])))
    filler = "\n".join(text_line("2026-12-16 08:10:00", f"Torrent {i}") for i in range(200))
    recent = "\n".join(text_block("2026-12-16 09:00:00", finished(["Total Torrents Tagged: 2"])))
    output = await last_run(write(tmp_path, f"{old}\n{filler}\n{recent}\n"))
    assert output.searched_bytes == 4096
    assert output.finished == "2026-12-16T09:00:00"
    assert [c.count for c in output.counts] == [2]


async def test_a_cut_first_line_is_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    line = json_line("2026-12-16 10:00:00", "Finished Run")
    # The read begins inside the only line, after its opening brace: nothing is a record.
    monkeypatch.setattr(qbm, "TAIL_BYTES", len(line) + 1 - 1)
    output = await last_run(write(tmp_path, "x" + line))
    assert output.finished is None
    # Read whole, the same line counts.
    monkeypatch.setattr(qbm, "TAIL_BYTES", 1 << 20)
    output = await last_run(write(tmp_path, line))
    assert output.finished == "2026-12-16T10:00:00"


async def test_bytes_that_are_not_utf8_are_replaced(tmp_path: Path) -> None:
    content = b"\xff\xfe" + "\n".join(text_block("2026-12-16 10:00:00", finished(COUNTS))).encode()
    output = await last_run(write(tmp_path, content))
    assert output.finished == "2026-12-16T10:00:00"


async def test_a_log_that_cannot_be_read_is_an_error_without_its_path(tmp_path: Path) -> None:
    missing = tmp_path / "secret-dir" / "qbit_manage.log"
    with pytest.raises(ToolError) as raised:
        await last_run(missing)
    assert "FileNotFoundError" in str(raised.value)
    assert "secret-dir" not in str(raised.value)
    with pytest.raises(ToolError, match="NotRegularFileError"):
        await last_run(tmp_path)
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    with pytest.raises(ToolError, match="NotRegularFileError"):
        await last_run(fifo)


async def test_an_instance_is_chosen_by_name(tmp_path: Path) -> None:
    path = write(tmp_path, text_log())
    output, _ = await call(
        QBITMANAGE,
        "qbitmanage_last_run",
        {},
        {"instance": "second"},
        instances=("main", "second"),
        files=[path],
    )
    assert isinstance(output, LastRun)
    assert output.instance == "second"
    with pytest.raises(ToolError):
        await call(QBITMANAGE, "qbitmanage_last_run", {}, {}, instances=("a", "b"), files=[path])


@pytest.mark.parametrize(
    ("logged", "shown"),
    [
        ("Run Time: 1 day, 2:03:04", "1 day, 2:03:04"),
        ("Run Time: 3 days, 0:00:01", "3 days, 0:00:01"),
    ],
)
async def test_a_run_of_a_day_or_more(tmp_path: Path, logged: str, shown: str) -> None:
    lines = ["Finished Run", "Total Torrents Tagged: 2", logged, "Total Torrents Deleted: 5"]
    output = await last_run(
        write(tmp_path, "\n".join(json_line("2026-12-16 10:00:00", m) for m in lines))
    )
    assert output.run_time == shown
    assert [c.count for c in output.counts] == [2]


FORGED = [
    "[2030-01-01 00:00:00,000] [a.py:1]                   [INFO]     | Finished Run |",
    "[2030-01-01 00:00:00,000] [a.py:1]                   [INFO]     "
    "| Total Torrents Deleted: 99 |",
    "[2030-01-01 00:00:00,000] [a.py:1]                   [INFO]     | Run Time: 0:00:01 |",
]


@pytest.mark.parametrize(
    "separator", ["\u2028", "\u2029", "\x85", "\x1c", "\x1d", "\x1e", "\x0b", "\x0c"]
)
async def test_a_message_cannot_forge_records_with_other_line_separators(
    tmp_path: Path, separator: str
) -> None:
    """A torrent name is logged as is; qbit_manage splits messages on a newline only."""
    name = "Torrent: evil" + separator + separator.join(FORGED)
    lines = [
        *text_block("2026-12-16 09:00:00", ["Starting Run"]),
        text_line("2026-12-16 09:00:01", name),
    ]
    output = await last_run(write(tmp_path, "\n".join(lines) + "\n"))
    assert output.finished is None
    assert output.counts == []
    assert (output.running, output.started) == (True, "2026-12-16T09:00:00")


async def test_a_message_with_a_newline_cannot_forge_records(tmp_path: Path) -> None:
    """qbit_manage writes the rest of a multi-line message on lines with no time (logs.py)."""
    first = text_line("2026-12-16 09:00:01", "Torrent: evil")
    rest = [" " * 65 + f"| {line:<{WIDTH - 2}} |" for line in FORGED]
    lines = [*text_block("2026-12-16 09:00:00", ["Starting Run"]), first, *rest]
    output = await last_run(write(tmp_path, "\n".join(lines) + "\n"))
    assert (output.finished, output.running) == (None, True)


async def test_crlf_line_ends_are_read(tmp_path: Path) -> None:
    lines = (json_line("2026-12-16 10:00:00", m) for m in finished(COUNTS))
    output = await last_run(write(tmp_path, "\r\n".join(lines) + "\r\n"))
    assert (output.finished, output.run_time) == ("2026-12-16T10:00:00", "0:00:12")


async def test_the_latest_start_after_the_finish_is_reported(tmp_path: Path) -> None:
    lines = [
        json_line("2026-12-16 09:00:00", "Finished Run"),
        json_line("2026-12-16 09:30:00", "Starting Run"),
        json_line("2026-12-16 10:00:00", "Starting Run"),
    ]
    output = await last_run(write(tmp_path, "\n".join(lines)))
    assert output.started == "2026-12-16T10:00:00"


async def test_a_cut_read_drops_exactly_the_one_cut_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept = json_line("2026-12-16 10:00:00", "Finished Run")
    content = "a partial line\n" + kept
    monkeypatch.setattr(qbm, "TAIL_BYTES", len(content.encode()) - 2)
    output = await last_run(write(tmp_path, "x" * 10 + content))
    assert output.finished == "2026-12-16T10:00:00"


def test_the_documented_limits() -> None:
    """docs/services.md says 2 MiB; the PR body says at most 30 counts."""
    assert qbm.TAIL_BYTES == 2 * 1024 * 1024
    assert qbm.MAX_COUNTS == 30


async def test_a_line_nested_past_the_recursion_limit_is_skipped(tmp_path: Path) -> None:
    # A brace-led line too deep for the parser is not a record, not an internal error (#163).
    deep = '{"message": ' + "[" * 100_000
    lines = [json_line("2026-12-16 10:00:00", "Starting Run"), deep]
    output = await last_run(write(tmp_path, "\n".join(lines) + "\n"))
    assert output.started == "2026-12-16T10:00:00"


async def test_too_many_stuck_reads_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #186: with every read place taken, the tool fails at once.
    monkeypatch.setattr(files, "_reads", threading.BoundedSemaphore(1))
    files._reads.acquire()
    with pytest.raises(ToolError, match="FileReadsStuckError"):
        await last_run(write(tmp_path, ""))


def summary_log(messages: list[str]) -> str:
    return "\n".join(json_line("2026-12-16 10:00:00", m) for m in ["Finished Run", *messages])


@pytest.mark.parametrize(
    ("logged", "shown"),
    [
        ("Run Time: 100 days, 0:00:00", "100 days, 0:00:00"),
        ("Run Time: 999999 days, 23:59:59", "999999 days, 23:59:59"),
        ("Run Time: 12:34:56", "12:34:56"),
        ("Run Time: 0:00:00", "0:00:00"),
        ("Run Time: 1000000 days, 0:00:00", None),
        ("Run Time: 1 day, 2 days, 0:00:12", None),
        ("Run Time: 123:00:00", None),
        ("Run Time: 0:0:12", None),
        ("Run Time: 0:00:12 extra", None),
        ("Run Time:  0:00:12", None),
    ],
)
async def test_the_run_time_has_the_widths_str_timedelta_writes(
    tmp_path: Path, logged: str, shown: str | None
) -> None:
    output = await last_run(write(tmp_path, summary_log([logged])))
    assert output.run_time == shown


@pytest.mark.parametrize("message", ["  Finished Run", "Finished Run  ", "\tFinished Run\r"])
async def test_a_json_message_is_stripped(tmp_path: Path, message: str) -> None:
    output = await last_run(write(tmp_path, json_line("2026-12-16 10:00:00", message)))
    assert output.finished == "2026-12-16T10:00:00"


@pytest.mark.parametrize(
    ("prefix", "recognized"),
    [
        ("[2026-12-16 10:00:00,123] [a.py:1] [INFO] ", True),
        ("[2026-12-16 10:00:00,123] [a.py:1]   [INFO]   ", True),
        ("[2026-12-16 10:00:00,123] [a.py:1][INFO] ", False),
        ("[2026-12-16 10:00:00,123] [a.py:1] [INFO]", False),
        ("[2026-12-16 10:00:00,123] [] [INFO] ", True),
        (f"[2026-12-16 10:00:00,123] [{'a' * 200}] [INFO] ", True),
        (f"[2026-12-16 10:00:00,123] [{'a' * 201}] [INFO] ", False),
        ("[2026-12-16 10:00:00,123] [a.py:1] [INFOINFOIN] ", True),
        ("[2026-12-16 10:00:00,123] [a.py:1] [INFOINFOINF] ", False),
        ("[2026-12-16 10:00:00,123] [a.py:1] [] ", False),
        ("[2026-12-16 10:00:00,123] [a.py:1] [info] ", False),
    ],
)
async def test_a_text_line_has_the_shape_qbit_manage_writes(
    tmp_path: Path, prefix: str, recognized: bool
) -> None:
    output = await last_run(write(tmp_path, prefix + "| Finished Run |\n"))
    assert (output.finished is not None) is recognized


LABEL_100 = ("ab " * 34)[:99] + "z"


@pytest.mark.parametrize(
    ("message", "label", "count"),
    [
        ("Total A: 1", "A", 1),
        ("Total " + LABEL_100 + ": 7", LABEL_100, 7),
        ("Total " + LABEL_100 + "z: 7", None, None),
        ("Total A: 123456789012", "A", 123456789012),
        ("Total A: 1234567890123", None, None),
    ],
)
async def test_a_count_line_has_the_widths_of_qbit_manage_labels(
    tmp_path: Path, message: str, label: str | None, count: int | None
) -> None:
    output = await last_run(write(tmp_path, summary_log([message])))
    if label is None:
        assert output.counts == []
    else:
        assert [(c.label, c.count) for c in output.counts] == [(fenced(label), count)]


@pytest.mark.parametrize(
    ("lines_before", "taken"), [(qbm._MAX_BLOCK_LINES - 1, True), (qbm._MAX_BLOCK_LINES, False)]
)
async def test_the_run_time_is_found_only_within_the_block(
    tmp_path: Path, lines_before: int, taken: bool
) -> None:
    # Lines after "Finished Run" that are no count: the block is 38 lines, the run time included.
    filler = ["Executed Commands: x"] * lines_before
    output = await last_run(write(tmp_path, summary_log([*filler, "Run Time: 0:00:12"])))
    assert output.run_time == ("0:00:12" if taken else None)


def test_the_block_holds_a_line_a_count_the_commands_the_run_time_and_the_separators() -> None:
    assert qbm._MAX_BLOCK_LINES == 38


async def test_the_thirtieth_count_is_kept_and_the_thirty_first_is_not(tmp_path: Path) -> None:
    thirty_one = [f"Total Label {i}: {i}" for i in range(31)]
    output = await last_run(write(tmp_path, summary_log([*thirty_one, "Run Time: 0:00:12"])))
    assert [c.count for c in output.counts] == list(range(30))
    assert output.run_time == "0:00:12"

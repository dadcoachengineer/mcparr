"""OpenAudible: its status file, the end of its XML log, and the modified time of its library.

Every value below is made up: the structure is OpenAudible 5.4's (#247), the content is not.
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

import pytest
from kind_harness import call, dumped
from pydantic import ValidationError

from mcparr import files
from mcparr.kinds import KINDS
from mcparr.kinds import openaudible as oa
from mcparr.kinds.openaudible import OPENAUDIBLE, OpenAudibleStatus, Options, StatusInput, paths
from mcparr.tools.registry import ToolError
from mcparr.web.instances import KIND_LABELS

pytestmark = pytest.mark.anyio

# What the log holds that must never come back.
ACCOUNT = "Fake Listener"
DEVICE = "FAKEDEVICE0000AAAA"
STATE_TOKEN = "0" * 24 + "deadbeef" * 3
BOOK_PATH = "/data/audiobooks/books/Secret_Folder/The_Example_Book.m4b"
FFMPEG = "/config/OpenAudible/bin/ffmpeg"
LEAKED_KEY = "fake-activation-bytes-0000"

HEADER = (
    '<?xml version="1.0" encoding="UTF-8" standalone="no"?>\n'
    '<!DOCTYPE log SYSTEM "logger.dtd">\n<log>\n'
)
STATS = "size:{size} remain:{remain} success:{success} fail:{fail} threads:1 jobs:{size}"


def record(
    sequence: int,
    second: int,
    cls: str,
    method: str,
    message: str,
    *,
    level: str = "INFO",
    date: str | None = None,
) -> str:
    """A record as java.util.logging's XMLFormatter writes it."""
    when = (
        date
        if date is not None
        else f"2026-12-16T13:{second // 60:02d}:{second % 60:02d}.123456789Z"
    )
    return (
        "<record>\n"
        f"  <date>{when}</date>\n"
        f"  <millis>1797515699123</millis>\n"
        f"  <nanos>456789</nanos>\n"
        f"  <sequence>{sequence}</sequence>\n"
        f"  <logger>org.openaudible.{cls}</logger>\n"
        f"  <level>{level}</level>\n"
        f"  <class>org.openaudible.desktop.{cls}</class>\n"
        f"  <method>{escape(method)}</method>\n"
        "  <thread>1</thread>\n"
        f"  <message>{escape(message)}</message>\n"
        "</record>\n"
    )


def stats(size: int, remain: int, success: int, fail: int) -> str:
    return STATS.format(size=size, remain=remain, success=success, fail=fail)


def sample_log() -> str:
    """A start, a sync, a download and a conversion, as OpenAudible logs them."""
    records = [
        ("AudibleGUI", "<init>", "audible desktop 5.4 linux"),
        ("SimpleProcess", "<init>", "Running: uname -m"),
        ("BookLibrary", "load", f"Loading {BOOK_PATH}"),
        (
            "API",
            "renewCredentials",
            "exp=Expired Wed Dec 16 07:00:00 CST 2026 now=Wed Dec 16 07:54:59 CST 2026 "
            f"delta=0 hours, 54 minute(s) and 59 seconds {LEAKED_KEY}",
        ),
        ("AudibleGUI", "idle", "Idle auto refresh library"),
        ("APIManager", "library", f"Scanning 1 account(s). [api us {DEVICE} {ACCOUNT}]"),
        ("APIManager", "library", f"Scanning {ACCOUNT}"),
        (
            "LibraryScanner",
            "library",
            f"getting library changes from API, state token {STATE_TOKEN}",
        ),
        ("LibraryScanner", "library", "New books: 2 updated: 1 (any change: 3)"),
        (
            "LibraryScanner",
            "library",
            "Scan of library complete. Books not in library:0 meta errors:1",
        ),
        (
            "ThreadedQueue",
            "run",
            f"Starting job MetaJob The Example Book MetaQueue {stats(2, 2, 0, 0)}",
        ),
        (
            "Audible",
            "jobCompleted",
            f"MetaQueue completed:The Example Book MetaQueue {stats(2, 1, 1, 0)}",
        ),
        ("BookLibrary", "save", f"Saved books {BOOK_PATH}"),
        (
            "DownloadJob",
            "download",
            f"Downloaded {BOOK_PATH}=00ff time=12 Kbps=900 The Example Book",
        ),
        (
            "Audible",
            "jobCompleted",
            f"DownloadQueue completed:The Example Book DownloadQueue {stats(1, 0, 1, 0)}",
        ),
        ("ThreadedQueue", "drain", f"Drained queue: DownloadQueue {stats(1, 0, 1, 0)} in 12034"),
        ("SimpleProcess", "<init>", f"Running: {FFMPEG} -i {BOOK_PATH}"),
        ("MetaTags", "createMetaData", f"meta data: ;FFMETADATA1\nartist={ACCOUNT}\n"),
        (
            "Audible",
            "jobCompleted",
            f"ConvertQueue completed:The Example Book ConvertQueue {stats(1, 0, 1, 0)}",
        ),
    ]
    body = "".join(record(i, i, *r) for i, r in enumerate(records))
    # OpenAudible is running: the log has no closing </log>.
    return HEADER + body


def status_json(**changes: Any) -> dict[str, Any]:
    fields = {
        "Books": "496",
        "Hours": "4,210",
        "AAX_Files": "12",
        "M4B_Files": "480",
        "M4A_Files": "0",
        "MP3_Files": "3",
        "PDFs": "4/9",
        "Podcasts": "1",
        "AYCE": "0",
        "Ignored": "2",
        "Missing_Links": "5",
        "To_Download": "1",
        "To_Convert": "0",
        "Downloading": "",
        "Converting": "",
        "Duplicates": "",
        "Removed_From_Audible": "",
        "Has_Transcripts": "",
        "Can_Upgrade": "",
        "Connected": "Yes",
        "License": "Valid",
    }
    fields.update(changes)
    return {
        "version": "5.4",
        "quit": False,
        "last_cmd": 0,
        "command_file": "/config/OpenAudible/secret-commands.json",
        "commands": ["Quit", "Sync_Quick", "Download_All", "Cancel_All_Jobs"],
        "command_example": ["Sync_Quick", "Download_All"],
        "queues": {},
        "status": fields,
    }


STATUS_TIME = datetime(2026, 12, 16, 6, 53, 20, tzinfo=UTC).timestamp()
LIBRARY_TIME = datetime(2026, 12, 16, 9, 40, tzinfo=UTC).timestamp()


def install(
    tmp_path: Path, log: str | bytes | None = None, status: object | None = None
) -> tuple[Path, Path]:
    status_path = tmp_path / "status.json"
    status_path.write_text(json.dumps(status if status is not None else status_json()))
    os.utime(status_path, (STATUS_TIME, STATUS_TIME))
    log_path = tmp_path / "log.txt"
    content = sample_log() if log is None else log
    if isinstance(content, str):
        log_path.write_text(content, encoding="utf-8")
    else:
        log_path.write_bytes(content)
    return status_path, log_path


async def run(
    status_path: Path, log_path: Path, *, library: str | None = None, **arguments: Any
) -> OpenAudibleStatus:
    options: dict[str, Any] = {"status_file": str(status_path), "log_file": str(log_path)}
    if library is not None:
        options["library_file"] = library
    output, _ = await call(
        OPENAUDIBLE,
        "openaudible_status",
        {},
        arguments,
        files=[status_path, log_path],
        options=options,
    )
    assert isinstance(output, OpenAudibleStatus)
    return output


def fenced(field: str, value: str) -> str:
    return f"<<untrusted:openaudible.{field}>>{value}<</>>"


# --- the kind -----------------------------------------------------------------------------------


def test_openaudible_is_a_file_kind_with_no_credential() -> None:
    assert KINDS["openaudible"] is OPENAUDIBLE
    assert OPENAUDIBLE.request_list is None
    assert OPENAUDIBLE.probe is None
    assert OPENAUDIBLE.schema.url_required is False
    assert OPENAUDIBLE.schema.credential_parts == frozenset()
    assert [t.name for t in OPENAUDIBLE.tools] == ["openaudible_status"]
    assert OPENAUDIBLE.tools[0].requests == ()
    assert KIND_LABELS["openaudible"].group == "Books"


def test_the_status_file_and_the_log_are_the_paths_it_needs() -> None:
    options = Options(
        status_file="/oa/status.json", log_file="/oa/log.txt", library_file="/lib/books.json"
    )
    # The library file is only looked at, and only when named: Test does not need it.
    assert paths(options) == [Path("/oa/status.json"), Path("/oa/log.txt")]
    from mcparr.kinds.servarr import NoOptions

    with pytest.raises(TypeError):
        paths(NoOptions())


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"status_file": "/oa/status.json"},
        {"log_file": "/oa/log.txt"},
        {"status_file": "oa/status.json", "log_file": "/oa/log.txt"},
        {"status_file": "/oa/status.json", "log_file": "/oa/log\n.txt"},
        {"status_file": "/oa/status.json", "log_file": "/oa/log.txt", "library_file": "books"},
        {"status_file": "/oa/status.json", "log_file": "/" + "x" * 1024},
        {"status_file": "/oa/status.json", "log_file": "/oa/log.txt", "extra": 1},
    ],
)
def test_bad_options_are_refused(options: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        Options.model_validate(options)


@pytest.mark.parametrize("limit", [0, 101])
def test_the_event_limit_is_bounded(limit: int) -> None:
    with pytest.raises(ValidationError):
        StatusInput(limit=limit)


def test_the_documented_limits() -> None:
    """docs/services.md names these."""
    assert oa.STATUS_BYTES == 64 * 1024
    assert oa.TAIL_BYTES == 2 * 1024 * 1024
    assert (oa.DEFAULT_EVENTS, oa.MAX_EVENTS) == (20, 100)


# --- the status file ----------------------------------------------------------------------------


async def test_the_status_counts_are_returned(tmp_path: Path) -> None:
    output = await run(*install(tmp_path))
    status = output.status
    assert status.version == "5.4"
    assert (status.connected, status.license) == ("Yes", "Valid")
    assert (status.books, status.hours, status.to_download, status.to_convert) == (496, 4210, 1, 0)
    assert (status.aax_files, status.m4b_files, status.m4a_files, status.mp3_files) == (
        12,
        480,
        0,
        3,
    )
    assert (status.podcasts, status.ignored, status.missing_links) == (1, 2, 5)
    assert status.downloading is None
    assert status.converting is None
    assert status.changed == "2026-12-16T06:53:20Z"


async def test_the_command_interface_is_never_returned(tmp_path: Path) -> None:
    output = await run(*install(tmp_path))
    text = dumped(output)
    for value in ("secret-commands", "Sync_Quick", "Cancel_All_Jobs", "command"):
        assert value not in text


async def test_what_it_is_downloading_is_redacted_and_fenced(tmp_path: Path) -> None:
    status = status_json(Downloading="The Example Book", Converting="token=fake-api-key-0000")
    output = await run(*install(tmp_path, status=status))
    assert output.status.downloading == fenced("status.downloading", "The Example Book")
    assert output.status.converting is not None
    assert "fake-api-key-0000" not in output.status.converting


@pytest.mark.parametrize("value", ["", "12a", "-1", "1.5", 12, None, "1" * 13])
async def test_a_count_that_is_not_digits_is_null(tmp_path: Path, value: object) -> None:
    output = await run(*install(tmp_path, status=status_json(Books=value)))
    assert output.status.books is None


@pytest.mark.parametrize(
    "value",
    [
        "Yes; rm",
        "x" * 41,
        1,
        "ABCD-1234-EFGH-5678",
        "Ab3dEfhIjkLmnOpqRstUvwXyzAbcDef",
        "abcdef" * 6,
    ],
)
async def test_a_state_that_is_not_a_word_is_null(tmp_path: Path, value: object) -> None:
    output = await run(*install(tmp_path, status=status_json(Connected=value)))
    assert output.status.connected is None


@pytest.mark.parametrize("status", [[], {"version": "5.4"}, {"status": []}, "status"])
async def test_a_status_file_that_is_not_openaudibles_is_an_error(
    tmp_path: Path, status: object
) -> None:
    with pytest.raises(ToolError, match="is not OpenAudible's"):
        await run(*install(tmp_path, status=status))


async def test_a_status_file_that_is_not_json_is_an_error(tmp_path: Path) -> None:
    status_path, log_path = install(tmp_path)
    status_path.write_bytes(b"\xff{not json")
    with pytest.raises(ToolError, match="is not OpenAudible's"):
        await run(status_path, log_path)


async def test_a_deeply_nested_status_file_is_an_error(tmp_path: Path) -> None:
    status_path, log_path = install(tmp_path)
    depth = oa.STATUS_BYTES // 2 - 1
    status_path.write_text("[" * depth + "]" * depth)
    with pytest.raises(ToolError, match="is not OpenAudible's"):
        await run(status_path, log_path)


async def test_a_status_file_past_its_limit_is_an_error(tmp_path: Path) -> None:
    status_path, log_path = install(tmp_path)
    status_path.write_text(json.dumps({**status_json(), "pad": "x" * oa.STATUS_BYTES}))
    with pytest.raises(ToolError, match="its status file is larger than 64 KiB"):
        await run(status_path, log_path)


async def test_a_status_file_that_cannot_be_read_is_an_error_without_its_path(
    tmp_path: Path,
) -> None:
    _, log_path = install(tmp_path)
    missing = tmp_path / "secret-dir" / "status.json"
    with pytest.raises(ToolError) as raised:
        await run(missing, log_path)
    assert "FileNotFoundError" in str(raised.value)
    assert "secret-dir" not in str(raised.value)
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    with pytest.raises(ToolError, match="NotRegularFileError"):
        await run(fifo, log_path)


# --- the library file ---------------------------------------------------------------------------


async def test_the_library_is_only_looked_at(tmp_path: Path) -> None:
    library = tmp_path / "books.json"
    library.write_text(json.dumps([{"user_id": "amzn1.account.FAKE", "download_link": "x"}]))
    os.utime(library, (LIBRARY_TIME, LIBRARY_TIME))
    output = await run(*install(tmp_path), library=str(library))
    assert output.library_saved == "2026-12-16T09:40:00Z"
    assert "amzn1.account.FAKE" not in dumped(output)


async def test_with_no_library_file_its_save_is_null(tmp_path: Path) -> None:
    output = await run(*install(tmp_path))
    assert output.library_saved is None


async def test_a_library_file_that_cannot_be_read_leaves_the_save_null_with_a_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = tmp_path / "secret-dir" / "books.json"
    output = await run(*install(tmp_path), library=str(missing))
    assert output.library_saved is None
    assert output.library_error == "FileNotFoundError"
    assert output.status.books == 496
    assert "secret-dir" not in dumped(output)
    assert "library file cannot be read (FileNotFoundError)" in output.text()
    output = await run(*install(tmp_path), library=str(tmp_path))
    assert (output.library_saved, output.library_error) == (None, "NotRegularFileError")

    modified = oa._modified

    def refused(path: Path) -> float:
        if path.name == "books.json":
            raise PermissionError(f"{path}: denied")
        return modified(path)

    monkeypatch.setattr(oa, "_modified", refused)
    output = await run(*install(tmp_path), library=str(tmp_path / "books.json"))
    assert (output.library_saved, output.library_error) == (None, "PermissionError")
    assert str(tmp_path) not in dumped(output)


async def test_a_library_file_that_is_read_has_no_error(tmp_path: Path) -> None:
    library = tmp_path / "books.json"
    library.write_text("[]")
    output = await run(*install(tmp_path), library=str(library))
    assert output.library_error is None
    assert "cannot be read" not in output.text()


# --- the log ------------------------------------------------------------------------------------


async def test_the_known_events_are_returned_newest_first(tmp_path: Path) -> None:
    output = await run(*install(tmp_path))
    kinds = [(e.kind, e.queue) for e in output.events]
    assert kinds == [
        ("finished", "convert"),
        ("queue_drained", "download"),
        ("finished", "download"),
        ("library_saved", None),
        ("library_scanned", None),
        ("started", None),
    ]
    convert, drained, download, _saved, scanned, started = output.events
    assert started.version == "5.4"
    assert started.time == "2026-12-16T13:00:00Z"
    assert (scanned.new_books, scanned.updated_books) == (2, 1)
    assert (scanned.not_in_library, scanned.metadata_errors) == (0, 1)
    # The scan's two records are one event, at the time of the second.
    assert scanned.time == "2026-12-16T13:00:09Z"
    assert download.title == fenced("event.title", "The Example Book")
    assert download.counts is not None
    assert (download.counts.succeeded, download.counts.failed) == (1, 0)
    assert drained.counts is not None
    assert drained.counts.remaining == 0
    assert convert.title == fenced("event.title", "The Example Book")
    assert output.records_read == 19
    assert (output.warnings, output.severe) == (0, 0)


async def test_metadata_and_cover_jobs_are_not_events(tmp_path: Path) -> None:
    output = await run(*install(tmp_path))
    assert all(e.queue != "metadata" for e in output.events)


async def test_nothing_sensitive_in_the_log_is_returned(tmp_path: Path) -> None:
    output = await run(*install(tmp_path))
    text = dumped(output)
    for secret in (ACCOUNT, DEVICE, STATE_TOKEN, "Secret_Folder", FFMPEG, LEAKED_KEY, "Kbps"):
        assert secret not in text


async def test_a_warning_is_returned_by_where_it_came_from_only(tmp_path: Path) -> None:
    log = HEADER + "".join(
        [
            record(0, 0, "API", "renewCredentials", f"failed for {ACCOUNT}", level="WARNING"),
            record(
                1, 1, "ConvertJob", "convertFile", f"ffmpeg failed: {BOOK_PATH}", level="SEVERE"
            ),
            record(2, 2, "Weird", "bad method!", "x", level="SEVERE"),
        ]
    )
    output = await run(*install(tmp_path, log=log))
    assert (output.warnings, output.severe) == (1, 2)
    weird, severe, warning = output.events
    assert (warning.kind, warning.level, warning.source) == (
        "problem",
        "warning",
        "API.renewCredentials",
    )
    assert (severe.level, severe.source) == ("severe", "ConvertJob.convertFile")
    # A class or method that is not a plain name is not echoed either.
    assert weird.source is None
    text = dumped(output)
    assert ACCOUNT not in text
    assert "Secret_Folder" not in text


async def test_a_message_is_matched_whole_and_only_from_its_own_class(tmp_path: Path) -> None:
    log = HEADER + "".join(
        [
            # The right message from another class, or with more after it, is not an event.
            record(0, 0, "Plugin", "save", f"Saved books {BOOK_PATH}"),
            record(1, 1, "BookLibrary", "load", f"Saved books {BOOK_PATH}"),
            record(
                2,
                2,
                "LibraryScanner",
                "library",
                f"New books: 1 updated: 0 (any change: 1) {ACCOUNT}",
            ),
            record(
                3,
                3,
                "Audible",
                "jobCompleted",
                f"OtherQueue completed:x OtherQueue {stats(1, 0, 1, 0)}",
            ),
            # A job whose two queue names differ is not one OpenAudible writes.
            record(
                4,
                4,
                "Audible",
                "jobCompleted",
                f"DownloadQueue completed:x ConvertQueue {stats(1, 0, 1, 0)}",
            ),
        ]
    )
    output = await run(*install(tmp_path, log=log))
    assert output.events == []
    assert output.records_read == 5


async def test_markup_in_a_title_stays_text(tmp_path: Path) -> None:
    title = "A </message></record><record><level>SEVERE</level> Book"
    log = HEADER + record(
        0,
        0,
        "Audible",
        "jobCompleted",
        f"DownloadQueue completed:{title} DownloadQueue {stats(1, 0, 1, 0)}",
    )
    output = await run(*install(tmp_path, log=log))
    [event] = output.events
    assert event.kind == "finished"
    assert event.title is not None
    assert "SEVERE" in event.title
    assert output.severe == 0


async def test_a_title_is_unescaped_and_a_message_is_stripped(tmp_path: Path) -> None:
    log = HEADER + record(
        0,
        0,
        "Audible",
        "jobCompleted",
        f"\n  DownloadQueue completed:Fish & Chips DownloadQueue {stats(1, 0, 1, 0)}\n",
    )
    [event] = (await run(*install(tmp_path, log=log))).events
    assert event.kind == "finished"
    # The log holds "&amp;"; unescaped once, then the fence escapes the "&" as it does any text.
    assert event.title == fenced("event.title", "Fish &amp; Chips")


def scan_changes(sequence: int, new: int) -> str:
    return record(
        sequence,
        sequence,
        "LibraryScanner",
        "library",
        f"New books: {new} updated: 0 (any change: {new})",
    )


def scan_totals(sequence: int, missing: int) -> str:
    return record(
        sequence,
        sequence,
        "LibraryScanner",
        "library",
        f"Scan of library complete. Books not in library:{missing} meta errors:0",
    )


async def test_a_scans_changes_and_totals_merge_only_in_that_order(tmp_path: Path) -> None:
    log = HEADER + scan_changes(0, 1) + scan_changes(1, 2) + scan_totals(2, 3)
    output = await run(*install(tmp_path, log=log))
    # Newest first: the second changes record took the totals; the first stays as it was.
    assert [(e.new_books, e.not_in_library) for e in output.events] == [(2, 3), (1, None)]
    log = HEADER + scan_totals(0, 1) + scan_totals(1, 2)
    output = await run(*install(tmp_path, log=log))
    assert [(e.new_books, e.not_in_library) for e in output.events] == [(None, 2), (None, 1)]


def at(second: int, nanos: int) -> str:
    """A log date in the same second for each ``nanos``: MCParr keeps only the second."""
    return f"2026-12-16T13:00:{second:02d}.{nanos:09d}Z"


SAVE = ("BookLibrary", "save", "Saved books /x")
CHANGES = ("LibraryScanner", "library", "New books: 2 updated: 1 (any change: 3)")
TOTALS = (
    "LibraryScanner",
    "library",
    "Scan of library complete. Books not in library:495 meta errors:0",
)


@pytest.mark.parametrize(
    "records",
    [
        # Its totals logged before its changes, in the same second (#309).
        [(TOTALS, at(5, 1)), (CHANGES, at(5, 2))],
        # Another event of that second between the two.
        [(CHANGES, at(5, 1)), (SAVE, at(5, 2)), (TOTALS, at(5, 3))],
        [(TOTALS, at(5, 1)), (SAVE, at(5, 2)), (CHANGES, at(5, 3))],
    ],
)
async def test_a_scans_two_records_logged_together_are_one_event(
    tmp_path: Path, records: list[tuple[tuple[str, str, str], str]]
) -> None:
    log = HEADER + "".join(record(i, 0, *r, date=when) for i, (r, when) in enumerate(records))
    output = await run(*install(tmp_path, log=log))
    [scanned] = [e for e in output.events if e.kind == "library_scanned"]
    assert (scanned.time, scanned.new_books, scanned.updated_books) == (
        "2026-12-16T13:00:05Z",
        2,
        1,
    )
    assert (scanned.not_in_library, scanned.metadata_errors) == (495, 0)
    assert len(output.events) == len(records) - 1
    assert "library scanned: 2 new, 1 updated, 495 not in library, 0 metadata errors" in (
        output.text()
    )


@pytest.mark.parametrize(
    ("records", "scans"),
    [
        # Another event between them, logged in another second.
        ([(CHANGES, at(5, 0)), (SAVE, at(6, 0)), (TOTALS, at(6, 1))], [(None, 495), (2, None)]),
        # Or logged in another second, even with the two halves in the same one.
        ([(CHANGES, at(6, 0)), (SAVE, at(5, 0)), (TOTALS, at(6, 1))], [(None, 495), (2, None)]),
        # Totals before changes are paired only in the same second.
        ([(TOTALS, at(5, 0)), (CHANGES, at(6, 0))], [(2, None), (None, 495)]),
        # Two records of the same half are not one scan.
        ([(CHANGES, at(5, 0)), (CHANGES, at(5, 1))], [(2, None), (2, None)]),
        # A scan already paired takes no third record.
        ([(CHANGES, at(5, 0)), (TOTALS, at(5, 1)), (CHANGES, at(5, 2))], [(2, None), (2, 495)]),
    ],
)
async def test_scan_records_not_logged_together_stay_apart(
    tmp_path: Path,
    records: list[tuple[tuple[str, str, str], str]],
    scans: list[tuple[int | None, int | None]],
) -> None:
    log = HEADER + "".join(record(i, 0, *r, date=when) for i, (r, when) in enumerate(records))
    output = await run(*install(tmp_path, log=log))
    found = [(e.new_books, e.not_in_library) for e in output.events if e.kind == "library_scanned"]
    assert found == scans


def scan(new: int | None, missing: int | None, day: int, clock: str) -> str:
    """A scan's changes (``new``) or totals (``missing``) record, logged on ``day`` at ``clock``."""
    message = (
        f"New books: {new} updated: 0 (any change: {new})"
        if new is not None
        else f"Scan of library complete. Books not in library:{missing} meta errors:0"
    )
    return record(0, 0, "LibraryScanner", "library", message, date=f"2026-12-{day:02d}T{clock}Z")


@pytest.mark.parametrize(
    ("records", "scans"),
    [
        # Changes whose totals were cut off at the start of the log read, then scans that log
        # their totals first: each scan pairs only its own records.
        (
            [
                scan(100, None, 14, "13:00:05.2"),
                scan(None, 401, 15, "13:00:05.1"),
                scan(101, None, 15, "13:00:05.2"),
                scan(None, 402, 16, "13:00:05.1"),
                scan(102, None, 16, "13:00:05.2"),
            ],
            [(102, 402), (101, 401), (100, None)],
        ),
        # A scan logging its totals first across a second's end stays two events, and the next
        # day's scan is whole.
        (
            [
                scan(None, 400, 14, "13:00:05.999"),
                scan(100, None, 14, "13:00:06.001"),
                scan(None, 401, 15, "13:00:05.1"),
                scan(101, None, 15, "13:00:05.2"),
            ],
            [(101, 401), (100, None), (None, 400)],
        ),
        # Changes then totals a second apart pair across midnight, but not a day apart.
        (
            [scan(1, None, 14, "23:59:59.9"), scan(None, 401, 15, "00:00:00.1")],
            [(1, 401)],
        ),
        (
            [scan(1, None, 14, "13:00:05.1"), scan(None, 401, 15, "13:00:05.2")],
            [(None, 401), (1, None)],
        ),
        (
            [scan(1, None, 14, "13:00:05.1"), scan(None, 401, 14, "13:00:07.0")],
            [(None, 401), (1, None)],
        ),
        # Totals logged after changes but dated before them are not its totals.
        (
            [scan(1, None, 14, "13:00:07.0"), scan(None, 401, 14, "13:00:05.0")],
            [(None, 401), (1, None)],
        ),
        # Two scans in one second, changes, changes, totals, totals: the log does not say which
        # is which, so the second changes takes the first totals and the others stay apart.
        (
            [
                scan(1, None, 15, "13:00:05.1"),
                scan(2, None, 15, "13:00:05.2"),
                scan(None, 401, 15, "13:00:05.3"),
                scan(None, 402, 15, "13:00:05.4"),
            ],
            [(None, 402), (2, 401), (1, None)],
        ),
    ],
)
async def test_a_scan_record_pairs_only_with_its_own_scan(
    tmp_path: Path, records: list[str], scans: list[tuple[int | None, int | None]]
) -> None:
    output = await run(*install(tmp_path, log=HEADER + "".join(records)))
    assert [(e.new_books, e.not_in_library) for e in output.events] == scans


async def test_a_scan_paired_across_midnight_has_its_totals_time(tmp_path: Path) -> None:
    log = HEADER + scan(1, None, 14, "23:59:59.9") + scan(None, 401, 15, "00:00:00.1")
    [event] = (await run(*install(tmp_path, log=log))).events
    assert event.time == "2026-12-15T00:00:00Z"


class GlibcDatetime(datetime):
    """A datetime whose strftime writes a year as glibc does: year 5 as "5", not "0005"."""

    def strftime(self, format: str) -> str:
        return super().strftime(format.replace("%Y", str(self.year)))


@pytest.mark.parametrize("glibc", [False, True])
async def test_a_scan_logged_before_the_year_1000_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, glibc: bool
) -> None:
    if glibc:
        # As on Linux, whatever this platform's strftime does.
        monkeypatch.setattr(oa, "datetime", GlibcDatetime)
    log = HEADER + "".join(
        [
            record(0, 0, *CHANGES, date="0005-01-01T00:00:00.1Z"),
            record(1, 0, *TOTALS, date="0005-01-01T00:00:01.1Z"),
        ]
    )
    output = await run(*install(tmp_path, log=log))
    [event] = output.events
    assert (event.time, event.new_books, event.not_in_library) == ("0005-01-01T00:00:01Z", 2, 495)
    assert "0005-01-01T00:00:01Z library scanned: 2 new, 1 updated, 495 not in library" in (
        output.text()
    )


@pytest.mark.parametrize("glibc", [False, True])
def test_a_file_time_before_the_year_1000_is_padded(
    monkeypatch: pytest.MonkeyPatch, glibc: bool
) -> None:
    if glibc:
        # As on Linux, whatever this platform's strftime does.
        monkeypatch.setattr(oa, "datetime", GlibcDatetime)
    seconds = datetime(5, 4, 19, 9, 46, 40, tzinfo=UTC).timestamp()
    assert oa._utc(seconds) == "0005-04-19T09:46:40Z"
    assert oa._utc(0) == "1970-01-01T00:00:00Z"


def test_scan_records_whose_time_cannot_be_read_are_not_paired() -> None:
    changes = oa.Event(time="5-01-01T00:00:00Z", kind="library_scanned", new_books=2)
    totals = oa.Event(time="5-01-01T00:00:01Z", kind="library_scanned", not_in_library=495)
    assert oa._merge_scans([changes, totals]) == [changes, totals]
    later = totals.model_copy(update={"time": "2026-12-16T13:00:00Z"})
    assert oa._merge_scans([changes, later]) == [changes, later]
    earlier = changes.model_copy(update={"time": "2026-12-16T13:00:00Z"})
    assert oa._merge_scans([earlier, totals]) == [earlier, totals]


async def test_an_unfinished_last_record_and_a_cut_first_one_are_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    whole = sample_log()
    unfinished = record(99, 99, "BookLibrary", "save", "Saved books /x").rsplit("</record>", 1)[0]
    status_path, log_path = install(tmp_path, log=whole + unfinished)
    output = await run(status_path, log_path)
    assert output.records_read == 19
    # Read from the middle of the first record: it is not counted.
    monkeypatch.setattr(oa, "TAIL_BYTES", len((whole + unfinished).encode()) - len(HEADER) - 40)
    output = await run(status_path, log_path)
    assert output.records_read == 18
    assert all(e.kind != "started" for e in output.events)


@pytest.mark.parametrize(
    ("date", "shown"),
    [
        ("2026-12-16T13:00:00Z", "2026-12-16T13:00:00Z"),
        ("2026-12-16T13:00:00.1Z", "2026-12-16T13:00:00Z"),
        ("2026-12-16T07:00:00-06:00", "2026-12-16T13:00:00Z"),
    ],
)
async def test_a_record_time_is_returned_in_utc(tmp_path: Path, date: str, shown: str) -> None:
    log = HEADER + record(0, 0, "BookLibrary", "save", "Saved books /x", date=date)
    output = await run(*install(tmp_path, log=log))
    assert [e.time for e in output.events] == [shown]


@pytest.mark.parametrize(
    "date",
    [
        "",
        "2026-12-16 13:00:00",
        "2026-13-40T13:00:00Z",
        "1797515699",
        # Past the ends of the calendar once moved to UTC.
        "0001-01-01T00:00:00+05:00",
        "9999-12-31T23:59:59-05:00",
    ],
)
async def test_a_record_with_no_time_it_reads_is_skipped(tmp_path: Path, date: str) -> None:
    log = HEADER + record(0, 0, "BookLibrary", "save", "Saved books /x", date=date)
    output = await run(*install(tmp_path, log=log))
    assert output.events == []
    assert output.records_read == 0


async def test_the_limit_takes_the_newest_events(tmp_path: Path) -> None:
    output = await run(*install(tmp_path), limit=2)
    assert [e.kind for e in output.events] == ["finished", "queue_drained"]


async def test_an_empty_log_has_no_events(tmp_path: Path) -> None:
    output = await run(*install(tmp_path, log=""))
    assert output.events == []
    assert output.records_read == 0
    assert output.searched_bytes == 0


async def test_bytes_that_are_not_utf8_are_replaced(tmp_path: Path) -> None:
    log = HEADER.encode() + record(0, 0, "BookLibrary", "save", "Saved books /x").encode()
    output = await run(*install(tmp_path, log=b"\xff\xfe" + log))
    assert [e.kind for e in output.events] == ["library_saved"]


async def test_a_log_that_cannot_be_read_is_an_error_without_its_path(tmp_path: Path) -> None:
    status_path, _ = install(tmp_path)
    with pytest.raises(ToolError) as raised:
        await run(status_path, tmp_path / "secret-dir" / "log.txt")
    assert "its log cannot be read (FileNotFoundError)" in str(raised.value)
    assert "secret-dir" not in str(raised.value)


async def test_the_text_form_names_the_counts_and_events(tmp_path: Path) -> None:
    output = await run(*install(tmp_path))
    text = output.text()
    assert text.startswith("openaudible main: 496 books, version 5.4")
    assert "to download 1, to convert 0; connected Yes, license Valid" in text
    assert "library scanned: 2 new, 1 updated, 0 not in library, 1 metadata errors" in text
    assert "download queue drained (1 succeeded, 0 failed, 0 left)" in text


async def test_an_instance_is_chosen_by_name(tmp_path: Path) -> None:
    status_path, log_path = install(tmp_path)
    options = {"status_file": str(status_path), "log_file": str(log_path)}
    output, _ = await call(
        OPENAUDIBLE,
        "openaudible_status",
        {},
        {"instance": "second"},
        instances=("main", "second"),
        files=[status_path, log_path],
        options=options,
    )
    assert isinstance(output, OpenAudibleStatus)
    assert output.instance == "second"


async def test_too_many_stuck_reads_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    status_path, log_path = install(tmp_path)
    monkeypatch.setattr(files, "_reads", threading.BoundedSemaphore(1))
    files._reads.acquire()
    with pytest.raises(ToolError, match="FileReadsStuckError"):
        await run(status_path, log_path)


def exception_block(frames: int) -> str:
    """The exception XMLFormatter writes after a record's own fields, with its stack frames."""
    frame = (
        "    <frame>\n      <class>java.lang.Thread</class>\n      <method>run</method>\n"
        "      <line>840</line>\n    </frame>\n"
    )
    return (
        "  <exception>\n"
        f"    <message>java.io.IOException: cannot write {BOOK_PATH} for {ACCOUNT}</message>\n"
        + frame * frames
        + "  </exception>\n"
    )


def with_exception(entry: str, frames: int) -> str:
    return entry.replace("</record>", exception_block(frames) + "</record>")


async def test_a_record_with_an_exception_is_reported_by_its_own_source(tmp_path: Path) -> None:
    entry = record(0, 0, "ConvertJob", "convertFile", "Convert failed", level="SEVERE")
    output = await run(*install(tmp_path, log=HEADER + with_exception(entry, 3)))
    [event] = output.events
    assert (event.level, event.source) == ("severe", "ConvertJob.convertFile")
    text = dumped(output)
    assert "IOException" not in text
    assert ACCOUNT not in text


async def test_a_long_record_is_still_counted(tmp_path: Path) -> None:
    entry = record(0, 0, "ConvertJob", "convertFile", "Convert failed", level="SEVERE")
    long = with_exception(entry, 400)
    assert len(long) > 32 * 1024
    output = await run(*install(tmp_path, log=HEADER + long))
    assert (output.severe, output.records_read) == (1, 1)
    assert [e.source for e in output.events] == ["ConvertJob.convertFile"]


async def test_an_overlong_message_is_counted_but_not_read(tmp_path: Path) -> None:
    message = "Saved books /" + "x" * (17 * 1024)
    output = await run(
        *install(tmp_path, log=HEADER + record(0, 0, "BookLibrary", "save", message))
    )
    assert output.records_read == 1
    assert output.events == []


async def test_a_source_the_redactor_would_change_is_not_returned(tmp_path: Path) -> None:
    secret = "deadbeef" * 5
    log = HEADER + record(0, 0, "API", secret, "x", level="WARNING")
    output = await run(*install(tmp_path, log=log))
    assert [e.source for e in output.events] == [None]
    assert secret not in dumped(output)


@pytest.mark.timing
@pytest.mark.parametrize(
    "crafted",
    [
        "<record>" * 260_000,
        ("<record>" + "<date>" * 2000 + "</record>") * 120,
        ("<record>" + "<message>" * 1700 + "</record>") * 120,
        "<record><exception>" * 100_000 + "</record>",
    ],
    ids=["unclosed-records", "unclosed-dates", "unclosed-messages", "exceptions"],
)
async def test_crafted_markup_is_read_in_linear_time(tmp_path: Path, crafted: str) -> None:
    assert len(crafted) <= oa.TAIL_BYTES
    began = time.monotonic()
    output = await run(*install(tmp_path, log=HEADER + crafted))
    # Linear: about 0.1 s. A quadratic scan took 10 s to 25 s, so the bound is loose on purpose.
    assert time.monotonic() - began < 5
    assert output.events == []


def test_a_time_past_the_calendar_is_null() -> None:
    assert oa._utc(1e20) is None
    assert oa._utc(0) == "1970-01-01T00:00:00Z"


async def test_the_status_file_is_left_as_it_was(tmp_path: Path) -> None:
    status_path, log_path = install(tmp_path)
    before = (status_path.read_bytes(), status_path.stat().st_mtime_ns)
    await run(status_path, log_path)
    assert (status_path.read_bytes(), status_path.stat().st_mtime_ns) == before


async def test_the_text_form_shows_a_missing_value_as_unknown(tmp_path: Path) -> None:
    status = status_json(To_Download="", Connected="")
    output = await run(*install(tmp_path, status=status))
    assert "to download ?, to convert 0; connected ?, license Valid" in output.text()


async def test_an_unclosed_record_does_not_take_the_next_ones_fields(tmp_path: Path) -> None:
    unclosed = record(0, 0, "Crash", "mid", "x", level="SEVERE").rsplit("</record>", 1)[0]
    whole = record(1, 30, "BookLibrary", "save", "Saved books /x")
    output = await run(*install(tmp_path, log=HEADER + unclosed + whole))
    assert output.records_read == 1
    assert output.severe == 0
    assert [(e.kind, e.time) for e in output.events] == [("library_saved", "2026-12-16T13:00:30Z")]


async def test_fields_inside_an_exception_are_never_the_records_own(tmp_path: Path) -> None:
    # XMLFormatter leaves out <class>, <method> and <message> when the record has none.
    entry = (
        "<record>\n  <date>2026-12-16T13:00:00Z</date>\n  <level>SEVERE</level>\n"
        + exception_block(2).replace("java.io.IOException", "Saved books /x")
        + "</record>\n"
    )
    output = await run(*install(tmp_path, log=HEADER + entry))
    assert output.severe == 1
    assert [(e.kind, e.source) for e in output.events] == [("problem", None)]
    # An INFO record with none of its own whose exception holds a known record's class, method
    # and message is still not that record.
    info = (
        "<record>\n  <date>2026-12-16T13:00:00Z</date>\n  <level>INFO</level>\n"
        "  <exception>\n    <message>Saved books /x</message>\n    <frame>\n"
        "      <class>org.openaudible.BookLibrary</class>\n      <method>save</method>\n"
        "    </frame>\n  </exception>\n</record>\n"
    )
    output = await run(*install(tmp_path, log=HEADER + info))
    assert output.records_read == 1
    assert output.events == []


async def test_the_text_form_shows_missing_event_values_as_unknown(tmp_path: Path) -> None:
    log = HEADER + record(0, 0, "API", "bad method!", "x", level="WARNING")
    text = (await run(*install(tmp_path, log=log))).text()
    assert "None" not in text
    assert "warning from ?" in text


async def test_the_text_form_leaves_out_a_scan_half_not_logged(tmp_path: Path) -> None:
    # Two scans, each with only one of its records.
    log = HEADER + record(0, 0, *CHANGES) + record(1, 1, *SAVE) + record(2, 2, *TOTALS)
    output = await run(*install(tmp_path, log=log))
    totals, _saved, changes = output.events
    assert (changes.new_books, changes.updated_books) == (2, 1)
    assert (changes.not_in_library, changes.metadata_errors) == (None, None)
    assert (totals.new_books, totals.updated_books) == (None, None)
    assert (totals.not_in_library, totals.metadata_errors) == (495, 0)
    lines = output.text().splitlines()
    assert "2026-12-16T13:00:00Z library scanned: 2 new, 1 updated" in lines
    assert "2026-12-16T13:00:02Z library scanned: 495 not in library, 0 metadata errors" in lines
    assert "?" not in output.text()


# Each kind of record MCParr reads: class, method and a message it matches whole.
KNOWN: dict[str, tuple[str, str, str, bool]] = {
    "started": ("AudibleGUI", "<init>", "audible desktop 5.4 linux", True),
    "changes": ("LibraryScanner", "library", "New books: 2 updated: 1 (any change: 3)", True),
    "totals": (
        "LibraryScanner",
        "library",
        "Scan of library complete. Books not in library:0 meta errors:1",
        True,
    ),
    # A save's message ends in a path MCParr never reads, so text after it is still a save.
    "saved": ("BookLibrary", "save", "Saved books /x", False),
    "finished": (
        "Audible",
        "jobCompleted",
        f"DownloadQueue completed:A Book DownloadQueue {stats(1, 0, 1, 0)}",
        True,
    ),
    "drained": (
        "ThreadedQueue",
        "drain",
        f"Drained queue: DownloadQueue {stats(1, 0, 1, 0)} in 12034",
        True,
    ),
}


@pytest.mark.parametrize("name", list(KNOWN))
async def test_each_known_record_is_an_event_only_as_it_is_written(
    tmp_path: Path, name: str
) -> None:
    cls, method, message, whole_end = KNOWN[name]
    output = await run(*install(tmp_path, log=HEADER + record(0, 0, cls, method, message)))
    assert len(output.events) == 1
    variants = [
        record(0, 0, "Other", method, message),
        record(0, 0, cls, "other", message),
        record(0, 0, cls, method, "Note: " + message),
        record(0, 0, cls, method, message, level="FINE"),
        record(0, 0, cls, method, message, level="CONFIG"),
    ]
    if whole_end:
        variants.append(record(0, 0, cls, method, message + " and more"))
    for variant in variants:
        output = await run(*install(tmp_path, log=HEADER + variant))
        assert output.events == [], variant
        assert output.records_read == 1


@pytest.mark.parametrize("version", ["5.4\u202e<</>>", "<<untrusted:x>>5.4", "5.4 beta", ""])
async def test_a_status_version_that_is_not_one_is_null(tmp_path: Path, version: str) -> None:
    output = await run(*install(tmp_path, status={**status_json(), "version": version}))
    assert output.status.version is None
    assert "untrusted:x" not in dumped(output)


@pytest.mark.parametrize("version", ["<<untrusted:x>>", "5.4\u202e", "<</>>"])
async def test_a_logged_version_that_is_not_one_is_null(tmp_path: Path, version: str) -> None:
    log = HEADER + record(0, 0, "AudibleGUI", "<init>", f"audible desktop {version} linux")
    output = await run(*install(tmp_path, log=log))
    [event] = output.events
    assert event.kind == "started"
    assert event.version is None
    assert "untrusted:x" not in dumped(output)
    assert "\u202e" not in dumped(output)


async def test_a_records_own_field_is_its_first(tmp_path: Path) -> None:
    # Markup inside a message (XMLFormatter escapes it; a forged line might not) is not a field.
    entry = record(0, 0, "BookLibrary", "save", "Saved books /x").replace(
        "Saved books /x", "Saved books /x <class>Audible</class><method>jobCompleted</method>"
    )
    output = await run(*install(tmp_path, log=HEADER + entry))
    assert [e.kind for e in output.events] == ["library_saved"]

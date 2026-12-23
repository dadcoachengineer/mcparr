"""Recyclarr: its last sync, from the newest debug logs of a v9 server or a v7 or v8 run."""

from __future__ import annotations

import datetime as dt
import json
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from kind_harness import call, dumped
from pydantic import ValidationError

from mcparr import files as file_reads
from mcparr.config import Instance
from mcparr.kinds import KINDS
from mcparr.kinds import recyclarr as rc
from mcparr.kinds.recyclarr import RECYCLARR, LastRun, Options, paths
from mcparr.safety.redact import REDACTED, HeldSecrets
from mcparr.service import clean_result
from mcparr.tools.registry import ToolError
from mcparr.web import instances as inst

pytestmark = pytest.mark.anyio

GUID = "0f8e6c2a-1b3d-4e5f-8a9b-0c1d2e3f4a5b"
OTHER = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
FAKE_HEX = "0123456789abcdef0123456789abcdef"
TIMEOUT = (
    f"Sync job {GUID} exceeded the 60-minute limit (server.sync_timeout) and was canceled "
    f"({FAKE_HEX}): A task was canceled."
)


# --- Recyclarr's file formats (LogSetup.cs at v9.1.0; FileLogSinkConfigurator.cs at v7.4.0) -----


def srv(time: str, level: str, message: str, day: str = "2026-12-16") -> str:
    return f"[{day} {time} {level}] {message}"


def cli(time: str, level: str, message: str) -> str:
    return f"[{time} {level}] {message}"


def job(guid: str = GUID, status: str = "Partial", hour: str = "03") -> list[str]:
    """One v9 sync job of two instances, as the live records and SyncResultLogger write it."""
    t = f"{hour}:00"
    return [
        srv(f"{t}:00", "INF", f"Scheduled sync at 12/16/2026 {t}:00 -05:00 queued as job {guid}"),
        srv(f"{t}:01", "DBG", "Batch acquisition of 0 triggers"),
        srv(f"{t}:06", "INF", "main: Processing Sonarr server main"),
        srv(f"{t}:07", "DBG", "main: Sonarr Version: 4.0.16.2944"),
        srv(f"{t}:09", "INF", "main: Created 2 New Custom Formats"),
        srv(f"{t}:09", "INF", "main: Updated 1 Existing Custom Formats"),
        srv(f"{t}:09", "INF", "main: Deleted 1 Custom Formats"),
        srv(f"{t}:09", "INF", "main: Total of 4 custom formats were synced"),
        srv(f"{t}:10", "INF", 'main: Updated 1 Profiles: ["WEB-1080p"]'),
        srv(
            f"{t}:10",
            "INF",
            "main: A total of 1 profiles were synced. 0 contain quality changes and 1 contain "
            "updated scores",
        ),
        srv(f"{t}:10", "INF", "main: Total of 4 sizes were synced for quality definition series"),
        srv(f"{t}:10", "INF", "main: Media naming has been updated"),
        srv(f"{t}:11", "INF", f"main: Completed at 12/16/2026 {t}:11"),
        srv(f"{t}:11", "INF", "4k: Processing Radarr server 4k"),
        srv(f"{t}:12", "ERR", "4k: HTTP error: Recyclarr is unauthorized to talk to the service"),
        srv(f"{t}:12", "WRN", "4k: Skipping QualityProfile: dependency CustomFormat failed"),
        srv(f"{t}:12", "WRN", f"Sync job {guid} completed with status {status}"),
        srv(
            f"{t}:12",
            "INF",
            f"Sync instance main (Sonarr) completed with status Succeeded for job {guid}",
        ),
        srv(
            f"{t}:12",
            "INF",
            f"Pipeline CustomFormat for main completed with status Succeeded for job {guid}",
        ),
        srv(
            f"{t}:12",
            "INF",
            f'Pipeline change for main/CustomFormat: Create {{"Name":"x"}} (job {guid})',
        ),
        srv(
            f"{t}:12",
            "WRN",
            f"Sync instance 4k (Radarr) completed with status Partial for job {guid}",
        ),
        srv(
            f"{t}:12",
            "WRN",
            f"Pipeline QualityProfile for 4k completed with status Skipped for job {guid}",
        ),
    ]


def v7_run() -> list[str]:
    """A v7.4 run of two instances (unscoped; Processing at DBG), as in its public issues."""
    return [
        cli("23:58:44", "DBG", "Recyclarr Version: 7.4.1+Branch.master.Sha.0000000"),
        cli("23:58:45", "DBG", "Processing Radarr server movies"),
        cli("23:58:45", "DBG", "Radarr Version: 5.19.3.9730"),
        cli("23:58:46", "INF", "Created 32 New Custom Formats"),
        cli("23:58:46", "INF", "Total of 32 custom formats were synced"),
        cli("23:58:47", "INF", 'Created 1 Profiles: ["HD Bluray + WEB"]'),
        cli("23:58:47", "INF", "Total of 14 sizes were synced for quality definition movie"),
        cli("23:58:48", "INF", "Completed at 12/16/2026 23:58:48"),
        cli("23:59:59", "DBG", "Processing Sonarr server series"),
        cli("00:00:01", "ERR", "HTTP error"),
        cli("00:00:01", "ERR", "Reason: Recyclarr is unauthorized to talk to the service."),
        cli("00:00:02", "DBG", "Cleaning up logs using max files of 20"),
    ]


def logs(
    tmp_path: Path,
    server: dict[str, list[str]] | None = None,
    cli_: dict[str, list[str]] | None = None,
) -> Path:
    root = tmp_path / "logs"
    root.mkdir(exist_ok=True)
    for sub, files in (("server", server), ("cli", cli_)):
        if files is None:
            continue
        (root / sub).mkdir(exist_ok=True)
        for name, content in files.items():
            (root / sub / name).write_text("\n".join(content) + "\n", encoding="utf-8")
    return root


SERVER_FILE = "recyclarr-server_2026-12-16_02-59-00.debug.log"
CLI_FILE = "recyclarr_2026-12-16_23-58-44.debug.log"


async def last_run(folder: Path, **arguments: Any) -> LastRun:
    output, _ = await call(RECYCLARR, "recyclarr_last_run", {}, arguments, files=[folder])
    assert isinstance(output, LastRun)
    return output


def fenced(field: str, value: str) -> str:
    return f"<<untrusted:recyclarr.{field}>>{value}<</>>"


# --- the kind -----------------------------------------------------------------------------------


def test_recyclarr_is_a_file_kind_with_no_credential() -> None:
    assert KINDS["recyclarr"] is RECYCLARR
    assert RECYCLARR.schema.url_required is False
    assert RECYCLARR.schema.credential_parts == frozenset()
    assert RECYCLARR.request_list is None
    assert RECYCLARR.probe is None
    assert [t.name for t in RECYCLARR.tools] == ["recyclarr_last_run"]


def test_the_logs_folder_is_its_one_path() -> None:
    assert paths(Options(logs_folder="/mnt/recyclarr/logs")) == [Path("/mnt/recyclarr/logs")]
    with pytest.raises(TypeError):
        paths(KINDS["qbitmanage"].schema.options(log_file="/x/q.log"))


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"logs_folder": "logs"},
        {"logs_folder": "/"},
        {"logs_folder": "/a\nb"},
        {"logs_folder": "/a", "x": 1},
    ],
)
def test_bad_options_are_refused(options: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        Options(**options)


def test_the_interface_test_checks_the_logs_folder(tmp_path: Path) -> None:
    folder = logs(tmp_path)
    instance = Instance(kind="recyclarr", name="main", options={"logs_folder": str(folder)})
    assert inst.check_paths(RECYCLARR, instance).state == "ok"
    gone = Instance(kind="recyclarr", name="main", options={"logs_folder": str(tmp_path / "no")})
    assert inst.check_paths(RECYCLARR, gone).state == "error"
    (tmp_path / "file.log").write_bytes(b"")
    a_file = Instance(
        kind="recyclarr", name="main", options={"logs_folder": str(tmp_path / "file.log")}
    )
    assert inst.check_paths(RECYCLARR, a_file).detail == f"{tmp_path / 'file.log'} is not a folder"


# --- a v9 server log ----------------------------------------------------------------------------


async def test_the_last_job_of_a_server_log(tmp_path: Path) -> None:
    output = await last_run(logs(tmp_path, server={SERVER_FILE: job()}))
    sync = output.last_sync
    assert sync is not None
    assert (sync.source, sync.status, sync.ended) == ("server", "Partial", None)
    assert (sync.started, sync.finished) == ("2026-12-16T03:00:06", "2026-12-16T03:00:12")
    main, uhd = sync.instances
    assert main.name == fenced("instance.name", "main")
    assert (main.service, main.status, main.completed) == ("sonarr", "Succeeded", True)
    counts = (
        main.custom_formats_created,
        main.custom_formats_updated,
        main.custom_formats_deleted,
        main.profiles_created,
        main.profiles_updated,
        main.sizes_synced,
    )
    assert counts == (2, 1, 1, 0, 1, 4)
    assert (main.media_naming_updated, main.media_management_updated) == (True, False)
    assert (main.warnings, main.errors) == (0, 0)
    assert uhd.name == fenced("instance.name", "4k")
    assert (uhd.service, uhd.status, uhd.completed, uhd.warnings, uhd.errors) == (
        "radarr",
        "Partial",
        False,
        1,
        1,
    )
    assert (sync.warnings, sync.errors) == (1, 1)
    assert [p.level for p in sync.problems] == ["error", "warning"]
    assert sync.problems[0].message == fenced(
        "problem.message", "4k: HTTP error: Recyclarr is unauthorized to talk to the service"
    )
    assert output.files_read == 1
    assert "last sync finished 2026-12-16T03:00:12 (status Partial)" in output.text()
    assert "did not complete" in output.text()


async def test_a_held_word_that_is_a_fixed_value_keeps_the_result_valid(tmp_path: Path) -> None:
    # Short held values equal to fixed values of the result (an app's kind, a source, a level):
    # kept where the schema allows only those values, removed from free text (#145).
    output = await last_run(logs(tmp_path, server={SERVER_FILE: job()}))
    held = HeldSecrets(["sonarr", "server", "error"])
    original = output.model_dump(mode="json")
    cleaned = clean_result(rc.LastRun, original, held)
    sync = rc.LastRun.model_validate_json(json.dumps(cleaned)).last_sync
    assert sync is not None
    assert (sync.source, sync.instances[0].service) == ("server", "sonarr")
    assert [p.level for p in sync.problems] == ["error", "warning"]
    assert "HTTP error" not in sync.problems[0].message
    assert f"HTTP {REDACTED}" in sync.problems[0].message
    # Without putting the fixed values back, the cleaned result is not valid at all.
    with pytest.raises(ValidationError):
        rc.LastRun.model_validate_json(json.dumps(held.scrub_json(original)))


async def test_only_the_last_jobs_records_are_counted(tmp_path: Path) -> None:
    content = [*job(OTHER, "Succeeded", hour="02"), *job(GUID, "Succeeded", hour="03")]
    sync = (await last_run(logs(tmp_path, server={SERVER_FILE: content}))).last_sync
    assert sync is not None
    assert sync.started == "2026-12-16T03:00:06"
    assert sync.instances[0].custom_formats_created == 2
    assert (sync.warnings, sync.errors) == (1, 1)


async def test_a_job_starts_at_its_first_instance_not_when_it_was_queued(tmp_path: Path) -> None:
    # A job queued while the one before ran waits: its queued record is not its start.
    content = [*job(OTHER, "Succeeded", hour="02"), *job(GUID, "Succeeded", hour="03")]
    queued = content.pop(len(job()))
    content.insert(3, queued)
    sync = (await last_run(logs(tmp_path, server={SERVER_FILE: content}))).last_sync
    assert sync is not None
    assert sync.started == "2026-12-16T03:00:06"


async def test_instance_results_of_another_job_are_not_this_jobs(tmp_path: Path) -> None:
    content = [line.replace(f"for job {GUID}", f"for job {OTHER}") for line in job()]
    sync = (await last_run(logs(tmp_path, server={SERVER_FILE: content}))).last_sync
    assert sync is not None
    assert [i.status for i in sync.instances] == [None, None]


async def test_a_server_log_with_no_job_yet_leads_to_the_one_before(tmp_path: Path) -> None:
    newest = [srv("09:19:24", "INF", "Quartz Scheduler created")]
    files = {SERVER_FILE: job(), "recyclarr-server_2026-12-17_09-19-05.debug.log": newest}
    output = await last_run(logs(tmp_path, server=files))
    assert output.last_sync is not None
    assert output.last_sync.finished == "2026-12-16T03:00:12"
    assert output.files_read == 2


async def test_only_the_newest_files_are_read(tmp_path: Path) -> None:
    empty = [srv("09:00:00", "INF", "Quartz Scheduler created")]
    files = {
        f"recyclarr-server_2026-12-2{i}_00-00-00.debug.log": empty for i in range(rc.MAX_FILES)
    }
    files[SERVER_FILE] = job()  # older than all of them
    output = await last_run(logs(tmp_path, server=files))
    assert output.last_sync is None
    assert output.files_read == rc.MAX_FILES


async def test_server_noise_in_a_job_is_not_an_instances(tmp_path: Path) -> None:
    content = job()
    content.insert(
        6, srv("03:00:08", "INF", "Executing endpoint 'HTTP: GET /api/v1/config-templates'")
    )
    content.insert(
        6, srv("03:00:08", "INF", "QualityProfile: Retrieved 39 Radarr quality profiles")
    )
    sync = (await last_run(logs(tmp_path, server={SERVER_FILE: content}))).last_sync
    assert sync is not None
    assert len(sync.instances) == 2


# --- a v7 or v8 run's log -----------------------------------------------------------------------


async def test_a_v7_run(tmp_path: Path) -> None:
    output = await last_run(logs(tmp_path, cli_={CLI_FILE: v7_run()}))
    assert output.searched_bytes == len("\n".join(v7_run())) + 1
    sync = output.last_sync
    assert sync is not None
    assert (sync.source, sync.status, sync.ended) == ("cli", None, "completed")
    # The date comes from the file's name; a time earlier than the last is the next day.
    assert (sync.started, sync.finished) == ("2026-12-16T23:58:44", "2026-12-17T00:00:02")
    movies, series = sync.instances
    assert movies.name == fenced("instance.name", "movies")
    assert (movies.service, movies.completed, movies.custom_formats_created) == ("radarr", True, 32)
    assert (movies.profiles_created, movies.sizes_synced) == (1, 14)
    assert (series.service, series.completed, series.errors) == ("sonarr", False, 2)
    assert sync.errors == 2


async def test_a_run_past_the_last_day_a_date_holds_stops_there(tmp_path: Path) -> None:
    # #179: a log named for 9999-12-31 whose clock goes past midnight is read up to midnight.
    content = [
        cli("23:59:58", "INF", "sonarr_main: Processing Sonarr server sonarr_main"),
        cli("23:59:59", "INF", "sonarr_main: Updated 3 Existing Custom Formats"),
        cli("00:00:01", "INF", "sonarr_main: Completed at 01/01/10000 00:00:01"),
    ]
    name = "recyclarr_9999-12-31_23-59-57.debug.log"
    sync = (await last_run(logs(tmp_path, cli_={name: content}))).last_sync
    assert sync is not None
    assert (sync.started, sync.finished) == ("9999-12-31T23:59:57", "9999-12-31T23:59:59")
    [only] = sync.instances
    assert (only.custom_formats_updated, only.completed) == (3, False)


async def test_a_v8_run_is_scoped(tmp_path: Path) -> None:
    content = [
        cli("11:07:51", "INF", "sonarr_main: Processing Sonarr server sonarr_main"),
        cli("11:07:51", "INF", "sonarr_main: All custom formats are already up to date!"),
        cli("11:07:51", "INF", "sonarr_main: Updated 3 Existing Custom Formats"),
        cli("11:07:51", "INF", "sonarr_main: Completed at 02/23/2026 11:07:51"),
        cli("11:07:52", "INF", "Updated 9 Existing Custom Formats"),  # no instance's scope
    ]
    name = "recyclarr_2026-12-16_11-07-50.debug.log"
    sync = (await last_run(logs(tmp_path, cli_={name: content}))).last_sync
    assert sync is not None
    [only] = sync.instances
    assert (only.custom_formats_updated, only.completed) == (3, True)
    assert sync.ended is None


@pytest.mark.parametrize(
    ("last", "ended"),
    [
        (cli("00:00:02", "ERR", "Exiting due to fatal error: Sonarr said no"), "fatal"),
        (cli("00:00:02", "INF", "Exiting due to signal interrupt"), "interrupted"),
    ],
)
async def test_how_a_run_ended(tmp_path: Path, last: str, ended: str) -> None:
    content = [*v7_run()[:-1], last]
    sync = (await last_run(logs(tmp_path, cli_={CLI_FILE: content}))).last_sync
    assert sync is not None
    assert sync.ended == ended


async def test_a_run_of_another_command_is_not_a_sync(tmp_path: Path) -> None:
    other = [cli("09:00:00", "DBG", "Recyclarr Version: 7.4.1"), cli("09:00:01", "INF", "Listing")]
    files = {CLI_FILE: v7_run(), "recyclarr_2026-12-17_09-00-00.debug.log": other}
    output = await last_run(logs(tmp_path, cli_=files))
    assert output.last_sync is not None
    assert output.last_sync.started == "2026-12-16T23:58:44"
    assert output.files_read == 2


async def test_the_later_of_a_server_and_a_cli_sync_is_returned(tmp_path: Path) -> None:
    older_cli = {"recyclarr_2026-12-15_04-00-00.debug.log": v7_run()}
    output = await last_run(logs(tmp_path, server={SERVER_FILE: job()}, cli_=older_cli))
    assert output.last_sync is not None
    assert output.last_sync.source == "server"
    output = await last_run(logs(tmp_path, cli_={CLI_FILE: v7_run()}))
    assert output.last_sync is not None
    assert output.last_sync.source == "cli"  # 2026-12-17 beats the server's 2026-12-16


# --- files and folders --------------------------------------------------------------------------


async def test_no_logs_yet(tmp_path: Path) -> None:
    output = await last_run(logs(tmp_path))
    assert (output.last_sync, output.files_read) == (None, 0)
    assert "no sync found" in output.text()


async def test_other_names_and_kinds_of_entry_are_not_read(tmp_path: Path) -> None:
    folder = logs(tmp_path, server={"recyclarr-server_2026-12-16_02-59-00.verbose.log": job()})
    (folder / "server" / "recyclarr-server_2026-12-17_00-00-00.debug.log").mkdir()
    os.mkfifo(folder / "server" / "recyclarr-server_2026-12-18_00-00-00.debug.log")
    (folder / "server" / "notes.debug.log").write_text("\n".join(job()))
    output = await last_run(folder)
    assert (output.last_sync, output.files_read) == (None, 0)


async def test_an_unreadable_folder_is_an_error_without_its_path(tmp_path: Path) -> None:
    with pytest.raises(ToolError) as raised:
        await last_run(tmp_path / "secret-dir")
    assert "FileNotFoundError" in str(raised.value)
    assert "secret-dir" not in str(raised.value)
    folder = logs(tmp_path)
    (folder / "server").write_text("not a folder")
    with pytest.raises(ToolError, match="NotADirectoryError"):
        await last_run(folder)


async def test_a_folder_with_too_many_entries_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rc, "MAX_ENTRIES", 2)
    folder = logs(tmp_path, server={f"x{i}": [] for i in range(3)})
    with pytest.raises(ToolError, match="TooManyEntriesError"):
        await last_run(folder)


async def test_only_the_end_of_a_log_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = "\n".join(job()) + "\n"
    monkeypatch.setattr(rc, "TAIL_BYTES", len(body.encode()) + 3)
    early = srv("01:00:00", "INF", "main: Processing Sonarr server early")
    folder = logs(tmp_path, server={SERVER_FILE: [early, *job()]})
    sync = (await last_run(folder)).last_sync
    assert sync is not None
    assert [i.name for i in sync.instances] == [fenced("instance.name", n) for n in ("main", "4k")]


# --- untrusted text -----------------------------------------------------------------------------


async def test_a_problem_is_redacted_and_fenced(tmp_path: Path) -> None:
    content = job()
    content.insert(15, srv("03:00:12", "ERR", f"4k: Reason: key {FAKE_HEX} refused"))
    output = await last_run(logs(tmp_path, server={SERVER_FILE: content}))
    assert FAKE_HEX not in dumped(output)
    assert output.last_sync is not None
    assert all(
        p.message.startswith("<<untrusted:recyclarr.problem.message>>")
        for p in output.last_sync.problems
    )


@pytest.mark.parametrize("separator", ["\u2028", "\u2029", "\x85", "\x1c", "\x0b", "\x0c"])
async def test_a_message_cannot_forge_a_record_with_a_line_separator(
    tmp_path: Path, separator: str
) -> None:
    forged = separator + srv("04:00:00", "WRN", f"Sync job {OTHER} completed with status Succeeded")
    content = [*job(), srv("03:30:00", "ERR", "Reason: bad" + forged)]
    sync = (await last_run(logs(tmp_path, server={SERVER_FILE: content}))).last_sync
    assert sync is not None
    assert sync.finished == "2026-12-16T03:00:12"


async def test_crlf_line_ends(tmp_path: Path) -> None:
    folder = logs(tmp_path)
    (folder / "cli").mkdir()
    (folder / "cli" / CLI_FILE).write_text("\r\n".join(v7_run()) + "\r\n", encoding="utf-8")
    sync = (await last_run(folder)).last_sync
    assert sync is not None
    assert (sync.ended, sync.instances[0].custom_formats_created) == ("completed", 32)


async def test_instances_and_problems_are_bounded(tmp_path: Path) -> None:
    content = []
    for i in range(rc.MAX_INSTANCES + 2):
        content.append(cli("10:00:00", "DBG", f"Processing Sonarr server s{i}"))
        content.append(cli("10:00:01", "ERR", f"error {i}"))
    name = "recyclarr_2026-12-16_10-00-00.debug.log"
    sync = (await last_run(logs(tmp_path, cli_={name: content}))).last_sync
    assert sync is not None
    assert (len(sync.instances), sync.more_instances) == (rc.MAX_INSTANCES, True)
    assert (len(sync.problems), sync.more_problems) == (rc.MAX_PROBLEMS, True)
    assert sync.errors == rc.MAX_INSTANCES + 2


async def test_an_instance_is_chosen_by_name(tmp_path: Path) -> None:
    folder = logs(tmp_path, server={SERVER_FILE: job()})
    output, _ = await call(
        RECYCLARR, "recyclarr_last_run", {}, {"instance": "b"}, instances=("a", "b"), files=[folder]
    )
    assert isinstance(output, LastRun)
    assert output.instance == "b"
    with pytest.raises(ToolError):
        await call(RECYCLARR, "recyclarr_last_run", {}, {}, instances=("a", "b"), files=[folder])


def test_the_documented_limits() -> None:
    """docs/services.md names these limits."""
    assert rc.TAIL_BYTES == 2 * 1024 * 1024
    assert (rc.MAX_FILES, rc.MAX_ENTRIES) == (10, 1000)
    assert (rc.MAX_INSTANCES, rc.MAX_PROBLEMS) == (20, 10)


@pytest.mark.parametrize(("sub", "name"), [("server", SERVER_FILE), ("cli", CLI_FILE)])
async def test_a_log_that_cannot_be_opened_is_an_error(tmp_path: Path, sub: str, name: str) -> None:
    folder = logs(tmp_path, **{"server" if sub == "server" else "cli_": {name: job()}})
    log = folder / sub / name
    log.chmod(0)
    try:
        with pytest.raises(ToolError, match="PermissionError"):
            await last_run(folder)
    finally:
        log.chmod(0o644)


async def test_a_server_log_with_crlf_line_ends(tmp_path: Path) -> None:
    folder = logs(tmp_path)
    (folder / "server").mkdir()
    (folder / "server" / SERVER_FILE).write_text("\r\n".join(job()) + "\r\n", encoding="utf-8")
    sync = (await last_run(folder)).last_sync
    assert sync is not None
    assert (sync.status, sync.instances[0].custom_formats_created) == ("Partial", 2)


async def test_the_last_jobs_problems_leave_out_the_job_before(tmp_path: Path) -> None:
    content = [*job(OTHER, "Partial", hour="02"), *job(GUID, "Succeeded", hour="03")]
    sync = (await last_run(logs(tmp_path, server={SERVER_FILE: content}))).last_sync
    assert sync is not None
    assert (sync.warnings, sync.errors) == (1, 1)  # not the earlier job's Partial results


async def test_a_fatal_record_is_an_error(tmp_path: Path) -> None:
    content = job()
    content.insert(14, srv("03:00:12", "FTL", "4k: fatal"))
    sync = (await last_run(logs(tmp_path, server={SERVER_FILE: content}))).last_sync
    assert sync is not None
    assert sync.instances[1].errors == 2
    assert [p.level for p in sync.problems] == ["fatal", "error", "warning"]


async def test_errors_come_before_warnings(tmp_path: Path) -> None:
    content = job()
    content[14], content[15] = content[15], content[14]  # the warning logged first
    sync = (await last_run(logs(tmp_path, server={SERVER_FILE: content}))).last_sync
    assert sync is not None
    assert [p.level for p in sync.problems] == ["error", "warning"]


async def test_counts_are_read_only_at_info_and_summed(tmp_path: Path) -> None:
    content = job()
    content.insert(5, srv("03:00:09", "DBG", "main: Created 50 New Custom Formats"))
    content.insert(
        5, srv("03:00:10", "INF", "main: Total of 3 sizes were synced for quality definition anime")
    )
    sync = (await last_run(logs(tmp_path, server={SERVER_FILE: content}))).last_sync
    assert sync is not None
    assert (sync.instances[0].custom_formats_created, sync.instances[0].sizes_synced) == (2, 7)


async def test_a_processing_record_scoped_with_another_name_is_no_instance(tmp_path: Path) -> None:
    content = job()
    content.insert(2, srv("03:00:05", "INF", "main: Processing Sonarr server other"))
    sync = (await last_run(logs(tmp_path, server={SERVER_FILE: content}))).last_sync
    assert sync is not None
    assert len(sync.instances) == 2


async def test_a_result_for_an_instance_that_did_not_run_adds_none(tmp_path: Path) -> None:
    content = [
        *job(),
        srv(
            "03:00:12",
            "INF",
            f"Sync instance ghost (Sonarr) completed with status Failed for job {GUID}",
        ),
    ]
    sync = (await last_run(logs(tmp_path, server={SERVER_FILE: content}))).last_sync
    assert sync is not None
    assert len(sync.instances) == 2


REF = "0123456789abcdef0123456789abcdef"
REF2 = "fedcba9876543210fedcba9876543210"


async def test_a_failed_jobs_results_after_its_job_line_are_its_problems(tmp_path: Path) -> None:
    # The shapes of SyncResultLogger.cs at v9.1.0.
    content = [
        srv("03:00:06", "INF", "main: Processing Sonarr server main"),
        srv("03:00:08", "INF", "main: Sonarr Version: 4.0.16.2944"),
        srv("03:00:09", "ERR", f"Sync job {GUID} completed with status Failed"),
        srv(
            "03:00:09",
            "ERR",
            f"Sync instance main (Sonarr) completed with status Failed for job {GUID}",
        ),
        srv("03:00:09", "ERR", f"Sync instance main stopped with ConnectionFailure for job {GUID}"),
        srv("03:00:09", "ERR", f"Planning outcome for main: InvalidCustomFormat {{}} (job {GUID})"),
        srv("03:00:09", "WRN", f"Planning outcome for main: Ignored {{}} (job {GUID})"),
        srv("03:00:09", "ERR", f"Planning outcome for main: Other {{}} (job {OTHER})"),
        srv("03:00:09", "ERR", f"Request to /api failed with status 500 for job {GUID} x"),
        srv("03:00:10", "WRN", "Failed to send notification: Response status code 500"),
    ]
    sync = (await last_run(logs(tmp_path, server={SERVER_FILE: content}))).last_sync
    assert sync is not None
    assert (sync.status, sync.warnings, sync.errors) == ("Failed", 1, 2)
    assert [p.message for p in sync.problems] == [
        fenced(
            "problem.message", f"Sync instance main stopped with ConnectionFailure for job {GUID}"
        ),
        fenced(
            "problem.message", f"Planning outcome for main: InvalidCustomFormat {{}} (job {GUID})"
        ),
        fenced("problem.message", f"Planning outcome for main: Ignored {{}} (job {GUID})"),
    ]
    main = sync.instances[0]
    assert (main.status, main.warnings, main.errors) == ("Failed", 1, 2)


def faulted_job() -> list[str]:
    """A job whose first instance faulted before its Processing record (v9.1.0 shapes): two others
    ran after it."""
    return [
        srv("03:00:01", "ERR", f"Unexpected sync fault {REF}: scope creation failed"),
        *job(),
        srv("03:00:12", "ERR", f"Sync instance lost completed with fault {REF} for job {GUID}"),
        srv(
            "03:00:12",
            "ERR",
            f"Sync instance lost (Sonarr) completed with status Failed for job {GUID}",
        ),
    ]


async def test_an_instance_that_faulted_before_its_first_processing_record_is_listed(
    tmp_path: Path,
) -> None:
    sync = (await last_run(logs(tmp_path, server={SERVER_FILE: faulted_job()}))).last_sync
    assert sync is not None
    names = [i.name for i in sync.instances]
    assert names == [fenced("instance.name", n) for n in ("main", "4k", "lost")]
    lost = sync.instances[2]
    assert (lost.service, lost.status, lost.completed) == ("sonarr", "Failed", False)
    assert (lost.warnings, lost.errors) == (0, 1)
    # The fault counts once, though it is logged twice: the job's 1 error and 1 warning, and it.
    assert (sync.warnings, sync.errors) == (1, 2)
    assert fenced(
        "problem.message", f"Unexpected sync fault {REDACTED}: scope creation failed"
    ) in [p.message for p in sync.problems]


def text_of(sync: Any) -> list[str]:
    return [p.message for p in sync.problems]


def fault(ref: str, text: str = "boom", t: str = "03:00:11") -> str:
    return srv(t, "ERR", f"Unexpected sync fault {ref}: {text}")


def result_lines(*extra: str, status: str = "Failed") -> list[str]:
    return [
        srv("03:00:20", "ERR", f"Sync job {GUID} completed with status {status}"),
        *extra,
    ]


def instance_status(name: str, service: str, status: str, level: str) -> str:
    return srv(
        "03:00:20",
        level,
        f"Sync instance {name} ({service}) completed with status {status} for job {GUID}",
    )


def instance_fault(name: str, ref: str) -> str:
    return srv("03:00:20", "ERR", f"Sync instance {name} completed with fault {ref} for job {GUID}")


def ran(name: str, service: str = "Sonarr") -> list[str]:
    return [
        srv("03:00:06", "INF", f"{name}: Processing {service} server {name}"),
        srv("03:00:09", "INF", f"{name}: Created 2 New Custom Formats"),
        srv("03:00:10", "INF", f"{name}: Completed at 12/16/2026 03:00:10"),
    ]


async def parsed(tmp_path: Path, content: list[str]) -> Any:
    sync = (await last_run(logs(tmp_path, server={SERVER_FILE: content}))).last_sync
    assert sync is not None
    return sync


async def test_a_middle_instance_that_faulted_before_its_processing_record_is_listed(
    tmp_path: Path,
) -> None:
    content = [
        *ran("main"),
        fault(REF, "scope creation failed"),
        *ran("4k", "Radarr"),
        *result_lines(
            instance_status("main", "Sonarr", "Succeeded", "INF"),
            instance_status("lost", "Sonarr", "Failed", "ERR"),
            instance_fault("lost", REF),
            instance_status("4k", "Radarr", "Succeeded", "INF"),
        ),
    ]
    sync = await parsed(tmp_path, content)
    lost = next(i for i in sync.instances if i.name == fenced("instance.name", "lost"))
    assert (lost.status, lost.completed, lost.errors) == ("Failed", False, 1)
    assert sync.errors == 1


async def test_an_instance_cut_off_with_a_fault_in_the_tail_is_not_listed(tmp_path: Path) -> None:
    # The tail begins after main's Processing record: its counts, its Completed record and the
    # fault of its cleanup are all that is left of it.
    content = [
        srv("03:00:09", "INF", "main: Created 2 New Custom Formats"),
        srv("03:00:10", "INF", "main: Completed at 12/16/2026 03:00:10"),
        fault(REF, "dispose failed"),
        *ran("4k", "Radarr"),
        *result_lines(
            instance_status("main", "Sonarr", "Failed", "ERR"),
            instance_fault("main", REF),
            instance_status("4k", "Radarr", "Succeeded", "INF"),
        ),
    ]
    sync = await parsed(tmp_path, content)
    assert [i.name for i in sync.instances] == [fenced("instance.name", "4k")]
    assert (sync.errors, text_of(sync)) == (
        1,
        [fenced("problem.message", f"Unexpected sync fault {REDACTED}: dispose failed")],
    )


@pytest.mark.parametrize(
    ("end", "ended", "errors"),
    [
        (
            srv("03:30:01", "INF", f"Sync job {GUID} was canceled ({REF2}): A task was canceled."),
            "canceled",
            1,
        ),
        (srv("03:30:01", "ERR", TIMEOUT), "timed_out", 2),
    ],
)
async def test_a_job_with_no_job_line_keeps_a_fault_before_its_first_processing_record(
    tmp_path: Path, end: str, ended: str, errors: int
) -> None:
    content = [
        srv("02:00:00", "INF", f"Sync job {OTHER} completed with status Succeeded"),
        fault(REF, "scope creation failed", "03:00:01"),
        *([srv("03:00:06", "INF", "4k: Processing Radarr server 4k")] if errors == 2 else []),
        end,
    ]
    sync = await parsed(tmp_path, content)
    assert (sync.ended, sync.errors) == (ended, errors)
    assert fenced(
        "problem.message", f"Unexpected sync fault {REDACTED}: scope creation failed"
    ) in (text_of(sync))


async def test_a_runner_fault_and_the_jobs_fault_result_count_once(tmp_path: Path) -> None:
    content = [
        *ran("main"),
        srv("03:00:12", "ERR", f"Unexpected sync runner fault {REF}: finalizer threw"),
        *result_lines(
            srv("03:00:20", "ERR", f"Sync job {GUID} completed with fault {REF}"),
            srv("03:00:20", "ERR", f"Sync job {GUID} completed with fault {REF2}"),
            status="Failed",
        ),
    ]
    sync = await parsed(tmp_path, content)
    messages = text_of(sync)
    assert sync.errors == 2
    assert fenced(
        "problem.message", f"Unexpected sync runner fault {REDACTED}: finalizer threw"
    ) in (messages)
    assert fenced("problem.message", f"Sync job {GUID} completed with fault {REDACTED}") in messages


async def test_a_pipeline_outcome_counts_toward_its_instance(tmp_path: Path) -> None:
    content = [
        *ran("main"),
        *result_lines(
            instance_status("main", "Sonarr", "Partial", "WRN"),
            srv(
                "03:00:20", "WRN", f"Pipeline outcome for main/CustomFormat: Foo {{}} (job {GUID})"
            ),
            status="Partial",
        ),
    ]
    sync = await parsed(tmp_path, content)
    assert (sync.instances[0].warnings, sync.instances[0].errors) == (1, 0)
    assert sync.warnings == 1


async def test_a_result_credits_the_longest_instance_name_it_starts_with(tmp_path: Path) -> None:
    content = [
        *ran("x"),
        *ran("x/y"),
        *result_lines(
            srv("03:00:20", "WRN", f"Pipeline outcome for x/y/CustomFormat: Foo {{}} (job {GUID})"),
            status="Partial",
        ),
    ]
    sync = await parsed(tmp_path, content)
    short, long = sync.instances
    assert (short.warnings, long.warnings) == (0, 1)


JOB_LINE = srv("03:00:12", "WRN", f"Sync job {GUID} completed with status Partial")


def crafted(head: list[str], tail: Callable[[int], str], end: list[str]) -> bytes:
    """``head``, then as many of ``tail``'s lines as fit before ``end`` in the end read of a log."""
    room = rc.TAIL_BYTES - len("\n".join(head + end).encode()) - 1
    lines: list[str] = []
    while room > len(line := tail(len(lines))) + 1:
        lines.append(line)
        room -= len(line) + 1
    return "\n".join(head + lines + end).encode()


def processed(count: int) -> list[str]:
    return [
        srv("03:00:06", "INF", f"n{i:05}x: Processing Sonarr server n{i:05}x") for i in range(count)
    ]


def results_of_the_shortest_name() -> bytes:
    # Each result names the shortest instance, the last of 2,000 tried, longest first.
    result = srv("03:00:13", "WRN", f"Pipeline outcome for a/CustomFormat: Foo (job {GUID})")
    return crafted([*processed(2000), *ran("a"), JOB_LINE], lambda _: result, [])


def faults_of_unprocessed_names() -> bytes:
    # A long span, then a fault result for each of many names that no record is scoped with.
    span = [srv("03:00:07", "INF", f"a: Updated {i} Existing Custom Formats") for i in range(5000)]

    def result(i: int) -> str:
        name = f"m{i // 2}x"
        if i % 2 == 0:
            return instance_status(name, "Sonarr", "Failed", "ERR")
        return instance_fault(name, REF)

    return crafted([*ran("a"), *span, fault(REF), JOB_LINE], result, [])


def unscoped_records_among_many_names() -> bytes:
    # Each unscoped record in the job's window is tried against every instance's name.
    record = srv("03:00:07", "INF", "Request finished HTTP/1.1 GET /health - 200")
    return crafted(processed(2000), lambda _: record, [JOB_LINE])


@pytest.mark.timing
@pytest.mark.parametrize(
    "content",
    [results_of_the_shortest_name, faults_of_unprocessed_names, unscoped_records_among_many_names],
)
def test_a_crafted_log_parses_in_time_linear_in_its_length(content: Callable[[], bytes]) -> None:
    # #275: the names were sorted for each record, and the span scanned for each fault result's
    # name: 6 to 12 s (longer under coverage) for such a log of 2 MiB, against well under a
    # second.
    log = content()
    assert len(log) > rc.TAIL_BYTES - 200
    started = time.perf_counter()
    sync = rc.parse_server(log, False)
    assert time.perf_counter() - started < 2.0
    assert sync is not None
    assert sync.more_instances


async def test_a_result_with_a_fault_reference_nobody_logged_lists_no_instance(
    tmp_path: Path,
) -> None:
    content = faulted_job()[1:]
    sync = (await last_run(logs(tmp_path, server={SERVER_FILE: content}))).last_sync
    assert sync is not None
    assert len(sync.instances) == 2
    # The result record itself is a problem of the job.
    assert (sync.warnings, sync.errors) == (1, 2)


async def test_a_fault_in_a_jobs_window_is_its_problem_and_counts_once(tmp_path: Path) -> None:
    content = job()
    content.insert(5, srv("03:00:08", "ERR", f"main: Unexpected sync fault {REF2}: nope"))
    content.insert(5, srv("03:00:08", "ERR", f"Unexpected sync fault {REF}: boom"))
    content.append(
        srv("03:00:12", "ERR", f"Sync instance main completed with fault {REF} for job {GUID}")
    )
    sync = (await last_run(logs(tmp_path, server={SERVER_FILE: content}))).last_sync
    assert sync is not None
    messages = [p.message for p in sync.problems]
    assert messages.count(fenced("problem.message", f"Unexpected sync fault {REDACTED}: boom")) == 1
    assert not any("completed with fault" in m for m in messages)
    assert (sync.warnings, sync.errors) == (1, 3)
    assert (sync.instances[0].warnings, sync.instances[0].errors) == (0, 2)


async def test_a_timed_out_job_keeps_the_fault_of_its_instance(tmp_path: Path) -> None:
    content = [
        srv("04:00:06", "INF", "main: Processing Sonarr server main"),
        srv("04:00:08", "ERR", f"Unexpected sync fault {REF}: boom"),
        srv("04:00:30", "ERR", TIMEOUT),
    ]
    sync = (await last_run(logs(tmp_path, server={SERVER_FILE: content}))).last_sync
    assert sync is not None
    assert (sync.ended, sync.errors) == ("timed_out", 2)
    assert fenced("problem.message", f"Unexpected sync fault {REDACTED}: boom") in [
        p.message for p in sync.problems
    ]


async def test_unscoped_server_records_in_a_jobs_window_are_not_its_problems(
    tmp_path: Path,
) -> None:
    content = job()
    content.insert(5, srv("03:00:08", "ERR", "Request finished with status 503 in 4 ms"))
    content.insert(5, srv("03:00:08", "WRN", "Quartz misfire: the trigger was late"))
    sync = (await last_run(logs(tmp_path, server={SERVER_FILE: content}))).last_sync
    assert sync is not None
    assert (sync.warnings, sync.errors) == (1, 1)
    assert all("503" not in p.message and "Quartz" not in p.message for p in sync.problems)


async def test_a_tail_cut_after_an_instances_processing_record_does_not_list_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = job()
    text = "\n".join(content) + "\n"
    # Cut after the first instance's Processing record: the tail holds its counts and the second
    # instance, and the job's results name both.
    cut = text.index("[2026-12-16 03:00:07 DBG] main: Sonarr Version")
    monkeypatch.setattr(rc, "TAIL_BYTES", len(text) - cut + 5)
    sync = (await last_run(logs(tmp_path, server={SERVER_FILE: content}))).last_sync
    assert sync is not None
    assert sync.started == "2026-12-16T03:00:11"
    assert [i.name for i in sync.instances] == [fenced("instance.name", "4k")]
    assert sync.status == "Partial"


async def test_exactly_as_many_instances_as_shown_is_not_more(tmp_path: Path) -> None:
    content = [
        cli("10:00:00", "DBG", f"Processing Sonarr server s{i}") for i in range(rc.MAX_INSTANCES)
    ]
    name = "recyclarr_2026-12-16_10-00-00.debug.log"
    sync = (await last_run(logs(tmp_path, cli_={name: content}))).last_sync
    assert sync is not None
    assert (len(sync.instances), sync.more_instances) == (rc.MAX_INSTANCES, False)


async def test_reading_stops_at_the_newest_file_with_a_sync(tmp_path: Path) -> None:
    files = {
        "recyclarr-server_2026-12-17_09-19-05.debug.log": [
            srv("09:19:24", "INF", "Quartz Scheduler created")
        ],
        SERVER_FILE: job(),
        "recyclarr-server_2026-12-15_00-00-00.debug.log": job(OTHER, hour="01"),
    }
    output = await last_run(logs(tmp_path, server=files))
    assert output.files_read == 2


# --- what lies between v9 jobs, and jobs that end with no job line (SyncJobExecution.cs) -------


async def test_records_after_a_jobs_results_are_not_the_next_jobs(tmp_path: Path) -> None:
    first = job(OTHER, "Failed", hour="02")
    after = [
        srv("02:00:12", "ERR", f"Sync job {OTHER} completed with fault {FAKE_HEX}"),
        srv("02:00:13", "WRN", "Failed to send notification: Response status code 500"),
        srv("02:30:00", "WRN", "Quartz misfire: the trigger was late"),
    ]
    content = [*first, *after, *job(GUID, "Partial", hour="03")]
    sync = (await last_run(logs(tmp_path, server={SERVER_FILE: content}))).last_sync
    assert sync is not None
    assert (sync.status, sync.warnings, sync.errors) == ("Partial", 1, 1)
    assert all("notification" not in p.message and OTHER not in p.message for p in sync.problems)


@pytest.mark.parametrize(
    ("end", "ended"),
    [
        (srv("04:00:30", "ERR", TIMEOUT), "timed_out"),
        (
            srv(
                "04:00:30",
                "INF",
                f"Sync job {GUID} was canceled ({FAKE_HEX}): The operation was canceled.",
            ),
            "canceled",
        ),
        (srv("04:00:30", "ERR", f"Unexpected sync job fault {FAKE_HEX}: boom"), "faulted"),
    ],
)
async def test_a_job_with_no_job_line_is_reported_as_it_ended(
    tmp_path: Path, end: str, ended: str
) -> None:
    unfinished = [
        srv("04:00:05", "INF", "main: Processing Sonarr server main"),
        srv("04:00:06", "INF", "main: Created 7 New Custom Formats"),
        end,
    ]
    content = [*job(OTHER, "Succeeded", hour="03"), *unfinished]
    sync = (await last_run(logs(tmp_path, server={SERVER_FILE: content}))).last_sync
    assert sync is not None
    assert (sync.status, sync.ended) == (None, ended)
    assert (sync.started, sync.finished) == ("2026-12-16T04:00:05", "2026-12-16T04:00:30")
    [main] = sync.instances
    assert (main.custom_formats_created, main.completed, main.status) == (7, False, None)
    if ended != "canceled":  # logged at INF
        assert sync.errors == 1


async def test_a_job_after_one_that_timed_out_has_only_its_own_records(tmp_path: Path) -> None:
    timed_out = [
        srv("02:30:05", "INF", "main: Processing Sonarr server main"),
        srv("02:30:06", "INF", "main: Created 7 New Custom Formats"),
        srv("02:59:59", "ERR", TIMEOUT.replace(GUID, OTHER)),
    ]
    content = [*job(OTHER, "Succeeded", hour="02"), *timed_out, *job(GUID, "Partial", hour="03")]
    sync = (await last_run(logs(tmp_path, server={SERVER_FILE: content}))).last_sync
    assert sync is not None
    assert (sync.status, sync.ended, sync.started) == ("Partial", None, "2026-12-16T03:00:06")
    assert sync.instances[0].custom_formats_created == 2
    assert sync.errors == 1


async def test_a_job_with_no_instance_has_no_start(tmp_path: Path) -> None:
    content = [srv("04:00:30", "ERR", f"Unexpected sync job fault {FAKE_HEX}")]
    sync = (await last_run(logs(tmp_path, server={SERVER_FILE: content}))).last_sync
    assert sync is not None
    assert (sync.started, sync.ended, sync.instances, sync.errors) == (None, "faulted", [], 1)


async def test_the_last_end_marker_of_a_run_is_how_it_ended(tmp_path: Path) -> None:
    content = [*v7_run(), cli("00:00:03", "ERR", "Exiting due to fatal error: late")]
    sync = (await last_run(logs(tmp_path, cli_={CLI_FILE: content}))).last_sync
    assert sync is not None
    assert sync.ended == "fatal"


async def test_an_instance_name_with_a_colon_keeps_its_records(tmp_path: Path) -> None:
    content = [
        cli("11:07:51", "INF", "a: Processing Radarr server a"),
        cli("11:07:51", "INF", "a: Created 1 New Custom Formats"),
        cli("11:07:52", "INF", "a: b: Processing Sonarr server a: b"),
        cli("11:07:52", "INF", "a: b: Created 4 New Custom Formats"),
    ]
    name = "recyclarr_2026-12-16_11-07-50.debug.log"
    sync = (await last_run(logs(tmp_path, cli_={name: content}))).last_sync
    assert sync is not None
    assert [i.custom_formats_created for i in sync.instances] == [1, 4]


async def test_impossible_times_are_not_records_and_impossible_names_not_logs(
    tmp_path: Path,
) -> None:
    content = [*v7_run()[:-1], "[99:99:99 INF] Created 5 New Custom Formats", v7_run()[-1]]
    files = {
        CLI_FILE: content,
        "recyclarr_2026-02-30_00-00-00.debug.log": v7_run(),
        "recyclarr_2026-13-01_00-00-00.debug.log": v7_run(),
    }
    output = await last_run(logs(tmp_path, cli_=files))
    assert output.files_read == 1
    assert output.last_sync is not None
    assert output.last_sync.started == "2026-12-16T23:58:44"
    assert output.last_sync.instances[1].custom_formats_created == 0
    server = [
        srv("03:00:12", "WRN", f"Sync job {GUID} completed with status Partial", "2026-13-01")
    ]
    (tmp_path / "s").mkdir()
    output = await last_run(logs(tmp_path / "s", server={SERVER_FILE: server}))
    assert output.last_sync is None


async def test_newest_is_by_the_time_in_the_name(tmp_path: Path) -> None:
    older = {"recyclarr_2026-12-15_23-00-00.debug.log": v7_run()}
    newer = [line.replace("Created 32", "Created 3") for line in v7_run()]
    files = {**older, "recyclarr_2026-12-16_01-00-00.debug.log": newer}
    sync = (await last_run(logs(tmp_path, cli_=files))).last_sync
    assert sync is not None
    assert sync.instances[0].custom_formats_created == 3


async def test_too_many_stuck_reads_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #186: with every read place taken, the tool fails at once.
    monkeypatch.setattr(file_reads, "_reads", threading.BoundedSemaphore(1))
    file_reads._reads.acquire()
    with pytest.raises(ToolError, match="FileReadsStuckError"):
        await last_run(logs(tmp_path))


# --- a v9 server's records between jobs, and a job far before the end (#298) ---------------------

OLDER_SERVER_FILE = "recyclarr-server_2026-12-15_02-59-00.debug.log"


PAST_BOUND = "a log goes back further than the part of it searched, with no sync in that part"


def unknown_text(searched: int, why: str = PAST_BOUND) -> str:
    return f"recyclarr main: last sync unknown: {why} ({searched} bytes of logs searched in all)"


def between_jobs(size: int, first_day: int = 17) -> list[str]:
    """At least ``size`` bytes of what a v9 server logs between jobs: a framework record for each
    health check (Docker runs the image's HEALTHCHECK every 30 seconds by default; the text is
    ASP.NET Core's, as field reports give it) and, at DBG, each request to Sonarr or Radarr and its
    response (HttpLoggingHandler.cs at v9.1.0)."""
    url = "http://sonarr.example.net:8989/api/v3/customformat"
    out: list[str] = []
    written = second = 0
    while written < size:
        day = f"2026-12-{first_day + second // 86400:02}"
        clock = f"{second // 3600 % 24:02}:{second // 60 % 60:02}:{second % 60:02}"
        for line in (
            srv(clock, "DBG", "All hosts are allowed.", day),
            srv(clock, "DBG", f"HTTP Request: GET {url}", day),
            srv(clock, "DBG", f"HTTP Response: 200 GET {url}", day),
        ):
            out.append(line)
            written += len(line) + 1
        second += 30
    return out


def size_of(folder: Path, name: str) -> int:
    return (folder / "server" / name).stat().st_size


async def test_the_last_sync_far_before_the_end_of_a_server_log_is_found(tmp_path: Path) -> None:
    # As in the field: the sync 4.5 MB back in a 4.9 MB log, an older log with an older sync.
    jobs = [*job(OTHER, "Succeeded", hour="02"), *job()]
    newest = [*between_jobs(400_000, first_day=15), *jobs, *between_jobs(4_500_000)]
    files = {SERVER_FILE: newest, OLDER_SERVER_FILE: job(OTHER, hour="01")}
    folder = logs(tmp_path, server=files)
    output = await last_run(folder)
    assert (output.last_sync_known, output.files_read) == (True, 1)
    assert rc.TAIL_BYTES < output.searched_bytes <= size_of(folder, SERVER_FILE)
    # The last job is read as it would be at the end of the log.
    (tmp_path / "alone").mkdir()
    alone = await last_run(logs(tmp_path / "alone", server={SERVER_FILE: jobs}))
    assert output.last_sync == alone.last_sync
    sync = output.last_sync
    assert sync is not None
    assert (sync.finished, sync.status) == ("2026-12-16T03:00:12", "Partial")


async def test_past_the_bound_the_last_sync_is_unknown_not_an_older_logs(tmp_path: Path) -> None:
    files = {SERVER_FILE: [*job(), *between_jobs(rc.SCAN_BYTES)], OLDER_SERVER_FILE: job(OTHER)}
    output = await last_run(logs(tmp_path, server=files))
    assert (output.last_sync, output.last_sync_known, output.unknown_reason) == (
        None,
        False,
        "bound",
    )
    assert (output.searched_bytes, output.files_read) == (rc.SCAN_BYTES, 1)
    assert output.text() == unknown_text(rc.SCAN_BYTES)


async def test_an_older_log_is_read_when_the_newest_holds_no_sync_at_all(tmp_path: Path) -> None:
    files = {SERVER_FILE: between_jobs(3 * rc.TAIL_BYTES // 2), OLDER_SERVER_FILE: job(OTHER)}
    folder = logs(tmp_path, server=files)
    output = await last_run(folder)
    assert output.last_sync is not None
    assert output.last_sync.finished == "2026-12-16T03:00:12"
    assert (output.last_sync_known, output.files_read) == (True, 2)
    whole = size_of(folder, SERVER_FILE) + size_of(folder, OLDER_SERVER_FILE)
    assert output.searched_bytes == whole


async def test_the_bound_counts_every_server_log_searched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rc, "SCAN_BYTES", 2 * rc.TAIL_BYTES)
    files = {
        SERVER_FILE: between_jobs(3 * rc.TAIL_BYTES // 2),
        OLDER_SERVER_FILE: [*job(OTHER), *between_jobs(rc.TAIL_BYTES)],
    }
    output = await last_run(logs(tmp_path, server=files))
    assert (output.last_sync, output.last_sync_known, output.unknown_reason) == (
        None,
        False,
        "bound",
    )
    assert (output.searched_bytes, output.files_read) == (2 * rc.TAIL_BYTES, 2)


async def test_the_search_back_stops_at_its_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rc, "SCAN_SECONDS", 0.0)
    files = {SERVER_FILE: [*job(), *between_jobs(rc.TAIL_BYTES)], OLDER_SERVER_FILE: job(OTHER)}
    output = await last_run(logs(tmp_path, server=files))
    assert (output.last_sync, output.last_sync_known, output.unknown_reason) == (
        None,
        False,
        "bound",
    )
    assert output.searched_bytes == rc.TAIL_BYTES


async def test_the_search_back_time_is_shared_by_every_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Each read takes 7.5 s on this clock: the newest log, with no job, takes 15 s to search to
    # its start, so the older log's end read ends past the 20 s every log shares, and its job,
    # found back with time to spare were the time each log's own, is not searched for.
    files = {
        SERVER_FILE: between_jobs(rc.TAIL_BYTES + 1000),
        OLDER_SERVER_FILE: [*job(OTHER), *between_jobs(rc.TAIL_BYTES + 1000)],
    }
    folder = logs(tmp_path, server=files)
    now = [0.0]
    monkeypatch.setattr(rc, "time", SimpleNamespace(monotonic=lambda: now[0]))
    real = file_reads.read_at

    def slow(fd: int, start: int, length: int) -> bytes:
        now[0] += 7.5
        return real(fd, start, length)

    monkeypatch.setattr(rc, "read_at", slow)
    output = await last_run(folder)
    assert (output.last_sync, output.unknown_reason, output.files_read) == (None, "bound", 2)
    assert now[0] == 22.5  # three reads: the newest log's two, the older log's end


async def test_the_search_back_time_is_shared_by_the_run_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The server log's job is found back and read by 22.5 s on this clock, past the 20 s every
    # log shares: the run log, read next, is not searched back, though its run would be found
    # with 20 s of its own, and its last sync is unknown.
    files = {SERVER_FILE: [*job(), *between_jobs(rc.TAIL_BYTES + 1000)]}
    folder = logs(tmp_path, server=files, cli_={LONG_RUN_FILE: v8_run(requests(3_000_000))})
    now = [0.0]
    monkeypatch.setattr(rc, "time", SimpleNamespace(monotonic=lambda: now[0]))
    real = file_reads.read_at

    def slow(fd: int, start: int, length: int) -> bytes:
        now[0] += 7.5
        return real(fd, start, length)

    monkeypatch.setattr(rc, "read_at", slow)
    output = await last_run(folder)
    assert (output.last_sync, output.unknown_reason, output.files_read) == (None, "bound", 2)
    assert now[0] == 30.0  # four reads: the server log's three, the run log's end


def ending_at(lines: list[str], size: int) -> list[str]:
    """``lines``, then records between jobs, and one record that pads the log to ``size`` bytes."""
    out = list(lines)
    used = len("\n".join(lines).encode()) + 1
    for line in between_jobs(size - used):
        if used + len(line) + 1 > size - 100:
            break
        out.append(line)
        used += len(line) + 1
    pad = srv("09:00:00", "DBG", "x")
    return [*out, pad + "x" * (size - used - len(pad) - 1)]


@pytest.mark.parametrize("into", [0, 1, 30])
async def test_a_job_line_cut_by_the_end_read_is_found(tmp_path: Path, into: int) -> None:
    # The end read begins at the start of the job line, or inside it: the line is cut from it.
    content = job()
    at = len("\n".join(content[: content.index(JOB_LINE)]).encode()) + 1
    folder = logs(tmp_path, server={SERVER_FILE: ending_at(content, at + into + rc.TAIL_BYTES)})
    assert size_of(folder, SERVER_FILE) == at + into + rc.TAIL_BYTES
    sync = (await last_run(folder)).last_sync
    assert sync is not None
    assert (sync.finished, sync.status) == ("2026-12-16T03:00:12", "Partial")


@pytest.mark.parametrize("into", [36, 70])
async def test_a_job_line_split_between_parts_searched_is_found(tmp_path: Path, into: int) -> None:
    # The second part searched back ends inside the job line's id: the line is read whole.
    content = job()
    at = len("\n".join(content[: content.index(JOB_LINE)]).encode()) + 1
    lines = ending_at(content, at + into + 2 * rc.TAIL_BYTES - 1)
    sync = (await last_run(logs(tmp_path, server={SERVER_FILE: lines}))).last_sync
    assert sync is not None
    assert (sync.finished, sync.status) == ("2026-12-16T03:00:12", "Partial")


async def test_a_job_far_before_the_end_of_a_log_with_crlf_line_ends(tmp_path: Path) -> None:
    folder = logs(tmp_path)
    (folder / "server").mkdir()
    content = [*job(), *between_jobs(3_000_000)]
    (folder / "server" / SERVER_FILE).write_text("\r\n".join(content) + "\r\n", encoding="utf-8")
    sync = (await last_run(folder)).last_sync
    assert sync is not None
    assert (sync.finished, sync.instances[0].custom_formats_created) == ("2026-12-16T03:00:12", 2)


async def test_the_read_before_a_job_found_back_drops_the_line_it_cuts(tmp_path: Path) -> None:
    # The read before the job's end begins inside a message that holds a whole record.
    embedded = srv("03:00:05", "INF", "ghost: Processing Sonarr server ghost")
    line = srv("02:59:00", "ERR", "Reason: " + embedded)
    content = job()
    into_job = len("\n".join(content[: content.index(JOB_LINE)]).encode()) + 1
    start = line.index(embedded) + rc.TAIL_BYTES - into_job
    lines = [*ending_at([line], start), *content, *between_jobs(rc.TAIL_BYTES)]
    sync = (await last_run(logs(tmp_path, server={SERVER_FILE: lines}))).last_sync
    assert sync is not None
    assert [i.name for i in sync.instances] == [fenced("instance.name", n) for n in ("main", "4k")]
    assert sync.started == "2026-12-16T03:00:06"


async def test_the_last_of_two_job_ends_in_a_part_searched_is_the_last_job(
    tmp_path: Path,
) -> None:
    # Both ends lie in one part searched back; the last job's results run past what a read from
    # the first end would hold.
    first, last = job(OTHER, "Succeeded", hour="02"), job()
    end = last.index(JOB_LINE)  # the same line in both
    into = len("\n".join(last[:end]).encode()) + 1
    first_end = len("\n".join(first[:end]).encode()) + 1
    size = first_end - 10 + 2 * rc.TAIL_BYTES - 1
    lines = ending_at([*ending_at(first, first_end + rc.TAIL_BYTES - 290 - into), *last], size)
    sync = (await last_run(logs(tmp_path, server={SERVER_FILE: lines}))).last_sync
    assert sync is not None
    assert (sync.finished, sync.status) == ("2026-12-16T03:00:12", "Partial")
    assert [i.status for i in sync.instances] == ["Succeeded", "Partial"]


async def test_a_line_cut_past_a_part_searched_is_not_a_job_end(tmp_path: Path) -> None:
    # In full, the line is no job's end; cut where the bytes read past a part stop, it would be.
    decoy = srv("05:00:00", "INF", f"Sync job {OTHER} completed with status Succeeded")
    size = 3 * rc.TAIL_BYTES
    at = size - rc.TAIL_BYTES + 1 + rc._END_LINE - len(decoy)
    lines = ending_at([*ending_at(job(), at), decoy + "Succeeded" * 3], size)
    output = await last_run(logs(tmp_path, server={SERVER_FILE: lines}))
    assert output.last_sync is not None
    assert output.last_sync.finished == "2026-12-16T03:00:12"


async def test_a_job_that_ended_on_the_first_line_of_a_log_is_found(tmp_path: Path) -> None:
    first = srv("04:00:30", "ERR", f"Unexpected sync job fault {FAKE_HEX}: boom")
    output = await last_run(logs(tmp_path, server={SERVER_FILE: [first, *between_jobs(3_000_000)]}))
    assert output.last_sync is not None
    assert (output.last_sync.ended, output.last_sync.finished) == ("faulted", "2026-12-16T04:00:30")


async def test_a_job_end_whose_message_runs_past_the_read_is_found(tmp_path: Path) -> None:
    # One record, longer than the read from it: no line of it ends in the read.
    first = srv("04:00:30", "ERR", f"Unexpected sync job fault {FAKE_HEX}: " + "x" * 3_000_000)
    output = await last_run(logs(tmp_path, server={SERVER_FILE: [first]}))
    assert output.last_sync is not None
    assert (output.last_sync.ended, output.last_sync_known) == ("faulted", True)


async def test_a_line_cut_at_the_end_of_the_read_after_a_job_is_not_a_job_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # In full, the line is no job's end (its status is too long); cut where the read from the job's
    # end stops, it would be one.
    monkeypatch.setattr(rc, "TAIL_BYTES", 4096)
    content = job()
    at = len("\n".join(content[: content.index(JOB_LINE)]).encode()) + 1
    decoy = srv("05:00:00", "INF", f"Sync job {OTHER} completed with status Succeeded")
    cut_at = at + rc.TAIL_BYTES
    filled = ending_at(content, cut_at - len(decoy))
    lines = [*filled, decoy + "Succeeded" * 3, *between_jobs(2 * rc.TAIL_BYTES)]
    folder = logs(tmp_path, server={SERVER_FILE: lines})
    assert len("\n".join([*filled, decoy]).encode()) == cut_at
    sync = (await last_run(folder)).last_sync
    assert sync is not None
    assert (sync.finished, sync.status) == ("2026-12-16T03:00:12", "Partial")


# --- a v7 or v8 run's log longer than the end read (#305) --------------------------------------

LONG_RUN_FILE = "recyclarr_2026-12-16_11-07-50.debug.log"
OLDER_CLI_FILE = "recyclarr_2026-12-15_23-58-44.debug.log"


def requests(size: int, scope: str = "sonarr_main: ") -> list[str]:
    """At least ``size`` bytes of a run's requests to Sonarr and their responses, at DBG
    (FlurlLoggingEventHandlers.cs at v7.4.0, HttpLoggingHandler.cs at v8.8.1): scoped with the
    instance's name from v8.4, when every record of an instance is."""
    url = "http://sonarr.example.net:8989/api/v3/customformat"
    pair = [
        cli("11:08:00", "DBG", f"{scope}HTTP Request: PUT {url}"),
        cli("11:08:00", "DBG", f"{scope}HTTP Response: 202 PUT {url}"),
    ]
    return pair * (size // sum(len(line) + 1 for line in pair) + 1)


def v8_run(*middle: list[str]) -> list[str]:
    """A v8.4 or later run of one instance, scoped (InstanceSyncProcessor.cs at v8.8.1)."""
    out = [
        cli("11:07:50", "DBG", "Recyclarr Version: 8.8.1"),
        cli("11:07:51", "INF", "sonarr_main: Processing Sonarr server sonarr_main"),
        cli("11:07:51", "INF", "sonarr_main: Updated 3 Existing Custom Formats"),
    ]
    for part in middle:
        out.extend(part)
    return [
        *out,
        cli("11:09:00", "ERR", "sonarr_main: Reason: Sonarr refused"),
        cli("11:09:01", "INF", "sonarr_main: Completed at 12/16/2026 11:09:01"),
        cli("11:09:02", "DBG", "Cleaning up logs using max files of 20"),
    ]


def cli_size(folder: Path, name: str) -> int:
    return (folder / "cli" / name).stat().st_size


async def test_a_run_far_longer_than_the_end_read_is_found(tmp_path: Path) -> None:
    files = {LONG_RUN_FILE: v8_run(requests(3_000_000)), OLDER_CLI_FILE: v7_run()}
    output = await last_run(logs(tmp_path, cli_=files))
    assert (output.last_sync_known, output.files_read) == (True, 1)
    sync = output.last_sync
    assert sync is not None
    assert (sync.started, sync.finished) == ("2026-12-16T11:07:50", "2026-12-16T11:09:02")
    assert (sync.ended, sync.errors, sync.skipped_bytes) == ("completed", 1, 0)
    [only] = sync.instances
    assert (only.custom_formats_updated, only.completed, only.errors) == (3, True, 1)


async def test_a_run_past_the_bound_is_unknown_not_an_older_runs(tmp_path: Path) -> None:
    files = {LONG_RUN_FILE: v8_run(requests(rc.SCAN_BYTES)), OLDER_CLI_FILE: v7_run()}
    output = await last_run(logs(tmp_path, cli_=files))
    assert (output.last_sync, output.last_sync_known, output.unknown_reason) == (
        None,
        False,
        "bound",
    )
    assert (output.searched_bytes, output.files_read) == (rc.SCAN_BYTES, 1)


async def test_a_long_log_of_no_run_leads_to_the_run_before(tmp_path: Path) -> None:
    # Another command's log (no Processing record), longer than the end read.
    files = {LONG_RUN_FILE: requests(3_000_000, scope=""), OLDER_CLI_FILE: v7_run()}
    folder = logs(tmp_path, cli_=files)
    output = await last_run(folder)
    assert output.last_sync is not None
    assert output.last_sync.started == "2026-12-15T23:58:44"
    assert (output.last_sync_known, output.files_read) == (True, 2)
    whole = cli_size(folder, LONG_RUN_FILE) + cli_size(folder, OLDER_CLI_FILE)
    assert output.searched_bytes == whole


async def test_the_middle_of_a_very_long_run_is_skipped_and_said_so(tmp_path: Path) -> None:
    lost = [cli("11:08:30", "ERR", "sonarr_main: Reason: lost in the middle")]
    run = v8_run(requests(3_000_000), lost, requests(3_000_000))
    folder = logs(tmp_path, cli_={LONG_RUN_FILE: run})
    output = await last_run(folder)
    sync = output.last_sync
    assert sync is not None
    at = len("\n".join(run[:1]).encode()) + 1  # the Processing record
    unread = cli_size(folder, LONG_RUN_FILE) - 2 * rc.TAIL_BYTES - at
    assert unread <= sync.skipped_bytes < unread + 100
    assert (sync.ended, sync.errors) == ("completed", 1)
    assert sync.instances[0].custom_formats_updated == 3
    assert f"; {sync.skipped_bytes} bytes of its log not read" in output.text()


async def test_a_v7_run_far_longer_than_the_end_read_keeps_its_unscoped_records(
    tmp_path: Path,
) -> None:
    # CompositeSyncPipeline.cs at v7.4.0: Processing at DBG, unscoped.
    run = [
        cli("11:07:50", "DBG", "Recyclarr Version: 7.4.1"),
        cli("11:07:51", "DBG", "Processing Sonarr server series"),
        *requests(3_000_000, scope=""),
        cli("11:09:01", "ERR", "HTTP error"),
        cli("11:09:02", "DBG", "Cleaning up logs using max files of 20"),
    ]
    sync = (await last_run(logs(tmp_path, cli_={LONG_RUN_FILE: run}))).last_sync
    assert sync is not None
    [series] = sync.instances
    assert (series.service, series.errors, sync.finished) == ("sonarr", 1, "2026-12-16T11:09:02")


async def test_a_processing_record_of_another_scope_is_not_searched_back_to(
    tmp_path: Path,
) -> None:
    other = [cli("11:08:10", "INF", "sonarr_main: Processing Sonarr server other")]
    run = v8_run(requests(3_000_000), other, requests(3_000_000))
    sync = (await last_run(logs(tmp_path, cli_={LONG_RUN_FILE: run}))).last_sync
    assert sync is not None
    assert [i.name for i in sync.instances] == [fenced("instance.name", "sonarr_main")]


async def test_an_instance_of_a_long_name_is_searched_back_to(tmp_path: Path) -> None:
    name = "\U00010348" * 100  # 400 bytes in UTF-8
    run = [
        cli("11:07:51", "INF", f"{name}: Processing Radarr server {name}"),
        *requests(3_000_000, scope=f"{name}: "),
        cli("11:09:00", "ERR", f"{name}: Reason: refused"),
    ]
    sync = (await last_run(logs(tmp_path, cli_={LONG_RUN_FILE: run}))).last_sync
    assert sync is not None
    [only] = sync.instances
    assert (only.service, only.errors) == ("radarr", 1)


async def test_a_run_far_longer_than_the_end_read_with_crlf_line_ends(tmp_path: Path) -> None:
    folder = logs(tmp_path)
    (folder / "cli").mkdir()
    run = v8_run(requests(3_000_000))
    (folder / "cli" / LONG_RUN_FILE).write_text("\r\n".join(run) + "\r\n", encoding="utf-8")
    sync = (await last_run(folder)).last_sync
    assert sync is not None
    assert sync.instances[0].custom_formats_updated == 3


async def test_the_end_read_of_a_very_long_run_drops_the_line_it_cuts(tmp_path: Path) -> None:
    # The end read begins inside a message that holds a whole record.
    forged = cli("11:08:59", "ERR", "sonarr_main: forged")
    line = cli("11:08:59", "INF", "sonarr_main: Reason: " + forged)
    head = [cli("11:07:51", "INF", "sonarr_main: Processing Sonarr server sonarr_main")]
    rest = ending_at(requests(1), rc.TAIL_BYTES + line.index(forged) - len(line) - 1)
    run = [*ending_at([*head, *requests(5_000_000)], 6_000_000), line, *rest]
    sync = (await last_run(logs(tmp_path, cli_={LONG_RUN_FILE: run}))).last_sync
    assert sync is not None
    assert (sync.errors, sync.skipped_bytes > 0) == (0, True)


async def test_the_read_before_a_run_found_back_drops_the_line_it_cuts(tmp_path: Path) -> None:
    # The read before the last Processing record begins inside a message that holds one.
    ghost = cli("11:07:40", "INF", "ghost: Processing Sonarr server ghost")
    line = cli("11:07:40", "INF", "Reason: " + ghost)
    processing = cli("11:07:51", "INF", "sonarr_main: Processing Sonarr server sonarr_main")
    head = ending_at([line], line.index(ghost) + rc.TAIL_BYTES + 1)
    run = [*head, processing, *requests(3 * rc.TAIL_BYTES // 2)]
    sync = (await last_run(logs(tmp_path, cli_={LONG_RUN_FILE: run}))).last_sync
    assert sync is not None
    assert [i.name for i in sync.instances] == [fenced("instance.name", "sonarr_main")]
    assert sync.skipped_bytes == 0


async def test_an_unknown_server_sync_hides_the_cli_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The server's last sync could be later than any run: none is reported.
    monkeypatch.setattr(rc, "SCAN_SECONDS", 0.0)
    server = {SERVER_FILE: [*job(), *between_jobs(rc.TAIL_BYTES)]}
    output = await last_run(logs(tmp_path, server=server, cli_={CLI_FILE: v7_run()}))
    assert (output.last_sync, output.last_sync_known, output.files_read) == (None, False, 1)


async def test_a_server_sync_is_not_the_last_when_a_run_log_is_not_known(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #303: the server's sync was found, but a run log, which could hold a later run, was not
    # searched to its start.
    monkeypatch.setattr(rc, "SCAN_SECONDS", 0.0)
    run = {LONG_RUN_FILE: v8_run(requests(3_000_000))}
    folder = logs(tmp_path, server={SERVER_FILE: job()}, cli_=run)
    output = await last_run(folder)
    assert (output.last_sync, output.unknown_reason, output.files_read) == (None, "bound", 2)
    searched = size_of(folder, SERVER_FILE) + rc.TAIL_BYTES
    assert output.searched_bytes == searched
    assert output.text() == unknown_text(searched)


async def test_a_run_found_back_that_cannot_be_read_is_not_known(tmp_path: Path) -> None:
    # #179: a log named for the last second a date can hold, whose records are past it: its
    # Processing record is found back, and no record can be dated.
    run = [cli("00:00:01", "INF", "a: Processing Sonarr server a"), *requests(3_000_000, "a: ")]
    files = {"recyclarr_9999-12-31_23-59-59.debug.log": run, OLDER_CLI_FILE: v7_run()}
    folder = logs(tmp_path, cli_=files)
    output = await last_run(folder)
    assert (output.last_sync, output.last_sync_known, output.files_read) == (None, False, 1)
    searched = cli_size(folder, "recyclarr_9999-12-31_23-59-59.debug.log")
    assert output.text() == unknown_text(searched, "a log could not be read back to its last sync")


TAIL = rc.TAIL_BYTES


@pytest.mark.parametrize(
    ("shrunk_at", "between", "cut", "searched"),
    [
        (1, TAIL + 1000, None, 0),
        (1, TAIL + 1000, 100, 0),
        (2, TAIL + 1000, None, TAIL),
        (3, TAIL + 1000, None, None),
        (3, 2 * TAIL + 1000, None, 2 * TAIL - 1),
    ],
)
async def test_a_log_that_shrinks_while_it_is_read_is_not_known(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    shrunk_at: int,
    between: int,
    cut: int | None,
    searched: int | None,
) -> None:
    # #303: shrunk before its end read (1), as it searches back (2, and 3 with two parts to
    # search), or before the read around the job's end (3): it is not read as searched to its
    # start, nor its sync as found. Cut to the job's end line, or by ``cut`` bytes; what is read
    # of an end read cut short is not counted as searched, as it is not searched.
    newest = [*job(), *between_jobs(between)]
    folder = logs(tmp_path, server={SERVER_FILE: newest, OLDER_SERVER_FILE: job(OTHER, hour="01")})
    real, calls = file_reads.read_at, [0]
    size = size_of(folder, SERVER_FILE)  # (3, one part): the part read back is the whole log
    # Left with the job's end line, so what is left of the read around it still parses.
    job_end = len("\n".join(newest[: newest.index(JOB_LINE) + 1]).encode()) + 1
    left = job_end if cut is None else size - cut

    def shrinking(fd: int, start: int, length: int) -> bytes:
        calls[0] += 1
        if calls[0] == shrunk_at:
            os.truncate(folder / "server" / SERVER_FILE, left)
        return real(fd, start, length)

    monkeypatch.setattr(rc, "read_at", shrinking)
    output = await last_run(folder)
    assert (output.last_sync, output.last_sync_known, output.files_read) == (None, False, 1)
    assert (output.unknown_reason, calls[0]) == ("changed", shrunk_at)
    why = "a log changed while it was read"
    assert output.text() == unknown_text(size if searched is None else searched, why)


async def test_a_log_cut_where_its_end_read_begins_is_not_known(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #303: the job's end line begins the end read, which cuts it, so the log is searched back;
    # the log is cut there as the first part is read. That part lacks only the line feed before
    # the end read, and that is enough to tell the log shrank: no older log's sync is reported.
    records = job()
    ends_at = records.index(JOB_LINE)
    head = ending_at(records[:ends_at], 3 * TAIL)
    newest = ending_at([*head, *records[ends_at:]], 4 * TAIL)
    folder = logs(tmp_path, server={SERVER_FILE: newest, OLDER_SERVER_FILE: job(OTHER, hour="01")})
    assert size_of(folder, SERVER_FILE) - TAIL == 3 * TAIL  # where the end read begins
    real, calls = file_reads.read_at, [0]

    def shrinking(fd: int, start: int, length: int) -> bytes:
        calls[0] += 1
        if calls[0] == 2:
            os.truncate(folder / "server" / SERVER_FILE, 3 * TAIL)
        return real(fd, start, length)

    monkeypatch.setattr(rc, "read_at", shrinking)
    output = await last_run(folder)
    assert (output.last_sync, output.unknown_reason, output.files_read) == (None, "changed", 1)
    assert output.searched_bytes == TAIL


@pytest.mark.parametrize(("offset", "kept"), [(0, True), (-1, False)])
async def test_the_read_before_a_line_found_back_holds_every_record_that_starts_in_it(
    tmp_path: Path, offset: int, kept: bool
) -> None:
    # A record that starts TAIL_BYTES before the job's end line is read; one a byte earlier is cut.
    early = srv("02:59:00", "INF", "early: Processing Sonarr server early")
    content = job()
    into = len("\n".join(content[: content.index(JOB_LINE)]).encode()) + 1
    head = ending_at([srv("02:58:00", "DBG", "x")], 2000 + offset)
    at = 2000 + rc.TAIL_BYTES - into  # where the job begins
    lines = [*ending_at([*head, early], at), *content, *between_jobs(rc.TAIL_BYTES)]
    sync = (await last_run(logs(tmp_path, server={SERVER_FILE: lines}))).last_sync
    assert sync is not None
    assert (sync.started == "2026-12-16T02:59:00") is kept


@pytest.mark.parametrize("apart", [rc.TAIL_BYTES, rc.TAIL_BYTES + 1])
async def test_a_runs_part_read_back_joins_its_end_read_exactly(tmp_path: Path, apart: int) -> None:
    # The part read from the Processing record reaches the end read (apart == TAIL_BYTES), and
    # the record that starts the end read is counted; a byte short, it is not, and is skipped.
    processing = cli("11:07:51", "INF", "sonarr_main: Processing Sonarr server sonarr_main")
    error = cli("11:09:00", "ERR", "sonarr_main: Reason: Sonarr refused")
    at = 5000
    first = ending_at([cli("11:07:50", "DBG", "Recyclarr Version: 8.8.1")], at)
    second = ending_at([*first, processing], at + apart)
    lines = ending_at([*second, error], at + apart + rc.TAIL_BYTES)
    sync = (await last_run(logs(tmp_path, cli_={LONG_RUN_FILE: lines}))).last_sync
    assert sync is not None
    if apart == rc.TAIL_BYTES:
        assert (sync.errors, sync.skipped_bytes) == (1, 0)
    else:
        # The last line of the part (cut by its end) and the end read's first line (the error).
        assert (sync.errors, sync.skipped_bytes) == (0, len(second[-1]) + 1 + len(error) + 1)


async def test_a_record_in_both_a_runs_part_read_back_and_its_end_read_is_counted_once(
    tmp_path: Path,
) -> None:
    # #305 as it most often is: a run's log of 2 to 4 MiB whose last Processing record is in its
    # first 2 MiB. The part read from that record would overlap the end read, so it stops where
    # the end read begins, and the error that starts in both is counted once.
    processing = cli("11:07:51", "INF", "sonarr_main: Processing Sonarr server sonarr_main")
    error = cli("11:09:00", "ERR", "sonarr_main: Reason: Sonarr refused")
    at = 5000
    first = ending_at([cli("11:07:50", "DBG", "Recyclarr Version: 8.8.1")], at)
    second = ending_at([*first, processing], at + 3 * rc.TAIL_BYTES // 4)
    lines = ending_at([*second, error], at + 3 * rc.TAIL_BYTES // 2)
    folder = logs(tmp_path, cli_={LONG_RUN_FILE: lines})
    # The error starts after the end read does, and before the part read from the record ends.
    assert cli_size(folder, LONG_RUN_FILE) - rc.TAIL_BYTES < at + 3 * rc.TAIL_BYTES // 4
    sync = (await last_run(folder)).last_sync
    assert sync is not None
    assert (sync.errors, sync.skipped_bytes) == (1, 0)
    assert [p.level for p in sync.problems] == ["error"]


async def test_an_end_read_inside_one_line_is_skipped_whole(tmp_path: Path) -> None:
    # The end read holds no line feed: the record being written when the log was read is longer
    # than the end read. All of it is cut, so none of it is read, and every byte past the part
    # read from the Processing record is skipped.
    processing = cli("11:07:51", "INF", "sonarr_main: Processing Sonarr server sonarr_main")
    at = 5000
    first = ending_at([cli("11:07:50", "DBG", "Recyclarr Version: 8.8.1")], at)
    part = ending_at([*first, processing], at + rc.TAIL_BYTES)
    middle = [*part, *requests(rc.TAIL_BYTES)]
    lines = [*middle, cli("11:09:00", "ERR", "sonarr_main: Reason: " + "x" * rc.TAIL_BYTES)]
    folder = logs(tmp_path, cli_={LONG_RUN_FILE: lines})
    path = folder / "cli" / LONG_RUN_FILE
    os.truncate(path, path.stat().st_size - 1)  # no line feed after it yet
    sync = (await last_run(folder)).last_sync
    assert sync is not None
    assert (sync.errors, sync.skipped_bytes) == (0, path.stat().st_size - at - rc.TAIL_BYTES)


async def test_a_runs_part_read_back_from_its_first_byte_keeps_its_first_line(
    tmp_path: Path,
) -> None:
    # The Processing record is the log's first line, and the part read from it reaches the end
    # read: that part is not cut, so its first line is read.
    processing = cli("11:07:51", "INF", "sonarr_main: Processing Sonarr server sonarr_main")
    lines = ending_at([processing], 3 * rc.TAIL_BYTES // 2)
    sync = (await last_run(logs(tmp_path, cli_={LONG_RUN_FILE: lines}))).last_sync
    assert sync is not None
    assert [i.name for i in sync.instances] == [fenced("instance.name", "sonarr_main")]
    assert sync.skipped_bytes == 0


def server_near_misses() -> tuple[bytes, bytes]:
    # Every line reads as a job's end up to its last letters.
    near = srv("04:00:00", "WRN", f"Sync job {OTHER} completed with status " + "A" * 21)
    return b"", near.encode()


def server_job_of_many_names() -> tuple[bytes, bytes]:
    # The job at the far end has the crafted records of #275 around it.
    return results_of_the_shortest_name() + b"\n", server_near_misses()[1]


def cli_near_misses() -> tuple[bytes, bytes]:
    # Every line is read whole as a Processing record, and is none: its scope is not its name.
    return b"", cli("10:00:00", "INF", "x: Processing Sonarr server y").encode()


def cli_many_scopes() -> tuple[bytes, bytes]:
    # Every line has a ": " at each place a scope could end, then no Processing.
    return b"", cli("10:00:00", "INF", "a: " * 140).encode()


def cli_run_of_many_names() -> tuple[bytes, bytes]:
    # 2,000 instances at the far end, their scoped records after them.
    name = [f"n{i:05}x" for i in range(2000)]
    runs = [cli("10:00:00", "INF", f"{n}: Processing Sonarr server {n}") for n in name]
    counts = [cli("10:00:01", "INF", f"{n}: Created 1 New Custom Formats") for n in name * 15]
    return "\n".join(runs + counts).encode() + b"\n", cli_many_scopes()[1]


@pytest.mark.timing
@pytest.mark.parametrize(
    ("source", "content"),
    [
        ("server", server_near_misses),
        ("server", server_job_of_many_names),
        ("cli", cli_near_misses),
        ("cli", cli_many_scopes),
        ("cli", cli_run_of_many_names),
    ],
)
def test_a_crafted_log_is_searched_back_to_the_bound_in_time(
    tmp_path: Path, source: rc.Source, content: Callable[[], tuple[bytes, bytes]]
) -> None:
    # #52, #298, #305: a log as long as the bound, of lines crafted to cost the search the most.
    head, line = content()
    log = tmp_path / "x.debug.log"
    log.write_bytes(head + (line + b"\n") * ((rc.SCAN_BYTES - len(head)) // (len(line) + 1)))
    assert rc.SCAN_BYTES - len(line) - 1 < log.stat().st_size <= rc.SCAN_BYTES
    began = dt.datetime(2026, 12, 16, 10, 0, 0)
    started = time.perf_counter()
    sync, searched, unknown = rc._log(log, source, began, rc.SCAN_BYTES, time.monotonic() + 1000)
    assert time.perf_counter() - started < 5.0  # against SCAN_SECONDS and the call's 120 s
    assert (searched, unknown) == (log.stat().st_size, None)
    assert (sync is not None and sync.more_instances) is bool(head)


def test_the_documented_bounds_of_the_search_back() -> None:
    """docs/services.md and the tool's description name these bounds."""
    assert (rc.SCAN_BYTES, rc.SCAN_SECONDS) == (32 * 1024 * 1024, 20.0)
    [tool] = RECYCLARR.tools
    assert "32 MiB" in tool.description

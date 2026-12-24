"""tdarr_missing_video (#118): files that passed their health check but decoded too few frames.

A fake Tdarr serves the healthy table (table5) newest first, a page at a time, each file's report
names and each job's report, so a scan, the progress it keeps, a later scan and the counts of files
it could not judge are checked end to end through the real guarded client.
"""

from __future__ import annotations

import json
import logging
import random
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from kind_harness import DictMemory, call

from mcparr.db import Database
from mcparr.kinds import tdarr as td
from mcparr.kinds.tdarr import TDARR
from mcparr.safety.redact import HeldSecrets, holding
from mcparr.tools.memory import DatabaseMemory
from mcparr.tools.registry import MAX_MEMORY_VALUE, ToolError, ToolMemory

pytestmark = pytest.mark.anyio

TABLES = "/api/v2/client/status-tables"
REPORTS = "/api/v2/list-footprintId-reports"
CRUD = "/api/v2/cruddb"
LIBRARIES = [{"_id": "lib-video-01", "name": "Shows"}]
LEAKY = "user@example.com 192.0.2.77"
NTSC = "24000/1001"


def progress(frames: int, seconds: float) -> str:
    minutes, rest = divmod(seconds, 60)
    hours, minutes = divmod(int(minutes), 60)
    return (
        f"frame= {frames} fps=593 q=-0.0 Lsize=N/A time={hours:02d}:{minutes:02d}:{rest:05.2f} "
        "bitrate=N/A speed=94.3x"
    )


def video(
    rate: str = NTSC, tags: dict[str, object] | None = None, **extra: object
) -> dict[str, Any]:
    return {
        "codec_type": "video",
        "codec_name": "hevc",
        "avg_frame_rate": rate,
        "r_frame_rate": rate,
        "tags": tags or {},
        **extra,
    }


def row(
    footprint: str,
    date: int,
    *,
    streams: list[dict[str, Any]] | None = None,
    file: str | None = None,
) -> dict[str, Any]:
    return {
        "_id": f"/media/shows/Example Show/{footprint}.mkv",
        "file": file if file is not None else f"/media/shows/Example Show/{footprint}.mkv",
        "footprintId": footprint,
        "DB": "lib-video-01",
        "HealthCheck": "Success",
        "lastHealthCheckDate": date,
        "ffProbeData": {
            "streams": streams if streams is not None else [video(), {"codec_type": "audio"}]
        },
        "mediaInfo": {"track": [{"@type": "General"}]},
    }


@dataclass
class Job:
    text: str
    status: str = "Success"
    kind: str = "healthcheck"
    fail: int | None = None
    # A report's whole answer, in place of the text and the status: bytes are sent as they are.
    answer: object = None


@dataclass
class FakeTdarr:
    """Tdarr's healthy table and job reports. ``rows`` are newest first, as the pinned sort asks."""

    rows: list[Any] = field(default_factory=list)
    jobs: dict[str, list[Job]] = field(default_factory=dict)
    table_fails: int | None = None
    bad_listing: dict[str, object] = field(default_factory=dict)
    pages: list[tuple[int, int]] = field(default_factory=list)
    report_reads: list[str] = field(default_factory=list)
    lookups: list[str] = field(default_factory=list)
    # Before the table request of this number (from 0, counted in ``pages``), these rows leave.
    leaving: dict[int, set[str]] = field(default_factory=dict)

    def file(self, footprint: str, date: int, *jobs: Job, **row_fields: Any) -> None:
        self.rows.append(row(footprint, date, **row_fields))
        self.jobs[footprint] = list(jobs)

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == CRUD:
            data = json.loads(request.content)["data"]
            if data.get("mode") != "getById":
                return httpx.Response(200, json=LIBRARIES)
            self.lookups.append(data["docID"])
            found = [r for r in self.rows if isinstance(r, dict) and r["_id"] == data["docID"]]
            # An empty answer for a record Tdarr does not have: assumed, as its documentation
            # does not say (docs/services.md states it).
            return httpx.Response(200, json=found[0]) if found else httpx.Response(200)
        if path == TABLES:
            if self.table_fails is not None:
                return httpx.Response(self.table_fails)
            data = json.loads(request.content)["data"]
            start, size = data["start"], data["pageSize"]
            gone = self.leaving.pop(len(self.pages), set())
            self.rows = [
                r for r in self.rows if not isinstance(r, dict) or r["footprintId"] not in gone
            ]
            self.pages.append((start, size))
            return httpx.Response(
                200, json={"array": self.rows[start : start + size], "totalCount": len(self.rows)}
            )
        if path == REPORTS:
            footprint = json.loads(request.content)["data"]["footprintId"]
            if footprint in self.bad_listing:
                bad = self.bad_listing[footprint]
                if isinstance(bad, int):
                    return httpx.Response(bad)
                return httpx.Response(200, json=bad)
            jobs = self.jobs.get(footprint, [])
            # Oldest first, as a listing may come; the tool sorts them latest first.
            return httpx.Response(
                200,
                json=[
                    f"{footprint}()2(){job.kind}(){footprint}-{n}(){1765000000000 + n * 1000}.txt"
                    for n, job in enumerate(jobs)
                ],
            )
        job_id = path.rsplit("/", 1)[-1]
        footprint, _, n = job_id.rpartition("-")
        job = self.jobs[footprint][int(n)]
        self.report_reads.append(job_id)
        if job.fail is not None:
            return httpx.Response(job.fail)
        if isinstance(job.answer, bytes):
            return httpx.Response(200, content=job.answer)
        if job.answer is not None:
            return httpx.Response(200, json=job.answer)
        return httpx.Response(200, json={"text": job.text, "jobRecord": {"status": job.status}})


async def scan(
    tdarr: FakeTdarr, memory: ToolMemory, **arguments: Any
) -> tuple[td.MissingVideo, list[httpx.Request]]:
    output, context = await call(
        TDARR,
        "tdarr_missing_video",
        {CRUD: tdarr.handle, TABLES: tdarr.handle, REPORTS: tdarr.handle, **_reports(tdarr)},
        arguments,
        memory=memory,
    )
    assert isinstance(output, td.MissingVideo)
    return output, context.sent


def _reports(tdarr: FakeTdarr) -> dict[str, Any]:
    return {
        f"/api/v2/job-reports/{footprint}-{n}": tdarr.handle
        for footprint, jobs in tdarr.jobs.items()
        for n in range(len(jobs))
    }


def ok(frames: int, seconds: float) -> Job:
    return Job(f"Health check start\n{progress(frames, seconds)}\nHealth check done")


TAGGED = [video(tags={"NUMBER_OF_FRAMES": "31300"}), {"codec_type": "audio"}]


def library() -> FakeTdarr:
    tdarr = FakeTdarr()
    base = 1766000000000
    tdarr.file("fp-good", base, ok(31300, 1305.5), streams=TAGGED)
    # Video that stops early: both ratios about 0.26.
    tdarr.file("fp-short", base - 1, ok(8206, 1306.05), streams=TAGGED)
    # A gap in the middle: frames short of the tag, rate above 90%.
    tdarr.file("fp-gap", base - 2, ok(29000, 1306.0), streams=TAGGED)
    # No tag: only the rate is compared.
    tdarr.file("fp-notag", base - 3, ok(8206, 1306.05))
    # A cover art stream first, and the tag only with a language suffix.
    tdarr.file(
        "fp-cover",
        base - 4,
        ok(20000, 1306.0),
        streams=[
            {"codec_type": "video", "codec_name": "mjpeg", "avg_frame_rate": "0/0"},
            video(rate="0/0", r_frame_rate="24/1", tags={"NUMBER_OF_FRAMES-eng": "31300"}),
        ],
    )
    tdarr.file("fp-noreport", base - 5, Job("transcoded", kind="transcode"))
    tdarr.file("fp-failed", base - 6, Job(progress(100, 4.0), status="Error"))
    tdarr.file("fp-noline", base - 7, Job("Health check passed, no progress line"))
    tdarr.file(
        "fp-nothing", base - 8, ok(31300, 1305.5), streams=[video(rate="0/0", r_frame_rate="0/0")]
    )
    tdarr.file("fp-gone", base - 9, Job("", fail=404))
    return tdarr


async def test_finds_both_patterns_and_counts_what_it_cannot_judge() -> None:
    tdarr, memory = library(), DictMemory()
    found, sent = await scan(tdarr, memory)
    assert [s.footprint_id for s in found.suspects] == [
        "fp-short",
        "fp-notag",
        "fp-cover",
        "fp-gap",
    ]
    short = found.suspects[0]
    assert short.frames == 8206
    assert short.decoded_seconds == 1306.05
    assert short.stream_fps == pytest.approx(23.976, abs=1e-3)
    assert short.tagged_frames == 31300
    assert short.frame_ratio == pytest.approx(8206 / 31300, abs=1e-4)
    assert short.rate_ratio == pytest.approx(8206 / 1306.05 / (24000 / 1001), abs=1e-4)
    assert short.library == "<<untrusted:tdarr.library.name>>Shows<</>>"
    assert short.file == "<<untrusted:tdarr.file>>fp-short.mkv<</>>"
    notag = found.suspects[1]
    assert (notag.tagged_frames, notag.frame_ratio) == (None, None)
    cover = found.suspects[2]
    assert (cover.stream_fps, cover.tagged_frames) == (24.0, 31300)
    assert found.judged == 5
    assert found.judged_now == 10
    assert found.not_judged == {
        td.Unjudged.NO_REPORT: 1,
        td.Unjudged.NO_SUCCESS: 1,
        td.Unjudged.NO_PROGRESS: 1,
        td.Unjudged.NO_EXPECTED: 1,
        td.Unjudged.UNREADABLE: 1,
    }
    assert (found.healthy_files, found.scan_complete, found.rows_unreadable) == (10, True, 0)
    assert json.loads(memory.kept["progress"]) == {}
    assert found.stopped_by is None
    # The libraries, one page, a listing per file and a report per health check.
    # The libraries, one page, a listing per file, a report per health check, and a lookup per
    # suspect listed, to see Tdarr still has it.
    assert found.requests_sent == len(sent) == 1 + 1 + 10 + 9 + 4
    assert len(tdarr.lookups) == 4
    assert json.loads(memory.kept["scan"]) == {"through": 1766000000000}


async def test_the_healthy_table_is_read_newest_first_with_the_sort_pinned() -> None:
    tdarr, memory = library(), DictMemory()
    _, sent = await scan(tdarr, memory)
    table = [json.loads(r.content) for r in sent if r.url.path == TABLES]
    assert table == [
        {
            "data": {
                "start": 0,
                "pageSize": td.HEALTHY_PAGE,
                "filters": [],
                "sorts": [{"id": "lastHealthCheckDate", "desc": True}],
                "opts": {"table": "table5"},
            }
        }
    ]


async def test_thresholds_apply_to_what_was_judged_without_reading_it_again() -> None:
    tdarr, memory = library(), DictMemory()
    await scan(tdarr, memory)
    reads = len(tdarr.report_reads)
    strict, _ = await scan(tdarr, memory, frame_percent_below=50, rate_percent_below=50)
    assert [s.footprint_id for s in strict.suspects] == ["fp-short", "fp-notag"]
    assert strict.judged_now == 0
    assert len(tdarr.report_reads) == reads
    few, _ = await scan(tdarr, memory, limit=1)
    assert (few.returned, few.total_suspects, few.truncated) == (1, 4, True)


def many(count: int, newest: int = 1766000000000) -> FakeTdarr:
    tdarr = FakeTdarr()
    for n in range(count):
        tdarr.file(f"fp-{n:03d}", newest - n * 1000, ok(31300, 1305.5), streams=TAGGED)
    return tdarr


def kept_progress(memory: DictMemory) -> dict[str, int]:
    found: dict[str, int] = json.loads(memory.kept["progress"])
    return found


async def test_a_scan_goes_on_where_it_stopped_and_a_later_one_reads_only_newer_checks() -> None:
    tdarr, memory = many(45), DictMemory()
    first, _ = await scan(tdarr, memory, files=20)
    assert (first.judged_now, first.scan_complete) == (20, False)
    assert kept_progress(memory) == {
        "offset": 20,
        "newest": 1766000000000,
        "last": 1765999981000,
        "after": td._mark(tdarr.rows[19]),
    }
    assert "Example Show" not in memory.kept["progress"]
    assert "scan" not in memory.kept
    second, _ = await scan(tdarr, memory, files=20)
    assert (second.judged_now, second.scan_complete) == (20, False)
    third, _ = await scan(tdarr, memory, files=20)
    assert (third.judged_now, third.scan_complete) == (5, True)
    assert kept_progress(memory) == {}
    assert third.judged == 45
    assert len(tdarr.report_reads) == 45
    # Two new checks, and one file checked again, come to the top.
    tdarr.file("fp-new-1", 1767000000002, ok(8206, 1306.05), streams=TAGGED)
    tdarr.file("fp-new-2", 1767000000001, ok(31300, 1305.5), streams=TAGGED)
    again = tdarr.rows.pop(30)
    again["lastHealthCheckDate"] = 1767000000000
    tdarr.rows[:0] = [tdarr.rows.pop(), tdarr.rows.pop(), again]
    tdarr.rows[:2] = reversed(tdarr.rows[:2])
    tdarr.pages.clear()
    later, _ = await scan(tdarr, memory)
    assert later.judged_now == 3
    assert (later.scan_complete, later.judged) == (True, 47)
    assert [s.footprint_id for s in later.suspects] == ["fp-new-1"]
    # It stopped at the first row the last full pass had seen: one page.
    assert tdarr.pages == [(0, td.HEALTHY_PAGE)]
    assert json.loads(memory.kept["scan"]) == {"through": 1767000000002}


async def test_a_file_leaving_the_table_above_where_the_scan_stopped_skips_no_row() -> None:
    tdarr, memory = many(30), DictMemory()
    await scan(tdarr, memory, files=20)
    # A judged file leaves the table: every later row moves up by one.
    tdarr.rows.pop(5)
    second, _ = await scan(tdarr, memory, files=20)
    assert second.scan_complete
    assert second.judged == 30
    assert tdarr.pages[-1] == (20 - td.PAGE_OVERLAP, td.HEALTHY_PAGE)


async def test_pages_overlap_within_a_call() -> None:
    tdarr, memory = many(45), DictMemory()
    found, _ = await scan(tdarr, memory, files=50)
    assert found.judged_now == 45
    assert found.scan_complete
    assert tdarr.pages == [
        (0, td.HEALTHY_PAGE),
        (td.HEALTHY_PAGE - td.PAGE_OVERLAP, td.HEALTHY_PAGE),
        (2 * (td.HEALTHY_PAGE - td.PAGE_OVERLAP), td.HEALTHY_PAGE),
        # A short page: the end of the table.
        (3 * (td.HEALTHY_PAGE - td.PAGE_OVERLAP), td.HEALTHY_PAGE),
    ]


async def test_a_call_reads_at_most_its_pages() -> None:
    tdarr, memory = many(400), DictMemory()
    for footprint in list(tdarr.jobs)[:300]:
        entry_row = next(r for r in tdarr.rows if r["footprintId"] == footprint)
        memory.kept[f"file:{footprint}"] = json.dumps(
            {"date": entry_row["lastHealthCheckDate"], "frames": 1, "reason": None}
        )
    found, _ = await scan(tdarr, memory, files=5)
    assert len(tdarr.pages) == td.MAX_HEALTHY_PAGES
    assert (found.judged_now, found.scan_complete) == (0, False)
    assert kept_progress(memory)["offset"] == (
        td.MAX_HEALTHY_PAGES * (td.HEALTHY_PAGE - td.PAGE_OVERLAP) + td.PAGE_OVERLAP
    )
    # The next call goes on from there.
    tdarr.pages.clear()
    await scan(tdarr, memory, files=5)
    assert tdarr.pages[0] == (100, td.HEALTHY_PAGE)


async def test_a_failing_report_stops_the_call_where_it_is() -> None:
    tdarr, memory = many(5), DictMemory()
    tdarr.jobs["fp-002"][0].fail = 500
    stopped, _ = await scan(tdarr, memory)
    assert stopped.stopped_by is not None
    assert "HTTP 500" in stopped.stopped_by
    assert "192.0.2" not in stopped.stopped_by
    assert (stopped.judged_now, stopped.scan_complete) == (2, False)
    assert kept_progress(memory)["offset"] == 2
    tdarr.jobs["fp-002"][0].fail = None
    resumed, _ = await scan(tdarr, memory)
    assert (resumed.judged_now, resumed.scan_complete, resumed.judged) == (3, True, 5)


async def test_a_failing_table_stops_the_call_and_keeps_its_progress() -> None:
    tdarr, memory = many(5), DictMemory()
    memory.kept["progress"] = json.dumps({"offset": 40, "newest": 1766000000000})
    tdarr.table_fails = 503
    stopped, _ = await scan(tdarr, memory)
    assert stopped.stopped_by is not None
    assert "HTTP 503" in stopped.stopped_by
    assert stopped.scan_complete is False
    assert kept_progress(memory) == {"offset": 40, "newest": 1766000000000}


async def test_only_the_latest_successful_health_check_counts() -> None:
    tdarr, memory = FakeTdarr(), DictMemory()
    # Listed oldest first: a good old check, then a failed and a short newer one.
    tdarr.file(
        "fp-a",
        1766000000000,
        ok(31300, 1305.5),
        ok(8206, 1306.05),
        Job(progress(10, 1.0), status="Error"),
        streams=TAGGED,
    )
    found, _ = await scan(tdarr, memory)
    assert [s.frames for s in found.suspects] == [8206]
    assert found.suspects[0].job_id == "fp-a-1"
    # Only two health-check reports are read for a file.
    tdarr = FakeTdarr()
    tdarr.file(
        "fp-b",
        1766000000000,
        ok(31300, 1305.5),
        Job(progress(10, 1.0), status="Error"),
        Job(progress(10, 1.0), status="Cancelled"),
        streams=TAGGED,
    )
    found, _ = await scan(tdarr, DictMemory())
    assert found.not_judged[td.Unjudged.NO_SUCCESS] == 1
    assert tdarr.report_reads == ["fp-b-2", "fp-b-1"]


async def test_a_file_name_is_kept_and_shown_without_folders() -> None:
    tdarr, memory = FakeTdarr(), DictMemory()
    tdarr.file(
        "fp-leak",
        1766000000000,
        ok(8206, 1306.05),
        file=f"C:\\media\\Films\\{LEAKY} (2001).mkv",
        streams=TAGGED,
    )
    found, _ = await scan(tdarr, memory)
    stored = json.loads(memory.kept["file:fp-leak"])
    assert stored["file"] == f"{LEAKY} (2001).mkv"
    # Its path is kept only to ask Tdarr whether it still has the file, and never returned.
    assert stored["path"] == "/media/shows/Example Show/fp-leak.mkv"
    assert "/media/" not in found.model_dump_json()
    assert "/media/" not in found.text()
    shown = found.suspects[0].file
    assert shown is not None
    assert "user@example.com" not in shown
    assert "192.0.2.77" not in shown
    assert "Films" not in shown


@pytest.mark.parametrize(
    ("tags", "expected"),
    [
        ({"NUMBER_OF_FRAMES": "100", "NUMBER_OF_FRAMES-eng": "200"}, 100),
        # The exact key first, also when a suffixed one sorts before it.
        ({"NUMBER_OF_FRAMES-eng": "200", "number_of_frames": "100"}, 100),
        ({"number_of_frames-eng": "200"}, 200),
        ({"NUMBER_OF_FRAMES": "x", "NUMBER_OF_FRAMES-eng": "300"}, 300),
        ({"NUMBER_OF_FRAMES": "0"}, None),
        ({"NUMBER_OF_FRAMES": 100}, None),
        ({"NUMBER_OF_FRAMES_X": "100"}, None),
        ({"DURATION": "00:21:46"}, None),
    ],
)
def test_the_frame_tag(tags: dict[str, object], expected: int | None) -> None:
    assert td._tagged_frames(video(tags=tags)) == expected


@pytest.mark.parametrize(
    ("avg", "base", "expected"),
    [
        (NTSC, NTSC, 23.976),
        ("0/0", "25/1", 25.0),
        ("x", "30000/1001", 29.97),
        ("0/0", "0/0", None),
        ("5000/1", "0/0", None),
        ("1/2", "0/0", None),
    ],
)
def test_the_stream_rate(avg: str, base: str, expected: float | None) -> None:
    found = td._stream_rate({"avg_frame_rate": avg, "r_frame_rate": base})
    assert found == (pytest.approx(expected, abs=1e-3) if expected is not None else None)


@pytest.mark.parametrize(
    "streams",
    [
        [],
        [{"codec_type": "audio"}],
        [{"codec_type": "video", "codec_name": "png"}],
        [video(disposition={"attached_pic": 1})],
        ["not a stream"],
    ],
)
def test_no_video_stream(streams: list[Any]) -> None:
    assert td._video_stream({"ffProbeData": {"streams": streams}}) is None


async def test_a_row_without_an_id_or_a_date_is_passed_over() -> None:
    tdarr, memory = FakeTdarr(), DictMemory()
    tdarr.file("fp-a", 1766000000000, ok(31300, 1305.5), streams=TAGGED)
    tdarr.rows.append({**row("bad id!", 1765000000000)})
    tdarr.rows.append({**row("fp-nodate", 1765000000000), "lastHealthCheckDate": "yesterday"})
    tdarr.rows.append({**row("fp-bool", 1765000000000), "lastHealthCheckDate": True})
    found, _ = await scan(tdarr, memory)
    assert (found.judged_now, found.judged, found.scan_complete) == (1, 1, True)
    assert found.rows_unreadable == 3


async def test_a_reason_from_a_later_version_still_counts_as_not_judged() -> None:
    tdarr, memory = FakeTdarr(), DictMemory()
    memory.kept["file:fp-x"] = json.dumps({"date": 1, "reason": "something_new"})
    memory.kept["file:bad key!"] = json.dumps({"date": 1})
    memory.kept["file:fp-y"] = json.dumps(["not", "an", "entry"])
    found, _ = await scan(tdarr, memory)
    assert found.not_judged[td.Unjudged.UNREADABLE] == 1
    assert found.judged == 0


def test_the_arguments_are_bounded_and_take_no_position() -> None:
    # Where a scan is comes only from Tdarr's answers, never from an argument (#158 review).
    with pytest.raises(ValueError, match="cursor"):
        td.MissingVideoInput.model_validate({"cursor": "0:9999999999999999"})
    for bad_percent in [0, 101]:
        with pytest.raises(ValueError, match="percent"):
            td.MissingVideoInput.model_validate({"frame_percent_below": bad_percent})


async def test_a_scan_with_nothing_new_reads_one_page() -> None:
    tdarr, memory = many(45), DictMemory()
    await scan(tdarr, memory, files=50)
    tdarr.pages.clear()
    again, sent = await scan(tdarr, memory)
    # The newest row was checked exactly when the last pass ended: seen then.
    assert tdarr.pages == [(0, td.HEALTHY_PAGE)]
    assert (again.judged_now, again.scan_complete, again.requests_sent) == (0, True, 2)
    assert again.stopped_by is None
    assert len(sent) == 2


async def test_each_threshold_applies_to_its_own_ratio_and_is_strict() -> None:
    tdarr, memory = FakeTdarr(), DictMemory()
    # Exactly half the tagged frames, at the stream's own rate.
    tdarr.file("fp-half", 1766000000000, ok(15650, 15650 / (24000 / 1001)), streams=TAGGED)
    # No tag: a rate exactly half the stream's.
    tdarr.file("fp-slow", 1765000000000, ok(15650, 2 * 15650 / (24000 / 1001)))
    at, _ = await scan(tdarr, memory, frame_percent_below=50, rate_percent_below=50)
    assert at.suspects == []
    assert at.judged == 2
    above, _ = await scan(tdarr, memory, frame_percent_below=51, rate_percent_below=1)
    assert [s.footprint_id for s in above.suspects] == ["fp-half"]
    by_rate, _ = await scan(tdarr, memory, frame_percent_below=1, rate_percent_below=51)
    assert [s.footprint_id for s in by_rate.suspects] == ["fp-slow"]


async def test_a_check_dated_exactly_at_the_last_pass_was_seen_in_it() -> None:
    tdarr, memory = many(3), DictMemory()
    memory.kept["scan"] = json.dumps({"through": 1766000000000})
    found, _ = await scan(tdarr, memory)
    assert (found.judged_now, found.scan_complete, found.stopped_by) == (0, True, None)
    assert tdarr.report_reads == []


async def test_an_empty_table_is_a_whole_scan_with_nothing_to_say() -> None:
    tdarr, memory = FakeTdarr(), DictMemory()
    found, _ = await scan(tdarr, memory)
    assert (found.judged_now, found.scan_complete, found.stopped_by) == (0, True, None)


async def test_a_full_memory_stops_the_call_and_still_lists_what_it_holds() -> None:
    tdarr, memory = many(3), DictMemory()
    tdarr.file("fp-short", 1765000000000, ok(8206, 1306.05), streams=TAGGED)
    await scan(tdarr, memory)
    tdarr.rows.insert(0, row("fp-new", 1767000000000, streams=TAGGED))
    tdarr.jobs["fp-new"] = [ok(31300, 1305.5)]
    memory.full = True
    found, _ = await scan(tdarr, memory)
    assert found.stopped_by is not None
    assert "keeps no more" in found.stopped_by
    assert (found.judged_now, found.scan_complete) == (0, False)
    assert [s.footprint_id for s in found.suspects] == ["fp-short"]


async def test_more_files_leaving_than_the_overlap_skips_no_row() -> None:
    tdarr, memory = many(40), DictMemory()
    await scan(tdarr, memory, files=20)
    # Twelve judged files leave the table above where the scan stopped: more than the overlap.
    del tdarr.rows[:12]
    tdarr.pages.clear()
    found, _ = await scan(tdarr, memory, files=50)
    assert found.scan_complete
    assert found.judged_now == 20
    present = {r["footprintId"] for r in tdarr.rows}
    assert present <= {k.removeprefix("file:") for k in memory.kept if k.startswith("file:")}
    # It saw it had gone past the last row it went by, and stepped back.
    assert tdarr.pages[:2] == [(20 - td.PAGE_OVERLAP, td.HEALTHY_PAGE), (0, td.HEALTHY_PAGE)]


async def test_a_file_whose_reports_cannot_be_listed_is_unreadable_and_the_scan_goes_on() -> None:
    tdarr, memory = many(4), DictMemory()
    tdarr.bad_listing["fp-001"] = {"not": "a list"}
    tdarr.bad_listing["fp-002"] = 400
    found, _ = await scan(tdarr, memory)
    assert (found.judged_now, found.scan_complete, found.stopped_by) == (4, True, None)
    assert found.not_judged[td.Unjudged.UNREADABLE] == 2


@pytest.mark.parametrize("status", [401, 403, 407, 429, 500, 503])
@pytest.mark.parametrize("where", ["listing", "report"])
async def test_a_refusal_about_every_file_stops_the_scan(status: int, where: str) -> None:
    # The key, a proxy or the rate refusing, or Tdarr failing, is not about one file: the scan
    # stops before it, so the next call judges that file again.
    assert {401, 403, 407, 429} == td._STOPS
    tdarr, memory = many(4), DictMemory()
    if where == "listing":
        tdarr.bad_listing["fp-001"] = status
    else:
        tdarr.jobs["fp-001"] = [Job("", fail=status)]
    stopped, _ = await scan(tdarr, memory)
    assert stopped.stopped_by is not None
    assert f"HTTP {status}" in stopped.stopped_by
    assert stopped.judged_now == 1
    assert "file:fp-001" not in memory.kept


async def test_a_report_refused_for_the_file_is_unreadable() -> None:
    tdarr, memory = many(2), DictMemory()
    tdarr.jobs["fp-000"][0].fail = 410
    found, _ = await scan(tdarr, memory)
    assert (found.judged_now, found.not_judged[td.Unjudged.UNREADABLE]) == (2, 1)


async def test_kept_progress_out_of_shape_starts_a_new_pass() -> None:
    for kept in ([1], {"offset": -1}, {"offset": True}, {"offset": 10**7}, {"offset": "3"}):
        tdarr, memory = many(3), DictMemory()
        memory.kept["progress"] = json.dumps(kept)
        found, _ = await scan(tdarr, memory)
        assert (found.judged_now, found.scan_complete) == (3, True)
        assert tdarr.pages == [(0, td.HEALTHY_PAGE)]


async def test_an_overrun_steps_back_a_page_at_a_time() -> None:
    tdarr, memory = many(80), DictMemory()
    await scan(tdarr, memory, files=50)
    del tdarr.rows[:30]
    tdarr.pages.clear()
    found, _ = await scan(tdarr, memory, files=50)
    assert tdarr.pages[:3] == [(40, td.HEALTHY_PAGE), (20, td.HEALTHY_PAGE), (0, td.HEALTHY_PAGE)]
    assert (found.judged_now, found.scan_complete) == (30, True)


async def test_rows_already_judged_move_the_scan_on() -> None:
    tdarr, memory = many(60), DictMemory()
    for row_ in tdarr.rows[1:]:
        memory.kept[f"file:{row_['footprintId']}"] = json.dumps(
            {"date": row_["lastHealthCheckDate"], "frames": 1, "reason": None}
        )
    found, _ = await scan(tdarr, memory, files=5)
    assert (found.judged_now, found.scan_complete) == (1, True)
    assert len(tdarr.pages) == 6


async def test_a_row_out_of_shape_does_not_end_the_table() -> None:
    tdarr, memory = many(25), DictMemory()
    tdarr.rows[5] = "not a row"
    found, _ = await scan(tdarr, memory, files=50)
    assert (found.judged_now, found.scan_complete) == (24, True)


async def test_an_overrun_past_the_end_of_the_table_steps_back() -> None:
    tdarr, memory = many(100), DictMemory()
    await scan(tdarr, memory, files=50)
    # Sixty judged files leave: where the scan stopped is now past the end of the table.
    del tdarr.rows[:60]
    found, _ = await scan(tdarr, memory, files=50)
    assert found.scan_complete
    present = {r["footprintId"] for r in tdarr.rows}
    assert present <= {k.removeprefix("file:") for k in memory.kept if k.startswith("file:")}


async def test_an_overrun_among_rows_checked_at_the_same_time_steps_back() -> None:
    tdarr = FakeTdarr()
    for n in range(60):
        tdarr.file(f"fp-{n:03d}", 1766000000000, ok(31300, 1305.5), streams=TAGGED)
    memory = DictMemory()
    await scan(tdarr, memory, files=20)
    del tdarr.rows[:15]
    for _ in range(5):
        if (await scan(tdarr, memory, files=50))[0].scan_complete:
            break
    else:
        pytest.fail("the scan did not complete")
    present = {r["footprintId"] for r in tdarr.rows}
    assert present <= {k.removeprefix("file:") for k in memory.kept if k.startswith("file:")}


async def test_a_table_out_of_order_still_moves_on() -> None:
    # The last row passed is found in each overlap, so the scan does not step back for good.
    tdarr, memory = many(200), DictMemory()
    tdarr.rows = tdarr.rows[1::2] + tdarr.rows[::2][::-1]
    calls = 0
    while not (found := (await scan(tdarr, memory, files=50))[0]).scan_complete:
        calls += 1
        assert calls < 10
    assert found.judged == 200


async def test_a_report_too_large_to_read_is_unreadable() -> None:
    tdarr, memory = many(2), DictMemory()
    tdarr.jobs["fp-000"][0].text = "x" * (17 * 1024 * 1024)
    found, _ = await scan(tdarr, memory)
    assert (found.judged_now, found.not_judged[td.Unjudged.UNREADABLE]) == (2, 1)
    assert found.stopped_by is None


async def test_rows_already_judged_move_the_scan_on_among_rows_checked_at_the_same_time() -> None:
    tdarr = FakeTdarr()
    for n in range(60):
        tdarr.file(f"fp-{n:03d}", 1766000000000, ok(31300, 1305.5), streams=TAGGED)
    memory = DictMemory()
    for row_ in tdarr.rows[1:]:
        memory.kept[f"file:{row_['footprintId']}"] = json.dumps(
            {"date": row_["lastHealthCheckDate"], "frames": 1, "reason": None}
        )
    found, _ = await scan(tdarr, memory, files=5)
    assert (found.judged_now, found.scan_complete) == (1, True)


async def test_a_suspect_tdarr_no_longer_has_is_dropped_with_what_was_kept_of_it() -> None:
    tdarr, memory = FakeTdarr(), DictMemory()
    tdarr.file("fp-a", 1766000000002, ok(8206, 1306.05), streams=TAGGED)
    tdarr.file("fp-b", 1766000000001, ok(9000, 1306.05), streams=TAGGED)
    tdarr.file("fp-c", 1766000000000, ok(10000, 1306.05), streams=TAGGED)
    first, _ = await scan(tdarr, memory, limit=2)
    assert [s.footprint_id for s in first.suspects] == ["fp-a", "fp-b"]
    # fp-a is replaced: its record leaves Tdarr, and a new file takes its place.
    del tdarr.rows[0]
    tdarr.lookups.clear()
    found, _ = await scan(tdarr, memory, limit=2)
    assert [s.footprint_id for s in found.suspects] == ["fp-b", "fp-c"]
    assert (found.total_suspects, found.judged, found.truncated) == (2, 2, False)
    assert "file:fp-a" not in memory.kept
    assert len(tdarr.lookups) == 3


@pytest.mark.parametrize(
    ("answer", "listed"),
    [
        (httpx.Response(200), False),
        (httpx.Response(200, content=b" \n"), False),
        (httpx.Response(200, json=None), False),
        (httpx.Response(200, json={}), False),
        # Another file's record is a wrong answer, not a missing file: the suspect stays.
        (httpx.Response(200, json={"_id": "/media/other.mkv"}), True),
        (httpx.Response(200, json=[]), True),
        (httpx.Response(200, json={"file": "no id"}), True),
        (httpx.Response(200, content=b"not json"), True),
    ],
)
async def test_what_a_lookup_answer_says_about_a_suspect(
    answer: httpx.Response, listed: bool
) -> None:
    tdarr, memory = FakeTdarr(), DictMemory()
    tdarr.file("fp-a", 1766000000000, ok(8206, 1306.05), streams=TAGGED)
    await scan(tdarr, memory)
    handle = tdarr.handle

    def lookup(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["data"].get("mode") == "getById":
            return answer
        return handle(request)

    tdarr.handle = lookup  # type: ignore[method-assign]
    found, _ = await scan(tdarr, memory)
    assert [s.footprint_id for s in found.suspects] == (["fp-a"] if listed else [])
    assert ("file:fp-a" in memory.kept) is listed


async def test_a_failing_lookup_lists_the_rest_unchecked() -> None:
    tdarr, memory = FakeTdarr(), DictMemory()
    tdarr.file("fp-a", 1766000000001, ok(8206, 1306.05), streams=TAGGED)
    tdarr.file("fp-b", 1766000000000, ok(9000, 1306.05), streams=TAGGED)
    await scan(tdarr, memory)
    handle = tdarr.handle

    def lookup(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["data"].get("mode") == "getById":
            return httpx.Response(503)
        return handle(request)

    tdarr.handle = lookup  # type: ignore[method-assign]
    found, sent = await scan(tdarr, memory)
    assert sorted(s.footprint_id for s in found.suspects) == ["fp-a", "fp-b"]
    assert found.stopped_by is not None
    assert "HTTP 503" in found.stopped_by
    assert sum(1 for r in sent if b"getById" in r.content) == 1


async def test_a_path_that_is_not_a_plain_file_path_is_not_kept() -> None:
    tdarr, memory = FakeTdarr(), DictMemory()
    tdarr.file("fp-a", 1766000000000, ok(8206, 1306.05), streams=TAGGED)
    tdarr.rows[0]["_id"] = "/media/../etc/a.mkv"
    found, _ = await scan(tdarr, memory)
    assert json.loads(memory.kept["file:fp-a"])["path"] is None
    # Never looked up, so still listed.
    assert [s.footprint_id for s in found.suspects] == ["fp-a"]
    assert tdarr.lookups == []


# --- tdarr_file (#118 part 5) ---------------------------------------------------------------------


async def file_call(
    tdarr: FakeTdarr, memory: DictMemory, file_path: str
) -> tuple[td.TdarrFile, list[httpx.Request]]:
    output, context = await call(
        TDARR, "tdarr_file", {CRUD: tdarr.handle}, {"file_path": file_path}, memory=memory
    )
    assert isinstance(output, td.TdarrFile)
    return output, context.sent


async def test_one_file_by_its_path() -> None:
    tdarr, memory = FakeTdarr(), DictMemory()
    tdarr.file("fp-short", 1766000000000, ok(8206, 1306.05), streams=TAGGED)
    tdarr.rows[0] |= {
        "HealthCheck": "Success",
        "TranscodeDecisionMaker": "Not required",
        "lastTranscodeDate": 1765000000000,
    }
    path = tdarr.rows[0]["_id"]
    before, sent = await file_call(tdarr, memory, path)
    assert before.found
    assert before.file == "<<untrusted:tdarr.file>>fp-short.mkv<</>>"
    assert before.library == "<<untrusted:tdarr.library.name>>Shows<</>>"
    assert (before.footprint_id, before.health_check, before.transcode) == (
        "fp-short",
        "Success",
        "Not required",
    )
    assert before.health_checked_at == "2025-12-17T19:33:20Z"
    assert (before.video_codec, before.tagged_frames) == ("hevc", 31300)
    assert before.stream_fps == pytest.approx(23.976, abs=1e-3)
    assert before.frames is None
    assert before.check_held_up is None
    assert "frames decoded" not in before.text()
    # Exactly the pinned body, the path as its only free value.
    lookup = [json.loads(r.content) for r in sent if b"getById" in r.content]
    assert lookup == [{"data": {"collection": "FileJSONDB", "mode": "getById", "docID": path}}]
    # Once tdarr_missing_video has judged this check, the numbers come with it.
    await scan(tdarr, memory)
    after, _ = await file_call(tdarr, memory, path)
    assert after.frames == 8206
    assert "8206 frames decoded" in after.text()
    assert after.check_held_up is False
    assert "held up" not in after.text()
    assert after.frame_ratio == pytest.approx(8206 / 31300, abs=1e-4)
    assert after.rate_ratio is not None
    # A newer check than the one judged: its numbers are not this check's.
    tdarr.rows[0]["lastHealthCheckDate"] = 1767000000000
    newer, _ = await file_call(tdarr, memory, path)
    assert (newer.frames, newer.frame_ratio) == (None, None)
    for shown in (before, after):
        assert "/media/" not in shown.model_dump_json()
        assert "/media/" not in shown.text()


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(200),
        httpx.Response(200, json=None),
        httpx.Response(200, json={}),
        httpx.Response(200, content=b" \n"),
    ],
)
async def test_a_path_tdarr_has_no_record_for(answer: httpx.Response) -> None:
    found, _ = await file_call(answering(answer), DictMemory(), "/media/a.mkv")
    assert not found.found
    assert found.file is None
    assert "no file with that path" in found.text()


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(200, json={"_id": "/media/other.mkv", "file": "other.mkv"}),
        httpx.Response(200, json=[{"_id": "/media/a.mkv"}]),
        httpx.Response(200, json={"file": "a.mkv"}),
        httpx.Response(200, text="not json"),
        httpx.Response(200, text="{"),
        httpx.Response(200, text="[" * 100_000),
    ],
)
async def test_an_answer_that_is_not_the_files_record_is_an_error(answer: httpx.Response) -> None:
    # Not "no file with that path": what Tdarr said could not be read as either.
    with pytest.raises(ToolError, match="not that file's record") as raised:
        await file_call(answering(answer), DictMemory(), "/media/a.mkv")
    assert "/media/" not in str(raised.value)


def answering(answer: httpx.Response) -> FakeTdarr:
    """A Tdarr that gives ``answer`` to every file lookup."""
    tdarr = FakeTdarr()
    handle = tdarr.handle

    def lookup(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["data"].get("mode") == "getById":
            return answer
        return handle(request)

    tdarr.handle = lookup  # type: ignore[method-assign]
    return tdarr


@pytest.mark.parametrize(
    "bad",
    [
        "media/a.mkv",
        "/media/../etc/passwd",
        "/media/./a.mkv",
        "C:a.mkv",
        "/a\nb",
        "C:\\Media\\..\\a.mkv",
        "\\\\nas\\share\\..\\a.mkv",
        "C:\\Media\\.\\a.mkv",
        "/a\x7fb",
        "/a\x85b",
        "/a\x9fb",
        "/" + "x" * 200,
        "",
    ],
)
def test_the_path_is_a_plain_full_path(bad: str) -> None:
    with pytest.raises(ValueError, match="file_path"):
        td.FileInput.model_validate({"file_path": bad})


@pytest.mark.parametrize(
    "good",
    [
        "/media/\U0001f468\u200d\U0001f469 Show/a.mkv",
        "/media/a b/c.mkv",
        "C:\\Media\\a.mkv",
        "D:/m/a.mkv",
        "\\\\nas\\share\\a.mkv",
        "/",
    ],
)
def test_rooted_paths_of_each_form_are_taken(good: str) -> None:
    assert td.FileInput.model_validate({"file_path": good}).file_path == good


@pytest.mark.parametrize("missing", ["footprintId", "lastHealthCheckDate", "both"])
@pytest.mark.parametrize("block", [9, 10, 15, 25, 45])
async def test_a_run_of_rows_it_cannot_read_does_not_stop_the_scan(
    missing: str, block: int
) -> None:
    tdarr = many(30 + block + 30)
    for row_ in tdarr.rows[30 : 30 + block]:
        for key in ("footprintId", "lastHealthCheckDate") if missing == "both" else (missing,):
            row_[key] = None
    memory = DictMemory()
    for _ in range(10):
        found, _ = await scan(tdarr, memory, files=50)
        if found.scan_complete:
            break
    else:
        pytest.fail("the scan did not complete")
    assert found.judged == 60


async def test_a_row_it_cannot_read_is_counted_once_a_call() -> None:
    tdarr = many(60)
    tdarr.rows[15]["footprintId"] = None
    found, _ = await scan(tdarr, DictMemory(), files=50)
    assert found.rows_unreadable == 1


async def test_a_page_with_neither_the_last_row_nor_a_later_check_steps_back() -> None:
    tdarr = many(60)
    memory = DictMemory()
    memory.kept["progress"] = json.dumps(
        {"offset": 40, "newest": 1766000000000, "last": 1765999980000, "after": "0" * 32}
    )
    await scan(tdarr, memory, files=50)
    assert tdarr.pages[:2] == [(30, td.HEALTHY_PAGE), (10, td.HEALTHY_PAGE)]


@pytest.mark.parametrize(
    "progress",
    [
        {"offset": 40, "newest": 1766000000000, "after": "0" * 32},
        {"offset": 40, "newest": 1766000000000},
    ],
)
async def test_a_pass_with_no_date_or_no_row_to_go_by_steps_back(progress: dict[str, Any]) -> None:
    # With no date passed, no row of the page can be placed after the pass's rows but the last.
    tdarr, memory = many(60), DictMemory()
    memory.kept["progress"] = json.dumps(progress)
    await scan(tdarr, memory, files=50)
    assert tdarr.pages[:3] == [(30, td.HEALTHY_PAGE), (10, td.HEALTHY_PAGE), (0, td.HEALTHY_PAGE)]


class FillingMemory(DictMemory):
    def __init__(self, room: int) -> None:
        super().__init__()
        self.room = room

    async def write(self, items: Mapping[str, object]) -> None:
        self.full = self.writes >= self.room
        await super().write(items)


async def test_each_file_judged_is_kept_with_the_progress_past_it() -> None:
    # If no later write gets through, the progress kept with the last file judged goes on after it.
    tdarr, memory = many(10), FillingMemory(3)
    found, _ = await scan(tdarr, memory, files=10)
    assert found.judged_now == 3
    assert kept_progress(memory) == {
        "offset": 3,
        "newest": 1766000000000,
        "last": 1765999998000,
        "after": td._mark(tdarr.rows[2]),
    }


@pytest.mark.parametrize("block", [20, 25, 45])
async def test_rows_with_no_id_on_tied_dates_do_not_stop_the_scan(block: int) -> None:
    tdarr = many(30 + block + 30)
    for row_ in tdarr.rows[30 : 30 + block]:
        row_["footprintId"], row_["lastHealthCheckDate"] = None, 1765999000000
    memory = DictMemory()
    for _ in range(4):
        found, _ = await scan(tdarr, memory, files=50)
        if found.scan_complete:
            break
    else:
        pytest.fail("the scan did not complete")
    assert found.judged == 60


async def test_rows_leaving_during_a_call_after_it_stepped_back_are_not_skipped() -> None:
    tdarr, memory = many(100), DictMemory()
    await scan(tdarr, memory, files=50)
    del tdarr.rows[:30]
    tdarr.pages.clear()
    # The call steps back, then, before it reads again the page it stepped back from, 15 more
    # files it has judged leave above it.
    tdarr.leaving = {4: {f"fp-{n:03d}" for n in range(30, 45)}}
    for _ in range(4):
        found, _ = await scan(tdarr, memory, files=50)
        if found.scan_complete:
            break
    assert found.scan_complete
    assert all(f"file:{r['footprintId']}" in memory.kept for r in tdarr.rows)


@pytest.mark.parametrize("seed", range(40))
async def test_a_changing_table_is_still_read_whole(seed: int) -> None:
    # Files leave or are checked again before calls and between the pages of one, on tables
    # full of tied dates and rows with no id: once the table stops changing, the scan ends with
    # every file it can read judged at its current check.
    rng = random.Random(seed)  # noqa: S311 - a repeatable test table, not a secret
    tdarr = FakeTdarr()
    dates = sorted({1766000000000 - rng.randrange(40) * 1000 for _ in range(30)}, reverse=True)
    for n in range(rng.randrange(40, 160)):
        tdarr.file(f"fp-{n:03d}", 0, ok(31300, 1305.5), streams=TAGGED)
    weights = sorted((rng.choice(dates) for _ in tdarr.rows), reverse=True)
    for row_, date in zip(tdarr.rows, weights, strict=True):
        row_["lastHealthCheckDate"] = date
        if rng.random() < 0.15:
            row_["footprintId"] = None
    memory, newest = DictMemory(), dates[0]
    changing, complete = 12, 0
    for call_number in range(200):
        if call_number < changing:
            ids = [r["footprintId"] for r in tdarr.rows if r["footprintId"]]
            for _ in range(rng.randrange(4)):
                if ids:
                    tdarr.leaving[rng.randrange(1, 8)] = set(rng.sample(ids, rng.randrange(1, 12)))
            for _ in range(rng.randrange(3)):
                if tdarr.rows:
                    moved = tdarr.rows.pop(rng.randrange(len(tdarr.rows)))
                    newest += 1000
                    moved["lastHealthCheckDate"] = newest
                    tdarr.rows.insert(0, moved)
        else:
            tdarr.leaving = {}
        tdarr.pages.clear()
        found, _ = await scan(tdarr, memory, files=rng.randrange(5, 51))
        complete = complete + 1 if found.scan_complete and call_number >= changing else 0
        if complete == 2:
            break
    else:
        pytest.fail("the scan did not settle")
    for row_ in tdarr.rows:
        if row_["footprintId"] and row_["lastHealthCheckDate"]:
            kept = json.loads(memory.kept[f"file:{row_['footprintId']}"])
            assert kept["date"] == row_["lastHealthCheckDate"]


async def test_a_path_holding_a_hidden_value_is_not_kept() -> None:
    tdarr, memory = FakeTdarr(), DictMemory()
    tdarr.file("fp-a", 1766000000000, ok(8206, 1306.05), streams=TAGGED)
    tdarr.rows[0]["_id"] = "/media/fake-api-key-0000/a.mkv"
    with holding(HeldSecrets(["fake-api-key-0000"])):
        await scan(tdarr, memory)
    assert json.loads(memory.kept["file:fp-a"])["path"] is None
    assert "fake-api-key-0000" not in json.dumps(memory.kept)


@pytest.mark.parametrize("block", [10, 25])
async def test_a_run_of_items_that_are_not_rows_does_not_stop_the_scan(block: int) -> None:
    tdarr = many(80)
    tdarr.rows[30:30] = [None] * block
    memory = DictMemory()
    first, _ = await scan(tdarr, memory, files=50)
    assert first.rows_unreadable == block
    for _ in range(4):
        found, _ = await scan(tdarr, memory, files=50)
        if found.scan_complete:
            break
    else:
        pytest.fail("the scan did not complete")
    assert found.judged == 80


async def test_a_page_with_a_later_check_is_read_on_from_when_the_last_row_left() -> None:
    tdarr, memory = many(40), DictMemory()
    await scan(tdarr, memory, files=20)
    del tdarr.rows[19]
    tdarr.pages.clear()
    found, _ = await scan(tdarr, memory, files=50)
    assert tdarr.pages[0] == (10, td.HEALTHY_PAGE)
    assert (0, td.HEALTHY_PAGE) not in tdarr.pages
    # The file that left is still counted until a suspect check finds it gone.
    assert (found.scan_complete, found.judged_now, found.stopped_by) == (True, 20, None)


def tied(tdarr: FakeTdarr, first: int, end: int) -> None:
    for row_ in tdarr.rows[first:end]:
        row_["lastHealthCheckDate"] = 1765999000000


async def test_the_last_row_is_found_by_its_key_when_its_other_fields_change() -> None:
    tdarr, memory = many(40), DictMemory()
    tied(tdarr, 5, 30)
    await scan(tdarr, memory, files=20)
    tdarr.rows[19]["file"] = "/media/shows/Example Show/renamed.mkv"
    tdarr.pages.clear()
    await scan(tdarr, memory, files=50)
    assert tdarr.pages[0] == (10, td.HEALTHY_PAGE)
    assert (0, td.HEALTHY_PAGE) not in tdarr.pages


async def test_rows_without_a_key_are_told_apart() -> None:
    tdarr, memory = many(40), DictMemory()
    tied(tdarr, 5, 40)
    for row_ in tdarr.rows:
        del row_["_id"]
    assert len({td._mark(r) for r in tdarr.rows}) == 40
    await scan(tdarr, memory, files=20)
    # The last row passed leaves: no other row without a key stands in for it.
    del tdarr.rows[19]
    tdarr.pages.clear()
    await scan(tdarr, memory, files=50)
    assert tdarr.pages[:2] == [(10, td.HEALTHY_PAGE), (0, td.HEALTHY_PAGE)]


async def test_a_call_that_makes_no_headway_says_so() -> None:
    # Tdarr returning files checked at the same moment in a new order on each read: the scan
    # never takes a page it cannot place, and says why it did not get on.
    tdarr = many(200)
    tied(tdarr, 0, 200)
    order = random.Random(7)  # noqa: S311 - a repeatable test order, not a secret
    handle = tdarr.handle

    def shuffled(request: httpx.Request) -> httpx.Response:
        if request.url.path == TABLES:
            order.shuffle(tdarr.rows)
        return handle(request)

    tdarr.handle = shuffled  # type: ignore[method-assign]
    memory = DictMemory()
    for _ in range(20):
        found, _ = await scan(tdarr, memory, files=50)
        assert found.scan_complete is False
        if found.judged_now == 0:
            break
        assert found.stopped_by is None
    else:
        pytest.fail("the scan kept judging")
    assert found.stopped_by == td.NO_HEADWAY


async def test_a_call_that_moves_on_over_files_already_judged_has_nothing_to_say() -> None:
    tdarr, memory = many(300), DictMemory()
    for row_ in tdarr.rows:
        memory.kept[f"file:{row_['footprintId']}"] = json.dumps(
            {"date": row_["lastHealthCheckDate"], "frames": 1, "reason": None}
        )
    found, _ = await scan(tdarr, memory, files=50)
    assert (found.judged_now, found.scan_complete, found.stopped_by) == (0, False, None)
    assert kept_progress(memory)["offset"] > 0


@pytest.mark.parametrize("answer", [[1, 2], "a report", b"not json at all", b"{"])
async def test_a_report_not_in_the_shape_expected_is_unreadable_and_the_scan_goes_on(
    answer: object,
) -> None:
    tdarr, memory = many(4), DictMemory()
    tdarr.jobs["fp-001"] = [Job("", answer=answer)]
    found, _ = await scan(tdarr, memory)
    assert (found.judged_now, found.scan_complete, found.stopped_by) == (4, True, None)
    assert found.not_judged[td.Unjudged.UNREADABLE] == 1
    assert json.loads(memory.kept["file:fp-001"])["reason"] == "report_unreadable"


async def test_a_held_value_in_a_file_path_is_kept_and_shown_nowhere() -> None:
    # A held value can hold a slash: it is removed before the folders are, so no part is left.
    held = "fake-pw1/part2-0000"
    tdarr, memory = FakeTdarr(), DictMemory()
    tdarr.file(
        "fp-held",
        1766000000000,
        ok(8206, 1306.05),
        file=f"/media/shows/{held} S01E01.mkv",
        streams=TAGGED,
    )
    with holding(HeldSecrets([held])):
        found, _ = await scan(tdarr, memory)
    stored = json.loads(memory.kept["file:fp-held"])["file"]
    shown = found.suspects[0].file
    assert stored is not None
    assert shown is not None
    for part in ("fake-pw1", "part2-0000", "part2"):
        assert part not in stored
        assert part not in shown
    assert "S01E01.mkv" in shown


async def test_a_file_field_that_is_not_text_keeps_no_name() -> None:
    tdarr, memory = FakeTdarr(), DictMemory()
    tdarr.file("fp-odd", 1766000000000, ok(8206, 1306.05), streams=TAGGED)
    tdarr.rows[0]["file"] = 12345
    found, _ = await scan(tdarr, memory)
    assert json.loads(memory.kept["file:fp-odd"])["file"] is None
    assert [(s.footprint_id, s.file) for s in found.suspects] == [("fp-odd", None)]


async def test_a_kept_entry_whose_frames_are_not_a_count_is_never_a_suspect() -> None:
    tdarr, memory = many(1), DictMemory()
    await scan(tdarr, memory)
    entry = json.loads(memory.kept["file:fp-000"])
    memory.kept["file:fp-000"] = json.dumps({**entry, "frames": "8206"})
    found, _ = await scan(tdarr, memory, frame_percent_below=100, rate_percent_below=100)
    assert found.suspects == []


@pytest.mark.parametrize("status", [404, 503])
async def test_a_failing_lookup_puts_no_path_in_the_result_or_the_log(
    status: int, caplog: pytest.LogCaptureFixture
) -> None:
    # A kept path is sent only as data.docID; no error, result or log line carries it.
    tdarr, memory = FakeTdarr(), DictMemory()
    tdarr.file("fp-a", 1766000000001, ok(8206, 1306.05), streams=TAGGED)
    await scan(tdarr, memory)
    handle = tdarr.handle

    def lookup(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["data"].get("mode") == "getById":
            return httpx.Response(status, text=request.content.decode())
        return handle(request)

    tdarr.handle = lookup  # type: ignore[method-assign]
    caplog.set_level(logging.DEBUG)
    found, _ = await scan(tdarr, memory)
    shown = found.model_dump_json() + found.text() + caplog.text
    assert "Example Show" not in shown
    assert "/media/" not in shown


class LastWriteFails(DictMemory):
    """Takes every write but the one that ends a call (the one that keeps no file)."""

    async def write(self, items: Mapping[str, object]) -> None:
        self.full = not any(key.startswith("file:") for key in items)
        await super().write(items)


async def test_a_call_whose_last_write_fails_says_so() -> None:
    tdarr, memory = many(3), LastWriteFails()
    found, _ = await scan(tdarr, memory)
    assert found.judged_now == 3
    assert found.stopped_by is not None
    assert "keeps no more" in found.stopped_by
    assert "scan" not in memory.kept


async def test_a_long_file_name_is_kept_cut() -> None:
    tdarr, memory = FakeTdarr(), DictMemory()
    name = "n" * 3000 + ".mkv"
    tdarr.file("fp-long", 1766000000000, ok(8206, 1306.05), file=f"/media/{name}", streams=TAGGED)
    found, _ = await scan(tdarr, memory)
    assert found.stopped_by is None
    assert json.loads(memory.kept["file:fp-long"])["file"] == name[: td.MAX_STORED_NAME]


@pytest.mark.parametrize("date", [2**53, 0, -5, 1.5e12, True])
async def test_a_check_date_out_of_range_is_no_date(date: object) -> None:
    tdarr, memory = many(2), DictMemory()
    tdarr.rows[1]["lastHealthCheckDate"] = date
    found, _ = await scan(tdarr, memory)
    assert (found.judged_now, found.rows_unreadable) == (1, 1)


async def test_the_end_of_a_pass_never_moves_its_mark_back() -> None:
    # Rows newer than any left: the pass ends at once, and the kept end of the last pass stays.
    tdarr, memory = many(3), DictMemory()
    memory.kept["scan"] = json.dumps({"through": 1766000005000})
    found, _ = await scan(tdarr, memory)
    assert found.scan_complete
    assert json.loads(memory.kept["scan"]) == {"through": 1766000005000}


def test_the_arguments_have_the_bounds_and_defaults_they_state() -> None:
    found = td.MissingVideoInput.model_validate({})
    assert (found.files, found.frame_percent_below, found.rate_percent_below, found.limit) == (
        20,
        98,
        90,
        25,
    )
    for name, low, high in [
        ("files", 1, 50),
        ("frame_percent_below", 1, 100),
        ("rate_percent_below", 1, 100),
        ("limit", 1, 100),
    ]:
        td.MissingVideoInput.model_validate({name: low})
        td.MissingVideoInput.model_validate({name: high})
        for bad in (low - 1, high + 1):
            with pytest.raises(ValueError, match=name):
                td.MissingVideoInput.model_validate({name: bad})
    assert td.MAX_STORED_NAME == 255


@pytest.mark.parametrize(
    ("rate", "kept"),
    [("1/1", 1.0), ("1000/1", 1000.0), ("24000/1001", 23.976), ("0/1", None), ("1001/1", None)],
)
async def test_a_stream_rate_is_kept_only_from_1_to_1000(rate: str, kept: float | None) -> None:
    tdarr, memory = FakeTdarr(), DictMemory()
    tdarr.file("fp-a", 1766000000000, ok(31300, 1305.5), streams=[video(rate)])
    await scan(tdarr, memory)
    assert json.loads(memory.kept["file:fp-a"])["rate"] == kept


@pytest.mark.parametrize(("tag", "kept"), [("1", 1), ("0", None), ("-3", None), ("x", None)])
async def test_a_frame_tag_is_kept_only_as_a_positive_count(tag: str, kept: int | None) -> None:
    tdarr, memory = FakeTdarr(), DictMemory()
    streams = [video(tags={"NUMBER_OF_FRAMES": tag})]
    tdarr.file("fp-a", 1766000000000, ok(31300, 1305.5), streams=streams)
    await scan(tdarr, memory)
    assert json.loads(memory.kept["file:fp-a"])["tagged"] == kept


async def test_the_earliest_possible_check_date_is_a_date() -> None:
    tdarr, memory = many(1), DictMemory()
    tdarr.rows[0]["lastHealthCheckDate"] = 1
    found, _ = await scan(tdarr, memory)
    assert (found.judged_now, found.rows_unreadable) == (1, 0)


@pytest.mark.parametrize(
    "change",
    [
        {"tagged": 0, "rate": 0, "seconds": 0},
        {"tagged": 0, "rate": "fast", "seconds": 1305.5},
        {"tagged": None, "rate": 23.976, "seconds": 0},
        {"tagged": None, "rate": 0, "seconds": 1305.5},
    ],
)
async def test_a_kept_entry_with_nothing_to_divide_by_is_never_a_suspect(
    change: dict[str, object],
) -> None:
    tdarr, memory = many(1), DictMemory()
    await scan(tdarr, memory)
    entry = json.loads(memory.kept["file:fp-000"])
    memory.kept["file:fp-000"] = json.dumps({**entry, "frames": 1, **change})
    found, _ = await scan(tdarr, memory, frame_percent_below=100, rate_percent_below=100)
    assert found.suspects == []


async def test_a_threshold_is_a_percentage_of_a_hundred() -> None:
    # 49.7% of the tag: a suspect below 50%, not below 49%.
    tdarr, memory = FakeTdarr(), DictMemory()
    tdarr.file("fp-a", 1766000000000, ok(15556, 1305.5), streams=TAGGED)
    below, _ = await scan(tdarr, memory, frame_percent_below=50, rate_percent_below=1)
    assert [s.footprint_id for s in below.suspects] == ["fp-a"]
    above, _ = await scan(tdarr, memory, frame_percent_below=49, rate_percent_below=1)
    assert above.suspects == []


async def test_as_many_suspects_as_the_limit_is_not_truncated() -> None:
    tdarr, memory = library(), DictMemory()
    found, _ = await scan(tdarr, memory)
    count = found.total_suspects
    exact, _ = await scan(tdarr, memory, limit=count)
    assert (exact.returned, exact.truncated) == (count, False)
    fewer, _ = await scan(tdarr, memory, limit=count - 1)
    assert (fewer.returned, fewer.truncated) == (count - 1, True)


async def test_the_short_text_gives_each_ratio_it_has() -> None:
    tdarr, memory = FakeTdarr(), DictMemory()
    tdarr.file("fp-both", 1766000000000, ok(8206, 1306.05), streams=TAGGED)
    tdarr.file("fp-rate", 1765000000000, ok(8206, 1306.05), streams=[video()])
    found, _ = await scan(tdarr, memory)
    *lines, hint = found.text().splitlines()[1:]
    assert len(lines) == 2
    assert hint == (
        "Each is a health check that decoded too few frames, not proof of damage: play "
        "the file to confirm."
    )
    both, rate_only = sorted(lines, key=lambda line: "of the tag" not in line)
    assert "of the tag" in both
    assert "of the rate" in both
    assert "of the tag" not in rate_only
    assert "of the rate" in rate_only


@pytest.mark.parametrize(
    ("rate", "frames", "seconds"),
    [("1/1", 1, 4.0), ("24/1", 1, 0.5)],
)
async def test_a_rate_of_one_or_a_check_under_a_second_is_judged(
    rate: str, frames: int, seconds: float
) -> None:
    tdarr, memory = FakeTdarr(), DictMemory()
    tdarr.file("fp-a", 1766000000000, ok(frames, seconds), streams=[video(rate)])
    found, _ = await scan(tdarr, memory, frame_percent_below=1, rate_percent_below=50)
    assert [s.footprint_id for s in found.suspects] == ["fp-a"]
    assert found.suspects[0].rate_ratio is not None


async def test_a_check_is_judged_where_a_held_value_is_a_word_of_its_status() -> None:
    tdarr, memory = FakeTdarr(), DictMemory()
    tdarr.file("fp-a", 1766000000000, ok(24, 4.0), streams=[video("24/1")])
    with holding(HeldSecrets(["success"])):
        found, _ = await scan(tdarr, memory)
    assert found.judged == 1
    assert found.not_judged[td.Unjudged.NO_SUCCESS] == 0


async def test_the_rate_threshold_is_a_percentage_of_a_hundred() -> None:
    # 49.7% of the stream's rate: a suspect below 50%, not below 49%.
    tdarr, memory = FakeTdarr(), DictMemory()
    tdarr.file("fp-a", 1766000000000, ok(15556, 1305.5), streams=[video()])
    seconds = 15556 / (0.497 * 24000 / 1001)
    tdarr.jobs["fp-a"] = [ok(15556, round(seconds, 2))]
    below, _ = await scan(tdarr, memory, frame_percent_below=1, rate_percent_below=50)
    assert [s.footprint_id for s in below.suspects] == ["fp-a"]
    above, _ = await scan(tdarr, memory, frame_percent_below=1, rate_percent_below=49)
    assert above.suspects == []


async def test_a_row_without_a_key_is_found_again_when_its_fields_come_back_in_another_order() -> (
    None
):
    tdarr, memory = many(40), DictMemory()
    tied(tdarr, 5, 40)
    for row_ in tdarr.rows:
        del row_["_id"]
    await scan(tdarr, memory, files=20)
    tdarr.rows = [dict(reversed(list(r.items()))) for r in tdarr.rows]
    tdarr.pages.clear()
    await scan(tdarr, memory, files=50)
    assert tdarr.pages[0] == (10, td.HEALTHY_PAGE)
    assert (0, td.HEALTHY_PAGE) not in tdarr.pages


async def test_kept_frames_that_are_not_a_count_are_not_shown() -> None:
    tdarr, memory = FakeTdarr(), DictMemory()
    tdarr.file("fp-a", 1766000000000, ok(8206, 1306.05), streams=TAGGED)
    await scan(tdarr, memory)
    entry = json.loads(memory.kept["file:fp-a"])
    memory.kept["file:fp-a"] = json.dumps({**entry, "frames": True})
    found, _ = await file_call(tdarr, memory, tdarr.rows[0]["_id"])
    assert found.frames is None


@pytest.mark.parametrize(("length", "kept"), [(td.MAX_PATH, True), (td.MAX_PATH + 1, False)])
async def test_a_path_is_kept_only_up_to_its_limit(length: int, kept: bool) -> None:
    assert td.MAX_PATH == 1024
    tdarr, memory = FakeTdarr(), DictMemory()
    tdarr.file("fp-a", 1766000000000, ok(8206, 1306.05), streams=TAGGED)
    path = "/media/" + "p" * (length - len("/media/.mkv")) + ".mkv"
    tdarr.rows[0]["_id"] = path
    await scan(tdarr, memory)
    assert (json.loads(memory.kept["file:fp-a"])["path"] == path) is kept


async def test_lookups_that_find_a_file_gone_stop_at_their_cap() -> None:
    # Each suspect listed costs a lookup; those that find the file gone are capped, so a library
    # that lost most of its files lists the rest unchecked rather than asking about every one.
    tdarr, memory = FakeTdarr(), DictMemory()
    count = td.MAX_SUSPECTS + 2
    for n in range(count):
        tdarr.file(f"fp-{n:03d}", 1766000000000 - n * 1000, ok(8206, 1306.05), streams=TAGGED)
    for _ in range(4):
        found, _ = await scan(tdarr, memory, files=50)
    assert found.judged == count
    tdarr.rows.clear()
    tdarr.lookups.clear()
    found, _ = await scan(tdarr, memory, limit=1)
    assert len(tdarr.lookups) == td.MAX_SUSPECTS
    assert found.returned == 1
    assert found.total_suspects == count - td.MAX_SUSPECTS


class ForgetFails(DictMemory):
    async def forget(self, keys: Collection[str]) -> None:
        raise ToolError("MCParr's database could not be written: OperationalError")


async def test_a_gone_file_that_cannot_be_forgotten_says_so() -> None:
    tdarr, memory = FakeTdarr(), ForgetFails()
    tdarr.file("fp-a", 1766000000001, ok(8206, 1306.05), streams=TAGGED)
    tdarr.file("fp-b", 1766000000000, ok(8206, 1306.05), streams=TAGGED)
    await scan(tdarr, memory)
    del tdarr.rows[0]
    found, _ = await scan(tdarr, memory)
    assert [s.footprint_id for s in found.suspects] == ["fp-b"]
    assert found.stopped_by is not None
    assert "could not be written" in found.stopped_by


@pytest.mark.parametrize(("extra", "shown"), [(0, True), (1, False)])
async def test_a_status_or_codec_is_shown_only_up_to_its_length(extra: int, shown: bool) -> None:
    tdarr, memory = FakeTdarr(), DictMemory()
    codec = "h" * (40 + extra)
    tdarr.file("fp-a", 1766000000000, ok(8206, 1306.05), streams=[video() | {"codec_name": codec}])
    tdarr.rows[0] |= {
        "HealthCheck": "S" * (60 + extra),
        "TranscodeDecisionMaker": "N" * (60 + extra),
    }
    found, _ = await file_call(tdarr, memory, tdarr.rows[0]["_id"])
    assert (found.health_check is not None, found.transcode is not None) == (shown, shown)
    assert (found.video_codec is not None) is shown


async def test_a_long_path_of_escaped_characters_is_not_kept_and_the_scan_goes_on(
    tmp_path: Path,
) -> None:
    # Through MCParr's own memory, which refuses a value over its size: a name and path of
    # characters JSON writes as \uXXXX\uXXXX (12 bytes each) would not fit beside each other.
    memory = DatabaseMemory(Database(tmp_path / "mcparr.db"), "tdarr", "main")
    tdarr = FakeTdarr()
    wide = "\U0001f600"
    name = wide * 251 + ".mkv"
    tdarr.file("fp-a", 1766000000001, ok(8206, 1306.05), streams=TAGGED)
    tdarr.rows[0] |= {"_id": "/" + (wide * 99 + "/") * 7 + name, "file": name}
    assert len(tdarr.rows[0]["_id"]) <= td.MAX_PATH
    tdarr.file("fp-b", 1766000000000, ok(8206, 1306.05), streams=TAGGED)
    found, _ = await scan(tdarr, memory)
    assert (found.judged, found.scan_complete, found.stopped_by) == (2, True, None)
    kept = await memory.read("file:")
    assert kept["file:fp-a"]["path"] is None  # type: ignore[index]
    assert kept["file:fp-a"]["file"] == name  # type: ignore[index]
    assert kept["file:fp-b"]["path"] == tdarr.rows[1]["_id"]  # type: ignore[index]
    # Unchecked, as its path was not kept: still listed.
    assert sorted(s.footprint_id for s in found.suspects) == ["fp-a", "fp-b"]


async def test_no_lookup_is_sent_once_tdarr_failed_during_the_scan() -> None:
    tdarr, memory = FakeTdarr(), DictMemory()
    tdarr.file("fp-a", 1766000000000, ok(8206, 1306.05), streams=TAGGED)
    await scan(tdarr, memory)
    tdarr.lookups.clear()
    tdarr.table_fails = 429
    found, _ = await scan(tdarr, memory)
    assert tdarr.lookups == []
    assert [s.footprint_id for s in found.suspects] == ["fp-a"]
    assert found.stopped_by is not None


async def test_a_check_it_could_not_judge_gives_no_frames() -> None:
    # Nothing to compare (no frame tag, no rate): its frames were read but the check not judged.
    tdarr, memory = FakeTdarr(), DictMemory()
    tdarr.file("fp-a", 1766000000000, ok(8206, 1306.05), streams=[video(rate="0/0")])
    await scan(tdarr, memory)
    entry = json.loads(memory.kept["file:fp-a"])
    assert (entry["reason"], entry["frames"]) == ("nothing_to_compare", 8206)
    found, _ = await file_call(tdarr, memory, tdarr.rows[0]["_id"])
    assert (found.frames, found.frame_ratio, found.rate_ratio) == (None, None, None)


@pytest.mark.parametrize(("extra", "kept"), [(0, True), (1, False)])
async def test_a_path_is_kept_while_its_entry_fits(tmp_path: Path, extra: int, kept: bool) -> None:
    def judged(path: str) -> FakeTdarr:
        tdarr = FakeTdarr()
        tdarr.file("fp-a", 1766000000000, ok(8206, 1306.05), streams=TAGGED)
        tdarr.rows[0]["_id"] = path
        return tdarr

    first = DatabaseMemory(Database(tmp_path / "first.db"), "tdarr", "main")
    await scan(judged("/a.mkv"), first)
    entry = (await first.read("file:fp-a"))["file:fp-a"]
    assert isinstance(entry, dict)

    def size(path: str) -> int:
        return len(json.dumps({**entry, "path": path}, separators=(",", ":")).encode())

    # A path whose entry is exactly as large as MCParr keeps, then one byte larger.
    folder = "/media/" + "\u00e9" * 600 + "/"
    pad = MAX_MEMORY_VALUE - size(folder + ".mkv")
    path = folder + "a" * (pad + extra) + ".mkv"
    assert pad >= 0
    assert len(path) <= td.MAX_PATH
    assert size(path) == MAX_MEMORY_VALUE + extra
    memory = DatabaseMemory(Database(tmp_path / f"{extra}.db"), "tdarr", "main")
    found, _ = await scan(judged(path), memory)
    assert found.stopped_by is None
    stored = (await memory.read("file:fp-a"))["file:fp-a"]
    assert isinstance(stored, dict)
    assert stored["path"] == (path if kept else None)


async def test_an_earlier_failure_is_the_one_reported_over_a_lookups() -> None:
    tdarr, memory = FakeTdarr(), LastWriteFails()
    tdarr.file("fp-a", 1766000000000, ok(8206, 1306.05), streams=TAGGED)
    handle = tdarr.handle

    def lookup(request: httpx.Request) -> httpx.Response:
        if request.url.path == CRUD and b"getById" in request.content:
            return httpx.Response(503)
        return handle(request)

    tdarr.handle = lookup  # type: ignore[method-assign]
    found, _ = await scan(tdarr, memory)
    assert found.stopped_by is not None
    assert "keeps no more" in found.stopped_by


@pytest.mark.parametrize("failing", ["listing", "report"])
async def test_no_lookup_is_sent_once_judging_a_file_failed(failing: str) -> None:
    tdarr, memory = FakeTdarr(), DictMemory()
    tdarr.file("fp-a", 1766000000000, ok(8206, 1306.05), streams=TAGGED)
    await scan(tdarr, memory)
    tdarr.lookups.clear()
    tdarr.rows.insert(0, row("fp-new", 1767000000000, streams=TAGGED))
    if failing == "listing":
        tdarr.bad_listing["fp-new"] = 503
        tdarr.jobs["fp-new"] = []
    else:
        tdarr.jobs["fp-new"] = [Job(ok(8206, 1306.05).text, fail=503)]
    found, _ = await scan(tdarr, memory)
    assert tdarr.lookups == []
    assert [s.footprint_id for s in found.suspects] == ["fp-a"]
    assert found.stopped_by is not None


@pytest.mark.parametrize("bad", ["\\\\nas\\share\\..\\a.mkv", "C:\\Media\\.\\a.mkv"])
async def test_a_backslash_path_with_a_dot_part_is_not_kept(bad: str) -> None:
    tdarr, memory = FakeTdarr(), DictMemory()
    tdarr.file("fp-a", 1766000000000, ok(8206, 1306.05), streams=TAGGED)
    tdarr.rows[0]["_id"] = bad
    await scan(tdarr, memory)
    assert json.loads(memory.kept["file:fp-a"])["path"] is None


async def test_the_short_text_has_no_playback_hint_without_suspects() -> None:
    # #188: the hint says what a suspect means, so it comes only with suspects.
    tdarr, memory = FakeTdarr(), DictMemory()
    tdarr.file("fp-fine", 1766000000000, ok(31330, 1306.05), streams=TAGGED)
    found, _ = await scan(tdarr, memory)
    assert found.total_suspects == 0
    assert "play the file" not in found.text()


HELD_UP = "[mp4 @ 0x0] Too many packets buffered for output stream 0:1."


def held_up(frames: int, seconds: float) -> Job:
    return Job(f"Health check start\n{HELD_UP}\n{HELD_UP}\n{progress(frames, seconds)}\ndone")


async def test_a_suspect_whose_check_was_held_up_says_so() -> None:
    # #174: frame= counts the video packets muxed and time= the furthest stream, so a check whose
    # output was held up can show one frame over the whole running time. It stays a suspect.
    tdarr, base = FakeTdarr(), 1766000000000
    tdarr.file("fp-held", base, held_up(1, 1306.05), streams=TAGGED)
    tdarr.file("fp-short", base - 1, ok(8206, 1306.05), streams=TAGGED)
    found, _ = await scan(tdarr, DictMemory())
    by_id = {s.footprint_id: s for s in found.suspects}
    assert by_id["fp-held"].frames == 1
    assert by_id["fp-held"].check_held_up is True
    assert by_id["fp-short"].check_held_up is False
    lines = found.text().splitlines()
    assert sum("check held up (too many packets buffered)" in line for line in lines) == 1
    assert any("fp-held" in line and "check held up" in line for line in lines)


async def test_a_kept_entry_from_before_the_flag_says_nothing_about_it() -> None:
    tdarr, memory = FakeTdarr(), DictMemory()
    tdarr.file("fp-short", 1766000000000, ok(8206, 1306.05), streams=TAGGED)
    await scan(tdarr, memory)
    [key] = [k for k in memory.kept if k.startswith("file:")]
    entry = json.loads(memory.kept[key])
    assert entry["held_up"] is False
    for stored in (None, 1, "true"):
        if stored is None:
            del entry["held_up"]
        else:
            entry["held_up"] = stored
        memory.kept[key] = json.dumps(entry)
        found, _ = await scan(tdarr, memory)
        assert [s.check_held_up for s in found.suspects] == [None]
        assert "check held up" not in found.text()


async def test_tdarr_file_says_when_the_judged_check_was_held_up() -> None:
    tdarr, memory = FakeTdarr(), DictMemory()
    tdarr.file("fp-held", 1766000000000, held_up(1, 1306.05), streams=TAGGED)
    await scan(tdarr, memory)
    shown, _ = await file_call(tdarr, memory, tdarr.rows[0]["_id"])
    assert (shown.frames, shown.check_held_up) == (1, True)
    assert "1 frames decoded, check held up (too many packets buffered)" in shown.text()


@pytest.mark.parametrize(
    ("lines", "expected"),
    [
        ([HELD_UP, progress(1, 60.0)], True),
        ([progress(1, 60.0), HELD_UP], True),
        ([progress(1, 60.0)], False),
        (["Too many packets", progress(1, 60.0)], False),
    ],
)
def test_the_held_up_warning_is_found_anywhere_in_the_report(
    lines: list[str], expected: bool
) -> None:
    decoded = td._report_decoded({"text": "\n".join(lines)})
    assert decoded is not None
    assert decoded.held_up is expected

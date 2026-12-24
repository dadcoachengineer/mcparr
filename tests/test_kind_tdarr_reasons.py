"""Why a Tdarr job failed (#442): the reason Tdarr keeps in a failed file's row, and else the line
of its report that names the reason, in the reports Tdarr 3.11 wrote for two failures (made-up
files)."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
from kind_harness import call
from test_kind_tdarr import (
    REPORTS,
    TABLES,
    failed_answers,
    fenced,
    report,
    report_path,
    row,
    tables_answer,
)

from mcparr.kinds import tdarr as td
from mcparr.kinds.common import MESSAGE_LENGTH
from mcparr.kinds.tdarr import TDARR
from mcparr.safety.redact import REDACTED, HeldSecrets, holding

pytestmark = pytest.mark.anyio

ROOT = Path(__file__).resolve().parent.parent
KEY = "fake-api-key-0000"
_BY = "2026-12-24T10:00:00.000Z job-new:Node[Node1]:Worker[worker-1]:"
# Tdarr 3.11's report of a transcode with an encoder ffmpeg does not have (a made-up file).
UNKNOWN_ENCODER = "\n".join(
    [
        "Input #0, matroska,webm, from '/media/x/Example Movie (2026).mkv':",
        "  Duration: 00:00:10.00, start: 0.000000, bitrate: 1000 kb/s",
        "[vost#0:0 @ 0x55d0c4a8e000] Unknown encoder 'no_such_encoder'",
        f"{_BY}[-error-]",
        f"{_BY}[Step W07] [C1] Worker [-error-]",
        f'{_BY}Error encountered when processing "/media/x/Example Movie (2026).mkv"',
        f"{_BY}Checking new cache file",
        f"{_BY}Tdarr ALERT: NO OUTPUT FILE PRODUCED:",
        '"/temp/tdarr-workDir-x/Example Movie (2026)-TdarrCacheFile-x.mkv"',
        f'{_BY}pluginCycleLogJSONString:{{"cycles":[{{"outcome":"error","reason":"x"}}]}}',
        f"{_BY}Updating transcode stats",
        f"{_BY}[Step W09] [-error-] Job end",
        f"{_BY}Transcoding error encountered. Check sections above.",
        f"{_BY}[Step W10] Worker processing end",
        f"{_BY}Successfully updated server with verdict: transcodeError",
    ]
)
# Tdarr 3.11's report of a thorough health check of a damaged file (a made-up file).
DAMAGED = "\n".join(
    [
        f"{_BY}FFmpeg [-error-] detected when processing file",
        "error while decoding MB 17 16, bytestream 2688",
        f"{_BY}Subworker:a.Thread closed, code: 0",
        f"{_BY}CLI code: 0",
        f"{_BY}Last 200 lines of CLI log:",
        "frame=   10 fps=0.0 q=-0.0 size=N/A time=00:00:00.40 bitrate=N/A speed=0.8x",
        "[matroska,webm @ 0x55d0] Element at 0xec796 ending at 0x1cfc77 exceeds the master",
        "[h264 @ 0x55d1] cabac decode of qscale diff failed at 17 16",
        "[h264 @ 0x55d1] error while decoding MB 17 16, bytestream 2688",
        "[h264 @ 0x55d1] illegal short term buffer state detected",
        "[h264 @ 0x55d1] mmco: unref short failure",
        "frame=   40 fps= 20 q=-0.0 Lsize=N/A time=00:00:01.60 bitrate=N/A speed=0.9x",
        f"{_BY}[-error-]",
        f"{_BY}[Step W07] [C1] Worker [-error-]",
        f'{_BY}Error encountered when processing "/media/x/Damaged Middle (2026).mkv"',
        f"{_BY}Updating healthcheck stats",
        f"{_BY}[Step W10] Worker processing end",
        f"{_BY}Successfully updated server with verdict: healthcheckError",
    ]
)

# The form of another real failed health check (#362, item 3), with made-up names: the line that
# says why stands about 200 lines before the end, and its codec's own line is above it.
AUDIO_BLOCK = "\n".join(
    [
        f"{_BY}[Step W05] [C1] Launching subworker",
        '[2/3] tdarr-ffmpeg -stats -v error -i "/media/x/Example Show S01E01.mkv" -f null -',
        "Subworker:Running CLI",
        f"{_BY}FFmpeg [-error-] detected when processing file",
        "Error while decoding stream #0:1: Invalid data found when processing input",
        "",
        "Subworker:a.Thread closed, code: 0",
        "CLI code: 0",
        "Last 200 lines of CLI log:",
        "frame=    0 fps=0.0 q=-0.0 size=N/A time=00:00:00.60 bitrate=N/A speed=1.07x",
        *[f"frame={n:5d} fps=887 q=-0.0 size=N/A time=00:13:25.37 speed=37.9x" for n in range(90)],
        "[eac3 @ 0x55d0c4a8e000] exponent -2 is out-of-range",
        "[eac3 @ 0x55d0c4a8e000] error decoding the audio block",
        "",
        "Error while decoding stream #0:1: Invalid data found when processing input",
        "",
        *[f"frame={n:5d} fps=877 q=-0.0 size=N/A time=00:13:42.27 speed=37.8x" for n in range(120)],
        "    Last message repeated 3 times",
        "frame=86907 fps=1039 q=-0.0 Lsize=N/A time=01:00:50.72 bitrate=N/A speed=43.7x",
        "",
        "[-error-]",
        "[Step W07] [C1] Worker [-error-]",
        'Error encountered when processing "/media/x/Example Show S01E01.mkv"',
        "Updating healthcheck stats",
        "[Step W10] Worker processing end",
        "Successfully updated server with verdict: healthcheckError",
    ]
)


def unfenced_text(fenced_text: str) -> str:
    return fenced_text.removeprefix("<<untrusted:tdarr.report.error>>").removesuffix("<</>>")


async def failed_with(**overrides: object) -> td.Failed:
    output, _ = await call(TDARR, "tdarr_failed", failed_answers(**overrides))
    assert isinstance(output, td.Failed)
    return output


def of(output: td.Failed, footprint: str) -> td.FailedFile:
    [found] = [f for f in output.files if f.footprint_id == footprint]
    return found


# --- the line of the report that names the reason


async def test_a_transcode_with_an_unknown_encoder_says_which_in_both_tools() -> None:
    answers = failed_answers(**{report_path("job-new"): report("job-new", text=UNKNOWN_ENCODER)})
    shown = fenced("report.error", "[vost#0:0 @ 0x55d0c4a8e000] Unknown encoder 'no_such_encoder'")
    failed, _ = await call(TDARR, "tdarr_failed", answers, {"check": "transcode", "limit": 1})
    assert isinstance(failed, td.Failed)
    assert failed.files[0].error == shown
    jobs, _ = await call(TDARR, "tdarr_job", answers, {"footprint_id": "fp-show-2", "jobs": 1})
    assert isinstance(jobs, td.Jobs)
    assert jobs.jobs[0].error == shown


async def test_a_damaged_file_says_what_ffmpeg_could_not_decode_in_both_tools() -> None:
    answers = failed_answers(**{report_path("job-hc"): report("job-hc", text=DAMAGED)})
    shown = fenced("report.error", "[h264 @ 0x55d1] error while decoding MB 17 16, bytestream 2688")
    failed, _ = await call(TDARR, "tdarr_failed", answers, {"check": "health_check"})
    assert isinstance(failed, td.Failed)
    assert failed.files[0].error == shown
    jobs, _ = await call(TDARR, "tdarr_job", answers, {"footprint_id": "fp-broken"})
    assert isinstance(jobs, td.Jobs)
    assert jobs.jobs[0].error == shown


@pytest.mark.parametrize(
    "text",
    [
        "Transcoding error encountered. Check sections above.",
        "FFmpeg [-error-] detected when processing file",
        "[Step W09] [-error-] Job end",
        "mmco: unref short failure",
    ],
)
async def test_a_line_that_only_points_elsewhere_is_still_the_error_when_none_is_better(
    text: str,
) -> None:
    # As before: a report whose only line that names an error is such a line gives that line.
    answers = failed_answers(**{report_path("job-new"): report("job-new", text=f"ok\n{text}\nok")})
    output, _ = await call(TDARR, "tdarr_failed", answers, {"check": "transcode", "limit": 1})
    assert isinstance(output, td.Failed)
    assert output.files[0].error == fenced("report.error", text)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # The last line that names a reason is kept, whether or not a pointer stands after it.
        (
            "Conversion failed!\nTranscoding error encountered. Check sections above.",
            "Conversion failed!",
        ),
        ("first error\nConversion failed!\n[-error-]", "Conversion failed!"),
        ("Unknown decoder 'x'\n[Step W07] [C1] Worker [-error-]", "Unknown decoder 'x'"),
        (
            "Unrecognized option 'zz'.\nError splitting the argument list: Option not found",
            "Error splitting the argument list: Option not found",
        ),
        ("Unrecognized option 'zz'.\n[-error-]", "Unrecognized option 'zz'."),
        # ffmpeg's command line says "-v error" as a setting, not as a failure.
        (
            "tdarr-ffmpeg -stats -v error -i \"x.mkv\"\nUnknown encoder 'e'\n[-error-]",
            "Unknown encoder 'e'",
        ),
        # A line that holds a pointer's words and a message of its own is a reason.
        (
            "pointer\nError encountered when processing x: disk full",
            "Error encountered when processing x: disk full",
        ),
        # Nothing else is named: the pointer is what is left, as before.
        (
            "fine\nTranscoding error encountered. Check sections above.\nfine",
            "Transcoding error encountered. Check sections above.",
        ),
        ("fine", None),
    ],
)
async def test_the_reason_is_the_last_line_that_names_it(text: str, expected: str | None) -> None:
    answers = failed_answers(**{report_path("job-new"): report("job-new", text=text)})
    output, _ = await call(TDARR, "tdarr_failed", answers, {"check": "transcode", "limit": 1})
    assert isinstance(output, td.Failed)
    assert output.files[0].error == (fenced("report.error", expected) if expected else None)


async def test_a_hidden_line_that_points_elsewhere_gives_way_to_a_reason_above_it() -> None:
    held = HeldSecrets(["fake/key-0000"])
    text = "Unknown encoder 'e'\nError encountered when processing /data/fake/key-0000/x.mkv"
    answers = failed_answers(**{report_path("job-new"): report("job-new", text=text)})
    with holding(held):
        output, _ = await call(TDARR, "tdarr_failed", answers, {"check": "transcode", "limit": 1})
    assert isinstance(output, td.Failed)
    assert output.files[0].error == fenced("report.error", "Unknown encoder 'e'")


async def test_a_hidden_reason_stays_hidden_where_a_pointer_stands_after_it() -> None:
    held = HeldSecrets(["fake/key-0000"])
    text = (
        "Error in /data/My fake/key-0000/x could not be read\n"
        "Transcoding error encountered. Check sections above."
    )
    answers = failed_answers(**{report_path("job-new"): report("job-new", text=text)})
    with holding(held):
        output, _ = await call(TDARR, "tdarr_failed", answers, {"check": "transcode", "limit": 1})
    assert isinstance(output, td.Failed)
    assert output.files[0].error == fenced("report.error", REDACTED)


# --- the reason Tdarr keeps in the row


def with_reasons(transcode: str | None, health: str | None) -> dict[str, object]:
    rows = [row(**({"transcodeErrorReason": transcode} if transcode is not None else {}))]
    sick = [
        row(
            file="/media/shows/Example Show/Broken.mkv",
            footprintId="fp-broken",
            TranscodeDecisionMaker="Queued",
            HealthCheck="Error",
            lastHealthCheckDate=1765000200000,
            **({"healthCheckErrorReason": health} if health is not None else {}),
        )
    ]
    answer = tables_answer(
        transcode={"array": rows, "totalCount": 1}, health={"array": sick, "totalCount": 1}
    )
    return {
        TABLES: answer,
        REPORTS: lambda _: httpx.Response(500),
    }


async def test_the_reason_a_row_keeps_is_the_error_and_no_report_is_read() -> None:
    answers = failed_answers(
        **with_reasons(
            "Transcode command failed (Encoder not available)",
            "FFmpeg health check failed (Damaged file)",
        )
    )
    output, context = await call(TDARR, "tdarr_failed", answers)
    assert isinstance(output, td.Failed)
    assert of(output, "fp-show-2").error == fenced(
        "report.error", "Transcode command failed (Encoder not available)"
    )
    assert of(output, "fp-broken").error == fenced(
        "report.error", "FFmpeg health check failed (Damaged file)"
    )
    assert output.reports_unavailable == 0
    assert [r.url.path for r in context.sent if "report" in r.url.path] == []


async def test_a_row_without_a_reason_reads_its_report_as_before() -> None:
    answers = failed_answers(
        **{
            TABLES: tables_answer(
                transcode={"array": [row(transcodeErrorReason="")], "totalCount": 1},
                health={"array": [row(footprintId="fp-broken", healthCheckErrorReason=7)]},
            ),
            report_path("job-new"): report("job-new", text=UNKNOWN_ENCODER),
        }
    )
    output, _ = await call(TDARR, "tdarr_failed", answers)
    assert isinstance(output, td.Failed)
    assert "Unknown encoder" in (of(output, "fp-show-2").error or "")
    assert of(output, "fp-broken").error is not None


async def test_each_check_reads_its_own_reason_key() -> None:
    answers = failed_answers(
        **{
            TABLES: tables_answer(
                transcode={"array": [row(healthCheckErrorReason="wrong table")]},
                health={"array": [row(footprintId="fp-broken", transcodeErrorReason="wrong")]},
            ),
        }
    )
    output, _ = await call(TDARR, "tdarr_failed", answers)
    assert isinstance(output, td.Failed)
    assert all("wrong" not in (f.error or "") for f in output.files)


async def test_a_reason_is_reduced_as_a_report_line_is() -> None:
    reason = (
        "New File Size Check: New file size not within limits for "
        '"/media/tv/Show/Season 01/Ep.mkv" on Node[example-node]:Worker[brave-fox]:'
    )
    output = await failed_with(**with_reasons(reason, None))
    assert of(output, "fp-show-2").error == fenced(
        "report.error", 'New File Size Check: New file size not within limits for "Ep.mkv" on'
    )


async def test_a_reason_holding_a_held_value_hides_it() -> None:
    reason = f"Transcode command failed (token {KEY} rejected)"
    with holding(HeldSecrets([KEY])):
        output = await failed_with(**with_reasons(reason, None))
    shown = of(output, "fp-show-2").error or ""
    assert KEY not in shown
    assert REDACTED in shown
    assert "Transcode command failed" in shown


@pytest.mark.parametrize("offset", [440, 470, 480, 485, 490, 495, 499, 500, 505])
async def test_a_held_value_where_the_reason_is_cut_shows_no_piece(offset: int) -> None:
    reason = "x" * offset + KEY + " and more words after it"
    with holding(HeldSecrets([KEY])):
        output = await failed_with(**with_reasons(reason, None))
    shown = of(output, "fp-show-2").error or ""
    payload = unfenced_text(shown).replace(REDACTED, "").replace("…[truncated]", "")
    for at in range(len(KEY) - 1):
        assert KEY[at : at + 2] not in payload, (offset, KEY[at : at + 2])


async def test_a_reason_cut_past_the_scan_limit_is_marked_cut() -> None:
    reason = "a reason " * 400
    output = await failed_with(**with_reasons(reason, None))
    shown = of(output, "fp-show-2").error or ""
    assert shown.endswith("…[truncated]<</>>")
    assert len(unfenced_text(shown)) <= MESSAGE_LENGTH + len("…[truncated]")


async def test_a_reason_of_several_lines_is_one_line() -> None:
    output = await failed_with(**with_reasons("first line\nsecond line\r\nthird", None))
    assert of(output, "fp-show-2").error == fenced("report.error", "first line second line third")


async def test_a_reason_that_is_only_a_hidden_value_is_hidden() -> None:
    with holding(HeldSecrets([KEY])):
        output = await failed_with(**with_reasons(KEY, None))
    assert of(output, "fp-show-2").error == fenced("report.error", REDACTED)


@pytest.mark.timing
async def test_a_huge_reason_is_masked_in_time_that_grows_with_its_size() -> None:
    def timed(size: int) -> float:
        reason = "Node[" * (size // 5) + f"{KEY} /a/b/c "
        started = time.perf_counter()
        with holding(HeldSecrets([KEY])):
            assert (
                td._row_reason("transcode", {"transcodeErrorReason": reason}, "Transcode error")[0]
                is not None
            )
        return time.perf_counter() - started

    assert timed(2_000_000) < 10
    # The text is cut at the same place for either size: the time may not grow beyond the text.
    assert timed(2_000_000) < max(0.5, 20 * timed(200_000))


@pytest.mark.timing
def test_a_report_of_nothing_but_pointers_is_searched_in_linear_time() -> None:
    lines = [f"{_BY}[Step W07] [C1] Worker [-error-]"] * td.MAX_SCANNED_LINES
    started = time.perf_counter()
    found = td._report_error({"text": "\n".join(lines)})
    assert time.perf_counter() - started < 10
    assert found is not None


# --- what the tools and documents say


@pytest.mark.parametrize("name", ["tdarr_failed", "tdarr_job"])
def test_the_tools_do_not_say_tdarr_stores_no_error_message(name: str) -> None:
    [spec] = [s for s in TDARR.tools if s.name == name]
    fields = " ".join(f.description or "" for f in spec.output_model.model_fields.values())
    assert "stores no error message" not in spec.description + fields
    assert "stores no error message" not in td.__doc__.replace("\n", " ")


@pytest.mark.parametrize("doc", ["docs/PRD.md", "docs/services.md"])
def test_the_documents_do_not_say_tdarr_stores_no_error_message(doc: str) -> None:
    assert "stores no error message" not in (ROOT / doc).read_text(encoding="utf-8")


def test_the_failed_files_error_says_where_it_comes_from() -> None:
    description = td.FailedFile.model_fields["error"].description or ""
    assert "Tdarr 3.10.00" in description
    assert "points elsewhere" in description
    assert "points elsewhere" in (td.JobReport.model_fields["error"].description or "")


# --- tdarr_missing_video's sentence


def test_the_scan_text_says_what_judged_and_this_call_count() -> None:
    found = td.MissingVideo(
        instance="main",
        suspects=[],
        total_suspects=0,
        returned=0,
        truncated=False,
        judged=0,
        judged_now=1,
        requests_sent=3,
        not_judged={
            reason: (1 if reason is td.Unjudged.NO_REPORT else 0) for reason in td.Unjudged
        },
        healthy_files=1,
        rows_unreadable=0,
        scan_complete=True,
        stopped_by=None,
    )
    first = found.text().splitlines()[0]
    assert first == (
        "main: 0 suspects of 0 files judged in all, 1 not judged; "
        "this call looked at 1 file, scan complete"
    )
    assert "(1 now)" not in first
    description = td.MissingVideo.model_fields["judged_now"].description or ""
    assert "not_judged" in description
    assert "report" not in description.split("(")[0]


async def test_a_reason_whose_path_a_held_value_splits_is_hidden_whole() -> None:
    reason = "Transcode command failed for /data/My fake/key-0000/x.mkv"
    with holding(HeldSecrets(["fake/key-0000"])):
        output = await failed_with(**with_reasons(reason, None))
    assert of(output, "fp-show-2").error == fenced("report.error", REDACTED)


@pytest.mark.parametrize("offset", [2030, 2040, 2045, 2047, 2048, 2050])
async def test_a_held_value_across_the_scan_limit_of_a_reason_shows_no_piece(offset: int) -> None:
    reason = "x" * offset + KEY + " tail"
    with holding(HeldSecrets([KEY])):
        output = await failed_with(**with_reasons(reason, None))
    payload = unfenced_text(of(output, "fp-show-2").error or "")
    payload = payload.replace(REDACTED, "").replace("…[truncated]", "")
    for at in range(len(KEY) - 1):
        assert KEY[at : at + 2] not in payload, (offset, KEY[at : at + 2])


@pytest.mark.parametrize("split", [3, 8])
def test_a_held_value_across_the_cut_of_a_reduced_reason_leaves_no_part_of_it(split: int) -> None:
    # A long path before the value shrinks to its last part once reduced, which brings the cut,
    # 2,048 characters in, inside what is shown (as for a report line).
    said = " x-api-key "
    path = "/media/" + "d/" * td.MAX_LINE_CHARS + "Ep.mkv"
    head = path[: td.MAX_LINE_CHARS - len(said) - split] + said
    assert KEY[:split] in (
        td._row_reason("transcode", {"transcodeErrorReason": head + KEY}, "Transcode error")[0]
        or ""
    )
    with holding(HeldSecrets([KEY])):
        shown = (
            td._row_reason("transcode", {"transcodeErrorReason": head + KEY}, "Transcode error")[0]
            or ""
        )
    assert KEY[:3] not in shown


async def test_a_health_check_whose_reason_is_far_from_the_end_gives_it_and_its_codec_line() -> (
    None
):
    # The first line after "detected when processing file" is about 200 lines before the end, so
    # the last 50 lines tdarr_job returns do not hold it (#362).
    answers = failed_answers(**{report_path("job-hc"): report("job-hc", text=AUDIO_BLOCK)})
    reason = "Error while decoding stream #0:1: Invalid data found when processing input"
    jobs, _ = await call(TDARR, "tdarr_job", answers, {"footprint_id": "fp-broken"})
    assert isinstance(jobs, td.Jobs)
    [job] = jobs.jobs
    assert job.error == fenced("report.error", reason)
    assert job.detail == fenced("report.line", "[eac3] error decoding the audio block")
    assert all("Invalid data found" not in line for line in job.lines)
    failed, _ = await call(TDARR, "tdarr_failed", answers, {"check": "health_check"})
    assert isinstance(failed, td.Failed)
    assert failed.files[0].error == fenced("report.error", reason)


async def test_there_is_no_detail_where_the_error_is_the_codec_line_or_the_job_succeeded() -> None:
    answers = failed_answers(**{report_path("job-hc"): report("job-hc", text=UNKNOWN_ENCODER)})
    jobs, _ = await call(TDARR, "tdarr_job", answers, {"footprint_id": "fp-broken"})
    assert isinstance(jobs, td.Jobs)
    assert jobs.jobs[0].detail is None
    damaged = failed_answers(**{report_path("job-hc"): report("job-hc", text=DAMAGED)})
    jobs, _ = await call(TDARR, "tdarr_job", damaged, {"footprint_id": "fp-broken"})
    assert isinstance(jobs, td.Jobs)
    assert jobs.jobs[0].detail == fenced(
        "report.line", "[h264] cabac decode of qscale diff failed at 17 16"
    )
    ok = failed_answers(**{report_path("job-hc"): report("job-hc", AUDIO_BLOCK, status="Success")})
    jobs, _ = await call(TDARR, "tdarr_job", ok, {"footprint_id": "fp-broken"})
    assert isinstance(jobs, td.Jobs)
    assert (jobs.jobs[0].error, jobs.jobs[0].detail) == (None, None)


async def test_a_held_value_in_a_codec_line_is_hidden_in_the_detail() -> None:
    text = f"[eac3 @ 0x55d0] error decoding {KEY}\nError while decoding stream\n[-error-]"
    answers = failed_answers(**{report_path("job-hc"): report("job-hc", text=text)})
    with holding(HeldSecrets([KEY])):
        jobs, _ = await call(TDARR, "tdarr_job", answers, {"footprint_id": "fp-broken"})
    assert isinstance(jobs, td.Jobs)
    detail = jobs.jobs[0].detail or ""
    assert KEY not in detail
    assert "0x55d0" not in detail
    assert REDACTED in detail


# --- a closing line says nothing (#442)

FAILURES = [
    "Conversion failed!",
    "Unknown encoder 'x'",
    "[h264 @ 0x55d1] error while decoding MB 1 2",
]
# The closing lines of ffmpeg 4.4 to 8.0 and HandBrake, from their sources (see _STATISTICS), the
# counts of nothing, and a count that is an error as a closing line.
CLOSING = [
    "Input file #0: 0 frames decoded; 0 decode errors",
    "  Input stream #0:0 (video): 9 packets read (5 bytes); 9 frames decoded; 0 decode errors",
    "  Total: 100 packets (5000 bytes) demuxed",
    "  Output stream #0:0 (video): 100 frames encoded (from 100 frames decoded); 100 packets muxed",
    "video:1kB audio:2kB subtitle:0kB other streams:0kB global headers:0kB muxing overhead: 5.2%",
    "video:1KiB audio:2KiB subtitle:0KiB other streams:0KiB global headers:0KiB muxing overhead: 5",
    "frame=86907 fps=1039 q=-0.0 Lsize=N/A time=01:00:50.72 bitrate=N/A speed=43.7x",
    "Exiting normally, received signal 2.",
    "Encode done!",
    "HandBrake has exited.",
    "libhb: work result = 0",
    "Finished work at: Thu Dec 24 10:00:00 2026",
    "0 errors",
    "0 decode errors",
    "errors=0",
    "Errors: 0",
    "no errors",
    "No decode errors",
    "finished without errors",
    "finished without any errors",
    "0 fatal decode errors",
    # A count above zero is still a closing line: a line above that says what failed beats it.
    "Input file #0: 0 frames decoded; 3 decode errors",
    "Input stream #0:0 (video): 5 packets read (1 bytes); 4 frames decoded; 10 decode errors",
]


@pytest.mark.parametrize("closing", CLOSING)
@pytest.mark.parametrize("failure", FAILURES)
async def test_a_closing_line_does_not_beat_the_line_that_says_what_failed(
    failure: str, closing: str
) -> None:
    text = f"{failure}\n{closing}\n"
    answers = failed_answers(**{report_path("job-new"): report("job-new", text=text)})
    output, _ = await call(TDARR, "tdarr_failed", answers, {"check": "transcode", "limit": 1})
    assert isinstance(output, td.Failed)
    assert output.files[0].error == fenced("report.error", failure)


@pytest.mark.parametrize(
    "line",
    [
        "0 decode errors",
        "0 errors",
        "errors=0",
        "no errors",
        "without errors",
        "0 frames decoded; 0 decode errors",
        "0 fatal decode errors",
    ],
)
async def test_a_count_of_nothing_is_no_error_even_when_it_is_all_there_is(line: str) -> None:
    text = f"fine\n{line}\nfine"
    answers = failed_answers(**{report_path("job-new"): report("job-new", text=text)})
    output, _ = await call(TDARR, "tdarr_failed", answers, {"check": "transcode", "limit": 1})
    assert isinstance(output, td.Failed)
    assert output.files[0].error is None


@pytest.mark.parametrize(
    "line",
    [
        "10 errors",
        "errors=10",
        "errors: 3",
        "0 frames decoded; 3 decode errors",
        "100 errors",
        "20 failed",
        "errors=0.5",
        "no errors but 2 errors",
    ],
)
async def test_a_count_above_zero_is_an_error_where_nothing_better_stands_above(line: str) -> None:
    text = f"fine\n{line}\nfine"
    answers = failed_answers(**{report_path("job-new"): report("job-new", text=text)})
    output, _ = await call(TDARR, "tdarr_failed", answers, {"check": "transcode", "limit": 1})
    assert isinstance(output, td.Failed)
    assert output.files[0].error == fenced("report.error", line)


@pytest.mark.parametrize(
    "line",
    [
        "FFmpeg [-error-] detected when processing file",
        '[2/3] tdarr-ffmpeg -stats -v error -i "x.mkv" -f null -',
        "Check sections above",
        'pluginCycleLogJSONString:{"outcome":"error"}',
    ],
)
async def test_each_pointer_loses_to_a_reason_above_it(line: str) -> None:
    text = f"Unknown encoder 'e'\n{line}"
    answers = failed_answers(**{report_path("job-new"): report("job-new", text=text)})
    output, _ = await call(TDARR, "tdarr_failed", answers, {"check": "transcode", "limit": 1})
    assert isinstance(output, td.Failed)
    assert output.files[0].error == fenced("report.error", "Unknown encoder 'e'")


@pytest.mark.timing
def test_a_report_of_closing_lines_and_counts_is_searched_in_linear_time() -> None:
    lines = ["0 0 0 0 0 0 0 0 no no no no errors " * 50] * td.MAX_SCANNED_LINES
    started = time.perf_counter()
    td._report_error({"text": "\n".join(lines)})
    assert time.perf_counter() - started < 10


# --- a codec line is a detail only where it names a reason


async def test_a_codec_line_that_names_no_reason_is_no_detail() -> None:
    text = "[h264 @ 0x55d1] a plain note\n[h264 @ 0x55d1] mmco: unref short failure\nError: boom"
    answers = failed_answers(**{report_path("job-hc"): report("job-hc", text=text)})
    jobs, _ = await call(TDARR, "tdarr_job", answers, {"footprint_id": "fp-broken"})
    assert isinstance(jobs, td.Jobs)
    assert jobs.jobs[0].error == fenced("report.error", "Error: boom")
    assert jobs.jobs[0].detail is None


# --- the row's reason and the report


async def _failed_rows(transcode: list[dict[str, Any]], **overrides: object) -> td.Failed:
    answers = failed_answers(
        **{TABLES: tables_answer(transcode={"array": transcode}, health={"array": []})},
        **overrides,
    )
    output, _ = await call(TDARR, "tdarr_failed", answers, {"check": "transcode"})
    assert isinstance(output, td.Failed)
    return output


async def test_a_row_reason_that_only_points_elsewhere_loses_to_a_better_report_line() -> None:
    output = await _failed_rows(
        [row(transcodeErrorReason="Transcoding error encountered. Check sections above.")],
        **{report_path("job-new"): report("job-new", text="Unknown encoder 'e'\n[-error-]")},
    )
    assert output.files[0].error == fenced("report.error", "Unknown encoder 'e'")


async def test_a_row_reason_that_points_elsewhere_stays_when_the_report_has_nothing_better() -> (
    None
):
    pointer = "Transcoding error encountered. Check sections above."
    output = await _failed_rows(
        [row(transcodeErrorReason=pointer)],
        **{report_path("job-new"): report("job-new", text="[-error-]\n" + pointer)},
    )
    assert output.files[0].error == fenced("report.error", pointer)
    assert output.reports_unavailable == 0


async def test_a_row_reason_that_points_elsewhere_stays_when_its_report_cannot_be_read() -> None:
    pointer = "Transcoding error encountered. Check sections above."
    output = await _failed_rows(
        [row(transcodeErrorReason=pointer)],
        **{report_path("job-new"): lambda _: httpx.Response(500)},
    )
    assert output.files[0].error == fenced("report.error", pointer)
    assert output.reports_unavailable == 0


@pytest.mark.parametrize("status", ["Transcode cancelled", "Cancelled", "Success", "Not required"])
async def test_a_row_reason_of_a_job_that_did_not_fail_is_not_the_error(status: str) -> None:
    output = await _failed_rows(
        [row(TranscodeDecisionMaker=status, transcodeErrorReason="Transcode command failed")],
        **{report_path("job-new"): report("job-new", text="fine", status="Success")},
    )
    assert "Transcode command failed" not in (output.files[0].error or "")


async def test_a_row_reason_of_an_errored_job_is_the_error() -> None:
    output = await _failed_rows([row(transcodeErrorReason="Transcode command failed")])
    assert output.files[0].error == fenced("report.error", "Transcode command failed")


async def test_files_late_for_the_deadline_count_as_unread_only_without_a_row_reason() -> None:
    rows = [
        row(transcodeErrorReason="Transcode command failed (Encoder not available)"),
        row(footprintId="fp-film-1", file="/media/films/Film.mkv", lastTranscodeDate=1765000100000),
    ]
    answers = failed_answers(
        **{TABLES: tables_answer(transcode={"array": rows, "totalCount": 2}, health={"array": []})}
    )
    # Less time left than the margin: no report is read, and every file is late.
    with anyio.move_on_after(td.REPORTS_MARGIN_SECONDS / 2) as deadline:
        output, _ = await call(TDARR, "tdarr_failed", answers, {"check": "transcode"})
    assert not deadline.cancelled_caught
    assert isinstance(output, td.Failed)
    with_reason, without = output.files
    assert with_reason.error == fenced(
        "report.error", "Transcode command failed (Encoder not available)"
    )
    assert without.error is None
    assert output.reports_unavailable == 1


# --- a line gives way only if it is recognized as a whole (#442)

# Tdarr's usual tail after a failure: lines that point elsewhere.
TAIL = "\n".join(
    [
        f"{_BY}[-error-]",
        f"{_BY}[Step W07] [C1] Worker [-error-]",
        f'{_BY}Error encountered when processing "/media/x/Example Movie (2026).mkv"',
        f"{_BY}[Step W09] [-error-] Job end",
        f"{_BY}Transcoding error encountered. Check sections above.",
    ]
)
# Lines that name a cause and hold a zero, a stream number or a statistic's words as a piece.
CAUSES_WITH_ZEROS = [
    "Process exited with code 0 but failed to write output",
    "Validation failed: 0 video streams found",
    "Check failed: 0 audio streams found",
    "Plugin exit code 0 but transcode failed: no output",
    "Dimension 0 Error: width must not be zero",
    "Output file #0 failed to open: permission denied",
    "Input stream #0:1 error: unsupported codec",
]


async def error_of(text: str) -> str | None:
    answers = failed_answers(**{report_path("job-new"): report("job-new", text=text)})
    output, _ = await call(TDARR, "tdarr_failed", answers, {"check": "transcode", "limit": 1})
    assert isinstance(output, td.Failed)
    return output.files[0].error


@pytest.mark.parametrize("cause", CAUSES_WITH_ZEROS)
async def test_a_cause_with_a_zero_or_a_statistics_piece_beats_tdarrs_tail(cause: str) -> None:
    assert await error_of(f"{cause}\n{TAIL}") == fenced("report.error", cause)


@pytest.mark.parametrize("cause", [*FAILURES, *CAUSES_WITH_ZEROS])
@pytest.mark.parametrize(
    "put",
    [
        "{} (code 0)",
        "exit code 0: {}",
        "stream #0:0: {}",
        "0 frames: {}",
        "{} 0 frames",
        "0 errors; {}",
        "{}; 0 decode errors",
        "Input file #0 (x.mkv): {}",
        "{} (0 errors)",
    ],
)
async def test_a_cause_still_wins_with_a_zero_or_a_stream_number_put_into_it(
    cause: str, put: str
) -> None:
    line = put.format(cause)
    found = await error_of(f"{line}\n{TAIL}")
    assert found is not None
    assert cause in unfenced_text(found)


@pytest.mark.parametrize(
    "line",
    [
        "Input file #0 (Example Movie (2026).mkv):",
        "  Input stream #0:0 (video): 9 packets read (5 bytes); 9 frames decoded; 0 decode errors",
        "  Input stream #0:1 (audio): 3 packets read (2 bytes); 3 frames decoded (9 samples);",
        "  Total: 13 packets (7 bytes) demuxed",
        "Output file #0 (pipe:):",
        "  Output stream #0:0 (video): 9 frames encoded (from 9 frames decoded); 9 packets muxed",
        "  Total: 10 packets (5 bytes) muxed",
        "2026-12-24T10:00:00.000Z Exiting normally, received signal 2.",
        "frame=86907 fps=1039 q=-0.0 Lsize=N/A time=01:00:50.72 bitrate=N/A speed=43.7x",
    ],
)
async def test_a_statistic_recognized_whole_gives_way_to_a_cause_above_it(line: str) -> None:
    assert await error_of(f"Conversion failed!\n{line}") == fenced(
        "report.error", "Conversion failed!"
    )


@pytest.mark.parametrize(
    "line",
    [
        "Input file #0 failed to open: permission denied",
        "Input stream #0:1 error: unsupported codec",
        "Total: 3 packets read, then error",
    ],
)
def test_a_line_that_only_starts_like_a_statistic_is_not_one(line: str) -> None:
    assert not td._weak(line)


@pytest.mark.parametrize(
    "line",
    [
        "Process exited with code 0 but failed to write output",
        "Dimension 0 Error: width must not be zero",
        "0 frames decoded; 3 decode errors; Error: boom",
        "errors=0 but failed",
    ],
)
def test_a_count_of_nothing_is_taken_out_only_as_a_whole_clause(line: str) -> None:
    assert td._says(td._ERROR_WORDS, line)

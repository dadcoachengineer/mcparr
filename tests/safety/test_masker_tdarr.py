"""Tdarr on the shared masker (#333, step 5): a report, a name and a path are masked as one text,
and what the tool drops (a folder, a line's end, the lines not asked for) is dropped after.

Each test names a rule and breaks without it. What the move changes against main's Tdarr is
pinned by the corpus (``tests/masking_tdarr.py``) and its changes file."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from urllib.parse import quote

import pytest

from mcparr.kinds import tdarr
from mcparr.kinds.common import unfenced
from mcparr.safety.encoded import margin
from mcparr.safety.masker import mask_text
from mcparr.safety.redact import HELD_MARK, REDACTED, HeldSecrets, holding

KEY = "fake-api-key-0000"
NAME = tdarr.ReportName(name="r", kind="transcode", job_id="j1", started=None)


@contextmanager
def held(*values: str, watch: tuple[str, ...] = ()) -> Iterator[HeldSecrets]:
    secrets = HeldSecrets(list(values), watch=list(watch)) if watch else HeldSecrets(list(values))
    with holding(secrets):
        yield secrets


def lines(text: str) -> list[str]:
    return tdarr._lines({"text": text})


def job(text: str, wanted: int = 5, budget: int = 10_000) -> tuple[tdarr.JobReport, int]:
    left = [budget]
    done = tdarr._job_report(
        NAME, {"text": text, "jobRecord": {"status": "Transcode error"}}, wanted, left
    )
    return done, left[0]


def shown(done: tdarr.JobReport) -> list[str]:
    return [unfenced(line) for line in done.lines]


# --- a report is masked as one text


@pytest.mark.parametrize(
    "written",
    [
        KEY,
        quote(KEY, safe=""),
        "fake%2Dapi%2Dkey%2D0000",
        "fake\\u002dapi-key-0000",
        "fake&#45;api-key-0000",
        KEY.upper(),
    ],
)
def test_a_held_key_is_hidden_in_a_report_line_in_each_form_it_is_written(written: str) -> None:
    with held(KEY):
        assert lines(f"sending {written} to the node\nnext line") == [
            "sending [REDACTED] to the node",
            "next line",
        ]


def test_a_value_with_spaces_is_found_where_the_report_writes_tabs() -> None:
    # A line is made one line before it is masked, as today's redactor reads it.
    with held("my pass word"):
        assert lines("note: my\tpass\tword was used") == ["note: [REDACTED] was used"]


def test_a_key_at_the_end_of_a_line_takes_nothing_from_the_next() -> None:
    # Masked as one text, "token=" would take the first word of the next line as its value, and
    # the record's start would no longer be what the reduction looks for.
    record = 'fileVfileVersionLogJSONString:{"_id":"/mnt/a/b.mkv"}'
    with held(KEY):
        assert lines(f"w token=\n{record}") == ["w token=", "[Tdarr's file record left out]"]


def test_a_line_the_masker_hides_whole_is_hidden_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    # Where the masker gives no text for a report (it has not been seen to), only the line it
    # cannot read is hidden: each half is masked in turn.
    real = mask_text
    monkeypatch.setattr(
        "mcparr.kinds.common.mask_text",
        lambda value, **kw: None if "UNREADABLE" in value else real(value, **kw),
    )
    with held(KEY):
        assert lines(f"one\nUNREADABLE\n{KEY}\nfour\nfive") == [
            "one",
            REDACTED,
            REDACTED,
            "four",
            "five",
        ]


def test_a_report_longer_than_the_masker_reads_at_once_is_masked_to_its_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The masker reads 65,536 characters of a text and cuts the rest: a report is given to it in
    texts of fewer, each line whole."""
    real = mask_text
    sizes: list[int] = []

    def reading(value: str, **kw: Any) -> str | None:
        sizes.append(len(value))
        return real(value, **kw)

    monkeypatch.setattr("mcparr.kinds.common.mask_text", reading)
    body = [f"line {i} {'w' * 380} {KEY}" for i in range(400)]  # about 150,000 characters
    with held(KEY):
        made = lines("\n".join(body))
    assert len(made) == 400
    assert all(line.endswith(f"w {REDACTED}") for line in made)
    assert not any("truncated" in line for line in made)
    assert max(sizes) <= 65_536
    assert len(sizes) == 3


# --- a path that a masked value runs through


def test_a_value_that_runs_through_a_separator_hides_the_line_it_is_in() -> None:
    path = "C:\\media\\Users\\jsmith\\u0026knwP.mkv"
    with held("&knwP"):
        assert lines(f"error: transcode of '{path}' failed\nframe= 10 fps=5") == [
            REDACTED,
            "frame= 10 fps=5",
        ]
        assert tdarr._file_name(path) == f"<<untrusted:tdarr.worker.file>>{REDACTED}<</>>"
        assert tdarr._stored_name(path) == HELD_MARK


def test_a_value_that_starts_inside_a_folder_name_and_runs_on_hides_the_name_whole() -> None:
    # The shape "token=" takes the value as far as a space, a separator and the file name with it:
    # what is left of the folder's name ("token=") must not be taken for the file's.
    path = "/data/Movies/token=Zx9Qw3Er5Ty7Ui1Op2As4Df6/clip 2019.mp4"
    # A worker's file name is the last part, and the folder with the value is dropped with the rest.
    assert tdarr._file_name(path) == "<<untrusted:tdarr.worker.file>>clip 2019.mp4<</>>"
    assert lines(f'Transcode of "{path}" failed') == [REDACTED]


def test_a_node_name_a_masked_run_takes_the_end_of_is_still_left_out() -> None:
    made = lines("Node[token=Zx9Qw3Er5Ty7Ui1Op2As4Df6]:Worker[w100]:Starting clip.mkv")
    assert made == ["Node[] clip.mkv"]


def test_a_value_that_starts_a_path_part_leaves_the_last_part() -> None:
    with held("&knwP"):
        assert tdarr._file_name("C:\\media\\Users\\&knwP\\clip.mkv") == (
            "<<untrusted:tdarr.worker.file>>clip.mkv<</>>"
        )


def test_a_line_with_nothing_to_drop_is_not_hidden_for_a_separator_in_a_value() -> None:
    # The JSON escape of a "%" holds a backslash, which is no folder: the record is still read.
    with held("50%25ab"):
        done = tdarr._report_decoded({"text": "frame=12 fps=1 time=00:00:01.00 50\\u002525ab"})
    assert done is not None
    assert done.frames == 12


# --- a line is cut after it is masked


def test_a_line_is_cut_at_the_limit_without_showing_part_of_a_value_or_a_marker() -> None:
    for pad in range(tdarr.MAX_LINE_CHARS - 40, tdarr.MAX_LINE_CHARS + 5):
        with held(KEY):
            (made,) = lines("w" * pad + KEY + " tail")
        assert "fake" not in made, pad
        assert "[REDACTED" not in made.replace(REDACTED, ""), pad


def test_a_line_read_to_its_limit_shows_none_of_a_value_that_limit_cuts() -> None:
    limit = tdarr.MAX_LINE_CHARS + margin(HeldSecrets([KEY]))
    for pad in range(limit - len(KEY) - 2, limit + 2):
        with held(KEY):
            (made,) = lines("w" * pad + KEY)
        assert "fake" not in made, pad
        assert "key-" not in made, pad


def test_the_end_of_a_line_read_only_so_far_shows_nothing_of_a_value_the_reading_cuts() -> None:
    # Hidden values make the text shorter than the cut, so the end of what was read is shown: a
    # value that begins before it and goes on past it must not show its front.
    for pad in range(18):
        with held(KEY):
            (made,) = lines("w" * pad + (KEY + " ") * 200)
        assert "fake" not in made, pad
        assert "key-" not in made, pad


# --- the lines asked for


def text_of(count: int, tail: str = "") -> str:
    return "\n".join(f"line {i}{tail}" for i in range(count))


def test_the_lines_are_the_last_ones_and_a_hidden_line_is_not_counted_apart() -> None:
    done, _ = job(text_of(30), wanted=4)
    assert shown(done) == ["line 26", "line 27", "line 28", "line 29"]
    assert done.lines_truncated is True


def test_a_report_is_read_to_its_last_five_thousand_lines() -> None:
    body = text_of(tdarr.MAX_SCANNED_LINES + 10)
    assert len(lines(body)) == tdarr.MAX_SCANNED_LINES
    assert lines(body)[0] == "line 10"


def test_the_budget_is_charged_for_a_line_before_it_is_masked() -> None:
    # A masked line is shorter, and the job after it must not be given what that frees.
    long = "x" * 100
    text = "\n".join(f"{long} {KEY}" for _ in range(6))
    with held(KEY):
        masked, left_masked = job(text, wanted=6, budget=700)
    with held("nothing-held-0000"):
        plain, left_plain = job(text, wanted=6, budget=700)
    assert len(masked.lines) == len(plain.lines) < 6
    assert left_masked == left_plain


def test_a_line_that_fits_the_budget_only_masked_is_not_given() -> None:
    text = f"{'x' * 300} {KEY * 3}"
    with held(KEY):
        done, left = job(text, budget=330)
    assert done.lines == []
    assert left == 330


# --- the error and the frames


def test_the_error_is_the_last_line_that_names_one_with_a_held_value_hidden() -> None:
    text = f"error: first\nstep {KEY}\nHealth check failed: {KEY}\nframe=1 fps=1\n"
    with held(KEY):
        assert tdarr._report_error({"text": text}) == (
            "<<untrusted:tdarr.report.error>>Health check failed: [REDACTED]<</>>"
        )


def test_a_frame_count_is_not_read_from_an_earlier_record_when_a_value_ends_the_last() -> None:
    with held("&abcdefgh"):
        assert (
            tdarr._report_decoded({"text": "frame= 77 fps=1\nframe= 4\\u0026abcdefgh2 fps=1\n"})
            is None
        )


def test_a_line_hidden_whole_is_the_error_and_no_earlier_line_stands_in() -> None:
    text = "error: first real failure\n/m/k_ke/y/x.mkv: Invalid error"
    with held("ke/y"):
        assert tdarr._report_error({"text": text}) == (
            f"<<untrusted:tdarr.report.error>>{REDACTED}<</>>"
        )
        assert job(text)[0].error == f"<<untrusted:tdarr.report.error>>{REDACTED}<</>>"
    # Nothing held: the line is shown, and it is the error.
    with held("nothing-held-0000"):
        assert tdarr._report_error({"text": text}) == (
            "<<untrusted:tdarr.report.error>>x.mkv: Invalid error<</>>"
        )


def test_a_progress_line_hidden_whole_gives_no_numbers_and_no_earlier_record_stands_in() -> None:
    text = "frame= 77 fps=5 time=00:00:03.00\n/m/k_ke/y/x.mkv frame= 99 fps=5 time=00:00:04.00"
    with held("ke/y"):
        assert tdarr._report_decoded({"text": text}) is None
        assert job(text)[0].frames is None
    with held("nothing-held-0000"):
        found = tdarr._report_decoded({"text": text})
    assert found is not None
    assert found.frames == 99


def test_a_time_that_a_hidden_value_follows_is_not_read() -> None:
    with held("Zq9fake"):
        found = tdarr._report_decoded({"text": "frame= 100 fps=5 time=00:00:04.00Zq9fake bitrate"})
    assert found is not None
    assert (found.frames, found.seconds) == (100, None)
    with held("nothing-held-0000"):
        found = tdarr._report_decoded({"text": "frame= 100 fps=5 time=00:00:04.00 bitrate"})
    assert found is not None
    assert found.seconds == 4.0


def test_a_line_is_charged_as_its_folders_leave_it_not_as_it_is_written() -> None:
    # The folders a line drops are not charged: a line of the folders of a file costs what is left.
    text = f'copy "/{"d/" * 300}clip.mkv" done'
    shown_line = f"<<untrusted:tdarr.report.line>>{tdarr._left(text)}<</>>"
    cost = len(json.dumps(shown_line)) + 2
    with held("nothing-held-0000"):
        done, left = job(text, budget=cost)
    assert len(done.lines) == 1
    assert left == 0


def test_a_file_name_is_cut_at_three_hundred_characters() -> None:
    with held(KEY):
        cut = tdarr._file_name("/m/" + "x" * 400)
        whole = tdarr._file_name("/m/" + "x" * 300)
    assert cut == f"<<untrusted:tdarr.worker.file>>{'x' * 300}…[truncated]<</>>"
    assert whole == f"<<untrusted:tdarr.worker.file>>{'x' * 300}<</>>"


def test_an_address_glued_to_the_file_record_a_line_drops_is_hidden() -> None:
    # The record is dropped before the masker reads the line: an address that runs into it (the
    # record starts with letters that are hexadecimal digits) is still read as one.
    made = lines("host 2001:db8:abcd::42fileVfileVersionLogJSONString:{}\nnext")
    assert made == ["host [REDACTED-IP][Tdarr's file record left out]", "next"]


# --- what is noted (#300)


def _noted(text: str, wanted: int = 1) -> set[str]:
    with held("fakeuser01", watch=("fakeuser01",)) as secrets:
        job(text, wanted=wanted)
    return set(secrets.seen)


def test_a_user_name_in_a_line_shown_is_noted_and_in_one_never_read_is_not() -> None:
    assert _noted("fakeuser01 here\nplain\nlast") == set()
    assert _noted("plain\nfakeuser01 here") == {"fakeuser01"}


def test_a_user_name_only_in_a_folder_a_shown_line_drops_is_noted() -> None:
    assert _noted("copy '/mnt/fakeuser01/show/clip.mkv' done") == {"fakeuser01"}


# --- names and paths


def test_a_file_name_is_the_last_part_of_a_path_masked_whole() -> None:
    with held(KEY):
        assert tdarr._file_name(f"/mnt/{KEY}/Show/clip.mkv") == (
            "<<untrusted:tdarr.worker.file>>clip.mkv<</>>"
        )
        assert tdarr._file_name(f"/mnt/Show/{KEY}.mkv") == (
            "<<untrusted:tdarr.worker.file>>[REDACTED].mkv<</>>"
        )
        assert tdarr._file_name(f"/mnt/Show/{KEY}") == (
            f"<<untrusted:tdarr.worker.file>>{REDACTED}<</>>"
        )
        assert tdarr._file_name("/mnt/Show/") is None


def test_a_stored_name_holding_a_value_is_kept_marked_and_a_stored_path_is_dropped() -> None:
    with held(KEY):
        assert tdarr._stored_name(f"/mnt/Show/{KEY}.mkv") == f"{HELD_MARK}.mkv"
        assert tdarr._stored_name("/mnt/Show/clip.mkv") == "clip.mkv"
        assert tdarr._stored_path(f"/mnt/Show/{KEY}.mkv") is None
        assert tdarr._stored_path("/mnt/Show/clip.mkv") == "/mnt/Show/clip.mkv"


def test_only_the_lines_a_tool_shows_are_masked(monkeypatch: pytest.MonkeyPatch) -> None:
    # A 5,000-line report asked for 5 lines is not masked line by line to its start: that took
    # six times what the redactor takes for the report of a megabyte.
    made: list[int] = []
    original = tdarr._masked_lines

    def counting(batch: Any) -> Any:
        made.append(len(batch))
        return original(batch)

    monkeypatch.setattr(tdarr, "_masked_lines", counting)
    report = {"text": "\n".join(f"{KEY} {'w' * 300}" for _ in range(5000))}
    with held(KEY):
        done = tdarr._job_report(NAME, report, 5, [10_000])
    assert len(done.lines) == 5
    assert sum(made) <= 5 + 1
    assert "fake" not in json.dumps(done.lines)

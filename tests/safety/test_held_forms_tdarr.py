"""Held values in Tdarr's names, report lines and job budgets (#134, #300).

Split from ``test_held_forms.py``, so that the kind's move to the shared masker (#333) edits
its own file. The cases are as they were."""

from __future__ import annotations

import json
import unicodedata
from urllib.parse import quote

from mcparr import service
from mcparr.kinds import common, tdarr
from mcparr.safety.redact import (
    HELD_MARK,
    REDACTED,
    HeldSecrets,
    holding,
    redact,
    scrub_held,
    shows_other,
)

NFD_HELD = unicodedata.normalize("NFD", "\u00c5ngstr\u00f6m7")


# The Go JSON form of "&knwP": 0.4.1 did not hold it, and its mark takes the "\\" before it.
KNWP_PATH = "C:\\media\\Users\\jsmith\\u0026knwP.mkv"


def test_a_tdarr_file_name_never_grows_into_its_folders() -> None:
    # The mark of a form 0.4.1 did not hold takes the separator before it, so the last part
    # would run back into the folder: the bound is taken after the split (#134).
    with holding(HeldSecrets(["&knwP"])):
        assert tdarr._file_name(KNWP_PATH) == f"<<untrusted:tdarr.worker.file>>{REDACTED}<</>>"
        assert tdarr._stored_name(KNWP_PATH) == HELD_MARK


def _report(text: str) -> dict[str, object]:
    return {"text": text, "jobRecord": {"status": "Transcode error"}}


def test_a_tdarr_report_line_never_grows_into_its_folders() -> None:
    report = _report(f"error: transcode of '{KNWP_PATH}' failed\nframe= 10 fps=5\n")
    name = tdarr.ReportName(name="r", kind="transcode", job_id="j1", started=None)
    budget = [10_000]
    with holding(HeldSecrets(["&knwP"])):
        error = tdarr._report_error(report)
        job = tdarr._bounded_job_report(name, report, 5, budget)
    masked = f"<<untrusted:tdarr.report.line>>{REDACTED}<</>>"
    assert error == f"<<untrusted:tdarr.report.error>>{REDACTED}<</>>"
    assert job.lines == [masked]
    assert job.error is None
    assert job.frames is None
    # Charged as the job with 0.4.1's forms alone would be, which is more than the line given.
    before = [10_000]
    with holding(HeldSecrets(["&knwP"]).as_before):
        tdarr._bounded_job_report(name, report, 5, before)
    assert budget == before
    assert before[0] < 10_000 - len(json.dumps(masked)) - 2


def test_a_tdarr_job_error_alone_is_bounded_and_the_fallback_keeps_within_the_budget() -> None:
    # No line fits the budget left, so the error is all the job shows: it is bounded, and the
    # masked line given instead does not fit either, so none is given and nothing is charged.
    report = _report(f"error: transcode of '{KNWP_PATH}' failed\nframe= 10 fps=5\n")
    name = tdarr.ReportName(name="r", kind="transcode", job_id="j1", started=None)
    budget = [5]
    with holding(HeldSecrets(["&knwP"])):
        job = tdarr._bounded_job_report(name, report, 5, budget)
    assert job.error is None
    assert job.lines == []
    assert budget == [5]


def test_a_succeeded_tdarr_job_s_lines_are_bounded() -> None:
    # A job that succeeded has no error, so its lines are all it shows of the report.
    report = {
        "text": f"note: transcode of '{KNWP_PATH}' done\n",
        "jobRecord": {"status": "Transcode success"},
    }
    name = tdarr.ReportName(name="r", kind="transcode", job_id="j1", started=None)
    with holding(HeldSecrets(["&knwP"])):
        job = tdarr._bounded_job_report(name, report, 5, [10_000])
    assert job.error is None
    assert job.lines == [f"<<untrusted:tdarr.report.line>>{REDACTED}<</>>"]


def test_a_tdarr_job_given_leaves_no_more_budget_than_with_0_4_1_forms() -> None:
    # The new form's marker is shorter than the form 0.4.1 showed: the job given is charged what
    # 0.4.1's took, so the next job is not given room for lines 0.4.1 cut.
    report = _report("error: transcode of 'clip\\u0026knwP.mkv' failed\nframe= 10 fps=5\n")
    name = tdarr.ReportName(name="r", kind="transcode", job_id="j1", started=None)
    held = HeldSecrets(["&knwP"])
    budget, before = [10_000], [10_000]
    with holding(held):
        tdarr._bounded_job_report(name, report, 5, budget)
    with holding(held.as_before):
        tdarr._bounded_job_report(name, report, 5, before)
    assert budget == before


def test_a_tdarr_job_report_with_nothing_more_shown_is_kept() -> None:
    report = _report("error: transcode of 'clip\\u0026knwP.mkv' failed\nframe= 10 fps=5\n")
    name = tdarr.ReportName(name="r", kind="transcode", job_id="j1", started=None)
    budget = [10_000]
    with holding(HeldSecrets(["&knwP"])):
        job = tdarr._bounded_job_report(name, report, 5, budget)
    assert job.frames == 10
    assert job.lines[0] == (
        f"<<untrusted:tdarr.report.line>>error: transcode of 'clip{REDACTED}.mkv' failed<</>>"
    )
    assert budget[0] < 10_000 - sum(len(json.dumps(line)) + 2 for line in job.lines)


def test_tdarr_s_frame_count_is_not_taken_from_an_earlier_record_a_mark_left() -> None:
    # 0.4.1 read 4 frames from the last record; the mark glued to the 4 ends that record, so
    # the earlier one would be read instead (#134).
    report = _report("frame= 77 fps=1\nframe= 4\\u0026abcdefgh2 fps=1\n")
    with holding(HeldSecrets(["&abcdefgh"])):
        assert tdarr._report_decoded(report) is None
    with holding(HeldSecrets(["&abcdefgh"]).as_before):
        decoded = tdarr._report_decoded(report)
    assert decoded is not None
    assert decoded.frames == 4


def test_a_user_name_is_not_noted_in_text_masked_whole_and_is_in_text_masked_in_words() -> None:
    # The whole text is masked, so the user name in it is not shown, and not noted (#300).
    text = "fakeuser01 x&" + "deadbeef" * 5 + NFD_HELD
    held = HeldSecrets(["\u00c5ngstr\u00f6m7", "fakeuser01"], watch=["fakeuser01"])
    with holding(held):
        assert redact(text) == REDACTED
        assert scrub_held(text) == HELD_MARK
        assert tdarr._file_name("/x/" + text) == f"<<untrusted:tdarr.worker.file>>{REDACTED}<</>>"
    assert held.seen == set()
    held = HeldSecrets(["Fake&Key<1>", "fakeuser01"], watch=["fakeuser01"])
    # Main's bound hid this whole, so does the masker, and the name in it is not noted (#300).
    whole = {"q": "fakeuser01 Fake%2526Key%253C1%253E@example.com"}
    assert service._activity_arguments(held, whole) == REDACTED
    assert held.seen == set()
    # Masked in words, the name is found, so it is noted, as where the redactor finds it.
    words = {"q": "fakeuser01 and Fake&Key<1>"}
    assert service._activity_arguments(held, words) == '{"q": "[REDACTED] and [REDACTED]"}'
    assert held.seen == {"fakeuser01"}
    held.seen.clear()
    # Shown, it is noted.
    with holding(held):
        redact("fakeuser01 here")
    assert held.seen == {"fakeuser01"}


def test_a_tdarr_kept_name_is_bounded_as_its_text_shows_it() -> None:
    # The name is longer than a file's text: the cut after a short marker for a long form would
    # reach a word 0.4.1's cut did not.
    form = quote(quote("&" * 20, safe=""), safe="")
    name = form + "".join(f" a{i % 10}@b.io" for i in range(14)) + " NEIGHBOR.mkv"
    held = HeldSecrets(["&" * 20])
    with holding(held):
        shown = common.text("tdarr", "file", tdarr._stored_name("/m/" + name))
    with holding(held.as_before):
        before = common.text("tdarr", "file", tdarr._stored_name("/m/" + name))
    assert before is not None
    assert "NEIGHBOR" not in before
    assert not shows_other(common.unfenced(shown), common.unfenced(before))


def test_a_tdarr_job_fallback_line_is_charged_when_no_line_0_4_1_gave_fits() -> None:
    masked = f"<<untrusted:tdarr.report.line>>{REDACTED}<</>>"
    cost = len(json.dumps(masked)) + 2
    report = _report(f"error: transcode of '{KNWP_PATH}' failed\n")
    name = tdarr.ReportName(name="r", kind="transcode", job_id="j1", started=None)
    budget = [cost + 1]
    with holding(HeldSecrets(["&knwP"])):
        job = tdarr._bounded_job_report(name, report, 5, budget)
    assert job.lines == [masked]
    assert budget == [1]

"""Tdarr's size and time rules, each held by a test of its own before the kind moves to the shared
masker (#333): a node's name, how many jobs a node lists, how many lines of a report are read, how
long each may be, and how long before its deadline ``tdarr_failed`` stops reading reports.

A test here fails when its rule is taken out, which the tests that existed did not: they set the
constants in play, or measured a time by the constant itself."""

from __future__ import annotations

import re
from typing import Any

import anyio
import pytest
from kind_harness import call
from test_kind_tdarr import answers, failed_answers, node, worker

from mcparr.kinds import tdarr as td
from mcparr.kinds.tdarr import TDARR
from mcparr.safety.redact import HeldSecrets, holding

pytestmark = pytest.mark.anyio

FENCED = re.compile(r"\A<<untrusted:[a-z0-9_.]+>>(.*)<</>>\Z", re.DOTALL)
NODES = "/api/v2/get-nodes"


def shown(fenced: str | None) -> str:
    assert fenced is not None
    found = FENCED.match(fenced)
    assert found is not None, fenced
    return found.group(1)


def busy_workers(count: int) -> dict[str, Any]:
    return {f"worker-{n:03d}": worker(_id=f"worker-{n:03d}") for n in range(count)}


async def read_nodes(**fields: Any) -> td.Nodes:
    found = {"node-1": node(_id="node-1", **fields)}
    output, _ = await call(TDARR, "tdarr_nodes", answers(**{NODES: found}))
    assert isinstance(output, td.Nodes)
    return output


async def test_a_node_name_is_cut_at_one_hundred_characters() -> None:
    [found] = (await read_nodes(nodeName="x" * 300)).nodes
    assert shown(found.name) == "x" * 100 + "…[truncated]"


async def test_a_node_name_of_one_hundred_characters_is_not_cut() -> None:
    [found] = (await read_nodes(nodeName="x" * 100)).nodes
    assert shown(found.name) == "x" * 100


async def test_a_node_lists_sixty_four_jobs_and_says_there_are_more() -> None:
    [found] = (await read_nodes(workers=busy_workers(100))).nodes
    assert len(found.jobs) == 64
    assert found.jobs_truncated
    assert found.workers[0].active == 100  # the counts are not cut


async def test_a_node_with_sixty_four_jobs_lists_them_all() -> None:
    [found] = (await read_nodes(workers=busy_workers(64))).nodes
    assert len(found.jobs) == 64
    assert not found.jobs_truncated


def test_a_report_line_is_read_to_2048_characters_and_shown_to_500() -> None:
    # The folders are dropped from what is read; what is shown of it is cut at 500 (#379).
    assert td._lines({"text": "x" * 5000}) == ["x" * 500]
    assert td._lines({"text": "x" * 500}) == ["x" * 500]
    far = "y" * 600 + " /m/Folder/file.mkv"
    assert td._lines({"text": far}) == ["y" * 500]
    answers = td._Report({"text": far})
    answers._fill([0])
    assert answers._answer == ["y" * 600 + " file.mkv"]


def test_a_report_is_read_from_its_last_five_thousand_lines() -> None:
    body = "\n".join(f"line {n}" for n in range(6000))
    lines = td._lines({"text": body})
    assert len(lines) == 5000
    assert lines[0] == "line 1000"
    assert lines[-1] == "line 5999"


def test_a_report_of_five_thousand_lines_is_read_whole() -> None:
    body = "\n".join(f"line {n}" for n in range(5000))
    assert td._lines({"text": body})[0] == "line 0"


async def test_reports_stop_being_read_ten_seconds_before_the_calls_deadline() -> None:
    # With 9 seconds left, the 10 seconds' margin is already gone: every report is counted unread.
    with anyio.move_on_after(9.0):
        short, context = await call(TDARR, "tdarr_failed", failed_answers())
    assert isinstance(short, td.Failed)
    assert [f.error for f in short.files] == [None, None, None]
    assert short.reports_unavailable == 3
    assert not any(r.url.path.startswith("/api/v2/job-reports/") for r in context.sent)


async def test_reports_are_read_when_more_than_ten_seconds_are_left() -> None:
    # 4 seconds more than the margin, which a slow machine needs to get to the reports.
    with anyio.move_on_after(14.0):
        long, _ = await call(TDARR, "tdarr_failed", failed_answers())
    assert isinstance(long, td.Failed)
    assert long.files[0].error is not None
    assert long.reports_unavailable == 0


def _line(text: str, *held: str) -> str:
    """What the tool's report gives for one line, with ``held`` held."""
    with holding(HeldSecrets(held)):
        [found] = td._lines({"text": text})
        return found


@pytest.mark.parametrize(
    ("line", "now"),
    [
        # The value of a header goes to the line's end, with a path in it: the rest of it reads.
        (
            "Failed: Authorization: Bearer fake-token-0000 for /mnt/media/Movies/a.mkv",
            "Failed: Authorization: [REDACTED]",
        ),
        (
            "ffmpeg failed: Cookie: SID=fake0000 for /mnt/media/a.mkv",
            "ffmpeg failed: Cookie: [REDACTED]",
        ),
        # A path before the header has ended where the header begins.
        (
            "/usr/bin/ffmpeg failed: X-Api-Key: fake-key-0000 -i http://nas.example.net/a.mkv",
            "ffmpeg failed: X-Api-Key: [REDACTED]",
        ),
    ],
)
def test_a_secret_that_takes_a_path_with_it_does_not_hide_the_whole_line(
    line: str, now: str
) -> None:
    assert _line(line) == now


@pytest.mark.parametrize(
    ("line", "held"),
    [
        # What is before the value would read as the file's name, and is a part of a folder's:
        # glued to it, and also after a space in the folder's name.
        ("error in /data/Myfake/key-0000/a.mkv", "fake/key-0000"),
        ("error in /data/My fake/key-0000/a.mkv", "fake/key-0000"),
        # The path begins the line.
        ("/data/My fake/key-0000/a.mkv failed", "fake/key-0000"),
        # A drive's colon is before the path's separators, and ends no path.
        ("error in C:\\data\\My fake\\key-0000\\a.mkv", "fake\\key-0000"),
    ],
)
def test_a_value_that_takes_a_separator_inside_a_path_hides_the_whole_line(
    line: str, held: str
) -> None:
    assert _line(line, held) == "[REDACTED]"


@pytest.mark.parametrize(
    ("line", "now"),
    [
        # The value begins the line: nothing is before it.
        ("fake/key-0000 was refused", "[REDACTED] was refused"),
        # A double quote ended the path before it.
        ('copied "/mnt/tv/b.mkv" with fake/key-0000', 'copied "b.mkv" with [REDACTED]'),
    ],
)
def test_a_value_with_a_separator_outside_a_path_goes_alone(line: str, now: str) -> None:
    assert _line(line, "fake/key-0000") == now


@pytest.mark.parametrize(
    ("line", "now"),
    [
        # The value begins the line, or is glued behind "=", a colon or a quote: it begins a
        # value and is no folder's name, so the path after it stays.
        ("fake/key-0000 was refused for /mnt/a.mkv", "[REDACTED] was refused for a.mkv"),
        ("failed token=fake/key-0000 for /mnt/a.mkv", "failed token=[REDACTED] for a.mkv"),
        ("failed token:fake/key-0000 for /mnt/a.mkv", "failed token:[REDACTED] for a.mkv"),
        ('failed token="fake/key-0000" for /mnt/a.mkv', "failed token=[REDACTED] for a.mkv"),
    ],
)
def test_a_value_glued_behind_a_sign_goes_alone_and_the_line_keeps_its_text(
    line: str, now: str
) -> None:
    assert _line(line, "fake/key-0000") == now


def test_a_value_after_a_space_in_a_folder_s_name_hides_the_whole_line() -> None:
    assert _line("/My fake/key-0000 failed /mnt/a.mkv", "fake/key-0000") == "[REDACTED]"


@pytest.mark.parametrize("name", ["192.0.2.20", "ops@example.com", "fake-key-0000"])
def test_a_writer_whose_name_is_hidden_is_taken_out_of_a_line_like_any_other(name: str) -> None:
    line = f"job-1:Node[{name}]:Worker[w1]:Starting on {name}"
    assert _line(line, "fake-key-0000").startswith("Starting on [REDACTED")

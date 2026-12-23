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

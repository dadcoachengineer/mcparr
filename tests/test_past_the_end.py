"""A page asked for past the end of its list says so (#599): one sentence for every tool that
pages by offset, and docker_logs says how many lines the log has."""

from __future__ import annotations

import json
import re
from typing import Any

import pytest
from test_answers_that_fit import specs
from test_kind_docker_logs_and_ports import logs
from test_read_on_every_tool import CASES, PAGE, Case
from test_service import Setup, client, setup, swap  # noqa: F401

from mcparr.kinds.mediabrowser import History as JellyfinHistory
from mcparr.kinds.mediabrowser import Recent
from mcparr.kinds.qbittorrent import Log as QbitLog
from mcparr.kinds.qbittorrent import LogLevel
from mcparr.tools.registry import ToolInput, ToolItem, ToolOutput

pytestmark = pytest.mark.anyio

# Tools that page by offset, return no row past the end, and say nothing of it, and why: their
# rows are matches among what offset counts, or nobody has shown that an empty page is the end.
SILENT: dict[str, str] = {
    "tautulli_history": "plays are matched against a search after paging; its own sentence speaks",
    "openaudible_status": "a status with a log section, not a list",
    "tdarr_missing_video": "files judged by earlier calls; its own sentence speaks",
}


# Tools that say it in a sentence of their own, since what they count is not rows.
OWN = {"qbittorrent_log"}


def far(case: Case) -> dict[str, Any]:
    return {case.size: PAGE, "offset": case.reach(case.count) + 40, **dict(case.fixed)}


@pytest.mark.parametrize(
    "case", [c for c in CASES if not c.cursor and c.tool != "docker_logs"], ids=lambda c: c.tool
)
async def test_every_tool_that_pages_by_offset_says_what_a_page_past_the_end_is(case: Case) -> None:
    arguments = far(case)
    await case.run(case.count, {case.size: PAGE})  # a table that is judged by its first call
    output = await case.run(case.count, dict(arguments))
    model = specs()[case.tool].input_model.model_validate_json(json.dumps(arguments))
    said = output.past_end_note(model)
    returned = getattr(output, "returned", None)
    if returned is None:  # a log is a list of lines, not rows
        returned = len(getattr(output, "lines", [1]))
    if returned != 0:
        # A tool whose page is not a list of rows (a count of monitors) is not asked for one.
        assert said is None
        return
    # No range of rows on the head line of a page with none: "(items 0 to 5000)", "(from 0)".
    head = output.text().splitlines()[0]
    assert not re.search(r"\(items \d+ to \d+\)|\(from \d+\)|\b\d+ to \d+\b", head), head
    cls = type(output)
    if not (cls.counts_offset_rows or cls.empty_page_is_the_end or cls.total_bounds_rows):
        if case.tool in OWN:
            assert said is not None, case.tool
            return
        assert said is None, f"{case.tool}: an empty page may only be a page with no match"
        assert case.tool in SILENT, f"{case.tool}: silent with no reason written down"
        return
    assert said is not None, f"{case.tool}: an empty page past the end says nothing"
    assert f"offset={arguments['offset']}" in said or f"offset {arguments['offset']}" in said
    # One sentence of the end, not two: no sentence of the tool's own names the offset.
    assert not any("offset" in own.lower() for own in output.own_notes()), case.tool
    if cls.counts_offset_rows and isinstance(getattr(output, "total", None), int):
        assert said.endswith(f": the list has {output.total}."), said  # type: ignore[attr-defined]


async def test_the_first_page_and_a_page_with_rows_say_nothing_of_the_end() -> None:
    for case in CASES:
        if case.cursor or case.tool == "docker_logs":
            continue
        asked = {case.size: PAGE, **dict(case.fixed)}
        output = await case.run(case.count, {case.size: PAGE})
        model = specs()[case.tool].input_model.model_validate_json(json.dumps(asked))
        assert output.past_end_note(model) is None, case.tool


# A log's offset stops short of the 2,000 lines Docker is asked for, so no offset is past them.
@pytest.mark.parametrize(
    "case", [c for c in CASES if c.long and c.tool != "docker_logs"], ids=lambda c: c.tool
)
async def test_a_list_longer_than_the_tool_reads_says_that_and_not_that_it_has_ended(
    case: Case,
) -> None:
    """At the end of what ``offset`` reaches the rows are there: the tool's own sentence says so,
    and the sentence for a page past the end of a list is not said besides."""
    assert case.long is not None
    start = case.reach(case.long)
    arguments = {case.size: PAGE, "offset": start, **dict(case.fixed)}
    await case.run(case.long, {case.size: PAGE})
    output = await case.run(case.long, dict(arguments))
    model = specs()[case.tool].input_model.model_validate_json(json.dumps(arguments))
    assert output.past_end_note(model) is None, case.tool
    assert case.rest is not None
    said = "\n".join([output.text(), *output.own_notes()])
    assert case.rest in said, f"{case.tool}: nothing says that the rest cannot be reached"


# --- docker_logs ----------------------------------------------------------------------------


def lines(count: int) -> list[str]:
    return [f"line {n:02d}" for n in range(count)]


async def test_a_log_asked_for_past_its_end_says_how_many_lines_it_has() -> None:
    output, _ = await logs(lines(13), {"offset": 50})
    arguments = specs()["docker_logs"].input_model.model_validate_json(
        json.dumps({"container": "web", "offset": 50})
    )
    assert output.past_end_note(arguments) == (
        "No line is that far back: the log has 13 lines, and offset=50 skips them all."
    )


async def test_the_same_is_said_with_a_search_a_time_and_blank_lines() -> None:
    model = specs()["docker_logs"].input_model
    searched, _ = await logs(lines(13), {"offset": 50, "contains": "line"})
    asked = model.model_validate_json(json.dumps({"container": "web", "offset": 50}))
    assert "the log has 13 lines," in (searched.past_end_note(asked) or "")
    timed, _ = await logs(lines(13), {"offset": 50, "since": "2026-12-24T06:00:00Z"})
    said = timed.past_end_note(asked) or ""
    assert "the log has 13 lines since that time," in said
    mixed, _ = await logs(["", *lines(6), "  ", "", *lines(5)], {"offset": 50})
    assert mixed.past_end_note(asked) == (
        "No line is that far back: the log has 11 lines, not counting 3 blank, "
        "and offset=50 skips them all."
    )


async def test_a_log_page_with_lines_says_nothing_of_the_end() -> None:
    output, _ = await logs(lines(13), {"offset": 5})
    asked = specs()["docker_logs"].input_model.model_validate_json(
        json.dumps({"container": "web", "offset": 5})
    )
    assert output.past_end_note(asked) is None
    assert output.lines_held is None


# --- the answer a client gets ---------------------------------------------------------------


class Row(ToolItem):
    name: str


class Page(ToolInput):
    pages_by = "offset"
    instance: str | None = None
    offset: int = 0


class Rows(ToolOutput):
    items_field = "items"
    empty_page_is_the_end = True
    total: int
    returned: int
    truncated: bool
    items: list[Row]

    def text(self) -> str:
        return f"{self.returned} of {self.total} rows"


async def test_the_sentence_is_in_the_text_and_in_the_notes(setup: Setup) -> None:  # noqa: F811
    async def answer(context: Any, arguments: Any) -> Rows:
        return Rows(total=0, returned=0, truncated=False, items=[])

    swap(setup, "fakearr_status", run=answer, output_model=Rows, input_model=Page)
    async with client(setup) as c:
        result = await c.call_tool("fakearr_status", {"instance": "main", "offset": 9})
    assert not result.is_error
    assert result.structured_content is not None
    said = "No row is at offset=9 or after."
    assert result.structured_content["notes"] == [said]
    assert said in result.content[0].text  # type: ignore[union-attr]


class Scan(ToolOutput):
    items_field = "items"
    empty_page_is_the_end = True
    total: int
    returned: int
    truncated: bool
    next_offset: int | None
    items: list[Row]

    def text(self) -> str:
        return "scan"


def test_an_empty_page_that_is_not_past_the_end_says_nothing_of_it() -> None:
    empty = Rows(total=0, returned=0, truncated=False, items=[])
    assert empty.past_end_note(Page(offset=0)) is None
    # A scan that found no row to show, with more of the log to read: not the end.
    scanning = Scan(total=0, returned=0, truncated=True, next_offset=60, items=[])
    assert scanning.past_end_note(Page(offset=50)) is None
    done = Scan(total=0, returned=0, truncated=False, next_offset=None, items=[])
    assert done.past_end_note(Page(offset=50)) == "No row is at offset=50 or after."


class BoundedRows(Rows):
    empty_page_is_the_end = False
    total_bounds_rows = True


class Matches(Rows):
    empty_page_is_the_end = False


def test_a_tool_whose_rows_are_matches_among_what_offset_counts_says_nothing() -> None:
    matched = Matches(total=10, returned=0, truncated=False, items=[])
    assert matched.past_end_note(Page(offset=5)) is None


# --- what a review found ------------------------------------------------------------------


def test_a_media_server_page_of_entries_all_left_out_is_not_past_the_end() -> None:
    recent = Recent.model_construct(total=0, returned=0, truncated=False, note=None)
    asked = specs()["jellyfin_recent"].input_model.model_validate({"offset": 5})
    assert recent.past_end_note(asked) == "No row is at offset=5 or after."
    left_out = recent.model_copy(update={"note": "1 entry of another kind left out"})
    assert left_out.past_end_note(asked) is None


def test_the_history_of_a_media_server_says_play_for_what_offset_counts_as_log_entries() -> None:
    history = JellyfinHistory.model_construct(
        returned=0, total=0, truncated=False, next_offset=None
    )
    asked = specs()["jellyfin_history"].input_model.model_validate({"offset": 3})
    assert history.past_end_note(asked) == "No play is at offset=3 or after."
    reading_on = history.model_copy(update={"next_offset": 40})
    assert reading_on.past_end_note(asked) is None


def test_a_count_made_without_a_join_makes_only_an_offset_beyond_it_the_end() -> None:
    page = Rows(total=47, returned=0, truncated=False, items=[])
    bounded = BoundedRows.model_validate(page.model_dump())
    assert bounded.past_end_note(Page(offset=47)) == (
        "No row is at offset=47 or after: the app counts 47."
    )
    assert bounded.past_end_note(Page(offset=20)) is None


async def test_a_log_of_qbittorrent_says_how_many_messages_it_has_past_its_end() -> None:
    case = next(c for c in CASES if c.tool == "qbittorrent_log")
    far_off = {case.size: PAGE, "offset": 40, **dict(case.fixed)}
    output = await case.run(case.count, far_off)
    asked = specs()["qbittorrent_log"].input_model.model_validate(far_off)
    said = output.past_end_note(asked)
    assert said is not None
    assert said.startswith("No message is at offset=40 or after: there are ")
    inside = await case.run(case.count, {case.size: PAGE, "offset": 1, **dict(case.fixed)})
    assert inside.past_end_note(asked.model_copy(update={"offset": 1})) is None


def test_a_search_that_found_nothing_inside_the_log_is_not_past_its_end() -> None:
    found_none = QbitLog.model_construct(
        offset=2, lines=[], messages=10, level=LogLevel.WARNING, since=None
    )
    asked = specs()["qbittorrent_log"].input_model.model_validate({"offset": 2})
    assert found_none.past_end_note(asked) is None
    past = found_none.model_copy(update={"offset": 10})
    assert past.past_end_note(asked) == (
        "No message is at offset=10 or after: there are 10 at warning and above."
    )


# An argument can change what an empty page means: a filter the app applies, a search made after
# paging, a time that stops a scan. Each of these asks past the end with one.
WITH_ARGUMENT: list[tuple[str, dict[str, Any]]] = [
    ("sonarr_history", {"series_id": 7}),
    ("sonarr_history", {"event": "grabbed"}),
    ("sonarr_history", {"since": "2020-01-01"}),
    ("radarr_history", {"movie_id": 1}),
    ("radarr_history", {"since": "2020-01-01"}),
    ("lidarr_history", {"artist_id": 1}),
    ("lidarr_history", {"since": "2020-01-01"}),
    ("sonarr_queue", {"series_id": 7}),
    ("sonarr_missing", {"series_id": 7}),
    ("lidarr_missing", {"artist_id": 7}),
    ("seerr_requests", {"filter": "pending"}),
    ("seerr_requests", {"media_type": "movie"}),
    ("seerr_requests", {"tmdb_id": 5}),
    ("tautulli_history", {"media_type": "movie"}),
    ("jellyfin_history", {"item_id": "0123456789abcdef0123456789abcdef"}),
    ("emby_history", {"item_id": "12345"}),
]


@pytest.mark.parametrize("one", WITH_ARGUMENT, ids=lambda o: f"{o[0]} {o[1]}")
async def test_a_page_past_the_end_with_an_argument_says_the_end_once_or_not_at_all(
    one: tuple[str, dict[str, Any]],
) -> None:
    tool, extra = one
    case = next(c for c in CASES if c.tool == tool)
    arguments = {**far(case), **extra}
    await case.run(case.count, {case.size: PAGE})
    output = await case.run(case.count, dict(arguments))
    model = specs()[tool].input_model.model_validate_json(json.dumps(arguments))
    said = [n for n in (output.past_end_note(model), *output.own_notes()) if n]
    head = output.text().splitlines()[0]
    sentences = [n for n in said if "offset" in n.lower()] + (
        [head] if "offset" in head.lower() else []
    )
    assert len(sentences) <= 1, (tool, extra, sentences)
    assert not re.search(r"\b\d+ to \d+\b", head), head


async def test_seerr_says_past_its_end_what_seerr_lists_and_with_tmdb_id_only_beyond_that() -> None:
    case = next(c for c in CASES if c.tool == "seerr_requests")
    model = specs()["seerr_requests"].input_model
    await case.run(case.count, {case.size: PAGE})
    past = await case.run(case.count, {case.size: PAGE, "offset": 50})
    assert past.past_end_note(model.model_validate({"offset": 50})) == (
        "No request is at offset=50 or after: Seerr lists 10."
    )
    # A search reads from the offset on and matches among what it read: an empty page below
    # the total is no end, and an offset past the total is.
    within = await case.run(case.count, {case.size: PAGE, "offset": 5, "tmdb_id": 5})
    assert within.past_end_note(model.model_validate({"offset": 5, "tmdb_id": 5})) is None
    beyond = await case.run(case.count, {case.size: PAGE, "offset": 50, "tmdb_id": 5})
    assert beyond.past_end_note(model.model_validate({"offset": 50, "tmdb_id": 5})) == (
        "No request is at offset=50 or after: Seerr lists 10."
    )

"""Three texts that mislead (#585) and one queue note (#582): what a cut says follows, what a log
says of an empty page, and that a log's places never reach the assistant."""

from __future__ import annotations

import json
from typing import Any, ClassVar

import pytest
from kind_harness import call
from pydantic import Field
from test_kind_arr_reasons import lidarr_row, queue, radarr_row, sonarr_row
from test_read_on import hint_for, logs
from test_service import Setup, client, setup, swap  # noqa: F401

from mcparr.kinds import docker as dk
from mcparr.kinds.lidarr import LIDARR
from mcparr.kinds.radarr import RADARR
from mcparr.kinds.servarr import queue_note
from mcparr.kinds.sonarr import SONARR
from mcparr.tools.fit import cut_note, read_on_note
from mcparr.tools.registry import ToolInput, ToolItem, ToolOutput

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("still_clocks")]


class Page(ToolInput):
    pages_by: ClassVar[str] = "offset"  # type: ignore[assignment]
    offset: int = 0


class Row(ToolItem):
    name: str


class Rows(ToolOutput):
    items_field = "items"
    counts_offset_rows = True
    total: int | None
    returned: int
    truncated: bool
    items: list[Row]
    read_rows: int | None = Field(default=None, exclude_if=lambda v: v is None)

    def reach(self, arguments: ToolInput) -> int | None:
        return self.read_rows

    def text(self) -> str:
        return "rows"


def rows(count: int, total: int | None, **more: Any) -> Rows:
    items = [Row(name=str(n)) for n in range(count)]
    return Rows(total=total, returned=count, truncated=True, items=items, **more)


def note(output: Rows, kept: int, offset: int = 0) -> str:
    return cut_note(output, output.first(kept), Page(offset=offset), "items")


def test_a_cut_says_how_many_follow_in_all_where_the_total_is_known() -> None:
    said = note(rows(100, 885), 37)
    assert said.startswith("63 more items not shown to keep the answer short enough for a client.")
    assert "848 more follow in all." in said


def test_a_cut_past_the_first_page_counts_from_the_offset() -> None:
    assert "828 more follow in all" in note(rows(100, 885), 37, offset=20)


def test_a_cut_says_only_what_offset_can_reach_where_the_list_is_longer_than_read() -> None:
    said = note(rows(100, 740, read_rows=500), 37)
    assert "463 more can be read with `offset`." in said


def test_a_cut_of_an_unknown_total_says_no_number_and_a_page_that_is_all_says_none_more() -> None:
    assert "follow in all" not in note(rows(100, None), 37)
    assert "follow in all" not in note(rows(100, 100), 37)


async def test_a_log_whose_page_is_full_says_what_an_empty_page_would_mean() -> None:
    arguments = {"lines": 100}
    output, _ = await logs([f"line {n}" for n in range(300)], arguments)
    hint = hint_for(output, arguments)
    assert hint == "Ask with offset=100 to read on; an empty page means the log ended."


async def test_a_log_with_contains_says_the_next_page_may_hold_no_match() -> None:
    arguments = {"lines": 50, "contains": "line"}
    output, _ = await logs([f"line {n}" for n in range(300)], arguments)
    hint = hint_for(output, arguments)
    assert hint is not None
    assert hint.endswith("; the next page may hold no match.")


def test_a_page_with_no_row_that_goes_on_says_the_next_may_be_empty() -> None:
    class Scan(ToolOutput):
        items_field = "items"
        total: int
        returned: int
        truncated: bool
        next_offset: int | None
        items: list[Row]

        def text(self) -> str:
            return "scan"

    scan = Scan(total=0, returned=0, truncated=True, next_offset=50, items=[])
    assert (
        read_on_note(scan, Page()) == "Ask with offset=50 to read on; the next page may be empty."
    )
    shown = Scan(total=1, returned=1, truncated=True, next_offset=50, items=[Row(name="a")])
    assert read_on_note(shown, Page()) == "Ask with offset=50 to read on."


async def test_the_places_of_a_log_are_never_in_an_answer(setup: Setup) -> None:  # noqa: F811
    lines = [
        dk.LogLine(time="2026-01-01T00:00:00Z", stream="stdout", text=f"hit {n}") for n in range(3)
    ]

    async def answer(context: Any, arguments: Any) -> dk.Logs:
        return dk.Logs.model_construct(
            instance="main",
            container="web",
            lines=lines,
            truncated=False,
            offset=0,
            lines_wanted=3,
            next_offset=None,
            blank_lines_left_out=0,
            lines_read=3,
            count_reached=True,
            older_lines_unread=False,
            lines_asked=3,
            since=None,
            lines_searched=3,
            older_lines_cut=0,
            looked_back_to=None,
            reach_limited=False,
            places=[2, 1, 0],
        )

    swap(setup, "fakearr_status", run=answer, output_model=dk.Logs)
    async with client(setup) as c:
        result = await c.call_tool("fakearr_status", {"instance": "main"})
    assert not result.is_error
    assert result.structured_content is not None
    assert "places" not in result.structured_content
    assert '"places"' not in result.content[0].text  # type: ignore[union-attr]
    assert json.dumps(result.structured_content).count("hit") == 3


async def test_a_queue_note_does_not_promise_rows_that_the_app_matched_to_nothing() -> None:
    cases = (
        (
            SONARR,
            "sonarr_queue",
            "/api/v3/queue",
            [sonarr_row(7, n) for n in range(1, 6)],
            "series",
        ),
        (RADARR, "radarr_queue", "/api/v3/queue", [radarr_row(n) for n in range(1, 6)], "movie"),
        (
            LIDARR,
            "lidarr_queue",
            "/api/v1/queue",
            [lidarr_row(1, n) for n in range(1, 6)],
            "artist",
        ),
    )
    for kind, name, path, found, owner in cases:
        output, _ = await call(kind, name, {path: queue(found, total=8)}, {"limit": 2, "offset": 4})
        said = output.model_dump()["note"]
        assert said.startswith("MCParr reads the first 5 rows of the queue. The other 3 can be ")
        assert said.endswith(f", except any the app has matched to no {owner}.")


def test_a_queue_with_a_filter_given_still_says_the_rest_cannot_be_reached() -> None:
    said = queue_note("Sonarr", partial=False, read=5, total=8, native="series_id", given=True)
    assert said == "MCParr reads the first 5 rows of the queue. The other 3 cannot be reached."


def test_a_next_offset_that_does_not_move_ahead_leads_nowhere() -> None:
    class Stuck(ToolOutput):
        items_field = "items"
        total: int | None
        returned: int
        truncated: bool
        next_offset: int | None
        items: list[Row]

        def text(self) -> str:
            return "stuck"

    same = Stuck(total=None, returned=1, truncated=True, next_offset=40, items=[Row(name="a")])
    assert same.resume_offset(Page(offset=40)) is None
    assert same.resume_offset(Page(offset=50)) is None
    assert read_on_note(same, Page(offset=40)) is None
    assert same.resume_offset(Page(offset=30)) == 40


def test_a_search_of_older_lines_that_exist_may_still_find_no_match() -> None:
    searching = dk.Logs.model_construct(next_offset=100, older_lines_cut=5, lines_searched=20)
    assert searching.read_on_unsure()
    assert searching.unsure_words() == "the next page may hold no match"
    plain = dk.Logs.model_construct(next_offset=100, older_lines_cut=5, lines_searched=None)
    assert not plain.read_on_unsure()


class Unchecked(Rows):
    counts_offset_rows = False


def test_a_tool_that_has_not_said_its_total_counts_its_offset_rows_says_nothing() -> None:
    page = Unchecked(total=885, returned=100, truncated=True, items=[Row(name="a")] * 100)
    said = cut_note(page, page.first(37), Page(), "items")
    assert "follow in all" not in said
    assert "can be read with" not in said


def test_an_empty_page_since_a_time_means_the_part_since_then_ended() -> None:
    since = dk.Logs.model_construct(
        next_offset=100, older_lines_cut=0, lines_searched=None, since="2026-12-24T06:00:00Z"
    )
    assert since.unsure_words() == "an empty page means no more lines since that time"

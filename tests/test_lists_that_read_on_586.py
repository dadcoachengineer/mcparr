"""The lists of #586 that read on: what each app's own paging and a cut page must get right."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
import test_read_on_every_tool as walks
from kind_harness import DictMemory, call
from test_answers_that_fit import specs
from test_kind_openaudible import install as oa_install
from test_kind_openaudible import record as oa_record
from test_kind_openaudible import run as oa_run
from test_read_on_every_tool import (
    CALIBRE_PAGE,
    CASES,
    book,
    book_feed,
    calibre_recent_run,
    seerr_run,
    tdarr_run,
    token,
)

from mcparr.kinds import openaudible as oa
from mcparr.kinds.calibreweb import CALIBREWEB, MAX_FEED_PAGES
from mcparr.kinds.prowlarr import PROWLARR
from mcparr.kinds.seerr import LOCAL_ACCOUNT, SEERR

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize("case", [c for c in CASES if c.cursor is False], ids=lambda c: c.tool)
async def test_an_answer_asked_for_without_an_offset_does_not_name_one(case: Any) -> None:
    """The offset is in the answer only where one was asked for: a client that never uses it gets
    the answer it had, and the hint."""
    output = await case.run(case.count, {case.size: 3})
    shown = output.model_dump(mode="json")
    assert "offset" not in shown, case.tool


async def test_prowlarr_offsets_that_are_no_multiple_of_the_page_skip_and_repeat_nothing() -> None:
    rows = [
        {"id": n + 1, "eventType": "indexerQuery", "date": "2026-12-20T10:00:00Z",
         "indexerId": 1, "successful": True, "data": {"query": token(n)}}
        for n in range(23)
    ]  # fmt: skip
    asked: list[tuple[int, int]] = []

    def serve(request: httpx.Request) -> httpx.Response:
        page, size = int(request.url.params["page"]), int(request.url.params["pageSize"])
        asked.append((page, size))
        return httpx.Response(
            200, json={"totalRecords": 23, "records": rows[(page - 1) * size : page * size]}
        )

    answers = {"/api/v1/history": serve, "/api/v1/indexer": []}
    for limit in (4, 5):
        for offset in range(0, 25):
            asked.clear()
            output, _ = await call(
                PROWLARR, "prowlarr_history", answers, {"limit": limit, "offset": offset}
            )
            got = walks.keys_in(output, r"Zq(\d{4})")
            assert got == list(range(offset, min(offset + limit, 23))), (limit, offset)
            assert all(size == limit for _, size in asked), asked
            assert len(asked) <= 2


async def test_prowlarr_total_and_truncated_follow_the_filter_and_the_offset() -> None:
    def serve(request: httpx.Request) -> httpx.Response:
        assert request.url.params["eventType"] == "2"
        return httpx.Response(200, json={"totalRecords": 7, "records": []})

    answers = {"/api/v1/history": serve, "/api/v1/indexer": []}
    output, _ = await call(
        PROWLARR, "prowlarr_history", answers, {"event": "indexerQuery", "limit": 5, "offset": 20}
    )
    assert (output.total, output.returned, output.truncated) == (7, 0, False)  # type: ignore[attr-defined]


async def test_calibre_web_is_asked_only_for_what_the_page_needs_and_only_at_whole_pages() -> None:
    walks.CALIBRE_ASKED.clear()
    # Rows 0 to 2 are on the first page: the first page is all it takes.
    output = await calibre_recent_run(20, {"limit": 3})
    assert walks.CALIBRE_ASKED == [0]
    assert (output.returned, output.truncated, output.total) == (3, True, None)  # type: ignore[attr-defined]
    # Rows 9 to 11 are on the second page: the first page tells its size, then only the second.
    walks.CALIBRE_ASKED.clear()
    output = await calibre_recent_run(20, {"limit": 3, "offset": 9})
    assert walks.CALIBRE_ASKED == [0, CALIBRE_PAGE]
    assert walks.keys_in(output) == [9, 10, 11]
    # Rows 5 to 9 are on the first two pages, which are read.
    walks.CALIBRE_ASKED.clear()
    output = await calibre_recent_run(20, {"limit": 5, "offset": 5})
    assert walks.CALIBRE_ASKED == [0, CALIBRE_PAGE]
    assert walks.keys_in(output) == [5, 6, 7, 8, 9]
    # The last page names its end, and a page past it holds nothing and claims no total.
    walks.CALIBRE_ASKED.clear()
    output = await calibre_recent_run(20, {"limit": 10, "offset": 14})
    assert walks.keys_in(output) == [14, 15, 16, 17, 18, 19]
    assert (output.total, output.truncated) == (20, False)  # type: ignore[attr-defined]
    past = await calibre_recent_run(20, {"limit": 5, "offset": 28})
    assert (past.returned, past.total, past.truncated) == (0, None, False)  # type: ignore[attr-defined]


async def test_calibre_web_sends_no_more_requests_than_a_small_page_size_calls_for() -> None:
    sent: list[int] = []
    rows = [book(n) for n in range(100)]

    def serve(request: httpx.Request) -> httpx.Response:
        offset = int(request.url.params.get("offset", "0"))
        sent.append(offset)
        return httpx.Response(200, content=book_feed(rows, offset, 2))

    answered = {"/opds/stats": {"books": 100, "authors": 1, "categories": 1, "series": 1}}
    output, _ = await call(
        CALIBREWEB, "calibreweb_recent", {**answered, "/opds/new": serve}, {"limit": 100}
    )
    assert len(sent) == 1 + MAX_FEED_PAGES - 1 or len(sent) <= MAX_FEED_PAGES + 1
    assert output.truncated  # type: ignore[attr-defined]
    assert output.returned == len(sent) * 2  # type: ignore[attr-defined]
    assert output.model_dump()["total"] is None


async def test_a_local_seerr_account_is_said_to_have_no_person_code_and_how_to_get_one() -> None:
    output = await seerr_run(False)(3, {"limit": 3})
    assert LOCAL_ACCOUNT in output.own_notes()
    assert LOCAL_ACCOUNT in output.text()
    assert all(r.person is None for r in output.requests)  # type: ignore[attr-defined]
    assert "Ann" not in LOCAL_ACCOUNT


async def test_no_sentence_about_local_accounts_when_every_requester_has_one() -> None:
    rows = [
        {"id": 1, "type": "movie", "status": 2, "media": {"tmdbId": 1},
         "requestedBy": {"displayName": "Ann", "userType": 1, "plexId": 4242}}
    ]  # fmt: skip
    answers = {"/api/v1/request": {"pageInfo": {"results": 1}, "results": rows}}
    output, _ = await call(SEERR, "seerr_requests", answers)
    assert output.own_notes() == []
    assert output.requests[0].person is not None  # type: ignore[attr-defined]


async def test_a_tmdb_search_reads_on_past_the_requests_it_has_read_and_says_where() -> None:
    first = await seerr_run(True)(600, {"limit": 3, "tmdb_id": 7})
    # 250 requests were read; the page shows the first three matches, so reading on starts after
    # the third match, which is request 4 (0, 2, 4), not after 3 requests.
    assert first.searched == 250  # type: ignore[attr-defined]
    assert first.next_offset == 5  # type: ignore[attr-defined]
    later = await seerr_run(True)(600, {"limit": 200, "tmdb_id": 7, "offset": 250})
    assert later.next_offset == 500  # type: ignore[attr-defined]
    assert later.returned == 125  # type: ignore[attr-defined]
    last = await seerr_run(True)(600, {"limit": 200, "tmdb_id": 7, "offset": 500})
    assert (last.next_offset, last.truncated, last.total) == (None, False, 600)  # type: ignore[attr-defined]


async def test_seerr_without_a_search_names_the_offset_of_its_own_next_page() -> None:
    output = await seerr_run(False)(10, {"limit": 4, "offset": 4})
    assert (output.total, output.truncated, output.next_offset) == (10, True, 8)  # type: ignore[attr-defined]
    end = await seerr_run(False)(10, {"limit": 4, "offset": 8})
    assert (end.returned, end.truncated, end.next_offset) == (2, False, None)  # type: ignore[attr-defined]


async def test_openaudible_says_when_the_log_was_read_only_from_its_end(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    records = "".join(
        oa_record(n, n, "AudibleGUI", "idle", "x", level="WARNING") for n in range(40)
    )
    monkeypatch.setattr(oa, "TAIL_BYTES", 2_000)
    status, log = oa_install(tmp_path, walks.oa_header() + records)
    output = await oa_run(status, log, limit=5)
    assert output.log_cut is True
    assert output.events_read < 40
    assert any("older events are not reached" in note for note in output.own_notes())
    # What is read can be paged to its end, and no further.
    last = await oa_run(status, log, limit=100, offset=output.events_read - 1)
    assert (last.returned, last.truncated) == (1, False)
    beyond = await oa_run(status, log, limit=5, offset=output.events_read)
    assert (beyond.returned, beyond.truncated) == (0, False)


async def test_tdarr_pages_after_the_first_read_what_is_judged_and_ask_the_table_nothing() -> None:
    first = await tdarr_run(10, {"limit": 3})
    assert first.scan_complete is True  # type: ignore[attr-defined]
    world, _ = walks.TDARR_WORLDS[10]
    world.pages.clear()
    world.lookups.clear()
    second = await tdarr_run(10, {"limit": 3, "offset": 3})
    assert world.pages == []
    assert second.returned == 3  # type: ignore[attr-defined]
    assert second.total_suspects == 10  # type: ignore[attr-defined]
    assert any("Nothing new is judged" in n for n in second.own_notes())
    # Only the suspects of this page are looked up.
    assert len(world.lookups) == 3


async def test_a_suspect_tdarr_has_dropped_does_not_move_the_next_page() -> None:
    first = await tdarr_run(10, {"limit": 3})
    world, memory = walks.TDARR_WORLDS[10]
    assert isinstance(memory, DictMemory)
    del world.rows[1]  # the second suspect leaves Tdarr
    page = await tdarr_run(10, {"limit": 3, "offset": 0})
    assert (
        page.model_dump()["suspects"][0]["footprint_id"]
        == first.model_dump()["suspects"][0]["footprint_id"]
    )
    seen = [s["footprint_id"] for s in page.model_dump()["suspects"]]
    nxt = await tdarr_run(10, {"limit": 3, "offset": len(seen)})
    after = [s["footprint_id"] for s in nxt.model_dump()["suspects"]]
    assert not set(seen) & set(after)
    assert "fp-0001" not in seen + after
    assert after[0] == "fp-0004"


async def test_nzbget_messages_name_no_next_page_past_the_last_entry_it_reads() -> None:
    from mcparr.tools.fit import read_on_note

    spec = specs()["nzbget_messages"]
    arguments = spec.input_model.model_validate_json('{"limit": 100, "offset": 900}')
    output = await walks.nzbget_messages_run(1_200, {"limit": 100, "offset": 900})
    # 1000 of the 1200 are read: this page ends at the last of them, and nothing follows.
    assert (output.returned, output.truncated) == (100, True)  # type: ignore[attr-defined]
    assert read_on_note(output, arguments) is None
    short = spec.input_model.model_validate_json('{"limit": 100, "offset": 800}')
    again = await walks.nzbget_messages_run(1_200, {"limit": 100, "offset": 800})
    assert (
        read_on_note(again, short) == "Ask with offset=900 to read on; the next page may be empty."
    )


_MINE = {
    "autobrr_filters", "bazarr_wanted", "bazarr_history", "prowlarr_history", "calibreweb_recent",
    "calibreweb_find", "calibreweb_ingest", "nzbget_messages", "openaudible_status",
    "maintainerr_collections", "maintainerr_pending", "seerr_requests", "tdarr_missing_video",
}  # fmt: skip
_PAST = [c for c in CASES if c.cursor is False and c.tool in _MINE]


@pytest.mark.parametrize("case", _PAST, ids=lambda c: c.tool + str(c.fixed))
async def test_far_past_the_end_there_is_no_row_no_hint_and_the_same_total(case: Any) -> None:
    """Asked from 9000, every tool changed here has nothing to show, says nothing to read on, and
    where it has a total, it is the list's own."""
    arguments = {case.size: 3, "offset": 9000}
    if case.tool == "tdarr_missing_video":
        await case.run(case.count, {case.size: 3})  # the first page judges the files
    output = await case.run(case.count, arguments)
    shown = output.model_dump(mode="json")
    assert shown.get("returned", 0) == 0, case.tool
    assert not shown.get("truncated", False), case.tool
    assert "next_offset" not in shown, case.tool
    total = shown.get("total")
    assert total is None or total == case.count or case.tool == "nzbget_messages", (
        case.tool,
        total,
    )

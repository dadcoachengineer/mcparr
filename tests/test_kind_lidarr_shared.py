"""Lidarr over what it shares with Sonarr and Radarr (``kinds/servarr.py``): the queue's counts, the
history's sort check, the missing list's filters, storage, the app's own warnings and the error
classes. Each test runs the Lidarr tool, so a Lidarr-only difference (its v1 routes, album and
artist ids, artist rows that are absent for an unknown download) is what is under test."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from kind_harness import call, dumped, tool
from pydantic import ValidationError
from test_kind_lidarr import ALBUM, ARTIST, history_row, missing_rows, paged

from mcparr import reasons
from mcparr.kinds.lidarr import LIDARR, REQUESTS
from mcparr.kinds.servarr import read_warnings
from mcparr.tools.registry import BadArguments, TooLarge, UnexpectedAnswer

pytestmark = pytest.mark.anyio


def rows_of(count: int, unknown: set[int] = frozenset()) -> list[dict[str, Any]]:  # type: ignore[assignment]
    return [
        {"id": n, "title": f"Release {n}", "status": "queued"}
        if n in unknown
        else {"id": n, "title": f"Release {n}", "status": "queued", "artistId": 7, "artist": ARTIST}
        for n in range(count)
    ]


# --- the queue: one request, with known and unknown counted ------------------------------------


async def test_queue_is_one_request_of_500_rows_and_counts_known_and_unknown() -> None:
    answer = {"totalRecords": 5, "records": rows_of(5, unknown={1, 3})}
    output, context = await call(LIDARR, "lidarr_queue", {"/api/v1/queue": answer}, {"limit": 2})
    [sent] = context.sent
    assert sent.url.params["pageSize"] == "500"
    assert sent.url.params["includeUnknownArtistItems"] == "true"
    data = output.model_dump()
    assert (data["total"], data["returned"], data["truncated"]) == (5, 2, True)
    assert (data["known_total"], data["unknown_total"]) == (3, 2)
    assert "3 known to Lidarr, 2 not recognized by it" in output.text()


async def test_queue_with_none_unknown_says_nothing_of_them() -> None:
    answer = {"totalRecords": 2, "records": rows_of(2)}
    output, _ = await call(LIDARR, "lidarr_queue", {"/api/v1/queue": answer})
    data = output.model_dump()
    assert (data["known_total"], data["unknown_total"]) == (2, 0)
    assert "not recognized" not in output.text()


async def test_queue_past_500_rows_is_not_counted() -> None:
    answer = {"totalRecords": 900, "records": rows_of(500, unknown={0})}
    output, _ = await call(LIDARR, "lidarr_queue", {"/api/v1/queue": answer}, {"limit": 5})
    data = output.model_dump()
    assert (data["total"], data["known_total"], data["unknown_total"]) == (900, None, None)
    assert "not counted: more than 500 rows are queued" in output.text()


async def test_an_empty_queue_is_zero_known_and_zero_unknown() -> None:
    output, _ = await call(
        LIDARR, "lidarr_queue", {"/api/v1/queue": {"totalRecords": 0, "records": []}}
    )
    data = output.model_dump()
    assert (data["total"], data["known_total"], data["unknown_total"]) == (0, 0, 0)


# --- history: the sort check, the artist filter, ids and totals --------------------------------


def sorted_page(key: str, direction: str, rows: list[dict[str, Any]]) -> Any:
    def answer(request: httpx.Request) -> httpx.Response:
        body = {"sortKey": key, "sortDirection": direction, "totalRecords": 3, "records": rows}
        return httpx.Response(200, json=body)

    return answer


async def test_history_that_says_it_came_sorted_by_date_descending_is_read() -> None:
    rows = [history_row(3), history_row(2), history_row(1)]
    answer = sorted_page("date", "descending", rows)
    output, _ = await call(LIDARR, "lidarr_history", {"/api/v1/history": answer})
    assert output.model_dump()["returned"] == 3


@pytest.mark.parametrize(
    ("key", "direction"), [("sourceTitle", "descending"), ("date", "ascending"), ("date", None)]
)
async def test_history_sorted_another_way_is_refused(key: str, direction: str | None) -> None:
    rows = [history_row(3), history_row(2), history_row(1)]
    body: dict[str, Any] = {"sortKey": key, "totalRecords": 3, "records": rows}
    if direction is not None:
        body["sortDirection"] = direction
    with pytest.raises(UnexpectedAnswer) as refused:
        await call(LIDARR, "lidarr_history", {"/api/v1/history": body})
    assert reasons.of(refused.value) == "unexpected answer"
    assert "did not come sorted by date, descending" in str(refused.value)


async def test_history_that_says_nothing_of_its_sort_is_read_by_its_dates() -> None:
    oldest_first = {"totalRecords": 2, "records": [history_row(1), history_row(2)]}
    with pytest.raises(UnexpectedAnswer):
        await call(LIDARR, "lidarr_history", {"/api/v1/history": oldest_first})
    one_row = {"totalRecords": 1, "records": [history_row(1)]}
    output, _ = await call(LIDARR, "lidarr_history", {"/api/v1/history": one_row})
    assert output.model_dump()["order_unproven"] is True
    assert "without proof" in output.text()
    proven = {"totalRecords": 2, "records": [history_row(2), history_row(1)]}
    output, _ = await call(LIDARR, "lidarr_history", {"/api/v1/history": proven})
    assert "order_unproven" not in output.model_dump(exclude_defaults=True)


async def test_history_for_an_artist_that_comes_back_for_another_is_not_believed() -> None:
    rows = [history_row(2, artist_id=7), history_row(1, artist_id=8)]
    body = {"totalRecords": 2, "records": rows}
    with pytest.raises(UnexpectedAnswer) as refused:
        await call(LIDARR, "lidarr_history", {"/api/v1/history": body}, {"artist_id": 7})
    assert "did not filter its history by artist" in str(refused.value)
    ok = {"totalRecords": 1, "records": [history_row(2, artist_id=7)]}
    output, context = await call(
        LIDARR, "lidarr_history", {"/api/v1/history": ok}, {"artist_id": 7}
    )
    assert context.sent[0].url.params["artistIds"] == "7"
    assert output.model_dump()["returned"] == 1


async def test_history_text_names_the_range_past_the_first_page() -> None:
    rows = [history_row(n) for n in range(300, 0, -1)]
    output, _ = await call(
        LIDARR, "lidarr_history", {"/api/v1/history": paged(rows)}, {"limit": 50, "offset": 100}
    )
    assert "(items 101 to 150)" in output.text()
    data = output.model_dump()
    assert (data["total"], data["offset"], data["truncated"]) == (300, 100, True)


async def test_history_past_the_end_says_so_in_words() -> None:
    rows = [history_row(n) for n in range(10, 0, -1)]
    output, _ = await call(
        LIDARR,
        "lidarr_history",
        {"/api/v1/history": paged(rows)},
        {"limit": 50, "offset": 100, "since": "2026-01-01"},
    )
    assert "nothing at offset 100" in output.text()


# --- missing: paging, and filters by artist id or name over every page -------------------------


def with_artists(count: int) -> list[dict[str, Any]]:
    """Albums of two artists: an even id is Even Artist's, an odd one is Odd Artist's."""
    rows = missing_rows(count)
    for row in rows:
        odd = row["id"] % 2
        row["artistId"] = 100 + odd
        row["artist"] = {
            "id": 100 + odd,
            "artistName": "Odd Artist" if odd else "Even Artist",
            "sortName": "artist, odd" if odd else "artist, even",
        }
    return rows


def pages_of(rows: list[dict[str, Any]]) -> Any:
    def answer(request: httpx.Request) -> httpx.Response:
        size, page = int(request.url.params["pageSize"]), int(request.url.params["page"])
        window = rows[(page - 1) * size : page * size]
        return httpx.Response(200, json={"totalRecords": len(rows), "records": window})

    return answer


async def test_missing_by_artist_id_reads_every_page_of_500_and_filters_here() -> None:
    answer = {"/api/v1/wanted/missing": pages_of(with_artists(1200))}
    output, context = await call(
        LIDARR, "lidarr_missing", answer, {"artist_id": 101, "limit": 5, "offset": 10}
    )
    assert [r.url.params["pageSize"] for r in context.sent] == ["500", "500", "500"]
    assert [r.url.params["page"] for r in context.sent] == ["1", "2", "3"]
    data = output.model_dump()
    assert (data["total"], data["returned"], data["truncated"], data["offset"]) == (
        600,
        5,
        True,
        10,
    )
    assert [i["item"]["album_id"] for i in data["items"]] == [21, 23, 25, 27, 29]
    assert "(items 11 to 15)" in output.text()


async def test_missing_by_name_matches_the_artists_name_or_sort_name_and_ignores_case() -> None:
    answer = {"/api/v1/wanted/missing": pages_of(with_artists(40))}
    output, _ = await call(LIDARR, "lidarr_missing", answer, {"name": "ODD arti"})
    assert output.model_dump()["total"] == 20
    output, _ = await call(LIDARR, "lidarr_missing", answer, {"name": "artist, even"})
    assert output.model_dump()["total"] == 20
    output, _ = await call(LIDARR, "lidarr_missing", answer, {"name": "nobody"})
    assert output.model_dump()["total"] == 0
    assert "none match, or nothing is missing" in output.text()


async def test_missing_by_artist_id_and_name_must_both_match() -> None:
    answer = {"/api/v1/wanted/missing": pages_of(with_artists(40))}
    output, _ = await call(LIDARR, "lidarr_missing", answer, {"artist_id": 100, "name": "odd"})
    assert output.model_dump()["total"] == 0


async def test_missing_with_a_filter_counts_an_album_seen_on_two_pages_once() -> None:
    rows = with_artists(10)
    shifted = [rows[0], *rows]  # the list moved between two reads: album 0 comes twice

    def answer(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        window = shifted[:500] if page == 1 else []
        return httpx.Response(200, json={"totalRecords": 11, "records": window})

    output, _ = await call(
        LIDARR, "lidarr_missing", {"/api/v1/wanted/missing": answer}, {"name": "even"}
    )
    assert output.model_dump()["total"] == 5


async def test_missing_too_long_to_filter_is_refused_after_one_request() -> None:
    body = {"totalRecords": 10_001, "records": with_artists(500)}
    with pytest.raises(TooLarge) as refused:
        await call(LIDARR, "lidarr_missing", {"/api/v1/wanted/missing": body}, {"name": "even"})
    assert reasons.of(refused.value) == "too large"


async def test_missing_name_of_marks_alone_is_a_bad_argument() -> None:
    body = {"totalRecords": 0, "records": []}
    with pytest.raises(BadArguments) as refused:
        await call(LIDARR, "lidarr_missing", {"/api/v1/wanted/missing": body}, {"name": "  "})
    assert reasons.of(refused.value) == "bad arguments"


# --- storage: Lidarr's own answers ---------------------------------------------------------------

TB = 1_000_000_000_000
DISKS = [
    {"path": "/", "label": "", "freeSpace": 100 * 10**9, "totalSpace": 500 * 10**9},
    {"path": "/music", "label": "", "freeSpace": 2 * TB, "totalSpace": 10 * TB},
    {"path": "/mnt/share", "label": "", "freeSpace": 7 * TB, "totalSpace": 8 * TB},
]
ROOTS = [
    {
        "id": 1,
        "name": "Music",
        "path": "/music/library",
        "accessible": True,
        "freeSpace": 2 * TB,
        "totalSpace": 10 * TB,
        "defaultQualityProfileId": 1,
        "defaultTags": [],
    },
    {
        "id": 2,
        "name": "Share",
        "path": "/mnt/share/audio",
        "accessible": True,
        "freeSpace": 7 * TB,
        "totalSpace": 8 * TB,
    },
]


async def test_storage_reads_the_two_v1_routes_and_leads_with_the_root_folders_free_space() -> None:
    answers = {"/api/v1/diskspace": DISKS, "/api/v1/rootfolder": ROOTS}
    output, context = await call(LIDARR, "lidarr_storage", answers)
    assert sorted((r.method, r.url.path) for r in context.sent) == [
        ("GET", "/api/v1/diskspace"),
        ("GET", "/api/v1/rootfolder"),
    ]
    first = output.text().splitlines()[0]
    assert first.startswith("main: root folder 1 has 1.8 TiB free (80.0% used of 9.1 TiB)")
    assert first.index("root folder 1") < first.index("root folder 2")
    data = output.model_dump()
    # A network share Lidarr lists is a disk here, and the root folder on it is placed on it.
    assert [(r["id"], r["disk"]) for r in data["root_folders"]] == [(1, 2), (2, 3)]
    body = dumped(output)
    assert "defaultQualityProfileId" not in body
    assert "Share" not in body


async def test_storage_gives_a_root_folders_own_size_though_it_is_on_no_listed_disk() -> None:
    answers = {"/api/v1/diskspace": DISKS[:1], "/api/v1/rootfolder": ROOTS[:1]}
    output, _ = await call(LIDARR, "lidarr_storage", answers)
    assert "root folder 1 has 1.8 TiB free (80.0% used of 9.1 TiB)" in output.text()
    [folder] = output.model_dump()["root_folders"]
    assert (folder["size_bytes"], folder["used_percent"], folder["size"]) == (
        10 * TB,
        80.0,
        "9.1 TiB",
    )


async def test_storage_without_a_root_folder_total_still_says_its_size_is_not_known() -> None:
    bare = [{k: v for k, v in ROOTS[0].items() if k != "totalSpace"}]
    answers = {"/api/v1/diskspace": DISKS[:1], "/api/v1/rootfolder": bare}
    output, _ = await call(LIDARR, "lidarr_storage", answers)
    assert "root folder 1 has 1.8 TiB free, its size is not known" in output.text()
    assert "none of the disks Lidarr lists" in output.text()
    assert "size_bytes" not in output.model_dump()["root_folders"][0]


async def test_storage_names_a_root_folder_that_did_not_answer_first() -> None:
    slow = {"id": 3, "path": "/gone", "accessible": False, "freeSpace": None}
    answers = {"/api/v1/diskspace": DISKS, "/api/v1/rootfolder": [*ROOTS, slow]}
    output, _ = await call(LIDARR, "lidarr_storage", answers)
    first = output.text().splitlines()[0]
    assert first.startswith("main: root folder 3: not accessible, or no answer in time;")


async def test_storage_paths_are_masked_like_any_text_from_outside() -> None:
    answers = {"/api/v1/diskspace": DISKS, "/api/v1/rootfolder": ROOTS}
    output, _ = await call(LIDARR, "lidarr_storage", answers)
    assert "<<untrusted:lidarr.rootfolder.path>>/music/library<</>>" in dumped(output)


async def test_storage_with_a_wrong_shape_is_a_tool_error() -> None:
    with pytest.raises(UnexpectedAnswer):
        await call(LIDARR, "lidarr_storage", {"/api/v1/diskspace": {}, "/api/v1/rootfolder": []})


def test_the_storage_requests_are_these_two_reads_and_no_more() -> None:
    by_name = {r.name: r for r in REQUESTS.rules}
    assert (by_name["diskspace"].method, by_name["diskspace"].path) == ("GET", "/api/v1/diskspace")
    assert (by_name["rootfolder"].method, by_name["rootfolder"].path) == (
        "GET",
        "/api/v1/rootfolder",
    )
    assert not by_name["diskspace"].free_query
    assert not by_name["rootfolder"].free_query


# --- the app's own warnings, and the error classes ---------------------------------------------


def test_lidarr_reports_its_own_warnings_as_sonarr_does() -> None:
    assert LIDARR.warnings is read_warnings
    assert LIDARR.warning_requests == ("health",)
    assert LIDARR.warnings_tool == "lidarr_status"
    assert LIDARR.probe_requests == ("status",)
    assert {r.name for r in REQUESTS.rules} >= {"health", "status"}


async def test_an_item_name_of_marks_alone_is_a_bad_argument_not_an_internal_error() -> None:
    with pytest.raises(BadArguments) as refused:
        await call(LIDARR, "lidarr_item", {"/api/v1/artist": []}, {"name": "  "})
    assert reasons.of(refused.value) == "bad arguments"


async def test_an_answer_of_the_wrong_shape_is_an_unexpected_answer() -> None:
    with pytest.raises(UnexpectedAnswer) as refused:
        await call(LIDARR, "lidarr_queue", {"/api/v1/queue": ["not", "a", "page"]})
    assert reasons.of(refused.value) == "unexpected answer"


async def test_a_queue_row_is_unknown_only_with_neither_artist_nor_artist_id() -> None:
    rows = [
        {"id": 1, "title": "Neither", "status": "queued"},
        {"id": 2, "title": "Id only", "status": "queued", "artistId": 7},
        {"id": 3, "title": "Artist only", "status": "queued", "artist": ARTIST},
        {"id": 4, "title": "Both", "status": "queued", "artistId": 7, "artist": ARTIST},
    ]
    answer = {"totalRecords": 4, "records": rows}
    output, _ = await call(LIDARR, "lidarr_queue", {"/api/v1/queue": answer})
    data = output.model_dump()
    assert [r["unknown"] for r in data["items"]] == [True, False, False, False]
    assert (data["known_total"], data["unknown_total"]) == (3, 1)


async def test_a_history_page_is_at_most_250_events() -> None:
    rows = [history_row(n) for n in range(300, 0, -1)]
    output, context = await call(
        LIDARR, "lidarr_history", {"/api/v1/history": paged(rows)}, {"limit": 250}
    )
    assert context.sent[0].url.params["pageSize"] == "250"
    assert output.model_dump()["returned"] == 250
    with pytest.raises(ValidationError):
        tool(LIDARR, "lidarr_history").input_model.model_validate({"limit": 251})


async def test_a_filtered_missing_list_shows_the_same_albums_as_an_unfiltered_one() -> None:
    answer = {"/api/v1/wanted/missing": pages_of(with_artists(20))}
    plain, _ = await call(LIDARR, "lidarr_missing", answer, {"limit": 100})
    filtered, _ = await call(LIDARR, "lidarr_missing", answer, {"limit": 100, "name": "artist"})
    assert filtered.model_dump()["items"] == plain.model_dump()["items"]
    assert filtered.model_dump()["total"] == 20


async def test_an_artists_albums_are_read_as_they_arrive_and_cut_to_fifty() -> None:
    albums = [
        {**ALBUM, "id": n, "releaseDate": f"{1900 + n // 12}-{1 + n % 12:02d}-01T00:00:00Z"}
        for n in range(1, 2001)
    ]
    output, context = await call(
        LIDARR,
        "lidarr_item",
        {"/api/v1/artist/7": ARTIST, "/api/v1/album": albums},
        {"id": 7, "albums": True},
    )
    [artist] = output.model_dump()["items"]
    assert artist["album_list_total"] == 2000
    assert len(artist["album_list"]) == 50
    assert dict(context.sent[1].url.params) == {"artistId": "7"}

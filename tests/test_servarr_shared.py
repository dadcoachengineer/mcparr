"""What the Servarr kinds share for paging by offset and for reads that answer a whole list."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from mcparr import reasons
from mcparr.kinds.servarr import (
    MAX_OFFSET,
    MAX_SCAN,
    SCAN_PAGE,
    Disk,
    OffsetInput,
    RootFolder,
    SinceInput,
    Storage,
    _holds,
    _sized,
    _space,
    filtered_window,
    history_window,
    moment,
    read_window,
    readable,
    records_sorted,
    shown_range,
)
from mcparr.tools.registry import TooLarge, ToolError, UnexpectedAnswer

pytestmark = pytest.mark.anyio

ALL = [{"id": n} for n in range(1, 24)]


class Pages:
    """A list of 23 records the way an app pages it: by page number and size."""

    def __init__(self) -> None:
        self.asked: list[tuple[int, int]] = []

    async def fetch(self, page: int, size: int) -> tuple[list[dict[str, Any]], int]:
        self.asked.append((page, size))
        return ALL[(page - 1) * size : page * size], len(ALL)


@pytest.mark.parametrize(
    ("offset", "limit", "ids", "requests"),
    [
        (0, 10, list(range(1, 11)), 1),
        (10, 10, list(range(11, 21)), 1),
        (20, 10, [21, 22, 23], 1),
        (25, 10, [], 1),
        (5, 10, list(range(6, 16)), 2),
        (15, 10, list(range(16, 24)), 2),
        (22, 10, [23], 1),
    ],
)
async def test_a_window_is_the_records_from_the_offset(
    offset: int, limit: int, ids: list[int], requests: int
) -> None:
    pages = Pages()
    items, total = await read_window(pages.fetch, offset, limit)
    assert [item["id"] for item in items] == ids
    assert total == 23
    assert len(pages.asked) == requests
    assert all(size == limit for _, size in pages.asked)


async def test_pages_of_every_size_walk_the_list_without_a_gap_or_a_repeat() -> None:
    for limit in (1, 3, 7, 10, 23, 40):
        seen: list[int] = []
        while True:
            items, total = await read_window(Pages().fetch, len(seen), limit)
            if not items:
                break
            seen += [item["id"] for item in items]
        assert seen == list(range(1, 24)), limit
        assert total == 23


def test_offset_input_is_bounded_and_defaults_to_the_first_page() -> None:
    assert OffsetInput.model_validate({}).offset == 0
    assert OffsetInput.model_validate({"offset": MAX_OFFSET}).offset == MAX_OFFSET
    for bad in (-1, MAX_OFFSET + 1, "1", 1.5):
        with pytest.raises(ValidationError):
            OffsetInput.model_validate_json(f'{{"offset": {bad!r}}}'.replace("'", '"'))


@pytest.mark.parametrize(
    ("given", "kept"),
    [
        ("2026-12-01", "2026-12-01T00:00:00Z"),
        ("2026-12-01T08:30:00Z", "2026-12-01T08:30:00Z"),
        ("2026-12-01T08:30:00", "2026-12-01T08:30:00Z"),
        ("2026-12-01T10:30:00+02:00", "2026-12-01T08:30:00Z"),
    ],
)
def test_since_is_read_as_an_iso_time_in_utc(given: str, kept: str) -> None:
    assert SinceInput.model_validate({"since": given}).since == kept


@pytest.mark.parametrize(
    "bad", ["yesterday", "", "12/01/2026", "2026-13-40", "x" * 41, "2026-12-01\n", "2026-12-01;ls"]
)
def test_since_refuses_what_is_not_a_time(bad: str) -> None:
    with pytest.raises(ValidationError):
        SinceInput.model_validate({"since": bad})


def test_since_has_the_pattern_a_string_argument_needs() -> None:
    schema = SinceInput.model_json_schema()["properties"]["since"]["anyOf"][0]
    assert schema["maxLength"] == 40
    assert schema["pattern"].startswith("^")


def test_since_may_be_left_out() -> None:
    assert SinceInput.model_validate({}).since is None


def test_moment_is_a_datetime_in_utc_or_none() -> None:
    assert moment("2026-12-01T08:30:00+02:00") == datetime(2026, 12, 1, 6, 30, tzinfo=UTC)
    assert moment("soon") is None
    assert moment(5) is None


def test_the_range_line_names_the_items_only_past_the_first_page() -> None:
    assert shown_range(10, 0) == ""
    assert shown_range(0, 50) == ""
    assert shown_range(10, 50) == " (items 51 to 60)"


class Big:
    """``count`` records, ids 1 to ``count``, paged by a fetch that notes each request."""

    def __init__(self, count: int, *, repeat: bool = False) -> None:
        self.records = [{"id": n, "even": n % 2 == 0} for n in range(1, count + 1)]
        self.repeat = repeat
        self.asked: list[tuple[int, int]] = []

    async def fetch(self, page: int, size: int) -> tuple[list[dict[str, Any]], int]:
        self.asked.append((page, size))
        chunk = self.records[(page - 1) * size : page * size]
        if self.repeat and page == 2:
            chunk = [self.records[size - 1], *chunk]  # the last record of page 1 moved down
        return chunk, len(self.records)


async def test_a_filter_reads_every_page_and_pages_over_what_it_keeps() -> None:
    big = Big(1_200)
    items, total = await filtered_window(big.fetch, lambda r: bool(r["even"]), 0, 5)
    assert [r["id"] for r in items] == [2, 4, 6, 8, 10]
    assert total == 600
    assert big.asked == [(1, SCAN_PAGE), (2, SCAN_PAGE), (3, SCAN_PAGE)]
    later, same = await filtered_window(Big(1_200).fetch, lambda r: bool(r["even"]), 595, 50)
    assert [r["id"] for r in later] == [1192, 1194, 1196, 1198, 1200]
    assert same == 600


async def test_a_record_that_moves_between_pages_is_counted_once() -> None:
    items, total = await filtered_window(Big(700, repeat=True).fetch, lambda r: True, 495, 10)
    assert total == 700
    assert [r["id"] for r in items] == list(range(496, 506))


async def test_a_filter_on_a_list_of_one_page_asks_once() -> None:
    big = Big(30)
    items, total = await filtered_window(big.fetch, lambda r: r["id"] == 7, 0, 10)
    assert ([r["id"] for r in items], total) == ([7], 1)
    assert len(big.asked) == 1


async def test_a_list_too_long_to_read_whole_is_refused_after_one_request() -> None:
    big = Big(MAX_SCAN + 1)
    with pytest.raises(TooLarge, match="too many to filter") as caught:
        await filtered_window(big.fetch, lambda r: True, 0, 10)
    assert reasons.of(caught.value) == "too large"
    assert len(big.asked) == 1
    items, total = await filtered_window(
        Big(MAX_SCAN).fetch, lambda r: r["id"] > MAX_SCAN - 3, 0, 9
    )
    assert (len(items), total) == (3, 3)


@pytest.mark.parametrize(
    ("size", "shown"),
    [
        (None, None),
        (0, "0 B"),
        (1023, "1023 B"),
        (1024, "1.0 KiB"),
        (5 * 1024**3, "5.0 GiB"),
        (int(3.5 * 1024**4), "3.5 TiB"),
        (2000 * 1024**5, "2000.0 PiB"),
    ],
)
def test_sizes_read_in_binary_units(size: int | None, shown: str | None) -> None:
    assert readable(size) == shown


def _history(count: int) -> list[dict[str, Any]]:
    """History rows newest first, a day apart, ids 1000 down."""
    return [
        {"id": 1000 - n, "date": f"2026-12-{20 - n:02d}T07:00:00Z", "seriesId": 7}
        for n in range(count)
    ]


class App:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.asked: list[tuple[int, int]] = []

    async def fetch(self, page: int, size: int) -> tuple[list[dict[str, Any]], int]:
        self.asked.append((page, size))
        return self.rows[(page - 1) * size : page * size], len(self.rows)


NO = "cannot filter"


async def test_history_without_since_keeps_the_apps_own_total() -> None:
    app = App(_history(15))
    rows, total = await history_window(app.fetch, 0, 5, since=None, holds=None, cannot_filter=NO)
    assert ([r["id"] for r in rows], total) == ([1000, 999, 998, 997, 996], 15)
    assert app.asked == [(1, 5)]


async def test_since_with_an_older_row_on_the_page_gives_an_exact_total() -> None:
    since = datetime(2026, 12, 16, tzinfo=UTC)  # rows 0 to 4 are on or after it
    rows, total = await history_window(
        App(_history(15)).fetch, 0, 10, since=since, holds=None, cannot_filter=NO
    )
    assert (len(rows), total) == (5, 5)
    later, total = await history_window(
        App(_history(15)).fetch, 10, 5, since=since, holds=None, cannot_filter=NO
    )
    assert (later, total) == ([], None)  # not 10: the rows before the offset are not read


async def test_since_on_a_page_that_reaches_the_end_gives_an_exact_total() -> None:
    rows, total = await history_window(
        App(_history(8)).fetch,
        0,
        10,
        since=datetime(2026, 1, 1, tzinfo=UTC),
        holds=None,
        cannot_filter=NO,
    )
    assert (len(rows), total) == (8, 8)


async def test_since_on_a_full_page_of_newer_rows_does_not_count() -> None:
    rows, total = await history_window(
        App(_history(15)).fetch,
        0,
        5,
        since=datetime(2026, 1, 1, tzinfo=UTC),
        holds=None,
        cannot_filter=NO,
    )
    assert (len(rows), total) == (5, None)


async def test_rows_of_another_title_mean_the_app_cannot_filter() -> None:
    rows = [*_history(3), {"id": 1, "date": "2026-12-01T00:00:00Z", "seriesId": 9}]
    with pytest.raises(ToolError, match="cannot filter"):
        await history_window(
            App(rows).fetch,
            0,
            10,
            since=None,
            holds=lambda row: row.get("seriesId") == 7,
            cannot_filter=NO,
        )


async def test_the_seam_of_two_pages_never_shows_a_row_twice() -> None:
    class Moving:
        async def fetch(self, page: int, size: int) -> tuple[list[dict[str, Any]], int]:
            # A row is added between the two requests: page 2 starts with page 1's last row.
            if page == 1:
                return [{"id": n} for n in range(1, 11)], 30
            return [{"id": n} for n in range(10, 20)], 30

    rows, _ = await read_window(Moving().fetch, 5, 10)
    ids = [r["id"] for r in rows]
    assert len(ids) == len(set(ids))


def test_a_list_that_says_nothing_of_its_sort_is_read_by_its_own_dates() -> None:
    def read(answer: dict[str, Any], flags: list[bool] | None = None) -> int:
        rows, _ = records_sorted(
            answer, "radarr", "main", key="date", direction="descending", unproven=flags
        )
        return len(rows)

    proof: list[bool] = []
    ordered = [{"date": "2026-12-02"}, {"date": "2026-12-01"}, {"date": None}]
    assert read({"records": ordered}, proof) == 3
    assert proof == []  # two dates, one way: proven
    for weak in (
        [{"date": "2026-12-01"}],
        [{"date": "2026-12-01"}, {"date": "2026-12-01"}],
        [{"date": None}, {"title": "x"}],
    ):
        flags: list[bool] = []
        assert read({"records": weak}, flags) == len(weak)
        assert flags == [True]
    empty: list[bool] = []
    assert read({"records": []}, empty) == 0
    assert empty == []  # nothing returned, nothing to say


@pytest.mark.parametrize(
    "answer",
    [
        {"sortKey": "movieMetadata.sortTitle", "sortDirection": "descending", "records": []},
        {"sortKey": "date", "sortDirection": "ascending", "records": []},
        {"sortKey": "date", "records": [{"date": "2026-12-01"}, {"date": "2026-12-02"}]},
        {"records": [{"date": "2026-12-01"}, {"date": "2026-12-02"}]},
        # Half stated: both must be there, and right.
        {"sortKey": "sourceTitle", "records": [{"date": "2026-12-02"}]},
        {"sortDirection": "descending", "records": [{"date": "2026-12-02"}]},
        {"sortKey": "date", "sortDirection": None, "records": [{"date": "2026-12-02"}]},
        {"sortKey": 5, "records": []},
    ],
)
def test_a_list_that_did_not_come_newest_first_is_refused(answer: dict[str, Any]) -> None:
    with pytest.raises(UnexpectedAnswer, match="did not come sorted by date, descending") as caught:
        records_sorted(answer, "radarr", "main", key="date", direction="descending")
    assert reasons.of(caught.value) == "unexpected answer"


def test_a_list_that_came_newest_first_is_read() -> None:
    page = {
        "sortKey": "Date",
        "sortDirection": "Descending",
        "totalRecords": 9,
        "records": [{"id": 1}, "x"],
    }
    assert records_sorted(page, "radarr", "main", key="date", direction="descending") == (
        [{"id": 1}],
        9,
    )


def _disk(number: int, percent: float | None = 50.0) -> Disk:
    return Disk(
        disk=number, mounts=1, paths=[f"/m{number}"], label=None, holds_root_folder=True,
        size_bytes=100.0, used_bytes=50.0, free_bytes=50.0, percent_used=percent,
        size="100 B", used="50 B", free="50 B",
    )  # fmt: skip


def _folder(number: int, disk: int | None, state: tuple[bool | None, str | None]) -> RootFolder:
    accessible, free = state
    return RootFolder(
        id=number, path=f"/f{number}", accessible=accessible,
        free_bytes=None if free is None else 5.0, free=free, disk=disk,
    )  # fmt: skip


def _sized_folder(number: int, disk: int | None) -> RootFolder:
    return _folder(number, disk, (True, "5 B")).model_copy(
        update={"size_bytes": 100.0, "used_percent": 95.0, "size": "100 B"}
    )


_OK = (True, "5 B")
_DOWN = (False, None)
_SILENT = (None, None)
NOT_KNOWN = "not accessible, or no answer in time"


@pytest.mark.parametrize(
    ("disks", "folders", "must_lead", "must_not"),
    [
        # no root folder
        (
            [],
            [],
            ["no root folder is listed", "no disks listed"],
            ["holds the media"],
        ),
        ([_disk(1)], [], ["no root folder is listed", "media is not known"], ["which holds"]),
        # on a listed disk, accessible
        (
            [_disk(1)],
            [_folder(1, 1, _OK)],
            ["on disk 1 (50.0% used of 100 B)"],
            ["not known"],
        ),
        # on an unlisted disk
        (
            [_disk(1)],
            [_folder(1, None, _OK)],
            ["root folder 1 has 5 B free, its size is not known"],
            ["which holds the media"],
        ),
        (
            [],
            [_folder(1, None, _OK)],
            ["root folder 1 has 5 B free, its size is not known"],
            ["no disks listed"],
        ),
        # none accessible: said before any figure, on a listed disk or not
        (
            [_disk(1)],
            [_folder(1, None, _DOWN)],
            [NOT_KNOWN, "media is not known"],
            ["which holds"],
        ),
        (
            [_disk(1)],
            [_folder(1, 1, _DOWN)],
            [NOT_KNOWN, "media is not known"],
            ["which holds"],
        ),
        ([], [_folder(1, None, _DOWN)], [NOT_KNOWN, "no disks listed"], ["% used"]),
        # a free space that is not reported
        (
            [_disk(1)],
            [_folder(1, None, _SILENT)],
            ["no free space reported"],
            ["which holds"],
        ),
        # a root folder that brings its own total needs no disk
        (
            [],
            [_sized_folder(1, None)],
            ["root folder 1 has 5 B free (95.0% used of 100 B)"],
            ["not known", "no disks listed"],
        ),
        (
            [_disk(1)],
            [_sized_folder(1, 1)],
            ["root folder 1 has 5 B free (95.0% used of 100 B)"],
            ["on disk", "50.0%"],
        ),
        # some accessible
        (
            [_disk(1), _disk(2)],
            [_folder(1, 1, _OK), _folder(2, None, _DOWN)],
            [NOT_KNOWN, "on disk 1 (50.0% used of 100 B)"],
            [],
        ),
        (
            [_disk(1)],
            [_folder(1, None, _OK), _folder(2, None, _DOWN)],
            [NOT_KNOWN, "root folder 1 has 5 B free"],
            [],
        ),
    ],
)
def test_the_first_line_says_what_is_not_known_of_the_media_before_any_figure(
    disks: list[Disk], folders: list[RootFolder], must_lead: list[str], must_not: list[str]
) -> None:
    storage = Storage(
        instance="main",
        disks=disks,
        root_folders=folders,
        root_folders_total=len(folders),
        truncated=False,
        note="elsewhere",
    )
    first = storage.text().splitlines()[0]
    for phrase in must_lead:
        assert phrase in first, (phrase, first)
    for phrase in must_not:
        assert phrase not in first, (phrase, first)
    unknown = [f for f in folders if f.accessible is False or f.free is None]
    if unknown or not folders:
        figure = first.find("% used")
        said = min(
            (
                first.find(w)
                for w in (NOT_KNOWN, "no free space reported", "no root folder")
                if w in first
            ),
            default=-1,
        )
        assert said != -1
        assert figure == -1 or said < figure


def test_a_path_is_inside_a_mount_only_at_a_separator() -> None:
    assert _holds("/tv", "/tv/shows")
    assert _holds("/tv", "/tv")
    assert not _holds("/tv", "/tv2")
    assert not _holds("/tv", "/TV/shows")  # elsewhere, the case counts


def test_windows_paths_ignore_case_and_take_either_slash() -> None:
    assert _holds("D:\\", "d:\\TV")
    assert _holds("D:\\", "d:/tv/shows")
    assert _holds("d:\\media", "D:/Media/TV")
    assert _holds("\\\\nas\\tv", "\\\\NAS\\TV\\shows")
    assert not _holds("D:\\TV", "D:\\TV2")
    assert not _holds("D:\\", "E:\\TV")


def test_a_percent_used_is_never_past_100() -> None:
    assert _space(100, -50)["percent_used"] == 100.0
    assert _space(100, 150)["percent_used"] == 0.0
    assert _space(100, 40)["percent_used"] == 60.0


@pytest.mark.parametrize(
    ("total", "free", "sized"),
    [
        (100, 5, True),
        (100, 100, True),  # nothing used
        (0, 5, False),
        (0, 0, False),  # an empty disk reports nothing
        (-1, 5, False),
        (None, 5, False),
        ("100", 5, False),
        (4, 5, False),  # smaller than the free space
        (100, None, False),
    ],
)
def test_a_root_folders_own_total_counts_only_when_it_is_a_size(
    total: object, free: float | None, sized: bool
) -> None:
    folder = RootFolder(id=1, path="/f", accessible=True, free_bytes=free, free=None, disk=None)
    got = _sized(folder, total)
    assert (got.size_bytes is not None) is sized
    if sized:
        assert got.used_percent == round((100 - (free or 0)) / 100 * 100, 1)
    else:
        assert got == folder


def test_a_root_folder_without_a_total_is_returned_as_before_with_no_new_keys() -> None:
    folder = RootFolder(id=1, path="/f", accessible=True, free_bytes=5.0, free="5 B", disk=None)
    assert set(folder.model_dump()) == {
        "id", "path", "accessible", "free_bytes", "free", "disk",
    }  # fmt: skip
    assert "size_bytes" in _sized(folder, 100).model_dump()


async def test_a_filter_keeps_what_shrink_leaves_of_each_match_and_nothing_of_the_rest() -> None:
    rows = [{"id": n, "big": "x" * 1000, "keep": n % 2 == 0} for n in range(6)]

    async def fetch(page: int, size: int) -> tuple[list[dict[str, object]], int]:
        return rows[(page - 1) * size : page * size], len(rows)

    got, total = await filtered_window(
        fetch, lambda r: bool(r["keep"]), 0, 10, shrink=lambda r: {"id": r["id"]}
    )
    assert (got, total) == ([{"id": 0}, {"id": 2}, {"id": 4}], 3)
    whole_rows, _ = await filtered_window(fetch, lambda r: bool(r["keep"]), 0, 10)
    assert whole_rows[0]["big"] == "x" * 1000  # no shrink: the record as it came

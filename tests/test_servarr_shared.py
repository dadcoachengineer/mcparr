"""What the Servarr kinds share for paging by offset and for reads that answer a whole list."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from mcparr.kinds.servarr import (
    MAX_OFFSET,
    Newest,
    OffsetInput,
    SinceInput,
    moment,
    read_window,
    shown_range,
)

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


@pytest.mark.parametrize("bad", ["yesterday", "", "12/01/2026", "2026-13-40", "x" * 41])
def test_since_refuses_what_is_not_a_time(bad: str) -> None:
    with pytest.raises(ValidationError):
        SinceInput.model_validate({"since": bad})


def test_since_may_be_left_out() -> None:
    assert SinceInput.model_validate({}).since is None


def test_moment_is_a_datetime_in_utc_or_none() -> None:
    assert moment("2026-12-01T08:30:00+02:00") == datetime(2026, 12, 1, 6, 30, tzinfo=UTC)
    assert moment("soon") is None
    assert moment(5) is None


def test_newest_keeps_the_window_of_a_list_read_in_any_order() -> None:
    day = [datetime(2026, 12, d, tzinfo=UTC) for d in range(1, 11)]
    newest = Newest(offset=2, limit=3)
    # Read oldest first, as an app's own list is, and with two records on one day.
    for n, date in enumerate(day, start=1):
        newest.add(date, n, {"id": n})
    newest.add(day[9], 99, {"id": 99})
    assert newest.count == 11
    assert [r["id"] for r in newest.window()] == [9, 8, 7]
    # The same day: the higher id is newer, so the order is the same whatever the read order.
    assert Newest(0, 3).window() == []
    again = Newest(offset=0, limit=2)
    for n in (99, 10):
        again.add(day[9], n, {"id": n})
    assert [r["id"] for r in again.window()] == [99, 10]


def test_newest_puts_a_record_with_no_date_last_and_never_compares_records() -> None:
    newest = Newest(offset=0, limit=5)
    newest.add(None, None, {"a": 1})
    newest.add(None, None, {"b": 2})
    newest.add(datetime(2026, 1, 1, tzinfo=UTC), True, {"c": 3})
    assert [list(r) for r in newest.window()] == [["c"], ["b"], ["a"]]


def test_the_range_line_names_the_items_only_past_the_first_page() -> None:
    assert shown_range(10, 0) == ""
    assert shown_range(0, 50) == ""
    assert shown_range(10, 50) == " (items 51 to 60)"

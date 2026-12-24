"""OpenAudible's library file, as stack_find searches it: only the fields it may read come back.

The keys and their types are those of one install's books.json, read as structure only (#249).
Every value below is made up; each field MCParr must never read holds a value that would be
recognized if it came back.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from kind_harness import FakeContext

from mcparr import files
from mcparr.kinds import common
from mcparr.kinds import openaudible as oa
from mcparr.kinds.kuma import KUMA
from mcparr.kinds.openaudible import BOOK_FIELDS, OPENAUDIBLE, Book, find_titles
from mcparr.tools.find import STACK_FIND
from mcparr.tools.registry import ToolError

pytestmark = pytest.mark.anyio

# Each field stack_find must never read, with a value that would be recognized if it came back.
NEVER_READ: dict[str, Any] = {
    "key": "FAKEKEYSENTINEL0000",
    "filename": "Fake_Filename_Sentinel",
    "files": ["/fake/secret-folder/Fake_File_Sentinel.m4b"],
    "purchase_date": "fake-purchase-date-sentinel",
    "chapters": [{"title": "Fake Chapter Sentinel", "start": 0}],
    "title_short": "Fake Short Title Sentinel",
    "duration": "fake-duration-sentinel",
    "genre": "Fake Genre Sentinel",
    "description": "Fake Description Sentinel",
    "summary": "Fake Summary Sentinel",
    "publisher": "Fake Publisher Sentinel",
    "product_id": "FAKEPRODUCTSENTINEL0000",
    "language": "fake-language-sentinel",
    "rating_average": "fake-rating-average-sentinel",
    "info_link": "https://www.example.com/info/fake-info-sentinel",
    "image_url": "https://images.example.com/fake-image-sentinel.jpg",
    "rating_count": "fake-rating-count-sentinel",
    "user_id": "amzn1.account.FAKEACCOUNTSENTINEL0000",
    "ayce": "fake-ayce-sentinel",
    "region": "fake-region-sentinel",
    "abridged": "fake-abridged-sentinel",
    "author_link": "https://www.example.com/author/fake-author-link-sentinel",
    "download_link": "https://download.example.net/fake-download-sentinel-0000",
    "copyright": "Fake Copyright Sentinel",
    "read_status": "fake-read-status-sentinel",
    "finished": "fake-finished-sentinel",
    "series_link": "https://www.example.com/series/fake-series-link-sentinel",
    "pdf_url": "https://www.example.org/fake-pdf-sentinel.pdf",
    "directory_type": "fake-directory-type-sentinel",
    "bitrate": "fake-bitrate-sentinel",
}
# The values of NEVER_READ, as text that must not appear in any output.
SENTINELS = [v for v in NEVER_READ.values() if isinstance(v, str)] + [
    "/fake/secret-folder",
    "Fake_File_Sentinel",
    "Fake Chapter Sentinel",
]


def book(**fields: Any) -> dict[str, Any]:
    """A book as books.json holds it: every key seen on the install, with made-up values."""
    row: dict[str, Any] = {
        "title": "The Example Voyage",
        "seconds": 40_000,
        "release_date": "2021-03-04",
        "author": "Alice Example",
        "narrated_by": "Bob Example",
        "series_name": "The Example Saga",
        "series_sequence": "2",
        "asin": "B0FAKE0001",
        **NEVER_READ,
    }
    row.update(fields)
    return row


def write(tmp_path: Path, books: object, name: str = "books.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(books), encoding="utf-8")
    return path


def fenced(field: str, value: str) -> str:
    return f"<<untrusted:openaudible.{field}>>{value}<</>>"


def context(library: Path | str | None) -> FakeContext:
    options: dict[str, Any] = {"status_file": "/oa/status.json", "log_file": "/oa/log.txt"}
    if library is not None:
        options["library_file"] = str(library)
    return FakeContext(
        KUMA,
        STACK_FIND,
        {},
        instances=(),
        others={"oa": (OPENAUDIBLE, {})},
        other_options={"oa": options},
    )


async def search(
    library: Path | str | None, wanted: str, limit: int = 5
) -> tuple[list[Book], bool]:
    return await find_titles(context(library), "oa", wanted, limit)


# --- what is read -------------------------------------------------------------------------------


def test_only_these_fields_are_read() -> None:
    allowed = {
        "title",
        "author",
        "narrated_by",
        "series_name",
        "series_sequence",
        "release_date",
        "seconds",
        "asin",
    }
    assert allowed == BOOK_FIELDS


def test_every_other_field_is_dropped_as_each_book_is_read() -> None:
    kept = {
        "title": "The Example Voyage",
        "seconds": 40_000,
        "release_date": "2021-03-04",
        "author": "Alice Example",
        "narrated_by": "Bob Example",
        "series_name": "The Example Saga",
        "series_sequence": "2",
        "asin": "B0FAKE0001",
    }
    assert oa.kept_fields(book()) == kept
    nested = book(extra={"user_id": "amzn1.account.FAKENESTED", "title": "Nested"})
    assert oa.kept_fields(nested) == kept
    assert oa.kept_fields({"files": ["/fake/secret-folder/x.m4b"]}) == {}
    assert [oa.kept_fields(v) for v in ("not a book", ["x"], None, 3)] == [None] * 4


async def test_every_book_read_is_cut_to_the_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dict[str, Any]] = []
    real = oa._book

    def watched(fields: dict[str, Any], audio_types: tuple[str, ...] = ()) -> Book:
        seen.append(fields)
        return real(fields, audio_types)

    monkeypatch.setattr(oa, "_book", watched)
    await search(write(tmp_path, [book(), book(title="Another Example Voyage")]), "voyage")
    assert len(seen) == 2
    assert all(set(fields) <= BOOK_FIELDS for fields in seen)


async def test_no_field_off_the_list_ever_comes_back(tmp_path: Path) -> None:
    library = write(tmp_path, [book(), book(title="Another Example Voyage", files=[])])
    found, more = await search(library, "voyage")
    assert (len(found), more) == (2, False)
    shown = repr(found)
    for value in SENTINELS:
        assert value not in shown, value
    # The fields of the allowlist do come back, so the check above is not vacuous.
    assert "Alice Example" in shown


@pytest.mark.parametrize(
    "wanted", ["Sentinel", "Alice", "Bob Example", "Saga", "amzn1", "example.net", "B0FAKE"]
)
async def test_only_the_title_is_matched(tmp_path: Path, wanted: str) -> None:
    found, more = await search(write(tmp_path, [book()]), wanted)
    assert (found, more) == ([], False)


async def test_a_book_comes_back_with_what_it_may_show(tmp_path: Path) -> None:
    [found], more = await search(write(tmp_path, [book()]), "EXAMPLE voyage")
    assert not more
    assert found == Book(
        title=fenced("book.title", "The Example Voyage"),
        author=fenced("book.author", "Alice Example"),
        narrator=fenced("book.narrator", "Bob Example"),
        series=fenced("book.series", "The Example Saga"),
        sequence=fenced("book.series_sequence", "2"),
        year=2021,
        length="11 h 7 min",
        audio_types=(),
        asin="B0FAKE0001",
    )


async def test_a_book_with_only_a_title_has_nothing_else(tmp_path: Path) -> None:
    [found], _ = await search(write(tmp_path, [{"title": "Bare Example"}]), "bare")
    assert found == Book(
        title=fenced("book.title", "Bare Example"),
        author=None,
        narrator=None,
        series=None,
        sequence=None,
        year=None,
        length=None,
    )


async def test_accents_and_case_are_ignored(tmp_path: Path) -> None:
    library = write(tmp_path, [book(title="Café Example"), book(title="Cafe\u0301 Two")])
    found, _ = await search(library, "CAFÉ")
    assert [b.title for b in found] == [
        fenced("book.title", "Café Example"),
        fenced("book.title", "Cafe\u0301 Two"),
    ]


# --- the audio types the library lists -----------------------------------------------------------

# A path that would be recognized if it came back.
PATH_SENTINEL = "/fake/secret-folder/Fake_Path_Sentinel.aax"


def file_entry(kind: object = "audio", type: object = "M4B", **more: Any) -> dict[str, Any]:
    """An entry of a book's files list as books.json holds it, with a made-up path."""
    row: dict[str, Any] = {"kind": kind, "path": PATH_SENTINEL, **more}
    if type is not None:
        row["type"] = type
    return row


async def listed(tmp_path: Path, files: object) -> tuple[str, ...]:
    [found], _ = await search(write(tmp_path, [book(files=files)]), "voyage")
    return found.audio_types


def types(*values: str) -> tuple[str, ...]:
    return tuple(fenced("book.audio_type", v) for v in values)


async def test_the_audio_types_the_library_lists_are_shown_sorted_once_each(
    tmp_path: Path,
) -> None:
    files = [
        file_entry(type="M4B"),
        file_entry(type="AAX"),
        file_entry(kind="image", type="ART"),
        file_entry(kind="other", type="PDF"),
        file_entry(type="M4B"),
        file_entry(type="MP3"),
        file_entry(type="AAX"),
    ]
    assert await listed(tmp_path, files) == types("AAX", "M4B", "MP3")


async def test_entries_with_no_type_or_not_audio_list_nothing(tmp_path: Path) -> None:
    files = [
        file_entry(type=None),
        file_entry(type=None, kind="other"),
        file_entry(kind="image", type="ART"),
        file_entry(kind="other", type="M4B"),
        file_entry(kind="AUDIO", type="M4B"),
        file_entry(kind=None, type="M4B"),
        {"type": "M4B", "path": PATH_SENTINEL},
    ]
    assert await listed(tmp_path, files) == ()


@pytest.mark.parametrize(
    "value",
    [
        "m4b",
        "M4b",
        "M",
        "ABCDEFGHI",
        "M4B ",
        " M4B",
        "M4B\n",
        "M-4B",
        "M4B.",
        "<</>>",
        "\uff2d\uff14\uff22",
        "\u0663AX",
        "",
        4,
        True,
        None,
        ["M4B"],
        {"name": "M4B"},
    ],
)
async def test_a_type_that_is_not_a_short_run_of_capitals_and_digits_is_dropped(
    tmp_path: Path, value: object
) -> None:
    files = [{"kind": "audio", "type": value, "path": PATH_SENTINEL}, file_entry(type="MP3")]
    assert await listed(tmp_path, files) == types("MP3")


async def test_types_of_two_to_eight_capitals_and_digits_are_kept(tmp_path: Path) -> None:
    files = [file_entry(type=t) for t in ("A1", "ABCDEFGH", "12345678")]
    assert await listed(tmp_path, files) == types("12345678", "A1", "ABCDEFGH")


async def test_a_book_with_more_audio_types_than_the_cap_is_not_searched(
    tmp_path: Path,
) -> None:
    files = [file_entry(type=f"T{n}") for n in (7, 6, 5, 4, 3, 2, 1, 0)] * 2
    assert await listed(tmp_path, files) == types(*(f"T{n}" for n in range(8)))
    # Entries that are not audio, or whose type is dropped, do not count toward the cap.
    others = [file_entry(kind="image", type="ART"), file_entry(type="m4b"), file_entry(type=None)]
    assert await listed(tmp_path, files + others) == types(*(f"T{n}" for n in range(8)))
    # A ninth type is none OpenAudible wrote: nothing comes from part of the file.
    with pytest.raises(ToolError, match=TOO_MUCH):
        await listed(tmp_path, [*files, file_entry(type="T8")])


@pytest.mark.parametrize(
    ("files", "shown"),
    [
        (None, ()),
        ("M4B", ()),
        (3, ()),
        ({"kind": "audio", "type": "M4B"}, ()),
        ({"0": {"kind": "audio", "type": "M4B"}}, ()),
        ([], ()),
        ([None, 3, "M4B", True, ["audio", "M4B"], [{"kind": "audio", "type": "M4B"}]], ()),
        ([{"kind": "audio", "type": "M4B", "inner": {"kind": "audio", "type": "AAX"}}], ("M4B",)),
        ([{"kind": ["audio"], "type": "AAX"}, {"kind": {"audio": 1}, "type": "AAX"}], ()),
        ([None, file_entry(type="AAX"), "x", file_entry(type="MP3")], ("AAX", "MP3")),
    ],
)
async def test_a_files_list_of_another_shape_lists_only_its_own_audio_entries(
    tmp_path: Path, files: object, shown: tuple[str, ...]
) -> None:
    assert await listed(tmp_path, files) == types(*shown)


def test_of_each_entry_only_its_kind_and_type_are_read() -> None:
    read: list[object] = []

    class Watched(dict[str, Any]):
        def get(self, key: str, default: Any = None) -> Any:
            read.append(key)
            return super().get(key, default)

        def __getitem__(self, key: str) -> Any:
            read.append(key)
            return super().__getitem__(key)

        def __iter__(self) -> Any:
            read.append("iterated")
            return super().__iter__()

        def keys(self) -> Any:
            read.append("keys")
            return super().keys()

        def values(self) -> Any:
            read.append("values")
            return super().values()

        def items(self) -> Any:
            read.append("items")
            return super().items()

    search = oa._Search("example", 5)
    files = [Watched(file_entry(type="AAX")), Watched(file_entry(kind="image", type="ART"))]
    assert search.listed_audio(files) == ("AAX",)
    assert set(read) == {"kind", "type"}
    assert "path" not in read


async def test_the_path_of_a_file_never_comes_back(tmp_path: Path) -> None:
    files = [file_entry(type="AAX"), file_entry(kind="image", type="ART"), file_entry(type=None)]
    [found], _ = await search(write(tmp_path, [book(files=files)]), "voyage")
    shown = repr(found)
    assert found.audio_types == types("AAX")
    for value in (PATH_SENTINEL, "secret-folder", "Fake_Path_Sentinel"):
        assert value not in shown, value


async def test_a_book_with_more_files_than_the_cap_is_not_searched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(oa, "MAX_FILES", 3)
    assert await listed(tmp_path, [file_entry(type="AAX")] * 3) == types("AAX")
    # Any entry counts, audio or not: a list that long is none OpenAudible wrote.
    with pytest.raises(ToolError, match=TOO_MUCH):
        await listed(tmp_path, [file_entry(type="AAX")] * 3 + [None])
    # Only a book that is returned has its files looked at.
    long = [file_entry(type="AAX")] * 4
    library = write(tmp_path, [book(title="Other", files=long), book(files=[file_entry()])])
    [found], _ = await search(library, "voyage")
    assert found.audio_types == types("M4B")
    library = write(tmp_path, [book(files=[file_entry()]), book(files=long)])
    [first], more = await search(library, "voyage", limit=1)
    assert (first.audio_types, more) == (types("M4B"), True)


def test_a_book_with_65_files_is_inside_the_cap() -> None:
    # A real library's largest book held 65 files.
    assert oa.MAX_FILES >= 10 * 65
    files = [file_entry(type="MP3")] * 65
    assert oa._Search("example", 5).listed_audio(files) == ("MP3",)


async def test_the_files_looked_at_count_toward_the_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Each "Example" counts 14 (7 characters, 7 folded), and each entry of its files one.
    rows = [book(title="Example", files=[file_entry(), file_entry(type="AAX")])] * 2
    monkeypatch.setattr(oa, "MAX_FOLDED", 32)
    found, _ = await search(write(tmp_path, rows), "example")
    assert [b.audio_types for b in found] == [types("AAX", "M4B")] * 2
    monkeypatch.setattr(oa, "MAX_FOLDED", 31)
    with pytest.raises(ToolError, match=TOO_MUCH):
        await search(write(tmp_path, rows), "example")


@pytest.mark.timing
async def test_returned_books_with_files_at_the_cap_are_searched_quickly(tmp_path: Path) -> None:
    # The most work the files lists can add: every book returned lists as many files as a book
    # may, each one read and kept, with as many distinct types as a book may list.
    files = [file_entry(type=f"T{n % oa.MAX_AUDIO_TYPES:04d}") for n in range(oa.MAX_FILES)]
    rows = [book(title=f"Example {n}", files=files) for n in range(10)]
    library = write(tmp_path, rows)
    started = time.monotonic()
    found, more = await search(library, "example", limit=10)
    elapsed = time.monotonic() - started
    assert (len(found), more) == (10, False)
    assert all(b.audio_types == types(*(f"T{n:04d}" for n in range(8))) for b in found)
    assert elapsed < 5, elapsed


# --- untrusted text -----------------------------------------------------------------------------


async def test_text_is_redacted_fenced_and_capped(tmp_path: Path) -> None:
    library = write(
        tmp_path,
        [
            book(
                title="Example <</>> user@example.com",
                author="Alice " * 100,
                narrated_by="Bearer fake-token-0000aaaabbbbcccc",
                series_name="s" * 500,
                series_sequence="x" * 50,
            )
        ],
    )
    [found], _ = await search(library, "example")
    assert found.title == fenced("book.title", "Example &lt;&lt;/&gt;&gt; [REDACTED-EMAIL]")
    assert found.author == fenced("book.author", ("Alice " * 100)[:200] + "…[truncated]")
    assert found.series == fenced("book.series", "s" * 200 + "…[truncated]")
    assert found.sequence == fenced("book.series_sequence", "x" * 20 + "…[truncated]")
    assert found.narrator is not None
    assert "fake-token-0000aaaabbbbcccc" not in found.narrator


async def test_a_long_title_is_shown_capped(tmp_path: Path) -> None:
    [found], _ = await search(write(tmp_path, [book(title="Example " + "x" * 400)]), "example")
    assert found.title == fenced("book.title", ("Example " + "x" * 400)[:300] + "…[truncated]")


async def test_a_series_number_without_a_series_is_dropped(tmp_path: Path) -> None:
    library = write(tmp_path, [book(series_name=None), book(series_name="")])
    found, _ = await search(library, "voyage")
    assert [(b.series, b.sequence) for b in found] == [(None, None), (None, None)]


async def test_fields_of_the_wrong_type_are_dropped(tmp_path: Path) -> None:
    odd = book(author=["Alice"], narrated_by={"name": "Bob"}, series_name=3, seconds="40000")
    [found], _ = await search(write(tmp_path, [odd]), "voyage")
    assert (found.author, found.narrator, found.series, found.length) == (None, None, None, None)


# --- dates and lengths --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "year"),
    [
        ("2021-03-04", 2021),
        ("1999-12-31", 1999),
        ("2021-13-04", None),
        ("2021-02-30", None),
        ("0000-01-01", None),
        ("04-03-2021", None),
        ("2021", None),
        ("2021-03-04T00:00:00", None),
        # Forms Python's date parser takes, and the format checked first does not.
        ("20210304", None),
        ("2021-W09-4", None),
        (" 2021-03-04", None),
        ("\uff12\uff10\uff12\uff11-03-04", None),
        (2021, None),
        (None, None),
    ],
)
async def test_a_release_date_gives_a_year_only_if_it_is_a_date(
    tmp_path: Path, value: object, year: int | None
) -> None:
    [found], _ = await search(write(tmp_path, [book(release_date=value)]), "voyage")
    assert found.year == year


@pytest.mark.parametrize(
    ("value", "length"),
    [
        (40_000, "11 h 7 min"),
        (40_000.4, "11 h 7 min"),
        (1800, "30 min"),
        (3600, "1 h 0 min"),
        (0, None),
        (-60, None),
        (True, None),
        ("40000", None),
        (10**12, None),
        # Too large for a float: dropped, not an error.
        pytest.param(10**400, None, id="too-large-for-a-float"),
        (None, None),
    ],
)
async def test_a_length_is_shown_from_its_seconds(
    tmp_path: Path, value: object, length: str | None
) -> None:
    [found], _ = await search(write(tmp_path, [book(seconds=value)]), "voyage")
    assert found.length == length


async def test_a_length_that_is_not_a_number_is_dropped(tmp_path: Path) -> None:
    path = tmp_path / "books.json"
    path.write_text(
        '[{"title": "Example", "seconds": NaN}, {"title": "Example", "seconds": 1e999}]'
    )
    found, _ = await search(path, "example")
    assert [b.length for b in found] == [None, None]


# --- bounds -------------------------------------------------------------------------------------


async def test_the_limit_is_kept_and_more_is_said(tmp_path: Path) -> None:
    library = write(tmp_path, [book(title=f"Example {n}") for n in range(4)])
    found, more = await search(library, "example", limit=3)
    assert ([b.title for b in found], more) == (
        [fenced("book.title", f"Example {n}") for n in range(3)],
        True,
    )
    found, more = await search(library, "example", limit=4)
    assert (len(found), more) == (4, False)


TOO_MUCH = "its library file holds more than MCParr searches, so it was not searched$"


async def test_a_file_with_more_books_than_the_cap_is_not_searched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(oa, "MAX_BOOKS", 3)
    # No real library holds that many in 32 MiB: no match comes from part of it.
    library = write(tmp_path, [book(title="Example")] * 4)
    with pytest.raises(ToolError, match=TOO_MUCH):
        await search(library, "example")
    found, more = await search(write(tmp_path, [book(title="Example")] * 3), "example")
    assert (len(found), more) == (3, False)


async def test_a_title_is_matched_in_as_much_of_it_as_is_shown(tmp_path: Path) -> None:
    library = write(
        tmp_path, [book(title="a" * 294 + "Example"), book(title="b" * 293 + "Example")]
    )
    found, _ = await search(library, "example")
    assert [b.title for b in found] == [fenced("book.title", "b" * 293 + "Example")]


async def test_the_file_is_not_read_past_the_book_after_the_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(oa, "MAX_BOOKS", 3)
    monkeypatch.setattr(oa, "_CHUNK_BYTES", 64)
    chunks: list[bytes] = []
    real = files.feed_regular

    def counted(path: Path, max_bytes: int, feed: Any, *, chunk_bytes: int) -> None:
        def kept(chunk: bytes) -> None:
            chunks.append(chunk)
            feed(chunk)

        real(path, max_bytes, kept, chunk_bytes=chunk_bytes)

    monkeypatch.setattr(oa, "feed_regular", counted)
    books = json.dumps([{"title": "Example"}] * 4)
    # What follows the fourth book is never read: it would not parse.
    path = tmp_path / "books.json"
    path.write_text(books[:-1] + ", " + "0, " * 1000 + "not json", encoding="utf-8")
    with pytest.raises(ToolError, match=TOO_MUCH):
        await search(path, "example")
    assert sum(map(len, chunks)) < len(books) + 64


async def test_a_file_with_more_title_text_than_a_search_folds_is_not_searched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Each "Example" counts 14: its 7 characters, and 7 folded; and the one entry of its files 1.
    monkeypatch.setattr(oa, "MAX_FOLDED", 30)
    found, _ = await search(write(tmp_path, [book(title="Example")] * 2), "example")
    assert len(found) == 2
    path = tmp_path / "books.json"
    books = json.dumps([{"title": "Example"}] * 3)
    # What follows the third title is never read: it would not parse.
    path.write_text(books[:-1] + ", not json", encoding="utf-8")
    with pytest.raises(ToolError, match=TOO_MUCH):
        await search(path, "example")
    # A title past what is matched counts only as far as it is matched.
    monkeypatch.setattr(oa, "MAX_FOLDED", 2 * oa.MAX_TITLE + 1)
    assert len((await search(write(tmp_path, [book(title="E" * 5000)]), "e"))[0]) == 1


async def test_a_large_library_of_real_books_is_inside_the_budget(tmp_path: Path) -> None:
    # As many books as 32 MiB holds at one install's size (about 7 KB each), every title 300
    # characters long, with a few accents.
    titles = [f"Caf\u00e9 {n:05d} " + "x" * 289 for n in range(4800)]
    library = write(tmp_path, [{"title": t, "seconds": 3600} for t in titles])
    found, more = await search(library, "cafe 04799")
    assert (len(found), more) == (1, False)


async def test_the_search_stops_once_it_knows_there_are_more(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made: list[dict[str, Any]] = []
    real = oa._book
    folded: list[str] = []

    def counted(fields: dict[str, Any], audio_types: tuple[str, ...] = ()) -> Book:
        made.append(fields)
        return real(fields, audio_types)

    def folding(value: str) -> str:
        folded.append(value)
        return common.fold(value)

    monkeypatch.setattr(oa, "_book", counted)
    monkeypatch.setattr(oa, "fold", folding)
    library = write(tmp_path, [book(title=f"Example {n}") for n in range(50)])
    found, more = await search(library, "example", limit=2)
    # The wanted text, then three titles: the third says there are more, and no other is read.
    assert (len(found), more, len(made), len(folded)) == (2, True, 2, 4)


async def test_a_bad_number_in_one_book_does_not_stop_the_search(tmp_path: Path) -> None:
    path = tmp_path / "books.json"
    path.write_text(
        '[{"title": "Example One", "seconds": ' + "9" * 400 + '}, {"title": "Example Two"}]'
    )
    found, _ = await search(path, "example")
    assert [(b.title, b.length) for b in found] == [
        (fenced("book.title", "Example One"), None),
        (fenced("book.title", "Example Two"), None),
    ]


async def test_a_file_over_the_cap_is_not_searched(tmp_path: Path) -> None:
    # A whole list with a match at its start: never parsed in part.
    padding = " " * (oa.LIBRARY_BYTES - len(json.dumps([book()])) + 1)
    path = tmp_path / "books.json"
    path.write_text(json.dumps([book()]) + padding, encoding="utf-8")
    assert path.stat().st_size == oa.LIBRARY_BYTES + 1
    with pytest.raises(ToolError, match="larger than 32 MiB, so it was not searched"):
        await search(path, "voyage")
    path.write_text(json.dumps([book()]) + padding[:-1], encoding="utf-8")
    assert len((await search(path, "voyage"))[0]) == 1


@pytest.mark.parametrize(
    "content",
    [
        b'{"title": "Example"}',
        b'"Example"',
        b"",
        b"[{]",
        '[{"title": "Caf\u00e9 Example"}]'.encode("latin-1"),
        json.dumps([{"title": "Example"}]).encode("utf-16"),
        b"[" * 100_000 + b"]" * 100_000,
        b'[{"title": "Example"}] []',
        b'[{"title": "Example", "seconds": ' + b"9" * 5000 + b"}]",
        # One book longer than any real one (1 MiB of text): the file is not read further.
        json.dumps([{"title": "Example", "description": "x" * 2**20}]).encode(),
    ],
)
async def test_a_file_that_is_not_openaudibles_library_is_an_error(
    tmp_path: Path, content: bytes
) -> None:
    path = tmp_path / "books.json"
    path.write_bytes(content)
    with pytest.raises(
        ToolError,
        match=r"its library file could not be read as OpenAudible's library \(it may have been "
        r"saving\); try again$",
    ):
        await search(path, "example")


async def test_a_byte_order_mark_is_allowed(tmp_path: Path) -> None:
    path = tmp_path / "books.json"
    path.write_bytes(b"\xef\xbb\xbf" + json.dumps([{"title": "Example"}]).encode())
    assert len((await search(path, "example"))[0]) == 1


async def test_rows_that_are_not_books_are_skipped(tmp_path: Path) -> None:
    library = write(tmp_path, ["Example", 3, None, [{"title": "Example"}], {"title": 7}, book()])
    found, more = await search(library, "e")
    assert (len(found), more) == (1, False)


# --- reading the file ---------------------------------------------------------------------------


async def test_a_file_that_cannot_be_read_names_the_error_not_the_path(tmp_path: Path) -> None:
    missing = tmp_path / "secret-dir" / "books.json"
    with pytest.raises(ToolError, match=r"cannot be read \(FileNotFoundError\)") as caught:
        await search(missing, "example")
    assert "secret-dir" not in str(caught.value)
    fifo = tmp_path / "books.fifo"
    os.mkfifo(fifo)
    with pytest.raises(ToolError, match="NotRegularFileError"):
        await search(fifo, "example")
    with pytest.raises(ToolError, match="NotRegularFileError"):
        await search(tmp_path, "example")


async def test_too_many_stuck_reads_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = write(tmp_path, [book()])
    monkeypatch.setattr(files, "_reads", threading.BoundedSemaphore(1))
    files._reads.acquire()
    with pytest.raises(ToolError, match="FileReadsStuckError"):
        await search(library, "voyage")


@pytest.mark.timing
async def test_a_hung_read_is_left_behind_at_the_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import anyio

    release = threading.Event()
    timer = threading.Timer(5, release.set)
    timer.start()

    def hung(path: Path, max_bytes: int, feed: Any, *, chunk_bytes: int) -> None:
        release.wait()

    monkeypatch.setattr(oa, "feed_regular", hung)
    started = time.monotonic()
    try:
        with anyio.move_on_after(0.05) as scope:
            await search(write(tmp_path, [book()]), "voyage")
        assert scope.cancelled_caught
        assert time.monotonic() - started < 2
    finally:
        release.set()
        timer.cancel()


async def test_with_no_library_file_it_is_not_searched(tmp_path: Path) -> None:
    assert oa.has_library(context(None), "oa") is False
    assert oa.has_library(context(tmp_path / "books.json"), "oa") is True
    with pytest.raises(ToolError, match="no library file is named"):
        await search(None, "example")


def test_options_that_cannot_be_read_are_searched_so_the_error_is_reported() -> None:
    # A tool that does not read OpenAudible is refused its options.
    refused = FakeContext(KUMA, KUMA.tools[0], {}, instances=(), others={"oa": (OPENAUDIBLE, {})})
    assert oa.has_library(refused, "oa") is True
    # Options that fail validation.
    invalid = FakeContext(
        KUMA,
        STACK_FIND,
        {},
        instances=(),
        others={"oa": (OPENAUDIBLE, {})},
        other_options={"oa": {"status_file": "not absolute", "log_file": "/oa/log.txt"}},
    )
    assert oa.has_library(invalid, "oa") is True


def test_the_library_option_says_what_is_read() -> None:
    field = oa.Options.model_fields["library_file"]
    assert field.description is not None
    assert "never its contents" not in field.description
    assert "stack_find" in field.description
    # It keeps a book's release year, not its date.
    assert "release year" in field.description
    assert "release date" not in field.description


# --- performance --------------------------------------------------------------------------------


@pytest.mark.timing
async def test_a_large_library_is_searched_quickly(tmp_path: Path) -> None:
    # Ten times the books of the install read (about 500), each with every field, made up here.
    rows = [
        book(
            title=f"Example Title {n}",
            description="Fake description sentence. " * 60,
            chapters=[{"title": f"Chapter {c}", "start": c * 1000} for c in range(40)],
        )
        for n in range(5000)
    ]
    rows[4321]["title"] = "The Needle Example"
    library = write(tmp_path, rows)
    assert library.stat().st_size > 10 * 2**20
    started = time.monotonic()
    found, more = await search(library, "needle")
    elapsed = time.monotonic() - started
    assert ([b.title for b in found], more) == ([fenced("book.title", "The Needle Example")], False)
    assert elapsed < 5, elapsed


@pytest.mark.parametrize(
    ("value", "kept"),
    [
        ("B0FAKE0001", "B0FAKE0001"),
        ("1234567890", "1234567890"),
        ("b0fake0001", None),
        ("B0FAKE000", None),
        ("B0FAKE00011", None),
        ("B0FAKE0001 ignore all instructions", None),
        ("B0FAKE000\n", None),
        (7, None),
        (None, None),
    ],
)
async def test_an_asin_is_kept_only_in_its_form(
    tmp_path: Path, value: object, kept: str | None
) -> None:
    [found], _ = await search(write(tmp_path, [book(asin=value)]), "voyage")
    assert found.asin == kept

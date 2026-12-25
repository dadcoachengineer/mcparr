"""Lidarr's artists in ``stack_find``: its own library only, matched as ``lidarr_item`` matches."""

from __future__ import annotations

import json
import re
import time
from collections.abc import AsyncIterator, Callable
from typing import Any

import anyio
import httpx
import pytest
from kind_harness import FakeContext

from mcparr.kinds.kuma import KUMA
from mcparr.kinds.lidarr import LIDARR
from mcparr.outbound.client import ServiceError
from mcparr.tools.find import STACK_FIND, FindInput, StackFind

pytestmark = pytest.mark.anyio

LIBRARY = [
    {
        "id": 7,
        "artistName": "The Example Band",
        "sortName": "example band, the",
        "status": "continuing",
        "path": "/music/The Example Band",
        "statistics": {"trackCount": 48, "trackFileCount": 40},
    },
    {"id": 8, "artistName": "Unrelated", "sortName": "unrelated", "status": "ended"},
    {"id": 9, "artistName": "Another Example", "sortName": "another example", "statistics": {}},
]


async def run(arguments: dict[str, Any]) -> tuple[StackFind, FakeContext]:
    context = FakeContext(
        KUMA,
        STACK_FIND,
        {},
        instances=(),
        others={"mus": (LIDARR, {"/api/v1/artist": LIBRARY, "/api/v1/album": []})},
    )
    output = await STACK_FIND.run(context, FindInput.model_validate(arguments))
    assert isinstance(output, StackFind)
    return output, context


async def test_an_artist_is_found_by_name_or_sort_name_and_nothing_else_is_read() -> None:
    output, context = await run({"title": "EXAMPLE"})
    got = [(m.service, m.instance, m.type, m.id, m.detail) for m in output.matches]
    assert got == [
        ("lidarr", "mus", "artist", "7", "continuing, 40 of 48 tracks with files"),
        ("lidarr", "mus", "artist", "9", "status unknown"),
    ]
    assert [m.year for m in output.matches] == [None, None]
    assert sorted((r.method, r.url.path, r.url.query) for _, r in context.read_from) == [
        ("GET", "/api/v1/album", b""),
        ("GET", "/api/v1/artist", b""),
    ]
    [source] = output.sources
    assert (source.service, source.state, source.matches, source.more) == ("lidarr", "ok", 2, False)
    assert "/music" not in output.model_dump_json()
    by_sort, _ = await run({"title": "band, the"})
    assert [m.id for m in by_sort.matches] == ["7"]


async def test_more_artists_than_the_limit_are_reported() -> None:
    output, _ = await run({"title": "example", "limit": 1})
    assert [m.id for m in output.matches] == ["7"]
    assert output.sources[0].more is True


async def test_a_held_value_in_an_artist_name_is_masked_in_the_match() -> None:
    from mcparr.safety.redact import HeldSecrets, holding

    held = HeldSecrets(("Zq9-fake-key-0000", "jsmith"), user_names=("jsmith",))
    named = [{**LIBRARY[0], "artistName": "Band Zq9-fake-key-0000 jsmith 192.0.2.50"}]
    context = FakeContext(
        KUMA,
        STACK_FIND,
        {},
        instances=(),
        others={"mus": (LIDARR, {"/api/v1/artist": named, "/api/v1/album": []})},
    )
    with holding(held):
        output = await STACK_FIND.run(context, FindInput.model_validate({"title": "band"}))
    shown = output.model_dump_json()
    for leaked in ("Zq9-fake-key-0000", "jsmith", "192.0.2.50"):
        assert leaked not in shown
    assert "<<untrusted:lidarr.artist.name>>" in shown


# --- an album by its title ------------------------------------------------------------------------

from mcparr.kinds import lidarr as lidarr_module  # noqa: E402
from mcparr.outbound import client as client_module  # noqa: E402


def unfenced(value: str | None) -> str:
    return re.sub(r"<<untrusted:[^>]*>>|<</>>", "", value or "")


MBID = "0b8d1b3e-6f0e-4a55-9c1d-3f0a1b2c3d4e"


def album(
    number: int, title: str, artist: str = "The Example Band", year: str = "2020", files: int = 10
) -> dict[str, Any]:
    return {
        "id": number,
        "artistId": 7 if artist == "The Example Band" else 70 + number,
        "title": title,
        "albumType": "Album",
        "releaseDate": f"{year}-05-01T00:00:00Z",
        "monitored": True,
        "foreignAlbumId": MBID,
        "artist": {"artistName": artist, "foreignArtistId": MBID, "path": "/music/x"},
        "statistics": {"trackCount": 10, "trackFileCount": files, "sizeOnDisk": 5},
        "images": [{"url": "http://192.0.2.9/x.jpg"}],
    }


async def run_albums(
    albums: list[dict[str, Any]], arguments: dict[str, Any]
) -> tuple[StackFind, FakeContext]:
    context = FakeContext(
        KUMA,
        STACK_FIND,
        {},
        instances=(),
        others={"mus": (LIDARR, {"/api/v1/artist": [], "/api/v1/album": albums})},
    )
    output = await STACK_FIND.run(context, FindInput.model_validate(arguments))
    assert isinstance(output, StackFind)
    return output, context


async def test_an_album_is_found_with_its_artist_year_files_and_ids() -> None:
    output, context = await run_albums(
        [album(31, "Quiet Rivers", year="2021", files=7), album(32, "Other")],
        {"title": "quiet rivers"},
    )
    [m] = output.matches
    assert (m.service, m.type, m.id, unfenced(m.title), m.year, m.musicbrainz_id) == (
        "lidarr",
        "album",
        "7",
        "Quiet Rivers",
        2021,
        MBID,
    )
    detail = unfenced(m.detail)
    for part in ("The Example Band", "7 of 10 tracks with files", "album id 31", "artist id 7"):
        assert part in detail
    assert output.sources[0].detail is None
    assert sorted(r.url.path for _, r in context.read_from) == ["/api/v1/album", "/api/v1/artist"]
    assert "/music/x" not in output.model_dump_json()


async def test_the_same_title_by_several_artists_and_editions_are_all_shown_best_first() -> None:
    albums = [
        album(1, "Quiet Rivers (Deluxe Edition)", "Band A"),
        album(2, "Quiet Rivers", "Band B"),
        album(3, "Quiet Rivers", "Band C", year="1999"),
        album(4, "Quiet Rivers Live", "Band D"),
        album(5, "Unrelated", "Band E"),
    ]
    output, _ = await run_albums(albums, {"title": "QUIET rivers"})
    got = [(unfenced(m.title), unfenced(m.detail).split(",")[0]) for m in output.matches]
    assert got == [
        ("Quiet Rivers", "by Band B"),
        ("Quiet Rivers", "by Band C"),
        ("Quiet Rivers (Deluxe Edition)", "by Band A"),
        ("Quiet Rivers Live", "by Band D"),
    ]


async def test_accents_and_case_are_ignored() -> None:
    output, _ = await run_albums([album(1, "Été Calme")], {"title": "ete CALME"})
    assert [unfenced(m.title) for m in output.matches] == ["Été Calme"]


async def test_a_short_title_that_matches_many_says_there_are_more() -> None:
    albums = [album(n, f"Go {n}", f"Artist {n}") for n in range(1, 31)]
    output, _ = await run_albums(albums, {"title": "go", "limit": 3})
    assert len(output.matches) == 3
    assert output.sources[0].more is True


async def test_no_match_in_a_whole_read_is_a_plain_not_found() -> None:
    output, _ = await run_albums([album(1, "Other")], {"title": "quiet rivers"})
    assert output.matches == []
    assert output.sources[0].more is False
    assert output.sources[0].detail is None
    assert output.own_notes() == []


async def test_a_read_stopped_by_time_keeps_what_it_found_and_says_not_found_is_unproven(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(lidarr_module, "ALBUM_SECONDS", 0.01)

    def slow(request: httpx.Request) -> httpx.Response:
        time.sleep(0.05)
        return httpx.Response(200, json=[album(1, "Quiet Rivers")])

    context = FakeContext(
        KUMA,
        STACK_FIND,
        {},
        instances=(),
        others={"mus": (LIDARR, {"/api/v1/artist": [], "/api/v1/album": slow})},
    )
    output = await STACK_FIND.run(context, FindInput.model_validate({"title": "quiet rivers"}))
    assert isinstance(output, StackFind)
    [source] = output.sources
    assert (source.state, source.more) == ("ok", True)
    assert source.detail is not None
    assert "time limit" in source.detail
    assert "not found is not proven" in source.detail
    assert output.own_notes() == [f"lidarr mus: {source.detail}"]
    assert source.detail in output.text()


async def test_a_read_stopped_by_size_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_module, "MAX_STREAMED_BYTES", 1500)
    albums = [album(n, f"Title {n}") for n in range(1, 40)]
    output, _ = await run_albums(albums, {"title": "title 1"})
    [source] = output.sources
    assert source.more is True
    assert source.detail is not None
    assert "size limit" in source.detail
    assert output.matches == []


async def test_a_failing_album_list_does_not_hide_the_artists() -> None:
    context = FakeContext(
        KUMA,
        STACK_FIND,
        {},
        instances=(),
        others={
            "mus": (
                LIDARR,
                {
                    "/api/v1/artist": LIBRARY,
                    "/api/v1/album": lambda r: httpx.Response(500, json={}),
                },
            )
        },
    )
    output = await STACK_FIND.run(context, FindInput.model_validate({"title": "example"}))
    assert isinstance(output, StackFind)
    assert [m.type for m in output.matches] == ["artist", "artist"]
    assert output.sources[0].more is True
    assert "albums were not read" in (output.sources[0].detail or "")


async def test_lidarr_item_finds_an_album_by_its_title_grouped_by_artist() -> None:
    from mcparr.kinds import lidarr

    context = FakeContext(
        LIDARR,
        lidarr.TOOLS[-1],
        {"/api/v1/album": [album(1, "Quiet Rivers"), album(2, "Quiet Rivers", "Band B")]},
    )
    output = await lidarr.item(context, lidarr.ItemInput.model_validate({"album": "rivers"}))
    assert output.total == 2
    assert output.returned == 2
    assert [(a.id, unfenced(a.name)) for a in output.items] == [
        (7, "The Example Band"),
        (72, "Band B"),
    ]
    assert output.items[0].album_list is not None
    assert output.items[0].album_list[0].tracks_with_files == 10
    assert output.album_search is not None
    assert output.album_search.complete
    assert [r.url.path for r in context.sent] == ["/api/v1/album"]
    with pytest.raises(ValueError, match="either id, name or album"):
        lidarr.ItemInput.model_validate({"album": "x", "name": "y"})


# --- the best matches, one read at a time, and what is kept --------------------------------------


def counted_albums(
    albums: list[dict[str, Any]], calls: list[str], *, slow: bool = False
) -> Callable[[httpx.Request], httpx.Response]:
    """An answer that counts its requests, and with ``slow`` takes a moment to arrive."""
    body = json.dumps(albums).encode()

    async def stream() -> AsyncIterator[bytes]:
        await anyio.sleep(0.05)
        yield body

    def answer(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, content=stream() if slow else body)

    return answer


def stack(answer: Any, credentials: dict[str, str] | None = None) -> FakeContext:
    return FakeContext(
        LIDARR,
        lidarr_module.TOOLS[-1],
        {"/api/v1/artist": [], "/api/v1/album": answer},
        credentials=credentials,
    )


@pytest.mark.parametrize("backwards", [False, True])
async def test_the_newest_of_equal_titles_are_shown_whatever_order_they_come_in(
    backwards: bool,
) -> None:
    albums = [album(n, f"Go Live {n}", f"Artist {n}", year=str(2000 + n)) for n in range(1, 13)]
    if backwards:
        albums.reverse()
    found = await lidarr_module.find_albums(stack(albums), "main", "go live", 3)
    assert [h.album.release_date[:4] for h in found.hits if h.album.release_date] == [
        "2012",
        "2011",
        "2010",
    ]
    assert found.matched == 12


async def test_an_exact_title_beats_a_newer_edition_in_brackets() -> None:
    albums = [
        album(1, "Go Live (Deluxe)", "A", year="2021"),
        album(2, "Go Live", "B", year="1999"),
    ]
    found = await lidarr_module.find_albums(stack(albums), "main", "go live", 1)
    assert [h.album.id for h in found.hits] == [2]


async def test_five_calls_at_once_make_one_read_and_the_next_is_kept_for_a_minute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [1000.0]
    monkeypatch.setattr(lidarr_module, "_clock", lambda: now[0])
    calls: list[str] = []
    context = stack(counted_albums([album(1, "Quiet Rivers")], calls, slow=True))
    results: list[int] = []

    async def ask() -> None:
        results.append((await lidarr_module.find_albums(context, "main", "rivers", 5)).matched)

    async with anyio.create_task_group() as group:
        for _ in range(5):
            group.start_soon(ask)
    assert results == [1] * 5
    assert len(calls) == 1
    now[0] += 59
    again = await lidarr_module.find_albums(context, "main", "rivers", 5)
    assert (len(calls), again.matched, round(again.age)) == (1, 1, 59)
    now[0] += 2
    await lidarr_module.find_albums(context, "main", "rivers", 5)
    assert len(calls) == 2


async def test_a_list_read_a_while_ago_says_so_where_it_found_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [1000.0]
    monkeypatch.setattr(lidarr_module, "_clock", lambda: now[0])
    context = stack([album(1, "Quiet Rivers")])
    first = await lidarr_module.find_albums(context, "main", "nothing", 5)
    assert first.notes() == []
    now[0] += 30
    later = await lidarr_module.find_albums(context, "main", "nothing", 5)
    assert len(later.notes()) == 1
    assert "30 s ago" in later.notes()[0]
    assert (await lidarr_module.find_albums(context, "main", "rivers", 5)).notes() == []


async def test_a_changed_credential_or_instance_is_not_served_from_what_was_kept() -> None:
    calls: list[str] = []
    answer = counted_albums([album(1, "Quiet Rivers")], calls)
    await lidarr_module.find_albums(stack(answer), "main", "rivers", 5)
    await lidarr_module.find_albums(stack(answer), "main", "rivers", 5)
    assert len(calls) == 1
    other_key = stack(answer, credentials={"api_key": "fake-api-key-1111"})
    await lidarr_module.find_albums(other_key, "main", "rivers", 5)
    assert len(calls) == 2
    # The first credential's list was dropped when the second was kept.
    await lidarr_module.find_albums(stack(answer), "main", "rivers", 5)
    assert len(calls) == 3


async def test_a_list_too_long_to_keep_is_read_each_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lidarr_module, "MAX_KEPT_ALBUMS", 2)
    calls: list[str] = []
    context = stack(counted_albums([album(n, f"Title {n}") for n in range(5)], calls))
    await lidarr_module.find_albums(context, "main", "title", 5)
    await lidarr_module.find_albums(context, "main", "title", 5)
    assert len(calls) == 2


async def test_what_is_kept_is_masked_when_it_is_answered_not_when_it_is_kept() -> None:
    from mcparr.safety.redact import HeldSecrets, holding

    context = stack([album(1, "Quiet Zq9-fake-key-0000 Rivers")])
    before = await lidarr_module.find_albums(context, "main", "rivers", 5)
    assert "Zq9-fake-key-0000" in str(before.hits[0].album.title)
    with holding(HeldSecrets(("Zq9-fake-key-0000",))):
        after = await lidarr_module.find_albums(context, "main", "rivers", 5)
    assert "Zq9-fake-key-0000" not in str(after.hits[0].album.title)


async def test_a_row_without_a_readable_title_is_not_counted_as_read() -> None:
    rows = [album(1, "Quiet Rivers"), {**album(2, "x"), "title": None}]
    found = await lidarr_module.find_albums(stack(rows), "main", "nothing", 5)
    assert (found.read, found.unreadable, found.complete) == (1, 1, False)
    assert "not found is not proven" in found.notes()[0]


async def test_albums_with_no_artist_id_are_not_merged_into_one_entry() -> None:
    rows = []
    for n in (1, 2):
        row = album(n, f"Quiet Rivers {n}")
        del row["artistId"]
        del row["artist"]
        rows.append(row)
    output = await lidarr_module.item(
        stack(rows), lidarr_module.ItemInput.model_validate({"album": "quiet"})
    )
    assert output.returned == 2


async def test_lidarr_item_says_where_its_album_read_stopped_early(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(lidarr_module, "ALBUM_SECONDS", 0.01)

    def slow(request: httpx.Request) -> httpx.Response:
        time.sleep(0.05)
        return httpx.Response(200, json=[album(1, "Quiet Rivers")])

    output = await lidarr_module.item(
        stack(slow), lidarr_module.ItemInput.model_validate({"album": "quiet"})
    )
    [note] = output.own_notes()
    assert "not found is not proven" in note
    assert note in output.text()


async def test_one_album_over_a_mebibyte_says_what_happened() -> None:
    huge = {**album(1, "Quiet Rivers"), "overview": "x" * (1024 * 1024 + 10)}
    output, _ = await run_albums([huge], {"title": "rivers"})
    [source] = output.sources
    assert source.state == "ok"
    assert "longer than MCParr reads" in (source.detail or "")


async def test_a_title_with_a_bracketed_edition_beats_a_newer_title_that_only_holds_it() -> None:
    albums = [
        album(1, "Go Live Tonight", "A", year="2021"),
        album(2, "Go Live (Deluxe Edition)", "B", year="1999"),
    ]
    found = await lidarr_module.find_albums(stack(albums), "main", "go live", 1)
    assert [h.album.id for h in found.hits] == [2]


# --- one source of the sentences, what is kept, and what waiters get -----------------------------


async def test_stack_find_says_how_old_the_list_is_where_it_found_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [1000.0]
    monkeypatch.setattr(lidarr_module, "_clock", lambda: now[0])
    first, _ = await run_albums([album(1, "Quiet Rivers")], {"title": "nothing"})
    assert first.sources[0].detail is None
    now[0] += 40
    later, _ = await run_albums([album(1, "Quiet Rivers")], {"title": "nothing"})
    assert "40 s ago" in (later.sources[0].detail or "")
    assert "40 s ago" in later.text()
    assert later.own_notes() == [f"lidarr mus: {later.sources[0].detail}"]


async def test_stack_find_names_a_row_with_no_title_and_does_not_claim_a_limit() -> None:
    rows = [album(1, "Quiet Rivers"), {**album(2, "x"), "title": None}]
    output, _ = await run_albums(rows, {"title": "nothing"})
    detail = output.sources[0].detail or ""
    assert "1 albums had no title" in detail
    assert "limit" not in detail
    assert "0 albums" not in detail


async def test_a_row_with_no_id_is_counted_with_the_list_on_every_call() -> None:
    no_id = album(2, "Quiet Rivers Two")
    del no_id["id"]
    context = stack([album(1, "Quiet Rivers"), no_id])
    for _ in range(2):
        found = await lidarr_module.find_albums(context, "main", "rivers", 5)
        assert (found.read, found.unreadable, found.matched) == (1, 1, 1)


async def test_an_answer_with_no_readable_album_is_an_error_not_an_empty_list() -> None:
    output, _ = await run_albums([{"foo": 1}], {"title": "rivers"})
    assert "not in the expected shape" in (output.sources[0].detail or "")


async def test_a_list_that_stopped_early_is_not_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lidarr_module, "ALBUM_SECONDS", 0.0)
    calls: list[str] = []
    answer = counted_albums([album(n, f"Title {n}") for n in range(3)], calls)
    context = stack(answer)
    first = await lidarr_module.find_albums(context, "main", "title", 5)
    assert first.stopped_by == "time"
    monkeypatch.setattr(lidarr_module, "ALBUM_SECONDS", 8.0)
    second = await lidarr_module.find_albums(context, "main", "title", 5)
    assert (len(calls), second.stopped_by, second.matched) == (2, None, 3)


async def test_a_list_is_dropped_when_its_minute_is_over_and_when_the_server_stops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [1000.0]
    monkeypatch.setattr(lidarr_module, "_clock", lambda: now[0])
    context = FakeContext(
        LIDARR,
        lidarr_module.TOOLS[-1],
        {"/api/v1/album": [album(1, "Quiet Rivers")]},
        instances=("a", "b"),
    )
    await lidarr_module.find_albums(context, "a", "rivers", 5)
    now[0] += 61
    await lidarr_module.find_albums(context, "b", "rivers", 5)
    assert {k[0] for k in lidarr_module._KEPT} == {"b"}
    lidarr_module.forget_albums()
    assert not lidarr_module._KEPT


async def test_no_more_than_four_instances_are_kept() -> None:
    names = ("a", "b", "c", "d", "e")
    context = FakeContext(
        LIDARR,
        lidarr_module.TOOLS[-1],
        {"/api/v1/album": [album(1, "Quiet Rivers")]},
        instances=names,
    )
    for name in names:
        await lidarr_module.find_albums(context, name, "rivers", 5)
    assert len(lidarr_module._KEPT) == lidarr_module.MAX_KEPT_INSTANCES
    assert {k[0] for k in lidarr_module._KEPT} == {"b", "c", "d", "e"}


async def test_calls_that_wait_for_a_read_that_fails_get_its_error_and_lidarr_is_asked_once() -> (
    None
):
    calls: list[str] = []

    async def stream() -> AsyncIterator[bytes]:
        await anyio.sleep(0.05)
        yield b"{}"

    def failing(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, content=stream())

    context = stack(failing)
    errors: list[str] = []

    async def ask() -> None:
        try:
            await lidarr_module.find_albums(context, "main", "rivers", 5)
        except ServiceError as error:
            errors.append(error.reason)

    async with anyio.create_task_group() as group:
        for _ in range(3):
            group.start_soon(ask)
    assert len(calls) == 1
    assert len(errors) == 3
    # The failure is not kept: the next call asks again.
    await ask()
    assert len(calls) == 2

"""Lidarr's artists in ``stack_find``: its own library only, matched as ``lidarr_item`` matches."""

from __future__ import annotations

import re
import time
from typing import Any

import httpx
import pytest
from kind_harness import FakeContext

from mcparr.kinds.kuma import KUMA
from mcparr.kinds.lidarr import LIDARR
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

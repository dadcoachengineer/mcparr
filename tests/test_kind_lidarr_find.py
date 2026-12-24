"""Lidarr's artists in ``stack_find``: its own library only, matched as ``lidarr_item`` matches."""

from __future__ import annotations

from typing import Any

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
        KUMA, STACK_FIND, {}, instances=(), others={"mus": (LIDARR, {"/api/v1/artist": LIBRARY})}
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
    assert [(r.method, r.url.path, r.url.query) for _, r in context.read_from] == [
        ("GET", "/api/v1/artist", b"")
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
        KUMA, STACK_FIND, {}, instances=(), others={"mus": (LIDARR, {"/api/v1/artist": named})}
    )
    with holding(held):
        output = await STACK_FIND.run(context, FindInput.model_validate({"title": "band"}))
    shown = output.model_dump_json()
    for leaked in ("Zq9-fake-key-0000", "jsmith", "192.0.2.50"):
        assert leaked not in shown
    assert "<<untrusted:lidarr.artist.name>>" in shown

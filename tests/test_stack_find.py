"""stack_find: a title across stored data only, each source on its own R1 list, one failure
reported beside the others."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from kind_harness import FakeContext, call, dumped
from pydantic import ValidationError
from test_kind_calibreweb import SECOND, entry, feed

from mcparr.kinds import KINDS
from mcparr.kinds.calibreweb import CALIBREWEB
from mcparr.kinds.kuma import KUMA
from mcparr.kinds.plex import PLEX
from mcparr.kinds.radarr import RADARR
from mcparr.kinds.readmeabook import READMEABOOK
from mcparr.kinds.sonarr import SONARR
from mcparr.service import allowed_for, build_registry
from mcparr.tools import find as fd
from mcparr.tools.find import STACK_FIND, FindInput, StackFind
from mcparr.tools.registry import ToolError
from mcparr.tools.stack import StackSources
from mcparr.web.tools import requests_of

pytestmark = pytest.mark.anyio

UUID = "0f8fad5b-d9cb-469f-a165-70867728950e"

SERIES = [
    {
        "id": 1,
        "title": "The Expanse",
        "year": 2015,
        "status": "ended",
        "statistics": {"episodeCount": 62, "episodeFileCount": 60},
        "path": "/tv/The Expanse",
    },
    {"id": 2, "title": "Other Show", "alternateTitles": [{"title": "Expanse Abroad"}]},
    {"id": 3, "title": "Unrelated"},
]
MOVIES = [
    {"id": 7, "title": "Amélie", "year": 2001, "hasFile": True, "path": "/movies/Amelie"},
    {"id": 8, "title": "Expanse: The Movie", "year": 2030, "hasFile": False},
]


def plex_section(request: httpx.Request) -> httpx.Response:
    wanted = request.url.params["title"]
    section = request.url.path.split("/")[3]
    sections: dict[str, list[dict[str, Any]]] = {
        "1": [
            {"ratingKey": "10", "type": "movie", "title": "The Expanse Documentary", "year": 2019},
            # Plex may return an item that does not hold the text: it is dropped.
            {"ratingKey": "11", "type": "movie", "title": "Expanding"},
        ],
        "2": [{"ratingKey": "20", "type": "show", "title": "The Expanse", "year": 2015}],
        "3": [
            {
                "ratingKey": "30",
                "type": "album",
                "title": "Leviathan Wakes",
                "originalTitle": "The Expanse 1",
                "parentTitle": "James S. A. Corey",
            }
        ],
    }
    items = sections[section]
    assert wanted
    return httpx.Response(
        200, json={"MediaContainer": {"totalSize": len(items), "Metadata": items}}
    )


PLEX_ANSWERS = {
    "/library/sections": {
        "MediaContainer": {
            "Directory": [
                {"key": "1", "type": "movie", "title": "Films"},
                {"key": "2", "type": "show", "title": "TV"},
                {"key": "3", "type": "artist", "title": "Audiobooks"},
                {"key": "4", "type": "photo", "title": "Pictures"},
            ]
        }
    },
    "/library/sections/1/all": plex_section,
    "/library/sections/2/all": plex_section,
    "/library/sections/3/all": plex_section,
}

REQUESTED = {
    "requests": [
        {
            "id": UUID,
            "type": "audiobook",
            "status": "downloaded",
            "audiobook": {"title": "Leviathan Wakes: The Expanse", "author": "James S. A. Corey"},
            "user": {"plexUsername": "someone@example.com"},
        },
        {"id": UUID, "type": "ebook", "status": "failed", "audiobook": {"title": "Unrelated"}},
        {"id": UUID, "type": "ebook", "status": "failed", "audiobook": "not a book"},
    ],
    "counts": {"all": 3},
}

EXPANSE_BOOK = entry(title="The Expanse Companion", authors=("Example Author",))


def others(**override: Any) -> dict[str, Any]:
    found = {
        "son": (SONARR, {"/api/v3/series": SERIES}),
        "rad": (RADARR, {"/api/v3/movie": MOVIES}),
        "px": (PLEX, PLEX_ANSWERS),
        "cw": (CALIBREWEB, {"/opds/search": feed(EXPANSE_BOOK, SECOND)}),
        "rmab": (READMEABOOK, {"/api/requests": REQUESTED}),
    }
    found.update(override)
    return found


async def run(arguments: dict[str, Any], **override: Any) -> tuple[StackFind, FakeContext]:
    context = FakeContext(KUMA, STACK_FIND, {}, instances=(), others=others(**override))
    output = await STACK_FIND.run(context, FindInput.model_validate(arguments))
    assert isinstance(output, StackFind)
    return output, context


def fenced(service: str, field: str, value: str) -> str:
    return f"<<untrusted:{service}.{field}>>{value}<</>>"


# --- what it may send (R1) -----------------------------------------------------------------------


def test_it_reads_only_named_rules_of_these_kinds() -> None:
    assert dict(STACK_FIND.reads) == {
        "sonarr": ("library",),
        "radarr": ("library",),
        "plex": ("sections", "titles", "albums"),
        "calibreweb": ("search",),
        "readmeabook": ("requests",),
    }
    assert allowed_for(STACK_FIND, KINDS) == {
        kind: frozenset(names) for kind, names in STACK_FIND.reads
    }
    # stack_health still probes every kind and reads nothing else.
    registry = build_registry(KINDS, StackSources(instances=tuple, kinds=KINDS, messages=list))
    health = registry.tools["stack_health"]
    assert allowed_for(health, KINDS) == {
        name: frozenset(kind.probe_requests) for name, kind in KINDS.items()
    }
    assert "stack_find" in registry.names


async def test_every_request_is_a_stored_data_read() -> None:
    _, context = await run({"title": "Expanse"})
    sent = sorted((i, r.method, r.url.path, r.url.query.decode()) for i, r in context.read_from)
    assert sent == [
        ("cw", "GET", "/opds/search", "query=Expanse"),
        ("px", "GET", "/library/sections", ""),
        (
            "px",
            "GET",
            "/library/sections/1/all",
            "X-Plex-Container-Start=0&title=Expanse&X-Plex-Container-Size=5",
        ),
        (
            "px",
            "GET",
            "/library/sections/2/all",
            "X-Plex-Container-Start=0&title=Expanse&X-Plex-Container-Size=5",
        ),
        (
            "px",
            "GET",
            "/library/sections/3/all",
            "X-Plex-Container-Start=0&type=9&title=Expanse&X-Plex-Container-Size=5",
        ),
        ("rad", "GET", "/api/v3/movie", ""),
        ("rmab", "GET", "/api/requests", "take=100"),
        ("son", "GET", "/api/v3/series", ""),
    ]


# --- what it finds -------------------------------------------------------------------------------


async def test_a_title_is_found_across_the_stack() -> None:
    output, _ = await run({"title": "  expanse "})
    got = [(m.service, m.instance, m.type, m.id, m.title, m.year, m.detail) for m in output.matches]
    assert got == [
        (
            "sonarr",
            "son",
            "series",
            "1",
            fenced("sonarr", "series.title", "The Expanse"),
            2015,
            "ended, 60 of 62 episodes with files",
        ),
        (
            "sonarr",
            "son",
            "series",
            "2",
            fenced("sonarr", "series.title", "Other Show"),
            None,
            "status unknown",
        ),
        (
            "radarr",
            "rad",
            "movie",
            "8",
            fenced("radarr", "movie.title", "Expanse: The Movie"),
            2030,
            "no file",
        ),
        (
            "plex",
            "px",
            "movie",
            "10",
            fenced("plex", "item.title", "The Expanse Documentary"),
            2019,
            "in " + fenced("plex", "item.library", "Films"),
        ),
        (
            "plex",
            "px",
            "show",
            "20",
            fenced("plex", "item.title", "The Expanse"),
            2015,
            "in " + fenced("plex", "item.library", "TV"),
        ),
        (
            "plex",
            "px",
            "album",
            "30",
            fenced("plex", "item.title", "Leviathan Wakes"),
            None,
            "in " + fenced("plex", "item.library", "Audiobooks"),
        ),
        (
            "calibreweb",
            "cw",
            "book",
            "42",
            fenced("calibreweb", "book.title", "The Expanse Companion"),
            2001,
            "by " + fenced("calibreweb", "book.author", "Example Author"),
        ),
        (
            "calibreweb",
            "cw",
            "book",
            "7",
            output.matches[7].title,
            None,
            output.matches[7].detail,
        ),
        (
            "readmeabook",
            "rmab",
            "request",
            UUID,
            fenced("readmeabook", "request.title", "Leviathan Wakes: The Expanse"),
            None,
            "audiobook, downloaded, by "
            + fenced("readmeabook", "request.author", "James S. A. Corey"),
        ),
    ]
    assert [(s.service, s.state, s.matches, s.more) for s in output.sources] == [
        ("sonarr", "ok", 2, False),
        ("radarr", "ok", 1, False),
        ("plex", "ok", 3, False),
        ("calibreweb", "ok", 2, False),
        ("readmeabook", "ok", 1, False),
    ]
    out = dumped(output) + output.text()
    for leak in ("/tv/", "/movies/", "someone@example.com", "/media/books/secret.epub"):
        assert leak not in out


async def test_a_large_radarr_library_is_searched() -> None:
    # Over the 16 MiB whole-response limit (#99): the library is read one movie at a time.
    filler = [{"id": n, "title": f"Film {n}", "overview": "o" * 3000} for n in range(10, 6010)]
    body = json.dumps(filler + MOVIES).encode()
    assert len(body) > 16 * 1024 * 1024
    output, _ = await run({"title": "expanse"}, rad=(RADARR, {"/api/v3/movie": body}))
    radarr = next(s for s in output.sources if s.service == "radarr")
    assert (radarr.state, radarr.matches) == ("ok", 1)
    assert ("radarr", "8") in [(m.service, m.id) for m in output.matches]


@pytest.mark.parametrize("title", ["AMELIE", "amélie", "Ame\u0301lie"])
async def test_accents_and_case_are_ignored_where_mcparr_matches(title: str) -> None:
    output, _ = await run({"title": title})
    assert ("radarr", "7") in [(m.service, m.id) for m in output.matches]


async def test_readmeabook_titles_ignore_accents_and_case() -> None:
    requested = {"requests": [{"id": UUID, "audiobook": {"title": "Café Stories"}}]}
    output, _ = await run({"title": "CAFE"}, rmab=(READMEABOOK, {"/api/requests": requested}))
    assert [(m.service, m.id) for m in output.matches if m.service == "readmeabook"] == [
        ("readmeabook", UUID)
    ]


async def test_each_instance_keeps_its_limit_and_says_if_there_were_more() -> None:
    output, _ = await run({"title": "expanse", "limit": 1})
    by = {s.service: (s.matches, s.more) for s in output.sources}
    assert by == {
        "sonarr": (1, True),
        "radarr": (1, False),
        "plex": (1, True),
        "calibreweb": (1, True),
        "readmeabook": (1, False),
    }
    assert len(output.matches) == 5


async def test_a_failing_source_is_reported_beside_the_others() -> None:
    def broken(_: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom fake-api-key-0000")

    output, _ = await run(
        {"title": "expanse"},
        son=(SONARR, {"/api/v3/series": broken}),
        rad=(RADARR, {"/api/v3/movie": {"not": "a list"}}),
    )
    states = {s.service: (s.state, s.detail) for s in output.sources}
    assert states["sonarr"][0] == "error"
    assert states["radarr"][0] == "error"
    assert states["plex"] == ("ok", None)
    assert "fake-api-key-0000" not in dumped(output) + output.text()
    assert "sonarr son: error" in output.text()
    assert {m.service for m in output.matches} == {"plex", "calibreweb", "readmeabook"}


async def test_a_calibreweb_feed_over_the_cap_fails_that_source_alone() -> None:
    padding = f"<padding>{'x' * (4 * 2**20)}</padding>"
    output, _ = await run(
        {"title": "expanse"}, cw=(CALIBREWEB, {"/opds/search": feed(entry(extra=padding))})
    )
    states = {s.service: s.state for s in output.sources}
    assert states["calibreweb"] == "error"
    assert {state for service, state in states.items() if service != "calibreweb"} == {"ok"}
    assert "calibreweb" not in {m.service for m in output.matches}
    assert {"sonarr", "radarr", "plex", "readmeabook"} <= {m.service for m in output.matches}


async def test_a_slow_source_times_out_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fd, "DEADLINE_SECONDS", 0.05)

    async def slow(_: Any, __: str, ___: str, ____: int) -> fd.Found:
        import anyio

        await anyio.sleep(5)
        raise AssertionError

    monkeypatch.setattr(fd, "FINDERS", (("sonarr", slow), *fd.FINDERS[1:]))
    output, _ = await run({"title": "expanse"})
    assert output.sources[0].state == "timed_out"
    assert output.sources[1].state == "ok"


async def test_an_unexpected_failure_is_reported_not_raised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def odd(_: Any, __: str, ___: str, ____: int) -> fd.Found:
        raise KeyError("x")

    monkeypatch.setattr(fd, "FINDERS", (("sonarr", odd), *fd.FINDERS[1:]))
    output, _ = await run({"title": "expanse"})
    assert (output.sources[0].state, output.sources[0].detail) == ("error", "unexpected response")


async def test_no_instances_find_nothing() -> None:
    context = FakeContext(KUMA, STACK_FIND, {}, instances=())
    output = await STACK_FIND.run(context, FindInput(title="x"))
    assert isinstance(output, StackFind)
    assert (output.matches, output.sources) == ([], [])
    assert output.text() == "stack_find: 0 matches"


@pytest.mark.parametrize(
    "arguments",
    [{"title": ""}, {"title": "x" * 201}, {"title": "x", "limit": 0}, {"title": "x", "limit": 11}],
)
def test_arguments_are_bounded(arguments: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        FindInput.model_validate(arguments)


async def test_a_blank_title_is_refused_before_any_request() -> None:
    with pytest.raises(ToolError, match="not a space"):
        await run({"title": "   "})


def test_a_registry_without_all_its_kinds_leaves_it_out() -> None:
    kinds = {"sonarr": SONARR, "kuma": KUMA}
    registry = build_registry(kinds, StackSources(instances=tuple, kinds=kinds, messages=list))
    assert "stack_find" not in registry.names
    assert "stack_health" in registry.names


async def test_every_source_keeps_to_the_limit() -> None:
    def few(_: httpx.Request) -> httpx.Response:
        # Plex says there are more than it sent.
        items = [{"ratingKey": "10", "type": "movie", "title": "Expanse One"}]
        return httpx.Response(200, json={"MediaContainer": {"totalSize": 9, "Metadata": items}})

    sections = {"MediaContainer": {"Directory": [{"key": "1", "type": "movie", "title": "Films"}]}}
    movies = [{"id": n, "title": f"Expanse {n}"} for n in (1, 2)]
    book = {"title": "Expanse", "author": "A"}
    requested = {"requests": [{"id": UUID, "audiobook": book}, {"id": UUID, "audiobook": book}]}
    authors = ("One", "Two", "Three", "Four")
    output, _ = await run(
        {"title": "expanse", "limit": 1},
        rad=(RADARR, {"/api/v3/movie": movies}),
        px=(PLEX, {"/library/sections": sections, "/library/sections/1/all": few}),
        rmab=(READMEABOOK, {"/api/requests": requested}),
        cw=(CALIBREWEB, {"/opds/search": feed(entry(title="Expanse", authors=authors))}),
    )
    by = {s.service: (s.matches, s.more) for s in output.sources}
    assert by["radarr"] == (1, True)
    assert by["plex"] == (1, True)
    assert by["readmeabook"] == (1, True)
    [book_match] = [m for m in output.matches if m.service == "calibreweb"]
    assert book_match.detail is not None
    assert "Three" in book_match.detail
    assert "Four" not in book_match.detail


def test_the_tools_page_lists_exactly_what_the_server_allows() -> None:
    listed = {(r["kind"], r["method"], r["path"]) for r in requests_of(STACK_FIND, KINDS)}
    assert listed == {
        ("sonarr", "GET", "/api/v3/series"),
        ("radarr", "GET", "/api/v3/movie"),
        ("plex", "GET", "/library/sections"),
        ("plex", "GET", "/library/sections/{section:int}/all"),
        ("calibreweb", "GET", "/opds/search"),
        ("readmeabook", "GET", "/api/requests"),
    }
    assert len(requests_of(STACK_FIND, KINDS)) == 7  # titles and albums share a path
    registry = build_registry(KINDS, StackSources(instances=tuple, kinds=KINDS, messages=list))
    for spec in registry.tools.values():
        allowed = allowed_for(spec, KINDS)
        views = requests_of(spec, KINDS)
        assert sum(len(names) for names in allowed.values()) == len(views), spec.name
        assert {r["kind"] for r in views} <= set(allowed), spec.name


@pytest.mark.parametrize("title", ["́", " ́̈ "])
async def test_a_title_that_folds_to_nothing_is_refused(title: str) -> None:
    with pytest.raises(ToolError, match="not a space"):
        await run({"title": title})


@pytest.mark.parametrize("kind", [SONARR, RADARR])
async def test_the_item_tools_refuse_a_title_that_folds_to_nothing(kind: Any) -> None:
    with pytest.raises(ToolError, match="not a space"):
        await call(kind, f"{kind.name}_item", {}, {"title": "́"})


async def test_a_full_page_of_requests_may_hide_older_matches() -> None:
    full = {"requests": [{"id": UUID, "audiobook": {"title": "Other"}}] * 100}
    output, _ = await run({"title": "expanse"}, rmab=(READMEABOOK, {"/api/requests": full}))
    [rmab] = [s for s in output.sources if s.service == "readmeabook"]
    assert (rmab.matches, rmab.more) == (0, True)
    almost = {"requests": [{"id": UUID, "audiobook": {"title": "Other"}}] * 99}
    output, _ = await run({"title": "expanse"}, rmab=(READMEABOOK, {"/api/requests": almost}))
    [rmab] = [s for s in output.sources if s.service == "readmeabook"]
    assert (rmab.matches, rmab.more) == (0, False)

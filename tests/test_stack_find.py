"""stack_find: a title across stored data only, each source on its own R1 list, one failure
reported beside the others."""

from __future__ import annotations

import json
import logging
import unicodedata
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
import yaml
from kind_harness import FakeContext, call, dumped, like_emby
from pydantic import ValidationError
from test_kind_calibreweb import SECOND, entry, feed
from test_kind_openaudible_library import PATH_SENTINEL, SENTINELS, book, file_entry

from mcparr.cli import tool_names
from mcparr.kinds import KINDS
from mcparr.kinds.calibreweb import CALIBREWEB
from mcparr.kinds.common import fold
from mcparr.kinds.kuma import KUMA
from mcparr.kinds.openaudible import OPENAUDIBLE
from mcparr.kinds.plex import PLEX
from mcparr.kinds.radarr import RADARR
from mcparr.kinds.readmeabook import READMEABOOK
from mcparr.kinds.sonarr import SONARR
from mcparr.logins import LoginLocks
from mcparr.runtime import load_runtime
from mcparr.safety.redact import HeldSecrets, holding
from mcparr.service import _Context, allowed_for, build_registry
from mcparr.tools import find as fd
from mcparr.tools.find import STACK_FIND, FindInput, StackFind
from mcparr.tools.registry import ToolContext, ToolError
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


async def run(
    arguments: dict[str, Any],
    options: dict[str, dict[str, Any]] | None = None,
    **override: Any,
) -> tuple[StackFind, FakeContext]:
    """``options`` holds the options of file-read instances, by instance."""
    context = FakeContext(
        KUMA, STACK_FIND, {}, instances=(), others=others(**override), other_options=options
    )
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
        "lidarr": ("library", "albums"),
        "plex": ("sections", "titles", "albums"),
        "jellyfin": ("titles",),
        "emby": ("titles",),
        "calibreweb": ("search",),
        "readmeabook": ("requests",),
        "openaudible": (),
    }
    # OpenAudible's options and files only: its client would hold no rule at all.
    assert allowed_for(STACK_FIND, KINDS)["openaudible"] == frozenset()
    assert allowed_for(STACK_FIND, KINDS) == {
        kind: frozenset(names) for kind, names in STACK_FIND.reads
    }
    # stack_health probes every kind and, for an app with a list of its own warnings (#450), reads
    # that list; nothing else.
    registry = build_registry(KINDS, StackSources(instances=tuple, kinds=KINDS, messages=list))
    health = registry.tools["stack_health"]
    assert allowed_for(health, KINDS) == {
        name: frozenset(kind.probe_requests)
        | frozenset(kind.roster_requests)
        | frozenset(kind.warning_requests)
        | frozenset(kind.place_requests)
        for name, kind in KINDS.items()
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
            "X-Plex-Container-Start=0&includeGuids=1&title=Expanse&X-Plex-Container-Size=5",
        ),
        (
            "px",
            "GET",
            "/library/sections/2/all",
            "X-Plex-Container-Start=0&includeGuids=1&title=Expanse&X-Plex-Container-Size=5",
        ),
        (
            "px",
            "GET",
            "/library/sections/3/all",
            "X-Plex-Container-Start=0&type=9&includeGuids=1&title=Expanse&X-Plex-Container-Size=5",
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
            # Sonarr's list sends no statistics for a series with no episodes.
            "status unknown, 0 of 0 episodes with files",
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
        ("calibreweb", "ok", 1, False),
        ("readmeabook", "ok", 1, False),
    ]
    out = dumped(output) + output.text()
    for leak in ("/tv/", "/movies/", "someone@example.com", "/media/books/secret.epub"):
        assert leak not in out


async def test_jellyfin_is_searched_by_its_own_title_search() -> None:
    from mcparr.kinds.jellyfin import JELLYFIN

    def titles(request: httpx.Request) -> httpx.Response:
        assert request.url.params["searchTerm"] == "expanse"
        rows = [
            {"Id": "a" * 32, "Type": "Series", "Name": "The Expanse", "ProductionYear": 2015},
            {"Id": "b" * 32, "Type": "Movie", "Name": "Not a match"},
        ]
        return httpx.Response(200, json={"Items": rows, "TotalRecordCount": 2})

    output, _ = await run({"title": "expanse"}, jf=(JELLYFIN, {"/Items": titles}))
    [match] = [m for m in output.matches if m.service == "jellyfin"]
    assert (match.type, match.id, match.year) == ("show", "a" * 32, 2015)
    assert match.title == fenced("jellyfin", "item.title", "The Expanse")
    jellyfin = next(s for s in output.sources if s.service == "jellyfin")
    assert (jellyfin.state, jellyfin.matches) == ("ok", 1)


async def test_emby_is_searched_by_its_own_title_search() -> None:
    from mcparr.kinds.emby import EMBY

    def titles(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/emby/Items"
        assert request.url.params["SearchTerm"] == "expanse"
        rows = [{"Id": "4001", "Type": "Series", "Name": "The Expanse", "ProductionYear": 2015}]
        return httpx.Response(200, json={"Items": rows, "TotalRecordCount": 1})

    output, _ = await run({"title": "expanse"}, em=(EMBY, {"/emby/Items": like_emby(titles)}))
    [match] = [m for m in output.matches if m.service == "emby"]
    assert (match.type, match.id, match.year) == ("show", "4001", 2015)
    emby = next(s for s in output.sources if s.service == "emby")
    assert (emby.state, emby.matches) == ("ok", 1)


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


async def test_a_book_that_matched_only_in_a_field_not_shown_is_not_a_match() -> None:
    output, _ = await run({"title": "expanse"})
    assert [m.id for m in output.matches if m.service == "calibreweb"] == ["42"]


async def test_each_instance_keeps_its_limit_and_says_if_there_were_more() -> None:
    output, _ = await run({"title": "expanse", "limit": 1})
    by = {s.service: (s.matches, s.more) for s in output.sources}
    assert by == {
        "sonarr": (1, True),
        "radarr": (1, False),
        "plex": (1, True),
        "calibreweb": (1, False),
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


async def test_a_tool_error_that_holds_a_credential_is_masked_as_any_text_is() -> None:
    # Both ``redact`` and the masker hide the key; only the masker hides it in any case and in
    # every line (#333).
    async def finder(*_: Any) -> Any:
        raise ToolError("login failed for ZetaPlex\nsecond line")

    with holding(HeldSecrets(["zetaplex"])):
        [matches, source] = await fd._one(
            cast(ToolContext, object()), "sonarr", finder, "son", "expanse", 5
        )
    assert matches == []
    assert source.state == "error"
    assert source.detail == "login failed for [REDACTED]\nsecond line"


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
    # The limit holds for each source, so it leaves the others time on a slow machine.
    monkeypatch.setattr(fd, "DEADLINE_SECONDS", 2.0)

    async def slow(_: Any, __: str, ___: str, ____: int) -> fd.Found:
        import anyio

        await anyio.sleep(60)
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
        ("lidarr", "GET", "/api/v1/artist"),
        ("lidarr", "GET", "/api/v1/album"),
        ("plex", "GET", "/library/sections"),
        ("plex", "GET", "/library/sections/{section:int}/all"),
        ("jellyfin", "GET", "/Items"),
        ("emby", "GET", "/emby/Items"),
        ("calibreweb", "GET", "/opds/search"),
        ("readmeabook", "GET", "/api/requests"),
    }
    assert len(requests_of(STACK_FIND, KINDS)) == 11  # titles and albums share a path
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


# --- OpenAudible's library file ------------------------------------------------------------------


def openaudible(tmp_path: Path, books: object, *, named: bool = True) -> dict[str, Any]:
    """An OpenAudible instance's options, its library file holding ``books`` if ``named``."""
    library = tmp_path / "books.json"
    library.write_text(json.dumps(books), encoding="utf-8")
    options: dict[str, Any] = {"status_file": "/oa/status.json", "log_file": "/oa/log.txt"}
    if named:
        options["library_file"] = str(library)
    return options


async def test_openaudibles_library_is_searched_by_title(tmp_path: Path) -> None:
    books = [book(title="Expanse Example"), book(title="Unrelated"), book(title="Expanse Two")]
    output, context = await run(
        {"title": "EXPANSE", "limit": 1},
        {"oa": openaudible(tmp_path, books)},
        oa=(OPENAUDIBLE, {}),
    )
    [found] = [m for m in output.matches if m.service == "openaudible"]
    assert (found.instance, found.type, found.id, found.title, found.year, found.detail) == (
        "oa",
        "audiobook",
        None,
        fenced("openaudible", "book.title", "Expanse Example"),
        2021,
        "by "
        + fenced("openaudible", "book.author", "Alice Example")
        + ", narrated by "
        + fenced("openaudible", "book.narrator", "Bob Example")
        + ", series "
        + fenced("openaudible", "book.series", "The Example Saga")
        + " book "
        + fenced("openaudible", "book.series_sequence", "2")
        + ", 11 h 7 min",
    )
    [source] = [s for s in output.sources if s.service == "openaudible"]
    assert (source.instance, source.state, source.matches, source.more) == ("oa", "ok", 1, True)
    # It sends no request: only the other services' stored-data reads.
    assert "oa" not in {instance for instance, _ in context.read_from}
    assert f"openaudible oa: audiobook {found.title} (2021), by " in output.text()
    # The default book's files list holds no entry of audio: nothing is said of what it lists.
    assert found.audio_types == []
    assert "lists audio" not in output.text()
    assert {m.audio_types for m in output.matches if m.service != "openaudible"} == {None}


async def test_the_audio_types_openaudible_lists_for_a_book_are_said_as_listed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    files = [
        file_entry(type="M4B"),
        file_entry(type="AAX"),
        file_entry(kind="image", type="ART"),
        file_entry(type=None),
        file_entry(type="m4b"),
    ]
    books = [book(title="Expanse Example", files=files), book(title="Expanse Bare", files=[])]
    with caplog.at_level(logging.DEBUG):
        output, _ = await run(
            {"title": "expanse"}, {"oa": openaudible(tmp_path, books)}, oa=(OPENAUDIBLE, {})
        )
    listed, bare = [m for m in output.matches if m.service == "openaudible"]
    aax, m4b = (fenced("openaudible", "book.audio_type", t) for t in ("AAX", "M4B"))
    assert listed.audio_types == [aax, m4b]
    assert listed.detail is not None
    assert listed.detail.endswith(f", 11 h 7 min, OpenAudible lists audio: {aax}, {m4b}")
    assert f"OpenAudible lists audio: {aax}, {m4b}" in output.text()
    assert bare.audio_types == []
    assert bare.detail is not None
    assert "lists audio" not in bare.detail
    shown = dumped(output) + output.text() + caplog.text
    for value in (PATH_SENTINEL, "secret-folder", "Fake_Path_Sentinel"):
        assert value not in shown, value


async def test_a_book_with_little_known_has_a_short_detail(tmp_path: Path) -> None:
    books = [{"title": "Expanse Bare"}, {"title": "Expanse Series", "series_sequence": "3"}]
    output, _ = await run(
        {"title": "expanse"}, {"oa": openaudible(tmp_path, books)}, oa=(OPENAUDIBLE, {})
    )
    found = [(m.year, m.detail) for m in output.matches if m.service == "openaudible"]
    assert found == [(None, None), (None, None)]


async def test_no_openaudible_field_off_the_list_comes_back(tmp_path: Path) -> None:
    output, _ = await run(
        {"title": "voyage"}, {"oa": openaudible(tmp_path, [book()])}, oa=(OPENAUDIBLE, {})
    )
    assert [m.service for m in output.matches].count("openaudible") == 1
    shown = dumped(output) + output.text()
    for value in SENTINELS:
        assert value not in shown, value


async def test_an_openaudible_instance_with_no_library_file_is_not_searched(
    tmp_path: Path,
) -> None:
    output, _ = await run(
        {"title": "voyage"},
        {"oa": openaudible(tmp_path, [book()], named=False)},
        oa=(OPENAUDIBLE, {}),
    )
    assert "openaudible" not in {s.service for s in output.sources}
    assert "openaudible" not in {m.service for m in output.matches}


@pytest.mark.parametrize(
    ("content", "detail"),
    [
        (
            b'{"not": "a list"}',
            "openaudible instance 'oa': its library file could not be read as OpenAudible's "
            "library (it may have been saving); try again",
        ),
        (None, "openaudible instance 'oa': its library file cannot be read (FileNotFoundError)"),
    ],
)
async def test_an_openaudible_library_that_fails_is_reported_beside_the_others(
    tmp_path: Path, content: bytes | None, detail: str
) -> None:
    options = openaudible(tmp_path, [])
    if content is None:
        options["library_file"] = str(tmp_path / "secret-dir" / "books.json")
    else:
        (tmp_path / "books.json").write_bytes(content)
    output, _ = await run({"title": "expanse"}, {"oa": options}, oa=(OPENAUDIBLE, {}))
    states = {s.service: (s.state, s.detail) for s in output.sources}
    assert states["openaudible"] == ("error", detail)
    assert {state for service, (state, _) in states.items() if service != "openaudible"} == {"ok"}
    assert "secret-dir" not in dumped(output) + output.text()


async def test_openaudible_options_that_fail_to_load_fail_that_source_alone(
    tmp_path: Path,
) -> None:
    # Options a check cannot load (here, ones that fail validation) do not fail the whole call.
    options = {"oa": {"status_file": "not absolute", "log_file": "/oa/log.txt"}}
    output, _ = await run({"title": "expanse"}, options, oa=(OPENAUDIBLE, {}))
    states = {s.service: (s.state, s.detail) for s in output.sources}
    assert states.pop("openaudible") == (
        "error",
        "openaudible instance 'oa': its options cannot be used",
    )
    assert {state for state, _ in states.values()} == {"ok"}
    assert len(states) == 5


async def test_a_check_of_whether_to_search_that_fails_searches_the_instance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(context: ToolContext, instance: str) -> bool:
        raise RuntimeError("an unexpected failure")

    monkeypatch.setitem(fd.SEARCHED, "openaudible", broken)
    output, _ = await run(
        {"title": "voyage"}, {"oa": openaudible(tmp_path, [book()])}, oa=(OPENAUDIBLE, {})
    )
    states = {s.service: s.state for s in output.sources}
    assert states == dict.fromkeys(states, "ok")
    assert [m.service for m in output.matches].count("openaudible") == 1


async def test_an_unexpected_options_failure_is_logged_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    real = FakeContext.options

    def options(self: FakeContext, instance: str) -> Any:
        if instance == "oa":
            raise RuntimeError("an unexpected failure")
        return real(self, instance)

    monkeypatch.setattr(FakeContext, "options", options)
    with caplog.at_level(logging.WARNING):
        output, _ = await run(
            {"title": "voyage"}, {"oa": openaudible(tmp_path, [book()])}, oa=(OPENAUDIBLE, {})
        )
    [source] = [s for s in output.sources if s.service == "openaudible"]
    assert (source.state, source.detail) == ("error", "unexpected response")
    assert [r.levelno for r in caplog.records] == [logging.ERROR]


# What fold gives, as it gave before combining marks were also dropped before decomposing: every
# match in stack_find and the item tools depends on it.
FOLDED = {
    "Caf\u00e9": "cafe",
    "e\u0301": "e",
    "\u0345": "",
    "\u1fb3": "\u03b1",
    "\u1f8f": "\u03b1",
    "\u0390": "\u03b9",
    "\u0344": "",
    "\u0f73": "",
    "\u0f75\u0f81": "",
    "\u00df": "ss",
    "STRASSE": "strasse",
    "\ufb01ne": "fine",
    "\u0130stanbul": "istanbul",
    "\u039f\u0394\u03a5\u03a3\u03a3\u0395\u0399\u0391\u03a3": (
        "\u03bf\u03b4\u03c5\u03c3\u03c3\u03b5\u03b9\u03b1\u03c3"
    ),
    "\u03c2": "\u03c3",
    "\ufdfa": (
        "\u0635\u0644\u0649 \u0627\u0644\u0644\u0647 \u0639\u0644\u064a\u0647 "
        "\u0648\u0633\u0644\u0645"
    ),
    "\u0149": "\u02bcn",
    "\u01f0": "j",
    "\u1e9b\u0323": "s",
    "\u212b": "a",
    "\u2126": "\u03c9",
    "\u212a": "k",
    "\u1100\u1161\u11a8\uac01": "\u1100\u1161\u11a8\u1100\u1161\u11a8",
    "\u2460\u00bd": "11\u20442",
    "\u0301\u0316" + "\u0344" * 3 + "\u0f73" * 3 + "a": "a",
    "\uff21\uff22": "ab",
}


@pytest.mark.parametrize(("value", "folded"), list(FOLDED.items()))
def test_fold_is_unchanged_on_tricky_text(value: str, folded: str) -> None:
    assert fold(value) == folded


def test_combining_marks_never_reach_the_decomposition(monkeypatch: pytest.MonkeyPatch) -> None:
    # A long run of them out of canonical order would cost a quadratic reordering (#312).
    decomposed: list[str] = []
    real = unicodedata.normalize

    def normalize(form: Any, value: str) -> str:
        decomposed.append(value)
        return real(form, value)

    monkeypatch.setattr(unicodedata, "normalize", normalize)
    assert fold("\u0344" * 50 + "Caf\u00e9" + "\u0301\u0316" * 50) == "cafe"
    assert decomposed == ["Caf\u00e9"]


def test_the_description_says_what_is_kept_of_an_audiobook() -> None:
    assert "series and its number, year, length and ASIN, and the audio" in STACK_FIND.description
    assert "not files checked on disk" in STACK_FIND.description
    assert "downloaded" not in STACK_FIND.description
    assert "converted" not in STACK_FIND.description


async def test_the_server_lets_stack_find_read_openaudibles_library_only(tmp_path: Path) -> None:
    library = tmp_path / "books.json"
    library.write_text(json.dumps([book(title="Expanse Example")]), encoding="utf-8")
    config = {
        "instances": [
            {
                "kind": "openaudible",
                "name": "oa",
                "options": {
                    "status_file": "/oa/status.json",
                    "log_file": "/oa/log.txt",
                    "library_file": str(library),
                },
            },
            {
                "kind": "openaudible",
                "name": "unnamed",
                "options": {"status_file": "/oa/status.json", "log_file": "/oa/log.txt"},
            },
        ]
    }
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    runtime = load_runtime(
        tmp_path,
        kinds={name: kind.schema for name, kind in KINDS.items()},
        tools=tool_names(KINDS),
        env={},
        create_credentials=True,
    )
    context = _Context(
        runtime,
        None,  # type: ignore[arg-type]
        KINDS,
        None,
        allowed_for(STACK_FIND, KINDS),
        LoginLocks(),
    )
    output = await STACK_FIND.run(context, FindInput(title="expanse"))
    assert isinstance(output, StackFind)
    assert [(m.service, m.instance) for m in output.matches] == [("openaudible", "oa")]
    assert [(s.instance, s.state) for s in output.sources] == [("oa", "ok")]
    with pytest.raises(ToolError, match="read from files"):
        context.client("oa")


async def test_the_service_of_a_match_stays_where_a_held_value_is_the_same_word() -> None:
    from mcparr.service import clean_result

    found = await run({"title": "Expanse"})
    held = HeldSecrets(["plex"])
    cleaned = StackFind.model_validate(
        clean_result(StackFind, found[0].model_dump(mode="json"), held, None, ["plex"])
    )
    assert [m.service for m in cleaned.matches] == [m.service for m in found[0].matches]
    assert [s.service for s in cleaned.sources] == [s.service for s in found[0].sources]
    assert "\nplex px: " in cleaned.text()


def test_the_service_of_a_match_and_of_a_source_is_one_of_the_kinds_it_reads() -> None:
    for model in (fd.Match, fd.Source):
        schema = model.model_json_schema(mode="serialization")
        assert set(schema["$defs"]["Service"]["enum"]) == set(dict(STACK_FIND.reads))

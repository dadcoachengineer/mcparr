"""Plex: its request list (R1; side-effecting GETs refused), projections (R4, R5), arguments."""

from __future__ import annotations

from typing import Any

import anyio
import httpx
import pytest
from kind_harness import FAKE_KEY, call, dumped, tool
from pydantic import ValidationError

from mcparr.kinds import KINDS
from mcparr.kinds import plex as px
from mcparr.kinds.plex import PLEX, REQUESTS
from mcparr.outbound.client import ServiceClient
from mcparr.outbound.rules import RequestNotAllowed
from mcparr.safety.redact import HeldSecrets, holding
from mcparr.tools.registry import ToolError

pytestmark = pytest.mark.anyio

BASE = "http://192.0.2.10:32400"
LEAKY = "user@example.com 192.0.2.77 http://203.0.113.5/x?X-Plex-Token=fakeplextoken0000"


def container(**fields: Any) -> dict[str, Any]:
    return {"MediaContainer": {"size": 0, **fields}}


SECTIONS = container(
    size=2,
    Directory=[
        {
            "key": "1",
            "title": "Movies",
            "type": "movie",
            "agent": "tv.plex.agents.movie",
            "scanner": "Plex Movie",
            "language": "en-US",
            "uuid": "fake-uuid-0000",
            "refreshing": False,
            "updatedAt": 1765900800,
            "scannedAt": 1765900800,
            "Location": [{"id": 1, "path": "/media/movies"}],
        },
        {
            "key": "2",
            "title": f"TV {LEAKY}",
            "type": "show",
            "agent": "com.plexapp.agents.thetvdb",
            "scanner": "Plex Series Scanner",
            "language": "en",
            "refreshing": True,
            "updatedAt": "x",
            "Location": [{"id": 2, "path": "/media/tv"}],
        },
    ],
)
EPISODE: dict[str, Any] = {
    "ratingKey": "4348",
    "key": "/library/metadata/4348",
    "type": "episode",
    "title": "The Fifth",
    "grandparentTitle": "Example Show",
    "parentTitle": "Season 2",
    "index": 5,
    "parentIndex": 2,
    "year": 2026,
    "addedAt": 1765900800,
    "updatedAt": 1765904400,
    "librarySectionID": 2,
    "librarySectionTitle": "TV",
    "thumb": "/library/metadata/4348/thumb/1765900800",
    "guid": "plex://episode/5d9c0874ffd9ef001e99607a",
    "duration": 2400000,
    "viewOffset": 600000,
    "Media": [{"Part": [{"file": "/media/tv/Example Show/Season 2/x.mkv", "size": 1}]}],
}
MOVIE: dict[str, Any] = {
    "ratingKey": 77,
    "type": "movie",
    "title": "Example Film",
    "year": 2025,
    "addedAt": 1765800000,
    "librarySectionID": 1,
    "librarySectionTitle": "Movies",
    "guid": "local://77",
    "grandparentTitle": "not a show",
    "index": 9,
    "parentIndex": 9,
}
SEASON: dict[str, Any] = {
    "ratingKey": "4300",
    "type": "season",
    "title": "Season 2",
    "parentTitle": "Example Show",
    "index": 2,
}
RECENT = container(size=3, totalSize=40, Metadata=[EPISODE, MOVIE, SEASON])
ITEM = container(
    size=1,
    Metadata=[
        {
            **EPISODE,
            "Guid": [
                {"id": "imdb://tt0000001"},
                {"id": "tmdb://12345"},
                {"id": "tvdb://67890"},
                {"id": f"http://203.0.113.5/{LEAKY}"},
                {"nope": 1},
            ],
        }
    ],
)
PLAYING: dict[str, Any] = {
    **EPISODE,
    "sessionKey": "27",
    "User": {
        "id": "1",
        "title": "Example Viewer",
        "thumb": "https://plex.tv/users/0000/avatar?c=1",
    },
    "Player": {
        "address": "192.0.2.50",
        "remotePublicAddress": "203.0.113.9",
        "machineIdentifier": "fake-machine-id-0000",
        "title": "Example's Living Room TV",
        "product": "Plex for Roku",
        "platform": "Roku",
        "state": "playing",
        "local": True,
    },
    "Session": {"id": "fake-session-id-0000", "bandwidth": 4500, "location": "lan"},
    "TranscodeSession": {"key": "/transcode/sessions/fake0000", "videoDecision": "transcode"},
}
SESSIONS = container(
    size=2,
    Metadata=[
        PLAYING,
        {
            **MOVIE,
            "duration": 6000000,
            "viewOffset": 7000000,  # past the end: no progress
            "User": [{"title": "Other Viewer"}],
            "Player": [{"state": "paused", "product": "Plex Web"}],
            "Session": [{"location": "wan", "bandwidth": "9000"}],
        },
    ],
)
IDENTITY = container(
    claimed=True, machineIdentifier="fake-machine-id-1111", version="1.42.1.10060-4e8b05daf"
)


COLLECTIONS = container(
    size=2,
    totalSize=2,
    Metadata=[
        {
            "ratingKey": "9001",
            "key": "/library/collections/9001/children",
            "type": "collection",
            "subtype": "movie",
            "title": "Example Saga",
            "childCount": "3",
            "smart": "0",
            "updatedAt": 1765900800,
            "summary": f"leaky {LEAKY}",
            "content": "/library/sections/1/all?label=x",
            "thumb": "/library/collections/9001/composite/1765900800",
        },
        {
            "ratingKey": 9002,
            "subtype": "movie",
            "title": f"Smart {LEAKY}",
            "childCount": 0,
            "smart": True,
            "updatedAt": "x",
        },
    ],
)
MEMBERS = container(size=2, totalSize=3, Metadata=[MOVIE, {**MOVIE, "ratingKey": "78"}])


def answers(**overrides: object) -> dict[str, object]:
    found: dict[str, object] = {
        "/identity": IDENTITY,
        "/library/sections": SECTIONS,
        "/library/recentlyAdded": RECENT,
        "/library/sections/2/recentlyAdded": RECENT,
        "/library/metadata/4348": ITEM,
        "/status/sessions": SESSIONS,
        "/library/sections/1/collections": COLLECTIONS,
        "/library/collections/9001/items": MEMBERS,
    }
    found.update(overrides)
    return found


def fenced(field: str, value: str) -> str:
    return f"<<untrusted:plex.{field}>>{value}<</>>"


# --- the request list (R1) -----------------------------------------------------------------------


def test_the_request_list_is_exactly_these_reads() -> None:
    page = (("X-Plex-Container-Start", "0"),)
    window = ("X-Plex-Container-Size", "X-Plex-Container-Start")
    both = ("X-Plex-Container-Size", "title")
    assert {
        (r.method, r.path, tuple(sorted(r.fixed_query.items())), tuple(sorted(r.free_query)))
        for r in REQUESTS.rules
    } == {
        ("GET", "/identity", (), ()),
        ("GET", "/library/sections", (), ()),
        ("GET", "/library/recentlyAdded", (), window),
        ("GET", "/library/sections/{section:int}/recentlyAdded", (), window),
        (
            "GET",
            "/library/metadata/{item:int}",
            (("includeGuids", "1"), ("skipRefresh", "1")),
            (),
        ),
        ("GET", "/status/sessions", (), ()),
        ("GET", "/library/sections/{section:int}/collections", (), window),
        ("GET", "/library/collections/{collection:int}/items", (), window),
        ("GET", "/library/sections/{section:int}/all", (*page, ("includeGuids", "1")), both),
        (
            "GET",
            "/library/sections/{section:int}/all",
            (("X-Plex-Container-Start", "0"), ("includeGuids", "1"), ("type", "9")),
            both,
        ),
    }
    titles = {r.name: r.free_query for r in REQUESTS.rules if r.path.endswith("/all")}
    assert titles == {
        "titles": frozenset({"title", "X-Plex-Container-Size"}),
        "albums": frozenset({"title", "X-Plex-Container-Size"}),
    }


@pytest.mark.parametrize(
    "target",
    [
        "/library/sections/2/refresh",
        "/library/sections/2/optimize",
        "/library/sections/2/emptyTrash",
        "/library/sections/all/refresh",
        "/library/sections/all/recentlyAdded?X-Plex-Container-Start=0",
        "/library/optimize",
        "/library/metadata/4348",  # without skipRefresh=1, Plex may refresh the item
        "/library/metadata/4348?skipRefresh=0&includeGuids=1",
        "/library/metadata/4348?skipRefresh=1&includeGuids=1&checkFiles=1",
        "/library/metadata/4348?skipRefresh=1&includeGuids=1&asyncAugmentMetadata=1",
        "/library/metadata/4348/refresh",
        "/library/metadata/4348/matches",
        "/library/metadata/4348,4349?skipRefresh=1&includeGuids=1",
        "/library/metadata/abc?skipRefresh=1&includeGuids=1",
        "/:/scrobble?key=4348&identifier=com.plexapp.plugins.library",
        "/:/rate",
        "/photo/:/transcode?url=http://203.0.113.5/x",
        "/library/search?query=x",
        "/library/sections/2/all",  # every item: only a title filter is sent
        "/library/sections/2/all?X-Plex-Container-Start=0&title=x&includeExternalMedia=1",
        "/library/sections/2/all?X-Plex-Container-Start=0&title!=x",
        "/library/sections/2/all?X-Plex-Container-Start=0&type=8&title=x",
        "/library/sections/2/all?X-Plex-Container-Start=0&title=x&sort=addedAt",
        "/library/sections/all/all?X-Plex-Container-Start=0&title=x",
        "/hubs/search?query=x",
        "/security/token",
        "/status/sessions/terminate?sessionId=x",
        "/status/sessions?X-Plex-Token=x",
        "/library/recentlyAdded?X-Plex-Container-Start=10&checkFiles=1",
        "/library/recentlyAdded?X-Plex-Container-Start=10&X-Plex-Token=x",
        "/",
        "/butler",
        "/library/collections",
        "/library/collections/9001/items?X-Plex-Container-Start=10&X-Plex-Container-Size=5&sort=x",
        "/library/collections/9001/items?X-Plex-Container-Start=0&uri=x",
        "/library/collections/x/items?X-Plex-Container-Start=0",
        "/library/collections/9001/items/77?X-Plex-Container-Start=0",
        "/library/collections/9001/composite/1765900800",
        "/library/collections/9001/children?X-Plex-Container-Start=0",
        "/library/sections/1/collections?X-Plex-Container-Start=0&includeExternalMedia=1",
        "/library/sections/all/collections?X-Plex-Container-Start=0",
        "/library/sections/1/collection/9001",
    ],
)
def test_any_other_request_is_refused(target: str) -> None:
    with pytest.raises(RequestNotAllowed):
        REQUESTS.match(httpx.Request("GET", f"{BASE}{target}"))


@pytest.mark.parametrize(
    "target",
    [
        "/library/recentlyAdded?X-Plex-Container-Start=10&X-Plex-Container-Size=5",
        "/library/sections/2/recentlyAdded?X-Plex-Container-Start=10&X-Plex-Container-Size=5",
        "/library/sections/1/collections?X-Plex-Container-Start=10&X-Plex-Container-Size=5",
        "/library/collections/9001/items?X-Plex-Container-Start=10&X-Plex-Container-Size=5",
    ],
)
def test_the_lists_that_read_on_take_a_start_and_a_size(target: str) -> None:
    REQUESTS.match(httpx.Request("GET", f"{BASE}{target}"))


def test_a_put_or_post_is_refused() -> None:
    for method in ("PUT", "POST", "DELETE"):
        with pytest.raises(RequestNotAllowed):
            REQUESTS.match(httpx.Request(method, f"{BASE}/library/sections"))
    # A PUT on a collection's items adds items to it.
    with pytest.raises(RequestNotAllowed):
        REQUESTS.match(
            httpx.Request("PUT", f"{BASE}/library/collections/9001/items?X-Plex-Container-Start=0")
        )


async def test_the_token_goes_in_a_header_with_json_asked_for() -> None:
    _, context = await call(PLEX, "plex_libraries", answers())
    [request] = context.sent
    assert request.headers["X-Plex-Token"] == FAKE_KEY
    assert request.headers["Accept"] == "application/json"
    assert FAKE_KEY not in str(request.url)


def make_client(answer: httpx.MockTransport) -> ServiceClient:
    return ServiceClient(
        "main",
        BASE,
        PLEX.narrowed(PLEX.probe_requests),
        headers=PLEX.headers({"token": FAKE_KEY}),
        transport=answer,
    )


async def test_the_probe_reads_the_version_and_tests_the_token() -> None:
    sent: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        return httpx.Response(200, json=answers()[request.url.path])

    client = make_client(httpx.MockTransport(answer))
    assert PLEX.probe is not None
    result = await PLEX.probe(client)
    await client.aclose()
    assert result.version == "1.42.1.10060-4e8b05daf"
    assert sent == ["/identity", "/library/sections"]


async def test_a_probe_with_a_bad_token_fails() -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/identity":
            return httpx.Response(200, json=IDENTITY)
        return httpx.Response(401)

    client = make_client(httpx.MockTransport(answer))
    assert PLEX.probe is not None
    with pytest.raises(Exception, match="HTTP 401"):
        await PLEX.probe(client)
    await client.aclose()


def test_the_kind_is_registered_with_a_token() -> None:
    assert KINDS["plex"] is PLEX
    assert PLEX.schema.credential_parts == frozenset({"token"})
    assert [t.name for t in PLEX.tools] == [
        "plex_libraries",
        "plex_recent",
        "plex_item",
        "plex_sessions",
        "plex_collections",
        "plex_collection",
    ]


# --- plex_libraries ------------------------------------------------------------------------------


async def test_libraries_are_projected_without_paths() -> None:
    output, _ = await call(PLEX, "plex_libraries", answers())
    assert isinstance(output, px.Libraries)
    movies, tv = output.libraries
    assert (movies.section_id, movies.type, movies.agent) == (1, "movie", "tv.plex.agents.movie")
    assert movies.title == fenced("library.title", "Movies")
    assert (movies.scanner, movies.language, movies.refreshing) == ("Plex Movie", "en-US", False)
    assert (movies.updated, movies.scanned) == ("2025-12-16T16:00:00Z", "2025-12-16T16:00:00Z")
    assert (tv.agent, tv.refreshing, tv.updated, tv.scanned) == (
        "com.plexapp.agents.thetvdb",
        True,
        None,
        None,
    )
    text = dumped(output)
    for secret in ("/media/", "fake-uuid", "example.com", "192.0.2", "fakeplextoken"):
        assert secret not in text, secret
    assert output.more_libraries is False


@pytest.mark.parametrize(
    ("held", "scanner", "agent"),
    [
        # A value the app reports from a fixed list is text from outside: a held word in it is
        # masked, in any case, as in any text (#333).
        ("plex", "[REDACTED] Movie", "tv.[REDACTED].agents.movie"),
        ("PLEX", "[REDACTED] Movie", "tv.[REDACTED].agents.movie"),
        ("movie", "Plex [REDACTED]", "tv.plex.agents.[REDACTED]"),
        ("zzzz", "Plex Movie", "tv.plex.agents.movie"),
    ],
)
async def test_a_held_word_in_a_value_from_a_fixed_list_is_masked(
    held: str, scanner: str, agent: str
) -> None:
    with holding(HeldSecrets([held])):
        output, _ = await call(PLEX, "plex_libraries", answers(), instances=("Plex",))
    assert isinstance(output, px.Libraries)
    movies = output.libraries[0]
    assert (movies.scanner, movies.agent) == (scanner, agent)
    # The instance's name is MCParr's own, from its configuration: it is kept.
    assert output.instance == "Plex"


async def test_libraries_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(px, "MAX_LIBRARIES", 1)
    output, _ = await call(PLEX, "plex_libraries", answers())
    assert isinstance(output, px.Libraries)
    assert (len(output.libraries), output.more_libraries) == (1, True)


async def test_no_libraries() -> None:
    output, _ = await call(PLEX, "plex_libraries", answers(**{"/library/sections": container()}))
    assert isinstance(output, px.Libraries)
    assert output.libraries == []


# --- plex_recent ---------------------------------------------------------------------------------


async def test_recent_items_are_projected_and_paged() -> None:
    output, context = await call(PLEX, "plex_recent", answers(), {"limit": 3})
    assert isinstance(output, px.Recent)
    assert context.sent[0].url.path == "/library/recentlyAdded"
    assert dict(context.sent[0].url.params) == {
        "X-Plex-Container-Start": "0",
        "X-Plex-Container-Size": "3",
    }
    episode, movie, season = output.items
    assert (episode.rating_key, episode.type, episode.season, episode.episode) == (
        4348,
        "episode",
        2,
        5,
    )
    assert episode.title == fenced("item.title", "The Fifth")
    assert episode.show == fenced("item.show", "Example Show")
    assert (episode.year, episode.added) == (2026, "2025-12-16T16:00:00Z")
    assert episode.library == fenced("item.library", "TV")
    assert (movie.rating_key, movie.show, movie.season, movie.episode) == (77, None, None, None)
    assert (season.show, season.season, season.episode) == (
        fenced("item.show", "Example Show"),
        2,
        None,
    )
    assert (output.total, output.returned, output.truncated) == (40, 3, True)
    assert "/media/" not in dumped(output)
    assert "Example Show<</>> - S02E05 <<untrusted:plex.item.title>>The Fifth" in output.text()


async def test_recent_of_one_section() -> None:
    output, context = await call(PLEX, "plex_recent", answers(), {"section_id": 2, "limit": 1})
    assert isinstance(output, px.Recent)
    assert context.sent[0].url.path == "/library/sections/2/recentlyAdded"
    assert (output.section_id, output.returned, output.total) == (2, 1, 40)


async def test_recent_without_a_total_counts_what_came() -> None:
    answer = container(size=1, Metadata=[MOVIE])
    output, _ = await call(PLEX, "plex_recent", answers(**{"/library/recentlyAdded": answer}))
    assert isinstance(output, px.Recent)
    assert (output.total, output.returned, output.truncated) == (1, 1, False)


@pytest.mark.parametrize(
    "arguments",
    [
        {"section_id": 0},
        {"section_id": "2/refresh"},
        {"section_id": -1},
        {"limit": 0},
        {"limit": 501},
    ],
)
async def test_recent_arguments_are_closed(arguments: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        await call(PLEX, "plex_recent", answers(), arguments)


# --- plex_item -----------------------------------------------------------------------------------


async def test_a_match_is_read_from_the_guid_as_plex_wrote_it() -> None:
    with holding(HeldSecrets(["plex"])):
        output, _ = await call(PLEX, "plex_item", answers(), {"rating_key": 4348})
    assert isinstance(output, px.ItemDetail)
    assert output.guid == "[REDACTED]://episode/5d9c0874ffd9ef001e99607a"
    assert output.match == "matched"
    # With an address in it, the guid is not shown.
    meta = {**EPISODE, "guid": "plex://192.0.2.5/x", "librarySectionID": None}
    given = answers(**{"/library/metadata/4348": container(Metadata=[meta])})
    output, _ = await call(PLEX, "plex_item", given, {"rating_key": 4348})
    assert isinstance(output, px.ItemDetail)
    assert (output.guid, output.match) == (None, "matched")


async def test_an_item_with_its_guids_and_its_sections_agent() -> None:
    output, context = await call(PLEX, "plex_item", answers(), {"rating_key": 4348})
    assert isinstance(output, px.ItemDetail)
    assert [r.url.path for r in context.sent] == ["/library/metadata/4348", "/library/sections"]
    assert dict(context.sent[0].url.params) == {"skipRefresh": "1", "includeGuids": "1"}
    assert output.guid == "plex://episode/5d9c0874ffd9ef001e99607a"
    assert (output.match, output.agent) == ("matched", "com.plexapp.agents.thetvdb")
    assert output.external_ids == ["imdb://tt0000001", "tmdb://12345", "tvdb://67890"]
    assert output.updated == "2025-12-16T17:00:00Z"
    assert output.item.title == fenced("item.title", "The Fifth")
    text = dumped(output)
    for secret in ("/media/", "203.0.113", "example.com", "fakeplextoken"):
        assert secret not in text, secret


@pytest.mark.parametrize(
    ("guid", "match"),
    [
        ("plex://movie/5d7768ba96b655001fdc0408", "matched"),
        ("com.plexapp.agents.imdb://tt0000001?lang=en", "matched"),
        ("com.plexapp.agents.none://abc", "unmatched"),
        ("local://77", "unmatched"),
        ("tv.plex.agents.none://77", None),
        ("not a guid", None),
        (None, None),
    ],
)
async def test_matched_is_read_from_the_guids_scheme(guid: str | None, match: str | None) -> None:
    meta = {**EPISODE, "guid": guid, "librarySectionID": None}
    output, context = await call(
        PLEX,
        "plex_item",
        answers(**{"/library/metadata/4348": container(Metadata=[meta])}),
        {"rating_key": 4348},
    )
    assert isinstance(output, px.ItemDetail)
    assert output.match == match
    assert output.agent is None
    assert [r.url.path for r in context.sent] == ["/library/metadata/4348"]


async def test_an_item_in_a_section_plex_does_not_list_has_no_agent() -> None:
    meta = {**EPISODE, "librarySectionID": 9}
    output, _ = await call(
        PLEX,
        "plex_item",
        answers(**{"/library/metadata/4348": container(Metadata=[meta])}),
        {"rating_key": 4348},
    )
    assert isinstance(output, px.ItemDetail)
    assert (output.agent, output.external_ids) == (None, [])


async def test_a_missing_item_is_an_error() -> None:
    with pytest.raises(ToolError, match="no item"):
        await call(
            PLEX,
            "plex_item",
            answers(**{"/library/metadata/4348": container()}),
            {"rating_key": 4348},
        )


async def test_external_ids_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(px, "MAX_EXTERNAL_IDS", 2)
    output, _ = await call(PLEX, "plex_item", answers(), {"rating_key": 4348})
    assert isinstance(output, px.ItemDetail)
    assert output.external_ids == ["imdb://tt0000001", "tmdb://12345"]


@pytest.mark.parametrize(
    "rating_key",
    [
        0,
        -1,
        "4348/refresh",
        "4348,4349",
        1_000_000_000,
        None,
        "0",
        "04348",
        "",
        " 4348",
        "4348 ",
        "4348\n",
        "1000000000",
        "4348.0",
        "1e3",
        "\u0664\u0663",
        True,
        4348.5,
    ],
)
async def test_the_rating_key_is_a_whole_number(rating_key: object) -> None:
    with pytest.raises(ValidationError):
        await call(PLEX, "plex_item", answers(), {"rating_key": rating_key})
    with pytest.raises(ValidationError):
        await call(PLEX, "plex_collection", answers(), {"rating_key": rating_key})


async def test_the_rating_key_may_be_the_number_or_its_text_as_other_apps_give_it() -> None:
    for given in (4348, "4348"):
        output, context = await call(PLEX, "plex_item", answers(), {"rating_key": given})
        assert isinstance(output, px.ItemDetail)
        assert context.sent[0].url.path == "/library/metadata/4348"
    for given in (9001, "9001"):
        members, context = await call(PLEX, "plex_collection", answers(), {"rating_key": given})
        assert isinstance(members, px.CollectionItems)
        assert members.rating_key == 9001
        assert context.sent[0].url.path == "/library/collections/9001/items"


# --- plex_sessions -------------------------------------------------------------------------------


async def test_sessions_are_projected_without_addresses_devices_or_ids() -> None:
    output, _ = await call(PLEX, "plex_sessions", answers())
    assert isinstance(output, px.Sessions)
    playing, paused = output.sessions
    assert playing.user == fenced("session.user", "Example Viewer")
    assert (playing.state, playing.progress_percent, playing.transcoding) == ("playing", 25.0, True)
    assert playing.product == fenced("session.product", "Plex for Roku")
    assert playing.platform == fenced("session.platform", "Roku")
    assert (playing.location, playing.bandwidth_kbps) == ("lan", 4500)
    assert playing.item.rating_key == 4348
    assert paused.user == fenced("session.user", "Other Viewer")
    assert (paused.state, paused.progress_percent, paused.transcoding) == ("paused", None, False)
    assert (paused.location, paused.bandwidth_kbps, paused.platform) == ("wan", 9000, None)
    assert output.count == 2
    text = dumped(output)
    for secret in (
        "192.0.2",
        "203.0.113",
        "fake-machine-id",
        "fake-session-id",
        "avatar",
        "/media/",
        "/transcode/",
    ):
        assert secret not in text, secret
    assert output.live_unknown == 2
    assert output.text().splitlines()[0].endswith("2 sessions")
    assert "25%, transcoding" in output.text()


async def test_no_sessions() -> None:
    output, _ = await call(PLEX, "plex_sessions", answers(**{"/status/sessions": container()}))
    assert isinstance(output, px.Sessions)
    assert (output.count, output.sessions, output.more_sessions) == (0, [], False)


async def test_sessions_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(px, "MAX_SESSIONS", 1)
    output, _ = await call(PLEX, "plex_sessions", answers())
    assert isinstance(output, px.Sessions)
    assert (len(output.sessions), output.more_sessions, output.count) == (1, True, 2)


def _live_answers(*marks: object, other_app: bool = False) -> dict[str, Any]:
    """PLAYING sessions, each with a ``live`` of ``marks`` ("missing" leaves it out)."""
    metadata = []
    for number, mark in enumerate(marks):
        meta: dict[str, Any] = {**PLAYING, "ratingKey": str(100 + number)}
        if mark != "missing":
            meta["live"] = mark
        if other_app:
            meta["Player"] = {"state": "playing", "product": "Example Player"}
        metadata.append(meta)
    return answers(**{"/status/sessions": container(size=len(metadata), Metadata=metadata)})


@pytest.mark.parametrize(
    ("mark", "expected"),
    [
        (1, True),
        ("1", True),
        (True, True),
        (0, False),
        ("0", False),
        (False, False),
        ("missing", None),  # Plex says nothing: not "not live"
        (None, None),
        ("", None),
        ("true", None),
        (2, None),
        ([1], None),
    ],
)
async def test_a_session_is_live_only_as_plex_says(mark: object, expected: bool | None) -> None:
    output, _ = await call(PLEX, "plex_sessions", _live_answers(mark))
    assert isinstance(output, px.Sessions)
    assert output.sessions[0].live is expected
    assert (output.live_count, output.live_unknown) == (
        int(expected is True),
        int(expected is None),
    )


async def test_a_live_session_has_no_progress_and_says_so_in_the_text() -> None:
    output, _ = await call(PLEX, "plex_sessions", _live_answers(1, 0))
    assert isinstance(output, px.Sessions)
    live, not_live = output.sessions
    assert live.progress_percent is None
    assert not_live.progress_percent == 25.0
    lines = output.text().splitlines()
    assert lines[0].endswith("2 sessions (1 live)")
    assert "(playing, live, transcoding)" in lines[1]
    assert "(playing, 25%, transcoding)" in lines[2]


async def test_a_live_session_of_another_app_is_read_by_the_same_field() -> None:
    output, _ = await call(PLEX, "plex_sessions", _live_answers(1, "missing", other_app=True))
    assert isinstance(output, px.Sessions)
    assert [s.live for s in output.sessions] == [True, None]
    assert output.sessions[0].product == fenced("session.product", "Example Player")


async def test_the_live_count_covers_the_sessions_that_are_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(px, "MAX_SESSIONS", 1)
    output, _ = await call(PLEX, "plex_sessions", _live_answers(0, 1, 1, "missing"))
    assert isinstance(output, px.Sessions)
    assert (len(output.sessions), output.more_sessions, output.count) == (1, True, 4)
    assert (output.live_count, output.live_unknown) == (2, 1)


async def test_an_unknown_progress_reads_question_mark_percent() -> None:
    output, _ = await call(PLEX, "plex_sessions", answers())
    assert isinstance(output, px.Sessions)
    assert "(paused, ?%)" in output.text()


def test_a_live_flag_is_not_invented_for_a_missing_field() -> None:
    assert "live" not in PLAYING
    assert "threadfin" not in " ".join(t.name for t in PLEX.tools)


@pytest.mark.parametrize(
    ("offset", "duration", "expected"),
    [
        (0, 100, 0.0),
        (100, 100, 100.0),
        (1, 3, 33.3),
        (101, 100, None),
        (5, 0, None),
        (None, 10, None),
    ],
)
def test_progress(offset: object, duration: object, expected: float | None) -> None:
    assert px._progress({"viewOffset": offset, "duration": duration}) == expected


# --- shapes --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "path", "arguments"),
    [
        ("plex_libraries", "/library/sections", {}),
        ("plex_recent", "/library/recentlyAdded", {}),
        ("plex_item", "/library/metadata/4348", {"rating_key": 4348}),
        ("plex_sessions", "/status/sessions", {}),
        ("plex_collections", "/library/sections/1/collections", {"section_id": 1}),
        ("plex_collection", "/library/collections/9001/items", {"rating_key": 9001}),
    ],
)
@pytest.mark.parametrize(
    "answer",
    [[], {}, {"MediaContainer": []}, {"MediaContainer": {"Metadata": {}, "Directory": {}}}],
)
async def test_an_answer_out_of_shape_is_an_error(
    name: str, path: str, arguments: dict[str, Any], answer: object
) -> None:
    with pytest.raises(ToolError):
        await call(PLEX, name, answers(**{path: answer}), arguments)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("12", 12),
        (12, 12),
        (-1, None),
        ("-1", None),
        ("1e3", None),
        ("٣", None),
        (True, None),
        ("1" * 13, None),
    ],
)
def test_an_id_is_a_whole_number_or_its_digits(value: object, expected: int | None) -> None:
    assert px._id(value) == expected


def test_a_child_element_is_an_object_or_a_list_of_one() -> None:
    assert px._one({"a": 1}) == {"a": 1}
    assert px._one([{"a": 1}, {"b": 2}]) == {"a": 1}
    assert px._one([]) == {}
    assert px._one(["x"]) == {}
    assert px._one(None) == {}


@pytest.mark.parametrize("value", [-1, "x", 32503680001, True])
def test_a_bad_time_is_none(value: object) -> None:
    assert px._epoch(value) is None


async def test_exactly_as_many_as_shown_is_not_more(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(px, "MAX_LIBRARIES", 2)
    monkeypatch.setattr(px, "MAX_SESSIONS", 2)
    libraries, _ = await call(PLEX, "plex_libraries", answers())
    sessions, _ = await call(PLEX, "plex_sessions", answers())
    assert isinstance(libraries, px.Libraries)
    assert isinstance(sessions, px.Sessions)
    assert (len(libraries.libraries), libraries.more_libraries) == (2, False)
    assert (len(sessions.sessions), sessions.more_sessions) == (2, False)


async def test_an_agent_out_of_shape_is_dropped() -> None:
    directory = {**SECTIONS["MediaContainer"]["Directory"][0], "agent": f"agent {LEAKY}"}
    answer = container(Directory=[directory])
    output, _ = await call(PLEX, "plex_libraries", answers(**{"/library/sections": answer}))
    assert isinstance(output, px.Libraries)
    assert output.libraries[0].agent is None


@pytest.mark.parametrize(
    "guid", ["plex://movie/x y", f"plex://movie/{LEAKY}", "plex://<b>", "PLEX://x", "plex:/x"]
)
async def test_a_guid_out_of_shape_is_dropped(guid: str) -> None:
    meta = {**EPISODE, "guid": guid}
    answer = container(Metadata=[meta])
    output, _ = await call(
        PLEX, "plex_item", answers(**{"/library/metadata/4348": answer}), {"rating_key": 4348}
    )
    assert isinstance(output, px.ItemDetail)
    assert (output.guid, output.match) == (None, None)


# --- plex_collections and plex_collection (#103) -------------------------------------------------


async def test_a_library_lists_its_collections_with_counts() -> None:
    output, context = await call(
        PLEX, "plex_collections", answers(), {"section_id": 1, "limit": 10}
    )
    assert isinstance(output, px.Collections)
    [request] = context.sent
    assert request.url.path == "/library/sections/1/collections"
    assert dict(request.url.params) == {
        "X-Plex-Container-Start": "0",
        "X-Plex-Container-Size": "10",
    }
    saga, smart = output.collections
    assert saga.model_dump() == {
        "rating_key": 9001,
        "title": fenced("collection.title", "Example Saga"),
        "subtype": "movie",
        "items": 3,
        "smart": False,
        "updated": "2025-12-16T16:00:00Z",
    }
    assert (smart.rating_key, smart.items, smart.smart, smart.updated) == (9002, 0, True, None)
    assert (output.total, output.returned, output.truncated) == (2, 2, False)
    assert "9001: <<untrusted:plex.collection.title>>Example Saga<</>> (3 items)" in output.text()
    assert "smart" in output.text()
    out = dumped(output)
    for leak in ("user@example.com", "192.0.2.77", "fakeplextoken", "composite", "label=x"):
        assert leak not in out


@pytest.mark.parametrize(("sent", "expected"), [({}, False), ({"smart": "x"}, None)])
async def test_a_collection_with_no_smart_flag_is_regular(
    sent: dict[str, object], expected: bool | None
) -> None:
    # Plex leaves the flag out of a regular collection (#132); a flag it cannot read stays unknown.
    regular = {"ratingKey": "9003", "subtype": "show", "title": "Regular", "childCount": 4, **sent}
    answer = container(size=1, totalSize=1, Metadata=[regular])
    output, _ = await call(
        PLEX,
        "plex_collections",
        answers(**{"/library/sections/1/collections": answer}),
        {"section_id": 1},
    )
    assert isinstance(output, px.Collections)
    [collection] = output.collections
    assert collection.smart is expected


async def test_a_long_list_of_collections_is_cut_and_says_so() -> None:
    output, _ = await call(PLEX, "plex_collections", answers(), {"section_id": 1, "limit": 1})
    assert isinstance(output, px.Collections)
    assert (output.total, output.returned, output.truncated) == (2, 1, True)


async def test_a_collection_lists_its_members() -> None:
    output, context = await call(
        PLEX, "plex_collection", answers(), {"rating_key": 9001, "limit": 5}
    )
    assert isinstance(output, px.CollectionItems)
    [request] = context.sent
    assert request.url.path == "/library/collections/9001/items"
    assert dict(request.url.params) == {
        "X-Plex-Container-Start": "0",
        "X-Plex-Container-Size": "5",
    }
    assert [(i.rating_key, i.type, i.year) for i in output.items] == [
        (77, "movie", 2025),
        (78, "movie", 2025),
    ]
    # Plex holds three and sent two: the page says so.
    assert (output.total, output.returned, output.truncated) == (3, 2, True)
    assert "77: <<untrusted:plex.item.title>>Example Film<</>> (movie, 2025)" in output.text()


async def test_an_empty_collection_has_no_members() -> None:
    output, _ = await call(
        PLEX,
        "plex_collection",
        answers(**{"/library/collections/9001/items": container()}),
        {"rating_key": 9001},
    )
    assert isinstance(output, px.CollectionItems)
    assert (output.items, output.total, output.truncated) == ([], 0, False)


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("plex_collections", {}),
        ("plex_collections", {"section_id": 0}),
        ("plex_collections", {"section_id": "1"}),
        ("plex_collection", {"rating_key": -1}),
        ("plex_collection", {"rating_key": "9001/../x"}),
        ("plex_collection", {"rating_key": 9001, "limit": 501}),
    ],
)
async def test_collection_arguments_are_closed(name: str, arguments: dict[str, Any]) -> None:
    with pytest.raises((ValidationError, ToolError)):
        await call(PLEX, name, answers(), arguments)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (True, True),
        (False, False),
        (1, True),
        (0, False),
        ("1", True),
        ("0", False),
        (2, None),
        ("yes", None),
        (None, None),
    ],
)
def test_a_smart_flag_is_a_boolean_or_its_digit(value: object, expected: bool | None) -> None:
    assert px._bit(value) is expected


# --- plex_item: media (#118) ---------------------------------------------------------------------

VERSIONS = [
    {
        "id": 1,
        "duration": 1306050,
        "bitrate": 4495,
        "container": "mkv",
        "videoCodec": "hevc",
        "videoResolution": "1080",
        "width": 1920,
        "height": 1080,
        "videoFrameRate": "24p",
        "Part": [
            {
                "id": 11,
                "key": "/library/parts/11/1765900800/file.mkv",
                "file": "/media/tv/Example Show/Season 2/x.mkv",
                "size": 733884416,
                "Stream": [
                    {"streamType": 2, "codec": "aac", "bitrate": 128},
                    {"streamType": "1", "codec": "hevc", "bitrate": 1490, "frameRate": 23.976},
                ],
            }
        ],
    },
    {
        "duration": "x",
        "bitrate": -5,
        "container": f"mkv {LEAKY}",
        "width": True,
        "Part": [
            {"size": 100, "file": "/media/other/y.mkv"},
            {"file": "/media/other/z.mkv"},  # no size: the total is unknown
        ],
    },
]


async def test_an_items_media_gives_its_running_time_size_and_bitrates() -> None:
    meta = {**ITEM["MediaContainer"]["Metadata"][0], "Media": VERSIONS}
    answer = container(size=1, Metadata=[meta])
    output, _ = await call(
        PLEX, "plex_item", answers(**{"/library/metadata/4348": answer}), {"rating_key": 4348}
    )
    assert isinstance(output, px.ItemDetail)
    first, second = output.media
    assert first.model_dump() == {
        "duration_seconds": 1306.05,
        "size_bytes": 733884416,
        "container": "mkv",
        "bitrate": 4495,
        "video_codec": "hevc",
        "video_resolution": "1080",
        "width": 1920,
        "height": 1080,
        "video_bitrate": 1490,
        "video_frame_rate": 23.976,
    }
    assert second.model_dump() == {
        "duration_seconds": None,
        "size_bytes": None,
        "container": None,
        "bitrate": None,
        "video_codec": None,
        "video_resolution": None,
        "width": None,
        "height": None,
        "video_bitrate": None,
        "video_frame_rate": None,
    }
    out = dumped(output)
    for leak in ("/media", "/library/parts", "file.mkv", "user@example.com"):
        assert leak not in out


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ({"Part": [{"size": 100}, {"size": "200"}]}, {"size_bytes": 300}),
        ({"Part": []}, {"size_bytes": None}),
        ({"duration": 0, "bitrate": 0}, {"duration_seconds": None, "bitrate": None}),
        ({"duration": 1306051}, {"duration_seconds": 1306.05}),
        (
            {"Part": [{"Stream": [{"streamType": 1, "frameRate": 0}]}]},
            {"video_frame_rate": None},
        ),
        (
            {"Part": [{"Stream": [{"streamType": 1, "frameRate": 1000}]}]},
            {"video_frame_rate": None},
        ),
        (
            {"Part": [{"Stream": [{"streamType": 1, "frameRate": "23.976"}]}]},
            {"video_frame_rate": None},
        ),
        (
            # The first video stream counts, from whichever part holds it.
            {
                "Part": [
                    {"Stream": [{"streamType": 2, "bitrate": 128}]},
                    {
                        "Stream": [
                            {"streamType": 1, "bitrate": 900},
                            {"streamType": 1, "bitrate": 5},
                        ]
                    },
                ]
            },
            {"video_bitrate": 900},
        ),
    ],
)
def test_a_media_version_reads_only_what_it_can_trust(
    version: dict[str, Any], expected: dict[str, object]
) -> None:
    found = px._media(version, "main").model_dump()
    assert {key: found[key] for key in expected} == expected


async def test_an_item_keeps_at_most_five_media_versions() -> None:
    meta = {**ITEM["MediaContainer"]["Metadata"][0], "Media": [VERSIONS[0]] * 7}
    answer = container(size=1, Metadata=[meta])
    output, _ = await call(
        PLEX, "plex_item", answers(**{"/library/metadata/4348": answer}), {"rating_key": 4348}
    )
    assert isinstance(output, px.ItemDetail)
    assert len(output.media) == px.MAX_MEDIA


@pytest.mark.parametrize("media", [{"x": 1}, "x", [{"Part": {"file": "/media/x.mkv"}}]])
async def test_media_out_of_shape_is_an_error(media: object) -> None:
    meta = {**ITEM["MediaContainer"]["Metadata"][0], "Media": media}
    answer = container(size=1, Metadata=[meta])
    with pytest.raises(ToolError):
        await call(
            PLEX, "plex_item", answers(**{"/library/metadata/4348": answer}), {"rating_key": 4348}
        )


# --- find_titles closes its client ---------------------------------------------------------------


class _Closing:
    """A stand-in client that records how its close went."""

    instance = "plex"

    def __init__(self, hang_on_close: bool = False) -> None:
        self.hang_on_close = hang_on_close
        self.closed = False

    async def aclose(self) -> None:
        if self.hang_on_close:
            await anyio.sleep_forever()
        # A real close awaits, which is where a cancellation would land without the shield.
        await anyio.sleep(0)
        self.closed = True


class _Context:
    def __init__(self, client: _Closing) -> None:
        self._client = client

    def client(self, instance: str) -> _Closing:
        return self._client


async def _hang(*args: object, **kwargs: object) -> None:
    await anyio.sleep_forever()


async def test_a_cancelled_title_search_still_closes_its_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _Closing()
    monkeypatch.setattr(px, "get_json", _hang)
    with anyio.move_on_after(0.05) as scope:
        await px.find_titles(_Context(client), "plex", "x", 5)  # type: ignore[arg-type]
    assert scope.cancelled_caught
    assert client.closed


async def test_a_hung_close_cannot_hold_a_cancelled_search_forever(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _Closing(hang_on_close=True)
    monkeypatch.setattr(px, "get_json", _hang)
    monkeypatch.setattr(px, "CLOSE_SECONDS", 0.05)
    with anyio.fail_after(5), anyio.move_on_after(0.05) as scope:
        await px.find_titles(_Context(client), "plex", "x", 5)  # type: ignore[arg-type]
    assert scope.cancelled_caught
    assert not client.closed


def test_plex_item_says_an_id_belongs_to_its_own_server() -> None:
    text = tool(PLEX, "plex_item").description
    assert "belongs to its own server" in text
    assert "another title or none" in text


async def test_a_full_page_with_no_total_may_have_more_and_a_short_one_is_the_last() -> None:
    metas = [{**MOVIE, "ratingKey": n} for n in range(1, 4)]
    answer = container(size=3, Metadata=metas)
    output, _ = await call(
        PLEX, "plex_recent", answers(**{"/library/recentlyAdded": answer}), {"limit": 3}
    )
    assert isinstance(output, px.Recent)
    assert output.truncated is True
    short, _ = await call(
        PLEX, "plex_recent", answers(**{"/library/recentlyAdded": answer}), {"limit": 4}
    )
    assert isinstance(short, px.Recent)
    assert short.truncated is False


async def test_a_server_that_starts_elsewhere_than_asked_is_an_error() -> None:
    answer = container(size=1, totalSize=9, offset=0, Metadata=[MOVIE])
    with pytest.raises(ToolError, match="did not apply the start"):
        await call(
            PLEX,
            "plex_recent",
            answers(**{"/library/recentlyAdded": answer}),
            {"limit": 5, "offset": 5},
        )


async def test_a_page_past_the_total_of_the_server_is_an_error_not_a_larger_total() -> None:
    """A server that ignores the start and does not say where it starts sends page one again: the
    page ends past its own total, and the total must not grow to fit it."""
    answer = container(size=1, totalSize=2, Metadata=[MOVIE, MOVIE, MOVIE])
    with pytest.raises(ToolError, match="past Plex's own total"):
        await call(
            PLEX,
            "plex_recent",
            answers(**{"/library/recentlyAdded": answer}),
            {"limit": 5, "offset": 0},
        )


async def test_a_page_past_the_end_has_the_right_total_and_is_not_cut() -> None:
    answer = container(size=0, totalSize=5, offset=40, Metadata=[])
    output, _ = await call(
        PLEX,
        "plex_recent",
        answers(**{"/library/recentlyAdded": answer}),
        {"limit": 5, "offset": 40},
    )
    assert isinstance(output, px.Recent)
    assert (output.returned, output.total, output.truncated) == (0, 5, False)

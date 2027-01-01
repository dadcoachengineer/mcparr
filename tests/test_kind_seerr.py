"""Seerr: its request list (R1; no TMDB-backed, GitHub or mutating GET), projections (R4, R5), and
titles from Sonarr's and Radarr's stored libraries only."""

from __future__ import annotations

from typing import Any, Final

import anyio
import httpx
import pytest
from kind_harness import FAKE_KEY, TEST_SECRET, FakeContext, call, dumped, tool
from pydantic import ValidationError

from mcparr import person_code
from mcparr.config import EnvReference, Instance, instance_problems
from mcparr.kinds import KINDS
from mcparr.kinds import seerr as se
from mcparr.kinds.common import read_each as read_each_of_common
from mcparr.kinds.radarr import RADARR
from mcparr.kinds.seerr import REQUESTS, SEERR, RequestsInput
from mcparr.kinds.sonarr import SONARR
from mcparr.masking_policy import DEFAULT_SHOWN, MaskPolicy, ValueKind
from mcparr.outbound.client import ServiceClient
from mcparr.outbound.rules import RequestNotAllowed
from mcparr.safety import shown
from mcparr.safety.redact import HeldSecrets, holding
from mcparr.service import _answer_size, _sizes, allowed_for
from mcparr.tools.fit import MAX_RESULT_BYTES, fit
from mcparr.tools.registry import ToolError
from mcparr.web.tools import requests_of

pytestmark = pytest.mark.anyio

BASE = "http://192.0.2.10:5055"
LEAKY = "user@example.com 192.0.2.77 http://203.0.113.5/x?apikey=fake-api-key-6666"
LIST = "/api/v1/request"
COUNT = "/api/v1/request/count"


def user(**fields: Any) -> dict[str, Any]:
    return {
        "id": 7,
        "email": "viewer@example.com",
        "plexUsername": "viewer-plex",
        "jellyfinUsername": None,
        "username": None,
        "userType": 1,
        "plexId": 123456,
        "avatar": "https://plex.tv/users/0000/avatar?c=1",
        "permissions": 32,
        "displayName": "Example Viewer",
        **fields,
    }


def media(**fields: Any) -> dict[str, Any]:
    return {
        "id": 40,
        "mediaType": "movie",
        "tmdbId": 603,
        "tvdbId": None,
        "imdbId": "tt0000001",
        "status": 5,
        "status4k": 1,
        "serviceId": 0,
        "externalServiceId": 77,
        "externalServiceSlug": "example-film",
        "ratingKey": "4348",
        "serviceUrl": "http://192.0.2.20:7878/movie/example-film",
        "mediaUrl": "https://app.plex.tv/desktop#!/server/fake-machine-id-0000/details?key=x",
        "iOSPlexUrl": "plex://preplay/?metadataKey=x&server=fake-machine-id-0000",
        "tautulliUrl": "http://192.0.2.30:8181/info?rating_key=4348",
        "jellyfinMediaId": None,
        **fields,
    }


def request(**fields: Any) -> dict[str, Any]:
    return {
        "id": 12,
        "status": 2,
        "type": "movie",
        "is4k": False,
        "createdAt": "2026-12-01T10:00:00.000Z",
        "updatedAt": "2026-12-02T11:00:00.000Z",
        "serverId": 0,
        "profileId": 4,
        "profileName": "HD-1080p",
        "rootFolder": "/media/movies",
        "languageProfileId": None,
        "tags": [3],
        "isAutoRequest": False,
        "media": media(),
        "seasons": [],
        "requestedBy": user(),
        "modifiedBy": user(id=1, displayName="Admin", email="admin@example.com"),
        "canRemove": True,
        **fields,
    }


FILM = request()
SHOW = request(
    id=11,
    type="tv",
    status=1,
    is4k=True,
    media=media(mediaType="tv", tmdbId=1399, tvdbId=81189, status=2, status4k=3),
    seasons=[{"id": 1, "seasonNumber": 1, "status": 1}, {"id": 2, "seasonNumber": 2, "status": 1}],
    requestedBy=user(displayName="viewer@example.com"),  # Seerr falls back to the email
)
UNKNOWN_SHOW = request(
    id=10,
    type="tv",
    status=3,
    media=media(mediaType="tv", tmdbId=555, tvdbId=None, status=6),
)
LISTED = {
    "pageInfo": {"pages": 5, "pageSize": 3, "results": 14, "page": 1},
    "results": [FILM, SHOW, UNKNOWN_SHOW],
    "serviceErrors": {"radarr": [{"id": 0, "name": "Radarr"}], "sonarr": []},
}
COUNTS = {
    "total": 14,
    "movie": 9,
    "tv": 5,
    "pending": 2,
    "approved": 8,
    "declined": 1,
    "processing": 3,
    "available": 5,
    "completed": 3,
}
SERIES = [
    {"id": 1, "title": "Example Show", "tvdbId": 81189, "tmdbId": 1399, "path": "/media/tv/x"},
    {"id": 2, "title": f"Other {LEAKY}", "tvdbId": 99999, "tmdbId": 555, "path": "/media/tv/y"},
]
MOVIES = [{"id": 77, "title": "Example Film", "tmdbId": 603, "path": "/media/movies/x"}]


def answers(**overrides: object) -> dict[str, object]:
    return {LIST: LISTED, COUNT: COUNTS, **overrides}


def libraries(series: object = SERIES, movies: object = MOVIES) -> dict[str, Any]:
    return {
        "tv": (SONARR, {"/api/v3/series": series}),
        "films": (RADARR, {"/api/v3/movie": movies}),
    }


def fenced(service: str, field: str, value: str) -> str:
    return f"<<untrusted:{service}.{field}>>{value}<</>>"


# --- the request list (R1) -----------------------------------------------------------------------


def test_the_request_list_is_exactly_these_reads() -> None:
    assert {
        (r.method, r.path, tuple(r.fixed_query.items()), tuple(sorted(r.free_query)))
        for r in REQUESTS.rules
    } == {
        ("GET", "/api/v1/request/count", (), ()),
        ("GET", "/api/v1/request", (), ("filter", "mediaType", "requestedBy", "skip", "take")),
        ("GET", "/api/v1/user", (), ("skip", "take")),
        # For the two changes: one stored request, which asks TMDB nothing.
        ("GET", "/api/v1/request/{id:int}", (), ()),
        # For seerr_approve_request alone: the stored servers, and one title by its id, which
        # Seerr asks TMDB for (PRD rule R1's named exception).
        ("GET", "/api/v1/settings/radarr", (), ()),
        ("GET", "/api/v1/settings/sonarr", (), ()),
        ("GET", "/api/v1/movie/{id:int}", (), ()),
        ("GET", "/api/v1/tv/{id:int}", (), ()),
    }


@pytest.mark.parametrize(
    "target",
    [
        "/api/v1/status",  # asks GitHub for updates
        "/api/v1/status?checkUpdateAvailable=false",
        "/api/v1/search?query=x",  # TMDB
        "/api/v1/discover/movies",
        "/api/v1/movie/603?language=en",
        "/api/v1/movie/603/recommendations",
        "/api/v1/tv/1399/season/1",
        "/api/v1/tv/abc",
        "/api/v1/settings/radarr/0",
        "/api/v1/settings/sonarr?x=1",
        "/api/v1/person/1",
        "/api/v1/collection/1",
        "/api/v1/regions",
        "/api/v1/media",
        "/api/v1/request/12?language=en",
        "/api/v1/request/12/retry",
        "/api/v1/request/abc",
        "/api/v1/settings/discover/reset",  # a GET that clears and rebuilds a table
        "/api/v1/settings/main",
        "/api/v1/settings/plex/users",
        "/api/v1/auth/me",
        "/api/v1/user/1",
        "/api/v1/user?take=5&q=ann",
        "/api/v1/user?take=5&includeIds=1",
        "/api/v1/request?skip=10&take=5&page=2",
        "/api/v1/request?skip=0&take=5&sortDirection=asc",
        "/api/v1/request?skip=0&take=5&sort=modified",
        "/api/v1/request/count?x=1",
        "/api/v1/request?skip=0&apikey=x",
    ],
)
def test_any_other_request_is_refused(target: str) -> None:
    with pytest.raises(RequestNotAllowed):
        REQUESTS.match(httpx.Request("GET", f"{BASE}{target}"))


def test_a_write_is_refused() -> None:
    for method, path in (
        ("POST", "/api/v1/request"),
        ("DELETE", "/api/v1/request/12"),
        ("POST", "/api/v1/request/12/approve"),
    ):
        with pytest.raises(RequestNotAllowed):
            REQUESTS.match(httpx.Request(method, f"{BASE}{path}"))


async def test_the_key_goes_in_a_header() -> None:
    _, context = await call(SEERR, "seerr_request_counts", answers())
    [sent] = context.sent
    assert sent.headers["X-Api-Key"] == FAKE_KEY
    assert FAKE_KEY not in str(sent.url)


def test_the_kind_is_registered() -> None:
    assert KINDS["seerr"] is SEERR
    assert SEERR.schema.credential_parts == frozenset({"api_key"})
    assert [t.name for t in SEERR.tools] == ["seerr_requests", "seerr_request_counts"]


def test_requests_reads_only_sonarrs_and_radarrs_libraries() -> None:
    spec = tool(SEERR, "seerr_requests")
    assert allowed_for(spec, KINDS) == {
        "seerr": frozenset({"requests", "users"}),
        "sonarr": frozenset({"library"}),
        "radarr": frozenset({"library"}),
    }
    assert allowed_for(tool(SEERR, "seerr_request_counts"), KINDS) == {
        "seerr": frozenset({"counts"})
    }
    listed = [(r["kind"], r["method"], r["path"]) for r in requests_of(spec, KINDS)]
    assert listed == [
        ("seerr", "GET", "/api/v1/request"),
        ("seerr", "GET", "/api/v1/user"),
        ("sonarr", "GET", "/api/v3/series"),
        ("radarr", "GET", "/api/v3/movie"),
    ]


async def test_a_borrowed_client_can_send_nothing_but_the_library() -> None:
    context = FakeContext(SEERR, tool(SEERR, "seerr_requests"), answers(), others=libraries())
    client = context.client("tv")
    try:
        for rule in ("status", "health", "series", "requests"):
            with pytest.raises(RequestNotAllowed):
                await client.send(rule)
    finally:
        await client.aclose()
    counting = FakeContext(
        SEERR, tool(SEERR, "seerr_request_counts"), answers(), others=libraries()
    )
    with pytest.raises(ToolError, match="does not read sonarr"):
        counting.client("tv")


# --- the probe -----------------------------------------------------------------------------------


def make_client(answer: httpx.MockTransport) -> ServiceClient:
    return ServiceClient(
        "main",
        BASE,
        SEERR.narrowed(SEERR.probe_requests),
        headers=SEERR.headers({"api_key": FAKE_KEY}),
        transport=answer,
    )


async def test_the_probe_tests_the_key_and_reports_no_version() -> None:
    sent: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        return httpx.Response(200, json=COUNTS)

    client = make_client(httpx.MockTransport(answer))
    assert SEERR.probe is not None
    assert (await SEERR.probe(client)).version is None
    await client.aclose()
    assert sent == [COUNT]


@pytest.mark.parametrize(("status", "body"), [(403, {}), (200, [])])
async def test_a_bad_probe_fails(status: int, body: object) -> None:
    client = make_client(httpx.MockTransport(lambda _: httpx.Response(status, json=body)))
    assert SEERR.probe is not None
    with pytest.raises((ToolError, Exception)):
        await SEERR.probe(client)
    await client.aclose()


# --- seerr_request_counts ------------------------------------------------------------------------


async def test_counts() -> None:
    output, _ = await call(SEERR, "seerr_request_counts", answers())
    assert isinstance(output, se.Counts)
    assert output.model_dump(exclude={"instance"}) == COUNTS
    assert output.text() == (
        "seerr main: 14 requests (movie 9, tv 5, pending 2, approved 8, declined 1, "
        "processing 3, available 5, completed 3)"
    )


async def test_counts_out_of_shape_are_dropped() -> None:
    odd = {**COUNTS, "total": "14", "movie": -1, "tv": True, "failed": 3}
    output, _ = await call(SEERR, "seerr_request_counts", answers(**{COUNT: odd}))
    assert isinstance(output, se.Counts)
    assert (output.total, output.movie, output.tv, output.pending) == (None, None, None, 2)
    assert "failed" not in dumped(output)


# --- seerr_requests ------------------------------------------------------------------------------


async def test_requests_are_projected_without_emails_addresses_or_paths() -> None:
    output, context = await call(SEERR, "seerr_requests", answers(), {"limit": 3})
    assert isinstance(output, se.Requests)
    assert dict(context.sent[0].url.params) == {"skip": "0", "take": "3"}
    film, show, unknown = output.requests
    assert (film.request_id, film.type, film.status, film.is_4k, film.media_status) == (
        12,
        "movie",
        "approved",
        False,
        "available",
    )
    assert (film.tmdb_id, film.tvdb_id, film.seasons) == (603, None, [])
    assert film.requester == fenced("seerr", "request.requester", "Example Viewer")
    assert (film.created, film.updated) == ("2026-12-01T10:00:00Z", "2026-12-02T11:00:00Z")
    assert (show.status, show.is_4k, show.media_status, show.seasons) == (
        "pending",
        True,
        "processing",
        [1, 2],
    )
    assert (show.tmdb_id, show.tvdb_id) == (1399, 81189)
    assert show.requester is not None
    assert "viewer@example.com" not in show.requester
    assert (unknown.status, unknown.media_status) == ("declined", "deleted")
    assert (film.title, show.title, output.titles_unavailable) == (None, None, [])
    assert (output.total, output.returned, output.truncated) == (14, 3, True)
    text = dumped(output)
    for secret in (
        "example.com",
        "viewer-plex",
        "123456",
        "avatar",
        "/media/",
        "192.0.2",
        "fake-machine-id",
        "HD-1080p",
        "example-film",
        "tt0000001",
        "Admin",
    ):
        assert secret not in text, secret


async def test_filters_are_sent_as_named() -> None:
    _, context = await call(
        SEERR,
        "seerr_requests",
        answers(),
        {"filter": "processing", "media_type": "tv", "limit": 10},
    )
    assert dict(context.sent[0].url.params) == {
        "skip": "0",
        "take": "10",
        "filter": "processing",
        "mediaType": "tv",
    }


async def test_titles_come_from_sonarrs_and_radarrs_stored_libraries() -> None:
    output, context = await call(SEERR, "seerr_requests", answers(), others=libraries())
    assert isinstance(output, se.Requests)
    film, show, unknown = output.requests
    assert (film.title, film.title_from) == (fenced("radarr", "title", "Example Film"), "films")
    assert (show.title, show.title_from) == (fenced("sonarr", "title", "Example Show"), "tv")
    # No TVDB id: matched on its TMDB id, and the title is redacted and fenced.
    assert unknown.title_from == "tv"
    assert unknown.title is not None
    assert unknown.title.startswith("<<untrusted:sonarr.title>>Other ")
    assert "example.com" not in unknown.title
    assert sorted((i, r.url.path) for i, r in context.read_from) == [
        ("films", "/api/v3/movie"),
        ("tv", "/api/v3/series"),
    ]
    assert "/media/" not in dumped(output)
    assert "Example Film<</>> (approved), by" in output.text()


async def test_a_title_of_sonarrs_or_radarrs_is_masked_as_their_own_tools_mask_it() -> None:
    # A held key as HTML references and as percent escapes, and a short password in another case:
    # the shared masker finds them, and the redactor that Seerr's own text goes through doesn't.
    series = [{"title": "Show fake&#45;api-key-0000 end", "tvdbId": 81189}]
    movies = [{**MOVIES[0], "title": "Film fake%2Dapi-key-0000 and PLEX"}]
    with holding(HeldSecrets(["fake-api-key-0000", "plex"])):
        output, _ = await call(
            SEERR, "seerr_requests", answers(), others=libraries(series=series, movies=movies)
        )
    assert isinstance(output, se.Requests)
    film, show, _ = output.requests
    assert show.title == fenced("sonarr", "title", "Show [REDACTED] end")
    assert film.title == fenced("radarr", "title", "Film [REDACTED] and [REDACTED]")


async def test_a_tvdb_match_wins_over_a_tmdb_one() -> None:
    series = [
        {"title": "By TMDB", "tvdbId": 1, "tmdbId": 1399},
        {"title": "By TVDB", "tvdbId": 81189, "tmdbId": 2},
    ]
    output, _ = await call(SEERR, "seerr_requests", answers(), others=libraries(series=series))
    assert isinstance(output, se.Requests)
    assert output.requests[1].title == fenced("sonarr", "title", "By TVDB")


async def test_the_first_instance_that_has_a_title_gives_it() -> None:
    others = {
        "tv": (SONARR, {"/api/v3/series": [{"title": "First", "tvdbId": 81189}]}),
        "tv-4k": (
            SONARR,
            {
                "/api/v3/series": [
                    {"title": "Second", "tvdbId": 81189},
                    {"title": "Only here", "tmdbId": 555},
                ]
            },
        ),
    }
    output, _ = await call(SEERR, "seerr_requests", answers(), others=others)
    assert isinstance(output, se.Requests)
    _, show, unknown = output.requests
    assert (show.title, show.title_from) == (fenced("sonarr", "title", "First"), "tv")
    assert (unknown.title, unknown.title_from) == (fenced("sonarr", "title", "Only here"), "tv-4k")


async def test_a_library_is_read_only_when_a_request_needs_it() -> None:
    only_films = {**LISTED, "results": [FILM]}
    _, context = await call(
        SEERR, "seerr_requests", answers(**{LIST: only_films}), others=libraries()
    )
    assert [i for i, _ in context.read_from] == ["films"]
    none = {**LISTED, "results": []}
    _, context = await call(SEERR, "seerr_requests", answers(**{LIST: none}), others=libraries())
    assert context.read_from == []


@pytest.mark.parametrize("bad", [None, {"records": []}, "x"])
async def test_an_unreadable_library_costs_only_its_titles(bad: object) -> None:
    output, _ = await call(SEERR, "seerr_requests", answers(), others=libraries(series=bad))
    assert isinstance(output, se.Requests)
    film, show, _ = output.requests
    assert (film.title_from, show.title) == ("films", None)
    assert output.titles_unavailable == ["tv"]


async def test_library_entries_out_of_shape_give_no_title() -> None:
    series = [
        "x",
        {"title": "Zero", "tvdbId": 0},
        {"title": "Text id", "tvdbId": "81189"},
        {"title": 5, "tvdbId": 81189},
        {"title": "", "tmdbId": 1399},
    ]
    output, _ = await call(SEERR, "seerr_requests", answers(), others=libraries(series=series))
    assert isinstance(output, se.Requests)
    assert [r.title for r in output.requests[1:]] == [None, None]


async def test_without_sonarr_or_radarr_there_are_no_titles() -> None:
    output, context = await call(SEERR, "seerr_requests", answers())
    assert isinstance(output, se.Requests)
    assert all(r.title is None for r in output.requests)
    assert context.read_from == []


@pytest.mark.parametrize(
    ("fields", "check"),
    [
        ({"status": 9}, lambda r: r.status is None),
        ({"status": "2"}, lambda r: r.status is None),
        ({"type": "music"}, lambda r: r.type is None),
        ({"is4k": "true"}, lambda r: r.is_4k is False),
        ({"media": None}, lambda r: (r.tmdb_id, r.media_status) == (None, None)),
        ({"media": media(status=8)}, lambda r: r.media_status is None),
        ({"media": media(tmdbId=0, tvdbId=-1)}, lambda r: (r.tmdb_id, r.tvdb_id) == (None, None)),
        ({"requestedBy": None}, lambda r: r.requester is None),
        (
            {"requestedBy": user(displayName=LEAKY)},
            lambda r: "192.0.2.77" not in (r.requester or ""),
        ),
        ({"id": 2**53}, lambda r: r.request_id is None),
        ({"createdAt": "soon"}, lambda r: r.created is None),
        ({"seasons": "x"}, lambda r: r.seasons == []),
        (
            {"seasons": [{"seasonNumber": -1}, {"seasonNumber": 0}, "x", {"seasonNumber": 10000}]},
            lambda r: r.seasons == [0],
        ),
    ],
)
async def test_values_out_of_shape_are_dropped(fields: dict[str, Any], check: Any) -> None:
    listed = {**LISTED, "results": [request(**fields)]}
    output, _ = await call(SEERR, "seerr_requests", answers(**{LIST: listed}))
    assert isinstance(output, se.Requests)
    assert check(output.requests[0])


async def test_seasons_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(se, "MAX_SEASONS", 1)
    listed = {**LISTED, "results": [SHOW]}
    output, _ = await call(SEERR, "seerr_requests", answers(**{LIST: listed}))
    assert isinstance(output, se.Requests)
    assert output.requests[0].seasons == [1]


async def test_more_results_than_asked_are_cut_and_a_missing_total_is_counted() -> None:
    listed = {"pageInfo": {}, "results": [FILM, SHOW, UNKNOWN_SHOW]}
    output, _ = await call(SEERR, "seerr_requests", answers(**{LIST: listed}), {"limit": 2})
    assert isinstance(output, se.Requests)
    assert (output.total, output.returned, output.truncated) == (2, 2, False)


@pytest.mark.parametrize(
    "arguments",
    [
        {"filter": "declined"},
        {"filter": "ALL"},
        {"media_type": "music"},
        {"limit": 0},
        {"limit": 501},
    ],
)
async def test_request_arguments_are_closed(arguments: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        await call(SEERR, "seerr_requests", answers(), arguments)


# --- shapes --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "answer",
    [
        [],
        "x",
        {"results": {}, "pageInfo": {}},
        {"results": [], "pageInfo": []},
        {"results": ["x"], "pageInfo": {}},
        {"pageInfo": {}},
    ],
)
async def test_a_list_out_of_shape_is_an_error(answer: object) -> None:
    with pytest.raises(ToolError):
        await call(SEERR, "seerr_requests", answers(**{LIST: answer}))


@pytest.mark.parametrize("answer", [[], "x"])
async def test_counts_out_of_shape_are_an_error(answer: object) -> None:
    with pytest.raises(ToolError):
        await call(SEERR, "seerr_request_counts", answers(**{COUNT: answer}))


async def test_a_movie_never_takes_a_series_title_or_the_reverse() -> None:
    series = [{"title": "A series", "tvdbId": 5, "tmdbId": 603}]
    movies = [{"title": "A film", "tmdbId": 1399}, {"title": "Another", "tmdbId": 555}]
    output, _ = await call(SEERR, "seerr_requests", answers(), others=libraries(series, movies))
    assert isinstance(output, se.Requests)
    assert [r.title for r in output.requests] == [None, None, None]


async def test_a_library_entry_without_a_title_does_not_hide_a_later_one_for_its_id() -> None:
    movies = [
        {"title": None, "tmdbId": 603},
        {"title": "", "tmdbId": 603},
        {"title": "Later", "tmdbId": 603},
    ]
    output, _ = await call(SEERR, "seerr_requests", answers(), others=libraries(movies=movies))
    assert isinstance(output, se.Requests)
    assert output.requests[0].title == fenced("radarr", "title", "Later")


async def test_a_slow_library_costs_its_titles_and_not_the_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = read_each_of_common

    async def read_each(context: Any, instance: str, rule: str, on_element: Any, **kw: Any) -> None:
        if instance == "tv-slow":
            await anyio.sleep(30)
        await real(context, instance, rule, on_element, **kw)

    monkeypatch.setattr("mcparr.kinds.seerr.read_each", read_each)
    monkeypatch.setattr(se, "TITLES_DEADLINE_SECONDS", 0.05)
    others = {
        "tv-slow": (SONARR, {"/api/v3/series": SERIES}),
        "tv-after": (SONARR, {"/api/v3/series": SERIES}),
        "films": (RADARR, {"/api/v3/movie": MOVIES}),
    }
    with anyio.fail_after(10):
        output, _ = await call(SEERR, "seerr_requests", answers(), others=others)
    assert isinstance(output, se.Requests)
    assert output.titles_unavailable == ["tv-slow", "tv-after", "films"]
    assert len(output.requests) == 3
    assert [r.title for r in output.requests] == [None, None, None]


async def test_a_library_read_in_time_keeps_its_titles_when_a_later_one_is_slow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = read_each_of_common

    async def read_each(context: Any, instance: str, rule: str, on_element: Any, **kw: Any) -> None:
        if instance == "tv-slow":
            await anyio.sleep(30)
        await real(context, instance, rule, on_element, **kw)

    monkeypatch.setattr("mcparr.kinds.seerr.read_each", read_each)
    monkeypatch.setattr(se, "TITLES_DEADLINE_SECONDS", 2.0)
    others = {
        "tv": (SONARR, {"/api/v3/series": SERIES}),
        "tv-slow": (SONARR, {"/api/v3/series": SERIES}),
    }
    with anyio.fail_after(10):
        output, _ = await call(SEERR, "seerr_requests", answers(), others=others)
    assert isinstance(output, se.Requests)
    assert output.titles_unavailable == ["tv-slow"]
    assert output.requests[1].title_from == "tv"


async def test_a_library_holding_an_id_twice_gives_its_first_title() -> None:
    movies = [{"title": "First", "tmdbId": 603}, {"title": "Second", "tmdbId": 603}]
    output, _ = await call(SEERR, "seerr_requests", answers(), others=libraries(movies=movies))
    assert isinstance(output, se.Requests)
    assert output.requests[0].title == fenced("radarr", "title", "First")


async def test_a_tvdb_match_in_any_instance_beats_a_tmdb_match_in_an_earlier_one() -> None:
    others = {
        "tv": (SONARR, {"/api/v3/series": [{"title": "By TMDB", "tvdbId": 5, "tmdbId": 1399}]}),
        "tv-4k": (SONARR, {"/api/v3/series": [{"title": "By TVDB", "tvdbId": 81189}]}),
    }
    output, _ = await call(SEERR, "seerr_requests", answers(), others=others)
    assert isinstance(output, se.Requests)
    assert (output.requests[1].title, output.requests[1].title_from) == (
        fenced("sonarr", "title", "By TVDB"),
        "tv-4k",
    )


@pytest.mark.parametrize(("stored", "name"), [(6, "deleted"), (7, "deleted"), (5, "available")])
async def test_a_deleted_status_is_named_for_either_variant(stored: int, name: str) -> None:
    listed = {**LISTED, "results": [request(media=media(status=stored))]}
    output, _ = await call(SEERR, "seerr_requests", answers(**{LIST: listed}))
    assert isinstance(output, se.Requests)
    assert output.requests[0].media_status == name


# --- the media server's id of a request's title, and one title by its TMDB id (#498) -------------

JELLYFIN_ID = "000000000000000000000000000000a3"
JELLYFIN_ID_4K = "000000000000000000000000000000a4"


async def test_the_media_servers_id_of_the_title_is_given_as_text_where_seerr_has_it() -> None:
    plex = request(media=media(ratingKey="4348", ratingKey4k="5001"))
    jelly = request(
        id=13,
        media=media(ratingKey=None, jellyfinMediaId=JELLYFIN_ID, jellyfinMediaId4k=JELLYFIN_ID_4K),
    )
    unseen = request(id=14, media=media(ratingKey=None))
    listed = {"pageInfo": {"results": 3}, "results": [plex, jelly, unseen]}
    output, _ = await call(SEERR, "seerr_requests", answers(**{LIST: listed}), {"limit": 3})
    assert isinstance(output, se.Requests)
    first, second, third = output.requests
    assert (first.rating_key, first.rating_key_4k) == ("4348", "5001")
    assert (first.jellyfin_media_id, first.jellyfin_media_id_4k) == (None, None)
    assert (second.rating_key, second.jellyfin_media_id) == (None, JELLYFIN_ID)
    assert second.jellyfin_media_id_4k == JELLYFIN_ID_4K
    # Null as long as Seerr has not found the media in the server: no invented id.
    assert (third.rating_key, third.jellyfin_media_id) == (None, None)


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        (4348, "4348"),
        ("4348", "4348"),
        ("0123456789abcdef0123456789abcdef", "0123456789abcdef0123456789abcdef"),
        ("12345678-1234-1234-1234-123456789abc", "12345678-1234-1234-1234-123456789abc"),
        (True, None),
        (-1, None),
        (2**53, None),
        (1.5, None),
        ("", None),
        ("a" * 65, None),
        ("4348/../x", None),
        ("4348?x=1", None),
        ("4348 ", None),
        ("4348\n", None),
        ("é", None),
        (["4348"], None),
        ({"id": 1}, None),
    ],
)
async def test_an_id_that_is_not_one_is_not_returned(given: object, expected: str | None) -> None:
    listed = {"pageInfo": {"results": 1}, "results": [request(media=media(ratingKey=given))]}
    output, _ = await call(SEERR, "seerr_requests", answers(**{LIST: listed}), {"limit": 1})
    assert isinstance(output, se.Requests)
    assert output.requests[0].rating_key == expected


def _tmdb_listing() -> dict[str, Any]:
    other = request(id=20, media=media(tmdbId=999, ratingKey="777"))
    show_with_the_film_id = request(
        id=21, type="tv", media=media(mediaType="tv", tmdbId=603, tvdbId=1, ratingKey="888")
    )
    return {
        "pageInfo": {"pages": 3, "pageSize": 250, "results": 600, "page": 1},
        "results": [other, FILM, show_with_the_film_id],
    }


async def test_one_title_by_its_tmdb_id_is_found_among_the_newest_requests() -> None:
    output, context = await call(
        SEERR, "seerr_requests", answers(**{LIST: _tmdb_listing()}), {"tmdb_id": 603}
    )
    assert isinstance(output, se.Requests)
    assert dict(context.sent[0].url.params) == {"skip": "0", "take": str(se.SEARCH_TAKE)}
    # A movie and a show can share an id: both are returned, and each says its type.
    assert [(r.request_id, r.type, r.rating_key) for r in output.requests] == [
        (12, "movie", "4348"),
        (21, "tv", "888"),
    ]
    # Searched 3 of 600: the answer says an older request was not looked at.
    assert (output.searched, output.total, output.returned, output.truncated) == (3, 600, 2, True)
    assert "searched the newest 3" in output.text()


async def test_a_tmdb_search_of_every_request_is_not_truncated() -> None:
    listing = {**_tmdb_listing(), "pageInfo": {"results": 3}}
    output, _ = await call(SEERR, "seerr_requests", answers(**{LIST: listing}), {"tmdb_id": 603})
    assert isinstance(output, se.Requests)
    assert (output.searched, output.total, output.truncated) == (3, 3, False)
    none, _ = await call(SEERR, "seerr_requests", answers(**{LIST: listing}), {"tmdb_id": 5})
    assert isinstance(none, se.Requests)
    assert (none.returned, none.requests, none.truncated) == (0, [], False)


async def test_a_tmdb_search_keeps_its_other_filters_and_its_limit() -> None:
    _, context = await call(
        SEERR,
        "seerr_requests",
        answers(**{LIST: _tmdb_listing()}),
        {"tmdb_id": 603, "media_type": "movie", "filter": "available", "limit": 1},
    )
    assert dict(context.sent[0].url.params) == {
        "skip": "0",
        "take": str(se.SEARCH_TAKE),
        "filter": "available",
        "mediaType": "movie",
    }
    output, _ = await call(
        SEERR, "seerr_requests", answers(**{LIST: _tmdb_listing()}), {"tmdb_id": 603, "limit": 1}
    )
    assert isinstance(output, se.Requests)
    # One match shown of two read: more follows.
    assert (output.returned, output.truncated) == (1, True)


async def test_without_a_tmdb_id_the_list_is_read_as_before() -> None:
    output, context = await call(SEERR, "seerr_requests", answers(), {"limit": 3})
    assert isinstance(output, se.Requests)
    assert output.searched is None
    assert context.sent[0].url.params["take"] == "3"


@pytest.mark.parametrize("tmdb_id", [0, -1, 2_000_000_001, "603", 6.5, True])
async def test_a_tmdb_id_is_a_bounded_whole_number(tmdb_id: object) -> None:
    with pytest.raises(ValidationError):
        await call(SEERR, "seerr_requests", answers(), {"tmdb_id": tmdb_id})


async def test_a_tmdb_search_asks_nothing_but_the_request_list_and_the_libraries() -> None:
    _, context = await call(
        SEERR, "seerr_requests", answers(**{LIST: _tmdb_listing()}), {"tmdb_id": 603}
    )
    assert {(r.method, r.url.path) for r in context.sent} == {("GET", LIST)}
    assert "tmdb" not in " ".join(str(r.url) for r in context.sent).lower()


def _read_in_full(count: int, reported: object, *, matches: int = 0) -> dict[str, Any]:
    rows = [request(id=100 + n, media=media(tmdbId=900 + n)) for n in range(count - matches)]
    rows += [request(id=500 + n) for n in range(matches)]
    info: dict[str, Any] = {} if reported is None else {"results": reported}
    return {"pageInfo": info, "results": rows}


def test_the_number_of_requests_searched_is_250() -> None:
    assert se.SEARCH_TAKE == 250


async def test_a_search_is_complete_only_when_seerr_counts_what_was_read() -> None:
    full = _read_in_full(250, 250)
    output, context = await call(SEERR, "seerr_requests", answers(**{LIST: full}), {"tmdb_id": 603})
    assert isinstance(output, se.Requests)
    assert context.sent[0].url.params["take"] == "250"
    assert (output.searched, output.total, output.truncated) == (250, 250, False)
    assert "searched all 250 requests" in output.text()


@pytest.mark.parametrize("reported", [None, "250", 249, 0, -1, 250.5, True, [250]])
async def test_a_search_is_not_complete_when_seerrs_count_is_missing_or_too_small(
    reported: object,
) -> None:
    listing = _read_in_full(250, reported)
    output, _ = await call(SEERR, "seerr_requests", answers(**{LIST: listing}), {"tmdb_id": 603})
    assert isinstance(output, se.Requests)
    # 250 of 250 must not read as "not found": the total is not known, and more may exist.
    assert (output.searched, output.total, output.truncated) == (250, None, True)
    assert "how many exist is not known" in output.text()
    assert "older ones may not be searched" in output.text()


async def test_a_search_says_in_words_how_far_it_went() -> None:
    listing = _read_in_full(250, 800)
    output, _ = await call(SEERR, "seerr_requests", answers(**{LIST: listing}), {"tmdb_id": 603})
    assert isinstance(output, se.Requests)
    assert (output.total, output.truncated) == (800, True)
    assert "searched the newest 250 of 800 requests, older ones not searched" in output.text()


async def test_matches_beyond_the_limit_truncate_even_when_every_request_was_read() -> None:
    listing = _read_in_full(10, 10, matches=3)
    output, _ = await call(
        SEERR, "seerr_requests", answers(**{LIST: listing}), {"tmdb_id": 603, "limit": 1}
    )
    assert isinstance(output, se.Requests)
    assert (output.searched, output.total, output.returned, output.truncated) == (10, 10, 1, True)
    everything, _ = await call(
        SEERR, "seerr_requests", answers(**{LIST: listing}), {"tmdb_id": 603, "limit": 3}
    )
    assert isinstance(everything, se.Requests)
    assert (everything.returned, everything.truncated) == (3, False)


async def test_a_list_without_a_search_still_counts_a_missing_total() -> None:
    listing = _read_in_full(3, None)
    output, _ = await call(SEERR, "seerr_requests", answers(**{LIST: listing}), {"limit": 3})
    assert isinstance(output, se.Requests)
    assert (output.total, output.truncated, output.searched) == (3, False, None)


async def test_seerrs_own_total_is_kept_far_past_the_end() -> None:
    listed = {"pageInfo": {"results": 10}, "results": []}
    output, _ = await call(
        SEERR, "seerr_requests", answers(**{LIST: listed}), {"offset": 100, "limit": 5}
    )
    assert isinstance(output, se.Requests)
    assert (output.total, output.returned, output.truncated, output.next_offset) == (
        10,
        0,
        False,
        None,
    )
    assert "items" not in output.text().splitlines()[0]


async def test_without_a_count_the_total_is_what_was_shown() -> None:
    listed = {"pageInfo": {}, "results": [FILM, SHOW]}
    output, _ = await call(SEERR, "seerr_requests", answers(**{LIST: listed}), {"offset": 4})
    assert isinstance(output, se.Requests)
    assert (output.total, output.returned, output.truncated) == (6, 2, False)


async def test_a_search_does_not_print_the_place_of_the_matches() -> None:
    output, _ = await call(
        SEERR,
        "seerr_requests",
        answers(**{LIST: _tmdb_listing()}),
        {"tmdb_id": 603, "offset": 99},
    )
    assert isinstance(output, se.Requests)
    assert "(items" not in output.text()


async def test_the_person_note_and_the_place_survive_a_rebuild_from_the_dump() -> None:
    local = {**FILM, "requestedBy": {"displayName": "Local", "userType": 2}}
    listed = {"pageInfo": {"results": 9}, "results": [local, SHOW]}
    output, _ = await call(SEERR, "seerr_requests", answers(**{LIST: listed}), {"offset": 3})
    assert isinstance(output, se.Requests)
    rebuilt = se.Requests.model_validate(output.model_dump(mode="json"))
    assert rebuilt.own_notes() == output.own_notes() == [se.LOCAL_ACCOUNT]
    shorter = rebuilt.first(1)
    assert (shorter.returned, shorter.next_offset) == (1, 4)
    assert shorter.own_notes() == [se.LOCAL_ACCOUNT]
    assert rebuilt.first(2).own_notes() == [se.LOCAL_ACCOUNT]


def _matches_at(*places: int, total: int = 10) -> dict[str, Any]:
    rows = [
        request(id=100 + n, media=media(tmdbId=603 if n in places else 999)) for n in range(total)
    ]
    return {"pageInfo": {"results": 600}, "results": rows}


@pytest.mark.parametrize("rebuilt", [False, True])
async def test_a_search_cut_to_two_matches_reads_on_after_the_second_not_after_the_read(
    rebuilt: bool,
) -> None:
    output, _ = await call(
        SEERR, "seerr_requests", answers(**{LIST: _matches_at(0, 3, 6, 9)}), {"tmdb_id": 603}
    )
    assert isinstance(output, se.Requests)
    assert (output.places, output.next_offset) == ([0, 3, 6, 9], 10)
    if rebuilt:
        output = se.Requests.model_validate(
            output.model_dump(mode="json") | {"places": [0, 3, 6, 9]}
        )
    shorter = output.first(2)
    # The third match is request 6: reading on from 4 finds it, from 2 would show the second twice.
    assert [r.request_id for r in shorter.requests] == [100, 103]
    assert (shorter.places, shorter.next_offset) == ([0, 3], 4)
    assert output.first(4).next_offset == 10
    assert output.first(1).next_offset == 1


async def test_a_search_far_past_the_end_keeps_seerrs_total_and_reads_nothing_on() -> None:
    listed = {"pageInfo": {"results": 600}, "results": []}
    output, _ = await call(
        SEERR,
        "seerr_requests",
        answers(**{LIST: listed}),
        {"tmdb_id": 603, "offset": 9000},
    )
    assert isinstance(output, se.Requests)
    assert (output.total, output.returned, output.truncated, output.next_offset) == (
        600,
        0,
        False,
        None,
    )


async def test_an_empty_page_is_the_end_only_by_seerrs_own_count() -> None:
    """Seerr can count more requests than it gives: below its count an empty page isn't the end,
    and it doesn't lead on to itself. Without a count, no number is named."""
    model = tool(SEERR, "seerr_requests").input_model
    for count, offset, expected in (
        (15, 10, "Seerr gave no request from offset=10 on, though it counts 15."),
        (15, 14, "Seerr gave no request from offset=14 on, though it counts 15."),
        (15, 15, "No request is at offset=15 or after: Seerr lists 15."),
        (None, 16, "No request is at offset=16 or after."),
    ):
        page = {"pageInfo": {} if count is None else {"results": count}, "results": []}
        output, _ = await call(
            SEERR, "seerr_requests", {"/api/v1/request": page}, {"offset": offset}
        )
        assert isinstance(output, se.Requests)
        assert output.past_end_note(model.model_validate({"offset": offset})) == expected
        assert output.next_offset is None


async def test_a_last_page_cut_for_size_is_read_on_by_its_offsets_alone() -> None:
    """655 requests at limit 500: the page from offset 189 reaches the end and is cut (#624)."""
    rows = [
        request(id=n + 1, requestedBy=user(displayName=f"Person {n} " + "x" * 80))
        for n in range(655)
    ]

    def serve(asked: httpx.Request) -> httpx.Response:
        take, skip = int(asked.url.params["take"]), int(asked.url.params["skip"])
        body = {"pageInfo": {"results": len(rows)}, "results": rows[skip : skip + take]}
        return httpx.Response(200, json=body)

    seen: list[int] = []
    arguments: dict[str, Any] = {"limit": 500}
    for _ in range(20):
        output, _ = await call(SEERR, "seerr_requests", answers(**{LIST: serve}), arguments)
        model = RequestsInput.model_validate(arguments)
        page: Any = output
        if _sizes(output, output.model_dump(mode="json"), None)[1] > MAX_RESULT_BYTES:
            fitted = fit(output, model, _answer_size, MAX_RESULT_BYTES)
            assert fitted is not None
            page = fitted.output
        seen.extend(r.request_id for r in page.requests)
        following = page.resume_offset(model)
        if following is None:
            break
        arguments = {"limit": 500, "offset": following}
    assert seen == list(range(1, 656))


# --- narrowing by title and by person (#627) ------------------------------------------------------

USERS: Final = "/api/v1/user"


def _person_of(plex_id: int) -> str:
    """The code a request of this account is given."""
    with person_code.deriving(TEST_SECRET):
        found = person_code.code("plex", plex_id)
    assert found is not None
    return found


def _world(
    count: int, *, titles: dict[int, str] | None = None, users: object = None, films: object = None
) -> tuple[dict[str, object], dict[str, Any], list[httpx.QueryParams]]:
    """``count`` movie requests, newest first, request ``n`` for TMDB id ``n``; Radarr holds the
    titles given. Requests of even ``n`` are Ann's (plex 501), of odd ``n`` Bea's (plex 502)."""
    asked: list[httpx.QueryParams] = []
    people = [
        user(id=1, displayName="Ann", plexId=501, userType=1),
        user(id=2, displayName="Bea", plexId=502, userType=1),
    ]
    rows = [
        request(
            id=n,
            media=media(tmdbId=n),
            requestedBy=people[n % 2],
        )
        for n in range(1, count + 1)
    ]

    def listing(sent: httpx.Request) -> httpx.Response:
        params = sent.url.params
        asked.append(params)
        mine = [
            r
            for r in rows
            if "requestedBy" not in params or r["requestedBy"]["id"] == int(params["requestedBy"])
        ]
        take, skip = int(params["take"]), int(params["skip"])
        body = {"pageInfo": {"results": len(mine)}, "results": mine[skip : skip + take]}
        return httpx.Response(200, json=body)

    movies = [{"id": n, "title": t, "tmdbId": n} for n, t in (titles or {}).items()]
    listed = {"pageInfo": {"results": len(people)}, "results": people}
    served = answers(**{LIST: listing, USERS: listed if users is None else users})
    return served, libraries(movies=movies if films is None else films), asked


async def asked_of(*args: Any, **more: Any) -> tuple[Any, FakeContext]:
    """:func:`call`, with the answer's own fields left to the test to read."""
    return await call(*args, **more)


def _ids(output: Any) -> list[int]:
    return [r.request_id for r in output.requests]


async def test_a_title_search_reads_until_it_matches_and_says_how_much_it_read() -> None:
    served, others, asked = _world(
        1200, titles={3: "Wanted Film", 700: "The wanted One", 4: "Other"}
    )
    output, _ = await asked_of(SEERR, "seerr_requests", served, {"search": "WANTED"}, others=others)
    assert _ids(output) == [3, 700]
    assert [p["take"] for p in asked] == ["500", "500", "500"]
    assert [p["skip"] for p in asked] == ["0", "500", "1000"]
    assert (output.searched, output.total, output.next_offset) == (1200, 1200, None)
    assert output.untitled == 1197
    assert "searched all 1200 requests" in output.text()


async def test_a_title_search_stops_at_four_reads_and_never_says_never_requested() -> None:
    served, others, asked = _world(2600, titles={2500: "Late Film", 1: "Other"})
    output, _ = await asked_of(SEERR, "seerr_requests", served, {"search": "late"}, others=others)
    assert len(asked) == 4
    assert (_ids(output), output.searched, output.next_offset) == ([], 2000, 2000)
    assert output.truncated
    said = output.text()
    assert "searched the newest 2000 of 2600 requests, older ones not searched" in said
    assert "does not mean that it was never requested" in said
    onward, _ = await asked_of(
        SEERR,
        "seerr_requests",
        served,
        {"search": "late", "offset": output.next_offset},
        others=others,
    )
    assert _ids(onward) == [2500]


async def test_a_title_search_ends_its_reads_when_its_time_is_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(se, "SCAN_SECONDS", -1.0)
    served, others, asked = _world(1200, titles={1: "Film"})
    output, _ = await asked_of(SEERR, "seerr_requests", served, {"search": "zzz"}, others=others)
    assert (len(asked), output.next_offset) == (1, 500)
    assert "The time for reading ran out." in output.own_notes()


async def test_a_title_search_reads_on_from_the_last_match_shown() -> None:
    served, others, _ = _world(9, titles={n: f"Film {n}" for n in range(1, 10)})
    first, _ = await asked_of(
        SEERR, "seerr_requests", served, {"search": "film", "limit": 4}, others=others
    )
    second, _ = await asked_of(
        SEERR, "seerr_requests", served, {"search": "film", "limit": 9, "offset": 4}, others=others
    )
    assert (_ids(first), first.next_offset) == ([1, 2, 3, 4], 4)
    assert (_ids(second), second.next_offset) == ([5, 6, 7, 8, 9], None)


async def test_a_title_search_says_which_library_it_could_not_read() -> None:
    served, others, _ = _world(2, titles={}, films=lambda _: httpx.Response(500))
    output, _ = await asked_of(SEERR, "seerr_requests", served, {"search": "film"}, others=others)
    assert output.titles_unavailable == ["films"]
    said = output.own_notes()
    assert any("Not read for titles: films." in line for line in said)
    assert "No match here does not mean that it was never requested." in said


async def test_a_title_search_with_no_library_set_up_is_an_error_not_an_empty_answer() -> None:
    served, _others, asked = _world(2)
    with pytest.raises(ToolError, match="neither is set up"):
        await asked_of(SEERR, "seerr_requests", served, {"search": "film"}, others={})
    assert len(asked) == 1


async def test_a_title_search_compares_the_title_as_it_is_shown() -> None:
    hidden = "Film 192.0.2.77"
    served, others, _ = _world(1, titles={1: hidden})
    found, _ = await asked_of(
        SEERR, "seerr_requests", served, {"search": "192.0.2.77"}, others=others
    )
    assert _ids(found) == []
    shown, _ = await asked_of(
        SEERR, "seerr_requests", served, {"search": "film [redacted"}, others=others
    )
    assert _ids(shown) == [1]


async def test_a_request_listed_twice_while_reading_is_matched_once() -> None:
    rows = [request(id=n, media=media(tmdbId=n)) for n in range(1, 502)]

    def listing(sent: httpx.Request) -> httpx.Response:
        skip = int(sent.url.params["skip"])
        # One request was made between the reads: the second page starts a row earlier.
        page = rows[:500] if skip == 0 else [rows[499], rows[500]]
        return httpx.Response(200, json={"pageInfo": {"results": 502}, "results": page})

    movies = [{"id": n, "title": "Film", "tmdbId": n} for n in (500, 501)]
    served = answers(**{LIST: listing})
    output, _ = await asked_of(
        SEERR, "seerr_requests", served, {"search": "film"}, others=libraries(movies=movies)
    )
    assert _ids(output) == [500, 501]


async def test_person_is_filtered_by_seerr_by_the_users_own_id() -> None:
    served, others, asked = _world(6)
    output, _ = await asked_of(
        SEERR, "seerr_requests", served, {"person": _person_of(502)}, others=others
    )
    assert _ids(output) == [1, 3, 5]
    assert [p["requestedBy"] for p in asked] == ["2"]
    assert (output.total, output.searched) == (3, None)
    assert f"3 of 3 requests by {_person_of(502)}" in output.text()
    assert "user@example.com" not in dumped(output)


async def test_person_and_search_together_search_that_persons_requests() -> None:
    served, others, asked = _world(6, titles={n: "Film" for n in range(1, 7)})
    output, _ = await asked_of(
        SEERR,
        "seerr_requests",
        served,
        {"person": _person_of(501), "search": "film"},
        others=others,
    )
    assert (_ids(output), output.searched, output.total) == ([2, 4, 6], 3, 3)
    assert asked[0]["requestedBy"] == "1"


async def test_a_person_no_seerr_user_has_is_an_error_not_an_empty_answer() -> None:
    served, others, asked = _world(6)
    with pytest.raises(ToolError, match="not an answer that they never requested"):
        await asked_of(SEERR, "seerr_requests", served, {"person": _person_of(999)}, others=others)
    assert asked == []


async def test_a_person_beyond_the_users_read_is_said_to_be_unread() -> None:
    pages: list[int] = []

    def many(sent: httpx.Request) -> httpx.Response:
        skip = int(sent.url.params["skip"])
        pages.append(skip)
        found = [user(id=skip + n + 1, plexId=1000 + skip + n) for n in range(100)]
        return httpx.Response(200, json={"pageInfo": {"results": 900}, "results": found})

    served, others, asked = _world(6, users=many)
    with pytest.raises(ToolError, match="not among the 500 Seerr users read"):
        await asked_of(SEERR, "seerr_requests", served, {"person": _person_of(999)}, others=others)
    assert pages == [0, 100, 200, 300, 400]
    assert asked == []


async def test_two_seerr_users_with_one_code_are_an_error() -> None:
    twins = [user(id=1, plexId=501), user(id=2, plexId=501)]
    served, others, _ = _world(6, users={"pageInfo": {"results": 2}, "results": twins})
    with pytest.raises(ToolError, match="more than one Seerr user"):
        await asked_of(SEERR, "seerr_requests", served, {"person": _person_of(501)}, others=others)


@pytest.mark.parametrize(
    "arguments",
    [{"person": "Ann"}, {"person": 1}, {"search": ""}, {"search": "  "}, {"search": "a\x00"}],
)
async def test_the_new_arguments_are_closed(arguments: dict[str, Any]) -> None:
    served, _others, asked = _world(1)
    with pytest.raises(ValidationError):
        await asked_of(SEERR, "seerr_requests", served, arguments)
    assert asked == []


async def test_a_name_the_operator_hides_is_matched_as_hidden_even_if_read_later() -> None:
    offered = SEERR.values
    hiding = MaskPolicy(
        {"seerr": (DEFAULT_SHOWN - {ValueKind.DISPLAY_NAME}) & offered}, {"seerr": offered}
    )
    # The title is in the first read, and the requester whose name it holds only in the second.
    rows = [request(id=n, media=media(tmdbId=n)) for n in range(1, 601)]
    rows[550] = request(id=551, media=media(tmdbId=551), requestedBy=user(displayName="Zelda"))

    def listing(sent: httpx.Request) -> httpx.Response:
        take, skip = int(sent.url.params["take"]), int(sent.url.params["skip"])
        body = {"pageInfo": {"results": 600}, "results": rows[skip : skip + take]}
        return httpx.Response(200, json=body)

    served = answers(**{LIST: listing})
    others = libraries(movies=[{"id": 1, "title": "Zelda's Film", "tmdbId": 1}])
    with shown.calling(hiding, "seerr"):
        hidden, _ = await asked_of(
            SEERR, "seerr_requests", served, {"search": "zelda"}, others=others
        )
    with shown.calling(hiding, "seerr"):
        found, _ = await asked_of(
            SEERR, "seerr_requests", served, {"search": "film"}, others=others
        )
    assert _ids(hidden) == []
    assert _ids(found) == [1]
    assert "Zelda" not in dumped(found)


# --- local accounts that a setting links to a person (#611) ---------------------------------------


def _local_world(
    linked: dict[int, str], *, users_total: int | None = None, count: int = 6
) -> tuple[dict[str, object], list[httpx.QueryParams], dict[str, Any]]:
    """Requests in turn by Ann (user 1, Plex 501), by a local account (user 12) and by another
    local account (user 15)."""
    asked: list[httpx.QueryParams] = []
    people = [
        user(id=1, displayName="Ann", plexId=501, userType=1),
        user(id=12, displayName="Kid", plexId=None, userType=2),
        user(id=15, displayName="Gran", plexId=None, userType=2),
    ]
    rows = [request(id=n, media=media(tmdbId=n), requestedBy=people[n % 3]) for n in range(count)]
    rows = rows[1:]

    def listing(sent: httpx.Request) -> httpx.Response:
        params = sent.url.params
        asked.append(params)
        mine = [
            r
            for r in rows
            if "requestedBy" not in params or r["requestedBy"]["id"] == int(params["requestedBy"])
        ]
        take, skip = int(params["take"]), int(params["skip"])
        body = {"pageInfo": {"results": len(mine)}, "results": mine[skip : skip + take]}
        return httpx.Response(200, json=body)

    listed = {"pageInfo": {"results": users_total or len(people)}, "results": people}
    served = answers(**{LIST: listing, USERS: listed})
    options = {
        "local_accounts": [{"seerr_user_id": key, "person": code} for key, code in linked.items()]
    }
    return served, asked, options


async def _linked_call(
    linked: dict[int, str], arguments: dict[str, Any], **world: Any
) -> tuple[Any, list[httpx.QueryParams]]:
    served, asked, options = _local_world(linked, **world)
    output, _ = await asked_of(
        SEERR, "seerr_requests", served, arguments, others=libraries(), options=options
    )
    return output, asked


async def test_a_linked_local_account_carries_the_code_and_says_where_it_is_from() -> None:
    code = _person_of(501)
    output, _ = await _linked_call({12: code}, {})
    by_id = {r.request_id: r for r in output.requests}
    linked, unlinked, own = by_id[1], by_id[2], by_id[3]
    assert (linked.person, linked.person_from, linked.local_account) == (code, "setting", False)
    assert (unlinked.person, unlinked.person_from, unlinked.local_account) == (None, None, True)
    assert (own.person, own.person_from) == (code, None)
    assert se.LINKED in output.own_notes()
    assert se.LINKED in output.text()


async def test_the_setting_is_not_applied_to_an_account_that_is_not_local() -> None:
    other = _person_of(999)
    output, _ = await _linked_call({1: other}, {})
    own = [r for r in output.requests if r.request_id == 3]
    assert (own[0].person, own[0].person_from) == (_person_of(501), None)
    assert se.LINKED not in output.own_notes()
    # A row for a user that is not local, or for nobody: said as it is, without the ID.
    for key in (1, 99):
        with pytest.raises(ToolError, match="no local account in Seerr's list has") as refused:
            await _linked_call({key: other}, {"person": other})
        assert "links none" not in str(refused.value)
        assert str(key) not in str(refused.value)
    with pytest.raises(ToolError, match="local_accounts links none to it"):
        await _linked_call({12: _person_of(998)}, {"person": other})


async def test_person_finds_a_linked_local_account_by_seerrs_own_filter() -> None:
    code = _person_of(999)
    output, asked = await _linked_call({12: code}, {"person": code})
    assert [p["requestedBy"] for p in asked] == ["12"]
    assert _ids(output) == [1, 4]


async def test_person_with_an_own_and_a_linked_account_gets_both() -> None:
    code = _person_of(501)
    output, asked = await _linked_call({12: code}, {"person": code})
    assert "requestedBy" not in asked[0]
    assert asked[0]["take"] == "500"
    assert _ids(output) == [1, 3, 4]
    assert (output.searched, output.total, output.next_offset) == (5, 5, None)
    said = output.text()
    assert f"3 requests by {code}, of 5 in Seerr's list (searched all 5 requests)" in said


async def test_person_with_two_accounts_reads_on_and_never_says_never_requested(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(se, "SCAN_TAKE", 2)
    monkeypatch.setattr(se, "SCAN_REQUESTS", 2)
    code = _person_of(501)
    first, _ = await _linked_call({12: code}, {"person": code})
    assert (_ids(first), first.next_offset) == ([1], 2)
    nothing, _ = await _linked_call({12: code}, {"person": code, "offset": 4, "tmdb_id": 999})
    assert nothing.searched == 1
    monkeypatch.setattr(se, "SCAN_TAKE", 1)
    monkeypatch.setattr(se, "SCAN_REQUESTS", 1)
    empty, _ = await _linked_call({12: code}, {"person": code, "offset": 1})
    assert _ids(empty) == []
    said = " ".join(empty.own_notes())
    assert "does not mean that they never requested anything" in said
    assert "local accounts that MCParr's setting links" in said


async def test_a_linked_row_beyond_the_users_read_is_still_found_in_the_requests() -> None:
    code = _person_of(999)
    output, asked = await _linked_call({12: code}, {"person": code}, users_total=900)
    assert "requestedBy" not in asked[0]
    assert _ids(output) == [1, 4]


async def test_a_title_search_can_be_narrowed_to_a_person_with_a_linked_account() -> None:
    code = _person_of(501)
    served, _, options = _local_world({12: code})
    movies = [{"id": n, "title": f"Film {n}", "tmdbId": n} for n in range(1, 6)]
    output, _ = await asked_of(
        SEERR,
        "seerr_requests",
        served,
        {"person": code, "search": "film"},
        others=libraries(movies=movies),
        options=options,
    )
    assert _ids(output) == [1, 3, 4]
    assert not output.untitled


@pytest.mark.parametrize(
    ("rows", "field"),
    [
        (
            [{"seerr_user_id": 12, "person": "Ann"}],
            "local_accounts.0.person: Value error, not a person code",
        ),
        (
            [{"seerr_user_id": 12, "person": 5}],
            "local_accounts.0.person: Value error, not a person code",
        ),
        (
            [{"seerr_user_id": "12", "person": "pn-k3m9x2pq7"}],
            "local_accounts.0.seerr_user_id: Value error, give the whole",
        ),
        (
            [{"seerr_user_id": 0, "person": "pn-k3m9x2pq7"}],
            "local_accounts.0.seerr_user_id: Value error, give the whole",
        ),
        (
            [{"seerr_user_id": True, "person": "pn-k3m9x2pq7"}],
            "local_accounts.0.seerr_user_id: Value error, give the whole",
        ),
        (
            [{"seerr_user_id": 1.5, "person": "pn-k3m9x2pq7"}],
            "local_accounts.0.seerr_user_id: Value error, give the whole",
        ),
        ([{"person": "pn-k3m9x2pq7"}], "seerr_user_id"),
        ([{"seerr_user_id": 1, "person": "pn-k3m9x2pq7", "name": "x"}], "Extra inputs"),
        (
            [{"seerr_user_id": 1, "person": "pn-k3m9x2pq7"}] * 2,
            "local_accounts.1.seerr_user_id: the same Seerr user ID is there twice",
        ),
        (
            [{"seerr_user_id": n, "person": "pn-k3m9x2pq7"} for n in range(1, 102)],
            "at most 100",
        ),
    ],
)
def test_the_setting_is_checked(rows: list[dict[str, Any]], field: str) -> None:
    instance = Instance(
        kind="seerr",
        name="requests",
        url=BASE,
        credential={"api_key": EnvReference(env="SEERR_KEY")},
        options={"local_accounts": rows},
    )
    found = " ".join(instance_problems(instance, SEERR.schema, "here"))
    assert field in found
    assert "Ann" not in found  # what was given is not repeated


@pytest.mark.parametrize(
    ("title", "text"),
    [("Amélie", "amelie"), ("Amelie", "AMÉLIE"), ("Æsop", "aesop")],
)
async def test_a_title_search_passes_over_accents_and_case(title: str, text: str) -> None:
    served, others, _ = _world(2, titles={1: title, 2: "Other"})
    output, _ = await asked_of(SEERR, "seerr_requests", served, {"search": text}, others=others)
    assert _ids(output) == [1]


async def test_a_text_that_folds_to_nothing_is_refused() -> None:
    served, _others, asked = _world(1)
    with pytest.raises(ValidationError, match="give some text of a title"):
        await asked_of(SEERR, "seerr_requests", served, {"search": "\u0301"})
    assert asked == []


@pytest.mark.parametrize("text", ["untrusted", "radarr.title", "<</>>"])
async def test_the_markup_around_a_title_is_not_searched(text: str) -> None:
    served, others, _ = _world(1, titles={1: "Film"})
    output, _ = await asked_of(SEERR, "seerr_requests", served, {"search": text}, others=others)
    assert _ids(output) == []


def _pages(
    rows: list[dict[str, Any]], counts: list[object]
) -> tuple[dict[str, object], list[tuple[int, int]]]:
    """The request list, each read counted as the next of ``counts`` says (the last one stays;
    None sends no count)."""
    asked: list[tuple[int, int]] = []

    def listing(sent: httpx.Request) -> httpx.Response:
        take, skip = int(sent.url.params["take"]), int(sent.url.params["skip"])
        counted = counts[min(len(asked), len(counts) - 1)]
        asked.append((skip, take))
        info = {} if counted is None else {"results": counted}
        return httpx.Response(200, json={"pageInfo": info, "results": rows[skip : skip + take]})

    return answers(**{LIST: listing}), asked


def _films(count: int) -> list[dict[str, Any]]:
    return [request(id=n, media=media(tmdbId=n)) for n in range(1, count + 1)]


def _titled_films(count: int, title: str = "Film") -> dict[str, Any]:
    return libraries(movies=[{"id": n, "title": title, "tmdbId": n} for n in range(1, count + 1)])


@pytest.mark.parametrize(
    ("rows", "counted", "arguments"),
    [
        (1200, 1200, {"search": "film", "limit": 2}),  # enough matches
        (3, None, {"search": "zzz"}),  # a short page
        (500, 500, {"search": "zzz"}),  # everything Seerr counts
    ],
)
async def test_a_title_search_reads_no_further_than_it_needs(
    rows: int, counted: int | None, arguments: dict[str, Any]
) -> None:
    served, asked = _pages(_films(rows), [counted])
    await asked_of(SEERR, "seerr_requests", served, arguments, others=_titled_films(rows))
    assert asked == [(0, 500)]


async def test_a_title_search_takes_no_more_rows_of_a_read_than_it_asked_for() -> None:
    rows = _films(501)
    asked: list[int] = []

    def listing(sent: httpx.Request) -> httpx.Response:
        skip = int(sent.url.params["skip"])
        asked.append(skip)
        return httpx.Response(200, json={"pageInfo": {"results": 501}, "results": rows[skip:]})

    output, _ = await asked_of(
        SEERR,
        "seerr_requests",
        answers(**{LIST: listing}),
        {"search": "zzz"},
        others=_titled_films(501),
    )
    assert asked == [0, 500]
    assert output.searched == 501


UNTITLED: Final = "of the requests read have no title"
NO_MATCH: Final = "No match here does not mean that it was never requested."
AS_SHOWN: Final = "text that MCParr does not show cannot match"


async def test_the_notes_of_a_search_that_matched_nothing_say_only_what_holds() -> None:
    served, _ = _pages(_films(2), [2])
    complete, _ = await asked_of(
        SEERR, "seerr_requests", served, {"search": "zzz"}, others=_titled_films(2)
    )
    assert NO_MATCH not in complete.text()
    assert UNTITLED not in complete.text()
    one_untitled, _ = await asked_of(
        SEERR, "seerr_requests", served, {"search": "zzz"}, others=_titled_films(1)
    )
    assert not one_untitled.truncated
    assert not one_untitled.titles_unavailable
    assert f"1 {UNTITLED}" in one_untitled.text()
    assert NO_MATCH in one_untitled.text()
    some, _ = await asked_of(
        SEERR, "seerr_requests", served, {"search": "film"}, others=_titled_films(1)
    )
    assert _ids(some) == [1]
    assert NO_MATCH not in some.text()


async def test_more_to_read_alone_keeps_no_match_from_reading_as_never() -> None:
    served, _ = _pages(_films(2600), [2600])
    output, _ = await asked_of(
        SEERR, "seerr_requests", served, {"search": "zzz"}, others=_titled_films(2600)
    )
    assert output.truncated
    assert not output.untitled
    assert not output.titles_unavailable
    assert NO_MATCH in output.text()


async def test_an_unread_library_alone_keeps_no_match_from_reading_as_never() -> None:
    served, _ = _pages(_films(2), [2])
    others = {
        **_titled_films(2),
        "more": (RADARR, {"/api/v3/movie": lambda _: httpx.Response(500)}),
    }
    output, _ = await asked_of(SEERR, "seerr_requests", served, {"search": "zzz"}, others=others)
    assert not output.truncated
    assert not output.untitled
    assert output.titles_unavailable == ["more"]
    assert NO_MATCH in output.text()


async def test_every_title_search_says_titles_are_compared_as_shown() -> None:
    served, others, _ = _world(2, titles={1: "Film", 2: "Film"})
    for arguments in ({"search": "film"}, {"search": "zzz"}):
        output, _ = await asked_of(SEERR, "seerr_requests", served, arguments, others=others)
        assert AS_SHOWN in output.text()
    plain, _ = await asked_of(SEERR, "seerr_requests", served, {}, others=others)
    assert AS_SHOWN not in plain.text()


@pytest.mark.parametrize("arguments", [{"search": "film"}, {"tmdb_id": 3}])
async def test_nothing_given_below_seerrs_count_is_not_the_end(
    arguments: dict[str, Any],
) -> None:
    served, _ = _pages(_films(500), [1200])
    output, _ = await asked_of(
        SEERR,
        "seerr_requests",
        served,
        {**arguments, "offset": 500},
        others=_titled_films(500),
    )
    assert (output.searched, output.total, output.truncated) == (0, 1200, True)
    assert output.next_offset is None
    said = output.past_end_note(RequestsInput(offset=500, **arguments))
    assert said is not None
    assert "those were not searched" in said


@pytest.mark.parametrize(("after", "shrank"), [(1199, True), (1200, False), (1201, False)])
async def test_requests_removed_between_reads_are_not_called_all_searched(
    after: int, shrank: bool
) -> None:
    served, _ = _pages(_films(after), [1200, after])
    output, _ = await asked_of(
        SEERR, "seerr_requests", served, {"search": "zzz"}, others=_titled_films(after)
    )
    said = output.text()
    assert ("one may have been passed over" in said) is shrank
    assert ("the list changed while it was read" in said) is shrank
    assert ("searched all" in said) is not shrank
    assert output.truncated is shrank


async def test_the_person_note_is_only_for_an_empty_answer() -> None:
    note = "Seerr lists only what was requested under this account"
    served, others, _ = _world(1)
    some, _ = await asked_of(
        SEERR, "seerr_requests", served, {"person": _person_of(502)}, others=others
    )
    none, _ = await asked_of(
        SEERR, "seerr_requests", served, {"person": _person_of(501)}, others=others
    )
    assert _ids(some) == [1]
    assert note not in some.text()
    assert _ids(none) == []
    assert note in none.text()


def _users(counted: int | None, size: int) -> tuple[Any, list[int]]:
    """Seerr's users, ``size`` of them to a page whatever was asked, counted as ``counted``."""
    pages: list[int] = []

    def listed(sent: httpx.Request) -> httpx.Response:
        skip = int(sent.url.params["skip"])
        pages.append(skip)
        found = [user(id=skip + n + 1, plexId=1000 + skip + n) for n in range(size)]
        info = {} if counted is None else {"results": counted}
        return httpx.Response(200, json={"pageInfo": info, "results": found})

    return listed, pages


@pytest.mark.parametrize(
    ("counted", "size", "reads", "said"),
    [
        (900, 3, [0], "not all were read"),  # a short page while Seerr counts more
        (100, 100, [0], "no user Seerr lists has that code"),  # every user counted was read
        (None, 100, [0, 100, 200, 300, 400], "not all were read"),  # full pages, no count
        (None, 3, [0], "no user Seerr lists has that code"),  # a short page, no count
    ],
)
async def test_an_unknown_code_is_told_from_users_that_were_not_read(
    counted: int | None, size: int, reads: list[int], said: str
) -> None:
    listed, pages = _users(counted, size)
    served, others, _ = _world(1, users=listed)
    with pytest.raises(ToolError, match=said):
        await asked_of(SEERR, "seerr_requests", served, {"person": _person_of(999)}, others=others)
    assert pages == reads


async def test_a_hidden_name_of_any_user_read_for_a_person_is_hidden_in_the_answer() -> None:
    offered = SEERR.values
    hiding = MaskPolicy(
        {"seerr": (DEFAULT_SHOWN - {ValueKind.DISPLAY_NAME}) & offered}, {"seerr": offered}
    )
    people = [user(id=2, displayName="Bea", plexId=502), user(id=3, displayName="Zelda", plexId=7)]
    served, others, _ = _world(
        1, titles={1: "Zelda's Film"}, users={"pageInfo": {"results": 2}, "results": people}
    )
    with shown.calling(hiding, "seerr"):
        output, _ = await asked_of(
            SEERR, "seerr_requests", served, {"person": _person_of(502)}, others=others
        )
    assert _ids(output) == [1]
    assert "Zelda" not in dumped(output)


async def test_a_person_picked_by_mcparr_is_told_of_requests_removed_while_it_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(se, "SCAN_TAKE", 2)
    code = _person_of(501)
    served, _, options = _local_world({12: code})
    rows = [request(id=n, requestedBy=user(id=1, plexId=501, userType=1)) for n in (1, 2, 3)]
    counts = iter([4, 3])

    def listing(sent: httpx.Request) -> httpx.Response:
        skip = int(sent.url.params["skip"])
        body = {"pageInfo": {"results": next(counts)}, "results": rows[skip : skip + 2]}
        return httpx.Response(200, json=body)

    output, _ = await asked_of(
        SEERR,
        "seerr_requests",
        {**served, **answers(**{LIST: listing})},
        {"person": code},
        others=libraries(),
        options=options,
    )
    assert "one may have been passed over" in output.text()
    assert "searched all" not in output.text()


async def test_a_person_with_two_accounts_needs_no_sonarr_or_radarr() -> None:
    code = _person_of(501)
    served, _, options = _local_world({12: code})
    output, _ = await asked_of(
        SEERR, "seerr_requests", served, {"person": code}, others={}, options=options
    )
    assert _ids(output) == [1, 3, 4]


async def test_one_request_picked_for_a_person_is_counted_in_the_singular() -> None:
    code = _person_of(501)
    served, _, options = _local_world({12: code})
    output, _ = await asked_of(
        SEERR,
        "seerr_requests",
        served,
        {"person": code, "tmdb_id": 1},
        others=libraries(),
        options=options,
    )
    assert f"1 request by {code}, of 5 in Seerr's list" in output.text()


async def test_a_scan_for_a_person_alone_that_runs_out_of_time_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(se, "SCAN_TAKE", 2)
    monkeypatch.setattr(se, "SCAN_SECONDS", -1.0)
    code = _person_of(501)
    output, _ = await _linked_call({12: code}, {"person": code})
    assert output.next_offset == 2
    assert "The time for reading ran out." in output.text()


def test_the_answers_fields_say_what_they_hold_where_mcparr_picks_a_persons_requests() -> None:
    fields = se.Requests.model_fields
    for name in ("searched", "next_offset", "places"):
        assert "a person whose requests MCParr picks itself" in str(fields[name].description)
    assert "where MCParr picks their requests itself, it counts the whole list" in str(
        fields["total"].description
    )

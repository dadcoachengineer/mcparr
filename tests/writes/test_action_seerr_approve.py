"""``seerr_approve_request``: the real server over a socket, with a made-up Seerr and Sonarr that
keep every request."""

from __future__ import annotations

import contextlib
import copy
import dataclasses
import json
import logging
import shutil
import sqlite3
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
from pydantic import ValidationError

from mcparr.kinds import KINDS
from mcparr.kinds.seerr import SEERR
from mcparr.service import allowed_for
from mcparr.tokens import set_token_tier
from mcparr.writes import journal, shipped
from mcparr.writes.actions import seerr_approve
from mcparr.writes.actions.seerr_approve import APPROVE_REQUEST, ApproveRequestInput
from mcparr.writes.classes import ActionClass, Audience, Confirmer, Effect, Tier
from mcparr.writes.elicit import build_prompt
from mcparr.writes.journal import Journal
from mcparr.writes.limits import LimitSettings
from mcparr.writes.spec import Change, Plan, Target
from writes import arr_rig
from writes.arr_rig import ArrRig, switches
from writes.person_rig import Person, said
from writes.test_search import call, no, served

pytestmark = pytest.mark.anyio

NAME = "seerr_approve_request"
KEY = "fake-api-key-0000"
MOVIE_TMDB = 900603
SHOW_TMDB = 900700
SHOW_TVDB = 900001
ASKER = "Sam Madeup"
SERVER_KEY = "fake-radarr-key-7777"
SECRETS = ("user@example.com", SERVER_KEY, "192.0.2.55", "192.0.2.56", "fake-plex-token-9999")
ACCOUNT = {
    "id": 4,
    "displayName": ASKER,
    "email": "user@example.com",
    "plexToken": "fake-plex-token-9999",
}
MOVIE_TITLE = "The Made-Up Lighthouse"
SHOW_TITLE = "Harbor of Nowhere"

Fault = Callable[[httpx.Request], Awaitable[httpx.Response]]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def movie(request_id: int, tmdb: int | None = None, **changed: Any) -> dict[str, Any]:
    # Request 12 is for MOVIE_TMDB, each other one for a movie of its own.
    tmdb = MOVIE_TMDB + request_id - 12 if tmdb is None else tmdb
    return {
        "id": request_id,
        "status": 1,
        "type": "movie",
        "is4k": False,
        "serverId": None,
        "createdAt": "2030-02-03T04:05:06.000Z",
        "updatedAt": "2030-02-03T04:05:06.000Z",
        "seasons": [],
        "media": {"mediaType": "movie", "tmdbId": tmdb, "status": 2, "status4k": 1},
        "requestedBy": ACCOUNT,
        "modifiedBy": ACCOUNT,
        **changed,
    }


def show(request_id: int, seasons: tuple[int, ...] = (2,), **changed: Any) -> dict[str, Any]:
    return movie(
        request_id,
        SHOW_TMDB,
        type="tv",
        seasons=[{"seasonNumber": one} for one in seasons],
        media={
            "mediaType": "tv",
            "tmdbId": SHOW_TMDB,
            "tvdbId": SHOW_TVDB,
            "status": 2,
            "status4k": 1,
        },
        **changed,
    )


def server(number: int = 0, **changed: Any) -> dict[str, Any]:
    return {
        "id": number,
        "is4k": False,
        "isDefault": True,
        "preventSearch": False,
        "tagRequests": False,
        "apiKey": SERVER_KEY,
        "hostname": "192.0.2.55",
        "externalUrl": "http://192.0.2.56:7878",
        **changed,
    }


def answer(status: int, content: object = None) -> Fault:
    async def fault(_: httpx.Request) -> httpx.Response:
        body = content if content is not None else {"message": "at Secret.stack (/app/x.js)"}
        return httpx.Response(status, json=body)

    return fault


def cut(error: type[httpx.RequestError] = httpx.ReadTimeout) -> Fault:
    async def fault(request: httpx.Request) -> httpx.Response:
        raise error("fake: dropped", request=request)

    return fault


class FakeSeerr:
    def __init__(self, *requests: dict[str, Any]) -> None:
        self.requests = {one["id"]: copy.deepcopy(one) for one in requests}
        self.radarr: list[dict[str, Any]] = [server()]
        self.sonarr: list[dict[str, Any]] = [server()]
        self.movies: dict[int, dict[str, Any]] = {
            MOVIE_TMDB: {"id": MOVIE_TMDB, "title": MOVIE_TITLE, "releaseDate": "2019-05-01"}
        }
        for number in (1, 2):
            title = f"{MOVIE_TITLE} {number + 1}"
            self.movies[MOVIE_TMDB + number] = {"id": MOVIE_TMDB + number, "title": title}
        self.shows: dict[int, dict[str, Any]] = {
            SHOW_TMDB: {
                "id": SHOW_TMDB,
                "name": SHOW_TITLE,
                "firstAirDate": "2019-01-01",
                "seasons": [
                    {"seasonNumber": 1, "episodeCount": 10},
                    {"seasonNumber": 2, "episodeCount": 8},
                ],
            }
        }
        self.log: list[tuple[str, str]] = []
        self.faults: dict[tuple[str, str, int], Fault] = {}
        # What the request reads as once approved.
        self.after = 2

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["x-api-key"] == KEY
        assert (request.url.query, request.content) == (b"", b"")
        method, path = request.method, request.url.path
        self.log.append((method, path))
        fault = self.faults.get((method, path, self.log.count((method, path))))
        if fault is not None:
            return await fault(request)
        words = path.split("/")[3:]
        if method == "GET" and words == ["settings", "radarr"]:
            return httpx.Response(200, json=self.radarr)
        if method == "GET" and words == ["settings", "sonarr"]:
            return httpx.Response(200, json=self.sonarr)
        if method == "GET" and words[0] in ("movie", "tv"):
            found = (self.movies if words[0] == "movie" else self.shows).get(int(words[1]))
            return httpx.Response(404 if found is None else 200, json=found or {})
        if words[0] == "request" and int(words[1]) in self.requests:
            one = self.requests[int(words[1])]
            if method == "GET" and len(words) == 2:
                return httpx.Response(200, json=one)
            if method == "POST" and words[2:] == ["approve"]:
                if one["status"] != 1:
                    return httpx.Response(409, json={})
                one["status"] = self.after
                return httpx.Response(200, json=one)
        return httpx.Response(404, json={"message": "not found"})

    @property
    def posts(self) -> list[int]:
        return [int(path.split("/")[4]) for method, path in self.log if method == "POST"]

    def reads(self, part: str) -> int:
        return sum(method == "GET" and part in path for method, path in self.log)


def episode(season: int, number: int, **changed: Any) -> dict[str, Any]:
    return {
        "seasonNumber": season,
        "episodeNumber": number,
        "monitored": True,
        "hasFile": False,
        "airDateUtc": "2020-01-01T00:00:00Z",
        **changed,
    }


class FakeLibrary:
    """A Sonarr that has the show, as the counting reads it."""

    def __init__(self, episodes: list[dict[str, Any]] | None = None) -> None:
        self.series: list[dict[str, Any]] = [
            {"id": 7, "tvdbId": SHOW_TVDB, "tmdbId": SHOW_TMDB, "title": "x"}
        ]
        self.episodes = [] if episodes is None else episodes
        self.log: list[tuple[str, str, str]] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.log.append((request.method, request.url.path, request.url.query.decode()))
        if request.url.path.endswith("/series"):
            return httpx.Response(200, json=self.series)
        return httpx.Response(200, json=self.episodes)


def build(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    app: FakeSeerr,
    *,
    owner: str | None = "model",
    library: FakeLibrary | None = None,
    writes: dict[str, Any] | None = None,
) -> ArrRig:
    monkeypatch.setitem(arr_rig.HOSTS, "seerr", "192.0.2.13")
    if library is None:
        monkeypatch.delitem(arr_rig.HOSTS, "sonarr", raising=False)
    fakes: dict[str, Any] = {"seerr": app, "sonarr": library}
    real = arr_rig.FakeArr
    monkeypatch.setattr(arr_rig, "FakeArr", lambda kind: fakes.get(kind) or real(kind))
    found = switches(confirmers=None)
    for entry in found["instances"].values():
        entry["indexer"] = True
    if owner is not None:
        found["confirmers"] = {NAME: owner}
    found.update(writes or {})
    rig = ArrRig(tmp_path, monkeypatch, writes=found)
    set_token_tier(rig.data_dir, "local", Tier.INDEXER)
    return rig


def wanted(*requests: dict[str, Any]) -> dict[str, Any]:
    return {
        "requests": [
            {
                "request_id": one["id"],
                "tmdb_id": one["media"]["tmdbId"],
                "media_type": one["type"],
            }
            for one in requests
        ]
    }


async def approve(
    rig: ArrRig, *requests: dict[str, Any], person: Person | None = None, **more: Any
) -> tuple[str, Any, Person]:
    return await call(rig, NAME, {**wanted(*requests), **more}, person)


def sent_rows(rig: ArrRig) -> list[dict[str, object]]:
    return [row for row in rig.rows() if row["event"] == "sending"]


def all_text(text: str, result: Any, person: Person, rig: ArrRig) -> str:
    return json.dumps(
        [text, result.structured_content, person.asked, Journal(rig.db).rows()], default=str
    )


# --- what the action is ---------------------------------------------------------------------------


def test_what_the_spec_says_of_it() -> None:
    assert APPROVE_REQUEST in shipped.ACTIONS
    assert APPROVE_REQUEST.cls is ActionClass.INDEXER
    assert APPROVE_REQUEST.effects == {Effect.SEARCH, Effect.NOTIFY, Effect.PROVIDER}
    assert APPROVE_REQUEST.audience is Audience.REQUESTER
    assert APPROVE_REQUEST.confirmed_by is Confirmer.PERSON
    assert APPROVE_REQUEST.owner_may_delegate is True
    (rule,) = APPROVE_REQUEST.write_rules
    assert rule == seerr_approve.APPROVE
    assert seerr_approve.APPROVE.method == "POST"
    assert seerr_approve.APPROVE.path == "/api/v1/request/{request_id:int}/approve"


def test_no_read_tool_can_send_the_lookups_or_read_the_servers() -> None:
    mine = {"radarr_servers", "sonarr_servers", "movie_details", "show_details"}
    assert mine <= set(APPROVE_REQUEST.plan_reads)
    for tool in SEERR.tools:
        assert not mine & allowed_for(tool, KINDS).get("seerr", frozenset())
    others = [spec for spec in shipped.ACTIONS if spec is not APPROVE_REQUEST]
    assert not [spec.name for spec in others if mine & set(spec.plan_reads)]


@pytest.mark.parametrize(
    "changed",
    [
        {"requests": []},
        {"requests": [{"request_id": 1, "tmdb_id": 1, "media_type": "movie"}] * 26},
        {"requests": [{"request_id": 1, "tmdb_id": 1, "media_type": "show"}]},
        {"requests": [{"request_id": 1, "tmdb_id": 1, "media_type": "tv", "seasons": [1]}]},
        {"profile": "x"},
    ],
)
def test_the_arguments_are_closed_and_change_no_setting(changed: dict[str, Any]) -> None:
    base = {"requests": [{"request_id": 1, "tmdb_id": 1, "media_type": "movie"}]}
    with pytest.raises(ValidationError):
        ApproveRequestInput.model_validate_json(json.dumps({**base, **changed}))


# --- under "No one" -------------------------------------------------------------------------------


async def test_one_movie_under_no_one_is_one_post_and_no_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    one = movie(12)
    app = FakeSeerr(one)
    rig = build(tmp_path, monkeypatch, app)
    text, result, person = await approve(rig, one)
    assert not result.is_error, text
    assert person.asked == []
    assert app.posts == [12]
    # The title is in the result, since no question showed it.
    assert MOVIE_TITLE in text
    assert "has not checked that it arrived" in text
    assert not [secret for secret in SECRETS if secret in all_text(text, result, person, rig)]


@pytest.mark.parametrize(
    "requests",
    [(show(12),), (movie(12), movie(13))],
    ids=["a show", "two movies"],
)
async def test_a_show_or_several_ask_a_person_even_under_no_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, requests: tuple[dict[str, Any], ...]
) -> None:
    app = FakeSeerr(*requests)
    rig = build(tmp_path, monkeypatch, app)
    text, result, person = await approve(rig, *requests, person=no())
    assert len(person.asked) == 1, text
    assert app.posts == []
    assert result.is_error


@pytest.mark.parametrize(
    "changed",
    [
        {"media": {"mediaType": "tv", "tmdbId": MOVIE_TMDB, "status": 2, "status4k": 1}},
        {"media": {"tmdbId": MOVIE_TMDB, "status": 2, "status4k": 1}},
        {"seasons": [{"seasonNumber": 1}]},
        {"is4k": None},
        {"status": 7},
    ],
)
async def test_a_request_that_is_not_certainly_a_pending_movie_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: dict[str, Any]
) -> None:
    one = movie(12)
    app = FakeSeerr({**one, **changed})
    rig = build(tmp_path, monkeypatch, app)
    text, result, person = await approve(rig, one)
    assert result.is_error, text
    assert (person.asked, app.posts) == ([], [])


# --- the question ---------------------------------------------------------------------------------


async def test_the_question_for_a_show(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    one = show(12, (1, 2))
    app = FakeSeerr(one)
    rig = build(tmp_path, monkeypatch, app, owner=None)
    text, result, person = await approve(rig, one)
    assert not result.is_error, text
    (question,) = person.asked
    assert SHOW_TITLE in question
    assert "seasons 1, 2" in question
    assert "18 episodes in the seasons asked for, as Seerr lists them" in question
    assert "search its missing episodes in other seasons" in question
    assert "A season pack can hold more." in question
    assert ASKER in question
    assert "MCParr can't undo it" in question
    assert question.count("told") == 1
    assert "It also means" not in question
    assert app.posts == [12]
    assert not [secret for secret in SECRETS if secret in all_text(text, result, person, rig)]


@pytest.mark.parametrize(
    "fault",
    [answer(500), answer(404), cut(), answer(200, {"id": 1, "name": "Another"}), answer(200, [])],
    ids=["500", "404", "cut", "another id", "no object"],
)
async def test_a_lookup_that_fails_still_asks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: Fault
) -> None:
    one = show(12)
    app = FakeSeerr(one)
    for nth in (1, 2, 3):
        app.faults[("GET", f"/api/v1/tv/{SHOW_TMDB}", nth)] = fault
    rig = build(tmp_path, monkeypatch, app, owner=None)
    text, result, person = await approve(rig, one)
    assert not result.is_error, text
    (question,) = person.asked
    assert "Episode count not known." in question
    assert "Title not known." in question
    assert f"https://www.themoviedb.org/tv/{SHOW_TMDB}" in question
    assert app.posts == [12]


async def test_a_lookup_that_hangs_still_asks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def hang(_: httpx.Request) -> httpx.Response:
        await anyio.sleep_forever()
        raise AssertionError

    monkeypatch.setattr(seerr_approve, "LOOKUP_SECONDS", 0.2)
    one = movie(12)
    app = FakeSeerr(one)
    for nth in (1, 2, 3):
        app.faults[("GET", f"/api/v1/movie/{MOVIE_TMDB}", nth)] = hang
    rig = build(tmp_path, monkeypatch, app, owner=None)
    text, result, person = await approve(rig, one)
    assert not result.is_error, text
    assert "Title not known." in person.asked[0]


async def test_a_count_that_changes_while_asked_is_still_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    one = show(12)
    app = FakeSeerr(one)

    async def more() -> None:
        app.shows[SHOW_TMDB]["seasons"][1]["episodeCount"] = 9

    rig = build(tmp_path, monkeypatch, app, owner=None)
    text, result, _ = await approve(rig, one, person=Person(meanwhile=more))
    assert not result.is_error, text
    assert app.posts == [12]


async def test_the_count_is_sonarrs_where_it_has_the_show(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = FakeLibrary(
        [
            episode(2, 1),
            episode(2, 2, monitored=False),
            episode(2, 3, hasFile=True),
            episode(2, 4, airDateUtc="2999-01-01T00:00:00Z"),
            episode(1, 1),
            episode(1, 2, monitored=False),
            episode(1, 3, hasFile=True),
            episode(0, 1),
        ]
    )
    one = show(12)
    rig = build(tmp_path, monkeypatch, FakeSeerr(one), owner=None, library=library)
    _, _, person = await approve(rig, one, person=no())
    assert (
        "Sonarr searches for up to 4 episodes, by what yours has: 2 in the seasons asked for, "
        "2 in other seasons."
    ) in person.asked[0]
    assert {method for method, _, _ in library.log} == {"GET"}


@pytest.mark.parametrize(
    ("episodes", "said"),
    [
        ([episode(2, 1)], "Sonarr searches for up to 1 episode, by what yours has."),
        ([episode(2, 1, hasFile=True)], "Your Sonarr has no aired episode without a file now."),
        ([episode(1, 1, hasFile=True)], "Your Sonarr does not list season 2 yet."),
    ],
)
async def test_what_else_sonarrs_count_says(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    episodes: list[dict[str, Any]],
    said: str,
) -> None:
    one = show(12)
    library = FakeLibrary(episodes)
    rig = build(tmp_path, monkeypatch, FakeSeerr(one), owner=None, library=library)
    _, _, person = await approve(rig, one, person=no())
    assert said in person.asked[0]


@pytest.mark.parametrize("changed", [{"series": []}, {"request": {"is4k": True}}])
async def test_sonarr_is_not_counted_for_a_show_it_lacks_or_a_4k_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: dict[str, Any]
) -> None:
    library = FakeLibrary([episode(2, 1)])
    library.series = changed.get("series", library.series)
    one = show(12, **changed.get("request", {}))
    app = FakeSeerr(one)
    app.sonarr = [server(), server(1, is4k=True)]
    rig = build(tmp_path, monkeypatch, app, owner=None, library=library)
    _, _, person = await approve(rig, one, person=no())
    assert "8 episodes in the seasons asked for, as Seerr lists them" in person.asked[0]


async def test_a_search_that_seerr_does_not_ask_for_is_said(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    one = show(12)
    app = FakeSeerr(one)
    app.sonarr = [server(preventSearch=True, tagRequests=True)]
    rig = build(tmp_path, monkeypatch, app, owner=None)
    _, _, person = await approve(rig, one, person=no())
    (question,) = person.asked
    assert "asks for no search" in question
    assert "can search your indexers" not in question
    assert "search its missing episodes" not in question
    assert "A season pack" not in question
    assert "Seerr also tags it with the requester's name." in question


async def test_several_are_one_question_that_names_each(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests = (movie(12), show(13, (1,)))
    app = FakeSeerr(*requests)
    rig = build(tmp_path, monkeypatch, app)
    text, result, person = await approve(rig, *requests)
    assert not result.is_error, text
    (question,) = person.asked
    for part in (MOVIE_TITLE, SHOW_TITLE, "season 1", "10 episodes", ASKER, "2 in all"):
        assert part in question, question
    assert app.posts == [12, 13]


# --- which server ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("servers", "changed", "sent"),
    [
        ([], {}, False),
        ([server(isDefault=False)], {}, False),
        ([server(is4k=True)], {}, False),
        ([server()], {"is4k": True}, False),
        ([server(is4k=True)], {"is4k": True}, True),
        ([server()], {"serverId": 3}, False),
        ([server(3, isDefault=False)], {"serverId": 3}, True),
        ([server(3, is4k=True)], {"serverId": 3}, False),
        ([server()], {"serverId": -1}, True),
    ],
)
async def test_only_a_request_seerr_has_a_server_for_is_approved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    servers: list[dict[str, Any]],
    changed: dict[str, Any],
    sent: bool,
) -> None:
    one = movie(12, **changed)
    app = FakeSeerr(one)
    app.radarr = servers
    rig = build(tmp_path, monkeypatch, app)
    text, _, _ = await approve(rig, one)
    assert app.posts == ([12] if sent else []), text
    if not sent:
        assert "no Radarr server" in text


@pytest.mark.parametrize("field", ["preventSearch", "tagRequests", "id"])
async def test_a_server_setting_that_changes_while_asked_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    one = movie(12)
    app = FakeSeerr(one)

    async def change() -> None:
        app.radarr[0][field] = 5 if field == "id" else True

    rig = build(tmp_path, monkeypatch, app, owner=None)
    text, result, _ = await approve(rig, one, person=Person(meanwhile=change))
    assert result.is_error, text
    assert app.posts == []


# --- refusals -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("second", "said"),
    [
        (movie(13, status=2), "This request is not pending, it is approved."),
        (movie(13, tmdb=5), "another TMDB id"),
    ],
)
async def test_one_bad_request_of_several_refuses_all_and_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, second: dict[str, Any], said: str
) -> None:
    app = FakeSeerr(movie(12), second)
    rig = build(tmp_path, monkeypatch, app)
    text, result, person = await approve(rig, movie(12), movie(13))
    assert result.is_error
    for part in ("Request 13: ", said, "none of them"):
        assert part in text, text
    assert (person.asked, app.posts) == ([], [])


async def test_a_request_listed_twice_and_an_unknown_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = FakeSeerr(movie(12))
    rig = build(tmp_path, monkeypatch, app)
    async with served(rig) as (client, _, _):
        text = said(await client.call_tool(NAME, wanted(movie(12), movie(12))))
        assert "twice" in text
        text = said(await client.call_tool(NAME, wanted(movie(99))))
        assert "Seerr has no request with this id." in text
    assert app.posts == []


async def test_a_dry_run_sends_nothing_and_asks_nobody(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = FakeSeerr(movie(12), show(13))
    rig = build(tmp_path, monkeypatch, app)
    text, result, person = await approve(rig, movie(12), show(13), dry_run=True)
    assert not result.is_error, text
    assert (person.asked, app.posts) == ([], [])


# --- the sends ------------------------------------------------------------------------------------

THREE = (movie(12), movie(13), movie(14))


def ends(rig: ArrRig) -> list[tuple[object, object]]:
    """Each sent attempt's target and the outcome of its ``settled`` row."""
    rows = rig.rows()
    return [
        (
            sending["target_ref"],
            next(
                (
                    r["outcome"]
                    for r in rows
                    if r["attempt"] == sending["attempt"] and r["event"] == "settled"
                ),
                None,
            ),
        )
        for sending in rows
        if sending["event"] == "sending"
    ]


async def test_each_is_read_again_right_before_its_own_send_and_has_its_own_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = FakeSeerr(*THREE)
    rig = build(tmp_path, monkeypatch, app)
    text, result, _ = await approve(rig, *THREE)
    assert not result.is_error, text
    assert "3 of 3 requests approved." in text
    assert app.posts == [12, 13, 14]
    for number in (12, 13, 14):
        post = app.log.index(("POST", f"/api/v1/request/{number}/approve"))
        before = app.log[post - 2 : post]
        assert ("GET", f"/api/v1/request/{number}") in before, app.log
    assert len({row["attempt"] for row in sent_rows(rig)}) == 3
    assert [outcome for _, outcome in ends(rig)] == ["applied"] * 3


@pytest.mark.parametrize(
    ("fault", "heading"),
    [
        (cut(), "Unclear: MCParr cannot tell whether Seerr approved it"),
        (answer(404), "Unclear: MCParr cannot tell whether Seerr approved it"),
        (answer(500), "Unclear: MCParr cannot tell whether Seerr approved it"),
        (answer(403), "Refused by Seerr"),
    ],
    ids=["cut", "404", "500", "403"],
)
async def test_the_first_unclear_or_refused_send_stops_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: Fault, heading: str
) -> None:
    app = FakeSeerr(*THREE)
    app.faults[("POST", "/api/v1/request/13/approve", 1)] = fault
    rig = build(tmp_path, monkeypatch, app)
    text, result, _ = await approve(rig, *THREE)
    assert result.is_error
    assert app.posts == [12, 13]
    assert "1 of 3 requests approved." in text
    assert heading in text, text
    assert "Not sent (1)" in text or "Not sent" in text
    assert "at Secret.stack" not in text


@pytest.mark.parametrize("after", [4, 1, 3])
async def test_an_approval_that_reads_back_otherwise_stops_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after: int
) -> None:
    app = FakeSeerr(*THREE)
    app.after = after
    rig = build(tmp_path, monkeypatch, app)
    text, result, _ = await approve(rig, *THREE)
    assert result.is_error
    assert app.posts == [12]
    assert "Sent, but Seerr shows something else" in text, text


async def test_a_read_back_that_fails_stops_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = FakeSeerr(*THREE)
    # Read at the preview, at the whole re-plan, right before the send, and back.
    app.faults[("GET", "/api/v1/request/12", 4)] = answer(500)
    rig = build(tmp_path, monkeypatch, app)
    text, _, _ = await approve(rig, *THREE)
    assert app.posts == [12], app.log
    assert "not read back" in text, text


@pytest.mark.parametrize(
    "change",
    [
        {"status": 3},
        {"updatedAt": "2031-01-01T00:00:00.000Z"},
        None,
    ],
    ids=["declined", "edited", "gone"],
)
async def test_one_that_changed_since_the_yes_is_left_and_the_rest_go(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: dict[str, Any] | None
) -> None:
    app = FakeSeerr(*THREE)

    async def meanwhile(request: httpx.Request) -> httpx.Response:
        # Between the first send and the second request's own read.
        if change is None:
            del app.requests[13]
        else:
            app.requests[13].update(change)
        app.requests[12]["status"] = 2
        return httpx.Response(200, json=app.requests[12])

    app.faults[("POST", "/api/v1/request/12/approve", 1)] = meanwhile
    rig = build(tmp_path, monkeypatch, app)
    text, _, _ = await approve(rig, *THREE)
    assert app.posts == [12, 14], text
    assert "2 of 3 requests approved." in text
    assert "Not sent" in text


async def test_the_whole_set_must_fit_the_limits_before_the_first_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = FakeSeerr(*THREE)
    rig = build(tmp_path, monkeypatch, app, writes={"limits": {"indexer": {"per_hour": 2}}})
    text, result, person = await approve(rig, *THREE)
    assert result.is_error, text
    assert (app.posts, person.asked) == ([], [])


async def test_a_repeated_code_sends_nothing_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = FakeSeerr(*THREE)
    app.faults[("POST", "/api/v1/request/13/approve", 1)] = cut()
    rig = build(tmp_path, monkeypatch, app)
    async with served(rig) as (client, _, _):
        await client.call_tool(NAME, wanted(*THREE))
        assert app.posts == [12, 13]
        again = await client.call_tool(NAME, wanted(*THREE))
        assert again.is_error, said(again)
    assert app.posts == [12, 13]


async def test_a_set_that_is_sent_again_after_a_stop_is_refused_as_a_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = FakeSeerr(*THREE)
    app.after = 4
    rig = build(tmp_path, monkeypatch, app)
    async with served(rig) as (client, _, _):
        await client.call_tool(NAME, wanted(*THREE))
        app.after = 2
        # 13 and 14 were never sent, so they can be approved now.
        result = await client.call_tool(NAME, wanted(movie(13), movie(14)))
    assert not result.is_error, said(result)
    assert app.posts == [12, 13, 14]


@pytest.mark.parametrize("status", [2, 3, 5])
async def test_an_app_that_approves_in_any_state_is_not_sent_a_changed_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    # Jellyseerr and Overseerr approve whatever the status: the look before the send holds.
    one = movie(12)
    app = FakeSeerr(one)

    async def meanwhile() -> None:
        app.requests[12]["status"] = status

    rig = build(tmp_path, monkeypatch, app, owner=None)
    text, result, _ = await approve(rig, one, person=Person(meanwhile=meanwhile))
    assert result.is_error, text
    assert app.posts == []


async def test_a_new_default_server_since_the_question_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    one = movie(12)
    app = FakeSeerr(one)

    async def meanwhile() -> None:
        app.radarr = [server(0, isDefault=False), server(1)]

    rig = build(tmp_path, monkeypatch, app, owner=None)
    text, result, _ = await approve(rig, one, person=Person(meanwhile=meanwhile))
    assert result.is_error, text
    assert app.posts == []


async def test_two_sonarrs_give_no_count_of_their_own() -> None:
    class Both:
        def other_instances(self, kind: str) -> list[str]:
            return ["sonarr", "sonarr2"]

        def other_client(self, instance: str) -> None:
            raise AssertionError("two Sonarrs: neither is read")

    read = seerr_approve._One({"is_4k": False}, "", (), SHOW_TVDB)
    assert await seerr_approve._sonarr_counts(Both(), [read]) == {}  # type: ignore[arg-type]


async def test_no_key_address_or_email_reaches_the_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    app = FakeSeerr(movie(12), show(13))
    app.faults[("POST", "/api/v1/request/13/approve", 1)] = answer(
        500, {"message": f"user@example.com {SERVER_KEY} 192.0.2.55"}
    )
    rig = build(tmp_path, monkeypatch, app)
    text, result, person = await approve(rig, movie(12), show(13))
    everything = all_text(text, result, person, rig) + caplog.text
    assert not [secret for secret in SECRETS if secret in everything]


# --- what ends a set between two sends ------------------------------------------------------------


def _stop(rig: ArrRig) -> None:
    rig.service._stopping = True


def _lose_lease(rig: ArrRig) -> None:
    assert rig.service.harness is not None
    rig.service.harness.lease.release()


def _refused_rows(rig: ArrRig) -> list[object]:
    return [row["detail"] for row in rig.rows() if row["event"] == "refused"]


@pytest.mark.parametrize("end", [_stop, _lose_lease], ids=["a stop", "the lease lost"])
async def test_nothing_more_is_sent_after_a_stop_or_a_lost_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, end: Callable[[ArrRig], None]
) -> None:
    app = FakeSeerr(*THREE)
    rig = build(tmp_path, monkeypatch, app)

    async def then_end(_: httpx.Request) -> httpx.Response:
        end(rig)
        app.requests[12]["status"] = 2
        return httpx.Response(200, json=app.requests[12])

    app.faults[("POST", "/api/v1/request/12/approve", 1)] = then_end
    text, result, _ = await approve(rig, *THREE)
    assert result.is_error, text
    assert app.posts == [12]
    assert "Not sent" in text


async def test_with_too_little_time_left_nothing_more_is_begun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = FakeSeerr(*THREE)
    rig = build(tmp_path, monkeypatch, app)
    assert rig.service.harness is not None
    rig.service.harness.confirms.send_room = 100_000.0
    text, result, _ = await approve(rig, *THREE)
    assert result.is_error, text
    assert app.posts == []
    assert "too little time" in text
    assert len(_refused_rows(rig)) == 3


async def test_a_call_cut_off_in_a_send_records_what_was_not_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = FakeSeerr(*THREE)
    rig = build(tmp_path, monkeypatch, app)
    arrived, go = anyio.Event(), anyio.Event()

    async def held(_: httpx.Request) -> httpx.Response:
        arrived.set()
        await go.wait()
        app.requests[13]["status"] = 2
        return httpx.Response(200, json=app.requests[13])

    app.faults[("POST", "/api/v1/request/13/approve", 1)] = held
    results: list[Any] = []
    async with served(rig) as (client, _, _):

        async def ask() -> None:
            results.append(await client.call_tool(NAME, wanted(*THREE)))

        async with anyio.create_task_group() as group:
            group.start_soon(ask)
            await arrived.wait()
            for scope in list(rig.service._in_flight):
                scope.cancel()
            await anyio.wait_all_tasks_blocked()
            go.set()
    assert app.posts == [12, 13]
    assert len(sent_rows(rig)) == 2
    assert "voided; not sent" in str(_refused_rows(rig))
    assert "1 of 3" in said(results[0]) or "2 of 3" in said(results[0]), said(results[0])


@pytest.mark.parametrize(
    ("episodes", "said_of_them"),
    [
        ([episode(2, 1)], "1 missing episode of these seasons becomes monitored."),
        ([episode(2, 1), episode(2, 2)], "2 missing episodes of these seasons become monitored."),
    ],
    ids=["one", "two"],
)
async def test_with_no_search_asked_sonarrs_episodes_are_said_to_be_monitored(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    episodes: list[dict[str, Any]],
    said_of_them: str,
) -> None:
    one = show(12)
    app = FakeSeerr(one)
    app.sonarr = [server(preventSearch=True)]
    library = FakeLibrary([*episodes, episode(1, 1)])
    rig = build(tmp_path, monkeypatch, app, owner=None, library=library)
    _, _, person = await approve(rig, one, person=no())
    (question,) = person.asked
    assert said_of_them in question
    assert "searches for" not in question
    assert "A season pack" not in question
    assert "It also means" not in question


async def test_a_servers_key_is_masked_where_another_text_holds_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = FakeSeerr(movie(12))
    app.movies[MOVIE_TMDB]["title"] = f"{MOVIE_TITLE} {SERVER_KEY}"
    rig = build(tmp_path, monkeypatch, app, owner=None)
    text, result, person = await approve(rig, movie(12))
    assert not result.is_error, text
    assert MOVIE_TITLE in person.asked[0]
    assert SERVER_KEY not in all_text(text, result, person, rig)


async def test_room_taken_by_another_call_before_the_first_send_sends_none_of_the_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = movie(15)
    app = FakeSeerr(*THREE, other)
    app.movies[MOVIE_TMDB + 3] = {"id": MOVIE_TMDB + 3, "title": "Another Made-Up"}
    rig = build(tmp_path, monkeypatch, app, writes={"limits": {"indexer": {"per_hour": 3}}})
    assert rig.service.harness is not None
    confirms = rig.service.harness.confirms
    send_each = confirms._send_each
    async with served(rig) as (client, _, s):

        async def after_the_checks(*args: Any) -> Any:
            # Between the checks of the whole set and its first send, one movie goes through.
            async with s.client() as second:
                result = await second.call_tool(NAME, wanted(other))
                assert not result.is_error, said(result)
            return await send_each(*args)

        monkeypatch.setattr(confirms, "_send_each", after_the_checks)
        result = await client.call_tool(NAME, wanted(*THREE))
    assert result.is_error, said(result)
    assert app.posts == [15]


# --- a call that is larger than a limit -----------------------------------------------------------

MORE_THAN_THE_LIMIT = "This call is larger than that limit: send at most {} in one call."


def capped(per_hour: int | str, per_day: int | str = "off", **more: int) -> dict[str, Any]:
    return {"limits": {"indexer": {"per_hour": per_hour, "per_day": per_day}, **more}}


@pytest.mark.parametrize("cap", [3, 4, "off"], ids=["the number", "above it", "no cap"])
async def test_a_call_that_fits_the_limit_is_asked_and_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cap: int | str
) -> None:
    app = FakeSeerr(*THREE)
    rig = build(tmp_path, monkeypatch, app, writes=capped(cap))
    text, result, person = await approve(rig, *THREE)
    assert not result.is_error, text
    assert (len(person.asked), app.posts) == (1, [12, 13, 14])


@pytest.mark.parametrize(
    ("writes", "limit", "ending"),
    [
        (capped(2), "hour", MORE_THAN_THE_LIMIT.format(2)),
        (capped("off", 2), "day", MORE_THAN_THE_LIMIT.format(2)),
        (capped(20, 2), "day", MORE_THAN_THE_LIMIT.format(2)),
        (capped(2, 100), "hour", MORE_THAN_THE_LIMIT.format(2)),
        (capped(2, bulk_max=1), "hour", MORE_THAN_THE_LIMIT.format(1)),
        (capped(0), "hour", "That limit is 0, so no change fits it."),
    ],
    ids=["hourly", "daily", "daily the smaller", "hourly the smaller", "bulk smaller", "zero"],
)
async def test_a_call_larger_than_a_limit_is_refused_before_anything_is_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    writes: dict[str, Any],
    limit: str,
    ending: str,
) -> None:
    app = FakeSeerr(*THREE)
    rig = build(tmp_path, monkeypatch, app, writes=writes)
    text, result, person = await approve(rig, *THREE)
    assert result.is_error, text
    assert (
        f"Refused by a limit: changes per {limit} for this class. Nothing was sent. {ending}"
        in text
    )
    # No wait is named: none would help.
    assert "ends in" not in text
    assert (app.log, person.asked) == ([], [])


@pytest.mark.parametrize(
    ("cap", "ending"),
    [(2, MORE_THAN_THE_LIMIT.format(2)), (3, "It ends in about 60 minutes.")],
    ids=["larger than the limit", "fits the limit, not what is left"],
)
async def test_a_wait_is_named_only_where_it_helps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cap: int, ending: str
) -> None:
    first = movie(15)
    app = FakeSeerr(*THREE, first)
    app.movies[MOVIE_TMDB + 3] = {"id": MOVIE_TMDB + 3, "title": "Another Made-Up"}
    rig = build(tmp_path, monkeypatch, app, writes=capped(cap))
    async with served(rig) as (client, person, _):
        await client.call_tool(NAME, wanted(first))
        result = await client.call_tool(NAME, wanted(*THREE))
    assert result.is_error
    assert ending in said(result)
    assert ("ends in" in said(result)) is ("ends in" in ending)
    assert (person.asked, app.posts) == ([], [15])


async def test_at_the_default_limits_one_call_holds_what_the_description_says(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hourly = LimitSettings().caps[ActionClass.INDEXER].per_hour
    assert hourly == 20
    assert "no more than the hourly limit of indexer changes (20 by default)" in (
        APPROVE_REQUEST.description
    )
    requests = [movie(100 + number) for number in range(21)]
    app = FakeSeerr(*requests)
    rig = build(tmp_path, monkeypatch, app)
    async with served(rig) as (client, person, _):
        result = await client.call_tool(NAME, wanted(*requests))
        assert MORE_THAN_THE_LIMIT.format(20) in said(result)
        assert (app.log, person.asked) == ([], [])
        await client.call_tool(NAME, wanted(*requests[:20]))
    assert len(person.asked) == 1
    assert len(app.posts) == 20


# --- what is said once ----------------------------------------------------------------------------


def built(meaning: str) -> str:
    plan = Plan(
        target=Target("request:12", MOVIE_TITLE),
        changes=(Change("approved", False, True),),
        facts={},
    )
    action = dataclasses.replace(
        APPROVE_REQUEST,
        meaning=lambda _: meaning,
        phrase=lambda _: "Approve",
        plan_reasons=frozenset(),
    )
    return build_prompt(instance=None, action=action, plan=plan, mask=lambda text: text)


def test_an_effect_the_meaning_states_is_not_said_again() -> None:
    said_so = built("Seerr asks TMDB and sends it on, which can search your indexers.")
    assert "It also means" not in said_so
    assert "It also means" not in built("Seerr asks TMDB and sends it on, and asks for no search.")


def test_an_effect_the_meaning_does_not_state_is_said() -> None:
    assert (
        "It also means: the app can search your indexers; an outside metadata provider is asked."
        in built("Seerr takes it.")
    )


@pytest.mark.parametrize(
    "requests",
    [(movie(12),), (show(12),), (show(12), movie(13))],
    ids=["a movie", "a show", "both"],
)
async def test_the_question_does_not_say_that_a_person_has_to_confirm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, requests: tuple[dict[str, Any], ...]
) -> None:
    app = FakeSeerr(*requests)
    rig = build(tmp_path, monkeypatch, app, owner=None)
    _, _, person = await approve(rig, *requests, person=no())
    (question,) = person.asked
    assert "has to confirm" not in question
    assert "It also means" not in question


async def test_a_refusal_still_says_why_a_person_is_needed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests = (show(12), movie(13))
    app = FakeSeerr(*requests)
    rig = build(tmp_path, monkeypatch, app)
    async with served(rig, can_ask=False) as (client, _, _):
        result = await client.call_tool(NAME, wanted(*requests))
    assert result.is_error
    assert "The change takes more than one item, so a person has to confirm" in said(result)
    assert app.posts == []


# --- a crash between two sends --------------------------------------------------------------------


class Crashes(FakeSeerr):
    """Runs ``crash`` once, as the first request it names arrives."""

    at: tuple[str, str] = ("", "")
    crash: Callable[[], None]

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if (request.method, request.url.path) == self.at and self.posts[:1] == [12]:
            self.at = ("", "")
            self.crash()
        if (request.method, request.url.path) == self.at and request.method == "POST":
            self.at = ("", "")
            self.log.append((request.method, request.url.path))
            self.crash()
            self.log.pop()
        return await super().__call__(request)


@pytest.mark.parametrize(
    ("at", "ends_of", "again"),
    [
        # 12 has ended and nothing of 13 is written.
        (None, ["applied"], [13, 14]),
        # The row of 13 is written before it is read for the last time, so the journal cannot
        # tell that it was never sent: it is unknown, and waits like any unknown change.
        (("GET", "/api/v1/request/13"), ["applied", "unknown"], [14]),
        (("POST", "/api/v1/request/12/approve"), ["unknown"], [13, 14]),
    ],
    ids=["between two sends", "before the second post", "inside the first post"],
)
async def test_after_a_crash_nothing_is_sent_again_and_the_rest_can_be_asked_for(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    at: tuple[str, str] | None,
    ends_of: list[str],
    again: list[int],
) -> None:
    running, crashed = tmp_path / "running", tmp_path / "crashed"
    app = Crashes(*THREE)
    rig = build(running, monkeypatch, app)

    # The data folder as it is on disk at that moment is all that a crash leaves.
    def crash() -> None:
        shutil.copytree(running, crashed)

    if at is not None:
        app.at, app.crash = at, crash
    else:
        assert rig.service.harness is not None
        confirms = rig.service.harness.confirms
        send_one, begun = confirms._send_one, []

        async def between(*args: Any, **more: Any) -> Any:
            begun.append(1)
            if len(begun) == 2:
                crash()
            return await send_one(*args, **more)

        monkeypatch.setattr(confirms, "_send_one", between)
    await approve(rig, *THREE)
    assert crashed.is_dir()

    after = FakeSeerr(*THREE)
    after.requests[12]["status"] = 2
    monkeypatch.setattr(arr_rig, "make_token", lambda _, who: rig.values[who])
    with contextlib.closing(sqlite3.connect(crashed / "mcparr.db")) as db, db:
        db.execute("DELETE FROM writes_lease")  # as when the dead server's lease has run out
    monkeypatch.setattr(journal, "RECOVER_AFTER_SECONDS", 0.0)
    restarted = build(crashed, monkeypatch, after)
    Journal(restarted.db).recover()
    assert after.log == []
    rows = [row for row in restarted.rows() if row["event"] in ("sending", "settled")]
    assert [row["outcome"] for row in rows if row["event"] == "settled"] == ends_of
    assert len([row for row in rows if row["event"] == "sending"]) == len(ends_of)
    async with served(restarted) as (client, person, _):
        result = await client.call_tool(NAME, wanted(*THREE))
        assert result.is_error, said(result)
        assert (after.posts, person.asked) == ([], [])
        if 13 not in again:
            result = await client.call_tool(NAME, wanted(movie(13)))
            assert "Refused by a limit: a pause for this target." in said(result)
        result = await client.call_tool(NAME, wanted(*(movie(number) for number in again)))
    assert not result.is_error, said(result)
    assert (len(person.asked), after.posts) == (int(len(again) > 1), again)  # one movie: none


# --- a call of several that was refused, and the movie then sent alone ----------------------------

PAUSE = "Refused by a limit: a pause for this target."
NOT_ONE_BY_ONE = "Do not send them one at a time."


def other_tmdb(app: FakeSeerr, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    return {**movie(13), "media": {**movie(13)["media"], "tmdbId": MOVIE_TMDB + 40}}


def gone(app: FakeSeerr, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    del app.requests[13]
    return movie(13)


def names_hidden(app: FakeSeerr, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setattr(
        seerr_approve, "_words_hidden", lambda one, _: one.facts["request_id"] == 13
    )
    return movie(13)


def changed_to(**changed: Any) -> Callable[[FakeSeerr, pytest.MonkeyPatch], dict[str, Any]]:
    def change(app: FakeSeerr, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
        app.requests[13].update(changed)
        return movie(13)

    return change


@pytest.mark.parametrize(
    "broken",
    [
        changed_to(status=2),
        gone,
        other_tmdb,
        changed_to(seasons=[{"seasonNumber": 1}]),
        changed_to(is4k=True),
        names_hidden,
    ],
    ids=["not_pending", "not_found", "target_mismatch", "uncertain_type", "no_server", "hidden"],
)
async def test_a_refusal_about_one_request_leaves_the_others_as_free_as_before(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    broken: Callable[[FakeSeerr, pytest.MonkeyPatch], dict[str, Any]],
) -> None:
    app = FakeSeerr(movie(12), movie(13))
    rig = build(tmp_path, monkeypatch, app)
    bad = broken(app, monkeypatch)
    async with served(rig) as (client, person, _):
        result = await client.call_tool(NAME, wanted(movie(12), bad))
        assert result.is_error, said(result)
        assert NOT_ONE_BY_ONE not in said(result)
        result = await client.call_tool(NAME, wanted(movie(12)))
    assert not result.is_error, said(result)
    assert (person.asked, app.posts) == ([], [12])


@pytest.mark.parametrize(
    "why", ["a no", "a client that cannot ask", "the app", "its servers", "a limit"]
)
async def test_any_other_refusal_keeps_the_movie_from_going_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    requests = (show(13), movie(12), movie(14))
    app = FakeSeerr(*requests)
    limit = capped(2) if why == "a limit" else None
    rig = build(tmp_path, monkeypatch, app, writes=limit)
    if why == "the app":
        app.faults[("GET", "/api/v1/request/13", 1)] = answer(500)
    if why == "its servers":
        app.faults[("GET", "/api/v1/settings/radarr", 1)] = answer(200, [{"id": "x"}])
    async with served(rig, no(), can_ask=why != "a client that cannot ask") as (client, _, _):
        result = await client.call_tool(NAME, wanted(*requests))
        assert result.is_error
        assert NOT_ONE_BY_ONE in said(result)
        result = await client.call_tool(NAME, wanted(movie(12)))
    assert result.is_error
    assert PAUSE in said(result)
    assert app.posts == []


async def test_a_show_that_is_not_pending_leaves_the_movie_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = FakeSeerr(show(13, status=2), movie(12))
    rig = build(tmp_path, monkeypatch, app)
    async with served(rig) as (client, person, _):
        assert (await client.call_tool(NAME, wanted(show(13), movie(12)))).is_error
        result = await client.call_tool(NAME, wanted(movie(12)))
    assert not result.is_error, said(result)
    assert (person.asked, app.posts) == ([], [12])


# --- several sends, an open question and what is held ---------------------------------------------


async def test_while_the_question_is_open_none_of_them_goes_alone_and_each_is_sent_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = FakeSeerr(*THREE)
    rig = build(tmp_path, monkeypatch, app)
    alone: list[str] = []
    async with served(rig) as (_, _, s):

        async def meanwhile() -> None:
            async with s.client() as second:
                alone.append(said(await second.call_tool(NAME, wanted(movie(13)))))

        person = Person(meanwhile=meanwhile)
        async with s.client(person) as client:
            result = await client.call_tool(NAME, wanted(*THREE))
        # Once it is answered, no question is left that stands in the way of another request.
        assert rig.service.harness is not None
        assert rig.service.harness.limits._questions == {}
    assert not result.is_error, said(result)
    assert PAUSE in alone[0]
    assert (len(person.asked), app.posts) == (1, [12, 13, 14])


async def test_after_a_stop_what_was_not_sent_waits_and_can_still_be_asked_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    four = (*THREE, movie(15))
    app = FakeSeerr(*four)
    app.movies[MOVIE_TMDB + 3] = {"id": MOVIE_TMDB + 3, "title": "Another Made-Up"}
    app.faults[("POST", "/api/v1/request/13/approve", 1)] = cut()
    rig = build(tmp_path, monkeypatch, app)
    async with served(rig) as (client, person, _):
        result = await client.call_tool(NAME, wanted(*four))
        assert result.is_error
        assert NOT_ONE_BY_ONE in said(result)
        result = await client.call_tool(NAME, wanted(movie(14)))
        assert PAUSE in said(result)
        assert (len(person.asked), app.posts) == (1, [12, 13])
        # Together they are asked about, which a hold does not stop.
        result = await client.call_tool(NAME, wanted(movie(14), movie(15)))
        assert not result.is_error, said(result)
        assert (len(person.asked), app.posts) == (2, [12, 13, 14, 15])


async def test_a_hold_ends(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = FakeSeerr(*THREE)
    app.faults[("GET", "/api/v1/request/13", 1)] = answer(500)
    rig = build(tmp_path, monkeypatch, app)
    async with served(rig) as (client, person, s):
        assert (await client.call_tool(NAME, wanted(*THREE))).is_error
        assert PAUSE in said(await client.call_tool(NAME, wanted(movie(14))))
        later = s.harness.limits._monotonic() + 3600
        monkeypatch.setattr(s.harness.limits, "_monotonic", lambda: later)
        result = await client.call_tool(NAME, wanted(movie(14)))
    assert not result.is_error, said(result)
    assert (person.asked, app.posts) == ([], [14])


async def test_a_yes_after_the_question_timed_out_approves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = FakeSeerr(*THREE)
    rig = build(tmp_path, monkeypatch, app, writes={"elicit_seconds": 10})
    async with served(rig) as (_, _, s):
        person = Person(seconds=11.0)
        async with s.client(person) as client:
            result = await client.call_tool(NAME, wanted(*THREE))
        assert s.harness.limits._questions == {}
    assert result.is_error, said(result)
    assert app.posts == []


async def test_a_question_that_a_change_of_level_voided_leaves_nothing_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = FakeSeerr(*THREE)
    rig = build(tmp_path, monkeypatch, app)

    async def lowered() -> None:
        set_token_tier(rig.data_dir, "local", Tier.LOCAL)

    async with served(rig) as (_, _, s):
        async with s.client(Person(meanwhile=lowered)) as client:
            result = await client.call_tool(NAME, wanted(*THREE))
        assert result.is_error, said(result)
        assert (app.posts, s.harness.limits._questions) == ([], {})
        set_token_tier(rig.data_dir, "local", Tier.INDEXER)
        person = Person()
        async with s.client(person) as client:
            result = await client.call_tool(NAME, wanted(*THREE))
    assert not result.is_error, said(result)
    assert (len(person.asked), app.posts) == (1, [12, 13, 14])

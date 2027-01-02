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
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import anyio
import httpx
import pytest
import yaml
from pydantic import ValidationError

from mcparr import reasons
from mcparr.kinds import KINDS
from mcparr.kinds.seerr import SEERR
from mcparr.service import allowed_for, build_action_registry
from mcparr.tokens import set_token_tier
from mcparr.tools.registry import RegistryError
from mcparr.writes import journal, limits, shipped
from mcparr.writes.actions import seerr_approve
from mcparr.writes.actions.seerr_approve import APPROVE_REQUEST, ApproveRequestInput
from mcparr.writes.classes import ActionClass, Audience, Confirmer, Effect, Tier
from mcparr.writes.elicit import build_prompt
from mcparr.writes.journal import Journal
from mcparr.writes.limits import LimitSettings
from mcparr.writes.preview import LIMITS_MESSAGE
from mcparr.writes.spec import ActionSpecError, Change, Plan, Target
from mcparr.writes.token import Turn
from mcparr.writes.wclient import WriteClient
from writes import arr_rig
from writes.arr_rig import ArrRig, switches
from writes.person_rig import Clock, Hanging, Person, said, serving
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
                self._approve(one)
                return httpx.Response(200, json=one)
        return httpx.Response(404, json={"message": "not found"})

    def _approve(self, one: dict[str, Any]) -> None:
        """What the apps do at an approval: the request and its seasons take the status, and the
        media of every request for the title moves to processing, unless it is partly or wholly
        available (``MediaRequestSubscriber.updateParentStatus``; 4K has its own status)."""
        one["status"] = self.after
        one["updatedAt"] = "2030-02-03T05:00:00.000Z"
        for season in one["seasons"]:
            season["status"] = 2
        key = "status4k" if one["is4k"] else "status"
        for other in self.requests.values():
            same = (other["type"], other["media"]["tmdbId"]) == (
                one["type"],
                one["media"]["tmdbId"],
            )
            if same and other["media"][key] not in (3, 4, 5):
                other["media"][key] = 3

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
        "Up to 4 episodes to search, by the Sonarr MCParr reads: 2 in the seasons asked for, "
        "2 in other seasons."
    ) in person.asked[0]
    assert {method for method, _, _ in library.log} == {"GET"}


@pytest.mark.parametrize(
    ("episodes", "said"),
    [
        ([episode(2, 1)], "Up to 1 episode to search, by the Sonarr MCParr reads."),
        (
            [episode(2, 1, hasFile=True)],
            "The Sonarr MCParr reads has no aired episode without a file now.",
        ),
        (
            [episode(1, 1, hasFile=True)],
            "Up to 8 episodes to search, by the Sonarr MCParr reads. That Sonarr does not list "
            "season 2 yet: counted as Seerr lists it. A season pack can hold more.",
        ),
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


NO_DEFAULT = "Seerr has no default non-4K Radarr server for this request, so approving it"
CANNOT_TELL = "that Seerr does not have as a non-4K one, so MCParr cannot tell"


@pytest.mark.parametrize(
    ("servers", "changed", "refusal"),
    [
        ([], {}, NO_DEFAULT),
        ([server(isDefault=False)], {}, NO_DEFAULT),
        ([server(is4k=True)], {}, NO_DEFAULT),
        ([server()], {"is4k": True}, "no default 4K Radarr server"),
        ([server(is4k=True)], {"is4k": True}, None),
        ([server()], {"serverId": 3}, CANNOT_TELL),
        ([server(3, isDefault=False)], {"serverId": 3}, None),
        ([server(3, is4k=True), server()], {"serverId": 3}, CANNOT_TELL),
        ([server()], {"serverId": -1}, None),
    ],
)
async def test_only_a_request_seerr_has_a_server_for_is_approved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    servers: list[dict[str, Any]],
    changed: dict[str, Any],
    refusal: str | None,
) -> None:
    one = movie(12, **changed)
    app = FakeSeerr(one)
    app.radarr = servers
    rig = build(tmp_path, monkeypatch, app)
    text, _, _ = await approve(rig, one)
    assert app.posts == ([12] if refusal is None else []), text
    if refusal is not None:
        assert refusal in text
    # With a server id of another kind, one of the apps still sends it somewhere.
    assert ("would send nothing" in text) is (refusal is not None and refusal != CANNOT_TELL)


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
    one_server = (seerr_approve._Server(0, False, True, False, False),)
    assert await seerr_approve._sonarr_counts(Both(), [read], one_server) == {}  # type: ignore[arg-type]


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
            # The send goes on, and the cut is seen once it ends. No wait for all tasks to rest:
            # those of a served rig that wake on a timer can fall into step and never do.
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


# --- what approving moves is not a change ---------------------------------------------------------


async def test_a_movies_normal_and_4k_request_are_both_approved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    both = [movie(12), movie(13, MOVIE_TMDB, is4k=True)]
    app = FakeSeerr(*both)
    app.radarr = [server(), server(1, is4k=True)]
    rig = build(tmp_path, monkeypatch, app)
    text, result, person = await approve(rig, *both)
    assert not result.is_error, text
    assert (len(person.asked), app.posts) == (1, [12, 13])


@pytest.mark.parametrize(
    ("before", "after", "more", "sent"),
    [
        (1, 3, {}, True),
        (2, 3, {}, True),
        (7, 3, {}, True),
        (6, 3, {}, True),
        (5, 3, {}, False),
        (3, 2, {}, False),
        (2, 1, {}, False),
        (2, 4, {}, False),
        (2, 5, {}, False),
        (2, 7, {}, False),
        (4, 3, {}, False),
        (2, 3, {"updatedAt": "2031-01-01T00:00:00.000Z"}, False),
        (2, 3, {"seasons": [{"seasonNumber": 1}, {"seasonNumber": 2}]}, False),
    ],
)
async def test_only_the_move_to_processing_is_passed_over(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    before: int,
    after: int,
    more: dict[str, Any],
    sent: bool,
) -> None:
    one = show(12)
    one["media"]["status"] = before
    app = FakeSeerr(one)
    # The read right before the send, after the preview and the plan made again.
    app.faults[("GET", "/api/v1/request/12", 3)] = lambda _: changed_now(app, 12, after, more)
    rig = build(tmp_path, monkeypatch, app)
    text, _, _ = await approve(rig, one)
    assert app.posts == ([12] if sent else []), text


async def changed_now(
    app: FakeSeerr, number: int, media_status: int, more: dict[str, Any]
) -> httpx.Response:
    app.requests[number]["media"]["status"] = media_status
    app.requests[number].update(more)
    return httpx.Response(200, json=app.requests[number])


# --- a count that would be too low ----------------------------------------------------------------

ONLY_ONE = [episode(1, 1)]
NOT_LISTED_YET = "That Sonarr does not list season 2 yet: counted as Seerr lists it."
NOT_KNOWN = "Episode count not known: the Sonarr MCParr reads does not list season {} yet."


@pytest.mark.parametrize(
    ("seasons", "listed", "said_of_it"),
    [
        (
            (1, 2),
            [10, 8],
            f"Up to 9 episodes to search, by the Sonarr MCParr reads. {NOT_LISTED_YET}",
        ),
        ((1, 3), [10, 8], NOT_KNOWN.format(3)),
        ((1, 2), [10, 0], NOT_KNOWN.format(2)),
    ],
    ids=["Seerr's count", "Seerr has none", "Seerr lists no episode"],
)
async def test_a_season_sonarr_does_not_list_is_never_counted_as_none(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    seasons: tuple[int, ...],
    listed: list[int],
    said_of_it: str,
) -> None:
    one = show(12, seasons)
    app = FakeSeerr(one)
    for number, count in enumerate(listed):
        app.shows[SHOW_TMDB]["seasons"][number]["episodeCount"] = count
    rig = build(tmp_path, monkeypatch, app, owner=None, library=FakeLibrary(ONLY_ONE))
    _, _, person = await approve(rig, one, person=no())
    assert said_of_it in person.asked[0]


async def test_a_season_seerr_lists_with_no_episode_is_not_known(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    one = show(12)
    app = FakeSeerr(one)
    app.shows[SHOW_TMDB]["seasons"][1]["episodeCount"] = 0
    rig = build(tmp_path, monkeypatch, app, owner=None)
    _, _, person = await approve(rig, one, person=no())
    assert "Episode count not known." in person.asked[0]
    assert "0 episodes" not in person.asked[0]


@pytest.mark.parametrize(
    ("seasons", "said_of_it", "note"),
    [
        (
            (2,),
            "up to 9 episodes to search (1 in other seasons)",
            "Listed episodes may not have aired.",
        ),
        ((3,), "episode count not known", "For a series Sonarr already has"),
    ],
    ids=["counted by Seerr", "not known"],
)
async def test_among_several_an_unlisted_season_is_never_counted_as_none(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    seasons: tuple[int, ...],
    said_of_it: str,
    note: str,
) -> None:
    both = [show(12, seasons), movie(13)]
    app = FakeSeerr(*both)
    rig = build(tmp_path, monkeypatch, app, owner=None, library=FakeLibrary(ONLY_ONE))
    _, _, person = await approve(rig, *both, person=no())
    (question,) = person.asked
    assert said_of_it in question
    assert note in question


async def test_with_two_sonarr_servers_in_seerr_the_count_is_seerrs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    one = show(12, serverId=1)
    app = FakeSeerr(one)
    app.sonarr = [server(), server(1, isDefault=False)]
    library = FakeLibrary([episode(2, 1)])
    rig = build(tmp_path, monkeypatch, app, owner=None, library=library)
    _, _, person = await approve(rig, one, person=no())
    assert "8 episodes in the seasons asked for, as Seerr lists them" in person.asked[0]
    assert library.log == []


async def test_a_4k_server_in_seerr_does_not_stop_the_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    one = show(12)
    app = FakeSeerr(one)
    app.sonarr = [server(), server(1, is4k=True)]
    rig = build(tmp_path, monkeypatch, app, owner=None, library=FakeLibrary([episode(2, 1)]))
    _, _, person = await approve(rig, one, person=no())
    assert "Up to 1 episode to search, by the Sonarr MCParr reads." in person.asked[0]


@pytest.mark.parametrize(
    ("listed", "said_of_it"),
    [
        (8, "8 episodes in the seasons asked for, as Seerr lists them."),
        (0, "Episode count not known."),
    ],
    ids=["counted", "not known"],
)
async def test_a_show_already_available_still_says_the_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, listed: int, said_of_it: str
) -> None:
    one = show(12)
    one["media"]["status"] = 5
    app = FakeSeerr(one)
    app.shows[SHOW_TMDB]["seasons"][1]["episodeCount"] = listed
    rig = build(tmp_path, monkeypatch, app, owner=None)
    _, _, person = await approve(rig, one, person=no())
    assert said_of_it in person.asked[0]
    assert "Seerr already lists it as available." in person.asked[0]


async def test_among_several_an_available_show_says_its_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    both = [show(12), movie(13)]
    both[0]["media"]["status"] = 5
    app = FakeSeerr(*both)
    rig = build(tmp_path, monkeypatch, app, owner=None)
    _, _, person = await approve(rig, *both, person=no())
    assert "already available, 8 episodes listed" in person.asked[0]


# --- one left out counts as nothing ---------------------------------------------------------------


async def all_edited(app: FakeSeerr) -> httpx.Response:
    for one in app.requests.values():
        one["updatedAt"] = "2031-01-01T00:00:00.000Z"
    return httpx.Response(200, json=app.requests[12])


async def test_those_left_out_start_no_pause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = FakeSeerr(*THREE)
    app.faults[("GET", "/api/v1/request/12", 3)] = lambda _: all_edited(app)
    rig = build(tmp_path, monkeypatch, app)
    async with served(rig) as (client, person, _):
        first = await client.call_tool(NAME, wanted(*THREE))
        assert "0 of 3 requests approved." in said(first)
        assert app.posts == []
        # Neither the three failures that pause the tool nor the wait for each request.
        again = await client.call_tool(NAME, wanted(*THREE))
    assert not again.is_error, said(again)
    assert (len(person.asked), app.posts) == (2, [12, 13, 14])
    # The journal holds it, so a restart reads it too.
    left = [row for row in rig.rows() if "nothing was tried" in str(row["detail"])]
    assert [row["event"] for row in left] == ["settled"] * 3


async def test_a_single_movie_left_out_starts_no_pause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    one = movie(12)
    app = FakeSeerr(one)
    # Under "No one": the preview, the plan made again, then the read right before the send.
    app.faults[("GET", "/api/v1/request/12", 3)] = lambda _: all_edited(app)
    rig = build(tmp_path, monkeypatch, app)
    async with served(rig) as (client, _, _):
        first = await client.call_tool(NAME, wanted(one))
        assert "It changed since you were asked." in said(first)
        assert "nothing was tried" not in said(first)
        again = await client.call_tool(NAME, wanted(one))
    assert not again.is_error, said(again)
    assert app.posts == [12]


@pytest.mark.parametrize(
    ("detail", "counts"),
    [
        ("not sent: It changed since you were asked.; nothing was tried", False),
        ("not sent: It changed.; nothing was tried; held_value_removed", False),
        ("not sent: It changed since you were asked.", True),
        ("the app refused the change; nothing was tried", True),
    ],
)
def test_only_a_request_left_out_before_its_send_is_no_failure(detail: str, counts: bool) -> None:
    row = cast(Any, SimpleNamespace(event="settled", outcome="failed", detail=detail))
    assert limits._is_failure(row) is counts


async def test_a_read_that_fails_right_before_a_send_stops_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = FakeSeerr(*THREE)
    app.faults[("GET", "/api/v1/request/13", 3)] = answer(500)
    rig = build(tmp_path, monkeypatch, app)
    text, result, _ = await approve(rig, *THREE)
    assert result.is_error, text
    assert app.posts == [12], app.log
    assert ("GET", "/api/v1/request/14") not in app.log[app.log.index(("POST", FIRST_POST)) :]
    # It is a failure, unlike one that changed.
    assert not [row for row in rig.rows() if "nothing was tried" in str(row["detail"])]


FIRST_POST = "/api/v1/request/12/approve"


async def test_a_call_for_one_of_them_waits_for_the_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = FakeSeerr(*THREE)
    sending, go = anyio.Event(), anyio.Event()

    async def held(request: httpx.Request) -> httpx.Response:
        sending.set()
        await go.wait()
        app._approve(app.requests[12])
        return httpx.Response(200, json=app.requests[12])

    app.faults[("POST", FIRST_POST, 1)] = held
    # A person is asked for the one too: no hold stands before its send.
    rig = build(tmp_path, monkeypatch, app, owner=None)
    answers: dict[str, str] = {}
    async with served(rig) as (client, _, _):

        async def ask(key: str, *requests: dict[str, Any]) -> None:
            answers[key] = said(await client.call_tool(NAME, wanted(*requests)))

        async with anyio.create_task_group() as group:
            group.start_soon(ask, "set", *THREE)
            await sending.wait()
            group.start_soon(ask, "one", movie(13))
            with anyio.move_on_after(1):
                while app.posts == [12]:
                    await anyio.sleep(0.01)
            early = list(app.posts)
            go.set()
    assert early == [12], "the one went out while the set held it"
    assert app.posts == [12, 13, 14]
    assert "3 of 3 requests approved." in answers["set"], answers["set"]


async def test_after_a_list_the_words_about_one_at_a_time_have_their_own_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = FakeSeerr(*THREE)
    rig = build(tmp_path, monkeypatch, app)
    async with served(rig, can_ask=False) as (client, _, _):
        preview = await client.call_tool(NAME, {**wanted(*THREE), "dry_run": True})
    assert said(preview).endswith(f"\n{NOT_ONE_BY_ONE}"), said(preview)


async def test_after_a_stopped_set_the_words_about_one_at_a_time_have_their_own_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = FakeSeerr(*THREE)
    app.faults[("POST", "/api/v1/request/13/approve", 1)] = answer(403)
    rig = build(tmp_path, monkeypatch, app)
    text, result, _ = await approve(rig, *THREE)
    assert result.is_error
    assert text.endswith(f"\n{NOT_ONE_BY_ONE}"), text


# --- what the server settings hold is masked ------------------------------------------------------


@pytest.mark.parametrize(
    ("held_in", "value", "secret"),
    [
        ("hostname", "radarr.media.example.net", "radarr.media.example.net"),
        ("externalUrl", "http://films.example.org:7878/radarr", "films.example.org"),
        ("externalUrl", "http://keeper:a-long-password-000@192.0.2.55", "a-long-password-000"),
        # A form no shape pass takes for an address, so only the declared value hides it.
        ("email", "holder@mediabox", "holder@mediabox"),
    ],
    ids=["host", "address", "password", "email"],
)
async def test_each_value_the_answers_hold_is_masked_by_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held_in: str, value: str, secret: str
) -> None:
    one = show(12)
    if held_in == "email":
        one["requestedBy"] = {**ACCOUNT, "email": value}
    app = FakeSeerr(one)
    if held_in != "email":
        app.sonarr = [{**server(), held_in: value}]
    app.shows[SHOW_TMDB]["name"] = f"Bait {secret} bait"
    rig = build(tmp_path, monkeypatch, app, owner=None)
    text, result, person = await approve(rig, one)
    assert "Bait" in person.asked[0]
    assert secret not in all_text(text, result, person, rig)


def test_a_get_is_the_only_way_another_app_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    posts = [
        (name, rule)
        for name, kind in KINDS.items()
        if name != "seerr" and kind.request_list is not None
        for rule in sorted(kind.rule_names)
        if kind.request_list.rule(rule).method != "GET"
    ]
    name, rule = posts[0]
    changed = replace(APPROVE_REQUEST, other_reads={name: (rule,)})
    monkeypatch.setattr(shipped, "ACTIONS", (changed,))
    with pytest.raises(RegistryError, match="by more than GET"):
        build_action_registry(KINDS, (), writes_enabled=True)


@pytest.mark.parametrize(
    "broken", [{"items_capped": False}, {"confirmer": Confirmer.MODEL}], ids=["cap", "person"]
)
def test_sending_each_needs_a_person_and_the_cap(broken: dict[str, Any]) -> None:
    with pytest.raises(ActionSpecError, match="sends_each needs a person"):
        replace(APPROVE_REQUEST, **broken)


# --- one request of a show at a time -------------------------------------------------------------

TOO_SOON = "MCParr sent an approval for this show just now."


def _refusal_of_both(*numbers: int) -> str:
    first = ", ".join(str(number) for number in numbers[:-1])
    return (
        f"Requests {first} and {numbers[-1]} are for the same show. Approved together, Seerr and "
        "Sonarr can lose a season. Approve one now, and the next a few minutes later."
    )


def _later(rig: ArrRig, monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    """Both of the limits' clocks, ``seconds`` on from the real ones."""
    assert rig.service.harness is not None
    limits_of = rig.service.harness.limits
    monkeypatch.setattr(limits_of, "_wall", lambda: time.time() + seconds)
    monkeypatch.setattr(limits_of, "_monotonic", lambda: time.monotonic() + seconds)


def _mark(rig: ArrRig, show_number: int = SHOW_TMDB, is4k: bool = False) -> None:
    """As another call's send of the show leaves it."""
    reference = limits.target_reference("", f"show:{show_number}:{is4k}")
    with rig.db.transaction() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO writes_apart VALUES (?, 'other', ?)", (reference, time.time())
        )


def _marks(rig: ArrRig) -> int:
    with rig.db.reading() as conn:
        return int(conn.execute("SELECT count(*) FROM writes_apart").fetchone()[0])


def _other_show(request_id: int) -> dict[str, Any]:
    one = show(request_id, (1,))
    one["media"]["tmdbId"] = SHOW_TMDB + 1
    return one


@pytest.mark.parametrize("several", [2, 5])
async def test_two_requests_of_one_show_are_refused_before_anyone_is_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, several: int
) -> None:
    asked = [show(12 + number, (number + 1,)) for number in range(several)]
    app = FakeSeerr(*asked, movie(11))
    rig = build(tmp_path, monkeypatch, app)
    text, result, person = await approve(rig, *asked, movie(11))
    assert result.is_error, text
    assert _refusal_of_both(*(one["id"] for one in asked)) in text
    assert "Nothing was sent." in text
    assert (person.asked, app.posts, sent_rows(rig), _marks(rig)) == ([], [], [], 0)
    # Nothing was looked up either.
    assert not [path for _, path in app.log if path.startswith("/api/v1/tv/")]


async def test_the_movie_of_a_refused_call_then_goes_without_a_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = (show(12, (1,)), show(13, (2,)), movie(11))
    app = FakeSeerr(*asked)
    rig = build(tmp_path, monkeypatch, app)
    async with served(rig) as (client, person, _):
        await client.call_tool(NAME, wanted(*asked))
        result = await client.call_tool(NAME, wanted(movie(11)))
    assert not result.is_error, said(result)
    assert (person.asked, app.posts) == ([], [11])


async def test_a_call_refused_for_the_wait_keeps_no_movie_from_going_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = FakeSeerr(show(12, (1,)), show(13, (2,)), movie(11))
    rig = build(tmp_path, monkeypatch, app)
    async with served(rig) as (client, person, _):
        await client.call_tool(NAME, wanted(show(12)))
        refused = await client.call_tool(NAME, wanted(show(13), movie(11)))
        result = await client.call_tool(NAME, wanted(movie(11)))
    assert f"Request 13: {TOO_SOON}" in said(refused)
    assert not result.is_error, said(result)
    assert (len(person.asked), app.posts) == (1, [12, 11])


@pytest.mark.parametrize(
    ("seconds", "minutes"), [(0, "5 minutes"), (239, "2 minutes"), (299, "1 minute"), (301, None)]
)
async def test_the_next_season_waits_five_minutes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seconds: int, minutes: str | None
) -> None:
    app = FakeSeerr(show(12, (1,)), show(13, (2,)))
    rig = build(tmp_path, monkeypatch, app)
    async with served(rig) as (client, person, _):
        await client.call_tool(NAME, wanted(show(12)))
        _later(rig, monkeypatch, seconds)
        result = await client.call_tool(NAME, wanted(show(13)))
    text = said(result)
    if minutes is None:
        assert not result.is_error, text
        assert app.posts == [12, 13]
        return
    assert result.is_error, text
    assert f"{TOO_SOON} Ask again in about {minutes}. Nothing was sent." in text
    # Refused before the question.
    assert (len(person.asked), app.posts) == (1, [12])


async def test_a_clock_set_forward_does_not_end_the_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = FakeSeerr(show(12, (1,)), show(13, (2,)))
    rig = build(tmp_path, monkeypatch, app)
    async with served(rig) as (client, _, _):
        await client.call_tool(NAME, wanted(show(12)))
        assert rig.service.harness is not None
        monkeypatch.setattr(rig.service.harness.limits, "_wall", lambda: time.time() + 400)
        result = await client.call_tool(NAME, wanted(show(13)))
    assert TOO_SOON in said(result)
    assert app.posts == [12]


async def test_the_wait_holds_after_a_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = FakeSeerr(show(12, (1,)), show(13, (2,)))
    rig = build(tmp_path, monkeypatch, app)
    await approve(rig, show(12))
    assert rig.service.harness is not None
    rig.service.harness.lease.release()
    monkeypatch.setattr(arr_rig, "make_token", lambda _, who: rig.values[who])
    later = build(tmp_path, monkeypatch, app)
    text, _, person = await approve(later, show(13))
    assert TOO_SOON in text, text
    assert (person.asked, app.posts) == ([], [12])


async def test_the_wait_is_not_recorded_as_a_failure_and_pauses_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = FakeSeerr(show(12, (1,)), show(13, (2,)))
    rig = build(tmp_path, monkeypatch, app)
    async with served(rig) as (client, _, _):
        await client.call_tool(NAME, wanted(show(12)))
        for _ in range(6):
            assert TOO_SOON in said(await client.call_tool(NAME, wanted(show(13))))
        _later(rig, monkeypatch, 301)
        result = await client.call_tool(NAME, wanted(show(13)))
    assert not result.is_error, said(result)
    assert app.posts == [12, 13]


@pytest.mark.parametrize("other", ["4k", "show", "movie", "available"])
async def test_the_wait_is_for_one_show_and_size_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, other: str
) -> None:
    second = {
        "4k": show(13, (1,), is4k=True),
        "show": _other_show(13),
        # TMDB numbers movies and shows apart.
        "movie": movie(13, SHOW_TMDB),
        "available": show(13, (2,)),
    }[other]
    if other == "available":
        second["media"]["status"] = 5
    app = FakeSeerr(show(12, (1,)), second)
    app.sonarr = [server(), server(1, is4k=True)]
    app.movies[SHOW_TMDB] = {"id": SHOW_TMDB, "title": "Same Number"}
    app.shows[SHOW_TMDB + 1] = {**app.shows[SHOW_TMDB], "id": SHOW_TMDB + 1}
    rig = build(tmp_path, monkeypatch, app)
    async with served(rig) as (client, _, _):
        await client.call_tool(NAME, wanted(show(12)))
        result = await client.call_tool(NAME, wanted(second))
    assert not result.is_error, said(result)
    assert app.posts == [12, 13]


@pytest.mark.parametrize("other", ["4k", "show", "available"])
async def test_two_requests_that_are_not_of_one_show_and_size_go_in_one_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, other: str
) -> None:
    first, second = show(12, (1,)), show(13, (2,))
    if other == "4k":
        second = show(13, (1,), is4k=True)
    elif other == "show":
        second = _other_show(13)
    else:
        first["media"]["status"] = second["media"]["status"] = 5
    app = FakeSeerr(first, second)
    app.sonarr = [server(), server(1, is4k=True)]
    app.shows[SHOW_TMDB + 1] = {**app.shows[SHOW_TMDB], "id": SHOW_TMDB + 1}
    rig = build(tmp_path, monkeypatch, app)
    text, result, _ = await approve(rig, first, second)
    assert not result.is_error, text
    assert app.posts == [12, 13]


@pytest.mark.parametrize("end", ["unclear", "refused", "not sent"])
async def test_what_was_sent_is_waited_for_and_what_was_not_is_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, end: str
) -> None:
    app = FakeSeerr(show(12, (1,)), show(13, (2,)))
    path = "/api/v1/request/12/approve"

    async def refused(_: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={})

    app.faults[("POST", path, 1)] = {
        "unclear": cut(),
        "refused": refused,
        "not sent": cut(httpx.ConnectError),
    }[end]
    rig = build(tmp_path, monkeypatch, app)
    async with served(rig) as (client, _, _):
        assert (await client.call_tool(NAME, wanted(show(12)))).is_error
        result = await client.call_tool(NAME, wanted(show(13)))
    if end == "not sent":
        assert not result.is_error, said(result)
    else:
        assert TOO_SOON in said(result)
        assert 13 not in app.posts


@pytest.mark.parametrize("order", ["at once", "one after the other", "one within the other"])
async def test_of_two_calls_answered_together_one_goes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, order: str
) -> None:
    app = FakeSeerr(show(12, (1,)), show(13, (2,)))
    rig = build(tmp_path, monkeypatch, app)
    # Two callers: a token has one question open at a time.
    set_token_tier(rig.data_dir, "second", Tier.INDEXER)
    # One clock for both, as the server has one: else an answer can look faster than a person.
    clock = Clock()
    people = {12: Hanging(clock=clock), 13: Hanging(clock=clock)}
    ended = {12: anyio.Event(), 13: anyio.Event()}
    results: dict[int, Any] = {}

    def held(number: int) -> Any:
        async def post(_: httpx.Request) -> httpx.Response:
            # Seerr moves the show's state only once the other call is over, so that what the other
            # one meets is the time written down and never a show that has changed.
            with anyio.move_on_after(10):
                await ended[25 - number].wait()
            app._approve(app.requests[number])
            return httpx.Response(200, json=app.requests[number])

        return post

    looking = anyio.Event()

    async def read_late(_: httpx.Request) -> httpx.Response:
        # After the yes, past the look at the wait: the other one is approved meanwhile.
        looking.set()
        with anyio.move_on_after(10):
            await ended[12].wait()
        return httpx.Response(200, json=app.requests[13])

    if order == "at once":
        for number in people:
            app.faults[("POST", f"/api/v1/request/{number}/approve", 1)] = held(number)
    if order == "one within the other":
        app.faults[("GET", "/api/v1/request/13", 2)] = read_late
    async with serving(rig) as server_:  # type: ignore[arg-type]

        async def ask(number: int, who: str) -> None:
            async with server_.client(people[number], who=who) as client:
                results[number] = await client.call_tool(NAME, wanted(show(number)))
            ended[number].set()

        async with anyio.create_task_group() as group:
            group.start_soon(ask, 12, "local")
            group.start_soon(ask, 13, "second")
            for person in people.values():
                await person.arrived.wait()
            if order == "one within the other":
                people[13].answer()
                await looking.wait()
            people[12].answer()
            if order == "one after the other":
                await ended[12].wait()
            people[13].answer()
    assert len(app.posts) == 1
    sent = app.posts[0]
    assert not results[sent].is_error, said(results[sent])
    refused = results[25 - sent]
    assert refused.is_error
    changed = "The target changed since the preview; call again."
    why = changed if order == "one within the other" else TOO_SOON
    assert why in said(refused)
    assert "Nothing was sent." in said(refused)
    assert _marks(rig) == 1


def test_the_description_says_one_request_for_each_show() -> None:
    assert (
        "with only one request for each show; send a show's next one 5 minutes later"
        in APPROVE_REQUEST.description
    )


SOON_ROW = f"not sent: {TOO_SOON.removesuffix('.')}"


def _plans(rig: ArrRig) -> list[str]:
    return [str(row["plan"]) for row in rig.rows()]


async def test_a_yes_for_one_show_that_comes_inside_the_wait_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = FakeSeerr(show(12, (1,)))
    rig = build(tmp_path, monkeypatch, app)

    async def meanwhile() -> None:
        _mark(rig)

    text, result, person = await approve(rig, show(12), person=Person(meanwhile=meanwhile))
    assert result.is_error, text
    assert f"{TOO_SOON} Ask again in about 5 minutes." in text, text
    assert (len(person.asked), app.posts) == (1, [])


@pytest.mark.parametrize("place", [0, 1, 2], ids=["first", "middle", "last"])
@pytest.mark.parametrize("seen", ["after the yes", "by the row's check"])
async def test_a_show_sent_by_another_call_is_left_and_the_rest_go_on_the_same_yes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, place: int, seen: str
) -> None:
    asked = [movie(11), movie(14, MOVIE_TMDB + 1)]
    asked.insert(place, show(13, (2,)))
    app = FakeSeerr(*asked)
    rig = build(tmp_path, monkeypatch, app)
    assert rig.service.harness is not None
    previews = rig.service.harness.previews
    real = previews.request_of

    async def built(call: Any, gate: Any, plan: Plan) -> Any:
        # Between the look before it and the row: the check of the row alone can see it.
        if plan.facts["type"] == "tv":
            _mark(rig)
        return await real(call, gate, plan)

    async def meanwhile() -> None:
        if seen == "after the yes":
            _mark(rig)
        else:
            monkeypatch.setattr(previews, "request_of", built)

    marked: list[int] = []
    turn_sending = Turn.sending

    def sending(self: Turn) -> None:
        marked.append(len(app.posts))
        turn_sending(self)

    monkeypatch.setattr(Turn, "sending", sending)
    person = Person(meanwhile=meanwhile)
    text, result, _ = await approve(rig, *asked, person=person)
    assert not result.is_error, text
    assert app.posts == [11, 14], text
    # The kept answer is marked as sending once, before the first request that leaves.
    assert marked == [0]
    assert "2 of 3 requests approved." in text
    assert f"{TOO_SOON} Ask again in about 5 minutes" in text, text
    # Nothing is unclear, so nobody is sent to look.
    assert "Look in Seerr" not in text, text
    assert len(person.asked) == 1
    assert [outcome for _, outcome in ends(rig)] == ["applied", "applied"]
    # The question has its end, and no row holds a time that goes stale.
    (question,) = [row["attempt"] for row in rig.rows() if row["event"] == "asked"]
    ended = [row["event"] for row in rig.rows() if row["attempt"] == question][1:]
    assert "refused" in ended or "sending" in ended, ended
    # Ended by what happened to it, not afterwards as a question left behind.
    assert not [row for row in rig.rows() if row["detail"] == "after_token"]
    assert not [plan for plan in _plans(rig) if "Ask again" in plan]
    if seen == "after the yes":
        assert SOON_ROW in _plans(rig)


@pytest.mark.parametrize("again", ["the movie alone", "with another movie"])
async def test_another_calls_approval_during_the_question_refuses_the_whole_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, again: str
) -> None:
    asked = (show(13, (2,)), movie(11))
    app = FakeSeerr(show(12, (1,)), *asked, movie(14, MOVIE_TMDB + 1))
    rig = build(tmp_path, monkeypatch, app)

    async def meanwhile() -> None:
        # As the other call leaves it: approved, the media moved on, and the time written down.
        if app.requests[12]["status"] != 2:
            app._approve(app.requests[12])
            _mark(rig)

    alone = again == "the movie alone"
    after = [movie(11)] if alone else [movie(11), movie(14, MOVIE_TMDB + 1)]
    person = Person(meanwhile=meanwhile)
    async with served(rig, person) as (client, _, _):
        refused = await client.call_tool(NAME, wanted(*asked))
        text = said(refused)
        assert refused.is_error, text
        assert "The target changed since the preview; call again. Nothing was sent." in text
        assert app.posts == []
        result = await client.call_tool(NAME, wanted(*after))
        if alone:
            # One movie would go without a question, which a refused call of several holds back.
            assert "a pause for this target" in said(result), said(result)
            assert "It ends in about 10 minutes." in said(result), said(result)
            assert (app.posts, len(person.asked)) == ([], 1)
            _later(rig, monkeypatch, 601)
            result = await client.call_tool(NAME, wanted(*after))
    assert not result.is_error, said(result)
    assert app.posts == [one["id"] for one in after]


async def test_where_the_media_does_not_move_the_other_calls_show_is_left_and_the_movie_goes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = (show(13, (2,)), movie(11))
    app = FakeSeerr(show(12, (1,)), *asked)
    for number in (12, 13):
        # Partly available: an approval does not move it.
        app.requests[number]["media"]["status"] = 4
    rig = build(tmp_path, monkeypatch, app)

    async def meanwhile() -> None:
        app._approve(app.requests[12])
        _mark(rig)

    text, result, _ = await approve(rig, *asked, person=Person(meanwhile=meanwhile))
    assert not result.is_error, text
    assert app.posts == [11], text
    assert "1 of 2 requests approved." in text
    assert "Look in Seerr" not in text, text


async def test_the_reason_of_a_refusal_after_one_left_out_is_the_refusals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = (show(13, (2,)), movie(11))
    app = FakeSeerr(*asked)

    async def refused(_: httpx.Request) -> httpx.Response:
        # Not a 401 or 403: those are recorded as "refused", as a request left out is.
        return httpx.Response(400, json={})

    app.faults[("POST", "/api/v1/request/11/approve", 1)] = refused
    rig = build(tmp_path, monkeypatch, app)

    async def meanwhile() -> None:
        _mark(rig)

    text, result, _ = await approve(rig, *asked, person=Person(meanwhile=meanwhile))
    assert result.is_error, text
    assert "HTTP 400" in text, text
    assert [e.reason for e in rig.db.recent_activity() if e.tool == NAME] == [reasons.APP_ERROR]


async def test_two_shows_that_are_both_too_soon_refuse_the_call_before_the_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = (show(13, (2,)), _other_show(14))
    app = FakeSeerr(*asked)
    app.shows[SHOW_TMDB + 1] = {**app.shows[SHOW_TMDB], "id": SHOW_TMDB + 1}
    rig = build(tmp_path, monkeypatch, app)
    _mark(rig)
    _mark(rig, SHOW_TMDB + 1)
    text, result, person = await approve(rig, *asked)
    assert result.is_error, text
    assert TOO_SOON in text
    assert (person.asked, app.posts) == ([], [])


async def test_where_every_one_is_too_soon_after_the_yes_nothing_is_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = (show(12, (1,)), _other_show(13))
    app = FakeSeerr(*asked)
    app.shows[SHOW_TMDB + 1] = {**app.shows[SHOW_TMDB], "id": SHOW_TMDB + 1}
    rig = build(tmp_path, monkeypatch, app)

    async def meanwhile() -> None:
        _mark(rig)
        _mark(rig, SHOW_TMDB + 1)

    text, result, _ = await approve(rig, *asked, person=Person(meanwhile=meanwhile))
    assert result.is_error, text
    assert "0 of 2 requests approved. Nothing was sent." in text, text
    assert app.posts == []
    (question,) = [row["attempt"] for row in rig.rows() if row["event"] == "asked"]
    assert [(row["event"], row["detail"]) for row in rig.rows() if row["attempt"] == question] == [
        ("asked", None),
        ("refused", "voided; not sent"),
    ]


@pytest.mark.parametrize("place", [1, 2], ids=["middle", "last"])
@pytest.mark.parametrize(
    "limit", [limits.Limit.UNREADABLE, limits.Limit.REWOUND, limits.Limit.CLOCK]
)
async def test_limits_that_cannot_tell_stop_the_rest_and_the_owner_is_told(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, place: int, limit: limits.Limit
) -> None:
    asked = [movie(11), movie(14, MOVIE_TMDB + 1)]
    asked.insert(place, show(13, (2,)))
    app = FakeSeerr(*asked)
    rig = build(tmp_path, monkeypatch, app)
    assert rig.service.harness is not None
    monkeypatch.setattr(rig.service.harness.limits, "apart", lambda subject: limits.Refusal(limit))
    text, result, _ = await approve(rig, *asked)
    assert result.is_error, text
    sent = [one["id"] for one in asked[:place]]
    assert app.posts == sent, text
    why = f"refused by a limit: {limit.value}"
    assert why in text, text
    assert _plans(rig).count(f"not sent: {why}") == 3 - place
    assert any(one.message == LIMITS_MESSAGE for one in rig.health.messages())


async def test_the_wait_counts_for_every_seerr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dump = yaml.safe_dump

    def with_two(config: dict[str, Any]) -> str:
        first = next(one for one in config["instances"] if one["name"] == "seerr")
        config["instances"].append({**copy.deepcopy(first), "name": "seerr-two"})
        entries = config["writes"]["instances"]
        entries["seerr-two"] = copy.deepcopy(entries["seerr"])
        return str(dump(config))

    app = FakeSeerr(show(12, (1,)), show(13, (2,)))
    with monkeypatch.context() as patched:
        patched.setattr(yaml, "safe_dump", with_two)
        rig = build(tmp_path, monkeypatch, app)
    async with served(rig) as (client, _, _):
        first = await client.call_tool(NAME, {**wanted(show(12)), "instance": "seerr"})
        second = await client.call_tool(NAME, {**wanted(show(13)), "instance": "seerr-two"})
    assert not first.is_error, said(first)
    assert TOO_SOON in said(second), said(second)
    assert app.posts == [12]


async def test_a_clock_set_forward_a_day_drops_no_fresh_mark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = FakeSeerr(show(12, (1,)), _other_show(14), show(13, (2,)))
    app.shows[SHOW_TMDB + 1] = {**app.shows[SHOW_TMDB], "id": SHOW_TMDB + 1}
    rig = build(tmp_path, monkeypatch, app)
    async with served(rig) as (client, _, _):
        await client.call_tool(NAME, wanted(show(12)))
        assert rig.service.harness is not None
        monkeypatch.setattr(rig.service.harness.limits, "_wall", lambda: time.time() + 2 * 86400)
        assert not (await client.call_tool(NAME, wanted(_other_show(14)))).is_error
        result = await client.call_tool(NAME, wanted(show(13)))
    assert f"{TOO_SOON} Ask again in a few minutes." in said(result), said(result)
    assert app.posts == [12, 14]


@pytest.mark.parametrize(
    ("walled", "restarted", "when"),
    [
        (-3600, False, "in a few minutes"),
        (-61, False, "in a few minutes"),
        (-59, False, "in about 5 minutes"),
        (61, False, "in a few minutes"),
        (59, False, "in about 5 minutes"),
        (-61, True, "in a few minutes"),
        (-59, True, "in about 5 minutes"),
    ],
)
async def test_a_time_is_told_only_where_the_clocks_agree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, walled: int, restarted: bool, when: str
) -> None:
    app = FakeSeerr(show(12, (1,)), show(13, (2,)))
    rig = build(tmp_path, monkeypatch, app)
    async with served(rig) as (client, _, _):
        await client.call_tool(NAME, wanted(show(12)))
        assert rig.service.harness is not None
        limits_of = rig.service.harness.limits
        if restarted:
            limits_of._marked.clear()
        monkeypatch.setattr(limits_of, "_wall", lambda: time.time() + walled)
        result = await client.call_tool(NAME, wanted(show(13)))
    assert f"{TOO_SOON} Ask again {when}." in said(result), said(result)


async def test_a_row_stored_without_its_head_file_holds_nothing_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = FakeSeerr(show(12, (1,)), show(13, (2,)))
    rig = build(tmp_path, monkeypatch, app)
    assert rig.service.harness is not None
    real = rig.service.harness.confirms._journal.append_sending

    def unwritten(*arguments: Any, **more: Any) -> int:
        real(*arguments, **more)
        raise journal.Refused(journal.Code.UNWRITABLE, "not sent: the head file was not written")

    async with served(rig) as (client, _, _):
        with monkeypatch.context() as patched:
            patched.setattr(rig.service.harness.confirms._journal, "append_sending", unwritten)
            assert (await client.call_tool(NAME, wanted(show(12)))).is_error
        assert _marks(rig) == 0
        result = await client.call_tool(NAME, wanted(show(13)))
    assert not result.is_error, said(result)
    assert app.posts == [13]


async def test_a_series_sonarr_knows_by_its_tmdb_id_alone_is_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = FakeLibrary(ONLY_ONE)
    library.series[0]["tvdbId"] = SHOW_TVDB + 5
    app = FakeSeerr(show(12))
    rig = build(tmp_path, monkeypatch, app, owner=None, library=library)
    await approve(rig, show(12))
    assert "/api/v3/episode" in [path for _, path, _ in library.log]


async def test_a_cut_in_a_send_of_several_closes_every_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made: list[WriteClient] = []
    closed: list[WriteClient] = []
    real_init, real_close = WriteClient.__init__, WriteClient.aclose

    def init(self: WriteClient, *arguments: Any, **more: Any) -> None:
        real_init(self, *arguments, **more)
        made.append(self)

    async def close(self: WriteClient) -> None:
        closed.append(self)
        await real_close(self)

    monkeypatch.setattr(WriteClient, "__init__", init)
    monkeypatch.setattr(WriteClient, "aclose", close)
    app = FakeSeerr(*THREE)
    rig = build(tmp_path, monkeypatch, app)
    arrived, go = anyio.Event(), anyio.Event()

    async def held(_: httpx.Request) -> httpx.Response:
        arrived.set()
        await go.wait()
        return httpx.Response(200, json=app.requests[13])

    app.faults[("POST", "/api/v1/request/13/approve", 1)] = held
    async with served(rig) as (client, _, _):

        async def ask() -> None:
            await client.call_tool(NAME, wanted(*THREE))

        async with anyio.create_task_group() as group:
            group.start_soon(ask)
            await arrived.wait()
            for scope in list(rig.service._in_flight):
                scope.cancel()
            # The send goes on, and the cut is seen once it ends. No wait for all tasks to rest:
            # those of a served rig that wake on a timer can fall into step and never do.
            go.set()
    assert len(made) == 2
    assert all(one in closed for one in made)

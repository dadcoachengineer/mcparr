"""``seerr_decline_request``: what it reads, shows and sends, who confirms it, and everything it
refuses.

The fake Seerr keeps every request. The unit tests give ``plan`` and ``apply`` the real reading
and write clients; the others call the action over HTTP, with a person who is asked."""

from __future__ import annotations

import contextlib
import copy
import functools
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import anyio
import httpx
import mcp_types as types
import pytest
from pydantic import BaseModel, ValidationError

from mcparr.kinds import KINDS
from mcparr.masking_policy import MaskPolicy, ValueKind, capabilities
from mcparr.outbound.client import ServiceClient, ServiceError
from mcparr.outbound.rules import RequestList, RequestNotAllowed
from mcparr.runtime import load_runtime
from mcparr.safety import masker, shown
from mcparr.service import _for_assistant, _for_record, _masked
from mcparr.writes import shipped
from mcparr.writes.actions import seerr as action
from mcparr.writes.actions.seerr import DECLINE_REQUEST, DeclineRequestInput
from mcparr.writes.classes import ActionClass, Audience, Confirmer, Effect
from mcparr.writes.elicit import NEEDS_PERSON, OWNER_MAY_DELEGATE
from mcparr.writes.settings import Restarts, Tags, resolve
from mcparr.writes.spec import (
    Change,
    ExpectedRequest,
    MediaServer,
    Outcome,
    Plan,
    PlanRefused,
    Target,
    WriteSender,
)
from mcparr.writes.wclient import WriteClient, WriteNotSent, WriteRefused
from mcparr.writes.wrules import WriteList, build_write_request
from writes import preview_rig
from writes.person_rig import CLIENT, Hanging, Person, Served, serving
from writes.preview_rig import Rig, document
from writes.test_person_ends import expire, until

pytestmark = pytest.mark.anyio

NAME = "seerr_decline_request"
INSTANCE = "seerr-main"
BASE = "http://192.0.2.10:8989"
CREDENTIALS = {"api_key": "fake-api-key-0000"}
REQUEST_ID = 12
TMDB_ID = 900603
GET = ("GET", f"/api/v1/request/{REQUEST_ID}")
POST = ("POST", f"/api/v1/request/{REQUEST_ID}/decline")
ARGUMENTS: dict[str, Any] = {"request_id": REQUEST_ID, "tmdb_id": TMDB_ID, "media_type": "movie"}
NAME_SHOWN = "Sam Madeup"
# What Seerr's answers hold of an account. None of it may show anywhere.
ACCOUNT = {
    "id": 4,
    "displayName": NAME_SHOWN,
    "email": "user@example.com",
    "plexUsername": "fake-plex-login",
    "username": "fake-local-login",
    "plexId": 7000001,
    "plexToken": "fake-plex-token-9999",
    "avatar": "https://192.0.2.77/avatar.png",
    "userType": 1,
    "permissions": 32,
    "settings": {"discordId": "fake-discord-id-1234", "telegramChatId": "fake-chat-5678"},
}
SECRETS = (
    "user@example.com",
    "fake-plex-login",
    "fake-local-login",
    "7000001",
    "fake-plex-token-9999",
    "192.0.2.77",
    "fake-discord-id-1234",
    "fake-chat-5678",
)
MOVIE: dict[str, Any] = {
    "id": REQUEST_ID,
    "status": 1,
    "type": "movie",
    "is4k": False,
    "createdAt": "2030-02-03T04:05:06.000Z",
    "updatedAt": "2030-02-03T04:05:06.000Z",
    "seasons": [],
    "media": {"id": 3, "tmdbId": TMDB_ID, "tvdbId": None, "status": 2, "status4k": 1},
    "requestedBy": ACCOUNT,
    "modifiedBy": ACCOUNT,
    "aKeyOfALaterSeerr": {"gone": None},
}
SHOW: dict[str, Any] = {
    **MOVIE,
    "type": "tv",
    "seasons": [{"seasonNumber": 2, "status": 1}, {"seasonNumber": 1, "status": 1}],
    "media": {"id": 3, "tmdbId": TMDB_ID, "tvdbId": 900001, "status": 4, "status4k": 1},
}
DETAILS = (f"Asked by {NAME_SHOWN}", "Asked on 2030-02-03 04:05 UTC")

Fault = Callable[[httpx.Request], Awaitable[httpx.Response]]

FAKES: list[FakeSeerr] = []


@pytest.fixture(autouse=True)
def _only_the_named_requests() -> Iterator[None]:
    """No test of this module may see another method or path reach a fake, nor a query or a
    body."""
    FAKES.clear()
    yield
    for app in FAKES:
        assert set(app.log) <= {GET, POST}
        assert set(app.queries) <= {""}
        assert set(app.bodies) <= {b""}


class FakeSeerr:
    """Holds one request and declines it as Seerr 3 does: a pending one alone, unless ``strict``
    is off, as Overseerr's and Jellyseerr's are."""

    def __init__(self, request: dict[str, Any] | None = None) -> None:
        self.request = copy.deepcopy(MOVIE if request is None else request)
        self.log: list[tuple[str, str]] = []
        self.queries: list[str] = []
        self.bodies: list[bytes] = []
        self.faults: dict[tuple[str, str, int], Fault] = {}
        self.stores = True
        self.strict = True
        FAKES.append(self)

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["x-api-key"] == CREDENTIALS["api_key"]
        call = (request.method, request.url.path)
        self.log.append(call)
        self.queries.append(request.url.query.decode())
        if request.method == "POST":
            self.bodies.append(request.content)
        fault = self.faults.get((*call, self.log.count(call)))
        if fault is not None:
            return await fault(request)
        if call == GET:
            return httpx.Response(200, content=json.dumps(self.request).encode())
        if call == POST:
            if self.strict and self.request["status"] != 1:
                return httpx.Response(409, json={"message": "Only pending requests"})
            stale = copy.deepcopy(self.request)
            if self.stores:
                self.request["status"] = 3
                self.request["media"]["status"] = 1
            return httpx.Response(200, json={**stale, "status": 3})
        return httpx.Response(404, json={"message": "not found"})

    @property
    def writes(self) -> list[tuple[str, str]]:
        return [call for call in self.log if call[0] != "GET"]


def answer(status: int, content: bytes = b'{"message": "at Secret.stack (/app/x.js)"}') -> Fault:
    async def fault(_: httpx.Request) -> httpx.Response:
        return httpx.Response(status, content=content)

    return fault


def cut(error: type[httpx.RequestError]) -> Fault:
    async def fault(request: httpx.Request) -> httpx.Response:
        raise error("fake: dropped", request=request)

    return fault


class Context:
    """What the harness gives ``plan`` and ``apply``."""

    def __init__(
        self, app: FakeSeerr, planned: Plan | None = None, names: tuple[str, ...] = (INSTANCE,)
    ) -> None:
        self.app = app
        self.names = list(names)
        self.sender: WriteClient | None = None
        kind = KINDS["seerr"]
        assert kind.request_list is not None
        self.reads = RequestList(
            "seerr", tuple(kind.request_list.rule(n) for n in DECLINE_REQUEST.plan_reads)
        )
        if planned is not None:
            self.sender = WriteClient(
                INSTANCE,
                BASE,
                WriteList("seerr", (action.DECLINE,)),
                check=lambda: None,
                expected=action.expected_request(planned),
                headers=kind.headers(CREDENTIALS),
                transport=httpx.MockTransport(app),
            )

    def instances(self, kind: str) -> list[str]:
        return self.names if kind == "seerr" else []

    def friendly_names(self, kind: str) -> dict[str, str]:
        return {}

    def client(self, instance: str) -> ServiceClient:
        assert instance in self.names
        return ServiceClient(
            instance,
            BASE,
            self.reads,
            headers=KINDS["seerr"].headers(CREDENTIALS),
            transport=httpx.MockTransport(self.app),
        )

    def options(self, instance: str) -> BaseModel:
        return KINDS["seerr"].schema.options()

    def tags(self, instance: str) -> Tags:
        return Tags()

    def restarts(self, instance: str) -> Restarts:
        return Restarts()

    def media_server(self, container: str) -> MediaServer:
        return MediaServer()

    def other_instances(self, kind: str) -> list[str]:
        return []

    def other_client(self, instance: str) -> ServiceClient:
        raise AssertionError("this action reads no other app")

    def writer(self, instance: str) -> WriteSender:
        assert instance == INSTANCE
        assert self.sender is not None
        return self.sender


def arguments(**changed: Any) -> DeclineRequestInput:
    return DeclineRequestInput(**{**ARGUMENTS, **changed})


async def planned(app: FakeSeerr, **changed: Any) -> Plan:
    return await action.plan(Context(app), arguments(**changed))


async def refusal(app: FakeSeerr, **changed: Any) -> PlanRefused:
    with pytest.raises(PlanRefused) as found:
        await planned(app, **changed)
    assert app.writes == []
    return found.value


# --- what the action is -------------------------------------------------------------------------


def test_what_the_spec_says_of_it() -> None:
    assert DECLINE_REQUEST in shipped.ACTIONS
    assert DECLINE_REQUEST.cls is ActionClass.LOCAL
    assert DECLINE_REQUEST.effects == {Effect.NOTIFY, Effect.PROVIDER}
    assert DECLINE_REQUEST.audience is Audience.REQUESTER
    assert DECLINE_REQUEST.confirmed_by is Confirmer.PERSON
    assert DECLINE_REQUEST.owner_may_delegate is False
    assert DECLINE_REQUEST.targets_torrent is False


@pytest.mark.parametrize(
    "section",
    [
        {"confirmers": {NAME: "model"}},
        {"notify_confirm": {INSTANCE: "model"}},
        {"confirmers": {NAME: "model"}, "notify_confirm": {INSTANCE: "model"}},
        {},
    ],
)
def test_no_setting_gives_it_to_the_assistant(section: dict[str, Any]) -> None:
    writes = resolve({"enabled": True, **section}, None, {NAME: DECLINE_REQUEST})
    assert writes.confirmer(DECLINE_REQUEST) is Confirmer.PERSON


def test_the_one_request_it_may_send_has_no_body_and_no_query() -> None:
    writes = WriteList("seerr", (action.DECLINE,))
    built = build_write_request(writes, action.DECLINE.name, BASE, path={"request_id": 12})
    assert (built.method, built.url.raw_path, built.content) == (
        "POST",
        b"/api/v1/request/12/decline",
        b"",
    )
    path = {"request_id": 12}
    with pytest.raises(RequestNotAllowed):
        build_write_request(writes, action.DECLINE.name, BASE, path=path, query={"reason": "x"})
    with pytest.raises(RequestNotAllowed):
        build_write_request(writes, action.DECLINE.name, BASE, path=path, body={"reason": "x"})


@pytest.mark.parametrize(
    "changed",
    [
        {"request_id": 0},
        {"request_id": "12"},
        {"tmdb_id": 0},
        {"media_type": "show"},
        {"reason": "no"},
    ],
)
def test_the_arguments_are_closed(changed: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        DeclineRequestInput.model_validate_json(json.dumps({**ARGUMENTS, **changed}))


# --- the plan -----------------------------------------------------------------------------------


async def test_the_plan_of_a_movie() -> None:
    app = FakeSeerr()
    plan = await planned(app)
    assert plan.target.identity == f"request:{REQUEST_ID}:tmdb:{TMDB_ID}"
    assert plan.target.title == f"Movie, TMDB {TMDB_ID}"
    assert plan.changes == (Change("status", "pending", "declined"),)
    assert plan.items == DETAILS
    assert app.log == [GET]
    held = repr(plan)
    assert not [secret for secret in SECRETS if secret in held]
    assert action.expected_request(plan) == ExpectedRequest(
        rule=action.DECLINE.name, path={"request_id": REQUEST_ID}
    )


@pytest.mark.parametrize(
    ("request_", "title", "first"),
    [
        (SHOW, f"TV show, TMDB {TMDB_ID}", "Seasons 1, 2"),
        ({**SHOW, "is4k": True}, f"4K TV show, TMDB {TMDB_ID}", "Seasons 1, 2"),
        (
            {**SHOW, "seasons": [{"seasonNumber": 0}]},
            f"TV show, TMDB {TMDB_ID}",
            "Season 0",
        ),
        ({**SHOW, "seasons": []}, f"TV show, TMDB {TMDB_ID}", "No season listed"),
        ({**MOVIE, "is4k": True}, f"4K movie, TMDB {TMDB_ID}", DETAILS[0]),
    ],
)
async def test_the_type_4k_and_seasons_are_shown(
    request_: dict[str, Any], title: str, first: str
) -> None:
    plan = await planned(FakeSeerr(request_), media_type=request_["type"])
    assert plan.target.title == title
    assert plan.items[0] == first


@pytest.mark.parametrize(
    ("is_4k", "status", "status4k", "said"),
    [
        (False, 5, 1, "Seerr has the media as available"),
        (False, 3, 1, "Seerr has the media as processing"),
        (False, 4, 1, "Seerr has the media as partially available"),
        (True, 5, 2, None),
        (True, 1, 5, "Seerr has the media as available"),
        (False, 2, 5, None),
        (False, 6, 1, "Seerr has the media as blocklisted (on Overseerr: deleted)"),
    ],
)
async def test_media_that_is_already_there_is_said(
    is_4k: bool, status: int, status4k: int, said: str | None
) -> None:
    media = {**MOVIE["media"], "status": status, "status4k": status4k}
    plan = await planned(FakeSeerr({**MOVIE, "is4k": is_4k, "media": media}))
    assert plan.items[2:] == (() if said is None else (said,))


@pytest.mark.parametrize(
    ("user", "said"),
    [
        (None, "Asked by a user Seerr does not name"),
        ({"id": 4}, "Asked by Seerr user 4"),
        ({"id": 4, "displayName": "  "}, "Asked by Seerr user 4"),
        (
            {"id": 4, "displayName": "n" * 201},
            "Asked by Seerr user 4, whose name is too long to show",
        ),
    ],
)
async def test_who_asked_without_a_name_that_can_be_shown(
    user: dict[str, Any] | None, said: str
) -> None:
    plan = await planned(FakeSeerr({**MOVIE, "requestedBy": user}))
    assert plan.items[0] == said


async def test_a_time_that_is_none_is_said() -> None:
    plan = await planned(FakeSeerr({**MOVIE, "createdAt": "soon"}))
    assert plan.items[1] == "Asked at a time Seerr does not say"


@pytest.mark.parametrize(
    ("status", "word"),
    [
        (2, "it is approved"),
        (3, "it is declined"),
        (4, "it is failed"),
        (5, "it is completed"),
        (9, "not pending, so"),
    ],
)
async def test_only_a_pending_request_is_previewed(status: int, word: str) -> None:
    found = await refusal(FakeSeerr({**MOVIE, "status": status}))
    assert found.code == "not_pending"
    assert word in found.message


@pytest.mark.parametrize("changed", [{"tmdb_id": TMDB_ID + 1}, {"media_type": "tv"}])
async def test_another_target_is_refused(changed: dict[str, Any]) -> None:
    assert (await refusal(FakeSeerr(), **changed)).code == "target_mismatch"


@pytest.mark.parametrize(
    "request_",
    [
        {**MOVIE, "id": REQUEST_ID + 1},
        {**MOVIE, "status": "1"},
        {**MOVIE, "status": True},
        {**MOVIE, "type": "music"},
        {**MOVIE, "media": None},
        {**MOVIE, "is4k": None},
        {**SHOW, "seasons": None},
        {**SHOW, "seasons": [{"seasonNumber": "1"}]},
        {**SHOW, "seasons": [{}]},
        {**SHOW, "seasons": [{"seasonNumber": -1}]},
        {**SHOW, "seasons": [{"seasonNumber": n} for n in range(101)]},
    ],
)
async def test_an_answer_that_is_not_as_expected_is_refused(request_: dict[str, Any]) -> None:
    kind = "tv" if request_["type"] == "tv" else "movie"
    found = await refusal(FakeSeerr(request_), media_type=kind)
    assert found.code == "unexpected_answer"


@pytest.mark.parametrize(
    "content",
    [
        b"[]",
        b"{",
        b"",
        # A whole request, so that nothing but the guard itself refuses it.
        json.dumps({**MOVIE, "Status": 3}).encode(),
        json.dumps({**MOVIE, "extra": float("nan")}).encode(),
        # Too large for a number: read as infinity.
        json.dumps({**MOVIE, "extra": 0}).replace('"extra": 0', '"extra": 1e999').encode(),
    ],
)
async def test_an_answer_that_is_no_object_is_refused(content: bytes) -> None:
    app = FakeSeerr()
    app.faults[(*GET, 1)] = answer(200, content)
    assert (await refusal(app)).code == "unexpected_answer"


async def test_an_unknown_request_and_an_error() -> None:
    app = FakeSeerr()
    app.faults[(*GET, 1)] = answer(404)
    assert (await refusal(app)).code == "not_found"
    app.faults[(*GET, 2)] = answer(403)
    with pytest.raises(ServiceError) as error:
        await planned(app)
    assert error.value.status == 403
    assert app.writes == []


async def test_no_instance_is_refused_before_anything_is_read() -> None:
    app = FakeSeerr()
    with pytest.raises(PlanRefused) as found:
        await action.plan(Context(app, names=()), arguments())
    assert (found.value.code, app.log) == ("no_instance", [])


# --- the send and the read back -----------------------------------------------------------------


async def applied(app: FakeSeerr) -> tuple[Outcome, tuple[Change, ...]]:
    plan = await planned(app)
    found = await action.apply(Context(app, plan), plan)
    return found.outcome, found.observed


async def test_it_looks_once_more_sends_once_and_reads_back() -> None:
    app = FakeSeerr()
    found = (Change("status", "declined", "declined"),)
    assert await applied(app) == (Outcome.APPLIED, found)
    assert app.log == [GET, GET, POST, GET]


async def test_a_tv_request_is_declined_with_its_one_request() -> None:
    app = FakeSeerr(SHOW)
    plan = await planned(app, media_type="tv")
    found = await action.apply(Context(app, plan), plan)
    assert found.outcome is Outcome.APPLIED
    assert app.writes == [("POST", f"/api/v1/request/{REQUEST_ID}/decline")]
    assert (app.bodies, set(app.queries)) == ([b""], {""})


@pytest.mark.parametrize("status", [2, 3, 5])
async def test_a_status_that_changed_right_before_the_send_sends_nothing(status: int) -> None:
    app = FakeSeerr()
    app.strict = False  # an older app, which would decline it
    plan = await planned(app)
    app.request["status"] = status
    with pytest.raises(PlanRefused) as error:
        await action.apply(Context(app, plan), plan)
    assert error.value.code == "not_pending"
    assert app.writes == []


async def test_a_type_that_changed_alone_sends_nothing() -> None:
    # A movie has no seasons, so a TV show that lists none differs in its type only.
    app = FakeSeerr(MOVIE)
    plan = await planned(app)
    app.request.update({"type": "tv", "seasons": []})
    with pytest.raises(PlanRefused) as error:
        await action.apply(Context(app, plan), plan)
    assert error.value.code == "changed"
    assert app.writes == []


@pytest.mark.parametrize(
    "change",
    [
        {"id": REQUEST_ID + 1},
        {"media": {**SHOW["media"], "tmdbId": TMDB_ID + 1}},
        {"is4k": True},
        {"seasons": [{"seasonNumber": 1}]},
        {"updatedAt": "2030-02-03T05:00:00.000Z"},
        {"createdAt": "2030-02-03T04:30:00.000Z"},
        {"media": {**SHOW["media"], "status": 5}},
        {"requestedBy": {**ACCOUNT, "id": 5}},
    ],
)
async def test_a_request_that_changed_right_before_the_send_sends_nothing(
    change: dict[str, Any],
) -> None:
    app = FakeSeerr(SHOW)
    plan = await planned(app, media_type="tv")
    app.request.update(change)
    with pytest.raises(PlanRefused) as error:
        await action.apply(Context(app, plan), plan)
    assert error.value.code == "changed"
    assert app.writes == []


@pytest.mark.parametrize("key", sorted(action._facts(MOVIE)))
async def test_every_fact_is_compared_right_before_the_send(
    monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    app = FakeSeerr()
    plan = await planned(app)
    read = action._facts

    def differs(request: dict[str, Any]) -> dict[str, Any]:
        return {**read(request), key: "another"}

    monkeypatch.setattr(action, "_facts", differs)
    with pytest.raises(PlanRefused):
        await action.apply(Context(app, plan), plan)
    assert app.writes == []


@pytest.mark.parametrize(
    ("fault", "code", "why"),
    [
        (answer(404), "not_found", "The request is gone from Seerr"),
        (answer(500), "unreadable", "Seerr could not be read right before the send"),
        (answer(403), "unreadable", "Seerr could not be read right before the send"),
        (cut(httpx.ReadError), "unreadable", "Seerr could not be read right before the send"),
        (answer(200, b"<html>"), "unexpected_answer", "Seerr's answer was not what"),
    ],
)
async def test_a_failed_read_right_before_the_send_sends_nothing(
    fault: Fault, code: str, why: str
) -> None:
    app = FakeSeerr()
    plan = await planned(app)
    app.faults[(*GET, 2)] = fault
    with pytest.raises(PlanRefused) as error:
        await action.apply(Context(app, plan), plan)
    assert error.value.code == code
    assert why in error.value.message
    assert app.writes == []


async def test_a_409_is_a_refusal() -> None:
    app = FakeSeerr()
    app.faults[(*POST, 1)] = answer(409)
    with pytest.raises(WriteRefused) as error:
        await applied(app)
    assert error.value.status == 409
    assert app.writes == [POST]


@pytest.mark.parametrize(
    "fault",
    [
        answer(404),
        answer(500),
        answer(502),
        cut(httpx.ReadTimeout),
        cut(httpx.ReadError),
        cut(httpx.RemoteProtocolError),
    ],
)
async def test_an_answer_that_says_nothing_is_unknown_with_what_is_there_now(
    fault: Fault,
) -> None:
    app = FakeSeerr()
    app.faults[(*POST, 1)] = fault
    outcome, observed = await applied(app)
    assert outcome is Outcome.UNKNOWN
    assert observed == (Change("status", "declined", "pending"),)
    assert app.writes == [POST]


async def test_an_unknown_outcome_whose_read_back_fails_shows_nothing() -> None:
    app = FakeSeerr()
    app.faults[(*POST, 1)] = answer(404)
    app.faults[(*GET, 3)] = answer(500)
    assert await applied(app) == (Outcome.UNKNOWN, ())


async def test_a_request_that_is_not_declined_after_a_200_is_a_drift() -> None:
    app = FakeSeerr()
    app.stores = False
    assert await applied(app) == (Outcome.DRIFT, (Change("status", "declined", "pending"),))


async def test_a_read_back_of_another_title_is_a_drift() -> None:
    app = FakeSeerr()
    other = {**MOVIE, "status": 3, "media": {**MOVIE["media"], "tmdbId": TMDB_ID + 1}}
    app.faults[(*GET, 3)] = answer(200, json.dumps(other).encode())
    outcome, observed = await applied(app)
    assert outcome is Outcome.DRIFT
    assert observed == (Change("tmdbId", TMDB_ID, TMDB_ID + 1),)


@pytest.mark.parametrize("fault", [answer(500), answer(404), answer(200, b"[]")])
async def test_a_read_back_that_fails_is_unverified(fault: Fault) -> None:
    app = FakeSeerr()
    app.faults[(*GET, 3)] = fault
    assert await applied(app) == (Outcome.APPLIED_UNVERIFIED, ())


async def test_a_connection_that_fails_sends_nothing() -> None:
    app = FakeSeerr()
    app.faults[(*POST, 1)] = cut(httpx.ConnectError)
    with pytest.raises(WriteNotSent):
        await applied(app)


@pytest.mark.parametrize(
    "changed",
    [
        {"facts": {"status": 1}},
        {"facts": {"request_id": REQUEST_ID, "status": 2}},
        {"changes": ()},
        {"changes": (Change("status", "pending", "approved"),)},
    ],
)
async def test_a_plan_that_is_no_decline_stands_for_no_request(changed: dict[str, Any]) -> None:
    plan = replace(await planned(FakeSeerr()), **changed)
    with pytest.raises(ValueError, match="this plan"):
        action.expected_request(plan)


# --- through the whole path ---------------------------------------------------------------------

SEERR = {
    "kind": "seerr",
    "name": INSTANCE,
    "url": BASE,
    "credential": {"api_key": {"env": "SONARR_KEY"}},
}
WRITES: dict[str, Any] = {
    "enabled": True,
    "instances": {INSTANCE: {"local": True, "actions": {NAME: True}}},
    "person_clients": [CLIENT],
}


def config(writes: dict[str, Any] | None = None, masking: dict[str, Any] | None = None) -> Any:
    found = document(WRITES if writes is None else writes, instances=[SEERR])
    found["server"]["allowed_hosts"] = ["127.0.0.1"]
    if masking is not None:
        found["masking"] = {"services": {"seerr": masking}}
    return found


@contextlib.asynccontextmanager
async def served(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    person: Person | None,
    *,
    request_: dict[str, Any] | None = None,
    **kwargs: Any,
) -> AsyncIterator[tuple[Served, Any, FakeSeerr]]:
    monkeypatch.setattr(preview_rig, "FakeSonarr", lambda: FakeSeerr(request_))
    # As the server loads it: with what each kind offers a masking setting.
    loaded = functools.partial(load_runtime, masking=capabilities(KINDS))
    monkeypatch.setattr(preview_rig, "load_runtime", loaded)
    rig = Rig(tmp_path, monkeypatch, config=config(**kwargs), action=DECLINE_REQUEST)
    app: Any = rig.sonarr
    async with serving(rig) as s, s.client(person) as client:
        yield s, client, app


def text_of(result: types.CallToolResult) -> str:
    return "\n".join(b.text for b in result.content if isinstance(b, types.TextContent))


def everything(s: Served, result: types.CallToolResult, person: Person) -> str:
    return json.dumps(
        [text_of(result), result.structured_content, person.asked, s.rig.rows()], default=str
    )


async def call(client: Any, **changed: Any) -> types.CallToolResult:
    found: types.CallToolResult = await client.call_tool(NAME, {**ARGUMENTS, **changed})
    return found


async def test_a_persons_yes_declines_once_and_no_account_field_shows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    person = Person()
    async with served(tmp_path, monkeypatch, person) as (s, client, app):
        result = await call(client)
        all_said = everything(s, result, person)
    assert not result.is_error, text_of(result)
    assert text_of(result).startswith("The change was made.")
    assert app.writes == [POST]
    # Read at the preview, again at the yes, right before the send, and back.
    assert app.log == [GET, GET, GET, POST, GET]
    (question,) = person.asked
    assert question.startswith(
        f"Decline the request for <<Movie, TMDB {TMDB_ID}>> in Seerr ({INSTANCE})? "
        f"The details, 2 in all: <<Asked by {NAME_SHOWN}>>, <<Asked on 2030-02-03 04:05 UTC>>. "
        "Status goes from <<pending>> to <<declined>>."
    )
    assert (
        "MCParr can't show the title: if unsure, look the request up in Seerr first. The person "
        "who asked, and Seerr's channels, may be told, with no reason. MCParr can't undo it, and "
        "a watchlist can request the title again. It also means: an outside metadata provider is "
        "asked. Id "
    ) in question
    # Who is told is said once.
    assert question.count("told") == 1
    assert "Who is told" not in question
    assert not [secret for secret in SECRETS if secret in all_said]


async def test_a_dry_run_shows_the_details_and_asks_nobody(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    person = Person()
    async with served(tmp_path, monkeypatch, person) as (_, client, app):
        result = await call(client, dry_run=True)
    assert "Details (2):" in text_of(result)
    assert f"Asked by {NAME_SHOWN}" in text_of(result)
    assert (person.asked, app.writes) == ([], [])


async def test_a_hidden_display_name_shows_nowhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    person = Person()
    async with served(tmp_path, monkeypatch, person, masking={"display_name": "mask"}) as (
        s,
        client,
        app,
    ):
        dry = await call(client, dry_run=True)
        result = await call(client)
        repeated = await call(client)
        rows = json.dumps(s.rig.rows(), default=str)
    assert app.writes == [POST]
    said = [rows, *person.asked]
    for one in (dry, result, repeated):
        said += [text_of(one), json.dumps(one.structured_content)]
    assert not [text for text in said if NAME_SHOWN in text]
    assert "Asked by [REDACTED]" in person.asked[0]


async def test_a_shown_display_name_is_never_written_down(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with served(tmp_path, monkeypatch, Person()) as (s, client, app):
        result = await call(client)
        rows = json.dumps(s.rig.rows(), default=str)
    assert app.writes == [POST]
    assert NAME_SHOWN not in rows
    assert "Read back from Seerr after the change: status is " in text_of(result)
    assert ">>declined<</>>." in text_of(result)


@pytest.mark.parametrize("masking", [None, {"display_name": "mask"}], ids=["shown", "hidden"])
@pytest.mark.parametrize("end", ["do not run", "declined", "timed out", "stopped"])
async def test_a_question_that_ends_with_nothing_sent_never_writes_the_name_down(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    end: str,
    masking: dict[str, str] | None,
) -> None:
    caplog.set_level(logging.DEBUG, logger="mcparr")
    person = {
        "do not run": Person(content={"decision": "Do not run"}),
        "declined": Person(action="decline", content={}),
        "timed out": Person(),
        "stopped": Hanging(),
    }[end]
    results: list[types.CallToolResult] = []
    kwargs: dict[str, Any] = {} if masking is None else {"masking": masking}
    async with served(tmp_path, monkeypatch, person, **kwargs) as (s, client, app):

        async def asked() -> None:
            results.append(await call(client))

        if end == "timed out":

            async def late() -> None:
                expire(s)

            person.meanwhile = late
        if isinstance(person, Hanging):
            async with anyio.create_task_group() as group:
                group.start_soon(asked)
                await person.arrived.wait()
                with anyio.fail_after(5):
                    s.rig.service.interrupt_calls()
                    await until(lambda: bool(results))
                    await s.rig.service.close_actions()
                person.answer()
        else:
            await asked()
        rows = s.rig.rows()
        written = json.dumps([rows, s.rig.db.recent_activity()], default=str)
    event = {
        "do not run": "declined",
        "declined": "declined",
        "timed out": "timed_out",
        "stopped": "cancelled",
    }[end]
    assert [row["event"] for row in rows] == ["asked", event]
    assert app.writes == []
    assert NAME_SHOWN not in written
    assert NAME_SHOWN not in caplog.text
    # The person read the name, unless the setting hides it, and then no answer holds it.
    assert (NAME_SHOWN in person.asked[0]) is (masking is None)
    if masking is not None:
        assert NAME_SHOWN not in text_of(results[0])


async def test_a_change_right_before_the_send_says_why_and_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = json.dumps({**MOVIE, "updatedAt": "2030-02-03T05:00:00.000Z"}).encode()
    async with served(tmp_path, monkeypatch, Person()) as (s, client, app):
        # The third read: the preview, the yes, then the one before the send.
        app.faults[(*GET, 3)] = answer(200, other)
        result = await call(client)
        (settled,) = [row for row in s.rig.rows() if row["event"] == "settled"]
    said = "The request changed since the preview, so MCParr does not decline it."
    assert f"Nothing was sent. {said}" in text_of(result)
    assert settled["detail"] == f"not sent: {said}"
    assert (settled["outcome"], app.writes) == ("failed", [])


async def test_a_request_deleted_while_the_person_is_asked_is_not_declined(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    held: list[FakeSeerr] = []

    async def deleted() -> None:
        # The first read is the preview's: every later one finds nothing.
        for count in (2, 3, 4):
            held[0].faults[(*GET, count)] = answer(404)

    person = Person(meanwhile=deleted)
    async with served(tmp_path, monkeypatch, person) as (_, client, app):
        held.append(app)
        result = await call(client)
    assert result.is_error
    assert "Seerr has no request with this request_id." in text_of(result)
    assert (len(person.asked), app.writes) == (1, [])


@pytest.mark.parametrize(
    ("name", "masking", "hidden"),
    [
        ("Sam @ Madeup", {"display_name": "mask", "email": "show"}, True),
        ("Sam @ Madeup", None, False),
        ("user@example.com", None, True),
        ("user@example.com", {"email": "show"}, False),
        ("user@example.com", {"email": "show", "display_name": "mask"}, True),
    ],
)
async def test_a_name_is_hidden_where_either_of_its_kinds_is(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    masking: dict[str, str] | None,
    hidden: bool,
) -> None:
    request = {**MOVIE, "requestedBy": {**ACCOUNT, "displayName": name}}
    person = Person()
    kwargs: dict[str, Any] = {} if masking is None else {"masking": masking}
    async with served(tmp_path, monkeypatch, person, request_=request, **kwargs) as (
        s,
        client,
        app,
    ):
        dry = await call(client, dry_run=True)
        await call(client)
        rows = json.dumps(s.rig.rows(), default=str)
    assert app.writes == [POST]
    assert (name not in text_of(dry)) is hidden
    # The question to a person hides what the preview hides, and nothing more (the name in the
    # form of an email address is shown where the settings show both of its kinds).
    assert (name not in person.asked[0]) is hidden
    assert name not in rows


@pytest.mark.parametrize("name", [str(TMDB_ID), "900603"])
async def test_a_hidden_name_that_would_hide_the_number_is_not_asked_about(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    request = {**MOVIE, "requestedBy": {**ACCOUNT, "displayName": name}}
    person = Person()
    async with served(
        tmp_path, monkeypatch, person, request_=request, masking={"display_name": "mask"}
    ) as (_, client, app):
        result = await call(client)
    assert result.is_error
    assert "would also hide other words" in text_of(result)
    assert (person.asked, app.writes) == ([], [])


@pytest.mark.parametrize(
    "name",
    [
        f"TMDB {TMDB_ID}",
        "Movie",
        "request",
        str(REQUEST_ID),
        "status",
        "pending",
        "declined",
        "2030",
        "UTC",
        "Asked",
        "by",
    ],
)
async def test_a_hidden_name_that_is_a_word_of_what_is_asked_is_not_asked_about(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Hidden beside the name, the word would tell it: nobody is asked."""
    request = {**MOVIE, "requestedBy": {**ACCOUNT, "displayName": name}}
    person = Person()
    async with served(
        tmp_path, monkeypatch, person, request_=request, masking={"display_name": "mask"}
    ) as (_, client, app):
        result = await call(client)
        dry = await call(client, dry_run=True)
    for one in (result, dry):
        assert one.is_error
        assert_refused_for_its_words(one)
    assert (person.asked, app.writes) == ([], [])


def assert_refused_for_its_words(result: types.CallToolResult) -> None:
    """The refusal is MCParr's own sentence, whole: a gap in it would tell the name."""
    said = text_of(result)
    assert (
        "The masking settings hide the requester's name, and that would also hide other words "
        "that say which request this is and what happens to it. MCParr does not decline it."
    ) in said
    assert "[REDACTED" not in said


@pytest.mark.parametrize("name", ["say", "not", "does"])
async def test_a_refusal_for_a_name_has_no_gap_that_tells_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """A word of the details of a request whose time Seerr does not say."""
    request = {**MOVIE, "createdAt": "soon", "requestedBy": {**ACCOUNT, "displayName": name}}
    person = Person()
    async with served(
        tmp_path, monkeypatch, person, request_=request, masking={"display_name": "mask"}
    ) as (_, client, app):
        result = await call(client)
        dry = await call(client, dry_run=True)
    for one in (result, dry):
        assert_refused_for_its_words(one)
    assert (person.asked, app.writes) == ([], [])


@pytest.mark.parametrize("name", ["no", "undo it", "title", "a watchlist", "for"])
async def test_a_hidden_name_hides_no_word_of_the_actions_own_sentences(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    request = {**MOVIE, "requestedBy": {**ACCOUNT, "displayName": name}}
    person = Person()
    meaning = action.meaning(Plan(target=Target("made-up", "Made up"), changes=(), facts={}))
    async with served(
        tmp_path, monkeypatch, person, request_=request, masking={"display_name": "mask"}
    ) as (_, client, app):
        dry = await call(client, dry_run=True)
        await call(client)
    (question,) = person.asked
    assert question.startswith("Decline the request for <<Movie, TMDB ")
    assert meaning in question
    assert meaning in text_of(dry)
    assert "<<Asked by [REDACTED]>>" in question
    assert app.writes == [POST]


@pytest.mark.parametrize(
    ("name", "masking"),
    [(str(TMDB_ID), None), ("no", {"display_name": "mask"})],
)
async def test_the_number_stays_where_the_name_cannot_hide_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    masking: dict[str, str] | None,
) -> None:
    request = {**MOVIE, "requestedBy": {**ACCOUNT, "displayName": name}}
    person = Person()
    kwargs: dict[str, Any] = {} if masking is None else {"masking": masking}
    async with served(tmp_path, monkeypatch, person, request_=request, **kwargs) as (
        _,
        client,
        app,
    ):
        await call(client)
    assert f"TMDB {TMDB_ID}" in person.asked[0]
    assert app.writes == [POST]


AUDIENCES_NAMED = {Audience.REQUESTER: ("person who asked", "channels")}


def test_a_meaning_that_names_who_is_told_names_each_of_them() -> None:
    """An action with ``meaning_names_audience`` leaves the question's "Who is told" out, so its
    own words have to say it."""
    named = [spec for spec in shipped.ACTIONS if spec.meaning_names_audience]
    assert DECLINE_REQUEST in named
    for spec in named:
        assert spec.meaning is not None
        assert spec.audience is not None
        words = spec.meaning(Plan(target=Target("made-up", "Made up"), changes=(), facts={}))
        assert not [one for one in AUDIENCES_NAMED[spec.audience] if one not in words]


async def test_a_lost_answer_reads_back_once_and_stays_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    held: list[FakeSeerr] = []

    async def lost(request: httpx.Request) -> httpx.Response:
        held[0].request["status"] = 3
        raise httpx.ReadError("fake: dropped", request=request)

    async with served(tmp_path, monkeypatch, Person()) as (s, client, app):
        held.append(app)
        app.faults[(*POST, 1)] = lost
        result = await call(client)
        (settled,) = [row for row in s.rig.rows() if row["event"] == "settled"]
    assert settled["outcome"] == "unknown"
    assert ">>declined<</>>." in text_of(result)
    assert "That does not show whether this change did it." in text_of(result)
    assert app.log[app.log.index(POST) :] == [POST, GET]


async def test_a_display_name_that_is_an_email_is_masked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    person = Person()
    request = {**MOVIE, "requestedBy": {**ACCOUNT, "displayName": "user@example.com"}}
    async with served(tmp_path, monkeypatch, person, request_=request) as (s, client, app):
        result = await call(client)
        all_said = everything(s, result, person)
    assert app.writes == [POST]
    assert "user@example.com" not in all_said


@pytest.mark.parametrize(
    "writes",
    [
        {**WRITES, "confirmers": {NAME: "model"}},
        {**WRITES, "notify_confirm": {INSTANCE: "model"}},
    ],
)
async def test_where_nobody_can_be_asked_nothing_is_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, writes: dict[str, Any]
) -> None:
    async with served(tmp_path, monkeypatch, None, writes=writes) as (_, client, app):
        result = await call(client)
    assert result.is_error
    assert NEEDS_PERSON in text_of(result)
    assert OWNER_MAY_DELEGATE not in text_of(result)
    assert app.writes == []


async def test_a_no_sends_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    person = Person(content={"decision": "Do not run"})
    async with served(tmp_path, monkeypatch, person) as (_, client, app):
        await call(client)
    assert (len(person.asked), app.writes) == (1, [])


@pytest.mark.parametrize(
    "change",
    [
        {"status": 2},
        {"status": 3},
        {"seasons": [{"seasonNumber": 1}]},
        {"updatedAt": "2030-02-03T05:00:00.000Z"},
        {"is4k": True},
        {"requestedBy": {**ACCOUNT, "displayName": "Another Madeup"}},
        {"requestedBy": {**ACCOUNT, "id": 5}},
    ],
)
async def test_a_request_that_changed_before_the_yes_is_not_declined(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: dict[str, Any]
) -> None:
    held: list[FakeSeerr] = []

    async def meanwhile() -> None:
        held[0].request.update(change)

    person = Person(meanwhile=meanwhile)
    async with served(tmp_path, monkeypatch, person, request_=SHOW) as (_, client, app):
        app.strict = False
        held.append(app)
        result = await call(client, media_type="tv")
    assert result.is_error, text_of(result)
    assert (len(person.asked), app.writes) == (1, [])


@pytest.mark.parametrize(
    ("status", "note"),
    [
        (403, "CSRF protection is on, which refuses an API key"),
        (409, "The request was not pending any more."),
    ],
)
async def test_a_refusal_says_what_it_may_mean_and_passes_no_body_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int, note: str
) -> None:
    person = Person()
    async with served(tmp_path, monkeypatch, person) as (s, client, app):
        app.faults[(*POST, 1)] = answer(status)
        result = await call(client)
        all_said = everything(s, result, person)
    assert result.is_error
    assert f"Seerr refused the change (HTTP {status})." in text_of(result)
    assert note in text_of(result)
    assert "Secret.stack" not in all_said
    assert app.writes == [POST]


async def test_a_404_is_journaled_as_an_error_that_says_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with served(tmp_path, monkeypatch, Person()) as (s, client, app):
        app.faults[(*POST, 1)] = answer(404)
        await call(client)
        (settled,) = [row for row in s.rig.rows() if row["event"] == "settled"]
    assert settled["outcome"] == "unknown"
    assert settled["detail"] == "the app answered with an error, which does not say what it did"


@pytest.mark.parametrize("fault", [answer(404), cut(httpx.ReadError), answer(500)])
async def test_an_unknown_outcome_shows_what_is_there_now(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: Fault
) -> None:
    person = Person()
    async with served(tmp_path, monkeypatch, person) as (s, client, app):
        app.faults[(*POST, 1)] = fault
        result = await call(client)
        (settled,) = [row for row in s.rig.rows() if row["event"] == "settled"]
    text = text_of(result)
    assert "MCParr cannot tell whether Seerr made the change" in text
    assert "Read back from Seerr: status is <<untrusted:seerr.value>>pending<</>>." in text
    assert settled["outcome"] == "unknown"
    assert "refused" not in str(settled)
    assert app.writes == [POST]


@pytest.mark.parametrize(
    ("name", "category"),
    [
        (NAME_SHOWN, masker.Category.DISPLAY_NAME),
        ("user@example.com", masker.Category.EMAIL),
        ("Sam @ Madeup", masker.Category.DISPLAY_NAME),
        (" ", None),
    ],
)
async def test_the_plan_declares_the_requesters_name(
    name: str, category: masker.Category | None
) -> None:
    request = {**MOVIE, "requestedBy": {**ACCOUNT, "displayName": name}}
    plan = await planned(FakeSeerr(request))
    kinds = [masker.Category.DISPLAY_NAME] if category is not None else []
    if category is masker.Category.EMAIL:
        kinds.append(category)
    assert plan.declared == tuple(masker.Literal(name, kind) for kind in kinds)


@pytest.mark.parametrize("cap", [1, "many"], ids=["one", "unreadable"])
async def test_the_cap_on_items_does_not_count_the_lines_of_detail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cap: object
) -> None:
    person = Person("decline")
    writes = {**WRITES, "limits": {"bulk_max": cap}}
    async with served(tmp_path, monkeypatch, person, writes=writes) as (_, client, app):
        result = await call(client)
    assert "Refused by a limit" not in text_of(result), text_of(result)
    assert len(person.asked) == 1
    assert app.writes == []


@pytest.mark.parametrize("display_name", ["show", "mask"])
def test_a_text_for_the_assistant_shows_only_what_the_settings_show(display_name: str) -> None:
    """A name in the form of an address, under ``email: show``: shown where its other kind is
    shown too. A credential in the same form stays hidden, and MCParr's records hide both."""
    name, key = "user@example.com", "other@example.com"
    offered = {"seerr": frozenset({ValueKind.EMAIL, ValueKind.DISPLAY_NAME})}
    kinds = {ValueKind.EMAIL} | ({ValueKind.DISPLAY_NAME} if display_name == "show" else set())
    policy = MaskPolicy(shown={"seerr": frozenset(kinds)}, offered=offered)
    literals = [
        masker.Literal(name, masker.Category.DISPLAY_NAME),
        masker.Literal(name, masker.Category.EMAIL),
        masker.Literal(key, masker.Category.CREDENTIAL),
    ]
    with masker.declaring(), shown.calling(policy, "seerr"):
        masker.declare_for_call(literals)
        said = _for_assistant(f"Asked by {name} with {key}")
        kept = _for_record(f"Asked by {name} with {key}")
        # An address that is not the name, but holds it: shown as an address only where the
        # name may be shown too.
        masker.declare_for_call([masker.Literal("madeupname", masker.Category.DISPLAY_NAME)])
        beside = _for_assistant("Write to madeupname@example.org")
        # A sentence of MCParr's own is not searched for what an app gave.
        own = _masked("Write to madeupname@example.org", lines=False, assistant=True, own=True)
    assert (name in said) is (display_name == "show")
    assert key not in said
    assert name not in kept
    assert key not in kept
    assert ("madeupname" in beside) is (display_name == "show")
    assert own == "Write to madeupname@example.org"


async def test_a_hidden_name_that_is_too_long_to_show_is_asked_about(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It is not in the line, so there is nothing to hide there and nothing to tell it by."""
    request = {**MOVIE, "requestedBy": {**ACCOUNT, "displayName": "n" * 201}}
    person = Person()
    async with served(
        tmp_path, monkeypatch, person, request_=request, masking={"display_name": "mask"}
    ) as (_, client, app):
        await call(client)
    assert "whose name is too long to show" in person.asked[0]
    assert app.writes == [POST]

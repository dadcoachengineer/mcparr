"""Asking a person through the client, in both protocol eras."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import httpx
import mcp_types as types
import pytest
from mcp.server import request_state
from mcp.server.session import ServerSession
from mcp.shared.exceptions import MCPError, NoBackChannelError
from sse_starlette import EventSourceResponse
from starlette.requests import HTTPConnection

from mcparr.service import McpService, _call_token
from mcparr.tokens import set_token_tier
from mcparr.writes import elicit
from mcparr.writes.classes import Tier
from mcparr.writes.confirm import LOOK_IF_ANSWERED
from mcparr.writes.elicit import (
    ASKING_FAILED,
    BAD_ANSWER,
    CANCELLED,
    CLOSED,
    DECLINED,
    NEEDS_PERSON,
    NO_CHOICE,
    NO_FIT,
    NOT_RUN,
    TIMED_OUT,
    TOO_FAST,
    Approved,
    Event,
    Pending,
    PersonSettings,
    Refused,
    Veto,
)
from mcparr.writes.token import INVALID, NOTHING_SENT, Expired, PreviewStore
from writes.elicit_rig import (
    ACTION,
    DONE,
    Person,
    Rig,
    Running,
    declare,
    running,
    text_of,
)
from writes.waiting import says_a_question_waits

pytestmark = pytest.mark.anyio

ERAS = ["legacy", "auto"]
MODERN = "2026-07-28"
RUN = types.ElicitResult(action="accept", content={"decision": "Run"})
FORM = types.ElicitationCapability(form=types.FormElicitationCapability())
URL_ONLY = types.ElicitationCapability(url=types.UrlElicitationCapability())

# A call that carried an answer also says where to look: an earlier answer may have been a yes.
ENDED_ANSWERED = f"{ACTION}: {NO_FIT} {LOOK_IF_ANSWERED}"


@pytest.fixture
async def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Running]:
    async with running(tmp_path, monkeypatch) as r:
        yield r


def nothing_sent(rig: Running, *, reads: int = 1) -> None:
    assert (rig.app.reads, rig.app.writes) == (reads, 0)


# --- the table of answers ------------------------------------------------------------------


@pytest.mark.parametrize("mode", ERAS)
async def test_a_yes_after_the_floor_sends_the_change_once(rig: Running, mode: str) -> None:
    person = Person(rig.clock)
    async with rig.client(mode, person) as c:
        token = await rig.preview(c)
        assert text_of(await rig.confirm(c, token)) == DONE
        assert text_of(await rig.confirm(c, token)) == DONE
    assert (rig.app.reads, rig.app.writes) == (2, 1)
    [asked] = person.asked
    assert asked.message.startswith("Set a flag: <<A made-up series>> in Fakearr (main)?")
    assert "id <<tvdb:1>>." in asked.message
    assert asked.requested_schema == {
        "type": "object",
        "properties": {
            "decision": {"type": "string", "title": "Decision", "enum": ["Do not run", "Run"]}
        },
    }
    assert rig.service.answers[-1] == Approved(3000, mode == "legacy")
    assert (rig.service.versions[-1] == MODERN) == (mode == "auto")


ANSWERS = [
    ("decline", None, 3.0, Event.DECLINED, None, True, DECLINED),
    ("decline", {"decision": "Run"}, 3.0, Event.DECLINED, None, True, DECLINED),
    ("cancel", None, 3.0, Event.CANCELLED, None, False, CANCELLED),
    ("cancel", {"decision": "Run"}, 3.0, Event.CANCELLED, None, False, CANCELLED),
    ("accept", {"decision": "Do not run"}, 3.0, Event.DECLINED, None, True, NOT_RUN),
    ("accept", {}, 3.0, Event.DECLINED, None, True, NO_CHOICE),
    ("accept", None, 3.0, Event.DECLINED, None, True, NO_CHOICE),
    ("accept", {"decision": "Run"}, 0.05, Event.REFUSED, "too_fast", True, TOO_FAST),
    ("accept", {"decision": "Run"}, 1.499, Event.REFUSED, "too_fast", True, TOO_FAST),
    ("accept", {"decision": "run"}, 3.0, Event.REFUSED, "bad_answer", True, BAD_ANSWER),
    ("accept", {"decision": True}, 3.0, Event.REFUSED, "bad_answer", True, BAD_ANSWER),
    ("accept", {"decision": "Run", "x": 1}, 3.0, Event.REFUSED, "bad_answer", True, BAD_ANSWER),
    ("accept", {"confirm": True}, 3.0, Event.REFUSED, "bad_answer", True, BAD_ANSWER),
]


@pytest.mark.parametrize("mode", ERAS)
@pytest.mark.parametrize(
    ("given", "content", "seconds", "event", "reason", "breaker", "message"), ANSWERS
)
async def test_every_other_answer_sends_nothing_and_uses_the_preview_up(
    rig: Running,
    mode: str,
    given: str,
    content: dict[str, Any] | None,
    seconds: float,
    event: Event,
    reason: str | None,
    breaker: bool,
    message: str,
) -> None:
    person = Person(rig.clock, given, content, seconds)
    async with rig.client(mode, person) as c:
        token = await rig.preview(c)
        result = await rig.confirm(c, token)
        assert (result.is_error, text_of(result)) == (True, message)
        assert text_of(await rig.confirm(c, token)) == message
    nothing_sent(rig)
    assert len(person.asked) == 1
    answer = rig.service.answers[-1]
    assert isinstance(answer, Refused)
    assert (answer.event, answer.reason, answer.breaker) == (event, reason, breaker)


@pytest.mark.parametrize("mode", ERAS)
async def test_a_yes_exactly_at_the_floor_is_taken(rig: Running, mode: str) -> None:
    async with rig.client(mode, Person(rig.clock, seconds=1.5)) as c:
        assert text_of(await rig.confirm(c, await rig.preview(c))) == DONE
    assert rig.app.writes == 1


# --- who can be asked ------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ERAS)
@pytest.mark.parametrize("declared", ["nothing", "url only"])
async def test_a_client_that_cannot_ask_is_refused_before_any_read(
    rig: Running, monkeypatch: pytest.MonkeyPatch, mode: str, declared: str
) -> None:
    person = None
    if declared == "url only":
        declare(monkeypatch, URL_ONLY)
        person = Person(rig.clock)
    async with rig.client(mode, person) as c:
        result = await c.call_tool(ACTION, {})
    assert text_of(result) == NEEDS_PERSON
    nothing_sent(rig, reads=0)


@pytest.mark.parametrize("mode", ERAS)
async def test_an_empty_capability_means_a_form(
    rig: Running, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    declare(monkeypatch, types.ElicitationCapability())
    async with rig.client(mode, Person(rig.clock)) as c:
        assert text_of(await rig.confirm(c, await rig.preview(c))) == DONE


@pytest.mark.parametrize("name", ["claude-code", "Scripted", "script"])
async def test_a_handshake_client_that_the_owner_did_not_name_cannot_ask(
    rig: Running, name: str
) -> None:
    person = Person(rig.clock)
    async with rig.client("legacy", person, name=name) as c:
        assert text_of(await c.call_tool(ACTION, {})) == NEEDS_PERSON
    nothing_sent(rig, reads=0)
    async with rig.client("auto", person, name=name) as c:
        assert text_of(await rig.confirm(c, await rig.preview(c))) == DONE


def test_no_handshake_client_is_named_by_default() -> None:
    settings = PersonSettings()
    assert settings.person_clients == frozenset()
    assert (settings.elicit_seconds, settings.min_person_ms) == (90, 1500)


@pytest.mark.parametrize(
    "bad",
    [
        {"elicit_seconds": 9},
        {"elicit_seconds": 301},
        {"elicit_seconds": 90.0},
        {"min_person_ms": -1},
        {"min_person_ms": 0},
        {"min_person_ms": 499},
        {"min_person_ms": True},
        {"person_clients": "scripted"},
        {"person_clients": ["scripted"]},
        {"person_clients": frozenset({1})},
    ],
)
def test_a_setting_out_of_bounds_is_refused(bad: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match=r"elicit_seconds|min_person_ms|person_clients"):
        PersonSettings(**bad)


def test_a_request_that_cannot_be_read_cannot_ask() -> None:
    class Unreadable:
        @property
        def session(self) -> Any:
            raise RuntimeError("no")

    assert elicit.can_ask(Unreadable()) is False  # type: ignore[arg-type]


@pytest.mark.parametrize("declared", ["nothing", "url only"])
async def test_the_client_is_tested_again_by_the_call_that_confirms(
    rig: Running, monkeypatch: pytest.MonkeyPatch, declared: str
) -> None:
    """A second client with the same token and name, which the preview cannot tell apart."""
    person = Person(rig.clock)
    async with rig.client("auto", person) as c:
        token = await rig.preview(c)
    if declared == "url only":
        declare(monkeypatch, URL_ONLY)
    async with rig.client("auto", person if declared == "url only" else None) as c:
        assert text_of(await rig.confirm(c, token)) == NEEDS_PERSON
    nothing_sent(rig)
    assert person.asked == []
    assert rig.service.answers[-1] == Refused(Event.REFUSED, "no_form", NEEDS_PERSON, False)


async def test_an_answer_from_a_client_that_lost_the_form_is_not_read(
    rig: Running, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing was judged, so the question stays open for a client that can ask."""
    person = Person(rig.clock)
    async with rig.client("auto", person) as c:
        token = await rig.preview(c)
        first = await rig.round(c, token)
        assert isinstance(first, types.InputRequiredResult)
    rig.clock.now += 3
    with monkeypatch.context() as patch:
        declare(patch, URL_ONLY)
        async with rig.client("auto", person) as c:
            result = await rig.round(c, token, {"confirm": RUN}, first.request_state)
    assert isinstance(result, types.CallToolResult)
    assert text_of(result) == NEEDS_PERSON
    nothing_sent(rig)
    assert rig.service.answers[-1] == Refused(
        Event.REFUSED, "no_form", NEEDS_PERSON, False, parked=True
    )
    async with rig.client("auto", person) as c:
        assert said(await rig.round(c, token, {"confirm": RUN}, first.request_state)) == DONE


async def test_a_question_that_cannot_be_sent_again_for_now_stays_open(rig: Running) -> None:
    good = rig.service.server.middleware[-1]
    async with rig.client("auto", Person(rig.clock)) as c:
        token, state = await ask(rig, c)
        rig.service.server.middleware[-1] = new_seal(rig, caller=lambda ctx: None)
        assert said(await rig.round(c, token)) == ASKING_FAILED
        nothing_sent(rig)
        rig.service.server.middleware[-1] = good
        assert said(await rig.round(c, token, {"confirm": RUN}, state)) == DONE


async def test_a_handshake_call_leaves_a_question_of_2026_07_28_open() -> None:
    parked: list[str] = []
    turn = SimpleNamespace(prompt="asked earlier", park=lambda: parked.append("parked"))
    ctx = SimpleNamespace(
        session=SimpleNamespace(
            protocol_version="2025-11-25",
            client_capabilities=types.ClientCapabilities(elicitation=types.ElicitationCapability()),
            client_params=SimpleNamespace(client_info=SimpleNamespace(name="scripted")),
            can_send_request=True,
        ),
        request=HTTPConnection({"type": "http", "headers": [(b"mcp-session-id", b"x")]}),
    )
    answer = await elicit.PersonAsker().ask(
        ctx,  # type: ignore[arg-type]
        types.CallToolRequestParams(name=ACTION),
        turn,  # type: ignore[arg-type]
        "a question",
        PersonSettings(person_clients=frozenset({"scripted"})),
    )
    assert answer == Refused(Event.REFUSED, "elicit_error", ASKING_FAILED, False, parked=True)
    assert parked == ["parked"]


@pytest.mark.parametrize(("mode", "other"), [("legacy", {}), ("auto", {"name": "another"})])
@pytest.mark.parametrize("change", ["client", "token"])
async def test_another_session_client_or_token_cannot_confirm(
    rig: Running, mode: str, other: dict[str, str], change: str
) -> None:
    """In the handshake era a second connection is another session, whatever its name."""
    person = Person(rig.clock)
    async with rig.client(mode, person) as c:
        token = await rig.preview(c)
        second: dict[str, str] = other if change == "client" else {"token": "phone"}
        async with rig.client(mode, person, **second) as d:
            assert text_of(await rig.confirm(d, token)) == INVALID
    nothing_sent(rig)
    assert person.asked == []


# --- the handshake era: the wait inside the call ---------------------------------------------


async def test_no_answer_in_time_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits: list[tuple[float, anyio.CancelScope]] = []

    def wait(seconds: float) -> anyio.CancelScope:
        waits.append((seconds, anyio.CancelScope()))
        return waits[-1][1]

    async with running(tmp_path, monkeypatch, wait=wait) as rig:

        async def silent(context: Any, params: Any) -> Any:
            waits[-1][1].cancel()  # the time is up
            await anyio.sleep_forever()

        async with rig.client("legacy", silent) as c:
            token = await rig.preview(c)
            assert text_of(await rig.confirm(c, token)) == TIMED_OUT
        nothing_sent(rig)
    assert [seconds for seconds, _ in waits] == [90.0]
    answer = rig.service.answers[-1]
    assert isinstance(answer, Refused)
    assert (answer.event, answer.breaker, answer.shown) == (Event.TIMED_OUT, False, True)


async def test_the_wait_ends_before_the_preview_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits: list[float] = []

    def wait(seconds: float) -> anyio.CancelScope:
        waits.append(seconds)
        return anyio.CancelScope()

    async with running(tmp_path, monkeypatch, wait=wait) as rig:
        person = Person(rig.clock)
        async with rig.client("legacy", person) as c:
            token = await rig.preview(c)
            rig.clock.now += 250  # 50 of the preview's 300 seconds are left
            assert text_of(await rig.confirm(c, token)) == DONE
            late = await rig.preview(c)
            rig.clock.now += 299.5
            assert text_of(await rig.confirm(c, late)) == TIMED_OUT
    assert waits == [49.0]
    assert len(person.asked) == 1


@pytest.mark.parametrize("given", ["accept", "decline", "cancel"])
async def test_an_answer_that_comes_after_the_preview_ended_is_left_to_the_sweep(
    rig: Running, given: str
) -> None:
    person = Person(rig.clock, given, seconds=301)
    async with rig.client("legacy", person) as c:
        token = await rig.preview(c)
        assert text_of(await rig.confirm(c, token)) == INVALID
    nothing_sent(rig)
    expired: list[Expired] = []
    rig.service.store.sweep(expired.append)
    rig.service.store.sweep(expired.append)
    assert [(e.tool, e.target) for e in expired] == [(ACTION, "tvdb:1")]


@pytest.mark.parametrize("failure", [NoBackChannelError("elicitation/create"), RuntimeError("x")])
async def test_a_question_that_cannot_be_asked_sends_nothing(
    rig: Running, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    async def broken(self: ServerSession, *args: Any, **kwargs: Any) -> Any:
        raise failure

    monkeypatch.setattr(ServerSession, "elicit_form", broken)
    async with rig.client("legacy", Person(rig.clock)) as c:
        token = await rig.preview(c)
        assert text_of(await rig.confirm(c, token)) == ASKING_FAILED
    nothing_sent(rig)
    assert rig.service.answers[-1] == Refused(
        Event.REFUSED, "elicit_error", ASKING_FAILED, False, True
    )


async def test_a_client_that_answers_with_an_error_sends_nothing(rig: Running) -> None:
    async def refuses(context: Any, params: Any) -> Any:
        return types.ErrorData(code=-32603, message="no")

    async with rig.client("legacy", refuses) as c:
        token = await rig.preview(c)
        assert text_of(await rig.confirm(c, token)) == ASKING_FAILED
    nothing_sent(rig)


async def test_an_answer_that_is_not_an_answer_sends_nothing(
    rig: Running, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def garbled(self: ServerSession, *args: Any, **kwargs: Any) -> Any:
        types.ElicitResult.model_validate({"action": "maybe"})

    monkeypatch.setattr(ServerSession, "elicit_form", garbled)
    async with rig.client("legacy", Person(rig.clock)) as c:
        token = await rig.preview(c)
        assert text_of(await rig.confirm(c, token)) == BAD_ANSWER
    nothing_sent(rig)


# --- the handshake era on the wire: the ping, and a client that goes away --------------------


class Wire:
    """A handshake client written out by hand, to read the stream as it comes."""

    def __init__(self, rig: Running) -> None:
        self.rig = rig
        self.http = httpx.AsyncClient(timeout=30)
        self.headers = {
            "authorization": f"Bearer {rig.tokens['laptop']}",
            "accept": "application/json, text/event-stream",
            "content-type": "application/json",
        }
        self.number = 0

    async def post(self, body: dict[str, Any]) -> httpx.Response:
        return await self.http.post(self.rig.url, json=body, headers=self.headers)

    async def start(self) -> None:
        first = await self.post(
            {
                "jsonrpc": "2.0",
                "id": 0,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {"elicitation": {"form": {}}},
                    "clientInfo": {"name": "scripted", "version": "1"},
                },
            }
        )
        self.headers["mcp-session-id"] = first.headers["mcp-session-id"]
        await self.post({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def call(self, arguments: dict[str, Any]) -> dict[str, Any]:
        self.number += 1
        return {
            "jsonrpc": "2.0",
            "id": self.number,
            "method": "tools/call",
            "params": {"name": ACTION, "arguments": arguments},
        }

    async def preview(self) -> str:
        response = await self.post(self.call({}))
        return str(_events(response.text)[-1]["result"]["content"][0]["text"])

    async def answer(self, question: dict[str, Any]) -> httpx.Response:
        self.rig.clock.now += 3
        result = {"action": "accept", "content": {"decision": "Run"}}
        return await self.post({"jsonrpc": "2.0", "id": question["id"], "result": result})


def _events(stream: str) -> list[dict[str, Any]]:
    return [
        json.loads(line[5:])
        for line in stream.splitlines()
        if line.startswith("data:") and line[5:].strip()
    ]


async def _question(lines: AsyncIterator[str]) -> dict[str, Any]:
    async for line in lines:
        if line.startswith("data:") and "elicitation/create" in line:
            return dict(json.loads(line[5:]))
    raise AssertionError("no question came")


async def test_a_waiting_call_is_pinged_well_before_a_proxy_would_cut_it(
    rig: Running, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert EventSourceResponse.DEFAULT_PING_INTERVAL <= 30  # a reverse proxy cuts silence at 90
    monkeypatch.setattr(EventSourceResponse, "DEFAULT_PING_INTERVAL", 0.02)
    wire = Wire(rig)
    async with wire.http:
        await wire.start()
        token = await wire.preview()
        body = wire.call({"confirm_token": token})
        with anyio.fail_after(10):
            async with wire.http.stream("POST", rig.url, json=body, headers=wire.headers) as stream:
                lines = stream.aiter_lines()
                question = await _question(lines)
                pings = 0
                async for line in lines:
                    pings += line.startswith(": ping")
                    if pings == 2:
                        break
                await wire.answer(question)
                async for line in lines:
                    if line.startswith("data:") and '"result"' in line:
                        assert DONE in line
                        break
    assert rig.app.writes == 1


async def test_a_yes_for_a_call_whose_client_went_away_sends_nothing(rig: Running) -> None:
    wire = Wire(rig)
    async with wire.http:
        await wire.start()
        token = await wire.preview()
        body = wire.call({"confirm_token": token})
        with anyio.fail_after(10):
            async with wire.http.stream("POST", rig.url, json=body, headers=wire.headers) as stream:
                question = await _question(stream.aiter_lines())
            await wire.answer(question)
            while not rig.service.answers:
                await anyio.sleep(0.005)
    nothing_sent(rig)
    assert rig.service.answers[-1] == Refused(
        Event.REFUSED, "elicit_error", ASKING_FAILED, False, True
    )


# --- 2026-07-28: the question and the answer in two calls ------------------------------------


async def ask(rig: Running, c: Any) -> tuple[str, str]:
    """A preview and the first leg of its confirmation: the token and the sealed state."""
    token = await rig.preview(c)
    first = await rig.round(c, token)
    assert isinstance(first, types.InputRequiredResult)
    assert first.request_state
    rig.clock.now += 3
    return token, first.request_state


def said(result: types.CallToolResult | types.InputRequiredResult) -> str:
    assert isinstance(result, types.CallToolResult), result
    return text_of(result)


async def test_the_state_is_sealed_and_the_answer_is_read_only_with_it(rig: Running) -> None:
    async with rig.client("auto", Person(rig.clock)) as c:
        token, state = await ask(rig, c)
        answer = rig.service.answers[-1]
        assert isinstance(answer, Pending)
        assert answer.shown
        preview_id = answer.result.request_state
        assert preview_id is not None
        assert state.startswith("v1.")
        assert preview_id not in state
        assert said(await rig.round(c, token, {"confirm": RUN}, state)) == DONE
    assert rig.app.writes == 1


@pytest.mark.parametrize("case", ["another token", "altered", "plain", "restarted"])
async def test_a_state_that_does_not_pass_answers_that_the_preview_ended(
    rig: Running, case: str
) -> None:
    person = Person(rig.clock)
    async with rig.client("auto", person) as c:
        token, state = await ask(rig, c)
        if case == "altered":
            state = state[:-4] + ("AAAA" if state[-4:] != "AAAA" else "BBBB")
        if case == "plain":
            state = str(rig.service.answers[-1].result.request_state)  # type: ignore[attr-defined]
        if case == "restarted":
            rig.service.server.middleware[-1] = new_seal(rig)
        who = "phone" if case == "another token" else "laptop"
        async with rig.client("auto", person, token=who) as d:
            result = await rig.round(d, token, {"confirm": RUN}, state)
    assert isinstance(result, types.CallToolResult)
    assert result.is_error
    assert text_of(result) == ENDED_ANSWERED
    nothing_sent(rig)


async def test_the_state_is_bound_to_the_token_and_not_only_to_the_preview(
    rig: Running,
) -> None:
    """With the store's own check out of the way: the seal alone refuses another token's call."""
    async with rig.client("auto", Person(rig.clock)) as c:
        token, state = await ask(rig, c)
    calls = len(rig.service.versions)
    async with rig.client("auto", Person(rig.clock), token="phone") as d:
        assert said(await rig.round(d, token, {"confirm": RUN}, state)) == ENDED_ANSWERED
    assert len(rig.service.versions) == calls  # the handler never ran


async def test_the_state_lives_as_long_as_the_preview_and_not_longer(
    rig: Running, monkeypatch: pytest.MonkeyPatch
) -> None:
    wall = [1_000_000.0]
    monkeypatch.setattr(request_state, "time", SimpleNamespace(time=lambda: wall[0]))
    async with rig.client("auto", Person(rig.clock)) as c:
        token, state = await ask(rig, c)
        wall[0] += 301  # past 300, well short of the SDK's own 600
        result = await rig.round(c, token, {"confirm": RUN}, state)
        assert said(result) == ENDED_ANSWERED
        wall[0] -= 2
        assert said(await rig.round(c, token, {"confirm": RUN}, state)) == DONE


@pytest.mark.parametrize("why", ["no token", "the codec fails"])
async def test_a_question_whose_state_cannot_be_sealed_parks_nothing(
    rig: Running, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    good = rig.service.server.middleware[-1]
    broken = new_seal(rig, caller=(lambda ctx: None) if why == "no token" else None)
    if why == "the codec fails":

        def fail(payload: bytes) -> str:
            raise RuntimeError("x")

        monkeypatch.setattr(broken._security.codec, "seal", fail)
    rig.service.server.middleware[-1] = broken
    async with rig.client("auto", Person(rig.clock)) as c:
        token = await rig.preview(c)
        assert said(await rig.round(c, token)) == ASKING_FAILED
        assert said(await rig.round(c, token)) == ASKING_FAILED
        rig.service.server.middleware[-1] = good
        other = await rig.preview(c)  # nothing is left open for this caller
        assert isinstance(await rig.round(c, other), types.InputRequiredResult)
    assert rig.app.writes == 0


async def test_an_answer_sent_before_any_question_is_not_read(rig: Running) -> None:
    async with rig.client("auto", Person(rig.clock)) as c:
        token = await rig.preview(c)
        rig.clock.now += 10
        result = await rig.round(c, token, {"confirm": RUN})
    assert isinstance(result, types.InputRequiredResult)
    nothing_sent(rig)


@pytest.mark.parametrize(
    "responses",
    [
        {"other": RUN},
        {"confirm": RUN, "other": RUN},
        {},
        {"confirm": types.ListRootsResult(roots=[])},
    ],
)
async def test_answers_of_the_wrong_shape_send_nothing(
    rig: Running, responses: types.InputResponses
) -> None:
    async with rig.client("auto", Person(rig.clock)) as c:
        token, state = await ask(rig, c)
        assert said(await rig.round(c, token, responses, state)) == BAD_ANSWER
    nothing_sent(rig)


@pytest.mark.parametrize("state", [None, "0" * 32])
async def test_an_answer_that_does_not_name_its_preview_sends_nothing(
    rig: Running, state: str | None
) -> None:
    """Without the seal, to reach the asker's own check."""
    async with rig.client("auto", Person(rig.clock)) as c:
        token, _ = await ask(rig, c)
        del rig.service.server.middleware[-1]
        assert said(await rig.round(c, token, {"confirm": RUN}, state)) == BAD_ANSWER
    nothing_sent(rig)


async def test_an_answer_to_a_question_this_asker_did_not_send_is_not_taken(
    rig: Running,
) -> None:
    async with rig.client("auto", Person(rig.clock)) as c:
        token, state = await ask(rig, c)
        rig.service.asker = elicit.PersonAsker(clock=rig.clock)
        assert said(await rig.round(c, token, {"confirm": RUN}, state)) == ASKING_FAILED
    nothing_sent(rig)


async def test_the_same_question_again_is_not_a_new_one_and_one_is_open_at_a_time(
    rig: Running,
) -> None:
    async with rig.client("auto", Person(rig.clock)) as c:
        token, state = await ask(rig, c)
        again = await rig.round(c, token, state=state)
        assert isinstance(again, types.InputRequiredResult)
        first, second = rig.service.answers[0], rig.service.answers[1]
        assert isinstance(first, Pending)
        assert isinstance(second, Pending)
        assert (first.shown, second.shown) == (True, False)
        assert again.input_requests == first.result.input_requests

        other = await rig.preview(c)
        assert says_a_question_waits(said(await rig.round(c, other)))
        # The floor runs from the question the client got last.
        rig.clock.now += 1
        assert said(await rig.round(c, token, {"confirm": RUN}, again.request_state)) == TOO_FAST
        # The second preview was not used up.
        assert isinstance(await rig.round(c, other), types.InputRequiredResult)
    assert rig.app.writes == 0


async def test_a_second_call_that_never_comes_is_recorded_once_by_the_sweep(
    rig: Running,
) -> None:
    async with rig.client("auto", Person(rig.clock)) as c:
        token, state = await ask(rig, c)
        expired: list[Expired] = []
        rounds = 0

        async def sleep(seconds: float) -> None:
            nonlocal rounds
            rounds += 1
            rig.clock.now += 100
            if rounds == 6:
                scope.cancel()
                await anyio.lowlevel.checkpoint()

        with anyio.CancelScope() as scope:
            await elicit.run_sweeper(rig.service.store, expired.append, sleep=sleep)
        assert [(e.tool, e.instance, e.target) for e in expired] == [(ACTION, "main", "tvdb:1")]
        assert said(await rig.round(c, token, {"confirm": RUN}, state)) == INVALID
    nothing_sent(rig)


async def test_the_sweeper_goes_on_when_a_sweep_fails() -> None:
    swept: list[int] = []

    class Failing:
        def sweep(self, on_expired: Any) -> None:
            swept.append(1)
            raise RuntimeError("x")

    async def sleep(seconds: float) -> None:
        assert seconds == 1.0
        if len(swept) == 3:
            scope.cancel()
            await anyio.lowlevel.checkpoint()

    with anyio.CancelScope() as scope:
        await elicit.run_sweeper(Failing(), lambda e: None, sleep=sleep)  # type: ignore[arg-type]
    assert len(swept) == 3


async def test_a_preview_of_more_than_five_minutes_seals_its_state_as_long(
    rig: Running, monkeypatch: pytest.MonkeyPatch
) -> None:
    wall = [1_000_000.0]
    monkeypatch.setattr(request_state, "time", SimpleNamespace(time=lambda: wall[0]))
    rig.service.store = PreviewStore(preview_seconds=1200, clock=rig.clock)
    rig.service.preview_seconds = 1200  # the seal asks the service each time
    async with rig.client("auto", Person(rig.clock)) as c:
        token, state = await ask(rig, c)
        wall[0] += 1199
        rig.clock.now += 1100
        assert said(await rig.round(c, token, {"confirm": RUN}, state)) == DONE


# --- a state that is refused, and an action that is not offered ------------------------------


def new_seal(rig: Running, *, caller: Any = None) -> elicit.StateSeal:
    """The seal the service builds, with a key of its own."""
    return elicit.StateSeal(
        {ACTION},
        caller or (lambda ctx: _call_token(ctx)[0]),
        offered=rig.service._action_offered,
        preview_seconds=rig.service._preview_seconds,
    )


UNKNOWN = "fakearr_set_flab"  # as long as the action's name


def newest(rig: Running) -> dict[str, Any]:
    """The last row of Activity, without what differs by the moment."""
    row = dict(vars(rig.setup.db.recent_activity()[0]))
    del row["time"], row["duration_ms"]
    return row


@pytest.mark.filterwarnings("ignore:Pydantic serializer warnings")  # the state that is no text
@pytest.mark.parametrize("state_kind", ["good", "bad", "foreign", "none", "no text"])
async def test_a_hidden_action_is_answered_and_recorded_as_an_unknown_name(
    rig: Running, state_kind: str
) -> None:
    async with rig.client("auto", Person(rig.clock), token="phone") as phone:
        token, good = await ask(rig, phone)
    async with rig.client("auto", Person(rig.clock)) as laptop:
        _, foreign = await ask(rig, laptop)
    state: Any = {"good": good, "bad": "v1.junk", "foreign": foreign}.get(state_kind)
    rig.service.hidden = {"phone"}
    seen: list[tuple[object, ...]] = []
    async with rig.client("auto", Person(rig.clock), token="phone") as phone:
        for name in (ACTION, UNKNOWN):
            params: dict[str, Any] = {"confirm_token": token}
            if state_kind == "no text":
                request = types.CallToolRequest(
                    params=types.CallToolRequestParams(name=name, arguments=params)
                )
                request.params.request_state = 3  # type: ignore[assignment]
                with pytest.raises(MCPError) as raised:
                    await phone.session.send_request(request, types.CallToolResult)
                seen.append((raised.value.error.code, raised.value.error.message))
                continue
            result = await phone.session.call_tool(
                name,
                params,
                input_responses={"confirm": RUN},
                request_state=state,
                allow_input_required=True,
            )
            row = newest(rig)
            assert (row.pop("tool"), row["outcome"]) == (name, "refused")
            text = said(result).replace(name, "NAME")
            assert isinstance(result, types.CallToolResult)
            seen.append((text, result.is_error, row))
    assert seen[0] == seen[1]
    nothing_sent(rig, reads=2)


@pytest.mark.parametrize("state_kind", ["bad", "foreign", "expired"])
async def test_a_refused_state_is_recorded_like_any_refused_call(
    rig: Running, monkeypatch: pytest.MonkeyPatch, state_kind: str
) -> None:
    wall = [1_000_000.0]
    monkeypatch.setattr(request_state, "time", SimpleNamespace(time=lambda: wall[0]))
    async with rig.client("auto", Person(rig.clock), token="phone") as phone:
        _, foreign = await ask(rig, phone)
    async with rig.client("auto", Person(rig.clock)) as c:
        token, good = await ask(rig, c)
        if state_kind == "expired":
            wall[0] += 301
        state = {"bad": "v1.junk", "foreign": foreign, "expired": good}[state_kind]
        assert said(await rig.round(c, token, {"confirm": RUN}, state)) == ENDED_ANSWERED
    row = rig.setup.db.recent_activity()[0]
    assert (row.tool, row.outcome, row.reason) == (ACTION, "refused", "refused")
    assert (row.token_name, row.transport) == ("laptop", "http")
    nothing_sent(rig, reads=2)


async def test_the_mark_of_a_refused_state_ends_with_its_call(rig: Running) -> None:
    async with rig.client("auto", Person(rig.clock)) as c:
        token, state = await ask(rig, c)
        assert said(await rig.round(c, token, {"confirm": RUN}, "v1.junk")) == ENDED_ANSWERED
        assert not elicit.state_refused()
        assert said(await rig.round(c, token, {"confirm": RUN}, state)) == DONE


async def test_an_offer_that_cannot_be_told_is_no_offer(rig: Running) -> None:
    def broken(ctx: Any, name: str) -> bool:
        raise RuntimeError("x")

    rig.service.server.middleware[-1] = elicit.StateSeal(
        {ACTION},
        lambda ctx: _call_token(ctx)[0],
        offered=broken,
        preview_seconds=lambda: 300,
    )
    async with rig.client("auto", Person(rig.clock)) as c:
        token = await rig.preview(c)
        # The state goes off unread, and nothing is asked: there is nothing to seal with.
        assert said(await rig.round(c, token, state="v1.junk")) == ASKING_FAILED
    assert rig.app.writes == 0


def stub(
    *,
    version: str = MODERN,
    name: str | None = "scripted",
    request: Any = None,
    can_send: bool = True,
) -> Any:
    """A request as :func:`elicit.can_ask` reads it, with a form declared."""
    params = None
    if name is not None:
        params = SimpleNamespace(client_info=types.Implementation(name=name, version="1"))
    session = SimpleNamespace(
        protocol_version=version,
        client_params=params,
        client_capabilities=types.ClientCapabilities(elicitation=FORM),
        can_send_request=can_send,
    )
    return SimpleNamespace(session=session, request=request)


def over_http(session: str | None) -> HTTPConnection:
    headers = [] if session is None else [(b"mcp-session-id", session.encode())]
    return HTTPConnection({"type": "http", "headers": headers})


def test_a_request_with_nothing_to_bind_a_preview_to_cannot_ask() -> None:
    named = frozenset({"scripted"})
    assert elicit.can_ask(stub(), named)
    assert not elicit.can_ask(stub(name=None), named)  # a client that does not say what it is
    assert not elicit.can_ask(stub(name=""), named)
    old = "2025-11-25"
    assert elicit.can_ask(stub(version=old, request=over_http("abc")), named)
    assert not elicit.can_ask(stub(version=old, request=over_http(None)), named)
    assert not elicit.can_ask(stub(version=old), named)  # not over HTTP
    assert elicit.session_of(stub(version=old, request=over_http("abc"))) == "session:abc"


def test_a_handshake_connection_that_cannot_send_a_request_cannot_ask() -> None:
    ctx = stub(version="2025-11-25", request=over_http("abc"), can_send=False)
    assert not elicit.can_ask(ctx, frozenset({"scripted"}))


def test_a_name_is_not_looked_for_inside_one_string() -> None:
    ctx = stub(version="2025-11-25", request=over_http("abc"), name="script")
    assert not elicit.can_ask(ctx, "scripted")


async def test_a_call_cancelled_while_it_waits_uses_the_preview_up(rig: Running) -> None:
    wire = Wire(rig)
    async with wire.http:
        await wire.start()
        token = await wire.preview()
        body = wire.call({"confirm_token": token})
        with anyio.fail_after(10):
            async with wire.http.stream("POST", rig.url, json=body, headers=wire.headers) as stream:
                question = await _question(stream.aiter_lines())
                await wire.post(
                    {
                        "jsonrpc": "2.0",
                        "method": "notifications/cancelled",
                        "params": {"requestId": body["id"]},
                    }
                )
        await wire.answer(question)
        again = await wire.post(wire.call({"confirm_token": token}))
    assert _events(again.text)[-1]["result"]["content"][0]["text"] == NOTHING_SENT
    nothing_sent(rig)


def test_the_floor_can_be_lowered_only_so_far() -> None:
    assert PersonSettings(min_person_ms=500).min_person_ms == 500


@pytest.mark.parametrize("message", [DECLINED, CANCELLED])
def test_a_refusal_says_once_that_a_client_may_not_have_asked(message: str) -> None:
    assert message.count("Some clients refuse without asking the person.") == 1


def test_each_of_the_three_noes_says_which_it_was() -> None:
    then = (
        "Nothing was sent. Call again only if the user asks you to. "
        "A pause may apply; the next call then says so."
    )
    assert f"The question was answered with Do not run. {then}" == NOT_RUN
    assert f"The form came back without a choice. {then}" == NO_CHOICE
    assert (
        f"The program declined the question. {then} Some clients refuse without asking the person."
    ) == DECLINED


# --- the step before a question goes out ----------------------------------------------------


class Before:
    """A ``before_ask`` that notes each run and how many questions the person had by then."""

    def __init__(self, rig: Running, person: Person | None = None, verdict: Any = None) -> None:
        self.person, self.verdict = person, verdict
        self.runs: list[int] = []
        rig.service.before_ask = self

    async def __call__(self) -> Any:
        self.runs.append(len(self.person.asked) if self.person else 0)
        if isinstance(self.verdict, Exception):
            raise self.verdict
        return self.verdict


def swept(rig: Running) -> list[Expired]:
    expired: list[Expired] = []
    rig.service.store.sweep(expired.append)
    rig.service.store.sweep(expired.append)
    return expired


@pytest.mark.parametrize("mode", ERAS)
async def test_the_step_runs_once_and_before_the_question(rig: Running, mode: str) -> None:
    person = Person(rig.clock)
    before = Before(rig, person)
    async with rig.client(mode, person) as c:
        token = await rig.preview(c)
        assert before.runs == []
        assert text_of(await rig.confirm(c, token)) == DONE
        assert text_of(await rig.confirm(c, token)) == DONE
    assert before.runs == [0]
    assert len(person.asked) == 1


@pytest.mark.parametrize("mode", ERAS)
@pytest.mark.parametrize(
    ("verdict", "message", "reason"),
    [
        (Veto("Too many questions this hour.", "limit"), "Too many questions this hour.", "limit"),
        (Veto("Not now."), "Not now.", "not_asked"),
        (False, ASKING_FAILED, "elicit_error"),
        ("yes", ASKING_FAILED, "elicit_error"),
        (RuntimeError("fake-api-key-0000"), ASKING_FAILED, "elicit_error"),
    ],
)
async def test_where_the_step_says_no_or_fails_nobody_is_asked(
    rig: Running,
    mode: str,
    verdict: Any,
    message: str,
    reason: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    person = Person(rig.clock)
    before = Before(rig, person, verdict)
    async with rig.client(mode, person) as c:
        token = await rig.preview(c)
        result = await rig.confirm(c, token)
        assert (result.is_error, text_of(result)) == (True, message)
        assert text_of(await rig.confirm(c, token)) == message
        refused = rig.service.answers[-1]
        rig.service.before_ask = None
        assert text_of(await rig.confirm(c, await rig.preview(c))) == DONE  # nothing left open
    assert refused == Refused(Event.REFUSED, reason, message, False, False)
    assert before.runs == [0]
    assert len(person.asked) == 1  # the second preview's question only
    logged = [r for r in caplog.records if r.name == "mcparr.writes.elicit"]
    assert bool(logged) is isinstance(verdict, Exception)
    for record in logged:
        # The exception's type and where it was raised: never its text, nor a traceback.
        assert record.exc_info is None
        assert "RuntimeError at test_elicit.py:" in record.getMessage()
    assert "fake-api-key-0000" not in caplog.text


@pytest.mark.parametrize("mode", ERAS)
async def test_the_step_is_not_run_for_a_client_that_cannot_ask(
    rig: Running, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    before = Before(rig)
    async with rig.client(mode, Person(rig.clock)) as c:
        token = await rig.preview(c)
        if mode == "legacy":
            rig.service.settings = PersonSettings()
            assert text_of(await rig.confirm(c, token)) == NEEDS_PERSON
    if mode == "auto":
        declare(monkeypatch, URL_ONLY)
        async with rig.client(mode, Person(rig.clock)) as c:
            assert text_of(await rig.confirm(c, token)) == NEEDS_PERSON
    assert before.runs == []


async def test_the_step_is_not_run_while_another_question_is_open_in_the_handshake_era(
    rig: Running,
) -> None:
    before = Before(rig)
    said_meanwhile: list[str] = []
    async with rig.client("legacy", lambda context, params: reply(context, params)) as c:
        first, second = await rig.preview(c), await rig.preview(c)

        async def reply(context: Any, params: Any) -> Any:
            said_meanwhile.append(text_of(await rig.confirm(c, second)))
            rig.clock.now += 3
            return RUN

        assert text_of(await rig.confirm(c, first)) == DONE
    assert [says_a_question_waits(one) for one in said_meanwhile] == [True]
    assert len(before.runs) == 1


async def test_the_step_is_not_run_for_busy_or_for_the_same_question_again(
    rig: Running,
) -> None:
    before = Before(rig)
    async with rig.client("auto", Person(rig.clock)) as c:
        token, state = await ask(rig, c)
        assert isinstance(await rig.round(c, token, state=state), types.InputRequiredResult)
        assert isinstance(await rig.round(c, token), types.InputRequiredResult)
        assert says_a_question_waits(said(await rig.round(c, await rig.preview(c))))
    assert len(before.runs) == 1


async def test_the_step_is_not_run_where_the_state_cannot_be_sealed(rig: Running) -> None:
    before = Before(rig)
    rig.service.server.middleware[-1] = new_seal(rig, caller=lambda ctx: None)
    async with rig.client("auto", Person(rig.clock)) as c:
        assert said(await rig.round(c, await rig.preview(c))) == ASKING_FAILED
    assert before.runs == []


@pytest.mark.parametrize("mode", ERAS)
async def test_the_speed_floor_runs_from_the_question_and_not_from_the_step(
    rig: Running, mode: str
) -> None:
    async def slow() -> None:
        rig.clock.now += 100

    rig.service.before_ask = slow
    async with rig.client(mode, Person(rig.clock, seconds=0.05)) as c:
        assert text_of(await rig.confirm(c, await rig.preview(c))) == TOO_FAST
    nothing_sent(rig)


@pytest.mark.parametrize("mode", ERAS)
async def test_a_preview_that_runs_out_during_the_step_asks_nothing(
    rig: Running, mode: str
) -> None:
    person = Person(rig.clock)

    async def slow() -> None:
        rig.clock.now += 301

    rig.service.before_ask = slow
    async with rig.client(mode, person) as c:
        assert text_of(await rig.confirm(c, await rig.preview(c))) == INVALID
    assert person.asked == []
    nothing_sent(rig)
    assert len(swept(rig)) == 1


async def test_a_handshake_wait_with_no_time_left_after_the_step_asks_nothing(
    rig: Running,
) -> None:
    person = Person(rig.clock)

    async def slow() -> None:
        rig.clock.now += 299.5

    rig.service.before_ask = slow
    async with rig.client("legacy", person) as c:
        assert text_of(await rig.confirm(c, await rig.preview(c))) == TIMED_OUT
    assert person.asked == []


async def test_a_handshake_question_with_no_time_left_is_not_announced(rig: Running) -> None:
    before = Before(rig)
    async with rig.client("legacy", Person(rig.clock)) as c:
        token = await rig.preview(c)
        rig.clock.now += 299.5
        assert text_of(await rig.confirm(c, token)) == TIMED_OUT
    assert before.runs == []


class Stuck:
    """A step that never ends by itself, and says when it was entered and left."""

    def __init__(self, rig: Running, *, takes: float = 0) -> None:
        self.entered, self.left = anyio.Event(), anyio.Event()
        self.rig, self.takes = rig, takes
        rig.service.before_ask = self

    async def __call__(self) -> None:
        self.rig.clock.now += self.takes
        self.entered.set()
        try:
            await anyio.sleep_forever()
        finally:
            self.left.set()


# Cancelled in time, the preview is settled; cancelled late, it goes to the sweep, once.
CANCELS = [(0, NOTHING_SENT, 0), (301, INVALID, 1)]


@pytest.mark.parametrize(("takes", "message", "handed_over"), CANCELS)
async def test_a_handshake_call_cancelled_during_the_step_asks_nothing(
    rig: Running, takes: float, message: str, handed_over: int
) -> None:
    stuck = Stuck(rig, takes=takes)
    wire = Wire(rig)
    async with wire.http:
        await wire.start()
        token = await wire.preview()
        body = wire.call({"confirm_token": token})
        with anyio.fail_after(10):
            async with wire.http.stream("POST", rig.url, json=body, headers=wire.headers) as stream:
                await stuck.entered.wait()
                await wire.post(
                    {
                        "jsonrpc": "2.0",
                        "method": "notifications/cancelled",
                        "params": {"requestId": body["id"]},
                    }
                )
                await stuck.left.wait()
                assert "elicitation/create" not in (await stream.aread()).decode()
        again = await wire.post(wire.call({"confirm_token": token}))
    assert _events(again.text)[-1]["result"]["content"][0]["text"] == message
    nothing_sent(rig)
    assert len(swept(rig)) == handed_over


@pytest.mark.parametrize(("takes", "message", "handed_over"), CANCELS)
async def test_a_call_of_2026_07_28_cancelled_during_the_step_asks_nothing(
    rig: Running, takes: float, message: str, handed_over: int
) -> None:
    stuck = Stuck(rig, takes=takes)
    async with rig.client("auto", Person(rig.clock)) as c:
        token = await rig.preview(c)
        with anyio.fail_after(10):
            async with anyio.create_task_group() as group:

                async def call() -> None:
                    await rig.round(c, token)
                    raise AssertionError("a question came")

                group.start_soon(call)
                await stuck.entered.wait()
                group.cancel_scope.cancel()
            await stuck.left.wait()
        rig.service.before_ask = None
        assert said(await rig.round(c, token)) == message
    nothing_sent(rig)
    assert len(swept(rig)) == handed_over


@pytest.mark.parametrize("mode", ERAS)
async def test_a_refused_state_comes_before_the_action(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """The service's own way to an action, not the rig's."""
    monkeypatch.setattr(McpService, "action_instances", lambda self, action: ["main"])
    monkeypatch.setattr(Rig, "_call_tool", McpService._call_tool)
    async with running(tmp_path, monkeypatch) as rig:
        set_token_tier(tmp_path, "laptop", Tier.LOCAL)
        async with rig.client(mode) as c:
            result = await c.session.call_tool(ACTION, {}, request_state="made-up")
        assert isinstance(result, types.CallToolResult)
        assert text_of(result) == f"{ACTION}: {NO_FIT}"


def test_the_late_answer_says_that_nothing_was_sent_for_it() -> None:
    """A later call may have sent: the sentence speaks of this question alone."""
    assert CLOSED.endswith("Nothing was sent for it.")

"""The write client: one pinned request, once, and what is known of it afterwards."""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import sqlite3
import traceback
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

import anyio
import anyio.abc
import httpx
import pytest

from mcparr import reasons
from mcparr.credentials import open_credential_file
from mcparr.db import Database
from mcparr.kinds import KINDS
from mcparr.logins import LoginLocks, credential_hmac, login_gate
from mcparr.outbound.client import ServiceError, check_base_url
from mcparr.outbound.login import LoginForm, LoginGate, Session, SessionCache
from mcparr.outbound.rules import BodyKind, RequestNotAllowed
from mcparr.writes import wclient
from mcparr.writes.spec import ExpectedRequest
from mcparr.writes.wclient import (
    ClientUsed,
    SendState,
    WriteClient,
    WriteNotSent,
    WriteRefused,
    WriteUnknown,
    _Pinned,
)
from mcparr.writes.wrules import Flag, IdList, RoundTripRule, Text, WriteList, WriteRule

pytestmark = pytest.mark.anyio

BASE = "http://192.0.2.10:8989"
HEADERS = {"X-Api-Key": "fake-api-key-0000"}
CREDENTIALS = {"username": "fake-user", "password": "fake-password-0000"}
HASH = "a" * 40

EDITOR = WriteRule(
    name="set_monitored",
    method="PUT",
    path="/api/v3/series/editor",
    body=BodyKind.JSON,
    ids=IdList("seriesIds"),
    free_body={"monitored": Flag()},
)
ROUND = RoundTripRule(
    name="put_series",
    method="PUT",
    path="/api/v3/series/{id:int}",
    changes=frozenset({"monitored"}),
)
RULES = WriteList("sonarr", (EDITOR, ROUND))
BODY: dict[str, object] = {"seriesIds": [3], "monitored": False}
# A client sends a WriteRule only where it was given the request expected.
EXPECTED = ExpectedRequest(rule="set_monitored", body=BODY)

STOP = WriteRule(
    name="stop",
    method="POST",
    path="/api/v2/torrents/stop",
    body=BodyKind.FORM,
    free_body={"hashes": Text("[0-9a-f]+")},
)
QBIT = WriteList("qbittorrent", (STOP,))
QBIT_KIND = KINDS["qbittorrent"]
STOP_PATH = "/api/v2/torrents/stop"
STOPPING = ExpectedRequest(rule="stop", body={"hashes": HASH})
LOGIN_PATH = "/api/v2/auth/login"

type Answer = Callable[[httpx.Request], Awaitable[httpx.Response]]


def answering(response: httpx.Response | Exception) -> Answer:
    async def answer(_: httpx.Request) -> httpx.Response:
        if isinstance(response, Exception):
            raise response
        return response

    return answer


def ok_login() -> httpx.Response:
    return httpx.Response(200, text="Ok.", headers={"set-cookie": "SID=fake-session-0000"})


class Net:
    """The fake transport: it counts what reaches it."""

    def __init__(
        self,
        write: Answer | None = None,
        login: Callable[[], httpx.Response] = ok_login,
    ) -> None:
        self.write = write or answering(httpx.Response(202, json={"done": True}))
        self.login = login
        self.requests: list[httpx.Request] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == LOGIN_PATH:
            return self.login()
        return await self.write(request)

    @property
    def paths(self) -> list[str]:
        return [r.url.path for r in self.requests]


class Lease:
    def __init__(self, held: bool = True) -> None:
        self.held = held
        self.asked = 0

    def __call__(self) -> None:
        self.asked += 1
        if not self.held:
            raise RuntimeError("fake: the lease is lost")


def writer(net: Net, **kwargs: Any) -> WriteClient:
    fields: dict[str, Any] = {"check": Lease(), "headers": HEADERS, "expected": EXPECTED}
    return WriteClient(
        "main", BASE, RULES, transport=httpx.MockTransport(net), **{**fields, **kwargs}
    )


async def write(client: WriteClient, body: dict[str, object] | None = None) -> Any:
    try:
        return await client.send("set_monitored", body=BODY if body is None else body)
    finally:
        await client.aclose()


# --- answered, refused, not known ------------------------------------------------------------


async def test_an_answer_is_returned_and_the_credential_was_sent() -> None:
    net, lease = Net(), Lease()
    response = await write(writer(net, check=lease))
    assert response.status == 202
    assert json.loads(response.content) == {"done": True}
    (request,) = net.requests
    assert request.headers["x-api-key"] == "fake-api-key-0000"
    assert json.loads(request.content) == BODY
    assert lease.asked >= 1


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 422, 429])
async def test_a_client_error_is_a_refusal_sent_once(status: int) -> None:
    net = Net(answering(httpx.Response(status, text="fake-api-key-0000")))
    with pytest.raises(WriteRefused) as caught:
        await write(writer(net))
    assert caught.value.status == status
    assert "fake-api-key-0000" not in str(caught.value)
    assert len(net.requests) == 1


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500),
        httpx.Response(502),
        httpx.Response(504),
        httpx.Response(408),
        httpx.Response(101),
        httpx.Response(302, headers={"location": f"{BASE}/api/v3/series/editor"}),
        httpx.Response(307, headers={"location": f"{BASE}/api/v3/series/editor"}),
        httpx.Response(308, headers={"location": "http://198.51.100.7/x"}),
    ],
    ids=lambda r: str(r.status_code),
)
async def test_an_answer_that_does_not_say_is_unknown_and_sent_once(
    response: httpx.Response,
) -> None:
    net = Net(answering(response))
    with pytest.raises(WriteUnknown) as caught:
        await write(writer(net))
    assert caught.value.status == response.status_code
    assert len(net.requests) == 1


@pytest.mark.parametrize(
    ("error", "kind", "code"),
    [
        (httpx.ReadTimeout("at http://192.0.2.10"), WriteUnknown, reasons.TIMED_OUT),
        (httpx.WriteTimeout("x"), WriteUnknown, reasons.TIMED_OUT),
        (httpx.ReadError("x"), WriteUnknown, reasons.UNREACHABLE),
        (httpx.WriteError("x"), WriteUnknown, reasons.UNREACHABLE),
        (httpx.RemoteProtocolError("x"), WriteUnknown, reasons.UNREACHABLE),
        (RuntimeError("fake-api-key-0000"), WriteUnknown, reasons.INTERNAL),
        (httpx.ConnectError("x"), WriteNotSent, reasons.UNREACHABLE),
        (httpx.ConnectTimeout("x"), WriteNotSent, reasons.UNREACHABLE),
        (httpx.PoolTimeout("x"), WriteNotSent, reasons.UNREACHABLE),
    ],
    ids=repr,
)
async def test_a_failed_send_says_whether_anything_may_have_left(
    error: Exception, kind: type[ServiceError], code: str, caplog: pytest.LogCaptureFixture
) -> None:
    net = Net(answering(error))
    with pytest.raises(kind) as caught:
        await write(writer(net))
    assert caught.value.code == code
    assert caught.value.__context__ is None
    assert caught.value.__cause__ is None
    assert "192.0.2.10" not in str(caught.value)
    assert "fake-api-key-0000" not in caplog.text
    assert len(net.requests) == 1


class Cut(httpx.AsyncByteStream):
    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b'{"do'
        raise httpx.ReadError("cut")


@pytest.mark.parametrize(
    "response",
    [httpx.Response(200, stream=Cut()), httpx.Response(200, content=b"x" * 101)],
    ids=["cut", "too-large"],
)
async def test_a_success_whose_body_cannot_be_read_is_unknown(response: httpx.Response) -> None:
    net = Net(answering(response))
    with pytest.raises(WriteUnknown):
        await write(writer(net, max_response_bytes=100))


async def test_the_deadline_ends_a_send_as_unknown() -> None:
    async def never(_: httpx.Request) -> httpx.Response:
        await anyio.sleep_forever()
        raise AssertionError

    net = Net(never)
    with anyio.fail_after(5):
        with pytest.raises(WriteUnknown) as caught:
            await write(writer(net, timeout=0.05, deadline=0.05))
    assert caught.value.code == reasons.TIMED_OUT
    assert len(net.requests) == 1


# --- once ------------------------------------------------------------------------------------


@pytest.mark.parametrize("first", [202, 500, 403])
async def test_a_client_sends_at_most_one_request_in_its_life(first: int) -> None:
    net = Net(answering(httpx.Response(first)))
    client = writer(net)
    assert client.state is SendState.UNUSED
    try:
        await client.send("set_monitored", body=BODY)
    except ServiceError:
        assert first != 202
    state = {202: SendState.ANSWERED, 500: SendState.UNKNOWN, 403: SendState.REFUSED}[first]
    assert client.state is state
    with pytest.raises(ClientUsed):
        await client.send("set_monitored", body=BODY)
    assert client.state is state
    await client.aclose()
    assert len(net.requests) == 1


def test_a_used_client_does_not_say_that_nothing_was_sent() -> None:
    assert not issubclass(ClientUsed, ServiceError)


async def test_two_sends_at_once_make_one_request() -> None:
    arrived, release = anyio.Event(), anyio.Event()

    async def held(_: httpx.Request) -> httpx.Response:
        arrived.set()
        await release.wait()
        return httpx.Response(202)

    net = Net(held)
    client = writer(net)
    async with anyio.create_task_group() as tg:
        tg.start_soon(functools.partial(client.send, "set_monitored", body=BODY))
        with anyio.fail_after(5):
            await arrived.wait()
        with pytest.raises(ClientUsed):
            await client.send("set_monitored", body=BODY)
        # The first is still in flight, and the client says so.
        assert client.state is SendState.SENDING
        release.set()
    assert client.state is SendState.ANSWERED
    await client.aclose()
    assert len(net.requests) == 1


@pytest.mark.parametrize(
    ("answer", "state"),
    [
        (httpx.ReadTimeout("x"), SendState.UNKNOWN),
        (httpx.ConnectError("x"), SendState.NOT_SENT),
        (httpx.Response(302), SendState.UNKNOWN),
        (httpx.Response(404), SendState.REFUSED),
    ],
    ids=repr,
)
async def test_the_client_keeps_what_became_of_its_request(
    answer: httpx.Response | Exception, state: SendState
) -> None:
    client = writer(Net(answering(answer)))
    with pytest.raises(ServiceError):
        await write(client)
    assert client.state is state


async def test_a_request_that_never_left_is_kept_as_not_sent() -> None:
    off = writer(Net())
    with pytest.raises(RequestNotAllowed):
        await write(off, body={})
    stopped = writer(Net(), check=Lease(held=False))
    with pytest.raises(WriteNotSent):
        await write(stopped)
    cancelled = writer(Net())
    with anyio.CancelScope() as scope:
        scope.cancel()
        await cancelled.send("set_monitored", body=BODY)
    assert [c.state for c in (off, stopped, cancelled)] == [SendState.NOT_SENT] * 3


async def test_a_cancel_the_shield_cannot_hold_is_kept_as_unknown() -> None:
    arrived = asyncio.Event()

    async def held(_: httpx.Request) -> httpx.Response:
        arrived.set()
        await asyncio.sleep(60)
        return httpx.Response(202)

    client = writer(Net(held))
    task = asyncio.create_task(write(client))
    with anyio.fail_after(5):
        await arrived.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert client.state is SendState.UNKNOWN


async def test_a_request_off_its_rule_is_never_sent_and_costs_no_login() -> None:
    net = Net()
    with pytest.raises(RequestNotAllowed):
        await write(writer(net), body={"seriesIds": [], "monitored": False})
    with pytest.raises(RequestNotAllowed, match="no write rule"):
        await writer(net).send("series")
    with pytest.raises(RequestNotAllowed):
        await qbit(net, plain_gate()).send("stop", body={"hashes": "all"})
    assert net.requests == []


def test_a_header_that_would_change_the_request_cannot_be_set() -> None:
    with pytest.raises(ValueError, match="cannot be set"):
        writer(Net(), headers={"X-HTTP-Method-Override": "DELETE"})


async def test_the_round_trip_sends_what_was_read_but_for_the_named_key() -> None:
    read = {"id": 5, "monitored": True, "title": "x"}
    net = Net()
    client = writer(net, read=read, expected=None)
    body = {"id": 5, "monitored": False, "title": "x"}
    await client.send("put_series", path={"id": 5}, body=body)
    await client.aclose()
    assert json.loads(net.requests[0].content) == body

    other = Net()
    with pytest.raises(RequestNotAllowed):
        await writer(other, read=read, expected=None).send(
            "put_series", path={"id": 5}, body={**body, "title": 1}
        )
    with pytest.raises(RequestNotAllowed):
        await writer(other, expected=None).send("put_series", path={"id": 5}, body=body)
    assert other.requests == []


async def test_what_was_read_cannot_be_changed_after_the_client_has_it() -> None:
    read: dict[str, object] = {"id": 5, "monitored": True, "tags": [1]}
    net = Net()
    client = writer(net, read=read, expected=None)
    read["tags"] = [1, 2]
    with pytest.raises(RequestNotAllowed):
        await client.send("put_series", path={"id": 5}, body=read)
    assert net.requests == []


# --- the check -------------------------------------------------------------------------------


async def test_the_check_stops_the_request() -> None:
    net, lease = Net(), Lease(held=False)
    with pytest.raises(WriteNotSent) as caught:
        await write(writer(net, check=lease))
    assert caught.value.code == reasons.REFUSED
    assert "fake" not in str(caught.value)
    assert net.requests == []
    assert lease.asked == 1


@pytest.mark.parametrize(
    "error", [sqlite3.OperationalError("fake"), OSError("fake")], ids=["sqlite", "os"]
)
async def test_a_check_that_cannot_be_made_stops_the_request(error: Exception) -> None:
    def check() -> None:
        raise error

    net = Net()
    client = writer(net, check=check)
    with pytest.raises(WriteNotSent) as caught:
        await write(client)
    assert caught.value.code == reasons.REFUSED
    assert client.state is SendState.NOT_SENT
    assert net.requests == []


async def test_its_own_transport_connects_once_and_reads_no_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built: list[dict[str, object]] = []

    class Spy(httpx.MockTransport):
        def __init__(self, **kwargs: object) -> None:
            built.append(kwargs)
            super().__init__(lambda _: httpx.Response(200))

    client = WriteClient("main", BASE, RULES, check=Lease(), expected=EXPECTED)
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", Spy)
    await write(client)
    assert built == [{"trust_env": False, "retries": 0}]


async def test_the_check_runs_after_the_login_and_still_stops_the_request() -> None:
    lease = Lease()

    def login_then_lose() -> httpx.Response:
        lease.held = False
        return ok_login()

    net = Net(login=login_then_lose)
    with pytest.raises(WriteNotSent):
        await stop(qbit(net, plain_gate(), check=lease))
    assert net.paths == [LOGIN_PATH]


@pytest.mark.parametrize("lost", [False, True], ids=["held", "lost-while-connecting"])
async def test_the_check_runs_again_as_the_first_bytes_would_leave(lost: bool) -> None:
    """Over a real socket on this machine: a lease lost after the first check, while the
    connection is made, sends not one byte."""
    seen: list[bytes] = []
    done = anyio.Event()
    asked = 0

    def check() -> None:
        nonlocal asked
        asked += 1
        if lost and asked > 1:
            raise RuntimeError("fake")

    async def handle(stream: anyio.abc.SocketStream) -> None:
        data = b""
        async with stream:
            try:
                while not data.endswith(b"}"):
                    data += await stream.receive()
                await stream.send(b"HTTP/1.1 202 Accepted\r\nContent-Length: 0\r\n\r\n")
            except anyio.EndOfStream:
                pass
        seen.append(data)
        done.set()

    async with await anyio.create_tcp_listener(local_host="127.0.0.1") as listener:
        port = listener.extra(anyio.abc.SocketAttribute.local_port)  # noqa: S610 - anyio, not Django
        async with anyio.create_task_group() as tg:
            tg.start_soon(listener.serve, handle)
            base = f"http://127.0.0.1:{port}"
            client = WriteClient("main", base, RULES, check=check, expected=EXPECTED)
            with anyio.fail_after(5):
                if lost:
                    with pytest.raises(WriteNotSent):
                        await write(client)
                else:
                    assert (await write(client)).status == 202
                await done.wait()
            tg.cancel_scope.cancel()
    assert asked == 2
    if lost:
        assert seen == [b""]
    else:
        assert seen[0].startswith(b"PUT /api/v3/series/editor HTTP/1.1")


@pytest.mark.parametrize("answer", [False, True, "lost", 0])
async def test_a_check_that_answers_anything_but_none_stops_the_request(answer: object) -> None:
    net = Net()
    with pytest.raises(WriteNotSent):
        await write(writer(net, check=lambda: answer))
    assert net.requests == []


async def test_a_login_that_fails_some_other_way_sends_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def broken() -> bool:
        raise OSError("fake-password-0000")

    assert QBIT_KIND.login is not None
    gate = LoginGate(
        form=QBIT_KIND.login,
        credentials=CREDENTIALS,
        is_rejected=broken,
        record_rejection=lambda: None,
    )
    net = Net()
    with pytest.raises(WriteNotSent, match="the login failed") as caught:
        await stop(qbit(net, gate))
    assert caught.value.__context__ is None
    assert "fake-password-0000" not in caplog.text
    assert net.requests == []


async def test_arguments_of_a_wrong_shape_send_nothing() -> None:
    net = Net()
    with pytest.raises(WriteNotSent, match="could not be built"):
        await writer(net).send("set_monitored", body=5)  # type: ignore[arg-type]
    assert net.requests == []


class Closing(httpx.AsyncHTTPTransport):
    """A transport of the client's own, which answers, and then fails to close."""

    sent = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        Closing.sent += 1
        return httpx.Response(200)

    async def aclose(self) -> None:
        raise OSError("fake")


async def test_a_failure_to_close_does_not_replace_the_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = WriteClient("main", BASE, RULES, check=Lease(), expected=EXPECTED)
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", Closing)
    response = await client.send("set_monitored", body=BODY)
    assert response.status == 200
    assert Closing.sent == 1


async def test_a_request_the_transport_refuses_was_not_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    check = WriteList.check
    matched = 0

    def only_when_built(self: WriteList, *args: Any) -> None:
        nonlocal matched
        matched += 1
        if matched > 1:
            raise RequestNotAllowed("fake: changed on the way")
        check(self, *args)

    net = Net()
    client = writer(net)
    monkeypatch.setattr(WriteList, "check", only_when_built)
    with pytest.raises(WriteNotSent):
        await write(client)
    assert matched == 2
    assert net.requests == []


def test_a_read_object_that_is_not_json_is_refused_at_once() -> None:
    with pytest.raises(ValueError, match="JSON"):
        writer(Net(), read={"id": 1, "rating": float("nan")})


# --- cancel ----------------------------------------------------------------------------------


async def cancelled_send(
    send: Callable[[], Awaitable[Any]], when: anyio.Event, then: anyio.Event
) -> list[str]:
    """Run ``send``, cancel it at ``when``, then set ``then``; what the caller was told."""
    outcome: list[str] = []
    scopes: list[anyio.CancelScope] = []

    async def call() -> None:
        with anyio.CancelScope() as scope:
            scopes.append(scope)
            try:
                response = await send()
            except ServiceError as error:
                outcome.append(type(error).__name__)
            else:
                outcome.append(f"answered {response.status}")

    async with anyio.create_task_group() as tg:
        tg.start_soon(call)
        with anyio.fail_after(5):
            await when.wait()
        scopes[0].cancel()
        await anyio.sleep(0.01)
        then.set()
    return outcome


async def test_a_cancel_before_the_send_sends_nothing() -> None:
    net, lease = Net(), Lease()
    client = writer(net, check=lease)
    with anyio.CancelScope() as scope:
        scope.cancel()
        await client.send("set_monitored", body=BODY)
    await client.aclose()
    assert net.requests == []
    assert lease.asked == 0


async def test_a_cancel_during_the_login_sends_the_login_and_no_write() -> None:
    arrived, release = anyio.Event(), anyio.Event()
    paths: list[str] = []

    async def held(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        arrived.set()
        await release.wait()
        return ok_login()

    client = WriteClient(
        "main",
        BASE,
        QBIT,
        check=Lease(),
        expected=STOPPING,
        request_list=QBIT_KIND.request_list,
        login=plain_gate(),
        transport=httpx.MockTransport(held),
    )
    assert await cancelled_send(lambda: stop(client), arrived, release) == []
    assert paths == [LOGIN_PATH]


@pytest.mark.parametrize(
    ("status", "told"), [(202, "answered 202"), (404, "WriteRefused"), (500, "WriteUnknown")]
)
async def test_a_cancel_during_the_send_lets_the_one_request_finish(status: int, told: str) -> None:
    arrived, release = anyio.Event(), anyio.Event()

    async def held(_: httpx.Request) -> httpx.Response:
        arrived.set()
        await release.wait()
        return httpx.Response(status)

    net = Net(held)
    client = writer(net)
    assert await cancelled_send(lambda: write(client), arrived, release) == [told]
    assert len(net.requests) == 1


# --- logins ----------------------------------------------------------------------------------


def plain_gate() -> LoginGate:
    assert QBIT_KIND.login is not None
    return LoginGate(
        form=QBIT_KIND.login,
        credentials=CREDENTIALS,
        is_rejected=lambda: False,
        record_rejection=lambda: None,
    )


def qbit(net: Net | Answer, gate: LoginGate, **kwargs: Any) -> WriteClient:
    fields: dict[str, Any] = {
        "check": Lease(),
        "expected": STOPPING,
        "request_list": QBIT_KIND.request_list,
    }
    transport = httpx.MockTransport(net)  # type: ignore[arg-type]
    return WriteClient("main", BASE, QBIT, login=gate, transport=transport, **{**fields, **kwargs})


async def stop(client: WriteClient) -> Any:
    try:
        return await client.send("stop", body={"hashes": HASH})
    finally:
        await client.aclose()


def stored(tmp_path: Path) -> LoginGate:
    """The gate a process of its own has, on the shared database."""
    gate = login_gate(
        QBIT_KIND,
        "main",
        CREDENTIALS,
        Database(tmp_path / "mcparr.db"),
        open_credential_file(tmp_path, create=True),
        LoginLocks(),
    )
    assert gate is not None
    return gate


async def test_a_cookie_login_goes_first_and_its_cookie_with_the_write(tmp_path: Path) -> None:
    net = Net()
    client = qbit(net, stored(tmp_path))
    await client.send("stop", body={"hashes": HASH})
    assert client.session_value == "SID=fake-session-0000"
    await client.aclose()
    assert net.paths == [LOGIN_PATH, STOP_PATH]
    assert net.requests[1].headers["cookie"] == "SID=fake-session-0000"


@pytest.mark.parametrize("status", [403, 401])
async def test_an_ended_session_is_not_logged_in_again_and_not_sent_again(
    tmp_path: Path, status: int
) -> None:
    net = Net(answering(httpx.Response(status)))
    with pytest.raises(WriteRefused, match="session ended"):
        await stop(qbit(net, stored(tmp_path)))
    assert net.paths == [LOGIN_PATH, STOP_PATH]
    # The next change logs in once, and is a change of its own.
    net.write = answering(httpx.Response(200))
    await stop(qbit(net, stored(tmp_path)))
    assert net.paths == [LOGIN_PATH, STOP_PATH] * 2


async def test_a_rejected_login_sends_no_write_and_is_shared_with_another_process(
    tmp_path: Path,
) -> None:
    net = Net(login=lambda: httpx.Response(200, text="Fails."))
    with pytest.raises(WriteNotSent, match="login rejected"):
        await stop(qbit(net, stored(tmp_path)))
    digest = credential_hmac(open_credential_file(tmp_path, create=True), CREDENTIALS)
    assert Database(tmp_path / "mcparr.db").is_login_rejected(digest)
    with pytest.raises(WriteNotSent, match="change the credential"):
        await stop(qbit(net, stored(tmp_path)))
    assert net.paths == [LOGIN_PATH]


async def test_a_ban_sends_no_write(tmp_path: Path) -> None:
    net = Net(login=lambda: httpx.Response(403))
    with pytest.raises(WriteNotSent, match="banned") as caught:
        await stop(qbit(net, stored(tmp_path)))
    assert caught.value.status == 403
    assert net.paths == [LOGIN_PATH]


async def test_two_processes_send_one_login_at_a_time(tmp_path: Path) -> None:
    open_logins = most = 0

    async def answer(request: httpx.Request) -> httpx.Response:
        nonlocal open_logins, most
        if request.url.path != LOGIN_PATH:
            return httpx.Response(200)
        open_logins += 1
        most = max(most, open_logins)
        await anyio.sleep(0.2)
        open_logins -= 1
        return ok_login()

    async with anyio.create_task_group() as tg:
        for _ in range(2):
            tg.start_soon(stop, qbit(answer, stored(tmp_path)))
    assert most == 1


@pytest.mark.parametrize("ended", ["answer", "status"])
async def test_a_kept_session_is_dropped_when_the_app_says_it_ended(ended: str) -> None:
    sessions = SessionCache()
    form = LoginForm(
        rule="login",
        fields=lambda c: {"username": c["username"], "password": c["password"]},
        session=lambda _: Session("Bearer fake-token-0000", expires=2**40),
        header="Authorization",
        ended_answer=lambda response: b"ended" in response.content,
        ended_statuses=frozenset({419}),
    )
    over = httpx.Response(200, text="ended") if ended == "answer" else httpx.Response(419)

    def gate() -> LoginGate:
        return LoginGate(
            form=form,
            credentials=CREDENTIALS,
            is_rejected=lambda: False,
            record_rejection=lambda: None,
            sessions=sessions,
            session_key="fake-digest",
        )

    net = Net(answering(over))
    with pytest.raises(WriteRefused, match="session ended"):
        await stop(qbit(net, gate()))
    net.write = answering(httpx.Response(200))
    await stop(qbit(net, gate()))
    assert net.paths == [LOGIN_PATH, STOP_PATH] * 2
    # A session still good is used again, with no second login.
    await stop(qbit(net, gate()))
    assert net.paths[4:] == [STOP_PATH]


async def test_a_login_that_times_out_sends_no_write(caplog: pytest.LogCaptureFixture) -> None:
    def late() -> httpx.Response:
        raise httpx.ReadTimeout("x")

    net = Net(login=late)
    caplog.set_level(logging.DEBUG, logger="mcparr")
    with pytest.raises(WriteNotSent) as caught:
        await stop(qbit(net, plain_gate()))
    assert caught.value.code == reasons.TIMED_OUT
    assert "fake-password-0000" not in caplog.text
    assert net.paths == [LOGIN_PATH]


def test_a_login_needs_the_kinds_own_list_and_a_cookie_or_header() -> None:
    with pytest.raises(ValueError, match="request list"):
        WriteClient("main", BASE, QBIT, check=Lease(), login=plain_gate())
    with pytest.raises(ValueError, match="request list"):
        qbit(Net(), plain_gate(), request_list=KINDS["sonarr"].request_list)
    body_token = LoginGate(
        form=LoginForm(rule="login", fields=lambda _: {}, session=lambda _: None, body_key="token"),
        credentials=CREDENTIALS,
        is_rejected=lambda: False,
        record_rejection=lambda: None,
    )
    with pytest.raises(ValueError, match="body"):
        qbit(Net(), body_token)


# --- the expected request --------------------------------------------------------------------


SECRET = "made-up-secret"
BAD_ADDRESS = "an instance URL is not a valid URL"


@pytest.mark.parametrize(
    ("address", "text"),
    [
        (
            f"http://admin:{SECRET}@192.0.2.10:8989",
            "an instance URL must not carry user information",
        ),
        (f"http://admin:{SECRET}/tail@192.0.2.10:8989", BAD_ADDRESS),
        (f"http://admin:{SECRET}#tail@192.0.2.10:8989", BAD_ADDRESS),
        (f"http://admin:{SECRET}?tail@192.0.2.10:8989", BAD_ADDRESS),
        (f"http://192.0.2.10:{SECRET}", BAD_ADDRESS),
        ("http://192.0.2.10:99999", "an instance URL's port must be 1 to 65535"),
        (f"http://{SECRET} host", "an instance URL needs a valid host name or address"),
        (f"http://192.0.2.10/{SECRET}" + "a" * 70_000, BAD_ADDRESS),
        ("http://xn--a", BAD_ADDRESS),
        (f"http://192.0.2.10/{SECRET}\udcff", BAD_ADDRESS),
    ],
    ids=[
        "userinfo",
        "slash",
        "hash",
        "question",
        "port",
        "port range",
        "host",
        "too long",
        "punycode",
        "surrogate",
    ],
)
@pytest.mark.parametrize("expected", [EXPECTED, None], ids=["expected", "no expected"])
def test_a_bad_address_is_refused_in_fixed_words_before_any_client(
    monkeypatch: pytest.MonkeyPatch, address: str, text: str, expected: ExpectedRequest | None
) -> None:
    built: list[object] = []
    monkeypatch.setattr(wclient, "ServiceClient", lambda *args, **kwargs: built.append(args))
    with pytest.raises(ValueError, match=r"^an instance URL") as caught:
        WriteClient("main", address, RULES, check=Lease(), expected=expected)
    assert type(caught.value) is ValueError
    assert str(caught.value) == text
    assert SECRET not in "".join(traceback.format_exception(caught.value))
    assert built == []


def test_an_address_the_requests_path_makes_too_long_is_refused_in_the_same_words(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built: list[object] = []
    monkeypatch.setattr(wclient, "ServiceClient", lambda *args, **kwargs: built.append(args))
    address = f"http://192.0.2.10/{SECRET}".ljust(65_530, "a")
    check_base_url(address)  # the address alone is within the limit
    with pytest.raises(ValueError, match=r"^an instance URL") as caught:
        WriteClient("main", address, RULES, check=Lease(), expected=EXPECTED)
    assert type(caught.value) is ValueError
    assert str(caught.value) == BAD_ADDRESS
    shown = "".join(traceback.format_exception(caught.value))
    assert SECRET not in shown
    assert "InvalidURL" not in shown
    assert built == []


def test_an_expected_request_that_is_refused_leaves_no_client_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built: list[object] = []
    monkeypatch.setattr(wclient, "ServiceClient", lambda *args, **kwargs: built.append(args))
    with pytest.raises(RequestNotAllowed):
        writer(Net(), expected=expecting("no_such_rule"))
    assert built == []


def expecting(rule: str = "set_monitored", **changed: Any) -> ExpectedRequest:
    return ExpectedRequest(**{"rule": rule, "body": BODY, **changed})


async def refused(client: WriteClient, net: Net, rule: str = "set_monitored", **sent: Any) -> None:
    with pytest.raises(RequestNotAllowed):
        await client.send(rule, **sent)
    assert client.state is SendState.NOT_SENT
    assert net.requests == []
    await client.aclose()


@pytest.mark.parametrize(
    "body",
    [
        {"seriesIds": [4], "monitored": False},
        {"seriesIds": [3], "monitored": True},
        {"monitored": False, "seriesIds": [3]},
    ],
    ids=["another id", "another value", "another order"],
)
async def test_a_body_that_is_not_the_expected_one_is_not_sent(body: dict[str, object]) -> None:
    """Each of these the rule itself would take."""
    net = Net()
    await refused(writer(net), net, body=body)


async def test_one_is_not_true() -> None:
    read = {"id": 5, "count": 1, "on": True}
    rule = RoundTripRule(
        name="put_count", method="PUT", path="/api/v3/x/{id:int}", changes=frozenset({"count"})
    )
    expected = ExpectedRequest(rule="put_count", path={"id": 5}, body={**read, "count": 2})
    net = Net()
    client = WriteClient(
        "main",
        BASE,
        WriteList("sonarr", (rule,)),
        check=Lease(),
        read=read,
        expected=expected,
        transport=httpx.MockTransport(net),
    )
    await refused(client, net, "put_count", path={"id": 5}, body={**read, "count": 3})


async def test_another_path_is_not_sent() -> None:
    rule = WriteRule(name="start", method="POST", path="/api/v3/x/{id:int}")
    net = Net()
    client = WriteClient(
        "main",
        BASE,
        WriteList("sonarr", (rule,)),
        check=Lease(),
        expected=ExpectedRequest(rule="start", path={"id": 5}),
        transport=httpx.MockTransport(net),
    )
    await refused(client, net, "start", path={"id": 6})


async def test_another_query_is_not_sent() -> None:
    rule = WriteRule(name="start", method="POST", path="/api/v3/x", free_query={"now": Flag()})
    net = Net()
    client = WriteClient(
        "main",
        BASE,
        WriteList("sonarr", (rule,)),
        check=Lease(),
        expected=ExpectedRequest(rule="start", query={"now": False}),
        transport=httpx.MockTransport(net),
    )
    await refused(client, net, "start", query={"now": True})


async def test_another_rule_with_the_same_request_is_not_sent() -> None:
    twin = WriteRule(
        name="twin",
        method=EDITOR.method,
        path=EDITOR.path,
        body=BodyKind.JSON,
        ids=IdList("seriesIds"),
        free_body={"monitored": Flag()},
    )
    net = Net()
    client = WriteClient(
        "main",
        BASE,
        WriteList("sonarr", (EDITOR, twin)),
        check=Lease(),
        expected=expecting(),
        transport=httpx.MockTransport(net),
    )
    await refused(client, net, "twin", body=BODY)


async def test_a_write_rule_needs_the_expected_request() -> None:
    net = Net()
    await refused(writer(net, expected=None), net, body=BODY)
    other = Net()
    await refused(qbit(other, plain_gate(), expected=None), other, "stop", body={"hashes": HASH})


async def test_another_request_costs_no_login() -> None:
    net = Net()
    await refused(qbit(net, plain_gate()), net, "stop", body={"hashes": "b" * 40})


async def test_what_goes_out_is_compared_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """A request that changed after it was first compared is stopped by the guard."""
    net = Net()
    client = writer(net)
    other = writer(Net(), expected=expecting(body={"seriesIds": [4], "monitored": False}))
    built = other._request("set_monitored", None, None, {"seriesIds": [4], "monitored": False})
    monkeypatch.setattr(client, "_request", lambda *_: built)
    monkeypatch.setattr(client, "_hold_to_expected", lambda *_: None)
    with pytest.raises(WriteNotSent):
        await write(client)
    assert net.requests == []
    assert client.state is SendState.NOT_SENT


def test_the_guards_match_refuses_what_is_not_expected() -> None:
    request = writer(Net())._request("set_monitored", None, None, BODY)
    wire = ("set_monitored", "PUT", request.url.raw_path, request.content)
    _Pinned(RULES, "set_monitored", None, wire).match(request)
    with pytest.raises(RequestNotAllowed, match="plan expects"):
        _Pinned(RULES, "set_monitored", None, (*wire[:3], b"{}")).match(request)


async def test_the_expected_request_cannot_be_changed_after_the_client_has_it() -> None:
    body: dict[str, object] = {"seriesIds": [3], "monitored": False}
    net = Net()
    client = writer(net, expected=expecting(body=body))
    body["seriesIds"] = [4]
    await refused(client, net, body=body)


@pytest.mark.parametrize(
    "expected",
    [
        expecting(body={"seriesIds": [], "monitored": False}),
        expecting(rule="nothing"),
        expecting(path={"id": 1}),
        expecting(query={"moveFiles": True}),
    ],
    ids=["off the rule", "no rule", "a path", "a query"],
)
def test_an_expected_request_off_its_rule_is_refused_at_once(expected: ExpectedRequest) -> None:
    with pytest.raises(RequestNotAllowed):
        writer(Net(), expected=expected)

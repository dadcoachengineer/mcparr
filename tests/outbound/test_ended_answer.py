"""A read that succeeds (HTTP 200) with the service's own "not logged in" (Deluge's error code 1)
ends the session: one login, the read once more, and never a loop of logins (PRD rule R1)."""

from __future__ import annotations

import json
import time

import anyio
import httpx
import pytest

from mcparr.outbound.client import LoginPaused, Response, ServiceClient, ServiceError
from mcparr.outbound.login import LoginForm, LoginGate, LoginRejected, Session, SessionCache
from mcparr.outbound.rules import BodyKind, FreeStr, RequestList, RequestRule

pytestmark = pytest.mark.anyio

BASE = "http://192.0.2.10:8112"
CREDENTIALS = {"password": "fake-password-0000"}
KEY = ("digest", "http", "192.0.2.10", 8112, "")
RPC = RequestList(
    kind="fakerpc",
    rules=(
        RequestRule(
            "login",
            "POST",
            "/json",
            body=BodyKind.JSON,
            json_body={"method": "auth.login", "params": [FreeStr("password", r".+")], "id": 1},
        ),
        RequestRule(
            "status",
            "POST",
            "/json",
            body=BodyKind.JSON,
            json_body={"method": "web.connected", "params": [], "id": 2},
        ),
        RequestRule(
            "other",
            "POST",
            "/json",
            body=BodyKind.JSON,
            json_body={"method": "daemon.get_version", "params": [], "id": 3},
        ),
    ),
)


def ended(response: Response) -> bool:
    body = json.loads(response.content)
    return isinstance(body.get("error"), dict) and body["error"].get("code") == 1


def session(response: Response) -> Session:
    body = json.loads(response.content)
    if body["result"] is not True:
        raise LoginRejected
    cookie = response.headers["set-cookie"].split(";")[0]
    return Session(cookie, time.time() + 3600)


def form(**changes: object) -> LoginForm:
    base: dict[str, object] = {
        "rule": "login",
        "fields": lambda c: {"password": c["password"]},
        "session": session,
        "header": "Cookie",
        "ended_answer": ended,
        "session_required": True,
        "backoff_seconds": 60.0,
        "rules": frozenset({"status"}),
    }
    return LoginForm(**{**base, **changes})  # type: ignore[arg-type]


class Server:
    """A service whose sessions are the ones in ``live``; each login makes a new one."""

    def __init__(self, password_ok: bool = True) -> None:
        self.live: set[str] = set()
        self.count = 0
        self.sent: list[tuple[str, str | None]] = []
        self.password_ok = password_ok
        self.refuse_all = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        cookie = request.headers.get("cookie")
        self.sent.append((body["method"], cookie))
        if body["method"] == "auth.login":
            if not self.password_ok:
                return httpx.Response(200, json={"id": 1, "result": False, "error": None})
            self.count += 1
            new = f"_session_id=fakesession{self.count:04d}"
            self.live.add(new)
            return httpx.Response(
                200, json={"id": 1, "result": True, "error": None}, headers={"set-cookie": new}
            )
        if cookie in self.live and not self.refuse_all:
            return httpx.Response(200, json={"id": body["id"], "result": True, "error": None})
        return httpx.Response(
            200,
            json={
                "id": body["id"],
                "result": None,
                "error": {"message": "Not authenticated", "code": 1},
            },
        )

    @property
    def methods(self) -> list[str]:
        return [m for m, _ in self.sent]


def build(
    server: Server,
    cache: SessionCache | None = None,
    login: LoginForm | None = None,
    rejections: list[str] | None = None,
    lock: anyio.Lock | None = None,
    transport: httpx.MockTransport | None = None,
) -> tuple[ServiceClient, SessionCache, list[str]]:
    cache = cache if cache is not None else SessionCache()
    rejections = rejections if rejections is not None else []
    gate = LoginGate(
        form=login or form(),
        credentials=CREDENTIALS,
        is_rejected=lambda: bool(rejections),
        record_rejection=lambda: rejections.append("x"),
        sessions=cache,
        session_key="digest",
    )
    if lock is not None:
        object.__setattr__(gate, "lock", lock)
    client = ServiceClient(
        "main", BASE, RPC, transport=transport or httpx.MockTransport(server), login=gate
    )
    return client, cache, rejections


def ok(response: Response) -> bool:
    return json.loads(response.content)["result"] is True


async def test_a_session_the_service_ended_is_answered_by_one_login_and_the_read_once_more() -> (
    None
):
    server = Server()
    cache = SessionCache()
    first, _, _ = build(server, cache)
    assert ok(await first.send("status"))
    await first.aclose()
    server.live.clear()  # the service forgot the session (it ran out, or its config was cleaned)
    second, _, _ = build(server, cache)
    assert ok(await second.send("status"))
    await second.aclose()
    assert server.methods == [
        "auth.login",
        "web.connected",
        "web.connected",
        "auth.login",
        "web.connected",
    ]
    assert server.sent[2][1] == "_session_id=fakesession0001"  # the old cookie, once
    assert server.sent[4][1] == "_session_id=fakesession0002"  # the new one, replacing it
    assert second.session_value == "_session_id=fakesession0002"


async def test_the_new_session_is_kept_for_the_next_client() -> None:
    server = Server()
    cache = SessionCache()
    for _ in range(2):
        client, _, _ = build(server, cache)
        await client.send("status")
        await client.aclose()
    server.live.clear()
    for _ in range(3):
        client, _, _ = build(server, cache)
        assert ok(await client.send("status"))
        await client.aclose()
    assert server.count == 2


async def test_a_second_ended_answer_is_the_error_and_no_third_login_follows() -> None:
    server = Server()
    server.refuse_all = True
    client, cache, _ = build(server)
    with pytest.raises(ServiceError) as raised:
        await client.send("status")
    assert "right after a login" in str(raised.value)
    assert server.methods == ["auth.login", "web.connected", "auth.login", "web.connected"]
    assert cache.get(KEY) is None
    # The next call, here or in a new client, sends no login, as the kind's pause says.
    again, _, _ = build(server, cache)
    with pytest.raises(LoginPaused):
        await again.send("status")
    assert server.methods.count("auth.login") == 2


async def test_a_login_refused_when_renewing_is_stored_and_not_repeated() -> None:
    server = Server()
    client, cache, rejections = build(server)
    await client.send("status")
    server.live.clear()
    server.password_ok = False
    with pytest.raises(ServiceError) as raised:
        await client.send("status")
    assert "rejected" in str(raised.value)
    assert rejections == ["x"]
    assert server.methods.count("auth.login") == 2
    other, _, _ = build(server, cache, rejections=rejections)
    with pytest.raises(ServiceError):
        await other.send("status")
    assert server.methods.count("auth.login") == 2


async def test_a_read_the_form_does_not_log_in_before_is_not_renewed() -> None:
    server = Server()
    client, _, _ = build(server)
    response = await client.send("other")
    assert not ok(response)  # answered "not authenticated", as it is for a read with no session
    assert server.methods == ["daemon.get_version"]


async def test_a_form_with_no_ended_answer_returns_the_answer_as_before() -> None:
    server = Server()
    client, _, _ = build(server, login=form(ended_answer=None))
    await client.send("status")
    server.live.clear()
    response = await client.send("status")
    assert not ok(response)
    assert server.methods == ["auth.login", "web.connected", "web.connected"]


async def test_an_answer_that_is_not_ended_is_never_renewed() -> None:
    server = Server()
    client, _, _ = build(server)
    for _ in range(5):
        assert ok(await client.send("status"))
    assert server.methods.count("auth.login") == 1


async def test_four_calls_on_one_ended_session_send_one_login_between_them() -> None:
    server = Server()
    cache = SessionCache()
    first, _, _ = build(server, cache)
    await first.send("status")
    await first.aclose()
    server.live.clear()  # the session every call below holds has ended
    lock = anyio.Lock()  # the process shares one gate lock for an instance
    results: list[bool] = []
    late = iter(range(100))

    async def slow(request: httpx.Request) -> httpx.Response:
        # The answers that the session ended come one after another, so a later one arrives
        # after an earlier call has logged in and stored a new session.
        if request.headers.get("cookie") == "_session_id=fakesession0001":
            await anyio.sleep(0.05 * next(late))
        return server(request)

    async def one() -> None:
        client, _, _ = build(server, cache, lock=lock, transport=httpx.MockTransport(slow))
        results.append(ok(await client.send("status")))
        await client.aclose()

    async with anyio.create_task_group() as group:
        for _ in range(4):
            group.start_soon(one)
    assert results == [True] * 4
    assert server.count == 2  # the first login, and one for all four calls


def test_a_session_is_dropped_only_if_it_is_still_the_one_the_call_used() -> None:
    cache = SessionCache()
    cache.put(KEY, Session("new", time.time() + 3600))
    cache.drop(KEY, only="old")
    assert cache.get(KEY) is not None
    cache.drop(KEY, only="new")
    assert cache.get(KEY) is None
    cache.put(KEY, Session("new", time.time() + 3600))
    cache.drop(KEY)  # no value given: dropped as before
    assert cache.get(KEY) is None

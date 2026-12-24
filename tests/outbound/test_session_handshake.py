"""A session id the service offers in a refusal (Transmission's 409), and a JSON-RPC login whose
password stands in ``params`` and whose refusal is an HTTP 200 (Deluge's ``result: false``): each
is sent as the service expects and is never repeated by itself, and each value it gives is held."""

from __future__ import annotations

import json
from collections.abc import Callable

import anyio
import httpx
import pytest

from mcparr.outbound.client import LoginWithheld, Response, ServiceClient, ServiceError
from mcparr.outbound.login import (
    MAX_SEEN,
    LoginAnswerUnexpected,
    LoginForm,
    LoginGate,
    LoginRejected,
    Session,
    SessionCache,
    SessionHandshake,
)
from mcparr.outbound.rules import BodyKind, FreeStr, JsonPin, RequestList, RequestRule

pytestmark = pytest.mark.anyio

BASE = "http://192.0.2.10:9091"
ID = "fakeSessionId0123456789abcdefABCDEF0123456789"
OTHER = "fakeOtherSessionId9876543210ZYXWVUTSRQPON"
HEADER = "X-Fake-Session-Id"
CALL = b'{"method":"session-get","arguments":{"fields":["version"]}}'

RPC = RequestList(
    kind="fakerpc",
    rules=(
        RequestRule(
            "status",
            "POST",
            "/rpc",
            body=BodyKind.JSON,
            json_body={"method": "session-get", "arguments": {"fields": ("version",)}},
        ),
    ),
)
HANDSHAKE = SessionHandshake(HEADER)


class Net:
    """A service that wants a session id: it answers 409 with the right one until it is sent."""

    def __init__(self, good: str = ID, offered: str | None = ID, status: int = 409) -> None:
        self.good, self.offered, self.status = good, offered, status
        self.requests: list[httpx.Request] = []
        # What each request carried when it was sent: the client sends one request object again.
        self.sent: list[tuple[str | None, bytes]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.sent.append((request.headers.get(HEADER), request.content))
        if request.headers.get(HEADER) == self.good:
            return httpx.Response(200, json={"result": "success"})
        headers = {} if self.offered is None else {HEADER: self.offered}
        return httpx.Response(self.status, headers=headers, text="<p>wants a session id</p>")


def client(net: Net, cache: SessionCache | None = None, **kwargs: object) -> ServiceClient:
    return ServiceClient(
        "main",
        BASE,
        RPC,
        transport=httpx.MockTransport(net),
        handshake=kwargs.pop("handshake", HANDSHAKE),  # type: ignore[arg-type]
        sessions=cache,
        **kwargs,  # type: ignore[arg-type]
    )


# --- the session id ----------------------------------------------------------------------------


async def test_a_409_with_a_session_id_is_answered_by_the_same_request_once_with_the_id() -> None:
    net = Net()
    c = client(net)
    answer = await c.send("status")
    await c.aclose()
    assert answer.status == 200
    assert [sent[0] for sent in net.sent] == [None, ID]
    assert [sent[1] for sent in net.sent] == [CALL, CALL]
    assert c.session_value == ID
    assert [r.method for r in net.requests] == ["POST", "POST"]


async def test_the_id_is_sent_with_every_later_request_of_the_client() -> None:
    net = Net()
    c = client(net)
    await c.send("status")
    await c.send("status")
    await c.send("status")
    await c.aclose()
    assert [sent[0] for sent in net.sent] == [None, ID, ID, ID]


async def test_an_id_the_service_no_longer_takes_is_replaced_once() -> None:
    net = Net()
    c = client(net)
    await c.send("status")
    net.good, net.offered = OTHER, OTHER
    await c.send("status")
    await c.aclose()
    assert [sent[0] for sent in net.sent] == [None, ID, ID, OTHER]


async def test_a_second_409_is_the_error_and_nothing_is_sent_a_third_time() -> None:
    net = Net(good="never")
    c = client(net)
    with pytest.raises(ServiceError) as raised:
        await c.send("status")
    await c.aclose()
    assert raised.value.status == 409
    assert len(net.requests) == 2
    assert ID not in str(raised.value)


@pytest.mark.parametrize(
    "offered", [None, "", "short", "has space in it 0123456789", "bad;id=0123456789", "x" * 129]
)
async def test_a_409_without_a_usable_id_is_the_error_and_is_not_repeated(
    offered: str | None,
) -> None:
    net = Net(offered=offered)
    c = client(net)
    with pytest.raises(ServiceError) as raised:
        await c.send("status")
    await c.aclose()
    assert raised.value.status == 409
    assert len(net.requests) == 1


@pytest.mark.parametrize("status", [400, 401, 403, 404, 500, 503])
async def test_any_other_refusal_that_carries_an_id_is_not_repeated(status: int) -> None:
    net = Net(status=status)
    c = client(net)
    with pytest.raises(ServiceError) as raised:
        await c.send("status")
    await c.aclose()
    assert raised.value.status == status
    assert len(net.requests) == 1
    assert net.sent[0][0] is None


async def test_a_client_with_no_handshake_takes_a_409_as_the_error_it_is() -> None:
    net = Net()
    c = client(net, handshake=None)
    with pytest.raises(ServiceError) as raised:
        await c.send("status")
    await c.aclose()
    assert (raised.value.status, len(net.requests)) == (409, 1)


async def test_a_streamed_read_takes_the_id_too() -> None:
    seen: list[object] = []

    def answer(request: httpx.Request) -> httpx.Response:
        if request.headers.get(HEADER) == ID:
            return httpx.Response(200, json=[{"n": 1}, {"n": 2}])
        return httpx.Response(409, headers={HEADER: ID})

    c = ServiceClient("main", BASE, RPC, transport=httpx.MockTransport(answer), handshake=HANDSHAKE)
    await c.send_each("status", seen.append)
    await c.aclose()
    assert seen == [{"n": 1}, {"n": 2}]


async def test_the_id_is_held_the_moment_it_is_taken_and_never_shown_in_an_error() -> None:
    cache = SessionCache()
    calls: list[int] = []
    cache.on_new = lambda: calls.append(1)
    net = Net(good="never")
    c = client(net, cache)
    with pytest.raises(ServiceError) as raised:
        await c.send("status")
    await c.aclose()
    assert cache.held_values() == (ID,)
    assert calls == [1]
    assert ID not in repr(raised.value) + str(raised.value)


async def test_the_handshake_alone_sends_no_login_and_stores_no_rejection() -> None:
    net = Net()
    c = client(net)
    assert c.can_sign_in is False
    await c.send("status")
    await c.aclose()
    assert all(r.url.path == "/rpc" for r in net.requests)


def test_a_handshake_is_made_with_a_plain_header_and_a_client_error_status() -> None:
    for header in ("", "Host Name", "X:Y", "x" * 65):
        with pytest.raises(ValueError, match="plain header"):
            SessionHandshake(header)
    for status in (200, 302, 500):
        with pytest.raises(ValueError, match="client error"):
            SessionHandshake(HEADER, status)


def test_a_header_that_changes_where_a_request_goes_cannot_carry_the_id() -> None:
    with pytest.raises(ValueError, match="cannot be set"):
        ServiceClient("main", BASE, RPC, handshake=SessionHandshake("Host"))


# --- a JSON-RPC login ----------------------------------------------------------------------------

COOKIE = "_session_id=0123456789abcdef0123456789abcdef0123"
PASSWORD = "fake-password-0000"
LOGIN_BODY: dict[str, JsonPin] = {
    "method": "auth.login",
    "params": (FreeStr("password", r"[^\x00-\x1f\x7f]{1,256}"),),
    "id": 1,
}
DELUGE = RequestList(
    kind="fakedeluge",
    rules=(
        RequestRule("login", "POST", "/json", body=BodyKind.JSON, json_body=LOGIN_BODY),
        RequestRule(
            "queue",
            "POST",
            "/json",
            body=BodyKind.JSON,
            json_body={"method": "core.get_session_status", "params": (("a",),), "id": 1},
        ),
    ),
)


def deluge_session(response: Response) -> Session:
    try:
        answer = json.loads(response.content)
    except ValueError:
        raise LoginAnswerUnexpected from None
    if not isinstance(answer, dict) or answer.get("error") is not None:
        raise LoginAnswerUnexpected
    if answer.get("result") is False:
        raise LoginRejected
    cookie = response.headers.get("set-cookie", "").split(";", 1)[0]
    if answer.get("result") is not True or not cookie:
        raise LoginAnswerUnexpected
    return Session(cookie, None)


FORM = LoginForm(
    rule="login",
    fields=lambda c: {"password": c["password"]},
    session=deluge_session,
    parts=frozenset({"password"}),
    session_required=True,
)


class Store:
    def __init__(self) -> None:
        self.rejected = False
        self.recorded = 0

    def record(self) -> None:
        self.rejected, self.recorded = True, self.recorded + 1


class Deluge:
    def __init__(self, login: Callable[[httpx.Request], httpx.Response]) -> None:
        self.login = login
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = json.loads(request.content)
        if body["method"] == "auth.login":
            return self.login(request)
        return httpx.Response(200, json={"id": 1, "result": {}, "error": None})

    @property
    def methods(self) -> list[str]:
        return [json.loads(r.content)["method"] for r in self.requests]


def good(_: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        json={"id": 1, "result": True, "error": None},
        headers={"set-cookie": f"{COOKIE}; Path=/; HttpOnly"},
    )


def wrong(_: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"id": 1, "result": False, "error": None})


def deluge_client(net: Deluge, store: Store, cache: SessionCache | None = None) -> ServiceClient:
    gate = LoginGate(
        form=FORM,
        credentials={"password": PASSWORD},
        is_rejected=lambda: store.rejected,
        record_rejection=store.record,
        lock=anyio.Lock(),
        sessions=cache,
        session_key="digest",
    )
    return ServiceClient("main", BASE, DELUGE, transport=httpx.MockTransport(net), login=gate)


async def test_the_password_stands_in_params_and_the_cookie_goes_with_each_read() -> None:
    net, store = Deluge(good), Store()
    c = deluge_client(net, store)
    await c.send("queue")
    await c.send("queue")
    await c.aclose()
    assert net.methods == ["auth.login", "core.get_session_status", "core.get_session_status"]
    assert json.loads(net.requests[0].content) == {
        "method": "auth.login",
        "params": [PASSWORD],
        "id": 1,
    }
    assert "cookie" not in net.requests[0].headers
    assert PASSWORD not in str(net.requests[0].url)
    assert [r.headers["cookie"] for r in net.requests[1:]] == [COOKIE, COOKIE]
    assert store.recorded == 0


async def test_a_password_with_quotes_and_unicode_stays_one_json_string() -> None:
    tricky = 'pa"ss\\",\u00e9"],"id":2,"x":["'
    net, store = Deluge(good), Store()
    gate = LoginGate(
        form=FORM,
        credentials={"password": tricky},
        is_rejected=lambda: False,
        record_rejection=store.record,
        lock=anyio.Lock(),
    )
    c = ServiceClient("main", BASE, DELUGE, transport=httpx.MockTransport(net), login=gate)
    await c.send("queue")
    await c.aclose()
    assert json.loads(net.requests[0].content) == {
        "method": "auth.login",
        "params": [tricky],
        "id": 1,
    }


async def test_result_false_is_a_rejection_stored_and_never_sent_again() -> None:
    net, store = Deluge(wrong), Store()
    c = deluge_client(net, store)
    with pytest.raises(ServiceError) as raised:
        await c.send("queue")
    assert raised.value.reason == "login rejected"
    assert store.recorded == 1
    with pytest.raises(LoginWithheld):
        await c.send("queue")
    await c.aclose()
    # Neither this client nor another with the same store sends the login again.
    other = deluge_client(net, store)
    with pytest.raises(LoginWithheld):
        await other.send("queue")
    await other.aclose()
    assert net.methods == ["auth.login"]
    assert store.recorded == 1


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(200, json={"id": 1, "result": None, "error": {"code": 1, "message": "x"}}),
        httpx.Response(200, json={"id": 1, "result": True, "error": None}),  # no cookie
        httpx.Response(200, json={"id": 1, "result": "yes", "error": None}),
        httpx.Response(200, text="<html>a proxy's page</html>"),
        httpx.Response(200, json=[True]),
    ],
    ids=["error", "no-cookie", "not-a-bool", "html", "list"],
)
async def test_an_answer_that_is_neither_a_login_nor_a_refusal_stores_nothing(
    answer: httpx.Response,
) -> None:
    net, store = Deluge(lambda _: answer), Store()
    c = deluge_client(net, store)
    with pytest.raises(ServiceError) as raised:
        await c.send("queue")
    await c.aclose()
    assert raised.value.reason == "unexpected login answer"
    assert store.recorded == 0


async def test_a_password_outside_the_login_pattern_is_not_sent() -> None:
    net, store = Deluge(good), Store()
    gate = LoginGate(
        form=FORM,
        credentials={"password": "line\nbreak"},
        is_rejected=lambda: False,
        record_rejection=store.record,
        lock=anyio.Lock(),
    )
    c = ServiceClient("main", BASE, DELUGE, transport=httpx.MockTransport(net), login=gate)
    with pytest.raises(Exception, match="off its rule") as raised:
        await c.send("queue")
    await c.aclose()
    assert net.requests == []
    assert "break" not in str(raised.value)


async def test_the_cookie_and_its_value_are_held_like_a_session() -> None:
    cache, net, store = SessionCache(), Deluge(good), Store()
    c = deluge_client(net, store, cache)
    await c.send("queue")
    await c.aclose()
    assert set(cache.held_values()) == {COOKIE, COOKIE.partition("=")[2]}


def test_a_cookie_is_held_whole_and_by_its_value_and_a_bearer_token_by_its_token() -> None:
    cache = SessionCache()
    cache.put(("d", "http", "h", 1, ""), Session(COOKIE, None))
    assert set(cache.held_values()) == {COOKIE, COOKIE.partition("=")[2]}
    bearer = SessionCache()
    bearer.put(("d", "http", "h", 1, ""), Session("Bearer fake.token=abcdef0123456789", None))
    assert set(bearer.held_values()) == {
        "Bearer fake.token=abcdef0123456789",
        "fake.token=abcdef0123456789",
    }


@pytest.mark.parametrize("short", ["S=abc", "name=", "name==0123456789", "a b=0123456789"])
def test_a_short_or_odd_cookie_is_held_whole_and_nothing_else_is_taken_from_it(short: str) -> None:
    cache = SessionCache()
    cache.hold(short)
    assert set(cache.held_values()) <= {short, short.rpartition(" ")[2]}


# --- a login that the session id answers ---------------------------------------------------------
# Transmission checks the credential before the session id: a good one is refused with the id (409),
# a wrong one with 401, so the 409 is the login's answer, and the id it offers is taken.

BASIC = {"Authorization": "Basic ZmFrZTpmYWtl"}
SIGN_IN = RequestList(
    kind="fakerpc",
    rules=(
        RequestRule(
            "login",
            "POST",
            "/rpc",
            body=BodyKind.JSON,
            json_body={"method": "session-get", "arguments": {"fields": ("version",)}},
        ),
        RequestRule(
            "status",
            "POST",
            "/rpc",
            body=BodyKind.JSON,
            json_body={
                "method": "session-get",
                "arguments": {"fields": ("version", "rpc-version")},
            },
        ),
    ),
)
SIGN_IN_FORM = LoginForm(
    rule="login", fields=lambda c: {}, session=lambda r: None, parts=frozenset({"username"})
)


class SignIn:
    """A service with a password: 401 for a wrong one, then 409 with the id, then 200."""

    def __init__(self, status: int | None = None) -> None:
        self.status = status
        self.sent: list[tuple[str | None, str | None]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        auth, sent_id = request.headers.get("authorization"), request.headers.get(HEADER)
        self.sent.append((auth, sent_id))
        if self.status is not None:
            return httpx.Response(self.status, headers={HEADER: ID})
        if auth != BASIC["Authorization"]:
            return httpx.Response(401, headers={"WWW-Authenticate": 'Basic realm="x"'})
        if sent_id != ID:
            return httpx.Response(409, headers={HEADER: ID})
        return httpx.Response(200, json={"result": "success"})


def sign_in_client(net: SignIn, store: Store, headers: dict[str, str]) -> ServiceClient:
    gate = LoginGate(
        form=SIGN_IN_FORM,
        credentials={"username": "fake"},
        is_rejected=lambda: store.rejected,
        record_rejection=store.record,
        lock=anyio.Lock(),
        session_key="digest",
    )
    return ServiceClient(
        "main",
        BASE,
        SIGN_IN,
        headers=headers,
        transport=httpx.MockTransport(net),
        handshake=HANDSHAKE,
        login=gate,
    )


async def test_a_good_credential_is_answered_with_the_id_and_the_read_then_goes_once() -> None:
    net, store = SignIn(), Store()
    c = sign_in_client(net, store, BASIC)
    answer = await c.send("status")
    await c.send("status")
    await c.aclose()
    assert answer.status == 200
    assert net.sent == [(BASIC["Authorization"], None)] + [(BASIC["Authorization"], ID)] * 2
    assert c.session_value == ID
    assert store.recorded == 0


async def test_a_wrong_credential_is_stored_once_and_the_read_is_not_sent() -> None:
    net, store = SignIn(), Store()
    c = sign_in_client(net, store, {"Authorization": "Basic d3Jvbmc6d3Jvbmc="})
    with pytest.raises(ServiceError) as raised:
        await c.send("status")
    await c.aclose()
    assert raised.value.status == 401
    assert len(net.sent) == 1
    assert store.recorded == 1
    # Another client with the same credential sends nothing at all.
    again = sign_in_client(net, store, {"Authorization": "Basic d3Jvbmc6d3Jvbmc="})
    with pytest.raises(LoginWithheld):
        await again.send("status")
    await again.aclose()
    assert len(net.sent) == 1
    assert store.recorded == 1


@pytest.mark.parametrize("status", [400, 403, 404, 421, 500])
async def test_any_other_refusal_of_the_login_is_an_error_and_stores_nothing(status: int) -> None:
    net, store = SignIn(status), Store()
    c = sign_in_client(net, store, BASIC)
    with pytest.raises(ServiceError) as raised:
        await c.send("status")
    await c.aclose()
    assert raised.value.status == status
    assert len(net.sent) == 1
    assert store.recorded == 0


async def test_a_409_that_offers_no_usable_id_does_not_pass_the_login() -> None:
    def no_id(request: httpx.Request) -> httpx.Response:
        net.sent.append((None, None))
        return httpx.Response(409, headers={HEADER: "short"})

    net, store = SignIn(), Store()
    c = ServiceClient(
        "main",
        BASE,
        SIGN_IN,
        headers=BASIC,
        transport=httpx.MockTransport(no_id),
        handshake=HANDSHAKE,
        login=LoginGate(
            form=SIGN_IN_FORM,
            credentials={"username": "fake"},
            is_rejected=lambda: store.rejected,
            record_rejection=store.record,
            lock=anyio.Lock(),
        ),
    )
    with pytest.raises(ServiceError) as raised:
        await c.send("status")
    await c.aclose()
    assert raised.value.status == 409
    assert len(net.sent) == 1
    assert store.recorded == 0


async def test_a_service_that_wants_no_id_still_logs_in() -> None:
    def open_door(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"result": "success"})

    store = Store()
    c = ServiceClient(
        "main",
        BASE,
        SIGN_IN,
        headers=BASIC,
        transport=httpx.MockTransport(open_door),
        handshake=HANDSHAKE,
        login=LoginGate(
            form=SIGN_IN_FORM,
            credentials={"username": "fake"},
            is_rejected=lambda: store.rejected,
            record_rejection=store.record,
            lock=anyio.Lock(),
        ),
    )
    assert (await c.send("status")).status == 200
    await c.aclose()
    assert c.session_value is None


def test_an_id_held_again_moves_to_the_newest_place_and_outlasts_the_ones_before_it() -> None:
    cache = SessionCache()
    cache.hold(ID)
    for number in range(MAX_SEEN - 1):
        cache.hold(f"fillerSessionId{number:08d}")
    # Held again: it is now the newest, and the oldest is another.
    cache.hold(ID)
    revision = cache.revision
    for number in range(5):
        cache.hold(f"laterSessionId{number:08d}")
    assert ID in cache.held_values()
    assert "fillerSessionId00000000" not in cache.held_values()
    assert len(cache.held_values()) == MAX_SEEN
    assert cache.revision == revision + 5


class Changed:
    """A service that answers the login with its id, and then refuses the read with ``status``
    (the password was changed between the two, or it checks it on every request)."""

    def __init__(self, status: int) -> None:
        self.status = status
        self.sent: list[str | None] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        sent_id = request.headers.get(HEADER)
        self.sent.append(sent_id)
        if sent_id != ID:
            return httpx.Response(409, headers={HEADER: ID})
        return httpx.Response(self.status, headers={"WWW-Authenticate": 'Basic realm="x"'})


async def test_a_read_refused_with_401_after_a_login_answered_by_the_id_is_a_stored_rejection() -> (
    None
):
    net, store = Changed(401), Store()
    c = sign_in_client(net, store, BASIC)  # type: ignore[arg-type]
    with pytest.raises(ServiceError) as raised:
        await c.send("status")
    await c.aclose()
    assert raised.value.status == 401
    assert net.sent == [None, ID]
    assert store.recorded == 1
    # The same password is never sent again, by this client or another.
    again = sign_in_client(net, store, BASIC)  # type: ignore[arg-type]
    with pytest.raises(LoginWithheld):
        await again.send("status")
    await again.aclose()
    assert net.sent == [None, ID]
    assert store.recorded == 1


@pytest.mark.parametrize("status", [403, 404, 421, 500])
async def test_a_read_refused_with_another_status_stores_no_rejection(status: int) -> None:
    net, store = Changed(status), Store()
    c = sign_in_client(net, store, BASIC)  # type: ignore[arg-type]
    with pytest.raises(ServiceError):
        await c.send("status")
    await c.aclose()
    assert store.recorded == 0


def test_only_transmission_uses_a_handshake_so_no_other_kind_reaches_the_new_branch() -> None:
    from mcparr.kinds import KINDS

    assert sorted(name for name, kind in KINDS.items() if kind.handshake is not None) == [
        "transmission"
    ]

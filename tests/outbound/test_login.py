"""A login before the first read, never sent again once rejected (PRD rule R1)."""

from __future__ import annotations

import contextlib
import dataclasses
import json
from collections.abc import Callable
from pathlib import Path

import anyio
import httpx
import pytest

from mcparr.credentials import open_credential_file
from mcparr.db import Database
from mcparr.kinds.base import Probe, ServiceKind
from mcparr.logins import LoginLocks, credential_hmac, is_login_withheld, login_gate
from mcparr.outbound.client import Response, ServiceClient, ServiceError
from mcparr.outbound.login import LoginForm, LoginGate, LoginRejected
from mcparr.outbound.rules import BodyKind, RequestList, RequestRule

pytestmark = pytest.mark.anyio

BASE = "http://192.0.2.10:8080"
CREDENTIALS = {"username": "fake-user", "password": "fake-password-0000"}
REQUESTS = RequestList(
    kind="fakelogin",
    rules=(
        RequestRule(
            "login",
            "POST",
            "/login",
            body=BodyKind.FORM,
            free_body=frozenset({"username", "password"}),
        ),
        RequestRule("status", "GET", "/status"),
        RequestRule("other", "GET", "/other"),
    ),
)


def session(response: Response) -> str | None:
    if response.content == b"Fails.":
        raise LoginRejected
    cookie = response.headers.get("set-cookie")
    return cookie.split(";", 1)[0] if cookie else None


FORM = LoginForm(
    rule="login",
    fields=lambda c: {"username": c["username"], "password": c["password"]},
    session=session,
)

type Answer = Callable[[httpx.Request], httpx.Response]


def ok(_: httpx.Request) -> httpx.Response:
    return httpx.Response(200, text="Ok.", headers={"set-cookie": "S=fake-session-0000; HttpOnly"})


class Net:
    def __init__(self, login: Answer = ok) -> None:
        self.login = login
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == "/login":
            return self.login(request)
        return httpx.Response(200, json={"version": "1.0"})

    @property
    def paths(self) -> list[str]:
        return [r.url.path for r in self.requests]


class Store:
    """An in-memory rejection store for one credential."""

    def __init__(self) -> None:
        self.rejected = False
        self.recorded = 0

    def record(self) -> None:
        self.rejected = True
        self.recorded += 1


def gate(store: Store, lock: anyio.Lock | None = None) -> LoginGate:
    return LoginGate(
        form=FORM,
        credentials=CREDENTIALS,
        is_rejected=lambda: store.rejected,
        record_rejection=store.record,
        lock=lock or anyio.Lock(),
    )


def client(net: Net, login: LoginGate | None, base: str = BASE) -> ServiceClient:
    return ServiceClient("main", base, REQUESTS, transport=httpx.MockTransport(net), login=login)


async def test_the_login_is_sent_once_before_the_first_read_and_its_cookie_after() -> None:
    net, store = Net(), Store()
    c = client(net, gate(store))
    await c.send("status")
    await c.send("other")
    await c.aclose()
    assert net.paths == ["/login", "/status", "/other"]
    login = net.requests[0]
    assert login.method == "POST"
    assert login.headers["content-type"] == "application/x-www-form-urlencoded"
    assert httpx.QueryParams(login.content.decode()) == httpx.QueryParams(CREDENTIALS)
    assert "cookie" not in login.headers
    assert [r.headers.get("cookie") for r in net.requests[1:]] == ["S=fake-session-0000"] * 2
    assert store.recorded == 0


async def test_a_streamed_read_logs_in_first_and_sends_the_cookie() -> None:
    sent: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if request.url.path == "/login":
            return ok(request)
        return httpx.Response(200, json=[{"n": 1}, {"n": 2}])

    seen: list[object] = []
    c = ServiceClient(
        "main", BASE, REQUESTS, transport=httpx.MockTransport(answer), login=gate(Store())
    )
    await c.send_each("status", seen.append)
    await c.aclose()
    assert seen == [{"n": 1}, {"n": 2}]
    assert [r.url.path for r in sent] == ["/login", "/status"]
    assert sent[1].headers["cookie"] == "S=fake-session-0000"


async def test_two_reads_at_once_log_in_once() -> None:
    net, store = Net(), Store()
    c = client(net, gate(store))
    async with anyio.create_task_group() as tg:
        tg.start_soon(c.send, "status")
        tg.start_soon(c.send, "other")
    await c.aclose()
    assert net.paths.count("/login") == 1
    assert sorted(net.paths) == ["/login", "/other", "/status"]


async def test_a_login_without_a_cookie_reads_without_one() -> None:
    net = Net(lambda _: httpx.Response(200, text="Ok."))
    c = client(net, gate(Store()))
    await c.send("status")
    await c.aclose()
    assert net.paths == ["/login", "/status"]
    assert "cookie" not in net.requests[1].headers


@pytest.mark.parametrize(
    "answer",
    [
        lambda _: httpx.Response(200, text="Fails."),
        lambda _: httpx.Response(401),
    ],
    ids=["fails-body", "401"],
)
async def test_a_rejected_login_is_stored_and_never_sent_again(answer: Answer) -> None:
    net, store = Net(answer), Store()
    c = client(net, gate(store))
    with pytest.raises(ServiceError) as raised:
        await c.send("status")
    assert raised.value.reason == "login rejected"
    assert store.recorded == 1
    # Neither this client nor a new one with the same store sends the login again.
    with pytest.raises(ServiceError) as again:
        await c.send("status")
    assert "change the credential" in again.value.reason
    await c.aclose()
    other = client(net, gate(store))
    with pytest.raises(ServiceError):
        await other.send("other")
    await other.aclose()
    assert net.paths == ["/login"]
    assert store.recorded == 1


async def test_a_banned_address_is_an_error_and_not_a_rejection() -> None:
    net, store = Net(lambda _: httpx.Response(403)), Store()
    c = client(net, gate(store))
    with pytest.raises(ServiceError) as raised:
        await c.send("status")
    await c.aclose()
    assert (raised.value.status, "banned" in raised.value.reason) == (403, True)
    assert store.recorded == 0
    assert net.paths == ["/login"]


@pytest.mark.parametrize("status", [500, 404, 302])
async def test_any_other_login_failure_is_an_error_and_not_a_rejection(status: int) -> None:
    net, store = Net(lambda _: httpx.Response(status)), Store()
    c = client(net, gate(store))
    with pytest.raises(ServiceError) as raised:
        await c.send("status")
    await c.aclose()
    assert raised.value.status == status
    assert store.recorded == 0
    assert net.paths == ["/login"]


async def test_an_unreachable_login_is_not_a_rejection() -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    net, store = Net(down), Store()
    c = client(net, gate(store))
    with pytest.raises(ServiceError) as raised:
        await c.send("status")
    await c.aclose()
    assert raised.value.reason == "unreachable"
    assert store.recorded == 0


async def test_a_cookie_that_is_not_a_header_value_is_refused() -> None:
    net = Net(lambda _: httpx.Response(200, headers=[(b"set-cookie", b"S=caf\xc3\xa9")]))
    c = client(net, gate(Store()))
    with pytest.raises(ServiceError) as raised:
        await c.send("status")
    await c.aclose()
    assert raised.value.reason == "unexpected login answer"
    assert net.paths == ["/login"]


async def test_a_rejection_is_stored_even_when_the_call_is_cancelled_meanwhile() -> None:
    """qBittorrent has counted the failure, so it is stored even if the call is cancelled."""
    net, store = Net(), Store()
    c = client(net, gate(store))
    with anyio.CancelScope() as scope:

        def rejected_and_cancelled(_: httpx.Request) -> httpx.Response:
            scope.cancel()
            return httpx.Response(401)

        net.login = rejected_and_cancelled
        with contextlib.suppress(ServiceError):
            await c.send("status")
    await c.aclose()
    assert store.recorded == 1


async def test_the_login_shares_the_deadline_of_the_read() -> None:
    async def never(_: httpx.Request) -> httpx.Response:
        await anyio.sleep_forever()
        raise AssertionError

    c = ServiceClient(
        "main",
        BASE,
        REQUESTS,
        transport=httpx.MockTransport(never),
        timeout=0.05,
        deadline=0.1,
        login=gate(Store()),
    )
    with pytest.raises(ServiceError) as raised:
        await c.send("status")
    await c.aclose()
    assert raised.value.reason == "timed out"


# --- the stored rejections --------------------------------------------------------------------


async def probe(client: ServiceClient) -> Probe:
    await client.send("status")
    return Probe(version=None)


def kind(**changes: object) -> ServiceKind:
    from mcparr.config import KindSchema
    from mcparr.kinds.servarr import NoOptions

    fields: dict[str, object] = {
        "schema": KindSchema(
            name="fakelogin",
            credential_parts=frozenset({"username", "password"}),
            required_parts=frozenset({"username", "password"}),
            options=NoOptions,
        ),
        "request_list": REQUESTS,
        "probe": probe,
        "probe_requests": ("status",),
        "login": FORM,
    }
    fields.update(changes)
    return ServiceKind(**fields)  # type: ignore[arg-type]


async def test_a_rejection_is_stored_per_credential_whatever_the_name_or_address(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "mcparr.db")
    credential_file = open_credential_file(tmp_path, create=True)
    net = Net(lambda _: httpx.Response(401))
    k = kind()
    c = client(net, login_gate(k, "main", CREDENTIALS, db, credential_file, LoginLocks()))
    with pytest.raises(ServiceError):
        await c.send("status")
    await c.aclose()
    digest = credential_hmac(credential_file, CREDENTIALS)
    assert db.is_login_rejected(digest)
    # The stored key is an HMAC: neither part of the credential is in it.
    assert CREDENTIALS["password"] not in digest
    assert CREDENTIALS["username"] not in digest
    # Another process (a new database handle) does not send it either.
    again = client(
        net,
        login_gate(
            k,
            "main",
            CREDENTIALS,
            Database(tmp_path / "mcparr.db"),
            credential_file,
            LoginLocks(),
        ),
    )
    with pytest.raises(ServiceError):
        await again.send("status")
    await again.aclose()
    assert net.paths == ["/login"]
    # Nor does the same instance under another name (#166): a rejection follows the credential
    # alone, not the name or the address.
    renamed = client(net, login_gate(k, "renamed", CREDENTIALS, db, credential_file, LoginLocks()))
    with pytest.raises(ServiceError):
        await renamed.send("status")
    await renamed.aclose()
    assert net.paths == ["/login"]
    # Nor does another address for it (a host name for an address, another case, a port).
    moved = client(
        net,
        login_gate(k, "main", CREDENTIALS, db, credential_file, LoginLocks()),
        base="HTTP://192.0.2.10:8080/",
    )
    with pytest.raises(ServiceError):
        await moved.send("status")
    await moved.aclose()
    assert net.paths == ["/login"]
    # A changed password or a changed user name logs in again.
    new_password = {**CREDENTIALS, "password": "fake-password-0001"}
    new_username = {**CREDENTIALS, "username": "fake-user-2"}
    for credentials in (new_password, new_username):
        gate = login_gate(k, "main", credentials, db, credential_file, LoginLocks())
        fresh = client(net, gate)
        with pytest.raises(ServiceError):
            await fresh.send("status")
        await fresh.aclose()
    assert net.paths == ["/login"] * 3
    sent = [httpx.QueryParams(r.content.decode()) for r in net.requests]
    assert [(p["username"], p["password"]) for p in sent] == [
        ("fake-user", "fake-password-0000"),
        ("fake-user", "fake-password-0001"),
        ("fake-user-2", "fake-password-0000"),
    ]


def test_a_retry_claims_its_login_and_clears_the_rejection_only_on_success(
    tmp_path: Path,
) -> None:
    # A retry the administrator confirmed (#46) claims one login under the gate's lock. The
    # rejection stays until that login succeeds, so it withholds the credential from every other
    # caller meanwhile, and a second retry confirmed at the same mark is withheld.
    db = Database(tmp_path / "mcparr.db")
    credential_file = open_credential_file(tmp_path, create=True)
    digest = credential_hmac(credential_file, CREDENTIALS)
    db.record_login_rejection("main", digest)
    assert is_login_withheld(kind(), CREDENTIALS, db, credential_file)
    plain = login_gate(kind(), "main", CREDENTIALS, db, credential_file, LoginLocks())
    assert plain is not None
    assert plain.is_rejected()
    mark = db.login_rejection_mark()
    gate = login_gate(kind(), "main", CREDENTIALS, db, credential_file, LoginLocks(), retry=mark)
    assert gate is not None
    assert not gate.is_rejected()
    assert db.is_login_rejected(digest)
    assert plain.is_rejected()
    late = login_gate(kind(), "main", CREDENTIALS, db, credential_file, LoginLocks(), retry=mark)
    assert late is not None
    assert late.is_rejected()
    gate.on_success()
    assert not db.is_login_rejected(digest)
    assert not is_login_withheld(kind(), CREDENTIALS, db, credential_file)
    # Rejected again: the same gate withholds it, and a plain gate's success clears nothing.
    gate.record_rejection()
    assert gate.is_rejected()
    plain.on_success()
    assert is_login_withheld(kind(), CREDENTIALS, db, credential_file)
    # A retry with no rejection to claim sends its login and clears nothing on success.
    other = {**CREDENTIALS, "password": "fake-password-0009"}
    fresh = login_gate(
        kind(), "main", other, db, credential_file, LoginLocks(), retry=db.login_rejection_mark()
    )
    assert fresh is not None
    assert not fresh.is_rejected()
    fresh.on_success()
    assert db.is_login_rejected(digest)
    # A kind with no login never withholds one.
    assert not is_login_withheld(kind(login=None), CREDENTIALS, db, credential_file)


def test_the_hmac_tells_the_username_from_the_password(tmp_path: Path) -> None:
    credential_file = open_credential_file(tmp_path, create=True)
    a = credential_hmac(credential_file, {"username": "ab", "password": "c"})
    b = credential_hmac(credential_file, {"username": "a", "password": "bc"})
    assert a != b
    assert a == credential_hmac(credential_file, {"password": "c", "username": "ab"})
    assert json.dumps(["ab", "c"]) not in a


def test_a_kind_without_a_login_has_no_gate(tmp_path: Path) -> None:
    db = Database(tmp_path / "mcparr.db")
    credential_file = open_credential_file(tmp_path, create=True)
    assert (
        login_gate(kind(login=None), "main", CREDENTIALS, db, credential_file, LoginLocks()) is None
    )


def test_every_narrowed_list_holds_the_login() -> None:
    k = kind()
    assert [r.name for r in k.narrowed(("status",)).rules] == ["login", "status"]
    assert [r.name for r in k.narrowed(()).rules] == ["login"]
    assert [r.name for r in kind(login=None).narrowed(("status",)).rules] == ["status"]


def test_a_login_rule_must_be_on_the_request_list() -> None:
    with pytest.raises(ValueError, match="login request"):
        kind(login=LoginForm(rule="nope", fields=FORM.fields, session=session))


def test_a_file_kind_has_no_list_to_narrow() -> None:
    with pytest.raises(ValueError, match="no request list"):
        kind(
            schema=dataclasses.replace(kind().schema, url_required=False),
            request_list=None,
            probe=None,
            probe_requests=(),
            login=None,
        ).narrowed(())


def test_logins_with_one_credential_share_a_lock_whatever_the_instance_is_called(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "mcparr.db")
    credential_file = open_credential_file(tmp_path, create=True)
    locks = LoginLocks()

    def lock(name: str, credentials: dict[str, str]) -> object:
        gate = login_gate(kind(), name, credentials, db, credential_file, locks)
        assert gate is not None
        return gate.lock

    assert lock("main", CREDENTIALS) is lock("renamed", dict(CREDENTIALS))
    assert lock("main", CREDENTIALS) is not lock("main", {**CREDENTIALS, "password": "x"})

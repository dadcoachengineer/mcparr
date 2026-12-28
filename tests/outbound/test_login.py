"""A login before the first read, never sent again once rejected (PRD rule R1)."""

from __future__ import annotations

import contextlib
import dataclasses
import json
import logging
import sqlite3
import time
import types
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import anyio
import anyio.lowlevel
import httpx
import pytest
from loop_clock import LoopClock, loop_clock

from mcparr import logins
from mcparr.credentials import CredentialFile, open_credential_file
from mcparr.db import Database, DatabaseError
from mcparr.kinds.base import Probe, ServiceKind
from mcparr.logins import LoginLocks, credential_hmac, is_login_withheld, login_gate
from mcparr.outbound.client import (
    DEFAULT_DEADLINE_SECONDS,
    DEFAULT_TIMEOUT_SECONDS,
    LoginWithheld,
    Response,
    ServiceClient,
    ServiceError,
)
from mcparr.outbound.login import LoginForm, LoginGate, LoginRejected, Session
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
        await anyio.sleep(20)  # with no cap nothing could end it: it ends itself
        raise AssertionError("the login was not cut")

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


class LateClose(httpx.AsyncByteStream):
    """An answer whose connection is still closing when the call's deadline passes, as a real one
    can be: a cancel lands there, after the status has arrived."""

    def __init__(self, clock: LoopClock, seconds: float) -> None:
        self.clock, self.seconds = clock, seconds

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b""

    async def aclose(self) -> None:
        await self.clock.forward(self.seconds)
        await anyio.lowlevel.checkpoint()  # a login cut by then ends here, its answer lost


async def test_a_login_cancelled_before_its_answer_waits_for_it_and_stores_a_rejection() -> None:
    # #286: qBittorrent counts a failed login whether or not MCParr waits for the answer. A cancel
    # that lands once the login is sent waits for it, so the rejection is stored, not lost.
    arrived, release = anyio.Event(), anyio.Event()

    async def held(_: httpx.Request) -> httpx.Response:
        arrived.set()
        await release.wait()
        return httpx.Response(401)

    store = Store()
    c = ServiceClient(
        "main", BASE, REQUESTS, transport=httpx.MockTransport(held), login=gate(store)
    )
    scope = anyio.CancelScope()

    async def call() -> None:
        with scope, contextlib.suppress(ServiceError):
            await c.send("status")

    async with anyio.create_task_group() as tg:
        tg.start_soon(call)
        await arrived.wait()
        scope.cancel()
        await anyio.sleep(0.05)
        release.set()
    await c.aclose()
    assert store.recorded == 1
    net = Net()
    again = client(net, gate(store))
    with pytest.raises(LoginWithheld):
        await again.send("status")
    await again.aclose()
    assert net.requests == []


async def test_a_rejection_that_arrives_as_the_deadline_fires_is_stored() -> None:
    # #286: the 401 has arrived, but the deadline fires while its connection closes. The login
    # gets one more timeout past the call's deadline to finish its answer, so it is stored.
    store = Store()
    with loop_clock(still=True) as clock:
        late = LateClose(clock, DEFAULT_DEADLINE_SECONDS + 1)
        c = ServiceClient(
            "main",
            BASE,
            REQUESTS,
            transport=httpx.MockTransport(lambda _: httpx.Response(401, stream=late)),
            login=gate(store),
        )
        with pytest.raises(ServiceError) as raised:
            await c.send("status")
        await c.aclose()
    assert raised.value.reason == "login rejected"
    assert store.recorded == 1


async def test_a_cancelled_login_with_no_answer_stores_nothing_and_ends_in_time() -> None:
    # #286: as for a login that times out, no answer says nothing about the credential: nothing
    # is stored and the next call logs in again. A cancel waits for the login only until the
    # call's deadline and one more timeout have passed.
    sent = anyio.Event()
    longest = DEFAULT_DEADLINE_SECONDS + DEFAULT_TIMEOUT_SECONDS

    async def never(_: httpx.Request) -> httpx.Response:
        sent.set()
        await anyio.sleep(longest + 20)  # with no cap nothing could end it: it ends itself
        raise AssertionError("the login was not cut")

    store = Store()
    c = ServiceClient(
        "main", BASE, REQUESTS, transport=httpx.MockTransport(never), login=gate(store)
    )
    scope = anyio.CancelScope()
    raised: list[ServiceError] = []

    async def call() -> None:
        with scope:
            try:
                await c.send("status")
            except ServiceError as error:
                raised.append(error)

    with loop_clock(still=True) as clock:
        async with anyio.create_task_group() as tg:
            tg.start_soon(call)
            await sent.wait()
            scope.cancel()
            await clock.forward(longest - 5)
            assert raised == []  # it still waits
            await clock.forward(5)
        await c.aclose()
    assert [e.reason for e in raised] == ["timed out"]
    assert store.recorded == 0
    net = Net()
    again = client(net, gate(store))
    await again.send("status")
    await again.aclose()
    assert net.paths == ["/login", "/status"]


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


# --- one login at a time across processes (#286) ----------------------------------------------


def a_process(
    tmp_path: Path, transport: httpx.AsyncBaseTransport, *, deadline: float = 30.0
) -> ServiceClient:
    """A client as another MCParr process on the same data directory makes it: its own database
    handle and its own locks, sharing only the database."""
    credential_file = open_credential_file(tmp_path, create=True)
    gate = login_gate(
        kind(),
        "main",
        CREDENTIALS,
        Database(tmp_path / "mcparr.db"),
        credential_file,
        LoginLocks(),
    )
    return ServiceClient(
        "main",
        BASE,
        REQUESTS,
        transport=transport,
        timeout=min(deadline, 10.0),
        deadline=deadline,
        login=gate,
    )


def leases(tmp_path: Path) -> int:
    with contextlib.closing(sqlite3.connect(tmp_path / "mcparr.db")) as conn:
        (count,) = conn.execute("SELECT COUNT(*) FROM login_leases").fetchone()
    return int(count)


async def test_two_processes_send_one_login_at_a_time_with_one_credential(
    tmp_path: Path,
) -> None:
    # #286: the server and a --stdio process each have their own locks. The lease in the shared
    # database makes the second wait for the first's outcome, so it finds the rejection stored
    # and sends no login of its own.
    arrived, release = anyio.Event(), anyio.Event()
    sent: list[str] = []

    async def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        if not arrived.is_set():
            arrived.set()
            await release.wait()
        return httpx.Response(401)

    transport = httpx.MockTransport(answer)
    first, second = a_process(tmp_path, transport), a_process(tmp_path, transport)
    errors: dict[str, ServiceError] = {}

    async def call(name: str, c: ServiceClient) -> None:
        try:
            await c.send("status")
        except ServiceError as error:
            errors[name] = error

    async with anyio.create_task_group() as tg:
        tg.start_soon(call, "first", first)
        await arrived.wait()
        tg.start_soon(call, "second", second)
        await until(lambda: waits_for_a_lease(second), "the second waits for the lease")
        assert sent == ["/login"]
        release.set()
    await first.aclose()
    await second.aclose()
    assert sent == ["/login"]
    assert errors["first"].reason == "login rejected"
    assert isinstance(errors["second"], LoginWithheld)
    assert leases(tmp_path) == 0


async def test_the_lease_outlasts_a_login_answered_in_its_grace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A login runs up to one timeout past its call's deadline (#286), so its lease must last
    # that long too: else a second process sends the credential the first is about to find
    # rejected.
    from mcparr.outbound import client as outbound

    # No timer of the loop fires while its clock stands still: the lease is asked again at once.
    monkeypatch.setattr(outbound, "LOGIN_LEASE_POLL_SECONDS", 0)
    sent: list[str] = []
    first_sent = anyio.Event()
    refused = anyio.Event()  # the second asked for the lease, and the first still had it

    async def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        first_sent.set()
        if len(sent) == 1:
            await refused.wait()
        return httpx.Response(401)

    transport = httpx.MockTransport(answer)
    first = a_process(tmp_path, transport)
    second = a_process(tmp_path, transport)
    gate = second._login
    assert gate is not None

    def take_lease(seconds: float) -> bool:
        taken = gate.take_lease(seconds)
        if not taken:
            anyio.from_thread.run_sync(refused.set)
        return taken

    second._login = dataclasses.replace(gate, take_lease=take_lease)

    async def call(c: ServiceClient) -> None:
        with contextlib.suppress(ServiceError):
            await c.send("status")

    with loop_clock(still=True) as clock:
        # The lease's end is a time of day, which moves on with the loop's clock.
        now = types.SimpleNamespace(time=lambda: time.time() + clock.ahead)
        monkeypatch.setattr(logins, "time", now)
        async with anyio.create_task_group() as tg:
            tg.start_soon(call, first)
            await first_sent.wait()
            await clock.forward(first._deadline + 1)  # past its deadline, inside its login's grace
            tg.start_soon(call, second)
        await first.aclose()
        await second.aclose()
    assert refused.is_set()
    assert sent == ["/login"]


async def test_the_lease_outlasts_the_longest_login_by_thirty_seconds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #286: a login can run one timeout past its call's deadline, and its outcome is then written
    # to the database: the lease keeps 30 s past both, for those writes. A fake clock fixes
    # the moment it is taken, so its end is read exactly and nothing sleeps.
    start = 1000.0
    monkeypatch.setattr(logins, "time", types.SimpleNamespace(time=lambda: start))
    db = Database(tmp_path / "mcparr.db")
    digest = credential_hmac(open_credential_file(tmp_path, create=True), CREDENTIALS)
    ends = start + 20.0 + 10.0 + 30.0  # deadline, timeout and the margin
    taken: list[tuple[bool, bool]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        # While the login is out, the lease is held until `ends`: not a moment sooner.
        if request.url.path == "/login":
            taken.append(
                (
                    db.take_login_lease(digest, "other", now=ends - 0.001, seconds=1),
                    db.take_login_lease(digest, "other", now=ends, seconds=1),
                )
            )
        return ok(request)

    c = a_process(tmp_path, httpx.MockTransport(answer), deadline=20.0)
    await c.send("status")
    await c.aclose()
    assert taken == [(False, True)]


async def test_a_lease_left_by_a_crashed_process_ends_on_its_own(tmp_path: Path) -> None:
    db = Database(tmp_path / "mcparr.db")
    digest = credential_hmac(open_credential_file(tmp_path, create=True), CREDENTIALS)
    assert db.take_login_lease(digest, "crashed", now=time.time(), seconds=0.3)
    net = Net()
    c = a_process(tmp_path, httpx.MockTransport(net))
    await c.send("status")
    await c.aclose()
    assert net.paths == ["/login", "/status"]
    assert leases(tmp_path) == 0


async def test_a_call_waits_for_another_process_login_no_longer_than_its_deadline(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "mcparr.db")
    digest = credential_hmac(open_credential_file(tmp_path, create=True), CREDENTIALS)
    assert db.take_login_lease(digest, "other", now=time.time(), seconds=60)
    net = Net()
    c = a_process(
        tmp_path, httpx.MockTransport(net)
    )  # its usual 30 s, moved past on the loop's clock
    errors: list[ServiceError] = []

    async def call() -> None:
        try:
            await c.send("status")
        except ServiceError as error:
            errors.append(error)

    with loop_clock(still=True) as clock:
        async with anyio.create_task_group() as tg:
            tg.start_soon(call)
            await until(lambda: waits_for_a_lease(c), "c waits for the lease")
            assert not errors  # it is waiting for the other process's lease
            await clock.forward(31.0)  # its time is over
            await until(lambda: errors, "the call ends")
    await c.aclose()
    (raised,) = errors
    # Not "timed out": the app was never asked, and the text says what the call waited for (#515).
    assert raised.reason.startswith("waited for another instance with the same login")
    assert raised.code == "waited"
    assert net.requests == []
    assert leases(tmp_path) == 1


async def test_a_lease_that_cannot_be_released_keeps_the_login_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # The lease then ends on its own; the caller still learns the login was rejected.
    def broken(*_: object) -> None:
        raise DatabaseError("database error: OperationalError SQLITE_BUSY")

    monkeypatch.setattr(Database, "release_login_lease", broken)
    c = a_process(tmp_path, httpx.MockTransport(Net(lambda _: httpx.Response(401))))
    with (
        caplog.at_level(logging.WARNING, logger="mcparr.logins"),
        pytest.raises(ServiceError) as raised,
    ):
        await c.send("status")
    await c.aclose()
    assert raised.value.reason == "login rejected"
    # The credential's lease and the app's: each is told, and each ends on its own.
    assert [r.getMessage() for r in caplog.records if r.name == "mcparr.logins"] == [
        "instance main: the login lease could not be released; it ends on its own"
    ] * 2
    assert leases(tmp_path) == 2


async def test_a_retry_waits_for_another_process_login_rather_than_be_withheld(
    tmp_path: Path,
) -> None:
    # The rejection a retry was confirmed to claim must not withhold it while it waits for the
    # lease: once it holds it, it claims the rejection and sends its one login (#46, #286).
    db = Database(tmp_path / "mcparr.db")
    credential_file = open_credential_file(tmp_path, create=True)
    digest = credential_hmac(credential_file, CREDENTIALS)
    db.record_login_rejection("main", digest)
    mark = db.login_rejection_mark()
    assert db.take_login_lease(digest, "other", now=time.time(), seconds=0.3)
    net = Net()
    gate = login_gate(kind(), "main", CREDENTIALS, db, credential_file, LoginLocks(), retry=mark)
    c = client(net, gate)
    await c.send("status")
    await c.aclose()
    assert net.paths == ["/login", "/status"]
    assert not db.is_login_rejected(digest)
    assert leases(tmp_path) == 0


async def test_the_gate_of_a_persons_test_ignores_the_pause_and_a_tool_call_keeps_it(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "mcparr.db")
    credential_file = open_credential_file(tmp_path, create=True)
    locks = LoginLocks()
    tool = login_gate(kind(), "main", CREDENTIALS, db, credential_file, locks)
    test = login_gate(kind(), "main", CREDENTIALS, db, credential_file, locks, testing=True)
    assert tool is not None
    assert test is not None
    assert (tool.honor_pause, test.honor_pause) == (True, False)
    assert tool.sessions is test.sessions is locks.sessions


# --- instances that share a login (#515) ----------------------------------------------------------


class Fleet:
    """Apps that share one credential, in one process: one database, one set of locks. Each app has
    its own fake network and its own address. An app in ``hung`` does not answer its login: it
    waits ``HANG`` seconds of the loop's clock, then times out as a real one does."""

    HANG = 10.0

    def __init__(
        self, tmp_path: Path, *, like: Fleet | None = None, form: LoginForm = FORM
    ) -> None:
        # ``like``: another process on the same data folder and the same apps, with locks of its
        # own, sharing the database and what the apps have seen.
        self.db: Database = like.db if like else Database(tmp_path / "mcparr.db")
        self.file: CredentialFile = (
            like.file if like else open_credential_file(tmp_path, create=True)
        )
        self.locks = LoginLocks()
        self.sent: list[tuple[str, str]] = like.sent if like else []
        self.hung: set[str] = like.hung if like else set()
        self.rejecting: set[str] = like.rejecting if like else set()
        self.erroring: set[str] = like.erroring if like else set()  # login answers an HTTP error
        self.error_status: list[int] = like.error_status if like else [503]
        self.slow_reads: set[str] = like.slow_reads if like else set()
        self.slow_reject: list[bool] = like.slow_reject if like else [False]
        self.form = form

    def address(self, name: str) -> str:
        return f"http://192.0.2.{10 + sorted({'a', 'b', 'c', 'd', 'e', name}).index(name)}:8080"

    async def answer(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        self.sent.append((host, request.url.path))
        if request.url.path == "/login":
            if host in self.hung:
                await anyio.sleep(self.HANG)
                raise httpx.ReadTimeout("no answer")
            if host in self.erroring:
                return httpx.Response(self.error_status[0])
            if host in self.rejecting:
                if self.slow_reject[0]:
                    # Long enough for a call in another thread or process to ask the database.
                    await anyio.sleep(0.05)
                return httpx.Response(401)
            return ok(request)
        if host in self.slow_reads:
            await anyio.sleep(self.HANG)
        return httpx.Response(200, json={"version": "1.0"})

    def client(
        self, name: str, base: str, *, deadline: float = 30.0, leases: bool = True
    ) -> ServiceClient:
        gate = login_gate(kind(login=self.form), name, CREDENTIALS, self.db, self.file, self.locks)
        if gate is not None and not leases:
            # Without the database's leases, what keeps logins to one app in line is the lock.
            gate = dataclasses.replace(
                gate, take_lease=lambda _: True, take_app_lease=lambda *_: True
            )
        return ServiceClient(
            name,
            base,
            REQUESTS,
            transport=httpx.MockTransport(self.answer),
            timeout=min(deadline, 10.0),
            deadline=deadline,
            login=gate,
        )

    def logins(self, host: str | None = None) -> int:
        return sum(1 for h, p in self.sent if p == "/login" and host in (None, h))

    def reads(self, host: str) -> int:
        return self.sent.count((host, "/status"))

    def queued(self) -> int:
        """How many calls stand in line for this credential's turn."""
        lock = self.locks(credential_hmac(self.file, CREDENTIALS))
        return lock.statistics().tasks_waiting

    async def login_sent(self, host: str) -> None:
        await until(lambda: self.logins(host), f"{host} is sent its login")

    async def in_line(self, count: int) -> None:
        await until(lambda: self.queued() == count, f"{count} calls in line for the turn")

    async def reading(self, host: str, count: int = 1) -> None:
        await until(lambda: self.reads(host) == count, f"{count} reads of {host}")


APPS = {name: f"http://192.0.2.{n}:8080" for n, name in enumerate("abcde", start=11)}


GIVE_UP = 60.0  # real seconds: a state not reached by then is a real fault, not a slow machine
LONG = 3600.0  # a deadline for calls that wait in line, where no deadline is what is tested


async def until(state: Callable[[], object], what: str) -> None:
    """Let every task run until ``state`` is true, however long its worker threads take (a login's
    database calls). It waits for that state, never for the loop to be quiet, and sets no timer of
    the loop, whose clock may stand still."""
    give_up = time.monotonic() + GIVE_UP
    while not state():
        assert time.monotonic() < give_up, f"never happened: {what}"
        time.sleep(0.001)  # lets the worker threads run
        await anyio.lowlevel.checkpoint()


def waits_for_a_lease(c: ServiceClient) -> bool:
    """Whether a call of ``c`` waits for a lease another process holds."""
    return c._waiting is not None and c._waiting.holder == "another MCParr process"


async def one_call(c: ServiceClient, results: dict[str, str], key: str) -> None:
    try:
        await c.send("status")
        results[key] = "ok"
    except ServiceError as error:
        results[key] = f"{error.code}: {error.reason}"
    finally:
        await c.aclose()


async def test_an_accepted_login_does_not_wait_for_another_app_that_hangs(tmp_path: Path) -> None:
    fleet = Fleet(tmp_path)
    first = fleet.client("a", APPS["a"])
    await first.send("status")  # app a accepts the credential
    await first.aclose()
    fleet.hung.add("192.0.2.12")  # app b: its login does not answer
    results: dict[str, str] = {}
    with loop_clock(still=True) as clock:
        async with anyio.create_task_group() as tg:
            tg.start_soon(one_call, fleet.client("b", APPS["b"]), results, "b")
            await fleet.login_sent("192.0.2.12")
            # A new call to app a, while b's login is unanswered: it is answered at once.
            await one_call(fleet.client("a", APPS["a"]), results, "a")
            assert results == {"a": "ok"}
            await clock.forward(Fleet.HANG)
    assert results["a"] == "ok"
    assert results["b"].startswith("timed out")  # only the app that did not answer
    assert fleet.logins("192.0.2.11") == 2  # a's own, once for each call


async def test_an_acceptance_is_for_one_app_not_for_every_app_with_the_login(
    tmp_path: Path,
) -> None:
    fleet = Fleet(tmp_path)
    first = fleet.client("a", APPS["a"])
    await first.send("status")
    await first.aclose()
    fleet.hung.add("192.0.2.12")
    results: dict[str, str] = {}
    with loop_clock(still=True) as clock:
        async with anyio.create_task_group() as tg:
            tg.start_soon(one_call, fleet.client("b", APPS["b"]), results, "b")
            await fleet.login_sent("192.0.2.12")
            # App c has not accepted it: its login waits for b's, and none is sent to it yet.
            tg.start_soon(one_call, fleet.client("c", APPS["c"]), results, "c")
            await fleet.in_line(1)
            assert fleet.logins("192.0.2.13") == 0
            await clock.forward(Fleet.HANG)
    assert results["c"] == "ok"
    assert results["b"].startswith("timed out")


async def test_a_call_that_waited_is_not_called_timed_out_and_names_who_it_waited_for(
    tmp_path: Path,
) -> None:
    fleet = Fleet(tmp_path)
    fleet.hung.add("192.0.2.12")
    results: dict[str, str] = {}
    with loop_clock(still=True) as clock:
        async with anyio.create_task_group() as tg:
            tg.start_soon(one_call, fleet.client("b", APPS["b"], deadline=30.0), results, "b")
            await fleet.login_sent("192.0.2.12")
            # c's own deadline is shorter than the hanging login: it ends while it waits.
            tg.start_soon(one_call, fleet.client("c", APPS["c"], deadline=5.0), results, "c")
            await fleet.in_line(1)
            await clock.forward(5.5)
            await until(lambda: "c" in results, "c is answered")
            assert results["c"].startswith("waited: waited for another instance")
            assert "(b)" in results["c"]
            assert "timed out" not in results["c"]
            await clock.forward(Fleet.HANG)
    assert results["b"].startswith("timed out: timed out")
    assert fleet.logins("192.0.2.13") == 0  # c's app was never asked


async def test_five_apps_with_one_login_and_one_hanging_wait_together_and_none_is_broken(
    tmp_path: Path,
) -> None:
    fleet = Fleet(tmp_path)
    fleet.hung.add("192.0.2.11")
    results: dict[str, str] = {}
    with loop_clock(still=True) as clock:
        async with anyio.create_task_group() as tg:
            tg.start_soon(one_call, fleet.client("a", APPS["a"]), results, "a")
            await fleet.login_sent("192.0.2.11")
            for name in "bcde":
                tg.start_soon(one_call, fleet.client(name, APPS[name]), results, name)
            await fleet.in_line(4)
            # One wait of one login's timeout for all four together, not one each.
            await clock.forward(Fleet.HANG)
            ahead = clock.ahead
    assert ahead == Fleet.HANG
    assert results["a"].startswith("timed out")
    assert {results[n] for n in "bcde"} == {"ok"}
    assert fleet.logins() == 5  # a's that did not answer, then one for each of the others


async def test_twenty_calls_at_once_with_a_new_wrong_login_send_exactly_one(
    tmp_path: Path,
) -> None:
    fleet = Fleet(tmp_path)
    fleet.rejecting.update({"192.0.2.11", "192.0.2.12"})
    results: dict[str, str] = {}
    async with anyio.create_task_group() as tg:
        for n in range(20):
            name = "ab"[n % 2]
            tg.start_soon(
                one_call, fleet.client(name, APPS[name], deadline=LONG), results, f"{name}{n}"
            )
    assert fleet.logins() == 1
    assert sum(1 for r in results.values() if r.endswith("login rejected")) == 1
    assert sum(1 for r in results.values() if "change the credential" in r) == 19


async def test_a_rejection_ends_what_was_accepted_at_every_app(tmp_path: Path) -> None:
    fleet = Fleet(tmp_path)
    for name in "ab":
        c = fleet.client(name, APPS[name])
        await c.send("status")
        await c.aclose()
    # App a's password changes: the next login there is rejected, and is stored.
    fleet.rejecting.add("192.0.2.11")
    results: dict[str, str] = {}
    await one_call(fleet.client("a", APPS["a"]), results, "a")
    assert results["a"].endswith("login rejected")
    # The acceptance of app b is ended too, not only a's.
    address_b = ServiceClient(
        "b",
        APPS["b"],
        REQUESTS,
        login=login_gate(kind(), "b", CREDENTIALS, fleet.db, fleet.file, fleet.locks),
    )
    gate_b = address_b._login
    assert gate_b is not None
    key_b = address_b._address_key(gate_b)
    assert key_b is not None
    assert not fleet.locks.standing.is_accepted(key_b)
    await address_b.aclose()
    before = fleet.logins()
    # App b accepted before, but the credential is now stored as rejected: none is sent to it.
    await one_call(fleet.client("b", APPS["b"]), results, "b")
    assert "change the credential" in results["b"]
    assert fleet.logins() == before


async def test_a_changed_credential_is_not_accepted_anywhere_yet(tmp_path: Path) -> None:
    fleet = Fleet(tmp_path)
    c = fleet.client("a", APPS["a"])
    await c.send("status")
    await c.aclose()
    other = {"username": "fake-user", "password": "another-password-1"}
    changed = login_gate(kind(), "a", other, fleet.db, fleet.file, fleet.locks)
    assert changed is not None
    again = ServiceClient(
        "a", APPS["a"], REQUESTS, transport=httpx.MockTransport(fleet.answer), login=changed
    )
    address = again._address_key(changed)
    assert address is not None
    assert not changed.standing.is_accepted(address)
    # And a restart: a new set of locks knows no acceptance.
    fresh = login_gate(kind(), "a", CREDENTIALS, fleet.db, fleet.file, LoginLocks())
    assert fresh is not None
    assert not fresh.standing.is_accepted(address)
    await again.aclose()


# --- what an accepted app still keeps (#515) ------------------------------------------------------

PAUSING = dataclasses.replace(FORM, backoff_seconds=60.0)


async def accepted(fleet: Fleet, name: str) -> None:
    c = fleet.client(name, APPS[name])
    await c.send("status")
    await c.aclose()


async def test_an_accepted_app_that_answers_a_login_with_an_error_is_paused_not_hammered(
    tmp_path: Path,
) -> None:
    fleet = Fleet(tmp_path, form=PAUSING)
    await accepted(fleet, "a")
    fleet.erroring.add("192.0.2.11")
    results: dict[str, str] = {}
    for n in range(5):
        await one_call(fleet.client("a", APPS["a"]), results, f"a{n}")
    assert fleet.logins("192.0.2.11") == 2  # the first, accepted, and one that got the 503
    assert sum(1 for r in results.values() if "503" in r or "HTTP" in r) <= 1
    assert sum(1 for r in results.values() if "none is sent" in r) == 4


async def test_twenty_calls_after_a_password_changed_send_one_login(tmp_path: Path) -> None:
    fleet = Fleet(tmp_path)
    await accepted(fleet, "a")
    fleet.rejecting.add("192.0.2.11")
    fleet.slow_reject[0] = True
    results: dict[str, str] = {}
    async with anyio.create_task_group() as tg:
        for n in range(20):
            tg.start_soon(one_call, fleet.client("a", APPS["a"], deadline=LONG), results, f"a{n}")
    assert fleet.logins("192.0.2.11") == 2  # the accepted one, and one that was rejected


async def test_two_processes_send_one_login_after_a_password_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcparr.outbound import client as outbound

    monkeypatch.setattr(outbound, "LOGIN_LEASE_POLL_SECONDS", 0.001)
    server = Fleet(tmp_path)
    stdio = Fleet(tmp_path, like=server)
    await accepted(server, "a")
    await accepted(stdio, "a")
    fleet_logins = server.logins("192.0.2.11")
    server.rejecting.add("192.0.2.11")
    server.slow_reject[0] = True
    results: dict[str, str] = {}
    async with anyio.create_task_group() as tg:
        tg.start_soon(one_call, server.client("a", APPS["a"]), results, "server")
        tg.start_soon(one_call, stdio.client("a", APPS["a"]), results, "stdio")
    assert server.logins("192.0.2.11") == fleet_logins + 1
    assert sorted(
        r.endswith("login rejected") or "change the credential" in r for r in results.values()
    ) == [True, True]


async def test_a_retry_does_not_take_the_accepted_way(tmp_path: Path) -> None:
    fleet = Fleet(tmp_path)
    await accepted(fleet, "a")
    fleet.hung.add("192.0.2.12")
    results: dict[str, str] = {}
    gate = login_gate(
        kind(),
        "a",
        CREDENTIALS,
        fleet.db,
        fleet.file,
        fleet.locks,
        retry=fleet.db.login_rejection_mark(),
    )
    assert gate is not None
    retry = ServiceClient(
        "a",
        APPS["a"],
        REQUESTS,
        transport=httpx.MockTransport(fleet.answer),
        login=gate,
    )
    before = fleet.logins("192.0.2.11")
    with loop_clock(still=True) as clock:
        async with anyio.create_task_group() as tg:
            tg.start_soon(one_call, fleet.client("b", APPS["b"]), results, "b")
            await fleet.login_sent("192.0.2.12")
            tg.start_soon(one_call, retry, results, "retry")
            await fleet.in_line(1)
            # b's login holds the credential's turn: a retry of app a waits for it.
            assert fleet.logins("192.0.2.11") == before
            await clock.forward(Fleet.HANG)
    assert results["retry"] == "ok"


async def test_a_call_that_got_its_turn_and_then_ran_out_of_time_reading_is_timed_out(
    tmp_path: Path,
) -> None:
    fleet = Fleet(tmp_path)
    fleet.hung.add("192.0.2.12")
    fleet.slow_reads.add("192.0.2.13")
    results: dict[str, str] = {}
    with loop_clock(still=True) as clock:
        async with anyio.create_task_group() as tg:
            tg.start_soon(one_call, fleet.client("b", APPS["b"]), results, "b")
            await fleet.login_sent("192.0.2.12")
            tg.start_soon(one_call, fleet.client("c", APPS["c"], deadline=12.0), results, "c")
            await fleet.in_line(1)
            await clock.forward(Fleet.HANG)  # b gives up, c has its turn, logs in, reads slowly
            await fleet.reading("192.0.2.13")
            await clock.forward(3.0)  # c's own time (12 s) is over
            await until(lambda: "c" in results, "c is answered")
    assert results["c"].startswith("timed out: timed out")


async def test_an_acceptance_ends_when_another_process_stored_a_rejection(
    tmp_path: Path,
) -> None:
    fleet = Fleet(tmp_path)
    await accepted(fleet, "a")
    c = fleet.client("a", APPS["a"])
    gate = c._login
    assert gate is not None
    address = c._address_key(gate)
    assert address is not None
    assert fleet.locks.standing.is_accepted(address)
    digest = credential_hmac(fleet.file, CREDENTIALS)
    fleet.db.record_login_rejection("elsewhere", digest)  # a process that is not this one
    with pytest.raises(LoginWithheld):
        await c.send("status")
    await c.aclose()
    assert not fleet.locks.standing.is_accepted(address)


async def test_the_wait_names_whoever_holds_the_turn_at_the_end(tmp_path: Path) -> None:
    fleet = Fleet(tmp_path)
    fleet.hung.update({"192.0.2.12", "192.0.2.13"})
    results: dict[str, str] = {}
    with loop_clock(still=True) as clock:
        async with anyio.create_task_group() as tg:
            tg.start_soon(one_call, fleet.client("b", APPS["b"]), results, "b")
            await fleet.login_sent("192.0.2.12")
            tg.start_soon(one_call, fleet.client("c", APPS["c"]), results, "c")
            await fleet.in_line(1)
            tg.start_soon(one_call, fleet.client("d", APPS["d"], deadline=12.0), results, "d")
            await fleet.in_line(2)  # d waits for b, who holds the turn
            await clock.forward(Fleet.HANG)  # b gives up, and c takes the turn
            await fleet.login_sent("192.0.2.13")
            await clock.forward(2.5)  # d's time (12 s) is over, while c holds the turn
            await until(lambda: "d" in results, "d is answered")
            assert "(c)" in results["d"]
            assert "(b)" not in results["d"]
            await clock.forward(Fleet.HANG)


async def test_stack_health_says_waited_when_its_own_end_comes_first(tmp_path: Path) -> None:
    from mcparr.tools.stack import PROBE_DEADLINE_SECONDS, run_probe

    fleet = Fleet(tmp_path)
    fleet.hung.update({"192.0.2.11", "192.0.2.12"})
    results: dict[str, str] = {}
    out: list[object] = []

    async def probe_c() -> None:
        out.append(await run_probe(kind(), fleet.client("c", APPS["c"]), "c"))

    with loop_clock(still=True) as clock:
        async with anyio.create_task_group() as tg:
            tg.start_soon(one_call, fleet.client("a", APPS["a"]), results, "a")
            await fleet.login_sent("192.0.2.11")
            tg.start_soon(one_call, fleet.client("b", APPS["b"]), results, "b")
            await fleet.in_line(1)
            tg.start_soon(probe_c)
            await fleet.in_line(2)
            await clock.forward(PROBE_DEADLINE_SECONDS + 0.5)
            await until(lambda: out, "the probe of c ends")
            await clock.forward(Fleet.HANG)
            await fleet.login_sent("192.0.2.12")
            await clock.forward(Fleet.HANG)
    [result] = out
    assert getattr(result, "reason", None) == "waited"
    assert "this app was not asked" in str(getattr(result, "detail", ""))
    assert fleet.logins("192.0.2.13") == 0


async def test_twenty_calls_in_one_process_after_a_password_changed_need_no_lease(
    tmp_path: Path,
) -> None:
    fleet = Fleet(tmp_path)
    await accepted(fleet, "a")
    fleet.rejecting.add("192.0.2.11")
    fleet.slow_reject[0] = True
    results: dict[str, str] = {}
    async with anyio.create_task_group() as tg:
        for n in range(20):
            tg.start_soon(
                one_call,
                fleet.client("a", APPS["a"], deadline=LONG, leases=False),
                results,
                f"a{n}",
            )
    assert fleet.logins("192.0.2.11") == 2


async def test_a_call_that_found_the_session_after_waiting_is_timed_out_if_its_read_is_slow(
    tmp_path: Path,
) -> None:
    form = dataclasses.replace(
        FORM, session=lambda _: Session("S=fake-session-0000", time.time() + 3600)
    )
    fleet = Fleet(tmp_path, form=form)
    fleet.hung.add("192.0.2.12")
    fleet.slow_reads.add("192.0.2.13")
    results: dict[str, str] = {}
    with loop_clock(still=True) as clock:
        async with anyio.create_task_group() as tg:
            tg.start_soon(one_call, fleet.client("b", APPS["b"]), results, "b")
            await fleet.login_sent("192.0.2.12")
            tg.start_soon(one_call, fleet.client("c", APPS["c"]), results, "first")
            await fleet.in_line(1)
            tg.start_soon(one_call, fleet.client("c", APPS["c"], deadline=12.0), results, "second")
            await fleet.in_line(2)
            await clock.forward(Fleet.HANG)  # b gives up; the first logs in, the second finds it
            await fleet.reading("192.0.2.13", 2)
            await clock.forward(3.0)  # the second's time (12 s) is over, in its slow read
            await until(lambda: "second" in results, "second is answered")
            assert results["second"].startswith("timed out: timed out")
            await clock.forward(Fleet.HANG)


# --- the leases of a login (#515) -----------------------------------------------------------------


def lease_rows(tmp_path: Path) -> int:
    return leases(tmp_path)


async def test_one_process_accepted_and_the_other_not_send_one_login_after_a_password_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcparr.outbound import client as outbound

    monkeypatch.setattr(outbound, "LOGIN_LEASE_POLL_SECONDS", 0.001)
    server = Fleet(tmp_path)
    stdio = Fleet(tmp_path, like=server)
    await accepted(server, "a")  # the server accepted; stdio has just started
    before = server.logins("192.0.2.11")
    server.rejecting.add("192.0.2.11")
    server.slow_reject[0] = True
    results: dict[str, str] = {}
    async with anyio.create_task_group() as tg:
        tg.start_soon(one_call, server.client("a", APPS["a"]), results, "server")
        tg.start_soon(one_call, stdio.client("a", APPS["a"]), results, "stdio")
    assert server.logins("192.0.2.11") == before + 1
    assert lease_rows(tmp_path) == 0


async def test_every_lease_is_given_back_after_a_login_whichever_way_it_ends(
    tmp_path: Path,
) -> None:
    fleet = Fleet(tmp_path)
    await accepted(fleet, "a")  # not accepted before: the credential's lease and the app's
    assert lease_rows(tmp_path) == 0
    await accepted(fleet, "a")  # accepted: the app's alone
    assert lease_rows(tmp_path) == 0
    # A login that does not answer, from another process: it holds its leases while it waits (the
    # test reaches that login before it moves the clock) and gives them back when it times out.
    other = Fleet(tmp_path, like=fleet)
    fleet.hung.add("192.0.2.13")
    got: dict[str, str] = {}
    with loop_clock(still=True) as clock:
        async with anyio.create_task_group() as tg:
            tg.start_soon(one_call, other.client("c", APPS["c"]), got, "c")
            await fleet.login_sent("192.0.2.13")
            assert lease_rows(tmp_path) > 0
            await clock.forward(Fleet.HANG)  # no answer
    assert got["c"].startswith("timed out")
    assert lease_rows(tmp_path) == 0
    fleet.hung.clear()
    for status in (500, 503):  # a login the app answers with a server error
        fleet.erroring.add("192.0.2.14")
        fleet.error_status[0] = status
        got.clear()
        await one_call(fleet.client("d", APPS["d"]), got, "d")
        assert got["d"].startswith("app error"), got  # not accepted, not rejected
        assert lease_rows(tmp_path) == 0
    fleet.erroring.clear()
    fleet.rejecting.add("192.0.2.12")
    await one_call(fleet.client("b", APPS["b"]), {}, "b")  # rejected
    assert lease_rows(tmp_path) == 0


async def test_one_app_lease_does_not_hold_up_another_app(tmp_path: Path) -> None:
    fleet = Fleet(tmp_path)
    for name in "ab":
        await accepted(fleet, name)
    digest = credential_hmac(fleet.file, CREDENTIALS)
    probe_a = fleet.client("a", APPS["a"])
    gate = probe_a._login
    assert gate is not None
    address_a = probe_a._address_key(gate)
    assert address_a is not None
    await probe_a.aclose()
    # Another process holds app a's lease: a call to app b is not held up by it.
    assert fleet.db.take_login_lease(
        logins.app_lease_key(digest, address_a), "other", now=time.time(), seconds=60
    )
    results: dict[str, str] = {}
    await one_call(fleet.client("b", APPS["b"]), results, "b")
    assert results["b"] == "ok"
    assert logins.app_lease_key(digest, address_a) != digest


def test_a_holder_is_only_taken_away_by_its_own_instance() -> None:
    from mcparr.outbound.login import LoginStanding

    standing = LoginStanding()
    standing.hold("k", "b")
    standing.release("k", "c")  # c was not the holder
    assert standing.holder("k") == "b"
    standing.release("k", "b")
    assert standing.holder("k") is None


async def test_a_call_that_waited_for_a_lease_is_timed_out_if_its_read_is_slow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcparr.outbound import client as outbound

    monkeypatch.setattr(outbound, "LOGIN_LEASE_POLL_SECONDS", 0)  # no timer of the loop
    fleet = Fleet(tmp_path)
    fleet.slow_reads.add("192.0.2.13")
    digest = credential_hmac(fleet.file, CREDENTIALS)
    assert fleet.db.take_login_lease(digest, "other", now=time.time(), seconds=600)
    results: dict[str, str] = {}
    c = fleet.client("c", APPS["c"], deadline=6.0)
    with loop_clock(still=True) as clock:
        async with anyio.create_task_group() as tg:
            tg.start_soon(one_call, c, results, "c")
            await until(lambda: waits_for_a_lease(c), "c waits for the lease")
            assert fleet.logins() == 0  # it waits for the other process's lease
            fleet.db.release_login_lease(digest, "other")
            await fleet.reading("192.0.2.13")
            await clock.forward(6.5)  # its time (6 s) is over, in the slow read after its login
            await until(lambda: "c" in results, "c is answered")
            assert results["c"].startswith("timed out: timed out")
            await clock.forward(Fleet.HANG)


async def test_a_lease_wait_ends_withheld_when_another_process_stored_a_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcparr.outbound import client as outbound

    monkeypatch.setattr(outbound, "LOGIN_LEASE_POLL_SECONDS", 0.001)
    fleet = Fleet(tmp_path)
    await accepted(fleet, "a")
    probe_a = fleet.client("a", APPS["a"])
    gate = probe_a._login
    assert gate is not None
    address_a = probe_a._address_key(gate)
    assert address_a is not None
    await probe_a.aclose()
    digest = credential_hmac(fleet.file, CREDENTIALS)
    app_key = logins.app_lease_key(digest, address_a)
    assert fleet.db.take_login_lease(app_key, "other", now=time.time(), seconds=600)
    results: dict[str, str] = {}
    before = fleet.logins()
    a = fleet.client("a", APPS["a"])
    async with anyio.create_task_group() as tg:
        tg.start_soon(one_call, a, results, "a")
        await until(lambda: waits_for_a_lease(a), "a waits for the lease")
        assert fleet.locks.standing.is_accepted(address_a)
        fleet.db.record_login_rejection("elsewhere", digest)  # another process's rejection
    assert "change the credential" in results["a"]
    assert fleet.logins() == before
    assert not fleet.locks.standing.is_accepted(address_a)

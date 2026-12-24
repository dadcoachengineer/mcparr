"""Sessions with an end time: kept in memory, never sent to another address, forgotten when a
read refuses them, and a login not sent again soon after one that failed without a refusal."""

from __future__ import annotations

from collections.abc import AsyncIterator

import anyio
import httpx
import pytest

from mcparr.outbound.client import (
    DEFAULT_DEADLINE_SECONDS,
    DEFAULT_TIMEOUT_SECONDS,
    LoginPaused,
    Response,
    ServiceClient,
    ServiceError,
)
from mcparr.outbound.login import LoginForm, LoginGate, LoginRejected, Session, SessionCache
from mcparr.outbound.rules import BodyKind, RequestList, RequestRule

pytestmark = pytest.mark.anyio

BASE = "http://192.0.2.10:8080"
CREDENTIALS = {"username": "fake-user", "password": "fake-password-0000"}
KEY = ("digest", "http", "192.0.2.10", 8080, "")
REQUESTS = RequestList(
    kind="fakesession",
    rules=(
        RequestRule(
            "login",
            "POST",
            "/login",
            body=BodyKind.JSON,
            free_body=frozenset({"username", "password"}),
        ),
        RequestRule("status", "GET", "/status"),
    ),
)


def session(response: Response) -> Session:
    if response.status == 418:
        raise LoginRejected
    return Session("Bearer fake-token-0000", 10_000.0)


FORM = LoginForm(
    rule="login",
    fields=lambda c: {"username": c["username"], "password": c["password"]},
    session=session,
    header="Authorization",
    ended_statuses=frozenset({401}),
    session_required=True,
    backoff_seconds=60.0,
    rejected_statuses=frozenset({400}),
)


class Clock:
    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def build(
    answer: dict[str, int], cache: SessionCache, *, key: str = "digest", use: bool = True
) -> tuple[ServiceClient, list[httpx.Request]]:
    sent: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(answer.get(request.url.path, 200), json={})

    gate = LoginGate(
        form=FORM,
        credentials=CREDENTIALS,
        is_rejected=lambda: False,
        record_rejection=lambda: None,
        sessions=cache,
        session_key=key,
        use_sessions=use,
    )
    client = ServiceClient(
        "main", BASE, REQUESTS, transport=httpx.MockTransport(handle), login=gate
    )
    return client, sent


def test_a_session_is_found_until_a_margin_before_its_end() -> None:
    clock = Clock()
    cache = SessionCache(clock=clock, margin=60.0)
    cache.put(KEY, Session("v", 1_100.0))
    assert cache.get(KEY) is not None
    clock.now = 1_039.0
    assert cache.get(KEY) is not None
    clock.now = 1_040.0
    assert cache.get(KEY) is None


def test_a_session_with_no_end_or_one_already_near_is_not_kept() -> None:
    cache = SessionCache(clock=Clock(), margin=60.0)
    cache.put(KEY, Session("v", None))
    cache.put(("b", "http", "h", 1, ""), Session("v", 1_030.0))
    assert cache.get(KEY) is None
    assert cache.get(("b", "http", "h", 1, "")) is None


def test_a_session_is_found_by_its_whole_key() -> None:
    cache = SessionCache(clock=Clock())
    cache.put(KEY, Session("v", 5_000.0))
    for other in (
        ("other", "http", "192.0.2.10", 8080, ""),
        ("digest", "https", "192.0.2.10", 8080, ""),
        ("digest", "http", "192.0.2.11", 8080, ""),
        ("digest", "http", "192.0.2.10", 8081, ""),
        ("digest", "http", "192.0.2.10", 8080, "/npm"),
    ):
        assert cache.get(other) is None
    cache.drop(KEY)
    assert cache.get(KEY) is None


def test_ended_sessions_are_dropped_when_another_is_put() -> None:
    clock = Clock()
    cache = SessionCache(clock=clock, margin=0.0)
    cache.put(KEY, Session("v", 1_500.0))
    clock.now = 2_000.0
    cache.put(("b", "http", "h", 1, ""), Session("w", 9_000.0))
    assert len(cache._sessions) == 1


def test_a_block_ends_after_its_seconds() -> None:
    clock = Clock()
    cache = SessionCache(clock=clock)
    assert cache.blocked(KEY) == 0.0
    cache.block(KEY, 60.0)
    clock.now += 20
    assert cache.blocked(KEY) == 40.0
    clock.now += 41
    assert cache.blocked(KEY) == 0.0


async def test_one_login_serves_each_client_that_follows() -> None:
    cache = SessionCache(clock=Clock())
    for _ in range(3):
        client, _sent = build({}, cache)
        await client.send("status")
        await client.aclose()
    assert cache.get(("digest", "http", "192.0.2.10", 8080, "")) is not None


async def test_a_retry_sends_a_login_even_when_a_session_is_held() -> None:
    cache = SessionCache(clock=Clock())
    first, _ = build({}, cache)
    await first.send("status")
    await first.aclose()
    retry, sent = build({}, cache, use=False)
    await retry.send("status")
    await retry.aclose()
    assert [r.url.path for r in sent] == ["/login", "/status"]


async def test_a_read_the_service_ends_forgets_the_session_and_is_not_resent() -> None:
    cache = SessionCache(clock=Clock())
    client, sent = build({"/status": 401}, cache)
    with pytest.raises(ServiceError) as raised:
        await client.send("status")
    await client.aclose()
    assert raised.value.status == 401
    assert [r.url.path for r in sent] == ["/login", "/status"]
    assert cache.get(("digest", "http", "192.0.2.10", 8080, "")) is None


async def test_a_login_with_no_session_where_one_is_required_is_an_error() -> None:
    cache = SessionCache(clock=Clock())
    form = LoginForm(**{**FORM.__dict__, "session": lambda _: None})
    gate = LoginGate(
        form=form,
        credentials=CREDENTIALS,
        is_rejected=lambda: False,
        record_rejection=lambda: None,
        sessions=cache,
        session_key="digest",
    )
    client = ServiceClient(
        "main",
        BASE,
        REQUESTS,
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={})),
        login=gate,
    )
    with pytest.raises(ServiceError, match="unexpected login answer"):
        await client.send("status")
    await client.aclose()


@pytest.mark.parametrize("failure", ["no answer in time", "read timeout", "too large"])
async def test_a_login_with_no_answer_to_read_blocks_the_next_for_the_backoff(
    failure: str,
) -> None:
    clock = Clock()
    cache = SessionCache(clock=clock)
    sent: list[str] = []

    async def handle(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        if failure == "no answer in time":
            await anyio.sleep_forever()
        if failure == "read timeout":
            raise httpx.ReadTimeout("timed out", request=request)
        return httpx.Response(200, content=b"x" * 2_000)

    def client(timeout: float, deadline: float) -> ServiceClient:
        gate = LoginGate(
            form=FORM,
            credentials=CREDENTIALS,
            is_rejected=lambda: False,
            record_rejection=lambda: None,
            sessions=cache,
            session_key="digest",
        )
        return ServiceClient(
            "main",
            BASE,
            REQUESTS,
            transport=httpx.MockTransport(handle),
            timeout=timeout,
            deadline=deadline,
            max_response_bytes=1_000,
            login=gate,
        )

    # Only the first client waits for an answer that never comes, so only it has short limits: a
    # second for its login to be sent, and a tenth more. The second client must say the login is
    # paused: it never sends, and its limits are the defaults, so a slow machine cannot end its
    # call as "timed out" before it gets there.
    first = client(0.1, 1.0)
    with pytest.raises(ServiceError) as raised:
        await first.send("status")
    assert not isinstance(raised.value, LoginPaused)
    await first.aclose()
    second = client(DEFAULT_TIMEOUT_SECONDS, DEFAULT_DEADLINE_SECONDS)
    with pytest.raises(LoginPaused):
        await second.send("status")
    await second.aclose()
    assert sent == ["/login"]


@pytest.mark.parametrize("status", [429, 500, 403])
async def test_a_failed_login_that_is_not_a_refusal_blocks_the_next_for_the_backoff(
    status: int,
) -> None:
    clock = Clock()
    cache = SessionCache(clock=clock)
    client, _sent = build({"/login": status}, cache)
    with pytest.raises(ServiceError):
        await client.send("status")
    await client.aclose()
    again, sent_again = build({"/login": 200}, cache)
    with pytest.raises(LoginPaused):
        await again.send("status")
    await again.aclose()
    assert sent_again == []
    clock.now += 61
    later, sent_later = build({}, cache)
    await later.send("status")
    await later.aclose()
    assert [r.url.path for r in sent_later] == ["/login", "/status"]


def test_every_token_given_is_noted_for_holding_and_the_oldest_leave_past_the_cap() -> None:
    from mcparr.outbound.login import MAX_SEEN

    cache = SessionCache(clock=Clock())
    calls: list[int] = []
    cache.on_new = lambda: calls.append(1)
    cache.put(KEY, Session("Bearer fake-token-aaaa", 5_000.0))
    assert set(cache.held_values()) == {"Bearer fake-token-aaaa", "fake-token-aaaa"}
    assert (cache.revision, len(calls)) == (1, 1)
    cache.put(KEY, Session("Bearer fake-token-aaaa", 5_000.0))
    assert (cache.revision, len(calls)) == (1, 1)
    # A session no longer kept (no end time) is still a value to hold.
    cache.put(KEY, Session("Bearer fake-token-bbbb", None))
    assert "fake-token-bbbb" in cache.held_values()
    for number in range(MAX_SEEN + 5):
        cache.put(KEY, Session(f"Bearer fake-token-{number:06d}", 9_000.0))
    assert len(cache.held_values()) == MAX_SEEN
    assert "fake-token-aaaa" not in cache.held_values()


async def test_a_login_error_body_is_asked_of_the_form_and_shown_nowhere() -> None:
    seen: list[bytes] = []

    def asked(body: bytes) -> bool:
        seen.append(body)
        return body.startswith(b"WRONG")

    form = LoginForm(
        **{
            **FORM.__dict__,
            "rejected_body": asked,
            "rejected_statuses": frozenset({400}),
            "checked_statuses": frozenset({400}),
            "unrecognized_reason": "refused, unknown",
        }
    )
    stored: list[int] = []
    gate = LoginGate(
        form=form,
        credentials=CREDENTIALS,
        is_rejected=lambda: False,
        record_rejection=lambda: stored.append(1),
        sessions=SessionCache(clock=Clock()),
        session_key="digest",
    )
    body = [b"WRONG fake-password-0000 " + b"x" * 9_000]

    def handle(_: httpx.Request) -> httpx.Response:
        return httpx.Response(400, content=body[0])

    client = ServiceClient(
        "main", BASE, REQUESTS, transport=httpx.MockTransport(handle), login=gate
    )
    with pytest.raises(ServiceError) as raised:
        await client.send("status")
    assert raised.value.reason == "login rejected"
    assert stored == [1]
    assert len(seen[0]) == 4096
    body[0] = b"other"
    again = ServiceClient("main", BASE, REQUESTS, transport=httpx.MockTransport(handle), login=gate)
    with pytest.raises(ServiceError) as plain:
        await again.send("status")
    await client.aclose()
    await again.aclose()
    assert plain.value.reason == "refused, unknown"
    assert stored == [1, 1]
    for error in (raised.value, plain.value):
        assert "WRONG" not in str(error) + repr(error)
        assert "other" not in str(error)


async def test_a_form_with_no_body_check_does_not_read_an_error_body() -> None:
    cache = SessionCache(clock=Clock())
    client, _ = build({"/login": 400}, cache)
    with pytest.raises(ServiceError) as raised:
        await client.send("status")
    await client.aclose()
    assert raised.value.answer_body == b""


@pytest.mark.parametrize("answer", ["no-session", "bad-header"])
async def test_an_unusable_login_answer_pauses_the_next_login(answer: str) -> None:
    clock = Clock()
    cache = SessionCache(clock=clock)
    value = None if answer == "no-session" else "Bearer a\r\nb"
    form = LoginForm(**{**FORM.__dict__, "session": lambda _: Session(value) if value else None})
    gate = LoginGate(
        form=form,
        credentials=CREDENTIALS,
        is_rejected=lambda: False,
        record_rejection=lambda: None,
        sessions=cache,
        session_key="digest",
    )
    client = ServiceClient(
        "main",
        BASE,
        REQUESTS,
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={})),
        login=gate,
    )
    with pytest.raises(ServiceError, match="unexpected login answer"):
        await client.send("status")
    with pytest.raises(LoginPaused):
        await client.send("status")
    await client.aclose()


def unusable_gate(cache: SessionCache, *, honor_pause: bool = True) -> LoginGate:
    from mcparr.outbound.login import LoginUnusable

    def second_factor(_: Response) -> Session:
        raise LoginUnusable("two-factor needed")

    return LoginGate(
        form=LoginForm(**{**FORM.__dict__, "session": second_factor}),
        credentials=CREDENTIALS,
        is_rejected=lambda: False,
        record_rejection=lambda: None,
        sessions=cache,
        session_key="digest",
        honor_pause=honor_pause,
    )


async def test_an_answer_the_account_cannot_use_pauses_the_next_login_and_stores_nothing() -> None:
    from mcparr.outbound.client import LoginConfiguration

    sent: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={})

    cache = SessionCache(clock=Clock())
    gate = unusable_gate(cache)
    for expected in (LoginConfiguration, LoginPaused, LoginPaused):
        client = ServiceClient(
            "main", BASE, REQUESTS, transport=httpx.MockTransport(handle), login=gate
        )
        with pytest.raises(expected):
            await client.send("status")
        await client.aclose()
    assert [r.url.path for r in sent] == ["/login"]


def failing(kind: str) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        if kind == "unreachable":
            raise httpx.ConnectError("refused", request=request)
        if kind == "timeout":
            raise httpx.ReadTimeout("slow", request=request)
        if kind == "interrupted":

            class Broken(httpx.AsyncByteStream):
                async def __aiter__(self) -> AsyncIterator[bytes]:
                    yield b"{"
                    raise httpx.ReadError("cut", request=request)

            return httpx.Response(200, stream=Broken())
        return httpx.Response(200, content=b"x" * 5_000)

    return httpx.MockTransport(handle)


@pytest.mark.parametrize("kind", ["unreachable", "timeout", "interrupted", "too-large"])
async def test_a_login_that_gets_no_usable_answer_is_not_sent_again_for_the_backoff(
    kind: str,
) -> None:
    clock = Clock()
    cache = SessionCache(clock=clock)
    gate = unusable_gate(cache)
    calls = []

    async def one(**options: object) -> type[Exception]:
        client = ServiceClient(
            "main",
            BASE,
            REQUESTS,
            transport=failing(kind),
            login=gate,
            max_response_bytes=1_000,
            **options,  # type: ignore[arg-type]
        )
        calls.append(1)
        try:
            await client.send("status")
        except ServiceError as error:
            return type(error)
        finally:
            await client.aclose()
        raise AssertionError("no error")

    assert await one() is not LoginPaused
    assert await one() is LoginPaused
    assert await one() is LoginPaused
    clock.now += 61
    assert await one() is not LoginPaused


async def test_a_persons_test_is_not_held_up_by_the_pause() -> None:
    cache = SessionCache(clock=Clock())
    sent: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(500)

    for honor, expected in ((True, LoginPaused), (False, ServiceError)):
        gate = LoginGate(
            form=FORM,
            credentials=CREDENTIALS,
            is_rejected=lambda: False,
            record_rejection=lambda: None,
            sessions=cache,
            session_key="digest",
            honor_pause=honor,
        )
        client = ServiceClient(
            "main", BASE, REQUESTS, transport=httpx.MockTransport(handle), login=gate
        )
        cache.block(("digest", "http", "192.0.2.10", 8080, ""), 60.0)
        with pytest.raises(ServiceError) as raised:
            await client.send("status")
        await client.aclose()
        assert type(raised.value) is expected
    assert len(sent) == 1

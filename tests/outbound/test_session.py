"""Sessions with an end time: kept in memory, never sent to another address, forgotten when a
read refuses them, and a login not sent again soon after one that failed without a refusal."""

from __future__ import annotations

import httpx
import pytest

from mcparr.outbound.client import LoginPaused, Response, ServiceClient, ServiceError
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

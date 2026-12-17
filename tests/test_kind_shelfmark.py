"""Shelfmark: one read (R1), its read-only key in a header or none, and its counters (R4)."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from kind_harness import FAKE_KEY, call, dumped
from pydantic import ValidationError

from mcparr.kinds import KINDS
from mcparr.kinds import shelfmark as sm
from mcparr.kinds.shelfmark import REQUESTS, SHELFMARK
from mcparr.outbound.client import ServiceClient, ServiceError
from mcparr.outbound.rules import RequestNotAllowed
from mcparr.tools.registry import ToolError

pytestmark = pytest.mark.anyio

BASE = "http://192.0.2.10:8084"
STATS = "/api/stats"
COUNTED: dict[str, Any] = {
    "generated_at": "2026-12-16T10:00:00.123456+00:00",
    "added": {
        "ebook_7d": 3,
        "audiobook_7d": 1,
        "total_7d": 5,
        "ebook_30d": 12,
        "audiobook_30d": 4,
        "total_30d": 17,
    },
    "queue": {"active": 2, "awaiting_pickup": 1, "queued": 0},
    "requests": {"pending": 4, "delivered": 30, "failed": 2, "cancelled": 1, "rejected": 0},
    "errors": {"failed_7d": 2},
}


# --- the request list (R1) -----------------------------------------------------------------------


def test_the_request_list_is_only_the_counters() -> None:
    assert [(r.method, r.path, dict(r.fixed_query), r.free_query) for r in REQUESTS.rules] == [
        ("GET", "/api/stats", {}, frozenset())
    ]


@pytest.mark.parametrize(
    "target",
    [
        "/api/activity/snapshot",  # writes delivery states, can reopen a failed request
        "/api/status",  # the same write
        "/api/activity/history",
        "/api/queue/order",  # queued titles
        "/api/requests",
        "/api/downloads/active",
        "/api/admin/requests",
        "/api/health",
        "/api/config",  # settings
        "/api/restart",  # a GET that ends the process
        "/api/debug",  # a GET that runs a script
        "/api/releases?query=x",  # searches release sources
        "/api/metadata/search?query=x",  # metadata providers
        "/api/covers/x?url=aHR0cDovLzIwMy4wLjExMy41",  # fetches a URL
        "/api/localdownload?id=1",  # a downloaded file
        "/api/stats?x=1",
        "/api/stats/",
    ],
)
def test_any_other_request_is_refused(target: str) -> None:
    with pytest.raises(RequestNotAllowed):
        REQUESTS.match(httpx.Request("GET", f"{BASE}{target}"))


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/api/stats"),
        ("POST", "/api/releases/download"),
        ("POST", "/api/download/1/retry"),
        ("POST", "/api/download/1/cancel"),
        ("DELETE", "/api/activity/history"),
        ("POST", "/api/requests"),
    ],
)
def test_a_write_is_refused(method: str, path: str) -> None:
    with pytest.raises(RequestNotAllowed):
        REQUESTS.match(httpx.Request(method, f"{BASE}{path}"))


def test_the_kind_is_registered_with_an_optional_key() -> None:
    assert KINDS["shelfmark"] is SHELFMARK
    assert SHELFMARK.schema.credential_parts == frozenset({"api_key"})
    assert SHELFMARK.schema.required_parts == frozenset()
    assert [t.name for t in SHELFMARK.tools] == ["shelfmark_stats"]


def test_the_key_goes_in_a_header_and_none_is_sent_without_one() -> None:
    assert SHELFMARK.headers({"api_key": FAKE_KEY}) == {"X-Api-Key": FAKE_KEY}
    assert SHELFMARK.headers({}) == {}
    assert SHELFMARK.headers({"api_key": ""}) == {}


async def test_the_tool_sends_the_key_in_the_header() -> None:
    _, context = await call(SHELFMARK, "shelfmark_stats", {STATS: COUNTED})
    [sent] = context.sent
    assert sent.headers["X-Api-Key"] == FAKE_KEY
    assert FAKE_KEY not in str(sent.url)
    assert "authorization" not in sent.headers


# --- the probe -----------------------------------------------------------------------------------


def make_client(answer: httpx.MockTransport) -> ServiceClient:
    return ServiceClient(
        "main",
        BASE,
        SHELFMARK.narrowed(SHELFMARK.probe_requests),
        headers=SHELFMARK.headers({"api_key": FAKE_KEY}),
        transport=answer,
    )


async def test_the_probe_reads_the_counters_and_reports_no_version() -> None:
    sent: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        return httpx.Response(200, json=COUNTED)

    client = make_client(httpx.MockTransport(answer))
    assert SHELFMARK.probe is not None
    assert (await SHELFMARK.probe(client)).version is None
    await client.aclose()
    assert sent == [STATS]


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(401, json={"error": "Unauthorized"}),
        httpx.Response(403, json={"error": "This API key is read-only"}),
        httpx.Response(200, json=[]),
        httpx.Response(200, content=b"<html>"),
    ],
)
async def test_a_bad_probe_fails(response: httpx.Response) -> None:
    client = make_client(httpx.MockTransport(lambda _: response))
    assert SHELFMARK.probe is not None
    with pytest.raises((ToolError, ServiceError)):
        await SHELFMARK.probe(client)
    await client.aclose()


# --- shelfmark_stats -----------------------------------------------------------------------------


async def test_the_counters_are_projected() -> None:
    output, _ = await call(SHELFMARK, "shelfmark_stats", {STATS: COUNTED})
    assert isinstance(output, sm.Stats)
    assert output.model_dump() == {
        "instance": "main",
        "generated_at": "2026-12-16T10:00:00.123456Z",
        "added": COUNTED["added"],
        "queue": COUNTED["queue"],
        "requests": COUNTED["requests"],
        "failed_7d": 2,
    }
    assert output.text() == (
        "shelfmark main: added 5 in 7 days, 17 in 30 (12 ebooks, 4 audiobooks); queue 2 "
        "active, 0 queued, 1 awaiting pickup; requests 4 pending, 30 delivered, 2 failed, "
        "1 cancelled, 0 rejected; 2 failed downloads in 7 days"
    )


async def test_odd_counts_and_unknown_keys_are_dropped() -> None:
    odd = {
        "generated_at": "now",
        "added": {"ebook_7d": "3", "audiobook_7d": -1, "total_7d": True, "ebook_30d": 1.5},
        "queue": ["not", "an", "object"],
        "requests": {"pending": 4, "title": "Example Book", "user": "viewer@example.com"},
        "errors": {"failed_7d": None},
        "titles": ["Example Book"],
    }
    output, _ = await call(SHELFMARK, "shelfmark_stats", {STATS: odd})
    assert isinstance(output, sm.Stats)
    assert output.generated_at is None
    assert set(output.added.model_dump().values()) == {None}
    assert set(output.queue.model_dump().values()) == {None}
    assert output.requests.pending == 4
    assert output.failed_7d is None
    out = dumped(output)
    for leaked in ("Example Book", "viewer@example.com", "titles"):
        assert leaked not in out


@pytest.mark.parametrize("errors", [None, [2], "2"])
async def test_errors_out_of_shape_are_unknown(errors: object) -> None:
    output, _ = await call(SHELFMARK, "shelfmark_stats", {STATS: {**COUNTED, "errors": errors}})
    assert isinstance(output, sm.Stats)
    assert output.failed_7d is None
    assert output.queue.active == 2


@pytest.mark.parametrize("body", [[], "counts", b"null", b"3"])
async def test_an_answer_out_of_shape_fails_closed(body: object) -> None:
    with pytest.raises(ToolError, match="expected shape"):
        await call(SHELFMARK, "shelfmark_stats", {STATS: body})


async def test_an_answer_that_is_not_json_fails_closed() -> None:
    with pytest.raises(ToolError, match="not JSON"):
        await call(SHELFMARK, "shelfmark_stats", {STATS: b"<html>"})


@pytest.mark.parametrize("arguments", [{"limit": 5}, {"instance": "Main"}, {"title": "x"}])
async def test_arguments_outside_the_schema_are_refused(arguments: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        await call(SHELFMARK, "shelfmark_stats", {STATS: COUNTED}, arguments)

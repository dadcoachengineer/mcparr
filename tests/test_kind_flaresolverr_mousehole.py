"""FlareSolverr and MouseHole: their request lists (R1) and status projections."""

from __future__ import annotations

import httpx
import pytest
from kind_harness import call

from mcparr.kinds import KINDS
from mcparr.kinds.base import ServiceKind
from mcparr.kinds.flaresolverr import FLARESOLVERR
from mcparr.kinds.flaresolverr import REQUESTS as FLARESOLVERR_REQUESTS
from mcparr.kinds.mousehole import MOUSEHOLE
from mcparr.kinds.mousehole import REQUESTS as MOUSEHOLE_REQUESTS
from mcparr.outbound.client import ServiceClient
from mcparr.outbound.rules import RequestNotAllowed
from mcparr.tools.registry import ToolError

pytestmark = pytest.mark.anyio

BASE = "http://192.0.2.10:8191"

METRICS = "\n".join(
    [
        "# HELP mousehole_last_x_contact Result of the last contact (1 if selected, else 0).",
        "# TYPE mousehole_last_x_contact gauge",
        'mousehole_last_x_contact{result="ok"} 0',
        'mousehole_last_x_contact{result="throttled"} 1',
        'mousehole_last_x_contact{result="rejected"} 0',
        'mousehole_last_x_contact{result="unreachable"} 0',
        'mousehole_last_x_contact{result="no-cookie"} 0',
        'mousehole_last_x_contact{result="pending"} 0',
        "# HELP mousehole_last_x_contact_timestamp_seconds Unix time of the most recent contact.",
        "# TYPE mousehole_last_x_contact_timestamp_seconds gauge",
        "mousehole_last_x_contact_timestamp_seconds 1797408000.5",
        "",
    ]
).encode()


async def test_flaresolverr_reads_only_its_health() -> None:
    assert {(r.method, r.path) for r in FLARESOLVERR_REQUESTS.rules} == {("GET", "/health")}
    assert KINDS["flaresolverr"] is FLARESOLVERR
    assert FLARESOLVERR.schema.credential_parts == frozenset()
    output, context = await call(FLARESOLVERR, "flaresolverr_health", {"/health": {"status": "ok"}})
    assert output.model_dump() == {"instance": "main", "status": "ok"}
    [sent] = context.sent
    assert "authorization" not in sent.headers


@pytest.mark.parametrize(
    ("method", "path"),
    [("POST", "/v1"), ("GET", "/"), ("GET", "/v1"), ("GET", "/health/x")],
)
async def test_flaresolverr_never_solves(method: str, path: str) -> None:
    with pytest.raises(RequestNotAllowed):
        FLARESOLVERR_REQUESTS.match(httpx.Request(method, BASE + path))


async def test_an_odd_flaresolverr_status_is_dropped() -> None:
    output, _ = await call(
        FLARESOLVERR, "flaresolverr_health", {"/health": {"status": "<b>ok</b>"}}
    )
    assert output.model_dump()["status"] is None


async def test_mousehole_reads_only_its_stored_state() -> None:
    assert {(r.method, r.path) for r in MOUSEHOLE_REQUESTS.rules} == {
        ("GET", "/health"),
        ("GET", "/metrics"),
    }
    assert KINDS["mousehole"] is MOUSEHOLE
    assert MOUSEHOLE.schema.credential_parts == frozenset()


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/updates"),  # contacts the tracker
        ("PUT", "/cookie"),
        ("POST", "/login"),
        ("GET", "/state"),
        ("GET", "/events"),
        ("GET", "/config"),
    ],
)
async def test_mousehole_never_updates(method: str, path: str) -> None:
    with pytest.raises(RequestNotAllowed):
        MOUSEHOLE_REQUESTS.match(httpx.Request(method, BASE + path))


async def test_mousehole_status_is_the_selected_result_and_its_time() -> None:
    output, context = await call(MOUSEHOLE, "mousehole_status", {"/metrics": METRICS})
    assert [r.url.path for r in context.sent] == ["/metrics"]
    assert output.model_dump() == {
        "instance": "main",
        "result": "throttled",
        "last_contact": "2026-12-16T08:00:00.500000Z",
    }


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b'mousehole_last_x_contact{result="ok"} 1\nmousehole_last_x_contact{result="pending"} 1\n',
        b'mousehole_last_x_contact{result="hacked"} 1\n',
        b"mousehole_last_x_contact_timestamp_seconds 1e400\n",
        b"mousehole_last_x_contact_timestamp_seconds 1\n"
        b"mousehole_last_x_contact_timestamp_seconds 2\n",
        b"mousehole_last_x_contact_timestamp_seconds 99999999999\n",
        b"<html>login</html>",
    ],
)
async def test_odd_metrics_give_no_result_or_time(body: bytes) -> None:
    output, _ = await call(MOUSEHOLE, "mousehole_status", {"/metrics": body})
    data = output.model_dump()
    assert (data["result"], data["last_contact"]) == (None, None)


async def test_metrics_that_are_not_text_are_a_tool_error() -> None:
    with pytest.raises(ToolError, match="expected shape"):
        await call(MOUSEHOLE, "mousehole_status", {"/metrics": b"\xff\xfe"})


@pytest.mark.parametrize("kind", [FLARESOLVERR, MOUSEHOLE])
async def test_the_probe_reads_the_health_and_reports_no_version(kind: ServiceKind) -> None:
    assert kind.request_list is not None
    sent: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"status": "ok"})

    client = ServiceClient("main", BASE, kind.request_list, transport=httpx.MockTransport(handle))
    assert kind.probe is not None
    probe = await kind.probe(client)
    await client.aclose()
    assert probe.version is None
    assert [r.url.path for r in sent] == ["/health"]

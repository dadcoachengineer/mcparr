"""An answer that is not the app's is never ``ok`` (#506), for the probe of every kind."""

from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest

from mcparr.kinds import KINDS
from mcparr.kinds.base import ServiceKind
from mcparr.outbound.client import ServiceClient
from mcparr.tools.stack import ProbeResult, run_probe

pytestmark = pytest.mark.anyio

# What another service at the address, or a proxy's page, might answer with status 200.
WRONG: dict[str, tuple[str, bytes]] = {
    "a list": ("application/json", b'[1, "two", null, {}]'),
    "an empty object": ("application/json", b"{}"),
    "a string": ("application/json", b'"text"'),
    "null": ("application/json", b"null"),
    "a html page": ("text/html", b"<html><body>Sign in</body></html>"),
    "a bare OK": ("text/plain", b"OK"),
    "an empty body": ("text/plain", b""),
    "an object with other keys": ("application/json", b'{"records": 3, "items": []}'),
}
PROBED = sorted(name for name, kind in KINDS.items() if kind.probe is not None)


def client_for(
    kind: ServiceKind, handler: Callable[[httpx.Request], httpx.Response]
) -> ServiceClient:
    parts = kind.schema.alternative_parts
    names = min(parts, key=len) if parts else kind.schema.credential_parts
    credentials = {name: "fake-value-0000" for name in names}
    return ServiceClient(
        "main",
        "http://192.0.2.10:8080",
        kind.narrowed(set(kind.probe_requests) | set(kind.warning_requests)),
        headers=kind.headers(credentials) if credentials else {},
        transport=httpx.MockTransport(handler),
    )


async def probed(name: str, content_type: str, body: bytes) -> ProbeResult:
    kind = KINDS[name]

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body, headers={"content-type": content_type})

    return await run_probe(kind, client_for(kind, handler), "main", warnings=True)


def test_the_registry_has_probed_kinds() -> None:
    assert len(PROBED) > 20
    assert {"sonarr", "qbittorrent", "maintainerr", "docker"} <= set(PROBED)


@pytest.mark.parametrize("name", PROBED)
@pytest.mark.parametrize("wrong", sorted(WRONG))
async def test_no_probe_says_ok_for_an_answer_that_is_not_the_apps(name: str, wrong: str) -> None:
    content_type, body = WRONG[wrong]
    result = await probed(name, content_type, body)
    assert result.state != "ok", f"{name} says ok for {wrong}"
    assert result.version is None


@pytest.mark.parametrize("name", PROBED)
async def test_a_wrong_answer_is_said_in_the_words_the_tools_use(name: str) -> None:
    result = await probed(name, "application/json", b'[1, "two", null, {}]')
    # Some kinds sign in first or ask a second request: whatever it is, it is an error with a
    # word of its own, and when it is the shape it is the tools' words.
    assert result.state in {"error", "unreachable"}
    assert result.reason is not None
    if result.reason == "unexpected answer":
        assert result.detail == "the answer is not in the expected shape"


@pytest.mark.parametrize("name", ["sonarr", "radarr", "prowlarr", "lidarr"])
async def test_a_health_entry_that_is_not_the_apps_is_no_warning(name: str) -> None:
    kind = KINDS[name]
    assert kind.warnings is not None

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[
                1,
                "two",
                None,
                {"records": 3},
                {"type": "warning"},
                {"message": "x"},
                {"type": 3, "message": "x"},
            ],
        )

    found = await kind.warnings(client_for(kind, handler))
    assert found == []


async def test_a_real_health_entry_still_counts() -> None:
    kind = KINDS["sonarr"]
    assert kind.warnings is not None
    entries = [
        {"source": "IndexerCheck", "type": "warning", "message": "No indexers"},
        {"source": "DiskCheck", "type": "error", "message": "Disk full"},
        {"source": "Fine", "type": "ok", "message": "All fine"},
    ]

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=entries)

    found = await kind.warnings(client_for(kind, handler))
    assert [(w.level, w.source) for w in found] == [
        ("warning", "IndexerCheck"),
        ("error", "DiskCheck"),
    ]


async def test_a_bazarr_issue_that_is_not_the_apps_is_no_warning() -> None:
    kind = KINDS["bazarr"]
    assert kind.warnings is not None

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"data": [1, {}, {"object": "x"}, {"object": "/tv", "issue": "unreachable"}]}
        )

    found = await kind.warnings(client_for(kind, handler))
    assert [(w.source, w.text) for w in found] == [("/tv", "unreachable")]

"""A tool that reads another kind's stored data, end to end through the real server: Seerr's
requests, titled from Sonarr's library, with the real kinds over a fake network."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any

import httpx
import mcp_types as types
import pytest
import yaml
from mcp import Client

from mcparr.cli import tool_names
from mcparr.db import Database
from mcparr.health import Health
from mcparr.kinds.radarr import RADARR
from mcparr.kinds.seerr import SEERR
from mcparr.kinds.sonarr import SONARR
from mcparr.runtime import load_runtime
from mcparr.service import McpService

pytestmark = pytest.mark.anyio

SEERR_URL = "http://192.0.2.10:5055"
SONARR_URL = "http://192.0.2.11:8989"
SEERR_KEY = "fake-api-key-1111"
SONARR_KEY = "fake-api-key-2222"
# Every kind the reads name must be known, as in the real server; Radarr has no instance here.
KINDS = {"seerr": SEERR, "sonarr": SONARR, "radarr": RADARR}
SHOW = {
    "id": 11,
    "status": 2,
    "type": "tv",
    "is4k": False,
    "media": {"tmdbId": 1399, "tvdbId": 81189, "status": 3},
    "seasons": [{"seasonNumber": 1}],
    "requestedBy": {"displayName": "Example Viewer", "email": "viewer@example.com"},
}
ANSWERS: dict[tuple[str, str], object] = {
    ("192.0.2.10", "/api/v1/request"): {"pageInfo": {"results": 1}, "results": [SHOW]},
    ("192.0.2.11", "/api/v3/series"): [
        {"title": "Example Show", "tvdbId": 81189, "path": "/media/tv/x"}
    ],
}


def make_service(
    tmp_path: Path, *, bind_sonarr: bool = True
) -> tuple[McpService, list[httpx.Request], Database]:
    config = {
        "instances": [
            {
                "kind": "seerr",
                "name": "s",
                "url": SEERR_URL,
                "credential": {"api_key": {"env": "SEERR_KEY"}},
            },
            {
                "kind": "sonarr",
                "name": "tv",
                "url": SONARR_URL,
                "credential": {"api_key": {"env": "SONARR_KEY"}},
            },
        ]
    }
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    db = Database(tmp_path / "mcparr.db")
    db.confirm_binding("env:SEERR_KEY", SEERR_URL)
    if bind_sonarr:
        db.confirm_binding("env:SONARR_KEY", SONARR_URL)
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        answer = ANSWERS.get((request.url.host, request.url.path))
        return httpx.Response(404) if answer is None else httpx.Response(200, json=answer)

    runtime = load_runtime(
        tmp_path,
        kinds={k: v.schema for k, v in KINDS.items()},
        tools=tool_names(KINDS),
        env={"SEERR_KEY": SEERR_KEY, "SONARR_KEY": SONARR_KEY},
        create_credentials=True,
    )
    service = McpService(
        runtime=runtime,
        kinds=KINDS,
        db=db,
        health=Health(),
        transport=httpx.MockTransport(handler),
    )
    return service, sent, db


async def call(service: McpService, name: str, arguments: dict[str, Any]) -> types.CallToolResult:
    async with Client(
        service.server, mode="legacy", client_info=types.Implementation(name="test", version="1")
    ) as client:
        return await client.call_tool(name, arguments)


async def test_a_title_is_read_from_sonarr_with_sonarrs_key_and_nothing_else(
    tmp_path: Path,
) -> None:
    service, sent, db = make_service(tmp_path)
    result = await call(service, "seerr_requests", {"instance": "s"})
    assert not result.is_error
    assert [(r.url.host, r.method, r.url.path, dict(r.url.params)) for r in sent] == [
        ("192.0.2.10", "GET", "/api/v1/request", {"skip": "0", "take": "50"}),
        ("192.0.2.11", "GET", "/api/v3/series", {}),
    ]
    assert [r.headers["x-api-key"] for r in sent] == [SEERR_KEY, SONARR_KEY]
    data = result.structured_content
    assert data is not None
    [request] = data["requests"]
    assert (request["title"], request["title_from"]) == (
        "<<untrusted:sonarr.title>>Example Show<</>>",
        "tv",
    )
    assert data["titles_unavailable"] == []
    text = json.dumps(data)
    for secret in ("example.com", "/media/", SONARR_KEY, SEERR_KEY):
        assert secret not in text, secret
    [entry] = db.recent_activity()
    assert (entry.tool, entry.instance, entry.outcome) == ("seerr_requests", "s", "ok")


async def test_an_unconfirmed_sonarr_is_named_and_gets_no_request(tmp_path: Path) -> None:
    service, sent, _ = make_service(tmp_path, bind_sonarr=False)
    result = await call(service, "seerr_requests", {})
    assert not result.is_error
    assert [r.url.host for r in sent] == ["192.0.2.10"]
    data = result.structured_content
    assert data is not None
    assert data["titles_unavailable"] == ["tv"]
    assert data["requests"][0]["title"] is None


async def test_a_tool_cannot_send_a_rule_of_another_kind_it_does_not_read(tmp_path: Path) -> None:
    service, sent, _ = make_service(tmp_path)

    async def sneaky(context: Any, arguments: Any) -> Any:
        client = context.client("tv")
        try:
            await client.send("status")
        finally:
            await client.aclose()
        raise AssertionError("unreachable")

    tools = service.registry.tools
    assert isinstance(tools, dict)
    tools["seerr_requests"] = dataclasses.replace(tools["seerr_requests"], run=sneaky)
    result = await call(service, "seerr_requests", {})
    assert result.is_error
    assert "request list" in result.content[0].text  # type: ignore[union-attr]
    assert sent == []


async def test_a_tool_that_reads_no_other_kind_gets_no_client_for_it(tmp_path: Path) -> None:
    service, sent, _ = make_service(tmp_path)

    async def sneaky(context: Any, arguments: Any) -> Any:
        context.client("tv")
        raise AssertionError("unreachable")

    tools = service.registry.tools
    assert isinstance(tools, dict)
    tools["seerr_request_counts"] = dataclasses.replace(tools["seerr_request_counts"], run=sneaky)
    result = await call(service, "seerr_request_counts", {})
    assert result.is_error
    assert "does not read sonarr" in result.content[0].text  # type: ignore[union-attr]
    assert sent == []

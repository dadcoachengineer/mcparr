"""``stack_health`` says how this MCParr was reached and how many tools are switched off (#576),
in the structured result and in the text alike, over HTTP and over stdio, and shows no path, host
name, address or user name for it."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import markers_service as ms
import mcp_types as types
import pytest
import yaml

from mcparr.cli import tool_names
from mcparr.db import Database
from mcparr.health import Health
from mcparr.kinds import KINDS
from mcparr.runtime import load_runtime
from mcparr.service import McpService

pytestmark = pytest.mark.anyio

URL = "http://192.0.2.10:8080"
HTTP = pytest.mark.parametrize("http", [True, False], ids=["http", "stdio"])


def serve(tmp_path: Path, off: list[str], *, enabled: bool = True) -> McpService:
    config: dict[str, Any] = {
        "instances": [
            {
                "kind": "qbittorrent",
                "name": "main",
                "url": URL,
                "enabled": enabled,
                "credential": {"username": {"env": "ARR_USER"}, "password": {"env": "ARR_PASS"}},
            }
        ],
        "tools": {"overrides": dict.fromkeys(off, "disabled")},
    }
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    runtime = load_runtime(
        tmp_path,
        kinds={k: v.schema for k, v in KINDS.items()},
        tools=tool_names(KINDS),
        env={"ARR_USER": "fake-user-0000", "ARR_PASS": "fake-pass-0000"},
        create_credentials=True,
    )
    db = Database(tmp_path / "mcparr.db")
    db.confirm_binding("env:ARR_USER", URL)
    db.confirm_binding("env:ARR_PASS", URL)
    return McpService(
        runtime=runtime,
        kinds=KINDS,
        db=db,
        health=Health(),
        transport=httpx.MockTransport(lambda request: httpx.Response(404)),
    )


async def health(service: McpService, *, http: bool) -> types.CallToolResult:
    return await service._call_tool(
        ms.context(http=http), types.CallToolRequestParams(name="stack_health", arguments={})
    )


def structured(result: types.CallToolResult) -> dict[str, Any]:
    assert result.structured_content is not None
    return dict(result.structured_content)


@HTTP
async def test_the_transport_is_in_the_structured_result_and_the_text(
    tmp_path: Path, http: bool
) -> None:
    result = await health(serve(tmp_path, []), http=http)
    assert structured(result)["transport"] == ("http" if http else "stdio")
    text = ms.text_of(result)
    said = "Reached over HTTP." if http else "Reached over stdio, with the settings"
    assert any(n.startswith(said) for n in structured(result)["notes"])
    assert ("Reached over HTTP." in text) == http
    assert ("Reached over stdio, with the settings of the computer it runs on." in text) == (
        not http
    )


@HTTP
async def test_no_tool_switched_off_says_nothing_of_it_in_the_text(
    tmp_path: Path, http: bool
) -> None:
    result = await health(serve(tmp_path, []), http=http)
    assert structured(result)["tools_switched_off"] == 0
    assert "switched off" not in ms.text_of(result)


@HTTP
async def test_the_tools_switched_off_are_counted_in_both(tmp_path: Path, http: bool) -> None:
    service = serve(tmp_path, ["qbittorrent_transfer", "qbittorrent_torrents"])
    result = await health(service, http=http)
    assert structured(result)["tools_switched_off"] == 2
    assert "2 tools of these apps switched off in the settings, so not offered." in (
        ms.text_of(result)
    )


@HTTP
async def test_a_tool_of_an_app_with_no_instance_is_not_counted(tmp_path: Path, http: bool) -> None:
    service = serve(tmp_path, ["qbittorrent_transfer", "sonarr_status", "radarr_queue"])
    result = await health(service, http=http)
    assert structured(result)["tools_switched_off"] == 1
    assert "1 tool of these apps" in ms.text_of(result)


async def test_a_disabled_instance_does_not_count_its_apps_tools(tmp_path: Path) -> None:
    service = serve(tmp_path, ["qbittorrent_transfer"], enabled=False)
    assert structured(await health(service, http=True))["tools_switched_off"] == 0


@HTTP
async def test_a_switched_off_tool_changes_no_state(tmp_path: Path, http: bool) -> None:
    (tmp_path / "plain").mkdir()
    (tmp_path / "off").mkdir()
    plain = structured(await health(serve(tmp_path / "plain", []), http=http))
    off = structured(await health(serve(tmp_path / "off", ["qbittorrent_transfer"]), http=http))
    states = [(i["instance"], i["state"], i["detail"]) for i in plain["instances"]]
    assert states == [(i["instance"], i["state"], i["detail"]) for i in off["instances"]]
    assert plain["messages"] == off["messages"]


@HTTP
async def test_the_answer_shows_no_path_host_address_or_user_name(
    tmp_path: Path, http: bool
) -> None:
    result = await health(serve(tmp_path, ["qbittorrent_transfer"]), http=http)
    seen = json.dumps(structured(result)) + ms.text_of(result)
    for private in (str(tmp_path), "192.0.2.10", "fake-user-0000", "fake-pass-0000"):
        assert private not in seen

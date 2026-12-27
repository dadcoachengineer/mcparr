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
from mcparr.tools.stack import StackHealth

pytestmark = pytest.mark.anyio

URL = "http://192.0.2.10:8080"
HTTP = pytest.mark.parametrize("http", [True, False], ids=["http", "stdio"])


def login() -> dict[str, Any]:
    return {"username": {"env": "ARR_USER"}, "password": {"env": "ARR_PASS"}}


def serve(
    tmp_path: Path,
    off: list[str],
    *,
    enabled: bool = True,
    default: str = "enabled",
    on: tuple[str, ...] = (),
    others: tuple[str, ...] = (),
    sonarr: bool = False,
) -> McpService:
    """qBittorrent instances (``main`` and any ``others``), and a Sonarr one if asked. ``off`` and
    ``on`` are tool overrides; ``default`` is the setting New tools."""
    instances: list[dict[str, Any]] = [
        {"kind": "qbittorrent", "name": name, "url": URL, "enabled": enabled, "credential": login()}
        for name in ("main", *others)
    ]
    if sonarr:
        instances.append(
            {
                "kind": "sonarr",
                "name": "tv",
                "url": URL,
                "credential": {"api_key": {"env": "ARR_KEY"}},
            }
        )
    config: dict[str, Any] = {
        "instances": instances,
        "tools": {
            "default": default,
            "overrides": {**dict.fromkeys(off, "disabled"), **dict.fromkeys(on, "enabled")},
        },
    }
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    runtime = load_runtime(
        tmp_path,
        kinds={k: v.schema for k, v in KINDS.items()},
        tools=tool_names(KINDS),
        env={
            "ARR_USER": "fake-user-0000",
            "ARR_PASS": "fake-pass-0000",
            "ARR_KEY": "fake-key-0000",
        },
        create_credentials=True,
    )
    db = Database(tmp_path / "mcparr.db")
    db.confirm_binding("env:ARR_USER", URL)
    db.confirm_binding("env:ARR_PASS", URL)
    db.confirm_binding("env:ARR_KEY", URL)
    return McpService(
        runtime=runtime,
        kinds=KINDS,
        db=db,
        health=Health(),
        transport=httpx.MockTransport(lambda request: httpx.Response(404)),
    )


async def health(
    service: McpService, *, http: bool, arguments: dict[str, Any] | None = None
) -> types.CallToolResult:
    result = await service._call_tool(
        ms.context(http=http),
        types.CallToolRequestParams(name="stack_health", arguments=arguments or {}),
    )
    assert isinstance(result, types.CallToolResult)
    return result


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
    sentence = (
        "2 tools of the apps set up here are switched off in the settings, so they are not offered."
    )
    assert sentence in ms.text_of(result)
    assert sentence in structured(result)["notes"]


@HTTP
async def test_a_tool_of_an_app_with_no_instance_is_not_counted(tmp_path: Path, http: bool) -> None:
    service = serve(tmp_path, ["qbittorrent_transfer", "sonarr_status", "radarr_queue"])
    result = await health(service, http=http)
    assert structured(result)["tools_switched_off"] == 1
    one = "1 tool of the apps set up here is switched off in the settings, so it is not offered."
    assert one in ms.text_of(result)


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


@HTTP
@pytest.mark.parametrize("narrow", [{"kind": "qbittorrent"}, {"instance": "main"}])
async def test_the_count_covers_every_app_also_when_the_call_is_narrowed(
    tmp_path: Path, http: bool, narrow: dict[str, str]
) -> None:
    service = serve(tmp_path, ["qbittorrent_transfer", "sonarr_status"], sonarr=True)
    result = await health(service, http=http, arguments=narrow)
    assert [i["instance"] for i in structured(result)["instances"]] == ["main"]
    assert structured(result)["tools_switched_off"] == 2
    assert "2 tools of the apps set up here are switched off" in ms.text_of(result)


@HTTP
async def test_new_tools_off_counts_every_tool_not_switched_on_once_per_app(
    tmp_path: Path, http: bool
) -> None:
    kept_on = ("qbittorrent_transfer", "qbittorrent_torrents")  # and stack_health itself
    service = serve(
        tmp_path, [], default="disabled", on=(*kept_on, "stack_health"), others=("second",)
    )
    result = await health(service, http=http)
    assert structured(result)["tools_switched_off"] == len(KINDS["qbittorrent"].tools) - 2


async def test_outside_a_call_the_transport_is_left_out() -> None:
    output = StackHealth(mcparr_version="0.0.0", instances=[], messages=[])
    assert output.transport is None
    assert "transport" not in output.model_dump()
    assert "Reached" not in output.text()

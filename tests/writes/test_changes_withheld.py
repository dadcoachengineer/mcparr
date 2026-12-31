"""``stack_health`` says why a caller is offered no change tool where changes are switched on
(#680): the token's level, the default token, or stdio. It says nothing where changes are off, or
where the token's level allows one."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import markers_service as ms
import mcp_types as types
import pytest
from mcp import Client
from test_service import ARR

from mcparr import service as service_module
from mcparr.tokens import replace_default, set_token_tier
from mcparr.tools.stack import CALL_CHANGES
from mcparr.writes.classes import Tier
from writes.action_fixtures import register
from writes.test_tier_http import CONFIG, Server, Started, ask, everything_on, message, specs

pytestmark = pytest.mark.anyio

LEVEL = (
    "Changes are switched on, but this token's level allows none of them, so no tool for making "
    "changes is offered. To use one, set the token's Level under Settings, Access in MCParr, then "
    "reconnect."
)
DEFAULT = (
    "Changes are switched on, but this token always stays read-only, so no tool for making "
    "changes is offered. To make changes, connect with another token and set its Level under "
    "Settings, Access in MCParr."
)
STDIO = (
    "Changes are switched on, but MCParr makes none over stdio, so no tool for making them is "
    "offered. To make changes, connect over HTTP with a token and set its Level under Settings, "
    "Access in MCParr."
)


@pytest.fixture(autouse=True)
def actions(monkeypatch: pytest.MonkeyPatch) -> None:
    register(monkeypatch, *specs())


def writes(*on: str, enabled: bool = True, **entry: Any) -> dict[str, Any]:
    """A configuration with the actions ``on`` (all, if none is named) switched on."""
    section = everything_on(CONFIG["instances"])
    section["enabled"] = enabled
    if on:
        for switches in section["instances"].values():
            switches["actions"] = dict.fromkeys(on, True)
    for switches in section["instances"].values():
        switches.update(entry)
    return {**CONFIG, "writes": section}


async def health(server: Server, who: str) -> dict[str, Any]:
    async with server.app.lifespan(), server.client() as c:
        headers = await server.session(c, who)
        response = await ask(c, headers, "tools/call", name="stack_health", arguments={})
    result: dict[str, Any] = message(response)["result"]
    assert result["isError"] is False
    return result


def says(result: dict[str, Any], why: str | None, sentence: str | None) -> None:
    structured, text = result["structuredContent"], result["content"][0]["text"]
    assert structured.get("changes_withheld") == why
    for one in (LEVEL, DEFAULT, STDIO):
        assert (one in text) == (one == sentence)
        assert (one in structured.get("notes", [])) == (one == sentence)
    if why is None:
        assert "changes_withheld" not in structured
        assert "Changes are switched on" not in text


async def test_a_read_only_token_is_told_that_its_level_allows_no_change(tmp_path: Path) -> None:
    result = await health(Started(tmp_path, writes()), "read")
    says(result, "token_level", LEVEL)
    # A change tool is not one of the tools that are switched off in the settings.
    assert result["structuredContent"]["tools_switched_off"] == 0
    assert "switched off" not in result["content"][0]["text"]


@pytest.mark.parametrize("who", ["local", "destructive"])
async def test_a_token_whose_level_allows_a_change_is_told_nothing(
    tmp_path: Path, who: str
) -> None:
    says(await health(Started(tmp_path, writes()), who), None, None)


async def test_a_level_below_every_change_that_is_on_is_told(tmp_path: Path) -> None:
    server = Started(tmp_path, writes("fakearr_drop_item"))
    says(await health(server, "local"), "token_level", LEVEL)


@pytest.mark.parametrize(
    "config",
    [
        CONFIG,
        writes(enabled=False),
        writes(local=False, external=False, destructive=False),
        writes("fakearr_no_such"),
        {
            **writes(),
            "instances": [{**ARR, "enabled": False}],
        },
    ],
    ids=["no-section", "main-off", "classes-off", "no-action-on", "instance-disabled"],
)
@pytest.mark.parametrize("who", ["read", "local"])
async def test_nothing_is_said_where_changes_are_off(
    tmp_path: Path, config: dict[str, Any], who: str
) -> None:
    says(await health(Started(tmp_path, config), who), None, None)


async def test_the_default_token_is_not_told_to_raise_its_level(tmp_path: Path) -> None:
    server = Started(tmp_path, writes())
    server.values["default"] = replace_default(tmp_path)
    says(await health(server, "default"), "default_token", DEFAULT)


@pytest.mark.parametrize("has_actions", [True, False], ids=["server", "stdio-process"])
async def test_stdio_is_told_to_connect_over_http(tmp_path: Path, has_actions: bool) -> None:
    server = Started(tmp_path, writes(), writes_enabled=has_actions)
    async with Client(server.service.server) as c:
        answer = await c.call_tool("stack_health", {})
    assert answer.structured_content is not None
    says(
        {
            "structuredContent": answer.structured_content,
            "content": [{"text": getattr(answer.content[0], "text", "")}],
        },
        "stdio",
        STDIO,
    )


async def test_the_note_follows_the_level_of_the_moment(tmp_path: Path) -> None:
    server = Started(tmp_path, writes())
    async with server.app.lifespan(), server.client() as c:
        headers = await server.session(c, "read")
        set_token_tier(tmp_path, "read", Tier.LOCAL)
        response = await ask(c, headers, "tools/call", name="stack_health", arguments={})
    says(message(response)["result"], None, None)


async def test_a_note_that_cannot_be_told_costs_no_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(request: object) -> Tier:
        raise RuntimeError("made-up-detail")

    monkeypatch.setattr(service_module, "caller_tier", broken)
    says(await health(Started(tmp_path, writes()), "read"), None, None)
    assert "the note on changes was left out" in caplog.text
    assert "made-up-detail" not in caplog.text


async def test_the_note_does_not_outlast_its_call(tmp_path: Path) -> None:
    server = Started(tmp_path, writes())
    params = types.CallToolRequestParams(name="stack_health", arguments={})
    result = await server.service._call_tool(ms.context(http=False), params)
    assert isinstance(result, types.CallToolResult)
    assert (result.structured_content or {})["changes_withheld"] == "stdio"
    assert CALL_CHANGES.get() is None

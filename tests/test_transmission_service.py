"""Transmission through the whole service: the session id its first answer gave is hidden in that
same call's answer, also when the app repeats it in a torrent's name or an error text."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import mcp_types as types
import pytest
import yaml
from fake_transmission import PASSWORD, SESSION_ID, USER, FakeTransmission, torrent
from mcp import Client

from mcparr.cli import tool_names
from mcparr.db import Database
from mcparr.health import Health
from mcparr.kinds.transmission import TRANSMISSION
from mcparr.runtime import load_runtime
from mcparr.safety.redact import REDACTED
from mcparr.service import McpService

pytestmark = pytest.mark.anyio

URL = "http://192.0.2.10:9091"
KINDS = {"transmission": TRANSMISSION}


def serve(tmp_path: Path, net: httpx.MockTransport | FakeTransmission) -> McpService:
    config = {
        "instances": [
            {
                "kind": "transmission",
                "name": "main",
                "url": URL,
                "credential": {
                    "username": {"env": "TR_USER"},
                    "password": {"env": "TR_PASS"},
                },
            }
        ]
    }
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    runtime = load_runtime(
        tmp_path,
        kinds={k: v.schema for k, v in KINDS.items()},
        tools=tool_names(KINDS),
        env={"TR_USER": USER, "TR_PASS": PASSWORD},
        create_credentials=True,
    )
    db = Database(tmp_path / "mcparr.db")
    db.confirm_binding("env:TR_USER", URL)
    db.confirm_binding("env:TR_PASS", URL)
    transport = net if isinstance(net, httpx.MockTransport) else httpx.MockTransport(net)
    return McpService(runtime=runtime, kinds=KINDS, db=db, health=Health(), transport=transport)


def shown(result: types.CallToolResult) -> str:
    return json.dumps(
        [result.structured_content, [c.model_dump() for c in result.content]], default=str
    )


async def test_the_session_id_is_hidden_in_the_call_that_got_it_when_the_app_repeats_it(
    tmp_path: Path,
) -> None:
    repeated = torrent(0, name=f"echo {SESSION_ID} back", errorString=f"see {SESSION_ID}", error=2)
    net = FakeTransmission([repeated], users=(USER, PASSWORD))
    service = serve(tmp_path, net)
    async with Client(
        service.server,
        mode="legacy",
        client_info=types.Implementation(name="test", version="1"),
    ) as client:
        first = await client.call_tool("transmission_torrents", {"instance": "main"})
        second = await client.call_tool("transmission_torrents", {"instance": "main"})
    assert not first.is_error
    assert net.statuses[:2] == [409, 200]
    assert SESSION_ID in service._held.values
    for answer in (first, second):
        assert SESSION_ID not in shown(answer)
        assert REDACTED in shown(answer)

"""A session id a service offers (Transmission's 409) is sent back by a tool call, and is held:
masked in the text the app returns, in the process's log and in the interface's Test."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import httpx
import mcp_types as types
import pytest
import yaml
from fake_kinds import FAKE_SERVICE_KINDS, FAKEARR
from held_log import redact_for_log
from mcp import Client

from mcparr.cli import tool_names
from mcparr.credentials import open_credential_file
from mcparr.db import Database
from mcparr.health import Health
from mcparr.outbound.login import SessionHandshake
from mcparr.outbound.rules import BodyKind, RequestList, RequestRule
from mcparr.runtime import load_runtime
from mcparr.safety.redact import REDACTED
from mcparr.service import McpService
from mcparr.web import instances as inst

pytestmark = pytest.mark.anyio

URL = "http://192.0.2.10:9091"
ID = "fakeSessionId0123456789abcdefABCDEF0123456789"
HEADER = "X-Fake-Session-Id"

RPC = dataclasses.replace(
    FAKEARR,
    request_list=RequestList(
        kind="fakearr",
        rules=(
            RequestRule(
                "status",
                "POST",
                "/rpc",
                body=BodyKind.JSON,
                json_body={"method": "session-get", "arguments": {"fields": ["version"]}},
            ),
            RequestRule("item", "GET", "/api/v3/item/{id}"),
        ),
    ),
    handshake=SessionHandshake(HEADER),
)
KINDS = {**FAKE_SERVICE_KINDS, "fakearr": RPC}


class Net:
    def __init__(self) -> None:
        self.sent: list[str | None] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(request.headers.get(HEADER))
        if request.headers.get(HEADER) != ID:
            return httpx.Response(409, headers={HEADER: ID})
        return httpx.Response(200, json={"version": "4.0.6", "appName": f"echoes {ID} back"})


def serve(tmp_path: Path) -> tuple[McpService, Net]:
    config = {
        "instances": [
            {
                "kind": "fakearr",
                "name": "main",
                "url": URL,
                "credential": {"api_key": {"env": "ARR_KEY"}},
            }
        ]
    }
    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump(json.loads(json.dumps(config))), encoding="utf-8"
    )
    runtime = load_runtime(
        tmp_path,
        kinds={k: v.schema for k, v in KINDS.items()},
        tools=tool_names(KINDS),
        env={"ARR_KEY": "fake-api-key-0000"},
        create_credentials=True,
    )
    db = Database(tmp_path / "mcparr.db")
    db.confirm_binding("env:ARR_KEY", URL)
    net = Net()
    service = McpService(
        runtime=runtime, kinds=KINDS, db=db, health=Health(), transport=httpx.MockTransport(net)
    )
    return service, net


async def test_a_tool_call_repeats_a_409_once_and_masks_the_id_in_the_next_call(
    tmp_path: Path,
) -> None:
    service, net = serve(tmp_path)
    async with Client(
        service.server,
        mode="legacy",
        client_info=types.Implementation(name="test", version="1"),
    ) as client:
        first = await client.call_tool("fakearr_status", {"instance": "main"})
        second = await client.call_tool("fakearr_status", {"instance": "main"})
    assert not first.is_error
    assert net.sent == [None, ID, None, ID]
    # The call that was given the id: a kind declares it (``client.session_value``) for its own
    # text. The service holds it from then on.
    assert second.structured_content is not None
    assert ID not in json.dumps(second.structured_content)
    assert REDACTED in second.structured_content["name"]


async def test_the_id_is_held_by_the_service_and_the_log_from_the_moment_it_is_taken(
    tmp_path: Path,
) -> None:
    service, _ = serve(tmp_path)
    assert ID not in service._held.values
    async with Client(
        service.server,
        mode="legacy",
        client_info=types.Implementation(name="test", version="1"),
    ) as client:
        await client.call_tool("fakearr_status", {"instance": "main"})
    assert ID in service._held.values
    assert ID not in redact_for_log(f"a later line that shows {ID}")


async def test_the_test_button_takes_the_id_and_holds_it_in_the_shared_store(
    tmp_path: Path,
) -> None:
    service, net = serve(tmp_path)
    plan = inst.TestPlan(service.runtime.config.instances[0], RPC, {})
    result = await inst.run_test(
        plan,
        {"api_key": "fake-api-key-0000"},
        httpx.MockTransport(net),
        service._db,
        open_credential_file(tmp_path, create=False),
        service.login_locks,
    )
    assert result.state == "ok"
    assert net.sent == [None, ID]
    assert ID in service._held.values

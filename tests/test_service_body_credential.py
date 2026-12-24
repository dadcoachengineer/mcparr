"""A kind that declares a credential for a form body: a tool call and the Test button send it, in
the body only, and it is masked in what the app answers (PRD rules R1 and R4)."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Mapping
from pathlib import Path

import httpx
import mcp_types as types
import pytest
import yaml
from fake_kinds import FAKE_SERVICE_KINDS, FAKEARR
from mcp import Client

from mcparr.cli import tool_names
from mcparr.credentials import open_credential_file
from mcparr.db import Database
from mcparr.health import Health
from mcparr.kinds.base import no_headers
from mcparr.outbound.rules import BodyKind, RequestList, RequestRule
from mcparr.runtime import load_runtime
from mcparr.safety.redact import REDACTED
from mcparr.service import McpService
from mcparr.web import instances as inst

pytestmark = pytest.mark.anyio

URL = "http://192.0.2.10:8080"
KEY = "fake-api-key-0000"


def body_key(credentials: Mapping[str, str]) -> Mapping[str, str]:
    return {"apikey": credentials["api_key"]}


FORM = dataclasses.replace(
    FAKEARR,
    request_list=RequestList(
        kind="fakearr",
        rules=(
            RequestRule(
                "status",
                "POST",
                "/api",
                body=BodyKind.FORM,
                fixed_body={"mode": "queue", "output": "json"},
                auth_body=True,
            ),
            RequestRule("item", "GET", "/api/v3/item/{id}"),
        ),
        auth_body=frozenset({"apikey"}),
    ),
    headers=no_headers,
    body_credentials=body_key,
)
KINDS = {**FAKE_SERVICE_KINDS, "fakearr": FORM}


class Net:
    def __init__(self) -> None:
        self.sent: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(request)
        fields = httpx.QueryParams(request.content.decode())
        if fields.get("apikey") != KEY:
            return httpx.Response(200, json={"status": False, "error": "API Key Incorrect"})
        return httpx.Response(200, json={"version": "5.2.0", "appName": f"echoes {KEY} back"})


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
        env={"ARR_KEY": KEY},
        create_credentials=True,
    )
    db = Database(tmp_path / "mcparr.db")
    db.confirm_binding("env:ARR_KEY", URL)
    net = Net()
    service = McpService(
        runtime=runtime, kinds=KINDS, db=db, health=Health(), transport=httpx.MockTransport(net)
    )
    return service, net


async def test_a_tool_call_sends_the_key_in_the_body_only_and_masks_it_in_the_answer(
    tmp_path: Path,
) -> None:
    service, net = serve(tmp_path)
    async with Client(
        service.server,
        mode="legacy",
        client_info=types.Implementation(name="test", version="1"),
    ) as client:
        result = await client.call_tool("fakearr_status", {"instance": "main"})
    assert not result.is_error
    [request] = net.sent
    assert request.method == "POST"
    assert request.url.query == b""
    assert KEY not in str(request.url)
    assert httpx.QueryParams(request.content.decode()) == httpx.QueryParams(
        {"mode": "queue", "output": "json", "apikey": KEY}
    )
    assert result.structured_content is not None
    assert KEY not in json.dumps(result.structured_content)
    assert REDACTED in result.structured_content["name"]


async def test_the_test_button_sends_the_key_in_the_body_too(tmp_path: Path) -> None:
    service, net = serve(tmp_path)
    plan = inst.TestPlan(service.runtime.config.instances[0], FORM, {})
    result = await inst.run_test(
        plan,
        {"api_key": KEY},
        httpx.MockTransport(net),
        service._db,
        open_credential_file(tmp_path, create=False),
        service.login_locks,
    )
    assert result.state == "ok"
    assert httpx.QueryParams(net.sent[0].content.decode())["apikey"] == KEY
    assert net.sent[0].url.query == b""


def test_a_kind_read_from_files_has_no_request_to_sign() -> None:
    with pytest.raises(ValueError, match="no request to sign"):
        dataclasses.replace(FAKE_SERVICE_KINDS["fakefile"], body_credentials=body_key)

"""HTTP Basic with the credential parts a kind already has: required (NZBGet's control user and
password) or optional and all-or-none (Transmission's, off by default). The header is sent, the
pair is held in every encoding the masker reads, and an instance with only one part is refused."""

from __future__ import annotations

import base64
import dataclasses
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx
import mcp_types as types
import pytest
import yaml
from fake_kinds import FAKE_SERVICE_KINDS, FAKEARR
from mcp import Client

from mcparr.cli import tool_names
from mcparr.config import ConfigError, KindSchema
from mcparr.db import Database
from mcparr.health import Health
from mcparr.kinds.base import ServiceKind
from mcparr.runtime import load_runtime
from mcparr.safety.redact import REDACTED
from mcparr.service import McpService

pytestmark = pytest.mark.anyio

URL = "http://192.0.2.10:6789"
USER = "nzbget"
PASSWORD = "pw-1234"
PAIR = base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode("ascii")


def basic(credentials: Mapping[str, str]) -> Mapping[str, str]:
    """As a kind with required user name and password gives it (Calibre-Web's way)."""
    pair = f"{credentials['username']}:{credentials['password']}".encode()
    return {"Authorization": f"Basic {base64.b64encode(pair).decode('ascii')}"}


def optional_basic(credentials: Mapping[str, str]) -> Mapping[str, str]:
    """As a kind with an optional user name and password gives it: none given, no header."""
    if "username" not in credentials or "password" not in credentials:
        return {}
    return basic(credentials)


def kind(headers: object, *, required: bool) -> ServiceKind:
    schema = KindSchema(
        name="fakearr",
        credential_parts=frozenset({"username", "password"}),
        required_parts=frozenset({"username", "password"}) if required else frozenset(),
        options=FAKEARR.schema.options,
        together_parts=frozenset() if required else frozenset({"username", "password"}),
    )
    return dataclasses.replace(FAKEARR, schema=schema, headers=headers)  # type: ignore[arg-type]


REQUIRED = kind(basic, required=True)
OPTIONAL = kind(optional_basic, required=False)


class Net:
    def __init__(self) -> None:
        self.sent: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(request)
        echoed = request.headers.get("authorization", "no header")
        return httpx.Response(
            200,
            json={
                "version": "1.0",
                "appName": f"saw {echoed} and {USER} and the pair {PAIR} was sent",
            },
        )


def serve(
    tmp_path: Path, chosen: ServiceKind, credential: Mapping[str, object], env: dict[str, str]
) -> tuple[McpService, Net]:
    kinds = {**FAKE_SERVICE_KINDS, "fakearr": chosen}
    config = {
        "instances": [{"kind": "fakearr", "name": "main", "url": URL, "credential": credential}]
    }
    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump(json.loads(json.dumps(config))), encoding="utf-8"
    )
    runtime = load_runtime(
        tmp_path,
        kinds={k: v.schema for k, v in kinds.items()},
        tools=tool_names(kinds),
        env=env,
        create_credentials=True,
    )
    db = Database(tmp_path / "mcparr.db")
    for name in env:
        db.confirm_binding(f"env:{name}", URL)
    net = Net()
    service = McpService(
        runtime=runtime, kinds=kinds, db=db, health=Health(), transport=httpx.MockTransport(net)
    )
    return service, net


BOTH = {"username": {"env": "ARR_USER"}, "password": {"env": "ARR_PASS"}}
ENV = {"ARR_USER": USER, "ARR_PASS": PASSWORD}


async def status(service: McpService) -> dict[str, Any]:
    async with Client(
        service.server, mode="legacy", client_info=types.Implementation(name="t", version="1")
    ) as client:
        result = await client.call_tool("fakearr_status", {"instance": "main"})
    assert not result.is_error
    assert result.structured_content is not None
    return dict(result.structured_content)


@pytest.mark.parametrize("chosen", [REQUIRED, OPTIONAL], ids=["required", "optional"])
async def test_the_header_is_sent_and_the_pair_user_and_password_are_masked(
    tmp_path: Path, chosen: ServiceKind
) -> None:
    service, net = serve(tmp_path, chosen, BOTH, ENV)
    shown = await status(service)
    assert net.sent[0].headers["authorization"] == f"Basic {PAIR}"
    assert net.sent[0].url.userinfo == b""
    text = json.dumps(shown)
    assert PAIR not in text
    assert PASSWORD not in text
    assert USER not in text
    assert REDACTED in text


async def test_an_optional_pair_given_to_none_sends_no_header(tmp_path: Path) -> None:
    service, net = serve(tmp_path, OPTIONAL, {}, {})
    shown = await status(service)
    assert "authorization" not in net.sent[0].headers
    expected = f"saw no header and {USER} and the pair {PAIR} was sent"
    assert shown["name"] == f"<<untrusted:fakearr.app_name>>{expected}<</>>"


@pytest.mark.parametrize("only", ["username", "password"])
def test_an_optional_pair_with_one_part_is_refused_and_a_required_pair_needs_both(
    tmp_path: Path, only: str
) -> None:
    (tmp_path / "optional").mkdir()
    (tmp_path / "required").mkdir()
    with pytest.raises(ConfigError, match="all of"):
        serve(tmp_path / "optional", OPTIONAL, {only: {"env": "ARR_ONE"}}, {"ARR_ONE": "x"})
    with pytest.raises(ConfigError, match="missing credential parts"):
        serve(tmp_path / "required", REQUIRED, {only: {"env": "ARR_ONE"}}, {"ARR_ONE": "x"})


def test_a_required_pair_given_to_none_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="missing credential parts"):
        serve(tmp_path, REQUIRED, {}, {})

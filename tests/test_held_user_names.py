"""An HTTP Basic header's credentials are held (#134), and an instance whose user name turns up in
what an app sends is named in a health warning, never the value (#300)."""

from __future__ import annotations

import base64
import dataclasses
import json
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import mcp_types as types
import pytest
import yaml
from fake_kinds import FAKE_SERVICE_KINDS, FAKEARR
from mcp import Client

from mcparr.cli import tool_names
from mcparr.db import Database
from mcparr.health import Health, Severity
from mcparr.runtime import load_runtime
from mcparr.safety.redact import REDACTED
from mcparr.service import McpService

pytestmark = pytest.mark.anyio

URL = "http://192.0.2.10:8989"
USER = "mediafake"
PASSWORD = "fake-pass-0000"
PAIR = base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode("ascii")
WARNING = (
    "instance main: its user name was found in text MCParr returned or logged, and is masked "
    "wherever it stands (a word, or part of a container's or an image's name); a user name "
    "used for nothing else keeps such text readable"
)


def basic(credentials: Mapping[str, str]) -> Mapping[str, str]:
    pair = f"{credentials['username']}:{credentials['password']}".encode()
    return {"Authorization": f"Basic {base64.b64encode(pair).decode('ascii')}"}


BASIC_ARR = dataclasses.replace(
    FAKEARR,
    schema=dataclasses.replace(
        FAKEARR.schema,
        credential_parts=frozenset({"username", "password"}),
        required_parts=frozenset({"username", "password"}),
    ),
    headers=basic,
)
KINDS = {**FAKE_SERVICE_KINDS, "fakearr": BASIC_ARR}


@dataclass
class Net:
    app_name: str = "Fake"
    sent: list[httpx.Request] = field(default_factory=list)

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(request)
        return httpx.Response(200, json={"version": "1.0", "appName": self.app_name})


def serve(tmp_path: Path, user: str = USER) -> tuple[McpService, Health, Net]:
    config = {
        "instances": [
            {
                "kind": "fakearr",
                "name": "main",
                "url": URL,
                "credential": {"username": {"env": "ARR_USER"}, "password": {"env": "ARR_PASS"}},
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
        env={"ARR_USER": user, "ARR_PASS": PASSWORD},
        create_credentials=True,
    )
    db = Database(tmp_path / "mcparr.db")
    db.confirm_binding("env:ARR_USER", URL)
    db.confirm_binding("env:ARR_PASS", URL)
    health, net = Health(), Net()
    service = McpService(
        runtime=runtime,
        kinds=KINDS,
        db=db,
        health=health,
        transport=httpx.MockTransport(net.handler),
    )
    return service, health, net


async def app_name(service: McpService) -> Any:
    async with Client(
        service.server,
        mode="legacy",
        client_info=types.Implementation(name="test", version="1"),
    ) as client:
        result = await client.call_tool("fakearr_status", {"instance": "main"})
    assert not result.is_error
    assert result.structured_content is not None
    return result.structured_content["name"]


def warnings(health: Health) -> dict[str, str]:
    return {
        m.key: m.message
        for m in health.messages()
        if m.key.startswith("user-name-found:") and m.severity is Severity.WARNING
    }


async def test_the_basic_header_s_credentials_are_held(tmp_path: Path) -> None:
    service, _, net = serve(tmp_path)
    net.app_name = f"request with Authorization {PAIR} refused"
    assert await app_name(service) == (
        f"<<untrusted:fakearr.app_name>>request with Authorization {REDACTED} refused<</>>"
    )
    assert net.sent[0].headers["Authorization"] == f"Basic {PAIR}"


async def test_an_instance_whose_user_name_an_app_sends_is_named(tmp_path: Path) -> None:
    service, health, net = serve(tmp_path)
    assert warnings(health) == {}
    await app_name(service)
    assert warnings(health) == {}
    net.app_name = f"container {USER}-plex image fake/{USER}:latest"
    name = await app_name(service)
    assert USER not in name
    assert warnings(health) == {"user-name-found:main": WARNING}
    assert USER not in json.dumps([m.message for m in health.messages()])
    # A reload starts afresh: the warning ends until the name turns up again.
    service.use(dataclasses.replace(service.runtime))
    assert warnings(health) == {}
    net.app_name = "Fake"
    await app_name(service)
    assert warnings(health) == {}
    net.app_name = f"user {USER}"
    await app_name(service)
    assert warnings(health) == {"user-name-found:main": WARNING}


async def test_a_user_name_is_held_as_one_unless_it_is_the_password_too(tmp_path: Path) -> None:
    # #333: the shared masker finds a user name as the redactor does, and a user name that is
    # also the password (admin/admin) as a credential.
    (tmp_path / "one").mkdir()
    (tmp_path / "both").mkdir()
    service, _, _ = serve(tmp_path / "one")
    assert service._held.user_names == {USER}
    service, _, _ = serve(tmp_path / "both", user=PASSWORD)
    assert service._held.user_names == frozenset()
    assert PASSWORD in service._held.watch


async def test_a_user_name_a_test_used_is_a_credential(tmp_path: Path) -> None:
    # A value the interface's Test used is held with no part known: a credential. Test holds no
    # value an instance has now, so the value is put in as a later reload would leave it.
    service, _, _ = serve(tmp_path)
    assert service._held.user_names == {USER}
    service.unsaved.add("other", [USER], held=(), days=30, now=time.time())
    assert service._held.user_names == frozenset()


async def test_a_password_found_raises_no_user_name_warning(tmp_path: Path) -> None:
    service, health, net = serve(tmp_path)
    net.app_name = f"login failed with {PASSWORD}"
    assert PASSWORD not in await app_name(service)
    assert warnings(health) == {}


async def test_a_short_user_name_keeps_its_own_warning_only(tmp_path: Path) -> None:
    service, health, net = serve(tmp_path, user="bob")
    net.app_name = "container bob here"
    await app_name(service)
    assert warnings(health) == {}
    assert "short-credential:main" in {m.key for m in health.messages()}


async def test_a_user_name_in_refused_arguments_is_named_at_once(tmp_path: Path) -> None:
    # The call fails validation, so no result is cleaned: the arguments, scrubbed for the
    # Activity entry, are where the name was found.
    service, health, _ = serve(tmp_path)
    async with Client(
        service.server,
        mode="legacy",
        client_info=types.Implementation(name="test", version="1"),
    ) as client:
        result = await client.call_tool("fakearr_status", {"instance": USER, "bogus": 1})
    assert result.is_error
    assert warnings(health) == {"user-name-found:main": WARNING}


async def test_a_call_that_spans_a_reload_does_not_warn_from_the_old_values(
    tmp_path: Path,
) -> None:
    service, health, _ = serve(tmp_path)
    old, runtime = service._held, service.runtime
    old.scrub(f"container {USER}-plex")
    service.use(dataclasses.replace(service.runtime))
    service._note_user_names(old, runtime)
    assert warnings(health) == {}


async def test_a_call_that_spans_a_test_still_warns(tmp_path: Path) -> None:
    # A Test's values rebuild the held set from the same runtime: what the call found counts.
    service, health, _ = serve(tmp_path)
    held, runtime = service._held, service.runtime
    held.scrub(f"container {USER}-plex")
    service.hold_tested("main", ["fake-tested-0000"])
    assert service._held is not held
    service._note_user_names(held, runtime)
    assert warnings(health) == {"user-name-found:main": WARNING}

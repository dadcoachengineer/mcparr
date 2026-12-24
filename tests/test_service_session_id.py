"""A session id a service offers (Transmission's 409) is sent back by a tool call, and is held:
masked in the text the app returns, in the process's log and in the interface's Test."""

from __future__ import annotations

import contextlib
import dataclasses
import json
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Annotated

import httpx
import mcp_types as types
import pytest
import yaml
from fake_kinds import FAKE_SERVICE_KINDS, FAKEARR, InstanceName
from held_log import redact_for_log
from mcp import Client
from pydantic import Field

from mcparr.cli import tool_names
from mcparr.credentials import open_credential_file
from mcparr.db import ActivityEntry, Database
from mcparr.health import Health
from mcparr.http import HttpApp
from mcparr.kinds.base import AppWarning, Probe
from mcparr.outbound.client import ServiceClient
from mcparr.outbound.login import SessionHandshake
from mcparr.outbound.rules import BodyKind, RequestList, RequestRule
from mcparr.runtime import load_runtime
from mcparr.safety.redact import REDACTED
from mcparr.service import McpService
from mcparr.tools.registry import ToolContext, ToolError, ToolInput, ToolOutput, ToolSpec
from mcparr.web import auth
from mcparr.web import instances as inst
from mcparr.web.api import WebState, build_api

pytestmark = pytest.mark.anyio

URL = "http://192.0.2.10:9091"
ID = "fakeSessionId0123456789abcdefABCDE"
HEADER = "X-Fake-Session-Id"

HOOKS: list[Callable[[], None]] = []


class EchoInput(ToolInput):
    instance: InstanceName
    fail: bool = False
    note: Annotated[str, Field(pattern=r"^[ -~]{0,200}$", max_length=200)] = ""


class Echo(ToolOutput):
    instance: str
    name: str

    def text(self) -> str:
        return f"{self.instance}: {self.name}"


async def echo(context: ToolContext, arguments: EchoInput) -> Echo:
    """A tool that shows what the app said, as a kind that does not mask it would."""
    client = context.client(arguments.instance)
    try:
        response = await client.send("status")
    finally:
        await client.aclose()
    said = str(json.loads(response.content)["appName"])
    for hook in HOOKS:
        hook()
    if arguments.fail:
        raise ToolError(f"the app said {said}")
    return Echo(instance=arguments.instance, name=said)


async def noting_probe(client: ServiceClient) -> Probe:
    """A probe that shows what the app said, in the note of its result."""
    data = json.loads((await client.send("status")).content)
    return Probe(version=data.get("version"), note=str(data["appName"]))


async def reading_warnings(client: ServiceClient) -> list[AppWarning]:
    """The app's own list of warnings: what it says in ``warn``, as it wrote it."""
    data = json.loads((await client.send("status")).content)
    return [AppWarning("warning", "app", str(data["warn"]))]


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
    probe=noting_probe,
    warnings=reading_warnings,
    warning_requests=("status",),
    warnings_tool="fakearr_status",
    tools=(
        *FAKEARR.tools,
        ToolSpec(
            name="fakearr_echo",
            title="Fake echo",
            description="Shows what the fake app said.",
            service="fakearr",
            input_model=EchoInput,
            output_model=Echo,
            run=echo,
            requests=("status",),
        ),
    ),
)
KINDS = {**FAKE_SERVICE_KINDS, "fakearr": RPC}
OLD_KEY = "fake-api-key-0000"
NEW_KEY = "fake-api-key-1111"


@pytest.fixture(autouse=True)
def _no_hooks() -> None:
    HOOKS.clear()


class Net:
    def __init__(self) -> None:
        self.sent: list[str | None] = []
        self.said = f"echoes {ID} back"
        self.version = "4.0.6"
        self.warn = "nothing to say"

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(request.headers.get(HEADER))
        if request.headers.get(HEADER) != ID:
            return httpx.Response(409, headers={HEADER: ID})
        return httpx.Response(
            200, json={"version": self.version, "appName": self.said, "warn": self.warn}
        )


def serve(tmp_path: Path, name: str = "main") -> tuple[McpService, Net]:
    config = {
        "instances": [
            {
                "kind": "fakearr",
                "name": name,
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
        env={"ARR_KEY": OLD_KEY},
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
        {"api_key": OLD_KEY},
        httpx.MockTransport(net),
        service._db,
        open_credential_file(tmp_path, create=False),
        service.login_locks,
    )
    assert result.state == "ok"
    assert net.sent == [None, ID]
    assert ID in service._held.values


def _client(service: McpService, name: str = "test") -> Client:
    return Client(
        service.server,
        mode="legacy",
        client_info=types.Implementation(name=name, version="1"),
    )


def _shown(result: types.CallToolResult) -> str:
    return json.dumps(
        [result.structured_content, [c.model_dump() for c in result.content]], default=str
    )


async def test_the_id_the_app_gave_is_hidden_in_the_answer_that_echoes_it(tmp_path: Path) -> None:
    service, _ = serve(tmp_path)
    async with _client(service) as client:
        first = await client.call_tool("fakearr_echo", {"instance": "main"})
    assert not first.is_error
    assert ID not in _shown(first)
    assert REDACTED in _shown(first)


async def test_the_id_the_app_gave_is_hidden_in_the_error_of_the_same_call(
    tmp_path: Path,
) -> None:
    service, _ = serve(tmp_path)
    async with _client(service) as client:
        first = await client.call_tool("fakearr_echo", {"instance": "main", "fail": True})
    assert first.is_error
    assert ID not in _shown(first)
    assert REDACTED in _shown(first)


async def test_a_key_a_save_replaced_during_the_call_stays_hidden_in_its_answer(
    tmp_path: Path,
) -> None:
    service, net = serve(tmp_path)
    net.said = f"the old key {OLD_KEY} and {ID}"
    replaced = load_runtime(
        tmp_path,
        kinds={k: v.schema for k, v in KINDS.items()},
        tools=tool_names(KINDS),
        env={"ARR_KEY": NEW_KEY},
        create_credentials=True,
    )
    HOOKS.append(lambda: service.use(replaced))
    async with _client(service) as client:
        answer = await client.call_tool("fakearr_echo", {"instance": "main"})
        failed = await client.call_tool("fakearr_echo", {"instance": "main", "fail": True})
    assert service.runtime is replaced
    assert OLD_KEY not in service._held.values
    assert ID not in _shown(answer)
    assert OLD_KEY not in _shown(answer)
    assert REDACTED in _shown(answer)
    # The second call began after the save, so its own set no longer has the old key.
    assert ID not in _shown(failed)


async def test_a_key_a_save_replaced_during_the_call_stays_hidden_in_its_error(
    tmp_path: Path,
) -> None:
    service, net = serve(tmp_path)
    net.said = f"the old key {OLD_KEY}"
    replaced = load_runtime(
        tmp_path,
        kinds={k: v.schema for k, v in KINDS.items()},
        tools=tool_names(KINDS),
        env={"ARR_KEY": NEW_KEY},
        create_credentials=True,
    )
    HOOKS.append(lambda: service.use(replaced))
    async with _client(service) as client:
        failed = await client.call_tool("fakearr_echo", {"instance": "main", "fail": True})
    assert failed.is_error
    assert OLD_KEY not in service._held.values
    assert OLD_KEY not in _shown(failed)


@contextlib.asynccontextmanager
async def _interface(
    service: McpService, tmp_path: Path, net: Net
) -> AsyncIterator[httpx.AsyncClient]:
    """The interface's API over ``service``'s own session store, as the program wires it."""
    state = WebState(
        db=service._db,
        data_dir=tmp_path,
        health=Health(),
        kinds=KINDS,
        tools=tool_names(KINDS),
        env={"ARR_KEY": OLD_KEY},
        transport=httpx.MockTransport(net),
        login_locks=service.login_locks,
        hold_tested=service.hold_tested,
    )
    app = HttpApp(service.server, lambda: service.runtime, build_api(state))
    auth.create_admin(service._db, tmp_path, "admin", "fake-password-0000")
    origin = "http://localhost:9797"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 50000)),
        base_url=origin,
        headers={"origin": origin},
    ) as c:
        login = await c.post(
            "/api/v1/login", json={"username": "admin", "password": "fake-password-0000"}
        )
        c.headers["x-csrf-token"] = login.json()["csrf_token"]
        yield c


async def test_the_test_button_does_not_show_the_id_in_the_answer_it_gave(
    tmp_path: Path,
) -> None:
    service, net = serve(tmp_path)
    net.version = ID
    async with _interface(service, tmp_path, net) as c:
        draft = {
            "kind": "fakearr",
            "name": "tried",
            "url": URL,
            "credential": {"api_key": {"source": "env", "env": "ARR_KEY"}},
            "options": {},
        }
        result = await c.post("/api/v1/instances/test", json={"instance": draft})
    assert result.status_code == 200, result.text
    assert result.json()["state"] == "ok"
    assert net.sent == [None, ID]
    assert ID not in result.text
    assert REDACTED in result.json()["detail"]
    assert REDACTED in result.json()["version"]


async def test_stack_health_hides_the_id_in_an_apps_own_warning_of_the_call_that_took_it(
    tmp_path: Path,
) -> None:
    service, net = serve(tmp_path)
    net.said = "plain"
    net.warn = f"the session {ID} is open"
    async with _client(service) as client:
        answer = await client.call_tool("stack_health", {})
    assert not answer.is_error
    assert ID in service._held.values
    assert "the session" in _shown(answer)
    assert ID not in _shown(answer)
    assert REDACTED in _shown(answer)


def _row(service: McpService) -> ActivityEntry:
    """The one row of Activity, as it is stored."""
    (record,) = service._db.activity_page()
    return record.entry


async def test_the_activity_row_hides_a_key_a_save_replaced_during_the_call(
    tmp_path: Path,
) -> None:
    # The old key is the instance's name, the client's name and a call argument: each is text
    # the row keeps, and the call began holding the key that the save then replaced.
    service, _ = serve(tmp_path, name=OLD_KEY)
    replaced = load_runtime(
        tmp_path,
        kinds={k: v.schema for k, v in KINDS.items()},
        tools=tool_names(KINDS),
        env={"ARR_KEY": NEW_KEY},
        create_credentials=True,
    )
    HOOKS.append(lambda: service.use(replaced))
    async with _client(service, name=f"client {OLD_KEY}") as client:
        await client.call_tool("fakearr_echo", {"instance": OLD_KEY, "note": f"a {OLD_KEY} b"})
    assert OLD_KEY not in service._held.values
    row = _row(service)
    for text in (row.client, row.instance, row.arguments):
        assert text is not None
        assert OLD_KEY not in text
    assert REDACTED in row.client
    assert row.instance is not None
    assert REDACTED in row.arguments


async def test_the_activity_row_hides_a_session_id_that_appears_during_the_call(
    tmp_path: Path,
) -> None:
    service, _ = serve(tmp_path)
    assert ID not in service._held.values
    async with _client(service, name=f"client {ID}") as client:
        await client.call_tool("fakearr_echo", {"instance": "main", "note": f"a {ID} b"})
    assert ID in service._held.values
    row = _row(service)
    assert ID not in row.client
    assert ID not in row.arguments
    assert REDACTED in row.client
    assert REDACTED in row.arguments


@pytest.mark.parametrize("header", ["X-Api-Key", "x-api-key"])
def test_a_kind_refuses_a_handshake_header_that_is_one_of_its_credential_headers(
    header: str,
) -> None:
    with pytest.raises(ValueError, match="one of the credential headers"):
        dataclasses.replace(RPC, handshake=SessionHandshake(header))


def test_a_kind_takes_a_handshake_header_that_no_credential_uses() -> None:
    assert dataclasses.replace(RPC, handshake=SessionHandshake("X-Other-Id")).handshake is not None

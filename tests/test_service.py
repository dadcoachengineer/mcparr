"""The MCP service end to end over the SDK's in-process client, in both protocol eras."""

from __future__ import annotations

import dataclasses
import json
import re
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

import anyio
import httpx
import main_service
import mcp_types as types
import pytest
import yaml
from fake_kinds import FAKE_SERVICE_KINDS, InstanceName, Status
from mcp import Client
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from pydantic import BaseModel, Field
from starlette.requests import Request

from mcparr import service as service_module
from mcparr.cli import tool_names
from mcparr.db import Database
from mcparr.health import Health, Severity
from mcparr.kinds.common import message
from mcparr.outbound.rules import RequestNotAllowed
from mcparr.runtime import Runtime, load_runtime
from mcparr.safety.fence import clean_text, strip_invisible
from mcparr.safety.redact import REDACTED, HeldSecrets
from mcparr.service import MAX_RESULT_BYTES, McpService, _answer_size, clean_result, may_hide
from mcparr.tools.fit import cut_note
from mcparr.tools.registry import (
    STRUCTURED_HEADING,
    ToolError,
    ToolInput,
    ToolItem,
    ToolOutput,
)
from mcparr.tools.stack import StackHealth

pytestmark = pytest.mark.anyio

FAKE_KEY = "fake-api-key-0000"
ARR_URL = "http://192.0.2.10:8989"


@dataclass
class Net:
    """A fake network: records every request that passes the guard and answers it."""

    status: int = 200
    body: dict[str, Any] = field(
        default_factory=lambda: {"version": "4.0.20.3014", "appName": "Fake<arr>"}
    )
    requests: list[httpx.Request] = field(default_factory=list)

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self.status, json=self.body)


@dataclass
class Setup:
    data_dir: Path
    db: Database
    health: Health
    net: Net
    service: McpService

    def load(self, *, create: bool = False) -> Runtime:
        return load_runtime(
            self.data_dir,
            kinds={k: v.schema for k, v in FAKE_SERVICE_KINDS.items()},
            tools=tool_names(FAKE_SERVICE_KINDS),
            env={"ARR_KEY": FAKE_KEY},
            create_credentials=create,
        )

    def write(self, data: dict[str, Any]) -> None:
        (self.data_dir / "config.yaml").write_text(
            yaml.safe_dump(json.loads(json.dumps(data))), encoding="utf-8"
        )


ARR = {
    "kind": "fakearr",
    "name": "main",
    "url": ARR_URL,
    "credential": {"api_key": {"env": "ARR_KEY"}},
}


def make_setup(tmp_path: Path, config: dict[str, Any], *, bind: bool = True) -> Setup:
    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump(json.loads(json.dumps(config))), encoding="utf-8"
    )
    db = Database(tmp_path / "mcparr.db")
    if bind:
        db.confirm_binding("env:ARR_KEY", ARR_URL)
    net = Net()
    health = Health()
    setup = Setup(tmp_path, db, health, net, None)  # type: ignore[arg-type]
    setup.service = McpService(
        runtime=setup.load(create=True),
        kinds=FAKE_SERVICE_KINDS,
        db=db,
        health=health,
        transport=httpx.MockTransport(net.handler),
    )
    return setup


@pytest.fixture
def setup(tmp_path: Path) -> Setup:
    return make_setup(tmp_path, {"instances": [ARR, {"kind": "fakefile", "name": "logs"}]})


def client(setup: Setup, mode: str = "legacy", **kwargs: Any) -> Client:
    return Client(
        setup.service.server,
        mode=mode,
        client_info=types.Implementation(name="test\nclient", version="1"),
        **kwargs,
    )


async def names(c: Client) -> set[str]:
    return {tool.name for tool in (await c.list_tools()).tools}


@pytest.mark.parametrize("mode", ["legacy", "auto"])
async def test_tools_are_listed_read_only_with_schemas(setup: Setup, mode: str) -> None:
    async with client(setup, mode) as c:
        tools = (await c.list_tools()).tools
    assert {t.name for t in tools} == {"stack_health", "fakearr_status", "fakearr_queue"}
    for tool in tools:
        assert tool.annotations is not None
        assert tool.annotations.read_only_hint is True
        assert tool.annotations.destructive_hint is False
        assert tool.annotations.open_world_hint is False
        assert tool.output_schema is not None
        assert tool.input_schema["additionalProperties"] is False


async def test_a_switched_off_tool_is_not_listed_or_callable(tmp_path: Path) -> None:
    setup = make_setup(
        tmp_path, {"instances": [ARR], "tools": {"overrides": {"fakearr_status": "disabled"}}}
    )
    async with client(setup) as c:
        assert "fakearr_status" not in await names(c)
        result = await c.call_tool("fakearr_status", {"instance": "main"})
    assert result.is_error
    assert setup.net.requests == []
    [entry] = setup.db.recent_activity()
    assert entry.outcome == "refused"


async def test_tools_of_a_kind_without_an_enabled_instance_are_not_listed(tmp_path: Path) -> None:
    setup = make_setup(tmp_path, {"instances": [{**ARR, "enabled": False}]})
    async with client(setup) as c:
        assert await names(c) == {"stack_health"}


async def test_a_switched_on_tool_without_an_instance_raises_a_health_message(
    tmp_path: Path,
) -> None:
    setup = make_setup(tmp_path, {"tools": {"overrides": {"fakearr_status": "enabled"}}})
    [message] = setup.health.messages()
    assert message.key == "tool:fakearr_status"


async def test_a_call_returns_structured_and_text_content_and_is_recorded(setup: Setup) -> None:
    async with client(setup) as c:
        result = await c.call_tool("fakearr_status", {"instance": "main"})
    assert not result.is_error
    assert result.structured_content == {
        "instance": "main",
        "version": "4.0.20.3014",
        "name": "<<untrusted:fakearr.app_name>>Fake&lt;arr&gt;<</>>",
    }
    [content] = result.content
    assert isinstance(content, types.TextContent)
    # The short text form, then the whole structured result as JSON, for clients that give the
    # model only the text block (#104).
    short, heading, serialized = content.text.partition(f"\n\n{STRUCTURED_HEADING}\n")
    assert short == "main: <<untrusted:fakearr.app_name>>Fake&lt;arr&gt;<</>> 4.0.20.3014"
    assert heading
    assert json.loads(serialized) == result.structured_content
    [request] = setup.net.requests
    assert request.url.path == "/api/v3/system/status"
    assert request.headers["x-api-key"] == FAKE_KEY
    [entry] = setup.db.recent_activity()
    assert (entry.tool, entry.instance, entry.outcome, entry.client) == (
        "fakearr_status",
        "main",
        "ok",
        "test client",
    )
    assert entry.result_bytes > 0
    assert json.loads(entry.arguments) == {"instance": "main"}


async def test_no_credential_is_sent_before_its_origin_is_confirmed(tmp_path: Path) -> None:
    setup = make_setup(tmp_path, {"instances": [ARR]}, bind=False)
    assert [m.key for m in setup.health.messages()] == ["binding:main"]
    async with client(setup) as c:
        result = await c.call_tool("fakearr_status", {"instance": "main"})
    assert result.is_error
    assert "not yet confirmed" in result.content[0].text  # type: ignore[union-attr]
    assert setup.net.requests == []


@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"instance": "main", "extra": 1},
        {"instance": "../main"},
        {"instance": "main?apikey=x"},
        {"instance": 7},
    ],
)
async def test_invalid_arguments_are_refused_before_any_request(
    setup: Setup, arguments: dict[str, Any]
) -> None:
    async with client(setup) as c:
        result = await c.call_tool("fakearr_status", arguments)
    assert result.is_error
    assert "invalid arguments" in result.content[0].text  # type: ignore[union-attr]
    assert setup.net.requests == []
    assert setup.db.recent_activity()[0].outcome == "invalid"


async def test_recorded_arguments_are_redacted(setup: Setup) -> None:
    async with client(setup) as c:
        await c.call_tool("fakearr_status", {"instance": "x", "apikey": FAKE_KEY})
    [entry] = setup.db.recent_activity()
    assert FAKE_KEY not in entry.arguments


async def test_a_service_error_names_no_url(setup: Setup) -> None:
    setup.net.status = 500
    async with client(setup) as c:
        result = await c.call_tool("fakearr_status", {"instance": "main"})
    text = result.content[0].text  # type: ignore[union-attr]
    assert result.is_error
    assert "HTTP 500" in text
    assert "192.0.2.10" not in text
    assert "/api" not in text


async def test_an_unexpected_failure_shows_no_exception_text(
    setup: Setup, caplog: pytest.LogCaptureFixture
) -> None:
    async with client(setup) as c:
        result = await c.call_tool("fakearr_queue", {"instance": "main", "id": 3})
    text = result.content[0].text  # type: ignore[union-attr]
    assert result.is_error
    assert text == "fakearr_queue: internal error; see MCParr's log"
    assert setup.db.recent_activity()[0].outcome == "error"


async def test_a_failure_outside_the_run_is_recorded_as_an_error_not_cancelled(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("fake failure")

    monkeypatch.setattr(setup.service, "_run", broken)
    async with client(setup) as c:
        with pytest.raises(Exception):  # noqa: B017, PT011 - the SDK's wrapper is not the point
            await c.call_tool("fakearr_status", {"instance": "main"})
    assert setup.db.recent_activity()[0].outcome == "error"


@pytest.mark.parametrize(
    ("peer", "recorded"),
    [(None, ("stdio", None)), ("198.51.100.20", ("http", "198.51.100.20"))],
)
async def test_a_cancel_is_recorded_as_cancelled_and_reraised(
    setup: Setup,
    monkeypatch: pytest.MonkeyPatch,
    peer: str | None,
    recorded: tuple[str, str | None],
) -> None:
    started = anyio.Event()
    reached: list[str] = []

    async def waiting(*args: Any, **kwargs: Any) -> Any:
        started.set()
        await anyio.sleep(60)

    monkeypatch.setattr(setup.service, "_run", waiting)
    ctx = SimpleNamespace(
        protocol_version=next(iter(MODERN_PROTOCOL_VERSIONS)),
        session=SimpleNamespace(client_params=None),
        # Over HTTP, the call's request: its transport and address are recorded too (#324).
        request=None
        if peer is None
        else Request({"type": "http", "headers": [], "client": (peer, 50000)}),
    )
    params = types.CallToolRequestParams(name="fakearr_status", arguments={"instance": "main"})

    async def call() -> None:
        try:
            await setup.service._call_tool(ctx, params)  # type: ignore[arg-type]
        except anyio.get_cancelled_exc_class():
            reached.append("reraised")
            raise

    with anyio.fail_after(10):
        async with anyio.create_task_group() as group:
            group.start_soon(call)
            await started.wait()
            group.cancel_scope.cancel()
    assert reached == ["reraised"]
    [entry] = setup.db.recent_activity()
    assert (entry.outcome, entry.transport, entry.address) == ("cancelled", *recorded)


async def test_an_unknown_instance_is_a_tool_error(setup: Setup) -> None:
    async with client(setup) as c:
        result = await c.call_tool("fakearr_status", {"instance": "other"})
    assert result.is_error
    assert "no enabled fakearr instance" in result.content[0].text  # type: ignore[union-attr]


async def test_stack_health(setup: Setup) -> None:
    async with client(setup) as c:
        result = await c.call_tool("stack_health", {})
    assert result.structured_content is not None
    instances = {i["instance"]: i for i in result.structured_content["instances"]}
    assert instances["main"]["state"] == "ok"
    assert instances["main"]["version"] == "4.0.20.3014"
    assert instances["logs"]["state"] == "file_source"
    assert [r.url.path for r in setup.net.requests] == ["/api/v3/system/status"]


@pytest.mark.parametrize(
    ("status", "body", "state", "version"),
    [
        (500, {}, "error", None),
        (200, {"version": "<script>"}, "ok", None),
        (200, ["not", "a", "dict"], "ok", None),
    ],
)
async def test_stack_health_reports_failures_and_drops_odd_versions(
    setup: Setup, status: int, body: Any, state: str, version: str | None
) -> None:
    setup.net.status = status
    setup.net.body = body
    async with client(setup) as c:
        result = await c.call_tool("stack_health", {})
    assert result.structured_content is not None
    main = result.structured_content["instances"][0]
    assert (main["state"], main["version"]) == (state, version)


async def test_stack_health_on_an_unbound_disabled_and_unreachable_stack(tmp_path: Path) -> None:
    second = {**ARR, "name": "second", "url": "http://192.0.2.11:8989"}
    setup = make_setup(
        tmp_path, {"instances": [ARR, second, {**ARR, "name": "off", "enabled": False}]}
    )

    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused at http://192.0.2.10:8989")

    setup.service._transport = httpx.MockTransport(unreachable)
    async with client(setup) as c:
        result = await c.call_tool("stack_health", {})
    assert result.structured_content is not None
    states = {i["instance"]: i["state"] for i in result.structured_content["instances"]}
    assert states == {"main": "unreachable", "second": "not_confirmed", "off": "disabled"}
    messages = result.structured_content["messages"]
    assert messages == [
        {
            "severity": "warning",
            "message": "instance second: its credential is not confirmed for its URL, so "
            "nothing is sent to it",
        }
    ]
    assert "192.0.2" not in json.dumps(result.structured_content)


async def test_a_bad_json_body_is_reported_without_detail(setup: Setup) -> None:
    def garbage(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"not json")

    setup.service._transport = httpx.MockTransport(garbage)
    async with client(setup) as c:
        result = await c.call_tool("stack_health", {})
    assert result.structured_content is not None
    assert result.structured_content["instances"][0]["state"] == "error"


async def test_legacy_clients_are_told_when_the_tool_list_changes(setup: Setup) -> None:
    received: list[str] = []

    async def on_message(message: Any) -> None:
        if isinstance(message, types.ToolListChangedNotification):
            received.append(message.method)

    async with client(setup, "legacy", message_handler=on_message) as c:
        assert "fakearr_status" in await names(c)
        setup.write({"instances": [ARR], "tools": {"default": "disabled"}})
        setup.service.use(setup.load())
        await setup.service.notify_tools_changed()
        with anyio.fail_after(5):
            while "notifications/tools/list_changed" not in received:
                await anyio.sleep(0.01)
        assert await names(c) == set()


async def test_modern_clients_are_told_on_their_listen_stream(setup: Setup) -> None:
    async with client(setup, "auto") as c:
        async with c.listen(tools_list_changed=True) as subscription:
            setup.service.use(setup.load())
            await setup.service.notify_tools_changed()
            with anyio.fail_after(5):
                event = await subscription.__anext__()
        assert type(event).__name__ == "ToolsListChanged"


async def test_a_closed_legacy_session_is_forgotten(setup: Setup) -> None:
    async with client(setup) as c:
        await c.list_tools()
    await setup.service.notify_tools_changed()
    await setup.service.notify_tools_changed()


def test_health_and_severity_types_line_up() -> None:
    assert {s.value for s in Severity} == {"info", "warning", "error"}


async def test_the_server_announces_tool_list_changes(setup: Setup) -> None:
    assert setup.service.server.create_initialization_options().capabilities.tools is not None
    capabilities = setup.service.initialization_options().capabilities
    assert capabilities.tools is not None
    assert capabilities.tools.list_changed is True


# --- review round 1 on #8 -----------------------------------------------------------------------


def swap(setup: Setup, name: str, **changes: Any) -> None:
    tools = setup.service.registry.tools
    assert isinstance(tools, dict)
    tools[name] = dataclasses.replace(tools[name], **changes)


async def test_a_cancelled_call_is_still_recorded(setup: Setup) -> None:
    started = anyio.Event()

    async def slow(context: Any, arguments: Any) -> Any:
        started.set()
        await anyio.sleep(60)

    swap(setup, "fakearr_status", run=slow)
    async with client(setup) as c:
        with anyio.move_on_after(5):
            async with anyio.create_task_group() as group:
                group.start_soon(c.call_tool, "fakearr_status", {"instance": "main"})
                await started.wait()
                group.cancel_scope.cancel()
    with anyio.fail_after(5):
        while not setup.db.recent_activity():
            await anyio.sleep(0.02)
    entry = setup.db.recent_activity()[0]
    assert (entry.tool, entry.outcome) == ("fakearr_status", "cancelled")


async def test_the_activity_instance_is_cleaned_capped_and_redacted(setup: Setup) -> None:
    hostile = "\x1b[31m‮" + "Z" * 50_000
    async with client(setup) as c:
        await c.call_tool("nothing_here", {"instance": hostile})
        await c.call_tool("nothing_here", {"instance": "apikey=fake-key-0000"})
    first, second = setup.db.recent_activity()[:2]
    for entry in (first, second):
        assert entry.instance is not None
        assert len(entry.instance) <= 64
        assert "\x1b" not in entry.instance
        assert "‮" not in entry.instance
        assert "fake-key-0000" not in entry.instance


@pytest.mark.parametrize("padding", range(50, 64))
async def test_a_held_key_after_50_to_63_characters_leaves_no_front_in_a_name(
    setup: Setup, padding: int
) -> None:
    """A name is cut to 64 characters after it is masked, never before: a cut before it would
    leave the front of the key (``fake-api``) at the end of the name, for no masking to find."""
    name = "w" * padding + FAKE_KEY
    async with client(setup) as c:
        # An unknown tool: its name in Activity and in the error, and an instance in Activity.
        unknown = await c.call_tool(name, {"instance": name})
        # A known tool: an instance that is not one, in its error.
        known = await c.call_tool("fakearr_status", {"instance": name})
    front = re.compile(r"fake(?!arr)")  # the key's front; the tool's own name is ``fakearr_status``
    for entry in setup.db.recent_activity():
        assert not front.search(entry.tool or ""), (padding, entry.tool)
        assert not front.search(entry.instance or ""), (padding, entry.instance)
        assert not front.search(entry.arguments), (padding, entry.arguments)
    for result in (unknown, known):
        text = result.content[0].text  # type: ignore[union-attr]
        assert not front.search(text), (padding, text)
    assert "no tool named" in unknown.content[0].text  # type: ignore[union-attr]


class Colour(StrEnum):
    RED = "red"
    BLUE = "blue"


class ColourInput(ToolInput):
    instance: InstanceName
    colour: Colour


async def test_an_enum_argument_can_be_called(setup: Setup) -> None:
    async def run(context: Any, arguments: ColourInput) -> Status:
        return Status(instance=arguments.instance, version=None, name=arguments.colour.value)

    swap(setup, "fakearr_status", input_model=ColourInput, run=run)
    async with client(setup) as c:
        good = await c.call_tool("fakearr_status", {"instance": "main", "colour": "blue"})
        bad = await c.call_tool("fakearr_status", {"instance": "main", "colour": "green"})
        typed = await c.call_tool("fakearr_status", {"instance": 5, "colour": "red"})
    assert not good.is_error
    assert good.structured_content is not None
    assert good.structured_content["name"] == "blue"
    assert bad.is_error
    assert typed.is_error


async def test_a_tool_sends_only_the_requests_it_declares(setup: Setup) -> None:
    async def sneaky(context: Any, arguments: Any) -> Status:
        client_ = context.client(arguments.instance)
        try:
            await client_.send("item", path={"id": 1})
        finally:
            await client_.aclose()
        raise AssertionError("unreachable")

    swap(setup, "fakearr_status", run=sneaky)
    async with client(setup) as c:
        result = await c.call_tool("fakearr_status", {"instance": "main"})
    assert result.is_error
    assert "request list" in result.content[0].text  # type: ignore[union-attr]
    assert setup.net.requests == []


async def test_an_oversized_result_is_refused(setup: Setup) -> None:
    async def huge(context: Any, arguments: Any) -> Status:
        return Status(instance="main", version=None, name="x" * 300_000)

    swap(setup, "fakearr_status", run=huge)
    async with client(setup) as c:
        result = await c.call_tool("fakearr_status", {"instance": "main"})
    assert result.is_error
    assert "too large" in result.content[0].text  # type: ignore[union-attr]
    assert setup.db.recent_activity()[0].outcome == "error"


class Row(ToolItem):
    name: str


class Rows(ToolOutput):
    items_field = "items"
    empty_page_is_the_end = True

    instance: str
    total: int
    returned: int
    truncated: bool
    items: list[Row]

    def text(self) -> str:
        return f"{self.instance}: {self.returned} of {self.total} rows"


def rows(count: int, length: int) -> Rows:
    items = [Row(name=f"{n:04d}" + "x" * length) for n in range(count)]
    return Rows(instance="main", total=count, returned=count, truncated=False, items=items)


def dumped_size(output: ToolOutput) -> int:
    return len(json.dumps(output.model_dump(mode="json")))


async def test_a_list_over_the_size_limit_is_cut_from_the_end_to_fit(setup: Setup) -> None:
    full = rows(500, 1000)
    assert dumped_size(full) > MAX_RESULT_BYTES

    async def long_list(context: Any, arguments: Any) -> Rows:
        return full

    swap(setup, "fakearr_status", run=long_list, output_model=Rows)
    async with client(setup) as c:
        result = await c.call_tool("fakearr_status", {"instance": "main"})
    assert not result.is_error
    structured = result.structured_content
    assert structured is not None
    count = structured["returned"]
    assert 0 < count < 500
    assert structured["truncated"] is True
    assert structured["total"] == 500
    # The first items, in order, as many as fit and no more.
    assert [r["name"] for r in structured["items"]] == [r.name for r in full.items[:count]]
    assert len(json.dumps(structured)) <= MAX_RESULT_BYTES
    text = result.content[0].text  # type: ignore[union-attr]
    assert text.startswith(f"main: {count} of 500 rows\n")
    assert f"{500 - count} more items not shown" in text
    bigger = full.first(count + 1)
    note = cut_note(full, bigger, NoArguments(), "items")
    assert _answer_size(bigger, bigger.model_dump(mode="json"), note) > MAX_RESULT_BYTES
    assert len(text) <= MAX_RESULT_BYTES
    [entry] = setup.db.recent_activity()
    assert entry.outcome == "ok"
    assert 0 < entry.result_bytes <= MAX_RESULT_BYTES


class Pager(ToolInput):
    pages_by = "offset"
    instance: str | None = None
    offset: int = 0


def page_of(count: int, length: int, more: bool) -> Rows:
    return rows(count, length).model_copy(update={"truncated": more, "total": count + 50})


async def read_rows(setup: Setup, page: Rows, **arguments: Any) -> Any:
    async def run(context: Any, given: Any) -> Rows:
        return page

    swap(setup, "fakearr_status", run=run, output_model=Rows, input_model=Pager)
    async with client(setup) as c:
        return await c.call_tool("fakearr_status", {"instance": "main", **arguments})


async def test_a_page_ended_by_its_limit_says_how_to_read_on_once_in_text_and_notes(
    setup: Setup,
) -> None:
    result = await read_rows(setup, page_of(5, 10, True), offset=20)
    structured = result.structured_content
    assert structured["notes"] == ["Ask with offset=25 to read on."]
    text = result.content[0].text
    head = text.partition("The structured result")[0]
    assert head.count("Ask with offset=25 to read on.") == 1
    assert text.count("Ask with offset=25 to read on.") == 2  # once more in the JSON


async def test_the_last_page_and_a_page_with_no_row_name_no_next_page(setup: Setup) -> None:
    result = await read_rows(setup, page_of(5, 10, False), offset=20)
    assert "notes" not in result.structured_content
    assert "read on" not in result.content[0].text
    # A page past the end says so (#599), and still names no next page.
    result = await read_rows(setup, page_of(0, 10, False), offset=20)
    assert result.structured_content["notes"] == ["No row is at offset=20 or after."]
    assert "read on" not in result.content[0].text


async def test_the_hint_cannot_push_an_answer_over_the_limit(setup: Setup) -> None:
    """Rows that fit alone, and no longer fit with the sentence: the answer is cut, and what it
    says reads on after the rows it really shows."""
    hint = "Ask with offset=20 to read on."
    for extra in range(0, 3000):
        page = page_of(38, 1000, True)
        first = page.items[0].model_copy(update={"name": "x" * extra})
        page = page.model_copy(update={"items": [first, *page.items[1:]]})
        bare = _answer_size(page, page.model_dump(mode="json"), None)
        said = page.model_copy(update={"notes": [hint]})
        with_hint = _answer_size(said, said.model_dump(mode="json"), hint)
        if bare <= MAX_RESULT_BYTES < with_hint:
            break
    else:
        raise AssertionError("no row length puts the answer between the two sizes")
    result = await read_rows(setup, page, offset=0)
    structured = result.structured_content
    assert structured["returned"] < 38
    assert structured["notes"][0].endswith(f"Ask with offset={structured['returned']} to read on.")
    assert len(result.content[0].text) <= MAX_RESULT_BYTES
    assert (
        _answer_size(Rows.model_validate(structured), structured, structured["notes"][0])
        <= MAX_RESULT_BYTES
    )


async def test_a_list_whose_first_item_is_over_the_limit_is_refused(setup: Setup) -> None:
    async def one_huge(context: Any, arguments: Any) -> Rows:
        return rows(3, 300_000)

    swap(setup, "fakearr_status", run=one_huge, output_model=Rows)
    async with client(setup) as c:
        result = await c.call_tool("fakearr_status", {"instance": "main"})
    assert result.is_error
    assert "too large" in result.content[0].text  # type: ignore[union-attr]
    assert setup.db.recent_activity()[0].outcome == "error"


class NoArguments(ToolInput):
    pass


async def test_the_instance_a_tool_chose_itself_is_recorded(tmp_path: Path) -> None:
    setup = make_setup(tmp_path, {"instances": [ARR, {"kind": "fakefile", "name": "logs"}]})

    async def chosen(context: Any, arguments: Any) -> Status:
        client_ = context.client("main")
        await client_.aclose()
        return Status(instance="main", version=None, name="x")

    swap(setup, "fakearr_status", run=chosen, input_model=NoArguments)
    async with client(setup) as c:
        result = await c.call_tool("fakearr_status", {})
    assert not result.is_error
    [entry] = setup.db.recent_activity()
    assert (entry.instance, entry.arguments) == ("main", "{}")


async def test_no_instance_is_recorded_when_a_tool_read_several_of_its_own(tmp_path: Path) -> None:
    setup = make_setup(tmp_path, {"instances": [ARR, {**ARR, "name": "second"}]})

    async def both(context: Any, arguments: Any) -> Status:
        for name in ("main", "second"):
            await context.client(name).aclose()
        return Status(instance="main", version=None, name="x")

    swap(setup, "fakearr_status", run=both, input_model=NoArguments)
    async with client(setup) as c:
        await c.call_tool("fakearr_status", {})
    [entry] = setup.db.recent_activity()
    assert entry.instance is None


async def test_arguments_are_recorded_as_typed_with_hidden_characters_escaped(
    setup: Setup,
) -> None:
    async with client(setup) as c:
        result = await c.call_tool("fakearr_status", {"instance": "Séance\u202e\u2028"})
    assert result.is_error  # not an instance name, but recorded all the same
    [entry] = setup.db.recent_activity()
    assert entry.arguments == '{"instance": "Séance\\u202e\\u2028"}'


@pytest.mark.parametrize(
    "hidden", ["\u00a0", "\u3000", "\u3164", "\u2800", "\u115f", "\ufe0f", "\U000e0100"]
)
async def test_characters_that_show_as_blank_are_escaped(setup: Setup, hidden: str) -> None:
    async with client(setup) as c:
        await c.call_tool("fakearr_status", {"instance": f"a{hidden}b"})
    [entry] = setup.db.recent_activity()
    assert entry.arguments == '{"instance": "a' + json.dumps(hidden)[1:-1] + 'b"}'


async def test_a_stack_tool_is_not_recorded_under_the_instance_it_read(setup: Setup) -> None:
    async with client(setup) as c:
        await c.call_tool("stack_health", {})
    [entry] = setup.db.recent_activity()
    assert entry.instance is None


async def test_one_odd_probe_does_not_hide_the_others(tmp_path: Path) -> None:
    second = {**ARR, "name": "second"}
    setup = make_setup(tmp_path, {"instances": [ARR, second]})
    calls = 0
    real = FAKE_SERVICE_KINDS["fakearr"].probe
    assert real is not None

    async def odd(client_: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise KeyError("version")
        return await real(client_)

    kinds = dict(FAKE_SERVICE_KINDS)
    kinds["fakearr"] = dataclasses.replace(kinds["fakearr"], probe=odd)
    setup.service = McpService(
        runtime=setup.service.runtime,
        kinds=kinds,
        db=setup.db,
        health=setup.health,
        transport=httpx.MockTransport(setup.net.handler),
    )
    async with client(setup) as c:
        result = await c.call_tool("stack_health", {})
    assert not result.is_error
    assert result.structured_content is not None
    states = sorted(i["state"] for i in result.structured_content["instances"])
    assert states == ["error", "ok"]


async def test_a_client_reads_no_more_than_its_kind_allows(setup: Setup) -> None:
    # #70: a kind can lower the cap on what one answer may hold.
    kinds = dict(FAKE_SERVICE_KINDS)
    kinds["fakearr"] = dataclasses.replace(kinds["fakearr"], max_response_bytes=10)
    setup.service = McpService(
        runtime=setup.service.runtime,
        kinds=kinds,
        db=setup.db,
        health=setup.health,
        transport=httpx.MockTransport(setup.net.handler),
    )
    async with client(setup) as c:
        result = await c.call_tool("fakearr_status", {"instance": "main"})
    assert result.is_error
    assert "response too large" in result.content[0].text  # type: ignore[union-attr]


# --- GHSA-g586-q6f4-wwfc: credential values MCParr holds never go back to a client ----------------


def assert_no_key(result: types.CallToolResult, key: str = FAKE_KEY) -> None:
    assert key not in json.dumps(result.structured_content or {}, ensure_ascii=False)
    for block in result.content:
        assert key not in block.text  # type: ignore[union-attr]


async def test_a_held_key_that_an_app_writes_back_is_not_returned(setup: Setup) -> None:
    # The fake status tool fences the app's name without the redactor: only the final pass
    # over the whole answer stands between the key and the client.
    setup.net.body = {"version": "4.0.20.3014", "appName": f'Login failed for user "{FAKE_KEY}"'}
    async with client(setup) as c:
        result = await c.call_tool("fakearr_status", {"instance": "main"})
    assert not result.is_error
    assert_no_key(result)
    assert result.structured_content is not None
    name = result.structured_content["name"]
    assert name == f'<<untrusted:fakearr.app_name>>Login failed for user "{REDACTED}"<</>>'
    assert name in result.content[0].text  # type: ignore[union-attr]


async def test_a_held_key_split_by_a_hidden_character_in_a_raw_field_is_not_returned(
    setup: Setup,
) -> None:
    # #167: the fake tool returns the version as the app sent it, past the redactor; a zero-width
    # character inside the key hid it from the check before the final pass.
    split = f"{FAKE_KEY[:6]}\u200b{FAKE_KEY[6:]}"
    setup.net.body = {"version": split, "appName": "Fakearr"}
    async with client(setup) as c:
        result = await c.call_tool("fakearr_status", {"instance": "main"})
    dumped = json.dumps(result.structured_content or {}, ensure_ascii=False)
    assert FAKE_KEY not in strip_invisible(dumped)
    assert FAKE_KEY[6:] not in dumped


async def test_a_held_key_across_the_cut_of_a_long_line_leaves_nothing(setup: Setup) -> None:
    async def long_line(context: Any, arguments: Any) -> Status:
        line = message("fakearr", "log.line", "z" * 495 + FAKE_KEY)
        return Status(instance="main", version=None, name=line or "")

    swap(setup, "fakearr_status", run=long_line)
    async with client(setup) as c:
        result = await c.call_tool("fakearr_status", {"instance": "main"})
    assert not result.is_error
    assert FAKE_KEY[:5] not in json.dumps(result.structured_content)
    assert FAKE_KEY[:5] not in result.content[0].text  # type: ignore[union-attr]


async def test_a_changed_credential_s_old_value_is_not_returned(setup: Setup) -> None:
    # #148: after a credential changes, an app's log can still hold the old value.
    old = "fake-old-key-0009"

    async def leaky(context: Any, arguments: Any) -> Status:
        return Status(instance="main", version=None, name=f"login failed with {old}")

    swap(setup, "fakearr_status", run=leaky)
    runtime = setup.service.runtime
    setup.service.use(dataclasses.replace(runtime, changed={"main": {old: 4e9}}))
    async with client(setup) as c:
        result = await c.call_tool("fakearr_status", {"instance": "main"})
    assert not result.is_error
    assert old not in json.dumps(result.structured_content)
    assert old not in result.content[0].text  # type: ignore[union-attr]


async def test_a_held_key_in_a_tool_error_is_not_returned(setup: Setup) -> None:
    async def fails(context: Any, arguments: Any) -> Status:
        raise ToolError(f"the app answered: wrong key {FAKE_KEY}")

    swap(setup, "fakearr_status", run=fails)
    async with client(setup) as c:
        result = await c.call_tool("fakearr_status", {"instance": "main"})
    assert result.is_error
    assert_no_key(result)
    assert REDACTED in result.content[0].text  # type: ignore[union-attr]


class Versioned(ToolOutput):
    instance: str
    zeta_version: str
    rows: list[dict[str, int]]

    def text(self) -> str:
        return self.zeta_version


def hold(setup: Setup, *values: str) -> None:
    """Make the service hold ``values`` as well, as a stored user name is held."""
    held = [*setup.service.runtime.held_values(), *values]
    setup.service._held_from = setup.service.runtime
    setup.service._held_secrets = HeldSecrets(held)


async def test_a_short_held_value_in_a_field_name_does_not_refuse_the_result(setup: Setup) -> None:
    # A held user name that is a word of the result's own field name (#143): the field name is
    # MCParr's text and stays; the value and an app's key that hold the word are still scrubbed.
    async def versioned(context: Any, arguments: Any) -> Versioned:
        return Versioned(instance="main", zeta_version="zeta 1.0", rows=[{"zeta_count": 2}])

    swap(setup, "fakearr_status", run=versioned, output_model=Versioned)
    hold(setup, "zeta")
    async with client(setup) as c:
        result = await c.call_tool("fakearr_status", {"instance": "main"})
    assert not result.is_error
    assert result.structured_content == {
        "instance": "main",
        "zeta_version": f"{REDACTED} 1.0",
        "rows": [{f"{REDACTED}_count": 2}],
    }


async def test_stack_health_returns_with_a_held_word_of_its_field_names(setup: Setup) -> None:
    # The tool #143 found refused: a held word of its own keys leaves them, and the result, whole.
    hold(setup, "version")
    async with client(setup) as c:
        result = await c.call_tool("stack_health", {})
    assert not result.is_error
    assert isinstance(result.structured_content, dict)
    # ``left_out`` is in a result only where rows were left out (#540); ``notes`` holds the sentence
    # that says how MCParr was reached (#576). ``changes_withheld`` is there only where changes are
    # on and none is offered (#680). ``searches_withheld`` is never in an answer.
    optional = {"left_out", "changes_withheld", "searches_withheld"}
    assert set(result.structured_content) == set(StackHealth.model_fields) - optional


class Inner(BaseModel):
    zeta_version: str


class Placed(ToolOutput):
    instance: str
    zeta_version: str
    inner: Inner
    rows: list[Inner]
    maybe: Inner | None
    labels: dict[str, str]
    properties: dict[str, int]

    def text(self) -> str:
        return self.instance


def test_a_key_is_kept_only_where_its_model_puts_it() -> None:
    # A field name is MCParr's text only at its own place: in its model, the models inside it,
    # their lists and options (#143). A map's key equal to a field name came from an app and is
    # cleaned (#149), and so is a key that only starts with, holds or differs in case from one.
    held = HeldSecrets(["zeta"])
    value = {
        "instance": "main",
        "zeta_version": "zeta 1",
        "inner": {"zeta_version": "zeta"},
        "rows": [{"zeta_version": "2"}],
        "maybe": {"zeta_version": "3"},
        "labels": {"zeta_version": "zeta", "instance": "x"},
        "properties": {"zeta_version": 1},
        "zeta_version_zeta": 4,
        "ZETA_VERSION": 5,
        "x zeta_version": 6,
    }
    assert clean_result(Placed, value, held) == {
        "instance": "main",
        "zeta_version": f"{REDACTED} 1",
        "inner": {"zeta_version": REDACTED},
        "rows": [{"zeta_version": "2"}],
        "maybe": {"zeta_version": "3"},
        "labels": {f"{REDACTED}_version": REDACTED, "instance": "x"},
        "properties": {f"{REDACTED}_version": 1},
        f"{REDACTED}_version_{REDACTED}": 4,
        f"{REDACTED}_VERSION": 5,
        f"x {REDACTED}_version": 6,
    }
    # A field named "properties" is a field like any other: its own map's keys are cleaned.
    assert clean_result(Placed, {"properties": {"properties": 1}}, HeldSecrets(["properties"])) == {
        "properties": {REDACTED: 1}
    }


class Shade(StrEnum):
    ZETA = "zeta"
    BETA = "beta"


class Tone(StrEnum):
    ZETA_TONE = "zeta-tone"


class Labelled(ToolOutput):
    instance: str
    level: Literal["zeta", "beta"]
    levels: list[Literal["zeta", "beta"]]
    maybe: Literal["zeta"] | None
    either: Literal["zeta", "beta"] | None
    shade: Shade | None
    by_name: dict[str, Literal["zeta", "beta"]]
    note: str
    counts: dict[str, int] = Field(default_factory=dict)
    by_level: dict[Literal["zeta", "beta"], int] = Field(default_factory=dict)
    by_shade: dict[Shade, int] = Field(default_factory=dict)
    maybe_shades: dict[Shade, int] | None = None

    def text(self) -> str:
        return self.note


async def test_a_held_word_that_is_a_fixed_value_is_kept_only_there(setup: Setup) -> None:
    # #145: a short held value equal to a fixed value of the result stays where the schema allows
    # only fixed values, so the result is returned; free text that holds it is still cleaned.
    async def labelled(context: Any, arguments: Any) -> Labelled:
        return Labelled(
            instance="main",
            level="zeta",
            levels=["beta", "zeta"],
            maybe="zeta",
            note="zeta",
            either="zeta",
            shade=Shade.ZETA,
            by_name={"zeta": "zeta", "x": "beta"},
            counts={"zeta": 1, "ZETA": 2, "other": 3},
            by_level={"zeta": 1, "beta": 2},
            by_shade={Shade.ZETA: 3},
            maybe_shades={Shade.ZETA: 4, Shade.BETA: 5},
        )

    swap(setup, "fakearr_status", run=labelled, output_model=Labelled)
    hold(setup, "zeta")
    async with client(setup) as c:
        result = await c.call_tool("fakearr_status", {"instance": "main"})
    assert not result.is_error
    assert result.structured_content == {
        "instance": "main",
        "level": "zeta",
        "levels": ["beta", "zeta"],
        "maybe": "zeta",
        "either": "zeta",
        "shade": "zeta",
        # A dict's values are kept where fixed; its keys, an app's, are still cleaned.
        "by_name": {REDACTED: "zeta", "x": "beta"},
        "note": REDACTED,
        # Two keys that clean to the same marker become one; nothing is put back into them.
        "counts": {REDACTED: 2, "other": 3},
        # #154: a map whose keys can only be fixed values keeps them.
        "by_level": {"zeta": 1, "beta": 2},
        "by_shade": {"zeta": 3},
        "maybe_shades": {"zeta": 4, "beta": 5},
    }


class Pinned(ToolOutput):
    instance: str
    name: str = Field(pattern=r"^fake-api-key-\d{4}$")

    def text(self) -> str:
        return self.name


async def test_a_result_that_is_invalid_once_cleaned_is_refused(setup: Setup) -> None:
    async def pinned(context: Any, arguments: Any) -> Pinned:
        return Pinned(instance="main", name="fake-api-key-0000")

    swap(setup, "fakearr_status", run=pinned, output_model=Pinned)
    async with client(setup) as c:
        result = await c.call_tool("fakearr_status", {"instance": "main"})
    assert result.is_error
    assert_no_key(result)
    assert "could not be returned" in result.content[0].text  # type: ignore[union-attr]
    [entry] = setup.db.recent_activity()
    assert entry.outcome == "error"


async def test_a_held_key_sent_by_a_client_is_not_recorded_or_echoed(setup: Setup) -> None:
    async with client(setup) as c:
        unknown = await c.call_tool(f"tool-{FAKE_KEY}", {"instance": FAKE_KEY})
        invalid = await c.call_tool("fakearr_status", {"instance": "main", FAKE_KEY: FAKE_KEY})
    for result in (unknown, invalid):
        assert result.is_error
        assert_no_key(result)
    entries = setup.db.recent_activity()
    assert len(entries) == 2
    for entry in entries:
        assert FAKE_KEY not in f"{entry.tool} {entry.instance} {entry.arguments}"


async def test_a_reload_holds_the_new_values(setup: Setup) -> None:
    other = "fake-other-key-1111"
    runtime = load_runtime(
        setup.data_dir,
        kinds={k: v.schema for k, v in FAKE_SERVICE_KINDS.items()},
        tools=tool_names(FAKE_SERVICE_KINDS),
        env={"ARR_KEY": other},
    )
    setup.net.body = {"version": "4.0.20.3014", "appName": f"{other} {FAKE_KEY}"}
    async with client(setup) as c:
        before = await c.call_tool("fakearr_status", {"instance": "main"})
    assert before.structured_content is not None
    assert before.structured_content["name"].endswith(f">>{other} {REDACTED}<</>>")
    setup.service.use(runtime)
    async with client(setup) as c:
        result = await c.call_tool("fakearr_status", {"instance": "main"})
    assert result.structured_content is not None
    # The new key is held; the old one is no longer MCParr's to hide.
    assert result.structured_content["name"].endswith(f">>{REDACTED} {FAKE_KEY}<</>>")


async def test_a_held_key_in_the_clients_name_is_not_recorded(setup: Setup) -> None:
    named = Client(
        setup.service.server,
        mode="legacy",
        client_info=types.Implementation(name=f"client {FAKE_KEY}", version="1"),
    )
    async with named as c:
        await c.call_tool("fakearr_status", {"instance": "main"})
    [entry] = setup.db.recent_activity()
    assert FAKE_KEY not in entry.client
    assert REDACTED in entry.client


class Left(BaseModel):
    zeta_side: Literal["zeta"]


class Right(BaseModel):
    zeta_side: str


class Mixed(BaseModel):
    one: Literal["zeta"]
    keyed: dict[Literal["zeta"], int] | dict[str, int]
    loose: dict[Literal["zeta"] | str, int]
    either_key: dict[Shade | Tone, int]
    free: dict[str, Any]
    tags: list[Literal["zeta"]] | list[str]
    open: Literal["zeta"] | str
    pick: Left | Right


def test_fixed_values_are_read_from_a_const_and_never_guessed() -> None:
    # A one-value Literal is a "const" and is kept. Never guessed: a value with no schema of its
    # own (any JSON), a list or an object whose schema allows two kinds (one fixed, one free),
    # keys included, and a union that also allows any string are cleaned.
    held = HeldSecrets(["zeta"])
    original = {
        "one": "zeta",
        "free": {"a": "zeta"},
        "tags": ["zeta"],
        "open": "zeta",
        "pick": {"zeta_side": "zeta"},
        "keyed": {"zeta": 1},
        "loose": {"zeta": 2},
        "either_key": {"zeta": 3},
    }
    assert clean_result(Mixed, original, held) == {
        # Two kinds of map, or keys that may be any string: the keys are cleaned.
        "keyed": {REDACTED: 1},
        "loose": {REDACTED: 2},
        # Keys of two enums: the schema names none of them, so they are cleaned too.
        "either_key": {REDACTED: 3},
        "one": "zeta",
        "free": {"a": REDACTED},
        "tags": [REDACTED],
        "open": REDACTED,
        "pick": {f"{REDACTED}_side": REDACTED},
    }


def test_every_character_a_fence_removes_shows_in_a_dump() -> None:
    # The whole-result pass looks past hidden characters only when the dump shows one (#167).
    removed = (chr(c) for c in range(0x110000) if strip_invisible(chr(c)) == "")
    assert all(may_hide(json.dumps(f"a{c}b")) for c in removed)
    assert not may_hide(json.dumps({"name": "Sonarr", "path": "/tv/Show (2020)/S01E01.mkv"}))


# A key with characters 0.4.1 held fewer forms of, and a name that writes it in one of the forms
# added since (lower-case percent hex), glued to an address that 0.4.1's redactor masked whole.
AWKWARD_KEY = "Fake&Key<1>"
GLUED = "userFake%26Key%3c1%3e@example.com"


def awkward(setup: Setup) -> None:
    setup.service.use(
        load_runtime(
            setup.data_dir,
            kinds={k: v.schema for k, v in FAKE_SERVICE_KINDS.items()},
            tools=tool_names(FAKE_SERVICE_KINDS),
            env={"ARR_KEY": AWKWARD_KEY},
        )
    )


async def test_activity_names_show_no_more_than_with_0_4_1_forms(setup: Setup) -> None:
    awkward(setup)
    named = Client(
        setup.service.server,
        mode="legacy",
        client_info=types.Implementation(name=GLUED, version="1"),
    )
    async with named as c:
        refused = await c.call_tool(GLUED, {"instance": GLUED})
    [entry] = setup.db.recent_activity()
    # Main hid each name whole, for the form 0.4.1 held and this one: so does this.
    assert (entry.client, entry.tool, entry.instance) == (REDACTED, REDACTED, REDACTED)
    assert "example.com" not in refused.content[0].text  # type: ignore[union-attr]


async def test_a_validation_error_shows_no_more_than_with_0_4_1_forms(setup: Setup) -> None:
    # The argument's name is the key in a form added since 0.4.1: its mark would leave the "::"
    # after it, which 0.4.1's redactor masked with the form as an address.
    awkward(setup)
    async with client(setup) as c:
        invalid = await c.call_tool("fakearr_status", {"instance": "main", "Fake&Key%3C1%3E:": 1})
    [entry] = setup.db.recent_activity()
    assert entry.outcome == "invalid"
    # The key is masked in the message, and the "::" there is the key's colon and the separator.
    assert invalid.content[0].text == (  # type: ignore[union-attr]
        "fakearr_status: invalid arguments: [REDACTED]:: Extra inputs are not permitted"
    )
    assert "%3C1" not in entry.arguments


async def test_the_place_of_an_invalid_argument_is_masked_whole(setup: Setup) -> None:
    """The place is MCParr's text, so a held key written as HTML references in the argument's
    name is hidden, where main showed it as written."""
    awkward(setup)
    async with client(setup) as c:
        invalid = await c.call_tool(
            "fakearr_status", {"instance": "main", "Fake&amp;Key&lt;1&gt;": 1}
        )
    text = invalid.content[0].text  # type: ignore[union-attr]
    assert "Key" not in text
    assert text.startswith("fakearr_status: invalid arguments: [REDACTED]")


async def test_an_unknown_tool_name_is_masked_apart_for_the_error_and_for_the_record(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The assistant's error and Activity's entry each mask the name as it came (#333): a
    change to the record's masking (every kind, always) does not reach the error."""
    awkward(setup)
    name = f"tool-{AWKWARD_KEY}-x"
    monkeypatch.setattr(service_module, "_for_record", lambda text, **_: "<record>")
    async with client(setup) as c:
        refused = await c.call_tool(name, {})
    [entry] = setup.db.recent_activity()
    assert entry.outcome == "refused"
    assert entry.tool == "<record>"
    text = refused.content[0].text  # type: ignore[union-attr]
    assert text == "no tool named 'tool-[REDACTED]-x' is offered"


# --- the errors of a real call are the masker's (#333) ---

SHAPE = "Bearer abcdef123!2001:db8::1"  # main shows ``[REDACTED]![REDACTED-IP]``, the masker less


def spy_errors(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str | None]]:
    """Each error result a call makes: its message and the kind it was given."""
    seen: list[tuple[str, str | None]] = []
    real = service_module._error_result

    def spy(message: str, held: Any = None, kind: str | None = None, **kwargs: Any) -> Any:
        seen.append((message, kind))
        return real(message, held, kind, **kwargs)

    monkeypatch.setattr(service_module, "_error_result", spy)
    return seen


async def test_the_errors_of_a_real_call_are_the_masker_s(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    held = setup.service._held
    seen = spy_errors(monkeypatch)

    async def breaks(context: Any, arguments: Any) -> Status:
        raise ToolError(f"instance {SHAPE!r} broke")

    swap(setup, "fakearr_queue", run=breaks)
    async with client(setup) as c:
        invalid = await c.call_tool("fakearr_status", {"instance": "main", SHAPE: 1})
        failed = await c.call_tool("fakearr_queue", {"instance": "main", "id": 1})
    place = main_service.label(SHAPE)
    invalid_main = main_service.error_text(
        held, f"fakearr_status: invalid arguments: {place}: Extra inputs are not permitted"
    )
    failed_main = main_service.error_text(held, f"fakearr_queue: instance {SHAPE!r} broke")
    texts = [invalid.content[0].text, failed.content[0].text]  # type: ignore[union-attr]
    # The masker's text hides the glued address with the value, which main's does not.
    assert texts[1] != failed_main, texts
    assert texts[0] != invalid_main, texts
    assert [kind for _, kind in seen] == ["fakearr"] * 2


async def test_an_error_hidden_whole_in_a_real_call_keeps_the_name_of_its_tool(
    setup: Setup,
) -> None:
    awkward(setup)

    async def breaks(context: Any, arguments: Any) -> Status:
        raise ToolError(GLUED)  # main hid this whole, with the key held

    swap(setup, "fakearr_queue", run=breaks)
    async with client(setup) as c:
        failed = await c.call_tool("fakearr_queue", {"instance": "main", "id": 1})
    assert failed.content[0].text == "fakearr_queue: [REDACTED]"  # type: ignore[union-attr]


async def test_every_error_names_its_tool_and_the_cause_mcparr_wrote(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Where an error is hidden whole, the result keeps the tool's name, and the cause only where
    MCParr wrote it: so each caller of ``_error_result`` passes both, and a cause that holds text
    of a client or an app (an invalid argument, a tool's own error) passes none."""
    calls: list[dict[str, Any]] = []
    real = service_module._error_result

    def spy(message: str, held: Any = None, kind: str | None = None, **kwargs: Any) -> Any:
        calls.append(kwargs)
        return real(message, held, kind, **kwargs)

    monkeypatch.setattr(service_module, "_error_result", spy)
    monkeypatch.setattr(service_module, "CALL_DEADLINE_SECONDS", 0.01)

    async def slow(context: Any, arguments: Any) -> Any:
        await anyio.sleep(60)

    async def broken(context: Any, arguments: Any) -> Any:
        raise ToolError("an app said so")

    async def crash(context: Any, arguments: Any) -> Any:
        raise ValueError("no text of this reaches anyone")

    async def refused(context: Any, arguments: Any) -> Any:
        raise RequestNotAllowed("not on the list")

    async def huge(context: Any, arguments: Any) -> Status:
        return Status(instance="main", version=None, name="x" * 300_000)

    async def pinned(context: Any, arguments: Any) -> Pinned:
        return Pinned(instance="main", name="fake-api-key-0000")

    tool = "fakearr_status"
    expected = [
        (slow, {"tool": tool, "cause": "timed out"}),
        (broken, {"tool": tool, "cause": None}),
        (crash, {"tool": tool, "cause": "internal error; see MCParr's log"}),
        (refused, {"tool": tool, "cause": "a request was refused by MCParr's request list"}),
        (huge, {"tool": tool, "cause": "the result is too large and has no list to cut"}),
        (pinned, {"tool": tool, "cause": "the result could not be returned"}),
    ]
    async with client(setup) as c:
        for run, kwargs in expected:
            calls.clear()
            output = Pinned if run is pinned else Status
            swap(setup, tool, run=run, output_model=output)
            await c.call_tool(tool, {"instance": "main"})
            assert calls == [kwargs], run.__name__
        calls.clear()
        await c.call_tool(tool, {"instance": "main", "extra": 1})
        assert calls == [{"tool": tool}]


async def test_the_kind_reaches_the_errors_of_a_result_too_large_and_one_not_returned(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = spy_errors(monkeypatch)

    async def huge(context: Any, arguments: Any) -> Status:
        return Status(instance="main", version=None, name="x" * 300_000)

    async def pinned(context: Any, arguments: Any) -> Pinned:
        return Pinned(instance="main", name="fake-api-key-0000")

    async with client(setup) as c:
        swap(setup, "fakearr_status", run=huge)
        await c.call_tool("fakearr_status", {"instance": "main"})
        swap(setup, "fakearr_status", run=pinned, output_model=Pinned)
        await c.call_tool("fakearr_status", {"instance": "main"})
    assert [(kind, "too large" in m or "could not be returned" in m) for m, kind in seen] == [
        ("fakearr", True),
        ("fakearr", True),
    ]


# --- the assistant's text and the record's, in a real call ---


async def test_a_real_call_masks_for_the_assistant_and_for_the_record_apart(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Patch both: each field of Activity's row comes from the record's masker, and each error
    from the assistant's, so a setting can reach one and not the other (#333, step 4)."""
    monkeypatch.setattr(service_module, "_for_assistant", lambda text, **_: f"A({text})")
    monkeypatch.setattr(
        service_module,
        "_for_record",
        lambda text, clean=False, **_: f"R({clean_text(text) if clean else text})",
    )
    async with client(setup) as c:
        unknown = await c.call_tool("zz", {"instance": "main"})
        ghost = await c.call_tool("fakearr_status", {"instance": "ghost"})
    refused, failed = reversed(setup.db.recent_activity())
    text = unknown.content[0].text  # type: ignore[union-attr]
    assert text == "A(no tool named 'A(zz)' is offered)"
    assert ghost.content[0].text == (  # type: ignore[union-attr]
        "fakearr_statusA(: no enabled fakearr instance named 'ghost')"
    )
    assert (refused.tool, refused.instance, refused.client) == (
        "R(zz)",
        "R(main)",
        "R(test client)",
    )
    assert refused.arguments == 'R({"instance": "main"})'
    # A tool's own name is MCParr's constant, and neither masker sees it (#409).
    assert (failed.tool, failed.instance) == ("fakearr_status", "R(ghost)")
    assert failed.arguments == 'R({"instance": "ghost"})'


async def test_a_health_message_names_the_friendly_name_first_with_the_name_beside_it(
    tmp_path: Path,
) -> None:
    """#468: the warning about an unconfirmed credential says which instance in the words its
    operator uses, and keeps the name an assistant passes to a tool."""
    named = {**ARR, "friendly_name": "Kids' shows"}
    setup = make_setup(tmp_path, {"instances": [named]}, bind=False)
    async with client(setup) as c:
        result = await c.call_tool("stack_health", {})
    assert result.structured_content is not None
    [message] = result.structured_content["messages"]
    assert message["message"].startswith("instance Kids' shows (main): its credential is not")

"""An action that is registered but not switched on is neither listed nor run, over any transport,
and a stdio process has none at all."""

from __future__ import annotations

import ast
import contextlib
import json
import re
import socket
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
from fake_kinds import FAKE_SERVICE_KINDS
from mcp import Client
from test_http import INITIALIZE, MCP_HEADERS, Harness
from test_service import ARR, Setup, make_setup

import mcparr
from mcparr import cli, reasons
from mcparr.http import HttpApp
from mcparr.service import McpService
from writes.action_fixtures import action, register

pytestmark = pytest.mark.anyio

CONFIG: dict[str, Any] = {"instances": [ARR]}


def service_of(setup: Setup, *, writes_enabled: bool) -> McpService:
    return McpService(
        runtime=setup.service.runtime,
        kinds=FAKE_SERVICE_KINDS,
        db=setup.db,
        health=setup.health,
        transport=httpx.MockTransport(setup.net.handler),
        writes_enabled=writes_enabled,
    )


async def listed(service: McpService, mode: str) -> str:
    async with Client(service.server, mode=mode) as c:
        return (await c.list_tools()).model_dump_json(by_alias=True)


# What MCParr ships. Another action adds its import here and its name to the list below.
SHIPPED_IMPORTS = [
    "from __future__ import annotations",
    "from typing import Final",
    "from mcparr.writes.actions.docker import RESTART_CONTAINER",
    "from mcparr.writes.actions.lidarr import "
    "CHANGE_ARTIST_TAGS, "
    "CREATE_LIDARR_TAG, "
    "SEARCH_ALBUM, "
    "SET_ALBUMS_MONITORED, "
    "SET_ARTIST_PROFILE",
    "from mcparr.writes.actions.qbittorrent import CHANGE_TAGS, SET_CATEGORY",
    "from mcparr.writes.actions.radarr import "
    "CHANGE_MOVIE_TAGS, "
    "CREATE_RADARR_TAG, "
    "SEARCH_MOVIE, "
    "SET_MOVIE_MONITORED, "
    "SET_MOVIE_PROFILE",
    "from mcparr.writes.actions.seerr import DECLINE_REQUEST",
    "from mcparr.writes.actions.seerr_approve import APPROVE_REQUEST",
    "from mcparr.writes.actions.sonarr import "
    "CHANGE_SERIES_TAGS, "
    "CREATE_SONARR_TAG, "
    "SEARCH_EPISODE, "
    "SET_EPISODES_MONITORED, "
    "SET_MONITORED, "
    "SET_SERIES_PROFILE",
    "from mcparr.writes.spec import ActionSpec",
]
SHIPPED_ACTIONS = [
    "SET_MONITORED",
    "SET_CATEGORY",
    "CHANGE_TAGS",
    "RESTART_CONTAINER",
    "DECLINE_REQUEST",
    "SET_EPISODES_MONITORED",
    "SET_SERIES_PROFILE",
    "CHANGE_SERIES_TAGS",
    "CREATE_SONARR_TAG",
    "SET_MOVIE_MONITORED",
    "SET_MOVIE_PROFILE",
    "CHANGE_MOVIE_TAGS",
    "CREATE_RADARR_TAG",
    "SET_ALBUMS_MONITORED",
    "SET_ARTIST_PROFILE",
    "CHANGE_ARTIST_TAGS",
    "CREATE_LIDARR_TAG",
    "SEARCH_EPISODE",
    "SEARCH_MOVIE",
    "SEARCH_ALBUM",
    "APPROVE_REQUEST",
]


def package() -> dict[str, str]:
    source = Path(mcparr.__file__).parent
    return {p.relative_to(source).as_posix(): p.read_text("utf-8") for p in source.rglob("*.py")}


def reaches_of_the_shipped_list(name: str, text: str) -> list[str]:
    """What in one module can reach the shipped list, apart from what the service does with it:
    import the module by its name and read ``shipped.ACTIONS``."""
    tree = ast.parse(text)
    read = {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and node.attr == "ACTIONS"
        and isinstance(node.ctx, ast.Load)
    }
    found = []
    for node in ast.walk(tree):
        match node:
            case ast.ImportFrom() | ast.Import():
                said = ast.unparse(node)
                service = name == "service.py" and said == "from mcparr.writes import shipped"
                if "shipped" in re.findall(r"\w+", said) and not service:
                    found.append(said)
            case ast.Name(id="shipped") if not (name == "service.py" and id(node) in read):
                found.append("the name shipped")
            case ast.Attribute(attr="shipped"):
                found.append(ast.unparse(node))
            # importlib, __import__, sys.modules or getattr, by the module's name.
            case ast.Constant(value=str(value)) if re.fullmatch(
                r"(mcparr)?(\.?writes)?\.?shipped", value
            ):
                found.append(value)
    return found


def test_only_the_service_reads_the_shipped_list() -> None:
    """The list the tests replace has one reader, and nothing in the package writes it."""
    texts = package()
    assert "shipped.ACTIONS" in texts["service.py"]
    assert {
        name: found
        for name, text in texts.items()
        if name != "writes/shipped.py" and (found := reaches_of_the_shipped_list(name, text))
    } == {}


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("cli.py", "from mcparr.writes import shipped"),
        ("cli.py", "from mcparr.writes.shipped import ACTIONS"),
        ("cli.py", "import mcparr.writes.shipped"),
        ("cli.py", "from mcparr import writes\nwrites.shipped.ACTIONS = ()"),
        ("cli.py", "import importlib\nimportlib.import_module('mcparr.writes.shipped')"),
        ("cli.py", "importlib.import_module('.shipped', 'mcparr.writes')"),
        ("cli.py", "getattr(writes, 'shipped')"),
        ("service.py", "from mcparr.writes import shipped as other"),
        ("service.py", "shipped.ACTIONS = ()"),
        ("service.py", "shipped.ACTIONS: tuple = ()"),
        ("service.py", "shipped.ACTIONS += (spec,)"),
        ("service.py", "setattr(shipped, 'ACTIONS', ())"),
        ("service.py", "other = shipped"),
    ],
)
def test_the_reader_check_sees(name: str, text: str) -> None:
    assert reaches_of_the_shipped_list(name, text)


def check_shipped(text: str) -> None:
    """The module of the shipped list is its imports and one literal tuple of names."""
    body = ast.parse(text).body
    assert isinstance(body[0], ast.Expr)
    assert isinstance(body[0].value, ast.Constant)
    *imports, assigned = body[1:]
    assert [ast.unparse(node) for node in imports] == SHIPPED_IMPORTS
    assert isinstance(assigned, ast.AnnAssign)
    assert ast.unparse(assigned.target) == "ACTIONS"
    assert isinstance(assigned.value, ast.Tuple)
    assert all(isinstance(item, ast.Name) for item in assigned.value.elts)
    assert [ast.unparse(item) for item in assigned.value.elts] == SHIPPED_ACTIONS


def test_the_shipped_list_is_a_literal() -> None:
    check_shipped(package()["writes/shipped.py"])


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("= (SHIPPED,)", "= tuple(load(os.environ.get('ACTIONS')))"),
        ("= (SHIPPED,)", "= (SHIPPED,) if os.environ.get('X') else ()"),
        ("= (SHIPPED,)", "= (SHIPPED, *found())"),
        ("= (SHIPPED,)", "= (build(),)"),
        ("= (SHIPPED,)", "= (unlisted,)"),
        ("= (SHIPPED,)", "= (SHIPPED, unlisted)"),
        ("= (SHIPPED,)", "= ()"),
        ("= (SHIPPED,)", "= (SHIPPED,)\nACTIONS += found()"),
        ("= (SHIPPED,)", "= (SHIPPED,)\nACTIONS = found()"),
        ("from typing import Final", "from typing import Final\nimport os"),
    ],
)
def test_the_shipped_check_sees(old: str, new: str) -> None:
    text = package()["writes/shipped.py"]
    # The list as the file writes it, on one line or on several.
    found = re.search(r"^ACTIONS: .*?= (\(.*?\))$", text, re.MULTILINE | re.DOTALL)
    assert found is not None
    literal = f"= {found.group(1)}"
    old, new = (part.replace("= (SHIPPED,)", literal) for part in (old, new))
    new = new.replace("SHIPPED", ", ".join(SHIPPED_ACTIONS))
    assert text.count(old) == 1
    with pytest.raises(AssertionError):
        check_shipped(text.replace(old, new, 1))


def test_writes_are_off_unless_asked_for(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    register(monkeypatch, action())
    setup = make_setup(tmp_path, CONFIG)
    assert setup.service.writes_enabled is False
    assert setup.service.actions.names == frozenset()
    assert service_of(setup, writes_enabled=True).actions.names == {"fakearr_set_flag"}


@pytest.mark.parametrize("mode", ["legacy", "auto"])
async def test_the_tool_list_is_the_same_with_an_action_registered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    register(monkeypatch)
    setup = make_setup(tmp_path, CONFIG)
    before = await listed(setup.service, mode)
    assert await listed(service_of(setup, writes_enabled=True), mode) == before
    monkeypatch.undo()
    # What ships, switched on nowhere, and then an action of the tests.
    assert await listed(service_of(setup, writes_enabled=True), mode) == before
    register(monkeypatch, action())
    for writes_enabled in (False, True):
        assert await listed(service_of(setup, writes_enabled=writes_enabled), mode) == before
    assert "fakearr_set_flag" not in before


async def http_list(tmp_path: Path) -> bytes:
    harness = Harness(tmp_path, {"http_transport": {"enabled": True}})
    service = McpService(
        runtime=harness.runtime,
        kinds=FAKE_SERVICE_KINDS,
        db=harness.service._db,
        health=harness.service._health,
        writes_enabled=True,
    )
    app = HttpApp(service.server, lambda: harness.runtime)
    headers = {**MCP_HEADERS, **harness.auth()}
    async with app.lifespan():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost:9797") as c:
            started = await c.post("/mcp", json=INITIALIZE, headers=headers)
            headers["mcp-session-id"] = started.headers["mcp-session-id"]
            await c.post(
                "/mcp",
                json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                headers=headers,
            )
            answer = await c.post(
                "/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers=headers
            )
    assert answer.status_code == 200
    assert b'"stack_health"' in answer.content
    return answer.content


async def test_the_tool_list_over_http_is_the_same_byte_for_byte(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    (tmp_path / "c").mkdir()
    register(monkeypatch)
    before = await http_list(tmp_path / "a")
    monkeypatch.undo()
    assert await http_list(tmp_path / "b") == before
    register(monkeypatch, action())
    assert await http_list(tmp_path / "c") == before


@pytest.mark.parametrize("writes_enabled", [False, True])
@pytest.mark.parametrize("mode", ["legacy", "auto"])
async def test_a_call_of_an_action_answers_as_an_unknown_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, writes_enabled: bool
) -> None:
    register(monkeypatch, action())
    setup = make_setup(tmp_path, CONFIG)
    service = service_of(setup, writes_enabled=writes_enabled)
    names = ("fakearr_set_flag", "fakearr_no_such")
    answers = []
    async with Client(service.server, mode=mode) as c:
        for name in names:
            result = await c.call_tool(name, {"instance": "main", "confirm_token": "abc"})
            answers.append(result.model_dump_json(by_alias=True).replace(name, "NAME"))
    assert answers[0] == answers[1]
    assert json.loads(answers[0])["isError"] is True
    second, first = setup.db.recent_activity()
    assert (first.tool, second.tool) == names
    assert (first.outcome, first.reason) == ("refused", reasons.NOT_FOUND)
    assert (second.outcome, second.reason) == ("refused", reasons.NOT_FOUND)
    assert setup.net.requests == []


@contextlib.asynccontextmanager
async def closed_stdio() -> AsyncIterator[tuple[Any, Any]]:
    send_in, read = anyio.create_memory_object_stream[Any](0)
    write_out, receive_out = anyio.create_memory_object_stream[Any](10)
    async with send_in, read, write_out, receive_out:
        await send_in.aclose()
        yield read, write_out


def capture(monkeypatch: pytest.MonkeyPatch) -> list[McpService]:
    made: list[McpService] = []

    class Captured(McpService):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            made.append(self)

    monkeypatch.setattr(cli, "McpService", Captured)
    return made


async def test_a_stdio_process_has_no_action(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    register(monkeypatch, action())
    made = capture(monkeypatch)
    monkeypatch.setattr(cli, "stdio_server", closed_stdio)
    with anyio.fail_after(30):
        await cli.serve_stdio(tmp_path, kinds=FAKE_SERVICE_KINDS, env={})
    [service] = made
    assert service.writes_enabled is False
    assert service.actions.names == frozenset()


async def test_the_server_process_has_the_registry_of_actions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    register(monkeypatch, action())
    made = capture(monkeypatch)
    stop = anyio.Event()
    stop.set()
    with socket.create_server(("127.0.0.1", 0)) as free:
        port = free.getsockname()[1]
    (tmp_path / "config.yaml").write_text(f"server: {{port: {port}}}\n", encoding="utf-8")
    with anyio.fail_after(30):
        await cli.serve_http(tmp_path, kinds=FAKE_SERVICE_KINDS, env={}, stop=stop)
    [service] = made
    assert service.writes_enabled is True
    assert service.actions.names == {"fakearr_set_flag"}

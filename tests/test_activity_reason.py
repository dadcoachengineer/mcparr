"""Why a call failed (#421): one word of MCParr's own beside a failed call's outcome, chosen from
the error's type or the code set where it is raised, never from its message, through the real
server with the real Sonarr kind over a fake network."""

from __future__ import annotations

import ast
import sqlite3
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import anyio
import httpx
import mcp_types as types
import pytest
import yaml
from mcp import Client

from mcparr import reasons
from mcparr import service as service_module
from mcparr.cli import tool_names
from mcparr.db import ActivityEntry, Database
from mcparr.health import Health
from mcparr.kinds import KINDS as ALL_KINDS
from mcparr.kinds.sonarr import SONARR
from mcparr.outbound.client import (
    LoginConfiguration,
    LoginPaused,
    LoginWithheld,
    ResponseTooLarge,
    ServiceClient,
    ServiceError,
)
from mcparr.outbound.rules import RequestList, RequestRule
from mcparr.runtime import load_runtime
from mcparr.service import McpService
from mcparr.tools.memory import DatabaseMemory
from mcparr.tools.registry import (
    BadArguments,
    Internal,
    NotFound,
    TooLarge,
    ToolError,
    UnknownInstance,
)
from mcparr.tools.stack import NOT_THE_APPS, run_probe

pytestmark = pytest.mark.anyio

URL = "http://192.0.2.11:8989"
KEY = "fake-api-key-2222"
KINDS = {"sonarr": SONARR}
Handler = Callable[[httpx.Request], httpx.Response]


def serve(
    tmp_path: Path, handler: Handler, tools: dict[str, Any] | None = None, *, confirmed: bool = True
) -> McpService:
    config: dict[str, Any] = {
        "instances": [
            {
                "kind": "sonarr",
                "name": "tv",
                "url": URL,
                "credential": {"api_key": {"env": "SONARR_KEY"}},
            }
        ]
    }
    if tools is not None:
        config["tools"] = tools
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    db = Database(tmp_path / "mcparr.db")
    if confirmed:
        db.confirm_binding("env:SONARR_KEY", URL)
    runtime = load_runtime(
        tmp_path,
        kinds={k: v.schema for k, v in KINDS.items()},
        tools=tool_names(KINDS),
        env={"SONARR_KEY": KEY},
        create_credentials=True,
    )
    return McpService(
        runtime=runtime,
        kinds=KINDS,
        db=db,
        health=Health(),
        transport=httpx.MockTransport(handler),
    )


async def call(service: McpService, name: str, arguments: dict[str, Any]) -> types.CallToolResult:
    async with Client(
        service.server, mode="legacy", client_info=types.Implementation(name="test", version="1")
    ) as client:
        return await client.call_tool(name, arguments)


def answering(status: int, body: bytes = b"{}") -> Handler:
    return lambda request: httpx.Response(status, content=body)


def failing(error: Exception) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        raise error

    return handler


@pytest.mark.parametrize(
    ("handler", "reason"),
    [
        (failing(httpx.ConnectError("boom")), "unreachable"),
        (failing(httpx.ReadTimeout("boom")), "timed out"),
        (answering(401), "refused"),
        (answering(403), "refused"),
        (answering(404), "not found"),
        (answering(500), "app error"),
        (answering(302), "unexpected answer"),
        (answering(200, b"not json at all"), "unexpected answer"),
        (answering(200, b"x" * (SONARR.max_response_bytes + 1)), "too large"),
    ],
)
async def test_a_failed_read_records_the_word_of_its_cause(
    tmp_path: Path, handler: Handler, reason: str
) -> None:
    service = serve(tmp_path, handler)
    result = await call(service, "sonarr_status", {"instance": "tv"})
    assert result.is_error
    [entry] = service._db.recent_activity()
    assert (entry.outcome, entry.reason) == ("error", reason)


async def test_a_call_that_succeeds_has_no_reason(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = {"/api/v3/system/status": {"version": "4.0.20.3014"}, "/api/v3/health": []}
        return httpx.Response(200, json=body[request.url.path])

    service = serve(tmp_path, handler)
    result = await call(service, "sonarr_status", {"instance": "tv"})
    assert not result.is_error
    [entry] = service._db.recent_activity()
    assert (entry.outcome, entry.reason) == ("ok", None)


async def test_an_instance_that_is_not_there_is_an_unknown_instance(tmp_path: Path) -> None:
    service = serve(tmp_path, answering(200))
    result = await call(service, "sonarr_status", {"instance": "nope"})
    assert result.is_error
    [entry] = service._db.recent_activity()
    assert (entry.outcome, entry.reason) == ("error", "unknown instance")


async def test_arguments_that_fail_validation_are_bad_arguments(tmp_path: Path) -> None:
    service = serve(tmp_path, answering(200))
    result = await call(service, "sonarr_status", {"instance": 5})
    assert result.is_error
    [entry] = service._db.recent_activity()
    assert (entry.outcome, entry.reason) == ("invalid", "bad arguments")


async def test_a_tool_switched_off_and_a_tool_never_there_differ(tmp_path: Path) -> None:
    service = serve(tmp_path, answering(200), tools={"overrides": {"sonarr_status": "disabled"}})
    await call(service, "sonarr_status", {})
    await call(service, "no_such_tool", {})
    [never, off] = service._db.recent_activity()
    assert (off.outcome, off.reason) == ("refused", "switched off")
    assert (never.outcome, never.reason) == ("refused", "not found")


async def test_the_reason_is_a_word_of_the_list_whatever_the_app_said(tmp_path: Path) -> None:
    # The app's own text, with a credential and an address in it, reaches no record.
    body = f'{{"message": "timed out for {KEY} at 198.51.100.7"}}'.encode()
    service = serve(tmp_path, answering(500, body))
    await call(service, "sonarr_status", {"instance": "tv"})
    [entry] = service._db.recent_activity()
    assert entry.reason == "app error"
    with sqlite3.connect(service._db.path) as conn:
        stored = conn.execute("SELECT reason FROM activity").fetchall()
    assert stored == [("app error",)]


async def test_the_filter_finds_the_calls_of_one_reason(tmp_path: Path) -> None:
    service = serve(tmp_path, answering(404))
    await call(service, "sonarr_status", {"instance": "tv"})
    await call(service, "sonarr_status", {"instance": "nope"})
    db = service._db
    assert [r.entry.reason for r in db.activity_page(filters={"reason": "not found"})] == [
        "not found"
    ]
    assert db.activity_values()["reason"] == ["not found", "unknown instance"]


# --- the word comes from the type or a code, never from the message ------------------------------


def test_a_message_that_says_a_reason_does_not_make_it_one() -> None:
    assert reasons.of(ToolError("timed out")) == "internal"
    assert reasons.of(ToolError("no enabled sonarr instance named 'x'")) == "internal"
    assert reasons.of(ServiceError("sonarr", "tv", "unreachable")) == "internal"
    assert reasons.of(ValueError("not found")) == "internal"


def test_a_type_or_a_code_gives_the_word() -> None:
    assert reasons.of(UnknownInstance("x")) == "unknown instance"
    assert reasons.of(BadArguments("x")) == "bad arguments"
    assert reasons.of(NotFound("x")) == "not found"
    assert reasons.of(ResponseTooLarge("sonarr", "tv", "x")) == "too large"
    assert reasons.of(LoginWithheld("sonarr", "tv")) == "refused"
    assert reasons.of(ServiceError("sonarr", "tv", "x", code="timed out")) == "timed out"


def test_a_code_outside_the_list_is_internal() -> None:
    assert reasons.of(ServiceError("sonarr", "tv", "x", code="the app said so")) == "internal"


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        (401, "refused"),
        (403, "refused"),
        (404, "not found"),
        (400, "app error"),
        (503, "app error"),
    ],
)
def test_an_http_status_is_a_word_by_its_number(status: int, reason: str) -> None:
    assert reasons.for_status(status) == reason


# --- the database ---------------------------------------------------------------------------------


def _database_of_0_5_0(path: Path) -> None:
    """The activity table as 0.5.0 made it: transport, address and masking_shown, no reason."""
    conn = sqlite3.connect(path)
    conn.executescript(
        "PRAGMA journal_mode=WAL;"
        "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
        "INSERT INTO meta VALUES ('schema_version', '2');"
        "CREATE TABLE activity (id INTEGER PRIMARY KEY AUTOINCREMENT, time REAL NOT NULL,"
        " client TEXT NOT NULL, tool TEXT NOT NULL, instance TEXT, arguments TEXT NOT NULL,"
        " outcome TEXT NOT NULL, duration_ms INTEGER NOT NULL, result_bytes INTEGER NOT NULL,"
        " transport TEXT, address TEXT, masking_shown TEXT);"
        "INSERT INTO activity (time, client, tool, instance, arguments, outcome, duration_ms,"
        " result_bytes, transport) VALUES (1.0, 'claude', 'stack_health', NULL, '{}', 'error',"
        " 3, 0, 'stdio');"
    )
    conn.commit()
    conn.close()


def test_a_database_of_0_5_0_gains_the_reason_and_an_older_release_still_writes_to_it(
    tmp_path: Path,
) -> None:
    path = tmp_path / "mcparr.db"
    _database_of_0_5_0(path)
    db = Database(path)
    Database(path)  # opened again: the column and its index are made once
    [old] = db.recent_activity()
    assert (old.tool, old.outcome, old.reason) == ("stack_health", "error", None)
    db.add_activity(
        ActivityEntry(2.0, "c", "t", None, "{}", "error", 1, 0, "http", None, None, "refused")
    )
    [new, _] = db.activity_page()
    assert new.entry.reason == "refused"
    # 0.5.0 names the columns it writes, so its row has no reason; the schema version is as it was.
    with sqlite3.connect(path) as conn:
        conn.execute(
            "INSERT INTO activity (time, client, tool, instance, arguments, outcome, duration_ms,"
            " result_bytes, transport, address, masking_shown) VALUES"
            " (3.0, 'c', 't', NULL, '{}', 'error', 1, 0, 'stdio', NULL, NULL)"
        )
        version = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        columns = [row[1] for row in conn.execute("PRAGMA table_info(activity)")]
    assert version == ("2",)
    assert columns[:11] == [
        "id", "time", "client", "tool", "instance", "arguments", "outcome", "duration_ms",
        "result_bytes", "transport", "address",
    ]  # fmt: skip
    assert db.recent_activity()[0].reason is None
    assert db.activity_values()["reason"] == ["refused"]
    # A filter by reason never matches the rows from before.
    assert [r.id for r in db.activity_page(filters={"reason": "refused"})] == [2]


def test_the_log_export_reads_the_reason_and_none_for_rows_from_before(tmp_path: Path) -> None:
    path = tmp_path / "mcparr.db"
    _database_of_0_5_0(path)
    db = Database(path)
    db.add_activity(
        ActivityEntry(2.0, "c", "t", None, "{}", "error", 1, 0, None, None, None, "refused")
    )
    old, new = db.activity_after(0)
    assert (old.entry.reason, new.entry.reason) == (None, "refused")
    assert (new.entry.transport, new.entry.address) == (None, None)


def test_every_word_is_explained_in_the_web_interface_doc() -> None:
    doc = (Path(__file__).parent.parent / "docs" / "web-interface.md").read_text(encoding="utf-8")
    for word in reasons.REASONS:
        assert f"| `{word}` |" in doc, word


def test_every_error_class_has_a_word_of_the_list() -> None:
    def subclasses(cls: type[ToolError]) -> list[type[ToolError]]:
        return [sub for child in cls.__subclasses__() for sub in (child, *subclasses(child))]

    every: list[type[ToolError]] = [ToolError, *subclasses(ToolError)]
    for cls in every:
        assert cls.code in reasons.REASONS, cls
        # Each class says its word itself: one that only inherits it would pass for another's.
        assert "code" in vars(cls), f"{cls.__qualname__} must set `code` itself"


# --- review of #454 ------------------------------------------------------------------------------

BASE = "http://192.0.2.10:8989"
LIST = RequestList(kind="sonarr", rules=(RequestRule("status", "GET", "/api/v3/system/status"),))


def test_a_login_that_cannot_be_used_is_refused_and_a_paused_one_is_an_app_error() -> None:
    assert LoginConfiguration("npm", "main", "two-factor").code == "refused"
    assert LoginPaused("npm", "main", 5.0).code == "app error"


@pytest.mark.parametrize(
    ("error", "reason"),
    [(httpx.ReadTimeout("slow"), "timed out"), (httpx.ReadError("reset"), "unreachable")],
)
async def test_an_answer_cut_off_midway_has_the_word_of_how(error: Exception, reason: str) -> None:
    class Broken(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"partial"
            raise error

    client = ServiceClient(
        "main",
        BASE,
        LIST,
        transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=Broken())),
    )
    with pytest.raises(ServiceError, match="response interrupted") as raised:
        await client.send("status")
    await client.aclose()
    assert raised.value.code == reason


async def test_a_request_past_the_clients_deadline_is_timed_out() -> None:
    async def drip() -> AsyncIterator[bytes]:
        while True:
            yield b"x"
            await anyio.sleep(0.05)

    client = ServiceClient(
        "main",
        BASE,
        LIST,
        timeout=0.1,
        deadline=0.3,
        transport=httpx.MockTransport(lambda request: httpx.Response(200, content=drip())),
    )
    with pytest.raises(ServiceError) as raised:
        await client.send("status")
    await client.aclose()
    assert raised.value.code == "timed out"


async def test_a_call_past_the_servers_deadline_is_timed_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service_module, "CALL_DEADLINE_SECONDS", 0.2)

    async def slow(request: httpx.Request) -> httpx.Response:
        await anyio.sleep(10)
        return httpx.Response(200)

    service = serve(tmp_path, slow)  # type: ignore[arg-type]
    result = await call(service, "sonarr_status", {"instance": "tv"})
    assert result.is_error
    [entry] = service._db.recent_activity()
    assert (entry.outcome, entry.reason) == ("error", "timed out")


async def test_a_call_in_flight_at_a_stop_is_ended_and_recorded_as_stopped(
    tmp_path: Path,
) -> None:
    # #491: the app never answers; the stop ends the call, which says so and names the word.
    requests: list[str] = []

    async def never(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        await anyio.sleep_forever()
        raise AssertionError

    service = serve(tmp_path, never)  # type: ignore[arg-type]
    results: list[types.CallToolResult] = []

    async def run() -> None:
        results.append(await call(service, "sonarr_status", {"instance": "tv"}))

    async with anyio.create_task_group() as group:
        group.start_soon(run)
        with anyio.fail_after(30):
            while not service.calls_in_flight():
                await anyio.sleep(0.001)
        assert service.interrupt_calls().names == ["sonarr_status"]
    [result] = results
    assert result.is_error
    assert "interrupted: MCParr is stopping" in str(result.content)
    [entry] = service._db.recent_activity()
    assert (entry.outcome, entry.reason) == ("error", "stopped")
    assert service.calls_in_flight() == 0


async def test_a_call_after_the_stop_began_is_refused_without_reaching_the_app(
    tmp_path: Path,
) -> None:
    requests: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        return httpx.Response(200, content=b"{}")

    service = serve(tmp_path, answer)
    assert service.interrupt_calls().names == []
    result = await call(service, "sonarr_status", {"instance": "tv"})
    assert result.is_error
    assert requests == []
    [entry] = service._db.recent_activity()
    assert (entry.outcome, entry.reason) == ("error", "stopped")


async def test_a_call_refused_after_the_stop_began_adds_its_answer_to_those_waited_for(
    tmp_path: Path,
) -> None:
    # #552: the refusal is an answer too, and the stop lets the server go only when it is written.
    service = serve(tmp_path, answering(200))
    interrupted = service.interrupt_calls()
    spec = next(s for s in service.offered() if s.name == "sonarr_status")
    event = anyio.Event()
    token = service_module._answered.set(event)
    try:
        result, outcome, _, reason = await service._run_called(spec, {"instance": "tv"}, set())
    finally:
        service_module._answered.reset(token)
    assert (result.is_error, outcome, reason) == (True, "error", "stopped")
    assert interrupted.answers == [event]


async def test_a_call_without_a_request_of_its_own_has_no_answer_to_wait_for(
    tmp_path: Path,
) -> None:
    service = serve(tmp_path, answering(200))
    interrupted = service.interrupt_calls()
    await call(service, "sonarr_status", {"instance": "tv"})
    assert interrupted.answers == []


async def test_a_credential_not_yet_confirmed_is_not_confirmed(tmp_path: Path) -> None:
    service = serve(tmp_path, answering(200), confirmed=False)
    result = await call(service, "sonarr_status", {"instance": "tv"})
    assert result.is_error
    [entry] = service._db.recent_activity()
    assert (entry.outcome, entry.reason) == ("error", "not confirmed")


def test_a_call_that_succeeded_or_was_cancelled_has_no_reason() -> None:
    assert service_module._failure_reason("ok", None) is None
    assert service_module._failure_reason("cancelled", None) is None
    assert service_module._failure_reason("cancelled", "timed out") is None
    assert service_module._failure_reason("error", None) == "internal"
    assert service_module._failure_reason("refused", "switched off") == "switched off"


async def test_a_probe_gives_the_word_of_what_failed() -> None:
    async def probing(raised: Exception | None) -> Any:
        async def probe(client: ServiceClient) -> Any:
            if raised is not None:
                raise raised
            await anyio.sleep(10)

        kind = ALL_KINDS["sonarr"]
        patched = type(kind)(**{**kind.__dict__, "probe": probe})
        client = ServiceClient("main", BASE, LIST, transport=httpx.MockTransport(answering(200)))
        return await run_probe(patched, client, "main")

    result = await probing(UnexpectedAnswerForTest("the answer is not Uptime Kuma's metrics"))
    assert (result.state, result.detail, result.reason) == (
        "error",
        NOT_THE_APPS,
        "unexpected answer",
    )
    assert (await probing(RuntimeError("boom"))).reason == "internal"
    assert (await probing(ServiceError("sonarr", "main", "x", 500, "app error"))).reason == (
        "app error"
    )
    assert (await probing(ServiceError("sonarr", "main", "x"))).reason == "internal"


class UnexpectedAnswerForTest(ToolError):
    code = "unexpected answer"


async def test_the_kinds_that_read_files_say_unreadable(tmp_path: Path) -> None:
    from kind_harness import call as kind_call

    # A folder that is not there (a wrong mount) is an error; a file missing from one is not.
    gone = tmp_path / "gone" / "file.log"
    for kind, tool in (
        ("kometa", "kometa_last_run"),
        ("recyclarr", "recyclarr_last_run"),
        ("qbitmanage", "qbitmanage_last_run"),
        ("calibreweb", "calibreweb_ingest"),
    ):
        with pytest.raises(ToolError) as raised:
            await kind_call(ALL_KINDS[kind], tool, {}, {}, files=[gone])
        assert reasons.of(raised.value) == "unreadable", kind


async def test_the_memory_says_too_large_and_a_store_fault_internal(tmp_path: Path) -> None:
    db = Database(tmp_path / "mcparr.db")
    memory = DatabaseMemory(db, "sonarr", "tv")
    with pytest.raises(ToolError) as raised:
        await memory.write({"k": "x" * 5000})
    assert reasons.of(raised.value) == "too large"
    with pytest.raises(ToolError) as raised:
        await memory.write({"k": float("nan")})
    assert reasons.of(raised.value) == "internal"
    assert isinstance(raised.value, Internal)


def _index_names(path: Path) -> set[str]:
    with sqlite3.connect(path) as conn:
        return {row[1] for row in conn.execute("PRAGMA index_list(activity)")}


def test_the_reason_has_an_index_in_a_new_database_and_in_one_from_0_5_0(tmp_path: Path) -> None:
    assert "activity_reason" in _index_names(Database(tmp_path / "new.db").path)
    old = tmp_path / "old.db"
    _database_of_0_5_0(old)
    assert "activity_reason" not in _index_names(old)
    Database(old)
    assert "activity_reason" in _index_names(old)


ROOT = Path(__file__).parent.parent
# Places where a plain ToolError is meant (none yet): "path:line" entries.
PLAIN_TOOL_ERROR_ALLOWED: frozenset[str] = frozenset()


def plain_tool_errors(tree: ast.AST) -> list[int]:
    """The lines of ``tree`` that build a ToolError itself: by its name, by a name it is imported
    as, or through a module (``registry.ToolError``)."""
    names = {"ToolError"} | {
        alias.asname
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
        if alias.name == "ToolError" and alias.asname
    }
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Name) and node.func.id in names)
            or (isinstance(node.func, ast.Attribute) and node.func.attr == "ToolError")
        )
    ]


def test_no_kind_or_tool_raises_a_plain_tool_error() -> None:
    found: list[str] = []
    for folder in ("kinds", "tools"):
        for path in sorted((ROOT / "src" / "mcparr" / folder).glob("*.py")):
            if path.name == "registry.py":
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for line in plain_tool_errors(tree):
                place = f"{folder}/{path.name}:{line}"
                if place not in PLAIN_TOOL_ERROR_ALLOWED:
                    found.append(place)
    assert not found, (
        "a plain ToolError is recorded as `internal` in Activity: raise the class of "
        "mcparr.tools.registry that says why (BadArguments, NotFound, TooLarge, "
        "UnexpectedAnswer, Unreadable, Refused, AppError, UnknownInstance, NotConfirmed), "
        "or Internal on purpose, in " + ", ".join(found)
    )


def test_the_detector_sees_a_tool_error_under_another_name_or_through_a_module() -> None:
    plain = "from m import ToolError as Oops\nOops('x')\nregistry.ToolError('x')\nToolError('x')\n"
    assert plain_tool_errors(ast.parse(plain)) == [2, 3, 4]
    assert plain_tool_errors(ast.parse("BadArguments('x')\nother.Oops('x')")) == []


async def test_a_full_quota_is_too_large(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from mcparr.tools import memory as memory_module

    monkeypatch.setattr(memory_module, "MAX_MEMORY_ROWS", 1)
    memory = DatabaseMemory(Database(tmp_path / "mcparr.db"), "sonarr", "tv")
    await memory.write({"a": 1})
    with pytest.raises(ToolError, match="keeps no more") as raised:
        await memory.write({"b": 2})
    assert type(raised.value) is TooLarge


def test_every_word_the_reasons_module_names_is_in_the_list_once() -> None:
    named = [v for k, v in vars(reasons).items() if k.isupper() and k != "REASONS"]
    assert sorted(named) == sorted(reasons.REASONS)
    assert len(set(reasons.REASONS)) == len(reasons.REASONS)

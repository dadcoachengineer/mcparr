"""Why a call failed (#421): one word of MCParr's own beside a failed call's outcome, chosen from
the error's type or the code set where it is raised, never from its message, through the real
server with the real Sonarr kind over a fake network."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import mcp_types as types
import pytest
import yaml
from mcp import Client

from mcparr import reasons
from mcparr.cli import tool_names
from mcparr.db import ActivityEntry, Database
from mcparr.health import Health
from mcparr.kinds.sonarr import SONARR
from mcparr.outbound.client import LoginWithheld, ResponseTooLarge, ServiceError
from mcparr.runtime import load_runtime
from mcparr.service import McpService
from mcparr.tools.registry import BadArguments, NotFound, ToolError, UnknownInstance

pytestmark = pytest.mark.anyio

URL = "http://192.0.2.11:8989"
KEY = "fake-api-key-2222"
KINDS = {"sonarr": SONARR}
Handler = Callable[[httpx.Request], httpx.Response]


def serve(tmp_path: Path, handler: Handler, tools: dict[str, Any] | None = None) -> McpService:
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

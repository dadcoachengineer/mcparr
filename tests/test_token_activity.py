"""Which token a call came with (#464): Activity's columns, the filter, the labels, the export,
and a database of 0.6.1 or one that goes back to it."""

from __future__ import annotations

import dataclasses
import socket
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import anyio
import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from test_http import write_config
from test_logexport_format import WHEN, body, dest
from test_web_instances import Site

from mcparr.cli import serve_http
from mcparr.credentials import open_credential_file
from mcparr.db import ACTIVITY_FILTERS, ActivityEntry, ActivityRecord, Database
from mcparr.health import Health
from mcparr.kinds import KINDS
from mcparr.logexport.format import activity_entry, record
from mcparr.tokens import (
    Renamed,
    current_tokens,
    keep_renamed_name,
    make_token,
    rename_token,
    revoke_token,
)

pytestmark = pytest.mark.anyio


def call(**fields: Any) -> ActivityEntry:
    return ActivityEntry(WHEN, "assistant", "stack_health", None, "{}", "ok", 3, 10, **fields)


# --- the database -------------------------------------------------------------------------------


def test_a_new_database_has_the_columns_and_an_index_on_the_id(tmp_path: Path) -> None:
    Database(tmp_path / "mcparr.db")
    with sqlite3.connect(tmp_path / "mcparr.db") as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(activity)")}
        indexes = {row[1] for row in conn.execute("PRAGMA index_list(activity)")}
        version = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    assert {"token_id", "token_name"} <= columns
    assert "activity_token" in indexes
    assert version == ("2",)


def test_a_database_of_0_6_1_gains_the_columns_keeps_its_rows_and_reads_them_as_unknown(
    tmp_path: Path,
) -> None:
    path = tmp_path / "mcparr.db"
    Database(path)
    with sqlite3.connect(path) as conn:
        conn.execute("DROP INDEX activity_token")
        conn.execute("ALTER TABLE activity DROP COLUMN token_id")
        conn.execute("ALTER TABLE activity DROP COLUMN token_name")
        conn.execute(
            "INSERT INTO activity (time, client, tool, arguments, outcome, duration_ms,"
            " result_bytes, transport, address, masking_shown, reason)"
            " VALUES (1, 'old', 'stack_health', '{}', 'ok', 1, 1, 'http', NULL, NULL, NULL)"
        )
    db = Database(path)
    [old] = db.activity_page()
    assert (old.entry.client, old.entry.token_id, old.entry.token_name) == ("old", None, None)
    assert db.activity_values()["token"] == []
    assert db.activity_page(filters={"token": "abcd1234"}) == []


def test_going_back_to_0_6_1_leaves_it_able_to_write_and_read_the_table(tmp_path: Path) -> None:
    # 0.6.1 names the twelve columns it writes and reads, and knows nothing of the two new ones.
    db = Database(tmp_path / "mcparr.db")
    db.add_activity(call(token_id="abcd1234", token_name="laptop"))
    with sqlite3.connect(tmp_path / "mcparr.db") as conn:
        conn.execute(
            "INSERT INTO activity (time, client, tool, instance, arguments, outcome, duration_ms,"
            " result_bytes, transport, address, masking_shown, reason)"
            " VALUES (2, 'old', 't', NULL, '{}', 'ok', 1, 1, 'http', NULL, NULL, NULL)"
        )
        rows = conn.execute(
            "SELECT time, client, tool, instance, arguments, outcome, duration_ms, result_bytes,"
            " transport, address, masking_shown, reason FROM activity ORDER BY id"
        ).fetchall()
    assert [r[1] for r in rows] == ["assistant", "old"]
    # Back on this version, the row 0.6.1 wrote has no token, and the other keeps its own.
    tokens = [r.entry.token_id for r in Database(tmp_path / "mcparr.db").activity_page()]
    assert tokens == [None, "abcd1234"]


def test_the_row_keeps_the_token_it_came_with_and_the_filter_takes_its_id(tmp_path: Path) -> None:
    db = Database(tmp_path / "mcparr.db")
    db.add_activity(call(token_id="aaaaaaaa", token_name="laptop"))
    db.add_activity(call(token_id="bbbbbbbb", token_name="phone"))
    db.add_activity(call(token_id="aaaaaaaa", token_name="laptop"))
    db.add_activity(call())
    assert "token" in ACTIVITY_FILTERS
    found = db.activity_page(filters={"token": "aaaaaaaa"})
    assert [r.entry.token_name for r in found] == ["laptop", "laptop"]
    # Newest use first, and a call over stdio has no id to list.
    assert db.activity_values()["token"] == ["aaaaaaaa", "bbbbbbbb"]
    assert db.token_names() == {"aaaaaaaa": "laptop", "bbbbbbbb": "phone"}


# --- the export ---------------------------------------------------------------------------------


def test_the_export_line_carries_the_name_at_the_call_and_no_id_or_address() -> None:
    named = call(token_id="aaaaaaaa", token_name="work-desktop", address="192.0.2.8")
    data = body(record(activity_entry(ActivityRecord(1, named)), dest(), "h"))
    assert data["token"] == "work-desktop"
    assert "aaaaaaaa" not in str(data)
    assert "192.0.2.8" not in str(data)
    text = record(activity_entry(ActivityRecord(1, named)), dest(message="text"), "h").decode()
    assert " token=work-desktop arguments={}" in text
    plain = record(activity_entry(ActivityRecord(1, call())), dest(message="text"), "h").decode()
    assert "token=" not in plain
    assert "token" not in body(record(activity_entry(ActivityRecord(1, call())), dest(), "h"))


def test_the_export_reads_the_name_stored_not_the_name_now(tmp_path: Path) -> None:
    db = Database(tmp_path / "mcparr.db")
    db.add_activity(call(token_id="aaaaaaaa", token_name="laptop", address="192.0.2.8"))
    [exported] = db.activity_after(0)
    assert exported.entry.token_name == "laptop"
    assert exported.entry.token_id is None
    assert exported.entry.address is None


# --- the page's labels --------------------------------------------------------------------------


async def test_a_token_renamed_and_revoked_with_no_call_between_stands_under_its_last_name(
    tmp_path: Path,
) -> None:
    site = Site(tmp_path)
    make_token(tmp_path, "laptop")
    old = current_tokens(tmp_path).tokens[0].id
    site.db.add_activity(call(token_id=old, token_name="laptop"))
    keep_renamed_name(tmp_path, rename_token(tmp_path, "laptop", "work-desktop"))
    revoke_token(tmp_path, "work-desktop")
    make_token(tmp_path, "work-desktop")
    new = current_tokens(tmp_path).tokens[0].id
    site.db.add_activity(call(token_id=new, token_name="work-desktop"))
    async with site.client() as c:
        labels = (await c.get("/api/v1/activity")).json()["token_labels"]
    assert labels == {old: "work-desktop (revoked)", new: "work-desktop"}


def test_a_rename_with_the_server_off_is_kept_for_a_later_revoke(tmp_path: Path) -> None:
    # The command line, with no server: the database is opened by the command itself.
    open_credential_file(tmp_path, create=True)
    make_token(tmp_path, "laptop")
    db = Database(tmp_path / "mcparr.db")
    old = current_tokens(tmp_path).tokens[0].id
    db.add_activity(call(token_id=old, token_name="laptop"))
    keep_renamed_name(tmp_path, rename_token(tmp_path, "laptop", "phone"))
    revoke_token(tmp_path, "phone")
    assert db.token_names() == {old: "phone"}


def test_a_rename_makes_no_database_where_there_is_none(tmp_path: Path) -> None:
    open_credential_file(tmp_path, create=True)
    make_token(tmp_path, "laptop")
    keep_renamed_name(tmp_path, rename_token(tmp_path, "laptop", "phone"))
    assert not (tmp_path / "mcparr.db").exists()


def test_a_database_that_cannot_be_written_never_stops_a_rename_or_a_revoke(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    open_credential_file(tmp_path, create=True)
    make_token(tmp_path, "laptop")
    (tmp_path / "mcparr.db").write_text("this is not a database")
    keep_renamed_name(tmp_path, rename_token(tmp_path, "laptop", "phone"))
    revoke_token(tmp_path, "phone")
    assert current_tokens(tmp_path).tokens == ()
    assert "phone" not in caplog.text


def test_the_pruning_pass_keeps_a_name_while_the_activity_holds_a_call_of_the_token(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "mcparr.db")
    db.add_activity(call(token_id="aaaaaaaa", token_name="laptop"))
    db.note_token_names({"aaaaaaaa": "phone", "bbbbbbbb": "tablet"}, WHEN + 99)
    db.prune_token_use([])
    assert db.token_names() == {"aaaaaaaa": "phone"}


def test_the_newer_of_a_rename_and_a_call_gives_the_last_name(tmp_path: Path) -> None:
    # Renamed to B (kept), renamed to C (the write failed), a call as C, then revoked: C.
    db = Database(tmp_path / "mcparr.db")
    db.note_token_names({"aaaaaaaa": "b"}, WHEN)
    assert db.token_names() == {"aaaaaaaa": "b"}
    db.add_activity(dataclasses.replace(call(token_id="aaaaaaaa", token_name="c"), time=WHEN + 10))
    assert db.token_names() == {"aaaaaaaa": "c"}
    # A rename after that call wins again, and an older note never replaces a newer one.
    db.note_token_names({"aaaaaaaa": "d"}, WHEN + 20)
    db.note_token_names({"aaaaaaaa": "old"}, WHEN + 5)
    assert db.token_names() == {"aaaaaaaa": "d"}


def test_a_locked_database_never_holds_the_tokens_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The rename returns at once and keeps no lock while its name waits for the database, so a
    # revoke (the same lock) is not made to wait for it.
    monkeypatch.setattr("mcparr.db.BUSY_TIMEOUT_MS", 1500)
    open_credential_file(tmp_path, create=True)
    make_token(tmp_path, "laptop")
    make_token(tmp_path, "phone")
    Database(tmp_path / "mcparr.db")
    blocker = sqlite3.connect(tmp_path / "mcparr.db", isolation_level=None)
    blocker.execute("BEGIN EXCLUSIVE")
    try:
        started = time.monotonic()
        renamed = rename_token(tmp_path, "laptop", "work-desktop")
        assert time.monotonic() - started < 0.5
        waiting = threading.Thread(target=keep_renamed_name, args=(tmp_path, renamed))
        waiting.start()
        time.sleep(0.2)
        started = time.monotonic()
        revoke_token(tmp_path, "phone")
        assert time.monotonic() - started < 0.5
        assert waiting.is_alive()
    finally:
        waiting.join()
        blocker.close()
    assert [t.name for t in current_tokens(tmp_path).tokens] == ["work-desktop"]


def test_of_two_renames_kept_late_and_out_of_order_the_last_one_wins(tmp_path: Path) -> None:
    open_credential_file(tmp_path, create=True)
    make_token(tmp_path, "laptop")
    db = Database(tmp_path / "mcparr.db")
    first = rename_token(tmp_path, "laptop", "phone")
    second = rename_token(tmp_path, "phone", "tablet")
    keep_renamed_name(tmp_path, second)
    keep_renamed_name(tmp_path, first)  # its thread waited longer for the database
    assert db.token_names() == {first.token_id: "tablet"}


async def test_the_web_rename_does_not_stop_the_loop_nor_wait_long_for_its_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    where: list[str] = []

    def slow(data_dir: Path, renamed: Renamed) -> None:
        where.append(threading.current_thread().name)
        time.sleep(1.5)

    monkeypatch.setattr("mcparr.tokens.keep_renamed_name", slow)
    monkeypatch.setattr("mcparr.web.api.RENAME_NOTE_SECONDS", 0.2)
    site = Site(tmp_path)
    make_token(tmp_path, "laptop")
    ticks = 0

    async def tick() -> None:
        nonlocal ticks
        while True:
            await anyio.sleep(0.02)
            ticks += 1

    async with site.client() as c:
        revision = (await c.get("/api/v1/settings/tokens")).json()["revision"]
        async with anyio.create_task_group() as group:
            group.start_soon(tick)
            started = time.monotonic()
            done = await c.put(
                "/api/v1/settings/tokens/laptop", json={"name": "phone", "revision": revision}
            )
            elapsed = time.monotonic() - started
            group.cancel_scope.cancel()
    assert done.status_code == 200
    assert elapsed < 1.0
    assert ticks >= 5
    assert where
    assert where[0] != threading.main_thread().name


async def test_the_labels_follow_a_rename_and_say_revoked_after_a_revoke(tmp_path: Path) -> None:
    site = Site(tmp_path)
    make_token(tmp_path, "laptop")
    make_token(tmp_path, "phone")
    ids = {
        t: i
        for i, t in (
            (t.id, t.name)
            for t in __import__("mcparr.tokens").tokens.current_tokens(tmp_path).tokens
        )
    }
    for name in ("laptop", "phone"):
        site.db.add_activity(call(token_id=ids[name], token_name=name))
    async with site.client() as c:
        first = (await c.get("/api/v1/activity")).json()
        assert first["token_labels"] == {ids["laptop"]: "laptop", ids["phone"]: "phone"}
        rename_token(tmp_path, "laptop", "work-desktop")
        revoke_token(tmp_path, "phone")
        second = (await c.get("/api/v1/activity")).json()
        filtered = (await c.get("/api/v1/activity", params={"token": ids["laptop"]})).json()
    # The history follows a rename, and a revoked token keeps the name it had at its last call.
    assert second["token_labels"] == {
        ids["laptop"]: "work-desktop",
        ids["phone"]: "phone (revoked)",
    }
    assert [e["token_name"] for e in second["entries"]] == ["phone", "laptop"]
    assert [e["token_name"] for e in filtered["entries"]] == ["laptop"]
    assert second["values"]["token"] == [ids["phone"], ids["laptop"]]


async def test_a_new_token_that_reuses_a_revoked_name_is_a_separate_entry(tmp_path: Path) -> None:
    site = Site(tmp_path)
    make_token(tmp_path, "laptop")
    old = current_tokens(tmp_path).tokens[0].id
    site.db.add_activity(call(token_id=old, token_name="laptop"))
    revoke_token(tmp_path, "laptop")
    make_token(tmp_path, "laptop")
    new = current_tokens(tmp_path).tokens[0].id
    site.db.add_activity(call(token_id=new, token_name="laptop"))
    async with site.client() as c:
        labels = (await c.get("/api/v1/activity")).json()["token_labels"]
    assert old != new
    assert labels == {old: "laptop (revoked)", new: "laptop"}


async def test_the_labels_say_no_revoked_when_the_token_file_cannot_be_read(
    tmp_path: Path,
) -> None:
    # Not known is not revoked.
    site = Site(tmp_path)
    make_token(tmp_path, "laptop")
    token = current_tokens(tmp_path).tokens[0]
    site.db.add_activity(call(token_id=token.id, token_name="laptop"))
    (tmp_path / "tokens.json").write_text("not json")
    (tmp_path / "tokens.json").chmod(0o600)
    async with site.client() as c:
        labels = (await c.get("/api/v1/activity")).json()["token_labels"]
    assert labels == {token.id: "laptop"}


async def test_the_revoke_dialog_gets_the_last_client_and_address_and_not_known_for_sessions(
    tmp_path: Path,
) -> None:
    site = Site(tmp_path)
    make_token(tmp_path, "laptop")
    make_token(tmp_path, "phone")
    ids = {t.name: t.id for t in current_tokens(tmp_path).tokens}
    site.db.add_activity(call(token_id=ids["laptop"], token_name="laptop", address="192.0.2.8"))
    site.db.add_activity(
        ActivityEntry(
            WHEN,
            "claude-code",
            "t",
            None,
            "{}",
            "ok",
            1,
            1,
            token_id=ids["laptop"],
            token_name="laptop",
            address="192.0.2.9",
        )
    )
    async with site.client() as c:
        listed = {t["name"]: t for t in (await c.get("/api/v1/settings/tokens")).json()["tokens"]}
    assert (listed["laptop"]["last_client"], listed["laptop"]["last_address"]) == (
        "claude-code",
        "192.0.2.9",
    )
    # Never called: not known, not none.
    assert (listed["phone"]["last_client"], listed["phone"]["last_address"]) == (None, None)
    assert listed["laptop"]["open_sessions"] is None


# --- a call over HTTP and one over stdio --------------------------------------------------------


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def test_a_call_over_http_records_the_token_and_a_rename_leaves_the_row_alone(
    tmp_path: Path,
) -> None:
    port = _free_port()
    write_config(
        tmp_path,
        {"port": port, "http_transport": {"enabled": True}, "allowed_hosts": ["127.0.0.1"]},
    )
    open_credential_file(tmp_path, create=True)
    laptop = make_token(tmp_path, "laptop")
    phone = make_token(tmp_path, "phone")
    stop = anyio.Event()
    async with anyio.create_task_group() as group:
        group.start_soon(lambda: serve_http(tmp_path, kinds=KINDS, env={}, stop=stop))
        url = f"http://127.0.0.1:{port}/mcp"
        with anyio.fail_after(30):
            while True:
                try:
                    async with httpx2.AsyncClient() as probe:
                        await probe.get(url)
                    break
                except httpx2.ConnectError:
                    await anyio.sleep(0.05)
            for value in (laptop, phone, laptop):
                http = httpx2.AsyncClient(headers={"authorization": f"Bearer {value}"})
                async with http, Client(streamable_http_client(url, http_client=http)) as client:
                    await client.call_tool("stack_health", {})
        stop.set()
    db = Database(tmp_path / "mcparr.db")
    rows = [r.entry for r in db.activity_page()]
    assert [r.token_name for r in rows] == ["laptop", "phone", "laptop"]
    assert len({r.token_id for r in rows}) == 2
    assert all(r.transport == "http" for r in rows)
    rename_token(tmp_path, "laptop", "work-desktop")
    assert [r.entry.token_name for r in Database(tmp_path / "mcparr.db").activity_page()] == [
        "laptop",
        "phone",
        "laptop",
    ]


async def test_a_call_over_stdio_has_no_token(tmp_path: Path) -> None:
    from fake_kinds import FAKE_SERVICE_KINDS
    from test_http import Harness

    from mcparr.service import McpService

    harness = Harness(tmp_path, {}, token=True)
    service = McpService(
        runtime=harness.runtime,
        kinds=FAKE_SERVICE_KINDS,
        db=Database(tmp_path / "s.db"),
        health=Health(),
    )
    async with Client(service.server) as client:
        await client.call_tool("stack_health", {})
    [row] = Database(tmp_path / "s.db").activity_page()
    assert (row.entry.transport, row.entry.token_id, row.entry.token_name) == (
        "stdio",
        None,
        None,
    )

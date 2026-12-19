"""A tool's memory of what it read (#118): kept per kind and instance, bounded, and dropped with
its instance."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from mcparr.db import Database, DatabaseError
from mcparr.tools import memory as memory_module
from mcparr.tools.memory import DatabaseMemory
from mcparr.tools.registry import MAX_MEMORY_KEY, MAX_MEMORY_ROWS, MAX_MEMORY_VALUE, ToolError

pytestmark = pytest.mark.anyio


@pytest.fixture
def db(tmp_path: Path) -> Database:
    return Database(tmp_path / "mcparr.db")


def test_values_are_kept_per_kind_and_instance(db: Database) -> None:
    assert db.memory_write("tdarr", "a", {"file:1": "1", "file:2": "2", "scan": "s"}, max_rows=10)
    assert db.memory_write("tdarr", "b", {"file:1": "other"}, max_rows=10)
    assert db.memory_write("plex", "a", {"file:1": "plex"}, max_rows=10)
    assert db.memory_read("tdarr", "a", "file:") == {"file:1": "1", "file:2": "2"}
    assert db.memory_read("tdarr", "a", "") == {"file:1": "1", "file:2": "2", "scan": "s"}
    assert db.memory_read("tdarr", "b", "file:") == {"file:1": "other"}
    # A prefix is matched as text, not as a pattern.
    assert db.memory_write("tdarr", "a", {"file%x": "p"}, max_rows=10)
    assert db.memory_read("tdarr", "a", "file%") == {"file%x": "p"}
    assert db.memory_write("tdarr", "a", {"file:1": "new"}, max_rows=10)
    assert db.memory_read("tdarr", "a", "file:1") == {"file:1": "new"}


def test_a_write_past_the_limit_writes_nothing(db: Database) -> None:
    assert db.memory_write("tdarr", "a", {"k1": "1", "k2": "2"}, max_rows=3)
    # Replacing a value adds no row.
    assert db.memory_write("tdarr", "a", {"k1": "x", "k3": "3"}, max_rows=3)
    assert not db.memory_write("tdarr", "a", {"k3": "y", "k4": "4"}, max_rows=3)
    assert db.memory_read("tdarr", "a", "") == {"k1": "x", "k2": "2", "k3": "3"}
    # Another instance has its own limit.
    assert db.memory_write("tdarr", "b", {"k1": "1", "k2": "2", "k3": "3"}, max_rows=3)


def test_memory_goes_with_its_instance(db: Database) -> None:
    for kind, instance in (("tdarr", "a"), ("tdarr", "b"), ("plex", "a")):
        db.memory_write(kind, instance, {"k": "v"}, max_rows=10)
    db.keep_memory({("tdarr", "a"), ("plex", "gone")})
    assert db.memory_read("tdarr", "a", "") == {"k": "v"}
    assert db.memory_read("tdarr", "b", "") == {}
    assert db.memory_read("plex", "a", "") == {}


def test_an_older_database_gains_the_table_and_keeps_its_version(tmp_path: Path) -> None:
    Database(tmp_path / "mcparr.db")
    conn = sqlite3.connect(tmp_path / "mcparr.db")
    conn.execute("DROP TABLE tool_memory")
    conn.commit()
    conn.close()
    reopened = Database(tmp_path / "mcparr.db")
    assert reopened.memory_write("tdarr", "a", {"k": "v"}, max_rows=10)
    conn = sqlite3.connect(tmp_path / "mcparr.db")
    (version,) = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    conn.close()
    assert version == "2"


async def test_values_are_kept_as_json_and_read_back(db: Database) -> None:
    memory = DatabaseMemory(db, "tdarr", "a")
    entry = {"frames": 8206, "file": "Show S01E01.mkv"}
    await memory.write({"file:1": entry, "scan": {"through": 5}})
    await memory.write({})
    assert await memory.read("file:") == {"file:1": entry}
    db.memory_write("tdarr", "a", {"file:bad": "not json"}, max_rows=10)
    assert await memory.read("file:") == {"file:1": entry}


@pytest.mark.parametrize(
    "items",
    [
        {"": 1},
        {"k" * (MAX_MEMORY_KEY + 1): 1},
        {"k": "x" * MAX_MEMORY_VALUE},
    ],
)
async def test_a_value_or_key_too_large_is_refused(db: Database, items: dict[str, object]) -> None:
    with pytest.raises(ToolError, match="too large"):
        await DatabaseMemory(db, "tdarr", "a").write(items)
    assert db.memory_read("tdarr", "a", "") == {}


async def test_the_largest_allowed_key_and_value_are_kept(db: Database) -> None:
    key = "k" * MAX_MEMORY_KEY
    value = "x" * (MAX_MEMORY_VALUE - 2)
    await DatabaseMemory(db, "tdarr", "a").write({key: value})
    assert await DatabaseMemory(db, "tdarr", "a").read("") == {key: value}


async def test_a_full_memory_and_a_failing_database_are_tool_errors(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(memory_module, "MAX_MEMORY_ROWS", 1)
    memory = DatabaseMemory(db, "tdarr", "a")
    await memory.write({"k1": 1})
    with pytest.raises(ToolError, match="keeps no more"):
        await memory.write({"k2": 2})

    def broken(*args: object, **kwargs: object) -> None:
        raise DatabaseError("database error: OperationalError SQLITE_BUSY")

    monkeypatch.setattr(db, "memory_read", broken)
    monkeypatch.setattr(db, "memory_write", broken)
    with pytest.raises(ToolError, match="could not be read: database error"):
        await memory.read("")
    with pytest.raises(ToolError, match="could not be written: database error"):
        await memory.write({"k": 1})


def test_the_limits_are_those_the_docs_and_reviews_rely_on() -> None:
    # 100,000 rows an instance is in docs/services.md; the key and value sizes bound each row.
    assert (MAX_MEMORY_KEY, MAX_MEMORY_VALUE, MAX_MEMORY_ROWS) == (128, 4096, 100_000)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), {1, 2}])
async def test_a_value_that_is_not_json_is_a_tool_error(db: Database, value: object) -> None:
    memory = DatabaseMemory(db, "tdarr", "a")
    with pytest.raises(ToolError, match="not JSON"):
        await memory.write({"k": value})
    assert db.memory_read("tdarr", "a", "") == {}


async def test_forget_drops_only_the_keys_named(db: Database) -> None:
    memory = DatabaseMemory(db, "tdarr", "a")
    other = DatabaseMemory(db, "tdarr", "b")
    await memory.write({"file:1": 1, "file:2": 2, "scan": 3})
    await other.write({"file:1": "b"})
    await memory.forget(["file:1", "file:9"])
    await memory.forget([])
    assert await memory.read("") == {"file:2": 2, "scan": 3}
    assert await other.read("") == {"file:1": "b"}


async def test_forget_on_a_failing_database_is_a_tool_error(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: object) -> None:
        raise DatabaseError("OperationalError")

    monkeypatch.setattr(db, "memory_forget", broken)
    with pytest.raises(ToolError, match="could not be written"):
        await DatabaseMemory(db, "tdarr", "a").forget(["k"])

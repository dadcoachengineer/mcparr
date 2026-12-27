"""A call the busy database failed is read again by the harness, and nothing else is."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from mcparr.db import Database
from scenarios.harness import BUSY_READS, Stack
from scenarios.world import build_world

pytestmark = pytest.mark.anyio

TOOL = "sonarr_series"


class Failing:
    """The database's transactions, of which the next ``left`` meet SQLite's error ``code``,
    which the database itself words."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.left, self.code, self.failed = 0, "SQLITE_BUSY", 0
        real = Database._connect

        @contextmanager
        def connect(db: Database, **how: Any) -> Iterator[Any]:
            with real(db, **how) as conn:
                if self.left:
                    self.left -= 1
                    self.failed += 1
                    error = sqlite3.OperationalError("injected")
                    error.sqlite_errorname = self.code
                    raise error
                yield conn

        monkeypatch.setattr(Database, "_connect", connect)


def stack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Stack, Failing]:
    failing = Failing(monkeypatch)
    return Stack.build(tmp_path, build_world()), failing


async def test_a_call_the_busy_database_failed_is_read_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made, failing = stack(tmp_path, monkeypatch)
    async with made.session():
        usual = await made.call(TOOL)
        failing.left = 1
        again = await made.call(TOOL)
    assert failing.failed == 1
    assert not usual.error
    assert (again.error, again.data) == (False, usual.data)


async def test_a_database_that_stays_busy_fails_with_that_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made, failing = stack(tmp_path, monkeypatch)
    async with made.session():
        await made.call(TOOL)
        before = dict(made.busy)
        failing.left = 1000
        with pytest.raises(AssertionError, match="database was busy"):
            await made.call(TOOL)
        failing.left = 0
    assert sum(made.busy.values()) - sum(before.values()) == BUSY_READS


async def test_any_other_database_failure_is_the_answer_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made, failing = stack(tmp_path, monkeypatch)
    async with made.session():
        await made.call(TOOL)
        asked = len(made.sent)
        failing.left, failing.code = 1, "SQLITE_CORRUPT"
        reply = await made.call(TOOL)
    assert failing.failed == 1
    assert reply.error
    assert made.busy == {}
    assert len(made.sent) == asked

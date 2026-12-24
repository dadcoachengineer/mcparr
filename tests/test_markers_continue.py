"""Numbers that go on after a restart (#420): a number is never given to a second value, over a
restart, a crash right after an answer, a reload that builds a new table and two calls at once;
a database that cannot be read or written fails no call; the Lookup page says a number from before
the restart is no longer known.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import anyio
import markers_service as ms
import pytest

from mcparr import service as service_module
from mcparr.db import ActivityEntry, Database, DatabaseError
from mcparr.safety import markers
from mcparr.safety.masker import Declared
from mcparr.service import NUMBERS_KEPT_HEALTH_KEY, McpService
from mcparr.web import lookup

pytestmark = pytest.mark.anyio
TESTS = Path(__file__).parent
MARKER = re.compile(r"\[REDACTED-IP-([0-9]+)\]")


def run_process(data_dir: Path, texts: list[str], mode: str = "end") -> list[str]:
    """One server process that serves one call and ends (or is killed at once)."""
    out = subprocess.run(
        [sys.executable, str(TESTS / "markers_restart.py"), str(data_dir), json.dumps(texts), mode],
        env={**os.environ, "PYTHONPATH": str(TESTS)},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert out.returncode == (9 if mode == "crash" else 0), out.stderr
    items: list[str] = json.loads(out.stdout.strip().splitlines()[-1])
    return items


def numbers_of(items: list[str]) -> list[int]:
    return [int(n) for item in items for n in MARKER.findall(item)]


def activity() -> ActivityEntry:
    return ActivityEntry(1.0, "c", "t", None, "{}", "ok", 1, 1)


# --- a real restart ------------------------------------------------------------------------------


def test_after_a_restart_a_new_value_never_gets_a_number_of_before(tmp_path: Path) -> None:
    first = run_process(tmp_path, ["192.0.2.1 and 192.0.2.2"])
    assert numbers_of(first) == [1, 2]
    second = run_process(tmp_path, ["192.0.2.3 and 192.0.2.1"])
    # A restart forgets which value was 1, so 192.0.2.1 is a new value now: 4. Never 1 again.
    assert numbers_of(second) == [3, 4]


def test_after_a_process_killed_right_after_its_answer_the_numbers_go_on(tmp_path: Path) -> None:
    first = run_process(tmp_path, ["192.0.2.1 192.0.2.2 192.0.2.3"], mode="crash")
    assert numbers_of(first) == [1, 2, 3]
    assert numbers_of(run_process(tmp_path, ["192.0.2.9"])) == [4]


# --- in one process: a new table, two calls at once, a call that is cancelled ---------------------


async def test_a_new_table_goes_on_from_the_numbers_given_before_it(tmp_path: Path) -> None:
    service = ms.make(tmp_path)
    await ms.call(service, ms.Case(texts=["192.0.2.1 192.0.2.2"]))
    service._numbering_off = True  # an earlier reload failed to clean the table
    service.use(ms.load(tmp_path, key="fake-key-0000"))
    assert not service._numbering_off
    result = await ms.call(service, ms.Case(texts=["192.0.2.1 192.0.2.7"]))
    assert result.structured_content is not None
    assert numbers_of(result.structured_content["items"]) == [3, 4]


async def test_two_calls_at_once_give_no_number_twice_and_the_database_holds_the_highest(
    tmp_path: Path,
) -> None:
    service = ms.make(tmp_path)
    results: list[Any] = []

    async def one(texts: list[str]) -> None:
        results.append(await ms.call(service, ms.Case(texts=texts)))

    async with anyio.create_task_group() as group:
        for n in range(6):
            group.start_soon(one, [f"192.0.2.{10 * n + m}" for m in range(1, 4)])
    given = [n for r in results for n in numbers_of(r.structured_content["items"])]
    assert sorted(given) == list(range(1, 19))
    assert Database(tmp_path / "mcparr.db").marker_highs()["IP"] == 18


async def test_a_call_that_is_cancelled_after_its_numbers_still_stores_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = ms.make(tmp_path)
    finish = service_module._numbered

    with anyio.CancelScope() as scope:

        def numbered_then_cancelled(*args: Any) -> Any:
            done = finish(*args)
            scope.cancel()
            return done

        monkeypatch.setattr(service_module, "_numbered", numbered_then_cancelled)
        await ms.call(service, ms.Case(texts=["192.0.2.1 192.0.2.2"]))
        await anyio.sleep(0)
    assert service.markers.counter("IP") == 2
    assert Database(tmp_path / "mcparr.db").marker_highs()["IP"] == 2


async def test_the_numbers_are_stored_before_the_client_has_the_result(tmp_path: Path) -> None:
    """The row, and the highest numbers in it, are written in the call's ``finally``: by the time
    ``_call_tool`` has returned, the database holds every number in the result."""
    service = ms.make(tmp_path)
    result = await ms.call(service, ms.Case(texts=["192.0.2.1 192.0.2.2 192.0.2.3"]))
    assert result.structured_content is not None
    given = numbers_of(result.structured_content["items"])
    assert Database(tmp_path / "mcparr.db").marker_highs()["IP"] >= max(given)


async def test_stdio_neither_reads_nor_writes_the_numbers(tmp_path: Path) -> None:
    service = ms.make(tmp_path)
    await ms.call(service, ms.Case(texts=["192.0.2.1"]), http=False)
    assert Database(tmp_path / "mcparr.db").marker_highs() == {}
    reads: list[int] = []
    original = Database.marker_highs

    def spy(self: Database) -> dict[str, int]:
        reads.append(1)
        return original(self)

    Database.marker_highs = spy  # type: ignore[method-assign]
    try:
        quiet = McpService(
            runtime=ms.load(tmp_path),
            kinds=ms.KINDS,
            db=Database(tmp_path / "mcparr.db"),
            health=service._health,
            keep_numbers=False,
        )
    finally:
        Database.marker_highs = original  # type: ignore[method-assign]
    assert reads == []
    assert quiet.markers.counter("IP") == 0


# --- the database cannot be read or written ------------------------------------------------------


async def test_a_database_that_cannot_be_read_fails_no_call_and_health_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(self: Database) -> dict[str, int]:
        raise DatabaseError("database error: OperationalError SQLITE_BUSY")

    monkeypatch.setattr(Database, "marker_highs", broken)
    service = ms.make(tmp_path)
    assert NUMBERS_KEPT_HEALTH_KEY in [m.key for m in service._health.messages()]
    result = await ms.call(service, ms.Case(texts=["192.0.2.1"]))
    assert not result.is_error
    assert result.structured_content is not None
    assert numbers_of(result.structured_content["items"]) == [1]
    assert service.markers.kept is False
    # What was stored is not read back, and a later write does not mend what was lost.
    assert NUMBERS_KEPT_HEALTH_KEY in [m.key for m in service._health.messages()]


async def test_a_database_that_cannot_be_written_fails_no_call_and_the_numbers_go_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = ms.make(tmp_path)
    add = Database.add_activity

    def failing(self: Database, entry: ActivityEntry, highs: Any = None) -> None:
        raise DatabaseError("database error: OperationalError SQLITE_BUSY")

    monkeypatch.setattr(Database, "add_activity", failing)
    first = await ms.call(service, ms.Case(texts=["192.0.2.1"]))
    second = await ms.call(service, ms.Case(texts=["192.0.2.2"]))
    assert not first.is_error
    assert not second.is_error
    assert second.structured_content is not None
    assert numbers_of(second.structured_content["items"]) == [2]
    assert service.markers.kept is False
    assert NUMBERS_KEPT_HEALTH_KEY in [m.key for m in service._health.messages()]
    monkeypatch.setattr(Database, "add_activity", add)
    await ms.call(service, ms.Case(texts=["192.0.2.3"]))
    assert service.markers.kept is True
    assert NUMBERS_KEPT_HEALTH_KEY not in [m.key for m in service._health.messages()]
    assert Database(tmp_path / "mcparr.db").marker_highs()["IP"] == 3


# --- the database -------------------------------------------------------------------------------


def test_a_database_from_before_numbers_reads_as_none_and_a_later_one_keeps_its_schema(
    tmp_path: Path,
) -> None:
    """0.4.4 stored no number. A database it made has no such key: every counter reads 0. Writing
    the counts adds ``meta`` rows an older MCParr never reads, and leaves the schema version."""
    db = Database(tmp_path / "mcparr.db")
    assert db.marker_highs() == {}
    db.add_activity(activity(), {"IP": 7})
    assert db.marker_highs() == {"IP": 7}
    with sqlite3.connect(tmp_path / "mcparr.db") as conn:
        rows = dict(conn.execute("SELECT key, value FROM meta").fetchall())
    assert rows["schema_version"] == "2"
    assert rows["marker_high_IP"] == "7"
    Database(tmp_path / "mcparr.db")  # opens again, as 0.4.4 does with a key it does not know


def test_only_a_higher_count_is_stored_and_only_a_count(tmp_path: Path) -> None:
    db = Database(tmp_path / "mcparr.db")
    db.add_activity(activity(), {"IP": 6})
    db.add_activity(activity(), {"IP": 5, "EMAIL": 2})
    assert db.marker_highs() == {"IP": 6, "EMAIL": 2}
    with sqlite3.connect(tmp_path / "mcparr.db") as conn:
        values = [
            v for (v,) in conn.execute("SELECT value FROM meta WHERE key LIKE 'marker_high_%'")
        ]
    assert all(v.isdigit() for v in values)


@pytest.mark.parametrize("stored", ["x", "-1", "9" * 5_000, "1e3", "٣"])
def test_a_count_edited_by_hand_is_read_as_the_largest_and_raises_nothing(
    tmp_path: Path, stored: str
) -> None:
    db = Database(tmp_path / "mcparr.db")
    with sqlite3.connect(tmp_path / "mcparr.db") as conn:
        conn.execute("INSERT INTO meta (key, value) VALUES ('marker_high_IP', ?)", (stored,))
    assert db.marker_highs() == {"IP": markers.MAX_NUMBER}


# --- the counter at any height ------------------------------------------------------------------


@pytest.mark.parametrize("first", [0, 9, 99_999, 9_999_990, markers.MAX_NUMBER - 20])
def test_a_text_with_a_limit_is_never_longer_with_a_counter_at_any_height(first: int) -> None:
    from mcparr.kinds.common import text

    for limit in (30, 60):
        for lead in range(limit + 2):
            value = "x" * lead + " 192.0.2.7"
            plain = text("svc", "f", value, max_length=limit, declared=Declared())
            with markers.numbering(markers.Table(first={"IP": first})) as call:
                shown = text("svc", "f", value, max_length=limit, declared=Declared())
                assert shown is not None
                done = markers.Finisher(call).rewrite(shown)
            assert plain is not None
            inner = re.sub(r"^<<untrusted:[^>]*>>|<</>>$|…\[truncated\]", "", done)
            assert len(inner) <= limit, (first, lead, done)


def test_at_the_largest_number_a_kind_gives_no_more_and_its_markers_read_plain() -> None:
    table = markers.Table(first={"IP": markers.MAX_NUMBER - 1})
    with markers.numbering(table) as call:
        out = markers.mark_runs(
            "192.0.2.1 192.0.2.2 192.0.2.3",
            "[REDACTED-IP] [REDACTED-IP] [REDACTED-IP]",
            Declared(),
            "svc",
        )
        done = markers.Finisher(call).rewrite(out)
    assert done == f"[REDACTED-IP-{markers.MAX_NUMBER}] [REDACTED-IP] [REDACTED-IP]"
    assert table.counter("IP") == markers.MAX_NUMBER


async def test_a_call_that_spans_a_renewal_of_the_table_shares_no_number_with_a_later_call(
    tmp_path: Path,
) -> None:
    service = ms.make(tmp_path)
    results: dict[str, Any] = {}

    async def slow() -> None:
        results["slow"] = await ms.call(
            service, ms.Case(texts=["192.0.2.1 192.0.2.2"], delays=[0.4])
        )

    async with anyio.create_task_group() as group:
        group.start_soon(slow)
        await anyio.sleep(0.1)  # the slow call began on the first table
        old = service.markers
        service._numbering_off = True
        service.use(ms.load(tmp_path, key="fake-key-0000"))
        assert service.markers is not old
        results["fast"] = await ms.call(service, ms.Case(texts=["192.0.2.7 192.0.2.8"]))
    given = [numbers_of(results[name].structured_content["items"]) for name in ("fast", "slow")]
    assert sorted(n for part in given for n in part) == [1, 2, 3, 4]
    assert Database(tmp_path / "mcparr.db").marker_highs()["IP"] == 4


def test_two_tables_of_one_set_of_counters_never_give_a_number_twice() -> None:
    counters = markers.Counters()
    first, second = markers.Table(counters=counters), markers.Table(counters=counters)
    seen: list[int] = []
    for table, ip in ((first, "192.0.2.1"), (second, "192.0.2.2"), (first, "192.0.2.3")):
        with markers.numbering(table) as call:
            out = markers.mark_runs(ip, "[REDACTED-IP]", Declared(), "svc")
            seen += numbers_of([markers.Finisher(call).rewrite(out)])
    assert seen == [1, 2, 3]
    assert counters.value("IP") == first.counter("IP") == second.counter("IP") == 3
    counters.raise_to("IP", 2)  # never lower
    assert counters.value("IP") == 3


async def test_the_counts_of_a_call_that_raised_are_stored_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = ms.make(tmp_path)
    finish = service_module._numbered

    def numbered_then_failed(*args: Any) -> Any:
        finish(*args)
        raise RuntimeError("after the numbers were given")

    monkeypatch.setattr(service_module, "_numbered", numbered_then_failed)
    with pytest.raises(RuntimeError):
        await ms.call(service, ms.Case(texts=["192.0.2.1 192.0.2.2"]))
    assert Database(tmp_path / "mcparr.db").marker_highs().get("IP", 0) == 2


async def test_a_higher_count_stored_by_another_server_goes_on_from(tmp_path: Path) -> None:
    service = ms.make(tmp_path)
    await ms.call(service, ms.Case(texts=["192.0.2.1"]))
    # Another server on the same data folder has given numbers up to 40 meanwhile.
    other = Database(tmp_path / "mcparr.db")
    other.add_activity(activity(), {"IP": 40})
    await ms.call(service, ms.Case(texts=["192.0.2.2"]))  # 2: its write finds the 40
    result = await ms.call(service, ms.Case(texts=["192.0.2.3"]))
    assert result.structured_content is not None
    assert numbers_of(result.structured_content["items"]) == [41]
    assert Database(tmp_path / "mcparr.db").marker_highs()["IP"] == 41


def test_a_number_above_the_limit_is_never_given_and_a_dry_run_agrees() -> None:
    texts = "[REDACTED-IP] [REDACTED-IP] [REDACTED-IP]"
    outs = []
    for dry in (True, False):
        table = markers.Table(first={"IP": markers.MAX_NUMBER - 2})
        with markers.numbering(table) as call:
            out = markers.mark_runs("192.0.2.1 192.0.2.2 192.0.2.3", texts, Declared(), "svc")
            outs.append(markers.Finisher(call, dry=dry).rewrite(out))
    assert outs[0] == outs[1]
    assert outs[1] == (
        f"[REDACTED-IP-{markers.MAX_NUMBER - 1}] [REDACTED-IP-{markers.MAX_NUMBER}] [REDACTED-IP]"
    )


# --- the Lookup page ------------------------------------------------------------------------------


def test_a_number_of_before_is_no_longer_known_and_one_above_the_highest_was_never_given() -> None:
    table = markers.Table(first={"IP": 5}, started=1_000.0)
    now = table.number("IP", "192.0.2.1")
    assert now == 6
    states = {n: lookup.answer(table, "IP", n, [])["status"] for n in (3, 5, 6, 7)}
    assert states == {3: "before", 5: "before", 6: "found", 7: "never"}
    view = lookup.page_view(table)
    assert view["before"]["IP"] == 5
    assert view["started_at"] == 1_000.0
    assert view["kept"] is True
    table.kept = False
    assert lookup.page_view(table)["kept"] is False

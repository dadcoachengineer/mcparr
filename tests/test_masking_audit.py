"""The log of changes to what each service shows (#333, step 4d)."""

import logging
import os
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path

import anyio
import pytest
import yaml

from mcparr.cli import logged_reload, record_start
from mcparr.config import KindSchema
from mcparr.db import MAX_MASKING_ROWS, Database, DatabaseError, MaskingUpdate
from mcparr.health import Health, Severity
from mcparr.masking_audit import NOTE_MEANINGS, MaskingLog
from mcparr.masking_policy import KindMasking, MaskPolicy, Problem, Report, ValueKind, defaults
from mcparr.reload import Reloader, fingerprint
from mcparr.runtime import Runtime, load_runtime, watch_candidates

V = ValueKind
CAPABLE: Mapping[str, KindMasking] = {
    "moved": KindMasking(frozenset({V.ADDRESS, V.EMAIL, V.FILE_PATH, V.USER_NAME}), True),
    "other": KindMasking(frozenset({V.ADDRESS, V.FILE_PATH}), True),
    "legacy": KindMasking(frozenset({V.ADDRESS}), False),
}
BASE = defaults(CAPABLE)
DEFAULT = MaskPolicy(BASE)


def policy(**shown: set[ValueKind]) -> MaskPolicy:
    return MaskPolicy({**BASE, **{name: BASE[name] | kinds for name, kinds in shown.items()}})


@pytest.fixture
def db(tmp_path: Path) -> Database:
    return Database(tmp_path / "mcparr.db")


@pytest.fixture
def log(db: Database) -> MaskingLog:
    return MaskingLog(db, CAPABLE, clock=lambda: 1000.0)


def rows(db: Database) -> list[tuple[str, str, str, str, str, str | None, str | None]]:
    return [
        (c.service, c.kind, c.from_state, c.to_state, c.source, c.actor, c.note)
        for c in reversed(db.masking_changes())
    ]


# --- the table ----------------------------------------------------------------------------------


def test_an_old_database_migrates_twice_and_keeps_what_it_held(tmp_path: Path) -> None:
    path = tmp_path / "mcparr.db"
    first = Database(path)
    first.add_log(time=1.0, level="INFO", logger="x", process="server", message="kept")
    with sqlite3.connect(path) as conn:  # a database made before the log
        for name in ("masking_changes_no_update", "masking_changes_no_delete"):
            conn.execute(f"DROP TRIGGER {name}")
        conn.execute("DROP TABLE masking_changes")
        conn.execute("DROP TABLE masking_snapshot")
    for _ in range(2):
        db = Database(path)
        assert db.masking_changes() == []
        assert [r.message for r in db.recent_logs()] == ["kept"]
    with sqlite3.connect(path) as conn:
        (version,) = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        triggers = conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='trigger'")
        assert (version, triggers.fetchone()[0]) == ("2", 2)


def test_update_and_delete_on_the_log_raise(db: Database, log: MaskingLog) -> None:
    log.record(policy(moved={V.ADDRESS}))
    with sqlite3.connect(db.path) as conn:
        for statement in (
            "UPDATE masking_changes SET to_state = 'mask'",
            "DELETE FROM masking_changes",
        ):
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                conn.execute(statement)
    assert len(rows(db)) == 1


def test_pruning_by_age_leaves_the_log(db: Database, log: MaskingLog) -> None:
    log.record(policy(moved={V.ADDRESS}))
    db.prune(activity_days=0, log_days=0, now=10**10)
    assert len(rows(db)) == 1


def test_the_source_is_web_or_file_and_a_web_row_names_who(db: Database, log: MaskingLog) -> None:
    log.record(DEFAULT)
    log.record(policy(moved={V.ADDRESS}), source="web", actor="admin")
    log.record(policy(moved={V.ADDRESS, V.EMAIL}), source="file", actor="ignored")
    assert [r[4:6] for r in rows(db)] == [("web", "admin"), ("file", None)]
    with pytest.raises(ValueError, match="web or file"):
        log.record(DEFAULT, source="cli")


# --- what is a change ---------------------------------------------------------------------------


def test_a_first_start_with_the_defaults_logs_no_row_and_makes_the_snapshot(
    db: Database, log: MaskingLog
) -> None:
    assert log.record(DEFAULT, startup=True)
    assert rows(db) == []
    revision = "SELECT revision FROM masking_snapshot"
    with sqlite3.connect(db.path) as conn:
        assert conn.execute(revision).fetchone() == (1,)
    assert log.record(DEFAULT, startup=True)  # and again: nothing to write
    assert rows(db) == []
    with sqlite3.connect(db.path) as conn:
        assert conn.execute(revision).fetchone() == (1,)


def test_a_first_start_after_an_upgrade_logs_each_entry_already_in_the_file(
    db: Database, log: MaskingLog
) -> None:
    log.record(policy(moved={V.ADDRESS, V.FILE_PATH}), startup=True)
    log.record(policy(moved={V.ADDRESS, V.FILE_PATH}), startup=True)
    assert rows(db) == [("moved", "address", "mask", "show", "file", None, "first,startup")]


def test_a_change_made_while_mcparr_was_off_is_found_at_start(
    db: Database, log: MaskingLog
) -> None:
    log.record(DEFAULT, startup=True)
    log.record(MaskPolicy({"moved": BASE["moved"] | {V.EMAIL}, "other": frozenset()}), startup=True)
    assert rows(db) == [
        ("moved", "email", "mask", "show", "file", None, "startup"),
        ("other", "file_path", "show", "mask", "file", None, "startup"),
    ]


def test_a_file_that_changes_back_and_forth_gives_one_row_for_each_change(
    db: Database, log: MaskingLog
) -> None:
    log.record(DEFAULT)
    shown, hidden = policy(moved={V.FILE_PATH, V.ADDRESS}), DEFAULT
    for current in (shown, shown, hidden, shown, hidden, hidden):
        log.record(current)
    assert [(r[1], r[2], r[3]) for r in rows(db)] == [
        ("address", "mask", "show"),
        ("address", "show", "mask"),
        ("address", "mask", "show"),
        ("address", "show", "mask"),
    ]


def test_an_entry_for_a_service_not_on_the_masker_is_no_change_until_it_moves(
    db: Database, log: MaskingLog
) -> None:
    # resolve() leaves a service that has not moved out of the policy, so a hand edit for it
    # changes nothing that is logged.
    log.record(DEFAULT)
    log.record(DEFAULT)
    assert rows(db) == []
    # A later release moves "legacy": its entry now takes effect, and is logged then.
    moved = MaskPolicy({**BASE, "legacy": frozenset({V.ADDRESS})})
    log.record(moved, startup=True)
    assert rows(db) == [("legacy", "address", "mask", "show", "file", None, "moved,startup")]


def test_a_service_that_moves_with_only_defaults_in_the_file_logs_nothing(
    db: Database, log: MaskingLog
) -> None:
    log = MaskingLog(db, {**CAPABLE, "legacy": KindMasking(frozenset({V.FILE_PATH}), True)})
    log.record(DEFAULT)
    log.record(MaskPolicy({**BASE, "legacy": frozenset({V.FILE_PATH})}), startup=True)
    assert rows(db) == []
    assert db.update_masking(lambda logged: None) is None  # and it is in the snapshot


def test_a_section_that_cannot_be_read_logs_every_kind_it_hides_with_a_note(
    db: Database, log: MaskingLog
) -> None:
    log.record(DEFAULT)
    nothing = MaskPolicy({name: frozenset() for name in BASE})
    log.record(nothing, reports=(Report(Problem.STRUCTURE, 1),))
    assert {(r[0], r[1], r[6]) for r in rows(db)} == {
        ("moved", "file_path", "V1"),
        ("other", "file_path", "V1"),
    }


def test_an_entry_that_is_neither_show_nor_mask_is_noted_for_its_service_only(
    db: Database, log: MaskingLog
) -> None:
    log.record(DEFAULT)
    worse = MaskPolicy({"moved": frozenset(), "other": frozenset()})
    log.record(worse, reports=(Report(Problem.BAD_VALUE, 1, ("moved",), (V.FILE_PATH,)),))
    assert {(r[0], r[6]) for r in rows(db)} == {("moved", "V5"), ("other", None)}


def test_a_logged_kind_the_service_no_longer_offers_is_no_change_and_no_crash(
    db: Database,
) -> None:
    # A release listed display_name for "moved"; a later one does not. The snapshot still names it.
    earlier = {"moved": KindMasking(CAPABLE["moved"].values | {V.DISPLAY_NAME}, True)}
    MaskingLog(db, {**CAPABLE, **earlier}).record(
        MaskPolicy({**BASE, "moved": BASE["moved"] | {V.DISPLAY_NAME}})
    )
    log = MaskingLog(db, CAPABLE)
    assert log.record(DEFAULT)
    assert rows(db) == []
    with sqlite3.connect(db.path) as conn:
        conn.execute('UPDATE masking_snapshot SET policy = \'{"gone": ["address"], "moved": []}\'')
    assert log.record(DEFAULT)
    assert [(r[0], r[1], r[3]) for r in rows(db)] == [("moved", "file_path", "show")]


def test_an_unreadable_section_is_noted_and_v5_lands_on_its_kind_only(
    db: Database,
) -> None:
    log = MaskingLog(db, CAPABLE)
    log.record(policy(moved={V.ADDRESS, V.EMAIL}))
    hidden = MaskPolicy({"moved": frozenset(), "other": BASE["other"]})
    log.record(hidden, reports=(Report(Problem.BAD_VALUE, 1, ("moved",), (V.EMAIL,)),))
    notes = {r[1]: r[6] for r in rows(db) if r[3] == "mask"}
    assert notes == {"address": None, "email": "V5", "file_path": None}
    log.record(policy(moved={V.ADDRESS}))
    log.record(hidden, reports=(Report(Problem.UNREADABLE, 1),))
    assert {r[6] for r in rows(db)[-2:]} == {"V9"}


def test_a_snapshot_that_cannot_be_read_or_names_a_kind_this_release_lacks(
    db: Database, log: MaskingLog
) -> None:
    wide = policy(moved={V.ADDRESS})
    log.record(wide)
    with sqlite3.connect(db.path) as conn:
        conn.execute('UPDATE masking_snapshot SET policy = \'{"moved": ["future_kind"]}\'')
    log.record(wide)  # the unknown kind is left out: nothing known was shown, so both are logged
    assert sorted(r[1] for r in rows(db)[1:]) == ["address", "file_path"]
    for unreadable in ("not json", "[1]", '{"moved": "address"}'):
        with sqlite3.connect(db.path) as conn:
            conn.execute("UPDATE masking_snapshot SET policy = ?", (unreadable,))
        log.record(wide)
        assert db.masking_changes()[0].note == "first"


# --- nothing from the file reaches a row or a line ----------------------------------------------


def test_text_in_the_file_reaches_no_row_and_no_line(
    tmp_path: Path,
    kinds: Mapping[str, KindSchema],
    tools: frozenset[str],
    caplog: pytest.LogCaptureFixture,
    db: Database,
) -> None:
    address, secret = "192.0.2.77", "fake-api-key-0000"
    (tmp_path / "config.yaml").write_text(
        f"# the proxy is at {address}, key {secret}\n"
        f"masking:\n  services:\n    moved:\n      address: {secret}\n      email: show\n"
        f"    {secret}:\n      address: show\n",
        encoding="utf-8",
    )
    runtime = load_runtime(
        tmp_path, kinds=kinds, tools=tools, env={}, create_credentials=True, masking=CAPABLE
    )
    with caplog.at_level(logging.DEBUG, logger="mcparr"):
        MaskingLog(db, CAPABLE).record(
            runtime.policy, reports=runtime.masking_reports, startup=True
        )
    assert [r[:4] for r in rows(db)] == [("moved", "email", "mask", "show")]
    with sqlite3.connect(db.path) as conn:
        everything = " ".join(
            str(v)
            for t in ("masking_changes", "masking_snapshot")
            for r in conn.execute(f"SELECT * FROM {t}")  # noqa: S608
            for v in r
        )
    lines = " ".join(r.getMessage() for r in caplog.records)
    for text in (everything, lines):
        assert address not in text
        assert secret not in text
    assert "masking: moved email mask->show by file (first,startup)" in lines


def test_each_change_is_one_info_line(db: Database, caplog: pytest.LogCaptureFixture) -> None:
    log = MaskingLog(db, CAPABLE)
    log.record(DEFAULT)
    with caplog.at_level(logging.INFO, logger="mcparr.masking"):
        log.record(policy(moved={V.ADDRESS}))
        log.record(policy(moved={V.ADDRESS}))
    assert [r.getMessage() for r in caplog.records] == ["masking: moved address mask->show by file"]


# --- two processes ------------------------------------------------------------------------------


def test_a_change_found_by_two_processes_at_once_is_one_row_each_time_50_times(
    tmp_path: Path,
) -> None:
    for repeat in range(50):
        db_a = Database(tmp_path / f"a{repeat}.db")
        db_b = Database(tmp_path / f"a{repeat}.db")  # a second process: its own connections
        logs = [MaskingLog(db_a, CAPABLE), MaskingLog(db_b, CAPABLE)]
        logs[0].record(DEFAULT)
        wider = policy(moved={V.ADDRESS, V.FILE_PATH})
        barrier = threading.Barrier(2)
        results: list[bool] = []

        def run(
            log: MaskingLog,
            barrier: threading.Barrier = barrier,
            wider: MaskPolicy = wider,
            results: list[bool] = results,
        ) -> None:
            barrier.wait()
            results.append(log.record(wider))

        threads = [threading.Thread(target=run, args=(log,)) for log in logs]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert results == [True, True]
        assert len(db_a.masking_changes()) == 1


def test_a_process_that_read_the_file_before_it_changed_again_logs_nothing(
    db: Database, log: MaskingLog
) -> None:
    log.record(DEFAULT)
    newer = policy(moved={V.ADDRESS})
    assert log.record(newer)
    older = policy(moved={V.EMAIL})
    assert log.record(older, current=lambda: False) is False  # read, then the file changed
    assert [(r[1], r[3]) for r in rows(db)] == [("address", "show")]
    assert log.record(newer, current=lambda: True)  # still the logged one: nothing to do
    assert len(rows(db)) == 1


# --- the reloader -------------------------------------------------------------------------------


class Harness:
    def __init__(
        self, data_dir: Path, kinds: Mapping[str, KindSchema], tools: frozenset[str], db: Database
    ) -> None:
        self.data_dir, self.kinds, self.tools, self.db = data_dir, kinds, tools, db
        self.applied: list[Runtime] = []
        self.seen_before_apply: list[int] = []
        self.health = Health()
        self.write({})
        self.log = MaskingLog(db, CAPABLE)
        self.reloader = Reloader(
            self.load(True),
            self.load,
            self.on_change,
            self.health,
            watch=lambda: watch_candidates(data_dir),
            audit=logged_reload(self.log),
        )

    def load(self, create: bool = False) -> Runtime:
        return load_runtime(
            self.data_dir,
            kinds=self.kinds,
            tools=self.tools,
            env={},
            create_credentials=create,
            masking=CAPABLE,
        )

    def on_change(self, runtime: Runtime) -> None:
        self.seen_before_apply.append(len(self.db.masking_changes()))
        self.applied.append(runtime)

    def write(self, services: object) -> None:
        path = self.data_dir / "config.yaml"
        path.write_text(yaml.safe_dump({"masking": {"services": services}}), encoding="utf-8")
        stat = path.stat()
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000 * len(self.applied)))


@pytest.fixture
def harness(
    tmp_path: Path, kinds: Mapping[str, KindSchema], tools: frozenset[str], db: Database
) -> Harness:
    return Harness(tmp_path, kinds, tools, db)


def test_a_reload_is_logged_before_it_is_served(harness: Harness) -> None:
    harness.log.record(harness.reloader.runtime.policy, startup=True)
    harness.write({"moved": {"address": "show"}})
    assert harness.reloader.check()
    assert harness.seen_before_apply == [1]
    assert rows(harness.db) == [("moved", "address", "mask", "show", "file", None, None)]
    assert harness.reloader.check() is False  # and the same text again says nothing


def test_a_file_edited_again_while_it_was_loaded_is_read_again_and_logged_once(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness.log.record(harness.reloader.runtime.policy, startup=True)
    harness.write({"moved": {"address": "show"}})
    real = harness.load

    def edit_while_loading(create: bool = False) -> Runtime:
        runtime = real(create)
        harness.write({"moved": {"email": "show"}})  # a second edit, after the first was read
        return runtime

    monkeypatch.setattr(harness.reloader, "_load", edit_while_loading)
    assert harness.reloader.check() is False  # the stale reading is not served or logged
    assert rows(harness.db) == []
    monkeypatch.setattr(harness.reloader, "_load", real)
    assert harness.reloader.check()
    assert [r[1] for r in rows(harness.db)] == ["email"]
    assert harness.applied[-1].policy.shown_for("moved") == {V.EMAIL, V.FILE_PATH}


def test_a_log_that_cannot_be_written_holds_a_widening_and_serves_a_narrowing(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness.log.record(harness.reloader.runtime.policy, startup=True)

    def broken(decide: Callable[[dict[str, list[str]] | None], MaskingUpdate | None]) -> None:
        raise DatabaseError("database error: OperationalError SQLITE_BUSY")

    monkeypatch.setattr(harness.db, "update_masking", broken)
    harness.write({"moved": {"address": "show"}})
    assert harness.reloader.check() is False
    assert harness.applied == []
    assert [m.severity for m in harness.health.messages()] == [Severity.ERROR]
    monkeypatch.undo()
    assert harness.reloader.check()  # the next poll tries again, and it is logged then
    assert rows(harness.db)[0][1:4] == ("address", "mask", "show")
    harness.write({})  # now a narrowing, with the log down again
    monkeypatch.setattr(harness.db, "update_masking", broken)
    assert harness.reloader.check()
    assert harness.applied[-1].policy.shown_for("moved") == {V.FILE_PATH}
    monkeypatch.undo()
    assert [r[1:4] for r in rows(harness.db)] == [("address", "mask", "show")]
    harness.reloader.check()  # the log works again: the narrowing is logged at the next poll
    assert [r[1:4] for r in rows(harness.db)] == [
        ("address", "mask", "show"),
        ("address", "show", "mask"),
    ]
    harness.reloader.check()
    assert len(rows(harness.db)) == 2


def _widen_and_break(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    harness.log.record(harness.reloader.runtime.policy, startup=True)

    def broken(decide: Callable[[dict[str, list[str]] | None], MaskingUpdate | None]) -> None:
        raise DatabaseError("database error: OperationalError SQLITE_BUSY")

    monkeypatch.setattr(harness.db, "update_masking", broken)
    harness.write({"moved": {"address": "show"}})


def test_a_widening_that_is_held_back_warns_and_sets_health_once_not_at_every_poll(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _widen_and_break(harness, monkeypatch)
    sets: list[str] = []
    real_set = harness.health.set

    def counting_set(key: str, severity: Severity, message: str) -> None:
        sets.append(message)
        real_set(key, severity, message)

    monkeypatch.setattr(harness.health, "set", counting_set)
    with caplog.at_level(logging.WARNING):
        results = [harness.reloader.check() for _ in range(6)]
    assert results == [False] * 6
    assert harness.applied == []
    assert len(sets) == 1
    assert len([r for r in caplog.records if r.levelno >= logging.WARNING]) == 1
    monkeypatch.undo()
    assert harness.reloader.check()  # still retried each poll, and served once it is logged
    assert harness.health.messages() == []
    assert len(rows(harness.db)) == 1


def test_the_same_reason_is_said_again_after_a_policy_was_served(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    working = harness.db.update_masking
    _widen_and_break(harness, monkeypatch)
    failing = harness.db.update_masking
    assert not harness.reloader.check()
    monkeypatch.setattr(harness.db, "update_masking", working)
    assert harness.reloader.check()
    assert harness.health.messages() == []
    monkeypatch.setattr(harness.db, "update_masking", failing)
    harness.write({"moved": {"address": "show", "email": "show"}})
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert not harness.reloader.check()
        assert not harness.reloader.check()
    assert len(harness.health.messages()) == 1
    assert len([r for r in caplog.records if r.levelno >= logging.WARNING]) == 1


def test_a_held_widening_that_fails_for_another_reason_is_said_again(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _widen_and_break(harness, monkeypatch)
    with caplog.at_level(logging.WARNING):
        harness.reloader.check()

        def other(decide: object) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(harness.db, "update_masking", other)
        harness.reloader.check()
    assert len([r for r in caplog.records if r.levelno >= logging.WARNING]) == 2


def test_an_apply_that_fails_after_the_log_was_written_is_tried_again_at_the_next_poll(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    harness.log.record(harness.reloader.runtime.policy, startup=True)
    real = harness.on_change
    failures = [RuntimeError("boom"), RuntimeError("boom")]

    def flaky(runtime: Runtime) -> None:
        if failures:
            raise failures.pop()
        real(runtime)

    harness.reloader._on_change = flaky
    harness.write({"moved": {"address": "show"}})
    with caplog.at_level(logging.WARNING):
        assert harness.reloader.check() is False
        assert len(rows(harness.db)) == 1  # logged before it was served
        assert harness.reloader.check() is False  # the same failure again
        assert len([r for r in caplog.records if "not applied" in r.getMessage()]) == 2
        assert len([r for r in caplog.records if "not reloaded" in r.getMessage()]) == 1
        assert harness.applied == []
        assert harness.reloader.check()  # the next poll serves it, without a second row
    assert harness.applied[-1].policy.shown_for("moved") == {V.ADDRESS, V.FILE_PATH}
    assert len(rows(harness.db)) == 1
    assert harness.health.messages() == []


@pytest.mark.anyio
async def test_a_reload_loads_and_logs_in_a_worker_thread_and_serves_on_the_loop(
    harness: Harness,
) -> None:
    loop_thread = threading.get_ident()
    seen: dict[str, int] = {}
    inner = harness.reloader._audit
    assert inner is not None

    def audit(runtime: Runtime, unchanged: Callable[[], bool]) -> bool:
        seen["audit"] = threading.get_ident()
        return inner(runtime, unchanged)

    real_on_change = harness.on_change

    def on_change(runtime: Runtime) -> None:
        seen["serve"] = threading.get_ident()
        real_on_change(runtime)

    harness.reloader._audit = audit
    harness.reloader._on_change = on_change
    harness.log.record(harness.reloader.runtime.policy, startup=True)
    harness.write({"moved": {"address": "show"}})
    async with anyio.create_task_group() as group:
        group.start_soon(harness.reloader.run, 0.01)
        with anyio.fail_after(10):
            while not harness.applied:
                await anyio.sleep(0.01)
        group.cancel_scope.cancel()
    assert seen["audit"] != loop_thread
    assert seen["serve"] == loop_thread
    assert harness.seen_before_apply == [1]  # logged first, then served


@pytest.mark.timing
@pytest.mark.anyio
async def test_a_locked_database_holds_up_a_widening_but_not_the_requests(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("mcparr.db.BUSY_TIMEOUT_MS", 1500)
    harness.log.record(harness.reloader.runtime.policy, startup=True)
    lock = sqlite3.connect(harness.db.path, isolation_level=None)
    lock.execute("BEGIN IMMEDIATE")  # another process holds the write lock
    harness.write({"moved": {"address": "show"}})
    answered: list[float] = []
    worst = 0.0

    async def requests() -> None:
        nonlocal worst
        last = time.monotonic()
        while True:
            await anyio.sleep(0.01)  # a request answered on the loop
            now = time.monotonic()
            worst = max(worst, now - last)
            last = now
            answered.append(now)

    async with anyio.create_task_group() as group:
        group.start_soon(requests)
        group.start_soon(harness.reloader.run, 0.01)
        await anyio.sleep(2.2)  # more than one full wait on the lock
        assert harness.applied == []  # the widening is held back, not served unlogged
        assert [m.severity for m in harness.health.messages()] == [Severity.ERROR]
        lock.execute("ROLLBACK")
        lock.close()
        with anyio.fail_after(10):
            while not harness.applied:
                await anyio.sleep(0.01)
        group.cancel_scope.cancel()
    assert len(answered) > 100
    assert worst < 0.5  # the loop never waited the 1.5 seconds the lock held the thread
    assert harness.seen_before_apply == [1]
    assert len(rows(harness.db)) == 1


# --- start --------------------------------------------------------------------------------------


def test_a_start_logs_what_changed_while_mcparr_was_off(harness: Harness, log: MaskingLog) -> None:
    config = harness.data_dir / "config.yaml"
    log.record(harness.reloader.runtime.policy, startup=True)
    harness.write({"moved": {"user_name": "show"}})
    before = fingerprint(config)
    runtime = harness.load()
    started, logged = record_start(log, runtime, before, harness.load, config, harness.health)
    assert (started is runtime, logged) == (True, True)
    assert rows(harness.db) == [("moved", "user_name", "mask", "show", "file", None, "startup")]


def test_a_start_reads_again_if_the_file_changes_while_it_is_logged_and_gives_up_after_three(
    harness: Harness, log: MaskingLog, caplog: pytest.LogCaptureFixture
) -> None:
    config = harness.data_dir / "config.yaml"
    before = fingerprint(config)
    harness.write({"moved": {"address": "show"}})
    loads: list[int] = []

    def reload() -> Runtime:
        loads.append(1)
        return harness.load()

    runtime, logged = record_start(log, harness.load(), before, reload, config, harness.health)
    assert logged
    assert (len(loads), rows(harness.db)) == (
        1,
        [("moved", "address", "mask", "show", "file", None, "first,startup")],
    )
    assert runtime.policy.shown_for("moved") >= {V.ADDRESS}

    class Moving(MaskingLog):
        def record(self, *args: object, **kwargs: object) -> bool:
            return False

    with caplog.at_level(logging.WARNING, logger="mcparr.cli"):
        served, logged = record_start(
            Moving(harness.db, CAPABLE), runtime, before, reload, config, harness.health
        )
    assert len(loads) == 4
    assert "kept changing" in caplog.text
    assert not logged
    assert served.policy.shown_for("moved") == frozenset()  # strictest, not the last reading
    assert [m.severity for m in harness.health.messages()] == [Severity.ERROR]


# --- the cap ------------------------------------------------------------------------------------


def _fill(db: Database, count: int) -> None:
    with sqlite3.connect(db.path) as conn:
        conn.executemany(
            "INSERT INTO masking_changes (time, service, kind, from_state, to_state, source)"
            " VALUES (1, 'old', 'address', 'mask', 'show', 'file')",
            [() for _ in range(count)],
        )


def test_a_full_log_drops_its_oldest_rows_and_keeps_the_newest_change(
    db: Database, log: MaskingLog, caplog: pytest.LogCaptureFixture
) -> None:
    log.record(DEFAULT)
    _fill(db, MAX_MASKING_ROWS - 1)
    with caplog.at_level(logging.INFO, logger="mcparr.masking"):
        log.record(policy(moved={V.ADDRESS, V.EMAIL}))  # two rows: one over the limit
        log.record(DEFAULT)  # two more
    assert len(db.masking_changes(limit=10**6)) == MAX_MASKING_ROWS
    newest = db.masking_changes(limit=4)
    assert [(c.kind, c.to_state) for c in newest] == [
        ("email", "mask"),
        ("address", "mask"),
        ("email", "show"),
        ("address", "show"),
    ]
    with sqlite3.connect(db.path) as conn:
        (oldest,) = conn.execute("SELECT MIN(id) FROM masking_changes").fetchone()
    assert oldest == 4  # 50,003 rows were written, so the first three went
    assert len([r for r in caplog.records if r.levelno == logging.INFO]) == 4
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


def _small_log(db: Database, monkeypatch: pytest.MonkeyPatch, limit: int = 5) -> MaskingLog:
    monkeypatch.setattr("mcparr.db.MAX_MASKING_ROWS", limit)
    return MaskingLog(db, CAPABLE, clock=lambda: 1000.0)


def _refused(db: Database) -> None:
    with sqlite3.connect(db.path) as conn:
        for statement in (
            "UPDATE masking_changes SET to_state = 'mask'",
            "DELETE FROM masking_changes",
            "DELETE FROM masking_changes WHERE id = (SELECT MAX(id) FROM masking_changes)",
            "DELETE FROM masking_changes WHERE id = (SELECT MIN(id) FROM masking_changes)",
        ):
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                conn.execute(statement)
        assert conn.execute("SELECT 1 FROM meta WHERE key = 'masking_trim_to'").fetchone() is None


def test_the_table_still_refuses_update_and_delete_after_it_trimmed(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = _small_log(db, monkeypatch)
    for step in range(8):
        log.record(policy(moved={V.ADDRESS}) if step % 2 == 0 else DEFAULT)
    assert len(rows(db)) == 5
    _refused(db)


def test_an_old_database_whose_trigger_refuses_every_delete_trims_after_opening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "mcparr.db"
    Database(path)
    with sqlite3.connect(path) as conn:  # the trigger as the first release made it
        conn.execute("DROP TRIGGER masking_changes_no_delete")
        conn.execute(
            "CREATE TRIGGER masking_changes_no_delete BEFORE DELETE ON masking_changes"
            " BEGIN SELECT RAISE(ABORT, 'masking_changes is append-only'); END"
        )
    db = Database(path)
    log = _small_log(db, monkeypatch)
    for step in range(8):
        log.record(policy(moved={V.ADDRESS}) if step % 2 == 0 else DEFAULT)
    assert len(rows(db)) == 5
    _refused(db)


_CRASH = """
import os, sys
import mcparr.db as db
db.MAX_MASKING_ROWS = 5
db._end_trim = lambda conn: os._exit(9)  # dies after the delete, before the commit
change = db.MaskingChange(1.0, "moved", "address", "mask", "show", "file", None, None)
database = db.Database(sys.argv[1])
database.update_masking(lambda logged: db.MaskingUpdate({"moved": ["address"]}, [change] * 3))
"""


def test_a_crash_in_the_middle_of_a_trim_loses_the_whole_write_and_keeps_the_guard(
    db: Database,
) -> None:
    _fill(db, 4)
    result = subprocess.run(
        [sys.executable, "-I", "-c", _CRASH, str(db.path)], timeout=60, check=False
    )
    assert result.returncode == 9
    assert len(db.masking_changes(limit=100)) == 4  # no row added, none trimmed
    with sqlite3.connect(db.path) as conn:
        (policy_row,) = conn.execute("SELECT COUNT(*) FROM masking_snapshot").fetchone()
    assert policy_row == 0  # the logged policy did not move either
    _refused(db)


_WRITER = """
import sys
import mcparr.db as db
db.MAX_MASKING_ROWS = 20
who = sys.argv[2]
database = db.Database(sys.argv[1])
for step in range(150):
    change = db.MaskingChange(1.0, who, "address", "mask", "show", "file", None, str(step))
    database.update_masking(lambda logged: db.MaskingUpdate({"moved": [who, str(step)]}, [change]))
"""


def test_two_processes_writing_keep_the_newest_rows_and_the_guard(db: Database) -> None:
    procs = [
        subprocess.Popen([sys.executable, "-I", "-c", _WRITER, str(db.path), who])
        for who in ("a", "b")
    ]
    assert [p.wait(timeout=120) for p in procs] == [0, 0]
    with sqlite3.connect(db.path) as conn:
        found = conn.execute("SELECT id, service, note FROM masking_changes ORDER BY id").fetchall()
    assert len(found) == 20
    assert [r[0] for r in found] == list(range(281, 301))  # the newest 20 of the 300 writes
    for who in ("a", "b"):
        own = [int(note) for _, service, note in found if service == who]
        assert own == sorted(own)
    _refused(db)


# --- the log export -----------------------------------------------------------------------------


@pytest.mark.anyio
async def test_a_change_goes_out_by_the_log_export_with_none_of_the_files_text(
    tmp_path: Path,
    kinds: Mapping[str, KindSchema],
    tools: frozenset[str],
    db: Database,
) -> None:
    import anyio
    from syslog_collector import tcp_collector, until
    from test_logexport_export import dest, start

    from mcparr.applog import configure_logging

    address, secret = "192.0.2.77", "fake-api-key-0000"
    (tmp_path / "config.yaml").write_text(
        f"# the proxy is at {address}, key {secret}\n"
        f"masking:\n  services:\n    moved:\n      address: show\n      email: {secret}\n"
        f"    {secret}:\n      address: {address}\n",
        encoding="utf-8",
    )
    runtime = load_runtime(
        tmp_path, kinds=kinds, tools=tools, env={}, create_credentials=True, masking=CAPABLE
    )
    configure_logging(db, process="server", level="info", stdio=False)
    async with tcp_collector() as collected, anyio.create_task_group() as group:
        running = await start(group, db, [dest(collected.port)], Health())
        await until(lambda: db.export_cursors("collector") != {})
        MaskingLog(db, CAPABLE).record(
            runtime.policy, reports=runtime.masking_reports, startup=True
        )
        await until(lambda: any(b"masking: moved address" in line for line in collected.lines()))
        running.scope.cancel()
    sent = b" ".join(collected.lines()).decode()
    assert "masking: moved address mask->show by file (first,startup)" in sent
    assert address not in sent
    assert secret not in sent


def test_a_change_applied_inside_the_log_is_not_logged_if_applying_fails(
    db: Database, log: MaskingLog
) -> None:
    def broken() -> None:
        raise OSError("disk full")

    with pytest.raises(OSError, match="disk full"):
        log.record(policy(moved={ValueKind.ADDRESS}), source="web", actor="a", apply=broken)
    assert rows(db) == []
    ran: list[bool] = []
    assert log.record(
        policy(moved={ValueKind.ADDRESS}), source="web", actor="a", apply=lambda: ran.append(True)
    )
    assert ran == [True]
    assert len(rows(db)) == 1


# --- a start that cannot log -------------------------------------------------------------------


def served_after_a_failed_start(harness: Harness, runtime: Runtime, logged: bool) -> None:
    """The runtime is held back and the reloader reads the file again at its next poll, which logs
    it, serves it and clears the health message."""
    assert not logged
    assert runtime.policy.shown_for("moved") == frozenset()
    assert [m.severity for m in harness.health.messages()] == [Severity.ERROR]
    reloader = Reloader(
        runtime,
        harness.load,
        harness.on_change,
        harness.health,
        watch=lambda: watch_candidates(harness.data_dir),
        audit=logged_reload(harness.log),
    )
    reloader.retry()
    assert reloader.check()
    assert harness.applied[-1].policy.shown_for("moved") == {V.ADDRESS, V.FILE_PATH}
    assert harness.health.messages() == []
    assert [r[1:4] for r in rows(harness.db)] == [("address", "mask", "show")]


def test_a_start_that_cannot_write_the_log_serves_the_strictest_and_tries_again(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = harness.data_dir / "config.yaml"
    harness.write({"moved": {"address": "show"}})
    before = fingerprint(config)

    def broken(decide: object) -> None:
        raise DatabaseError("database error: OperationalError SQLITE_READONLY")

    with monkeypatch.context() as patch:
        patch.setattr(harness.db, "update_masking", broken)
        runtime, logged = record_start(
            harness.log, harness.load(), before, harness.load, config, harness.health
        )
    served_after_a_failed_start(harness, runtime, logged)


def test_a_start_whose_file_keeps_changing_serves_the_strictest_and_tries_again(
    harness: Harness,
) -> None:
    config = harness.data_dir / "config.yaml"
    harness.write({"moved": {"address": "show"}})
    stale = fingerprint(config)
    harness.write({"moved": {"address": "show", "email": "mask"}})  # not what was read

    class Moving(MaskingLog):
        def record(self, *args: object, **kwargs: object) -> bool:
            return False

    runtime, logged = record_start(
        Moving(harness.db, CAPABLE),
        harness.load(),
        stale,
        harness.load,
        config,
        harness.health,
    )
    served_after_a_failed_start(harness, runtime, logged)


def test_a_start_while_another_process_holds_the_database_serves_the_strictest(
    harness: Harness,
) -> None:
    config = harness.data_dir / "config.yaml"
    harness.write({"moved": {"address": "show"}})
    before = fingerprint(config)
    holder = subprocess.Popen(
        [
            sys.executable,
            "-I",
            "-c",
            "import sqlite3, sys\n"
            "c = sqlite3.connect(sys.argv[1], isolation_level=None)\n"
            "c.execute('BEGIN IMMEDIATE')\n"
            "print('held', flush=True)\n"
            "sys.stdin.readline()\n",
            str(harness.db.path),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "held"
        runtime, logged = record_start(
            harness.log, harness.load(), before, harness.load, config, harness.health
        )
    finally:
        assert holder.stdin is not None
        holder.stdin.write("\n")
        holder.stdin.flush()
        holder.wait(timeout=30)
    served_after_a_failed_start(harness, runtime, logged)


# --- what a note means --------------------------------------------------------------------------


def test_a_change_a_person_made_on_the_page_has_no_note_about_how_the_file_was_found(
    db: Database,
) -> None:
    log = MaskingLog(db, CAPABLE)
    log.record(policy(moved={V.ADDRESS}), source="web", actor="admin", startup=True)
    log.record(MaskPolicy({**BASE, "legacy": frozenset({V.ADDRESS})}), source="web", actor="admin")
    assert [r[6] for r in rows(db)] == [None, None, None]


def test_every_note_a_row_can_carry_has_a_meaning() -> None:
    assert set(NOTE_MEANINGS) == {"first", "moved", "startup", "V1", "V5", "V9"}

"""The shared database: WAL across processes, activity, logs, login rejections (R1), bindings."""

import os
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from mcparr.db import MAX_LOG_LABEL, ActivityEntry, Database, DatabaseError


@pytest.fixture
def db(tmp_path: Path) -> Database:
    return Database(tmp_path / "mcparr.db")


def test_database_is_private_and_in_wal_mode(db: Database) -> None:
    assert stat.S_IMODE(db.path.stat().st_mode) == 0o600
    conn = sqlite3.connect(db.path)
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    finally:
        conn.close()


def test_reopening_keeps_data(db: Database) -> None:
    db.add_log(time=1.0, level="info", logger="mcparr", process="server", message="hello")
    again = Database(db.path)
    assert [r.message for r in again.logs_after()] == ["hello"]


def test_unknown_schema_version_is_refused(db: Database) -> None:
    conn = sqlite3.connect(db.path)
    conn.execute("UPDATE meta SET value = '99' WHERE key = 'schema_version'")
    conn.commit()
    conn.close()
    with pytest.raises(DatabaseError, match="schema version is not supported"):
        Database(db.path)


def test_unopenable_database_is_refused(tmp_path: Path) -> None:
    with pytest.raises(DatabaseError, match="cannot be opened"):
        Database(tmp_path / "missing-dir" / "mcparr.db")


def test_activity(db: Database) -> None:
    entry = ActivityEntry(10.0, "claude", "fakearr_queue", "main", '{"limit": 5}', "ok", 12, 340)
    db.add_activity(entry)
    db.add_activity(ActivityEntry(11.0, "claude", "stack_health", None, "{}", "ok", 3, 20))
    assert db.recent_activity(limit=1)[0].tool == "stack_health"
    assert db.recent_activity()[1] == entry


def test_logs_after_reads_in_order(db: Database) -> None:
    for i in range(5):
        db.add_log(time=float(i), level="info", logger="mcparr", process="p", message=f"m{i}")
    first = db.logs_after(limit=2)
    assert [r.message for r in first] == ["m0", "m1"]
    assert [r.message for r in db.logs_after(first[-1].id)] == ["m2", "m3", "m4"]


def test_login_rejection_is_keyed_by_its_hmac_whatever_the_instance_is_called(
    db: Database,
) -> None:
    assert not db.is_login_rejected("hmac-a")
    db.record_login_rejection("qbt", "hmac-a")
    assert db.is_login_rejected("hmac-a")
    assert not db.is_login_rejected("hmac-b")
    # Recorded under any name.
    db.record_login_rejection("renamed", "hmac-c")
    assert db.is_login_rejected("hmac-c")
    # A second rejected credential (one tried with Test) does not free the first (R1).
    db.record_login_rejection("qbt", "hmac-b")
    assert db.is_login_rejected("hmac-a")
    assert db.is_login_rejected("hmac-b")
    db.record_login_rejection("qbt", "hmac-a")
    assert db.is_login_rejected("hmac-a")


def test_clearing_a_rejection_frees_that_credential_under_every_name(db: Database) -> None:
    assert db.login_rejection_mark() == 0
    db.record_login_rejection("qbt", "hmac-a")
    db.record_login_rejection("renamed", "hmac-a")
    db.record_login_rejection("qbt", "hmac-b")
    assert db.clear_login_rejection("hmac-a", db.login_rejection_mark())
    assert not db.is_login_rejected("hmac-a")
    assert not db.clear_login_rejection("hmac-a", db.login_rejection_mark())
    # Only that credential: another rejected one stays withheld (R1).
    assert db.is_login_rejected("hmac-b")


def test_a_clear_spares_rejections_stored_after_its_mark(db: Database) -> None:
    # #46: a retry clears only what was stored before its password was checked. A rejection
    # stored again over the same row gets a new mark, and the mark never goes back, also once
    # every row is cleared.
    db.record_login_rejection("qbt", "hmac-a")
    mark = db.login_rejection_mark()
    db.record_login_rejection("qbt", "hmac-a")
    assert not db.clear_login_rejection("hmac-a", mark)
    assert db.is_login_rejected("hmac-a")
    assert db.clear_login_rejection("hmac-a", db.login_rejection_mark())
    late = db.login_rejection_mark()
    db.record_login_rejection("qbt", "hmac-a")
    assert db.login_rejection_mark() > late
    assert not db.clear_login_rejection("hmac-a", late)
    assert db.is_login_rejected("hmac-a")


def test_a_rejection_counter_that_is_not_a_number_is_a_database_error(db: Database) -> None:
    db.record_login_rejection("qbt", "hmac-a")
    conn = sqlite3.connect(db.path)
    conn.execute("UPDATE meta SET value = 'x' WHERE key = 'login_rejection_seq'")
    conn.commit()
    conn.close()
    with pytest.raises(DatabaseError, match="counter is not a number"):
        db.record_login_rejection("qbt", "hmac-b")
    assert not db.is_login_rejected("hmac-b")


def test_a_schema_2_database_gains_the_rejection_mark(tmp_path: Path) -> None:
    path = tmp_path / "mcparr.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        "PRAGMA journal_mode=WAL;"
        "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
        "INSERT INTO meta VALUES ('schema_version', '2');"
        "CREATE TABLE login_rejections (instance TEXT NOT NULL, credential_hmac TEXT NOT NULL,"
        " time REAL NOT NULL, PRIMARY KEY (instance, credential_hmac));"
        "INSERT INTO login_rejections VALUES ('qbt', 'hmac-a', 1.0);"
    )
    conn.commit()
    conn.close()
    db = Database(path)
    Database(path)  # opened again: the column is added once
    assert db.is_login_rejected("hmac-a")
    # A row from before the mark counts as stored before any retry.
    assert db.clear_login_rejection("hmac-a", db.login_rejection_mark())
    assert not db.is_login_rejected("hmac-a")


def test_a_schema_1_database_keeps_its_rejections(tmp_path: Path) -> None:
    path = tmp_path / "mcparr.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        "PRAGMA journal_mode=WAL;"
        "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
        "INSERT INTO meta VALUES ('schema_version', '1');"
        "CREATE TABLE login_rejections (instance TEXT PRIMARY KEY,"
        " credential_hmac TEXT NOT NULL, time REAL NOT NULL);"
        "INSERT INTO login_rejections VALUES ('qbt', 'hmac-a', 1.0);"
    )
    conn.commit()
    conn.close()
    db = Database(path)
    assert db.is_login_rejected("hmac-a")
    db.record_login_rejection("qbt", "hmac-b")
    assert db.is_login_rejected("hmac-a")
    assert db.is_login_rejected("hmac-b")
    # Opened again, it is schema 2 and is not migrated twice.
    again = Database(path)
    assert again.is_login_rejected("hmac-a")
    conn = sqlite3.connect(path)
    version = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    conn.close()
    assert version == ("2",)
    assert "login_rejections_1" not in tables


def test_a_rejection_recorded_by_one_process_is_seen_by_another(db: Database) -> None:
    code = (
        "import sys; from pathlib import Path; from mcparr.db import Database;"
        "Database(Path(sys.argv[1])).record_login_rejection('qbt', 'hmac-a')"
    )
    subprocess.run([sys.executable, "-c", code, str(db.path)], check=True, timeout=60)
    assert db.is_login_rejected("hmac-a")


def test_several_processes_write_at_once(db: Database) -> None:
    code = (
        "import sys; from pathlib import Path; from mcparr.db import Database;"
        "d = Database(Path(sys.argv[1]));"
        "[d.add_log(time=float(i), level='info', logger='x', process=sys.argv[2], message=str(i))"
        " for i in range(50)]"
    )
    procs = [
        subprocess.Popen([sys.executable, "-c", code, str(db.path), f"p{n}"]) for n in range(6)
    ]
    assert all(proc.wait(timeout=120) == 0 for proc in procs)
    assert len(db.logs_after(limit=10_000)) == 300


def test_a_login_lease_has_one_holder_per_credential_until_released_or_expired(
    db: Database,
) -> None:
    # #286: one login with a credential in flight at a time, across processes.
    assert db.take_login_lease("hmac-a", "p1", now=100.0, seconds=60)
    assert not db.take_login_lease("hmac-a", "p2", now=159.0, seconds=60)
    assert db.take_login_lease("hmac-b", "p2", now=100.0, seconds=60)
    # Its own holder renews it.
    assert db.take_login_lease("hmac-a", "p1", now=110.0, seconds=60)
    assert not db.take_login_lease("hmac-a", "p2", now=169.0, seconds=60)
    # Only its holder releases it.
    db.release_login_lease("hmac-a", "p2")
    assert not db.take_login_lease("hmac-a", "p2", now=120.0, seconds=60)
    db.release_login_lease("hmac-a", "p1")
    assert db.take_login_lease("hmac-a", "p2", now=120.0, seconds=60)
    # A holder that never releases it (a crash) holds it only until it expires.
    assert not db.take_login_lease("hmac-a", "p3", now=179.9, seconds=60)
    assert db.take_login_lease("hmac-a", "p3", now=180.0, seconds=60)


def test_a_database_from_an_earlier_release_gains_the_login_leases(tmp_path: Path) -> None:
    Database(tmp_path / "mcparr.db")
    with sqlite3.connect(tmp_path / "mcparr.db") as conn:
        conn.execute("DROP TABLE login_leases")
    db = Database(tmp_path / "mcparr.db")
    assert db.take_login_lease("hmac-a", "p1", now=100.0, seconds=60)
    with sqlite3.connect(tmp_path / "mcparr.db") as conn:
        version = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    # No new schema version: a release before this one still opens the database.
    assert version == ("2",)


def test_bindings(db: Database) -> None:
    assert not db.is_bound("stored:main.api_key", "http://192.0.2.10:8989")
    db.confirm_binding("stored:main.api_key", "http://192.0.2.10:8989")
    db.confirm_binding("stored:main.api_key", "http://192.0.2.10:8989")
    assert db.is_bound("stored:main.api_key", "http://192.0.2.10:8989")
    assert not db.is_bound("stored:main.api_key", "http://192.0.2.11:8989")
    db.remove_bindings("stored:main.api_key")
    assert not db.is_bound("stored:main.api_key", "http://192.0.2.10:8989")


def test_prune_by_retention(db: Database) -> None:
    day = 86400.0
    now = 100 * day
    db.add_activity(ActivityEntry(now - 31 * day, "c", "t", None, "{}", "ok", 1, 1))
    db.add_activity(ActivityEntry(now - 29 * day, "c", "t", None, "{}", "ok", 1, 1))
    db.add_log(time=now - 15 * day, level="info", logger="x", process="p", message="old")
    db.add_log(time=now - 13 * day, level="info", logger="x", process="p", message="new")
    db.prune(activity_days=30, log_days=14, now=now)
    assert [e.time for e in db.recent_activity()] == [now - 29 * day]
    assert [r.message for r in db.logs_after()] == ["new"]


def test_retention_prunes_the_transport_and_address_with_their_row(db: Database) -> None:
    # #324: the client address is kept only as long as the Activity row it belongs to.
    day = 86400.0
    now = 100 * day
    for at, address in [(now - 31 * day, "192.0.2.31"), (now - 29 * day, "192.0.2.29")]:
        entry = ActivityEntry(at, "c", "t", None, "{}", "ok", 1, 1, "http", address)
        db.add_activity(entry)
    db.prune(activity_days=30, log_days=14, now=now)
    with sqlite3.connect(db.path) as conn:
        rows = conn.execute("SELECT transport, address FROM activity").fetchall()
    assert rows == [("http", "192.0.2.29")]


def test_an_activity_database_from_before_324_gains_transport_and_address(
    tmp_path: Path,
) -> None:
    path = tmp_path / "mcparr.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        "PRAGMA journal_mode=WAL;"
        "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
        "INSERT INTO meta VALUES ('schema_version', '2');"
        "CREATE TABLE activity (id INTEGER PRIMARY KEY AUTOINCREMENT, time REAL NOT NULL,"
        " client TEXT NOT NULL, tool TEXT NOT NULL, instance TEXT, arguments TEXT NOT NULL,"
        " outcome TEXT NOT NULL, duration_ms INTEGER NOT NULL, result_bytes INTEGER NOT NULL);"
        "INSERT INTO activity (time, client, tool, instance, arguments, outcome, duration_ms,"
        " result_bytes) VALUES (1.0, 'claude', 'stack_health', NULL, '{}', 'ok', 3, 20);"
    )
    conn.commit()
    conn.close()
    db = Database(path)
    Database(path)  # opened again: the columns are added once
    [old] = db.recent_activity()
    assert (old.tool, old.transport, old.address) == ("stack_health", None, None)
    db.add_activity(ActivityEntry(2.0, "c", "t", None, "{}", "ok", 1, 1, "stdio", None))
    db.add_activity(ActivityEntry(3.0, "c", "t", None, "{}", "ok", 1, 1, "http", "192.0.2.7"))
    [http, stdio, _] = db.activity_page()
    assert (http.entry.transport, http.entry.address) == ("http", "192.0.2.7")
    assert (stdio.entry.transport, stdio.entry.address) == ("stdio", None)
    # An older release names its columns when it writes, so its rows read as unknown too.
    with sqlite3.connect(path) as conn:
        conn.execute(
            "INSERT INTO activity (time, client, tool, instance, arguments, outcome, duration_ms,"
            " result_bytes) VALUES (4.0, 'claude', 'stack_find', NULL, '{}', 'ok', 3, 20)"
        )
        version = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    assert (db.recent_activity()[0].transport, db.recent_activity()[0].address) == (None, None)
    assert version == ("2",)


def _insert_twice(db: Database) -> None:
    with db._connect() as conn:
        conn.execute("INSERT INTO meta (key, value) VALUES ('x', '1')")
        conn.execute("INSERT INTO meta (key, value) VALUES ('x', '2')")


def test_failed_transaction_is_rolled_back(db: Database) -> None:
    with pytest.raises(DatabaseError, match="IntegrityError"):
        _insert_twice(db)
    conn = sqlite3.connect(db.path)
    try:
        assert conn.execute("SELECT value FROM meta WHERE key = 'x'").fetchone() is None
    finally:
        conn.close()


def test_a_filesystem_without_wal_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_connect = sqlite3.connect

    class NoWal:
        def __init__(self, conn: sqlite3.Connection) -> None:
            self._conn = conn

        def execute(self, sql: str) -> object:
            if sql.startswith("PRAGMA journal_mode"):
                return self._conn.execute("PRAGMA journal_mode=DELETE")
            return self._conn.execute(sql)

        def close(self) -> None:
            self._conn.close()

    def connect(*args: Any, **kwargs: Any) -> object:
        return NoWal(real_connect(*args, **kwargs))

    monkeypatch.setattr(sqlite3, "connect", connect)
    with pytest.raises(DatabaseError, match="cannot use WAL"):
        Database(tmp_path / "mcparr.db")


def test_a_foreign_sqlite_file_is_a_database_error(tmp_path: Path) -> None:
    path = tmp_path / "mcparr.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE meta (k TEXT)")
    conn.commit()
    conn.close()
    with pytest.raises(DatabaseError, match="OperationalError"):
        Database(path)


def test_a_corrupt_database_is_a_database_error(tmp_path: Path) -> None:
    path = tmp_path / "mcparr.db"
    Database(path).add_log(time=1.0, level="INFO", logger="a", process="p", message="m" * 5000)
    for suffix in ("-wal", "-shm"):
        (tmp_path / f"mcparr.db{suffix}").unlink(missing_ok=True)
    data = bytearray(path.read_bytes())
    data[100:4096] = b"\xff" * (4096 - 100)
    path.write_bytes(bytes(data))
    with pytest.raises(DatabaseError):
        Database(path).logs_after()


def test_a_lock_held_too_long_is_a_database_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = Database(tmp_path / "mcparr.db")
    monkeypatch.setattr("mcparr.db.BUSY_TIMEOUT_MS", 50)
    holder = sqlite3.connect(db.path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(DatabaseError, match="SQLITE_BUSY"):
            db.add_log(time=1.0, level="INFO", logger="a", process="p", message="m")
    finally:
        holder.execute("ROLLBACK")
        holder.close()


@pytest.mark.parametrize("kind", ["fifo", "fifo-link", "directory", "device"])
def test_a_database_path_that_is_not_a_file_is_refused_without_blocking(
    tmp_path: Path, kind: str
) -> None:
    path = tmp_path / "mcparr.db"
    if kind == "fifo":
        os.mkfifo(path)
    elif kind == "fifo-link":
        os.mkfifo(tmp_path / "fifo")
        os.symlink(tmp_path / "fifo", path)
    elif kind == "directory":
        path.mkdir()
    else:
        os.symlink("/dev/null", path)
    with pytest.raises(DatabaseError):
        Database(path)


def test_a_foreign_schema_version_is_refused_without_echoing_it(tmp_path: Path) -> None:
    path = tmp_path / "mcparr.db"
    Database(path)
    conn = sqlite3.connect(path)
    conn.execute("UPDATE meta SET value = 'fake-secret-0000' WHERE key = 'schema_version'")
    conn.commit()
    conn.close()
    with pytest.raises(DatabaseError, match="schema version is not supported") as caught:
        Database(path)
    assert "fake-secret-0000" not in str(caught.value)


def test_sessions_are_kept_and_pruned(tmp_path: Path) -> None:
    db = Database(tmp_path / "mcparr.db")
    db.add_session("h1", "c1", 100.0)
    db.add_session("h2", "c2", 100.0)
    db.touch_session("h2", 500.0)
    session = db.session("h1")
    assert session is not None
    assert (session.csrf, session.created_at, session.last_seen) == ("c1", 100.0, 100.0)
    assert "c1" not in repr(session)
    db.prune_sessions(now=600.0, idle_seconds=200.0, max_age_seconds=10_000.0)
    assert db.session("h1") is None
    assert db.session("h2") is not None
    db.prune_sessions(now=600.0, idle_seconds=10_000.0, max_age_seconds=400.0)
    assert db.session("h2") is None
    db.add_session("h3", "c3", 1.0)
    db.remove_session("h3")
    assert db.session("h3") is None


def test_unknown_log_level_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unknown log level"):
        Database(tmp_path / "mcparr.db").recent_logs(min_level="LOUD")


def test_each_activity_filter_list_reads_an_index(db: Database) -> None:
    # #23: the Activity page's three filter lists are read on every GET; with an index each reads
    # the index, not the whole table, whose size grows with activity_retention_days.
    from mcparr.db import _DISTINCT_ACTIVITY

    with sqlite3.connect(db.path) as conn:
        for column, query in _DISTINCT_ACTIVITY.items():
            plan = " ".join(row[3] for row in conn.execute(f"EXPLAIN QUERY PLAN {query}", (10,)))
            assert f"activity_{column}" in plan, (column, plan)


def test_a_database_from_an_earlier_release_gains_the_indexes(tmp_path: Path) -> None:
    Database(tmp_path / "mcparr.db")
    with sqlite3.connect(tmp_path / "mcparr.db") as conn:
        for column in ("tool", "instance", "outcome"):
            conn.execute(f"DROP INDEX activity_{column}")
    Database(tmp_path / "mcparr.db")
    with sqlite3.connect(tmp_path / "mcparr.db") as conn:
        names = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
        }
        version = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    assert {"activity_tool", "activity_instance", "activity_outcome"} <= names
    # No new schema version: a release before this one still opens the database.
    assert version == ("2",)


def test_a_file_that_is_not_a_database_is_named_by_its_sqlite_code(tmp_path: Path) -> None:
    path = tmp_path / "mcparr.db"
    path.write_bytes(b"this is not a sqlite database " * 20)
    with pytest.raises(DatabaseError, match="cannot be opened: SQLITE_NOTADB"):
        Database(path)


def test_a_path_with_a_nul_byte_is_a_database_error(tmp_path: Path) -> None:
    with pytest.raises(DatabaseError, match="cannot be opened: ValueError"):
        Database(Path(f"{tmp_path}/data\0dir/mcparr.db"))


def test_a_dangling_symlink_at_the_path_has_its_target_created(tmp_path: Path) -> None:
    target = tmp_path / "elsewhere.db"
    os.symlink(target, tmp_path / "mcparr.db")
    Database(tmp_path / "mcparr.db")
    assert target.is_file()


def test_log_logger_and_process_are_length_capped(db: Database) -> None:
    db.add_log(time=1.0, level="info", logger="l" * 5000, process="p" * 5000, message="hello")
    (record,) = db.recent_logs()
    assert len(record.logger) == MAX_LOG_LABEL
    assert len(record.process) == MAX_LOG_LABEL


@pytest.mark.parametrize("released", [True, False])
def test_the_change_to_wal_is_tried_again_while_the_file_is_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, released: bool
) -> None:
    """Two processes that start on an empty data directory at once."""
    path = tmp_path / "mcparr.db"
    other = sqlite3.connect(path, isolation_level=None)
    pauses: list[float] = []

    def pause(seconds: float) -> None:
        pauses.append(seconds)
        if released:
            other.execute("COMMIT")

    other.execute("CREATE TABLE x (y)")
    other.execute("BEGIN EXCLUSIVE")
    monkeypatch.setattr("mcparr.db.BUSY_TIMEOUT_MS", 0)
    monkeypatch.setattr("mcparr.db.time.sleep", pause)
    if not released:
        monkeypatch.setattr("mcparr.db.WAL_RETRY_SECONDS", 0.0)
    try:
        if released:
            Database(path)
            assert len(pauses) == 1
        else:
            with pytest.raises(DatabaseError, match="SQLITE_BUSY"):
                Database(path)
    finally:
        other.close()

"""Two real processes for the last free place, and the limits on a large journal."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from mcparr.writes import limits as limits_module
from mcparr.writes.limits import Limit, LimitSettings
from writes.journal_rig import Clock, Rig
from writes.limits_child import GO
from writes.limits_rig import SUBJECT, Server, settings

CHILD = Path(__file__).with_name("limits_child.py")


@pytest.mark.skipif(os.name != "posix", reason="needs file locks")
def test_of_two_processes_one_takes_the_last_place(tmp_path: Path) -> None:
    rig = Rig(tmp_path, wall=Clock(time.time()))
    server = Server(tmp_path, settings(), rig=rig)
    # Two of the three places the children see are already taken.
    assert server.send() is None
    assert server.send() is None
    env = {**os.environ, "PYTHONPATH": str(CHILD.parent.parent)}
    children: list[subprocess.Popen[str]] = []

    def stop() -> None:
        for child in children:
            child.kill()

    watchdog = threading.Timer(60, stop)
    watchdog.start()
    try:
        # One after the other: two processes that open a database at once can find it busy.
        for name in ("child-a", "child-b"):
            child = subprocess.Popen(
                [sys.executable, str(CHILD), str(tmp_path), name],
                stdout=subprocess.PIPE,
                text=True,
                env=env,
            )
            children.append(child)
            assert child.stdout is not None
            assert child.stdout.readline() == "ready\n"
        (tmp_path / GO).touch()
        taken = [int(child.communicate(timeout=60)[0]) for child in children]
    finally:
        watchdog.cancel()
        for child in children:
            child.kill()
            child.wait()
    assert sorted(taken) == [0, 1]
    assert [row["event"] for row in server.rig.journal.rows()].count("sending") == 3


def _fill(server: Server, count: int, spread: float, event: str, detail: str | None) -> None:
    """``count`` rows over the last ``spread`` seconds, written without the chain: the limits do
    not check it."""
    now = server.rig.wall.now
    target = "0" * 32
    with server.rig.db.transaction() as conn:
        conn.executemany(
            "INSERT INTO journal (time, attempt, event, token_id, tool, class, target_ref,"
            " detail, prev, mac)"
            " VALUES (?, ?, ?, 't_fake', 'fake_set', 'local', ?, ?, '', '')",
            (
                (now - spread + spread * n / count, f"{n:032x}", event, target, detail)
                for n in range(count)
            ),
        )


def _plan(server: Server) -> str:
    with server.rig.db.transaction() as conn:
        found = conn.execute(f"EXPLAIN QUERY PLAN {limits_module._SELECT}", (0.0,)).fetchall()
    return " ".join(str(row[-1]) for row in found)


def test_the_limits_read_by_the_time_index(tmp_path: Path) -> None:
    server = Server(tmp_path)
    assert "USING INDEX journal_time (time>?)" in _plan(server)


@pytest.mark.timing
@pytest.mark.parametrize(
    ("spread", "event", "detail", "seconds"),
    [
        # Ninety days of changes, as a journal of this size would hold.
        (90 * 86400.0, "sending", None, 0.25),
        # A caller that loops on a refusal for a day.
        (86400.0, "refused", "limit", 0.25),
        # The worst there is: every row may count.
        (86400.0, "sending", None, 3.0),
    ],
)
def test_the_limits_are_quick_on_100_000_rows(
    tmp_path: Path, spread: float, event: str, detail: str | None, seconds: float
) -> None:
    server = Server(tmp_path, LimitSettings())
    _fill(server, 100_000, spread, event, detail)
    taken = []
    for _ in range(3):
        start = time.perf_counter()
        found = server.limits.confirm(SUBJECT)
        taken.append(time.perf_counter() - start)
    sys.stdout.write(f"{event} {spread:.0f}s: first {taken[0]:.3f}s, {min(taken[1:]):.3f}s\n")
    assert found is None or found.limit is not Limit.UNREADABLE
    assert max(taken) < seconds

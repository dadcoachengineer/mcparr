"""Two real server processes on one data directory."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from mcparr.writes.journal import RECOVER_AFTER_SECONDS, verify
from writes.journal_child import BETWEEN, REQUESTS

CHILD = Path(__file__).with_name("journal_child.py")
pytestmark = pytest.mark.skipif(os.name != "posix", reason="needs POSIX signals")


class Server:
    def __init__(self, data_dir: Path, name: str, ttl: float = 30, margin: float = 10) -> None:
        self.process = subprocess.Popen(
            [sys.executable, str(CHILD), str(data_dir), name, str(ttl), str(margin)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        # Ends a child that hangs, so that a test never waits without end.
        self.watchdog = threading.Timer(60, self.process.kill)
        self.watchdog.start()

    def ask(self, do: str, **more: object) -> dict[str, Any]:
        assert self.process.stdin is not None
        assert self.process.stdout is not None
        self.process.stdin.write(json.dumps({"do": do, **more}) + "\n")
        self.process.stdin.flush()
        return dict(json.loads(self.process.stdout.readline()))

    def pause(self) -> None:
        os.kill(self.process.pid, signal.SIGSTOP)

    def resume(self) -> None:
        os.kill(self.process.pid, signal.SIGCONT)

    def kill(self) -> None:
        self.process.kill()
        self.process.wait()

    def close(self) -> None:
        self.watchdog.cancel()
        self.kill()
        for stream in (self.process.stdin, self.process.stdout):
            if stream is not None:
                stream.close()


@pytest.fixture
def servers(tmp_path: Path) -> Iterator[Any]:
    made: list[Server] = []

    def start(name: str, **kwargs: float) -> Server:
        made.append(Server(tmp_path, name, **kwargs))
        return made[-1]

    yield start
    for server in made:
        server.close()


def _requests(data_dir: Path) -> list[str]:
    path = data_dir / REQUESTS
    return path.read_text().splitlines() if path.exists() else []


def test_of_two_servers_one_sends_and_one_request_leaves(tmp_path: Path, servers: Any) -> None:
    first = servers("first")
    assert first.ask("acquire") == {"ok": True}
    second = servers("second")
    assert second.ask("acquire") == {"ok": False}
    attempt = first.ask("record")["ok"]
    assert second.ask("record") == {"refused": "lease"}
    assert first.ask("dispatch", attempt=attempt) == {"ok": True}
    assert first.ask("rows") == {"ok": ["sending"]}
    assert _requests(tmp_path) == [f"first {attempt}"]


def test_the_second_takes_over_after_a_killed_first_only_once_its_lease_ends(
    tmp_path: Path, servers: Any
) -> None:
    first = servers("first")
    assert first.ask("acquire") == {"ok": True}
    second = servers("second")
    first.kill()
    assert second.ask("acquire") == {"ok": False}
    assert second.ask("acquire", offset=35) == {"ok": False}  # expired, inside the margin
    assert second.ask("acquire", offset=45) == {"ok": True}
    assert "ok" in second.ask("record")


def test_a_server_paused_past_its_lease_cannot_record(tmp_path: Path, servers: Any) -> None:
    first = servers("first", ttl=1.0, margin=0.2)
    assert first.ask("note") == {"ok": True}  # the database is made
    second = servers("second", margin=0.2)
    assert first.ask("acquire") == {"ok": True}
    first.pause()
    time.sleep(1.4)
    assert second.ask("acquire") == {"ok": True}
    first.resume()
    assert first.ask("record") == {"refused": "lease"}
    assert second.ask("rows") == {"ok": ["refused"]}
    assert _requests(tmp_path) == []


def test_a_server_paused_after_recording_sends_nothing_once_another_took_over(
    tmp_path: Path, servers: Any
) -> None:
    first = servers("first")
    assert first.ask("acquire") == {"ok": True}
    second = servers("second")
    attempt = first.ask("record")["ok"]
    first.pause()
    assert second.ask("acquire", offset=45) == {"ok": True}
    first.resume()
    assert first.ask("dispatch", attempt=attempt) == {"ok": False}
    assert _requests(tmp_path) == []
    assert second.ask("rows") == {"ok": ["sending", "settled"]}
    assert verify(tmp_path).problem is None


def test_a_change_of_a_killed_server_ends_unknown_and_is_not_sent(
    tmp_path: Path, servers: Any
) -> None:
    first = servers("first")
    assert first.ask("acquire") == {"ok": True}
    assert "ok" in first.ask("record")
    first.kill()
    second = servers("second")
    assert second.ask("recover") == {"ok": 0}  # too young, and its lease still runs
    assert second.ask("recover", offset=RECOVER_AFTER_SECONDS + 1) == {"ok": 1}
    assert second.ask("rows") == {"ok": ["sending", "settled"]}
    assert _requests(tmp_path) == []


def test_a_second_server_waits_until_the_first_wrote_the_head(tmp_path: Path, servers: Any) -> None:
    """The head file is written after the commit: without the lock on the directory, the second
    would take the first's row for a crash and repair over it."""
    first = servers("first")
    assert first.ask("note") == {"ok": True}
    second = servers("second")
    answers: list[dict[str, Any]] = []
    slow = threading.Thread(target=lambda: answers.append(first.ask("slow note")))
    slow.start()
    for _ in range(1000):
        if (tmp_path / BETWEEN).exists():
            break
        time.sleep(0.01)
    assert (tmp_path / BETWEEN).exists()
    assert second.ask("note") == {"ok": True}
    slow.join()
    assert answers == [{"ok": True}]
    assert second.ask("rows") == {"ok": ["refused", "refused", "refused"]}
    report = verify(tmp_path)
    assert (report.problem, report.behind) == (None, False)

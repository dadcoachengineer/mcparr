"""A server killed with a question open, or right after a yes: nothing is sent, and the journal
holds that a person was asked."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from mcparr.writes.journal import Journal
from writes.preview_rig import Rig
from writes.test_confirm_kill import App, app

__all__ = ["app"]


@pytest.mark.parametrize("point", ["while asked", "after the yes"])
def test_a_process_killed_here_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, app: tuple[App, int], point: str
) -> None:
    sonarr, port = app
    data = tmp_path / "data"
    child = Path(__file__).with_name("person_child.py")
    process = subprocess.run(
        [sys.executable, str(child), str(data), str(port), point],
        env={**os.environ, "PYTHONPATH": str(child.parents[1]), "PYTHONDONTWRITEBYTECODE": "1"},
        stderr=subprocess.PIPE,
        timeout=60,
        check=False,
    )
    assert process.returncode == -signal.SIGKILL, process.stderr.decode()[-2000:]
    assert sonarr.changes == []
    rig = Rig(data, monkeypatch, lease=False)
    assert [r["event"] for r in rig.rows()] == ["asked"]
    # A later start ends no change for it: none was recorded as being sent.
    Journal(rig.db, wall=lambda: time.time() + 3600).recover()
    assert [r["event"] for r in rig.rows()] == ["asked"]

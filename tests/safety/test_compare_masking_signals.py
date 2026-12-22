"""An interrupted comparison (#360) leaves no temporary folder and no side process of its own."""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "compare_masking.py"


def _sides(group: int) -> list[int]:
    """The side processes in process group ``group``: this run's own, whatever else is running."""
    listing = subprocess.run(
        ["/bin/ps", "-axo", "pid=,pgid=,command="], capture_output=True, text=True, check=True
    ).stdout
    found = []
    for line in listing.splitlines():
        pid, pgid, command = line.split(None, 2)
        if int(pgid) == group and "masking_side.py" in command:
            found.append(int(pid))
    return found


@pytest.mark.parametrize(
    ("number", "code"),
    [(signal.SIGTERM, 143), (signal.SIGHUP, 129), (signal.SIGINT, 130)],
)
def test_a_signal_removes_the_folders_and_stops_the_sides(
    tmp_path: Path, number: signal.Signals, code: int
) -> None:
    env = {**os.environ, "TMPDIR": str(tmp_path)}
    process = subprocess.Popen(
        [sys.executable, str(SCRIPT), "--base", "HEAD"],
        env=env,
        stdout=subprocess.DEVNULL,
        start_new_session=True,  # its own process group: the run's sides are found by it
    )
    group = process.pid
    try:
        deadline = time.monotonic() + 60
        while not _sides(group) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert _sides(group), "the sides never started"
        assert list(tmp_path.glob("compare-masking-*"))
        process.send_signal(number)
        assert process.wait(timeout=30) == code
        assert list(tmp_path.glob("compare-masking-*")) == []
        assert _sides(group) == []
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(group, signal.SIGKILL)

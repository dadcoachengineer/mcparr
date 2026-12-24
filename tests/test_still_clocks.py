"""The still clock holds every way a kind reads the time, and proves that it matters (#540)."""

from __future__ import annotations

import re
import time
from pathlib import Path

import pytest
from still_clocks import READERS, still

from mcparr.kinds import KINDS
from mcparr.kinds import deluge as deluge_module

KINDS_DIR = Path(__file__).parent.parent / "src" / "mcparr" / "kinds"
# What reads the wall clock: the calls, and an alias of one.
CLOCK = re.compile(r"\btime\.time\b|\bdatetime\.(?:now|utcnow|today)\b|\bdate\.today\b")
MONOTONIC = re.compile(r"\btime\.monotonic\b")


def test_every_kind_that_reads_the_wall_clock_is_one_the_still_clock_holds() -> None:
    found = {
        path.stem
        for path in KINDS_DIR.glob("*.py")
        if CLOCK.search("\n".join(line.split("#")[0] for line in path.read_text().splitlines()))
    }
    unknown = found - READERS.keys()
    assert not unknown, (
        f"{sorted(unknown)} read the time in a way tests/still_clocks.py does not hold: add the "
        "kind to READERS and make still() stand its clock still"
    )
    gone = READERS.keys() - found
    assert not gone, f"{sorted(gone)} no longer read the wall clock: take them out of READERS"
    assert set(READERS) <= set(KINDS) | {"tdarr", "npm"}


def test_the_still_clock_stands_still_for_every_reader_it_names() -> None:
    from mcparr.kinds import docker, lidarr, npm, qbittorrent, radarr, sabnzbd, sonarr, tdarr

    with still(1_000_000.0):
        assert deluge_module._now() == qbittorrent._now() == 1_000_000.0
        assert sabnzbd.time.time() == 1_000_000.0  # type: ignore[attr-defined]
        for module in (docker, lidarr, radarr, sonarr):
            assert module.datetime.now(module.UTC).timestamp() == 1_000_000.0
        assert npm._now().timestamp() == tdarr._now().timestamp() == 1_000_000.0
    assert abs(time.time() - qbittorrent._now()) < 5


@pytest.mark.anyio
async def test_a_second_between_two_calls_changes_an_answer_unless_the_clock_stands_still(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The failure of #540, made on purpose: Deluge's last_activity counts from now."""
    from test_kind_deluge import run, seeded

    ticks = iter(range(1_765_090_000, 1_765_090_100))
    monkeypatch.setattr(deluge_module, "_now", lambda: float(next(ticks)))
    first, _ = await run("deluge_torrents", seeded())
    second, _ = await run("deluge_torrents", seeded())
    assert first.model_dump() != second.model_dump()
    with still():
        first, _ = await run("deluge_torrents", seeded())
        second, _ = await run("deluge_torrents", seeded())
    assert first.model_dump() == second.model_dump()

"""One clock that stands still for the kinds, for a test that asks twice and compares (#540).

A kind that counts from now (Deluge's ``last_activity`` is ``now - time_since_transfer``) gives
two answers that differ by a second when the second changes between the calls. That is no leak, but
it fails a test that compares them. :func:`still` holds every way a kind reads the time at one
moment. The ways are listed in :data:`READERS`, by kind; ``tests/test_still_clocks.py`` fails when a
kind reads the time in a way that is not listed, so the list can't fall behind.
"""

from __future__ import annotations

import time as real_time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from mcparr.kinds import deluge, docker, lidarr, npm, qbittorrent, radarr, sabnzbd, sonarr, tdarr

# How each kind reads the time: a function it calls (``_now`` ...), the ``datetime`` it imports, or
# the ``time`` module. The kinds that read none are not here.
READERS: dict[str, str] = {
    "deluge": "function",
    "docker": "datetime",
    "lidarr": "datetime",
    "npm": "function",
    "qbittorrent": "function",
    "radarr": "datetime",
    "sabnzbd": "time",
    "sonarr": "datetime",
    "tdarr": "function",
}


def frozen_datetime(moment: datetime) -> type[datetime]:
    class Frozen(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> Frozen:
            return cls.fromtimestamp(moment.timestamp(), tz or UTC)

    return Frozen


@contextmanager
def still(at: float | None = None) -> Iterator[float]:
    """Every kind's clock at ``at`` (now, when not given) until the block ends."""
    stamp = real_time.time() if at is None else at
    moment = datetime.fromtimestamp(stamp, UTC)
    patch = pytest.MonkeyPatch()
    try:
        frozen = frozen_datetime(moment)
        for module in (docker, lidarr, radarr, sonarr):
            patch.setattr(module, "datetime", frozen)
        patch.setattr(
            sabnzbd, "time", SimpleNamespace(**{**vars(real_time), "time": lambda: stamp})
        )
        now: Callable[[], float] = lambda: stamp  # noqa: E731
        patch.setattr(deluge, "_now", now)
        patch.setattr(qbittorrent, "_now", now)
        patch.setattr(npm, "_now", lambda: moment)
        patch.setattr(tdarr, "_now", lambda: moment)
        yield stamp
    finally:
        patch.undo()

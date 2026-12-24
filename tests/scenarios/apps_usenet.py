"""SABnzbd: the test server of the kind's own tests, filled from the world's usenet downloads."""

from __future__ import annotations

from typing import Any

from sabnzbd_fixtures import FakeSab, hist, slot

from scenarios.world import World, epoch

MB = 10**6
# SABnzbd's status for each state of the world.
STATUS = {"downloading": "Downloading", "paused": "Paused", "stalled": "Paused", "queued": "Queued"}


def _slot(index: int, d: Any) -> dict[str, Any]:
    total = d.size_gb * 1000
    return slot(
        index,
        nzo_id=d.hash,
        filename=d.release,
        cat=d.category,
        status=STATUS[d.state],
        percentage=str(int(d.progress * 100)),
        mb=f"{total:.2f}",
        mbleft=f"{total * (1 - d.progress):.2f}",
        size=f"{d.size_gb:.1f} GB",
        sizeleft=f"{d.size_gb * (1 - d.progress):.1f} GB",
        time_added=epoch(d.added),
    )


def _hist(index: int, d: Any) -> dict[str, Any]:
    failed = d.state == "error"
    return hist(
        index,
        name=d.release,
        nzb_name=d.release + ".nzb",
        category=d.category,
        nzo_id=d.hash,
        status="Failed" if failed else "Completed",
        fail_message=d.error,
        completed=epoch(d.added) + 600,
        bytes=0 if failed else int(d.size_gb * 1000 * MB),
    )


def sabnzbd(world: World) -> FakeSab:
    mine = [d for d in world.downloads if d.client == "sabnzbd"]
    live = [d for d in mine if d.state in STATUS]
    done = sorted((d for d in mine if d.state not in STATUS), key=lambda d: d.added, reverse=True)
    return FakeSab(
        queue=[_slot(n, d) for n, d in enumerate(live, 1)],
        history=[_hist(n, d) for n, d in enumerate(done, 1)],
    )

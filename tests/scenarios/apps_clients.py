"""The three torrent clients: qBittorrent, Transmission and Deluge.

Transmission and Deluge are the test servers the kinds' own tests use (``fake_transmission.py``,
``deluge_server.py``), filled from the world's downloads. qBittorrent is a small router of its own.
"""

from __future__ import annotations

from email.utils import formatdate
from typing import Any

import httpx
from deluge_server import Deluge
from deluge_server import torrent as deluge_torrent
from fake_transmission import FakeTransmission
from fake_transmission import torrent as transmission_torrent

from scenarios.apps_base import ok, route
from scenarios.world import NOW, World, epoch

GB = 10**9
# qBittorrent's state for each state of the world, and the filter that finds it.
QBIT_STATE = {
    "seeding": "stalledUP",
    "downloading": "downloading",
    "stalled": "stalledDL",
    "queued": "queuedDL",
    "error": "error",
    "paused": "pausedDL",
}
QBIT_FILTERS = {
    "downloading": {"downloading", "stalledDL", "queuedDL", "pausedDL"},
    "seeding": {"stalledUP", "uploading"},
    "completed": {"stalledUP", "uploading", "pausedUP"},
    "stalled": {"stalledDL", "stalledUP"},
    "errored": {"error", "missingFiles"},
    "paused": {"pausedDL", "pausedUP"},
}


def _qbit_row(d: Any) -> dict[str, Any]:
    return {
        "name": d.release,
        "hash": d.hash,
        "category": d.category,
        "state": QBIT_STATE[d.state],
        "progress": d.progress,
        "ratio": 1.2 if d.state == "seeding" else 0.0,
        "size": int(d.size_gb * GB),
        "amount_left": int(d.size_gb * GB * (1 - d.progress)),
        "dlspeed": 5_000_000 if d.state == "downloading" else 0,
        "upspeed": 0,
        "eta": 3600 if d.state == "downloading" else 8_640_000,
        "seeding_time": 86400 if d.state == "seeding" else 0,
        "added_on": epoch(d.added),
        "completion_on": epoch(d.added) + 3600 if d.progress >= 1 else -1,
        "last_activity": epoch(d.added) + 7200,
        "tracker": "https://tracker.example.org/announce",
        "private": True,
        "completed": int(d.size_gb * GB * d.progress),
        "content_path": f"/data/{d.category}/{d.release}",
        # A global seeding goal of ratio 1.0, as an owner may set it in qBittorrent.
        "max_ratio": 1.0,
        "max_seeding_time": -1,
        "max_inactive_seeding_time": -1,
    }


# qBittorrent's numbers for the severities of its log (``Log::MsgType``).
LOG_TYPES = {"normal": 1, "info": 2, "warning": 4, "critical": 8}


def qbittorrent(world: World, request: httpx.Request) -> httpx.Response:
    """Every answer carries the ``Date`` of the world's NOW, as qBittorrent's do."""
    answer = _qbittorrent(world, request)
    answer.headers["date"] = formatdate(epoch(NOW), usegmt=True)
    return answer


def _qbittorrent(world: World, request: httpx.Request) -> httpx.Response:
    mine = [d for d in world.downloads if d.client == "qbittorrent"]
    params = request.url.params

    def torrents() -> httpx.Response:
        rows = list(mine)
        wanted = QBIT_FILTERS.get(params.get("filter", "all"))
        if wanted is not None:
            rows = [d for d in rows if QBIT_STATE[d.state] in wanted]
        if params.get("category"):
            rows = [d for d in rows if d.category == params["category"]]
        rows.sort(key=lambda d: d.added, reverse=True)
        limit = int(params.get("limit", "0")) or len(rows)
        return ok([_qbit_row(d) for d in rows[:limit]])

    def count() -> httpx.Response:
        return httpx.Response(200, text=str(len(mine)))

    def log() -> httpx.Response:
        wanted = {name for name in LOG_TYPES if params.get(name) == "true"}
        return ok(
            [
                {"id": n, "timestamp": epoch(when), "type": LOG_TYPES[name], "message": text}
                for n, (name, when, text) in enumerate(world.qbit_log)
                if name in wanted
            ]
        )

    return route(
        request,
        {
            "/api/v2/log/main": log,
            "/api/v2/app/version": lambda: httpx.Response(200, text="v5.0.2"),
            "/api/v2/transfer/info": lambda: ok(
                {
                    "connection_status": "connected",
                    "dht_nodes": 312,
                    "dl_info_speed": sum(5_000_000 for d in mine if d.state == "downloading"),
                    "dl_info_data": 123456789,
                    "up_info_speed": 0,
                    "up_info_data": 98765432,
                    "dl_rate_limit": 0,
                    "up_rate_limit": 0,
                }
            ),
            "/api/v2/torrents/info": torrents,
            "/api/v2/torrents/count": count,
            "/api/v2/torrents/categories": lambda: ok(
                {
                    c: {"name": c, "savePath": f"/data/{c}"}
                    for c in sorted({d.category for d in mine})
                }
            ),
        },
    )


def _transmission_row(index: int, d: Any) -> dict[str, Any]:
    status = {"seeding": 6, "downloading": 4, "stalled": 4, "queued": 3, "error": 6, "paused": 0}
    return transmission_torrent(
        index,
        name=d.release,
        status=status[d.state],
        percentDone=d.progress,
        sizeWhenDone=int(d.size_gb * GB),
        totalSize=int(d.size_gb * GB),
        addedDate=epoch(d.added),
        doneDate=epoch(d.added) + 3600 if d.progress >= 1 else 0,
        activityDate=epoch(d.added) + (7200 if d.state != "stalled" else 0),
        labels=[d.category],
        hashString=d.hash,
        error=3 if d.state == "error" else 0,
        errorString=d.error,
        isStalled=d.state == "stalled",
        secondsSeeding=86400 if d.state == "seeding" else 0,
    )


def transmission(world: World) -> FakeTransmission:
    mine = [d for d in world.downloads if d.client == "transmission"]
    return FakeTransmission([_transmission_row(i, d) for i, d in enumerate(mine)])


def _deluge_row(d: Any) -> dict[str, Any]:
    state = {
        "seeding": "Seeding",
        "downloading": "Downloading",
        "stalled": "Downloading",
        "queued": "Queued",
        "error": "Error",
        "paused": "Paused",
    }
    return deluge_torrent(
        d.release,
        state=state[d.state],
        progress=d.progress * 100,
        total_size=int(d.size_gb * GB),
        time_added=epoch(d.added),
        completed_time=epoch(d.added) + 3600 if d.progress >= 1 else 0,
        time_since_transfer=-1,  # Deluge counts from the clock of the reader: keep answers fixed
        label=d.category,
        seeding_time=86400 if d.state == "seeding" else 0,
        ratio=1.2 if d.state == "seeding" else 0.0,
    )


def deluge(world: World) -> Deluge:
    mine = [d for d in world.downloads if d.client == "deluge"]
    return Deluge({d.hash: _deluge_row(d) for d in mine})

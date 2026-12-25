"""SABnzbd: the test server of the kind's own tests, filled from the world's usenet downloads."""

from __future__ import annotations

import base64
import json
from typing import Any

import httpx
from sabnzbd_fixtures import FULLSTATUS_SERVERS, FakeSab, hist, slot

from scenarios.world import NOW, World, epoch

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


class _Sab(FakeSab):
    """SABnzbd, with a disk that can be unreadable and a read of its servers that can fail."""

    def __init__(self, *, disk: str, servers_fail: bool, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.disk = disk
        self.servers_fail = servers_fail

    def _header(self) -> dict[str, Any]:
        header = super()._header()
        if self.disk == "unreadable":
            header["diskspace1"] = "0.00"
            header["diskspacetotal1"] = "0.00"
        return header

    def _fullstatus(self, fields: Any) -> dict[str, Any]:
        if self.servers_fail:
            return {"status": False, "error": "not available"}
        return super()._fullstatus(fields)


def sabnzbd(world: World) -> FakeSab:
    mine = [d for d in world.downloads if d.client == "sabnzbd"]
    live = [d for d in mine if d.state in STATUS]
    done = sorted((d for d in mine if d.state not in STATUS), key=lambda d: d.added, reverse=True)
    trouble = world.trouble
    # Nothing arrives where the client is paused, has nowhere to download from, or has no room.
    still = trouble.sab_paused != "no" or trouble.sab_servers != "on" or trouble.sab_disk != "free"
    blocked = [{**FULLSTATUS_SERVERS[0], "serveractive": False}]
    return _Sab(
        queue=[_slot(n, d) for n, d in enumerate(live, 1)],
        history=[_hist(n, d) for n, d in enumerate(done, 1)],
        paused=trouble.sab_paused != "no",
        pause_int="30:00" if trouble.sab_paused == "timer" else "0",
        full=[]
        if trouble.sab_servers == "none"
        else blocked
        if trouble.sab_servers == "blocked"
        else None,
        free="0.00" if trouble.sab_disk == "full" else "812.40",
        kb_per_sec="0.00" if still else "2048.00",
        disk=trouble.sab_disk,
        servers_fail=trouble.sab_servers == "unreadable",
    )


# --- NZBGet ---------------------------------------------------------------------------------------

NZBGET_USER = "restricted-user"
NZBGET_PASSWORD = "fake-nzbget-pw-0000"
NZBGET_STATUS = {"downloading": "DOWNLOADING", "paused": "PAUSED", "queued": "QUEUED"}


def _halves(name: str, size: int) -> dict[str, int]:
    """A size as NZBGet writes it: two unsigned 32-bit halves and MiB."""
    return {
        f"{name}Lo": size & 0xFFFFFFFF,
        f"{name}Hi": size >> 32,
        f"{name}MB": size >> 20,
    }


def _group(number: int, d: Any) -> dict[str, Any]:
    size = int(d.size_gb * 10**9)
    entry: dict[str, Any] = {
        "NZBID": number,
        "NZBName": d.release,
        "NZBNicename": d.release,
        "Kind": "NZB",
        "Category": d.category,
        "Status": NZBGET_STATUS.get(d.state, "DOWNLOADING"),
        "MaxPriority": 0,
        "FileCount": 40,
        "RemainingFileCount": int(40 * (1 - d.progress)),
        "MinPostTime": epoch(d.added),
        "Health": 1000,
        "CriticalHealth": 900,
        # What the arr put there to find its own download again: the tool does not show it.
        "Parameters": [{"Name": "drone", "Value": d.hash}],
    }
    entry.update(_halves("FileSize", size))
    entry.update(_halves("RemainingSize", int(size * (1 - d.progress))))
    entry.update(_halves("PausedSize", int(size * (1 - d.progress)) if d.state == "paused" else 0))
    return entry


def _entry(number: int, d: Any) -> dict[str, Any]:
    failed = d.state == "error"
    entry = _group(number, d)
    entry.update(
        {
            "ID": number,
            "Name": d.release,
            "Status": "FAILURE/HEALTH" if failed else "SUCCESS/ALL",
            "HistoryTime": epoch(d.added) + 600,
        }
    )
    return entry


def nzbget(world: World, request: httpx.Request) -> httpx.Response:
    wanted = "Basic " + base64.b64encode(f"{NZBGET_USER}:{NZBGET_PASSWORD}".encode()).decode()
    if request.headers.get("authorization") != wanted:
        return httpx.Response(401, text="Unauthorized")
    mine = [d for d in world.downloads if d.client == "nzbget"]
    live = [d for d in mine if d.state in NZBGET_STATUS]
    done = sorted((d for d in mine if d.state not in NZBGET_STATUS), key=lambda d: d.added)
    trouble = world.trouble
    paused = trouble.nzbget_paused != "no"
    still = paused or trouble.nzbget_servers != "on" or trouble.nzbget_disk != "free"
    status = {
        **_halves("RemainingSize", sum(int(d.size_gb * 10**9 * (1 - d.progress)) for d in live)),
        **_halves("DownloadedSize", 0),
        **_halves("MonthSize", 90 * 10**9),
        **_halves("DaySize", 4 * 10**9),
        **_halves("FreeDiskSpace", 0 if trouble.nzbget_disk != "free" else 3 * 10**12),
        **_halves("TotalDiskSpace", 0 if trouble.nzbget_disk == "unreadable" else 8 * 10**12),
        "DownloadRate": 0 if still else 5_000_000,
        "DownloadRateLo": 0 if still else 5_000_000,
        "DownloadRateHi": 0,
        "AverageDownloadRate": 3_000_000,
        "AverageDownloadRateLo": 3_000_000,
        "AverageDownloadRateHi": 0,
        "DownloadLimit": 0,
        "ThreadCount": 20,
        "PostJobCount": 0,
        "UrlCount": 0,
        "UpTimeSec": 86400,
        "DownloadTimeSec": 40000,
        "DownloadPaused": paused,
        "ServerStandBy": False,
        "PostPaused": False,
        "ScanPaused": False,
        "QuotaReached": False,
        "ServerTime": epoch(NOW),
        "ResumeTime": epoch(NOW) + 1800 if trouble.nzbget_paused == "timer" else 0,
        "NewsServers": [{"ID": 1, "Active": trouble.nzbget_servers == "on"}],
    }
    results: dict[str, Any] = {
        "version": "26.3",
        "listgroups": [_group(n, d) for n, d in enumerate(live, 1)],
        "history": [_entry(n, d) for n, d in enumerate(done, 5000)],
        "status": status,
        "servervolumes": [{"ServerID": 0, **_halves("TotalSize", 10**9), "ArticlesPerDays": []}],
        "log": [],
    }
    method = json.loads(request.content).get("method")
    if method not in results:
        return httpx.Response(200, content=b'{"version":"1.1","error":{"code":1}}')
    body = '{\n"version" : "1.1",\n"result" : ' + json.dumps(results[method]) + "\n}"
    return httpx.Response(200, content=body.encode())

"""The operations apps: Tdarr, Uptime Kuma, Docker, qbit_manage and Nginx Proxy Manager."""

from __future__ import annotations

import json
import struct
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any
from zlib import crc32

import httpx

from scenarios.apps_base import missing, ok, route
from scenarios.world import NOW, World, ago, epoch, iso

KUMA_KEY = "uk1_fakefakefakefakefake"
NPM_USER = "reader@example.com"
NPM_PASSWORD = "fake-password-0000"
TV_LIBRARY, MOVIE_LIBRARY = "lib-tv-01", "lib-movies-01"


# --- Tdarr ----------------------------------------------------------------------------------------


def _library_of(world: World, path: str) -> str:
    return TV_LIBRARY if "/tv/" in path else MOVIE_LIBRARY


def _pies(world: World, library: str) -> dict[str, Any]:
    mine = [t for t in world.transcodes if _library_of(world, t.path) == library]

    def count(state: str) -> int:
        return sum(t.state == state for t in mine)

    return {
        "totalFiles": 40 + len(mine),
        "totalTranscodeCount": 60,
        "totalHealthCheckCount": 80.0,
        "sizeDiff": 12.5,
        "status": {
            "transcode": [
                {"name": "Transcode success", "value": 30 + count("done")},
                {"name": "Not required", "value": 10},
                {"name": "Queued", "value": count("queued") + count("working")},
                {"name": "Transcode error", "value": count("error")},
            ],
            "healthcheck": [{"name": "Success", "value": 40}],
        },
        "video": {
            "codecs": [{"name": "hevc", "value": 25}, {"name": "h264", "value": 15}],
            "containers": [{"name": "mkv", "value": 40}],
            "resolutions": [{"name": "1080p", "value": 35}, {"name": "4kUHD", "value": 5}],
        },
        "audio": {"codecs": [{"name": "aac", "value": 3}], "containers": []},
    }


def _footprint(path: str) -> str:
    return f"fp-{crc32(path.encode()) % 10**6}"


def _job_id(path: str) -> str:
    return f"job-{crc32(path.encode()) % 10**6}"


def _file_row(world: World, t: Any) -> dict[str, Any]:
    decision = {
        "done": "Transcode success",
        "queued": "Queued",
        "working": "Queued",
        "error": "Transcode error",
    }[t.state]
    return {
        "_id": t.path,
        "file": t.path,
        "DB": _library_of(world, t.path),
        "footprintId": _footprint(t.path),
        "TranscodeDecisionMaker": decision,
        "HealthCheck": "Success",
        "lastTranscodeDate": epoch(ago(hours=3)) * 1000,
        "lastHealthCheckDate": epoch(ago(days=2)) * 1000,
        "file_size": 4500.0,
        "video_codec_name": t.codec_from,
        "container": "mkv",
        "transcodeErrorReason": t.error,
    }


def tdarr(world: World, request: httpx.Request) -> httpx.Response:
    def nodes() -> httpx.Response:
        working = [t for t in world.transcodes if t.state == "working"]
        workers = {
            f"worker-{n}": {
                "_id": f"worker-{n}",
                "workerType": "transcodecpu",
                "idle": False,
                "file": t.path,
                "percentage": 45.5,
                "fps": 60,
                "ETA": "0:20:00",
                "status": "Transcoding",
                "job": {
                    "type": "transcode",
                    "jobId": f"job-{n}",
                    "start": epoch(ago(minutes=20)) * 1000,
                },
            }
            for n, t in enumerate(working)
        }
        return ok(
            {
                "node-1": {
                    "_id": "node-1",
                    "nodeName": "MainNode",
                    "nodeEngine": "rust",
                    "workerLimits": {"transcodecpu": 2, "healthcheckcpu": 1},
                    "queueLengths": {
                        "transcodecpu": sum(t.state == "queued" for t in world.transcodes)
                    },
                    "nodePaused": False,
                    "workers": workers,
                }
            }
        )

    def cruddb() -> httpx.Response:
        data = json.loads(request.content)["data"]
        if data["collection"] == "SettingsGlobalJSONDB":
            return ok({"_id": "globalsettings", "pauseAllNodes": False})
        if data["collection"] == "LibrarySettingsJSONDB":
            return ok(
                [
                    {"_id": TV_LIBRARY, "name": "TV", "folder": "/media/tv"},
                    {"_id": MOVIE_LIBRARY, "name": "Movies", "folder": "/media/movies"},
                ]
            )
        found = [t for t in world.transcodes if t.path == data["docID"]]
        return ok(_file_row(world, found[0])) if found else ok({})

    def search() -> httpx.Response:
        wanted = json.loads(request.content)["data"]["string"].lower()
        rows = [_file_row(world, t) for t in world.transcodes]
        # As Tdarr matches: the text, ignoring case, anywhere in the record's JSON.
        return ok([r for r in rows if wanted in json.dumps(r, separators=(",", ":")).lower()])

    def pies() -> httpx.Response:
        wanted = json.loads(request.content)["data"]["libraryId"]
        return ok({"pieStats": _pies(world, wanted)})

    def tables() -> httpx.Response:
        table = json.loads(request.content)["data"]["opts"]["table"]
        failed = [_file_row(world, t) for t in world.transcodes if t.state == "error"]
        rows = failed if table == "table3" else []
        return ok({"array": rows, "totalCount": len(rows)})

    def reports() -> httpx.Response:
        wanted = json.loads(request.content)["data"]["footprintId"]
        return ok(
            [
                f"{wanted}()2.30.01()Transcode(){_job_id(t.path)}()"
                f"{epoch(ago(days=3, hours=1)) * 1000}.txt"
                for t in world.transcodes
                if t.report and _footprint(t.path) == wanted
            ]
        )

    def report() -> httpx.Response:
        found = [
            t for t in world.transcodes if t.report and request.url.path.endswith(_job_id(t.path))
        ]
        if not found:
            return missing()
        return ok(
            {
                "text": "\n".join(found[0].report),
                "isJobRunning": False,
                "jobRecord": {
                    "status": "Transcode success",
                    "start": epoch(ago(days=3, hours=1)) * 1000,
                    "end": epoch(ago(days=3)) * 1000,
                },
            }
        )

    if request.url.path.startswith("/api/v2/job-reports/"):
        return report()
    return route(
        request,
        {
            "/api/v2/status": lambda: ok(
                {"status": "good", "version": "2.30.01", "os": "linux", "uptime": 45}
            ),
            "/api/v2/get-nodes": nodes,
            "/api/v2/cruddb": cruddb,
            "/api/v2/search-db": search,
            "/api/v2/stats/get-pies": pies,
            "/api/v2/client/status-tables": tables,
            "/api/v2/list-footprintId-reports": reports,
        },
    )


# --- Uptime Kuma ----------------------------------------------------------------------------------


def kuma(world: World, request: httpx.Request) -> httpx.Response:
    lines = [
        "# TYPE app_version gauge",
        'app_version{version="2.0.2",major="2",minor="0",patch="2"} 1',
        "# TYPE monitor_status gauge",
    ]
    for number, monitor in enumerate(world.monitors, start=40):
        labels = (
            f'{{monitor_id="{number}",monitor_name="{monitor.name}",monitor_type="{monitor.kind}",'
            'monitor_url="https://example.com",monitor_hostname="null",monitor_port="null"}'
        )
        lines.append(f"monitor_status{labels} {1 if monitor.up else 0}")
        lines.append(f"monitor_response_time{labels} 42")
    return route(
        request,
        {"/metrics": lambda: httpx.Response(200, text="\n".join([*lines, ""]))},
    )


# --- Docker ---------------------------------------------------------------------------------------


def _frame(stream: int, payload: bytes) -> bytes:
    return struct.pack(">BxxxI", stream, len(payload)) + payload


def docker(world: World, request: httpx.Request) -> httpx.Response:
    def summary(c: Any) -> dict[str, Any]:
        return {
            "Id": (c.name.encode().hex() * 8)[:64],
            "Names": [f"/{c.name}"],
            "Image": c.image,
            "Created": epoch(c.started),
            "Ports": [{"PrivatePort": 8080, "PublicPort": 8080, "Type": "tcp"}],
            "Labels": {"com.docker.compose.project": "media", "com.docker.compose.service": c.name},
            "State": c.state,
            "HostConfig": {"NetworkMode": "bridge"},
            "Status": "Up 9 days"
            if c.state == "running"
            else f"{c.state.capitalize()} (1) 2 hours ago",
        }

    def inspect(name: str) -> httpx.Response:
        found = [c for c in world.containers if c.name == name]
        if not found:
            return missing()
        c = found[0]
        return ok(
            {
                **summary(c),
                "Name": f"/{c.name}",
                "RestartCount": c.restarts,
                "State": {
                    "Status": c.state,
                    "Running": c.state == "running",
                    "Paused": c.state == "paused",
                    "Restarting": c.state == "restarting",
                    "ExitCode": 0 if c.state == "running" else 1,
                    "StartedAt": f"{iso(c.started)[:-1]}.000000000Z",
                    "FinishedAt": "0001-01-01T00:00:00Z",
                    "Health": {
                        "Status": "healthy" if c.healthy else "unhealthy",
                        "FailingStreak": 0 if c.healthy else 3,
                        "Log": [],
                    },
                },
                "HostConfig": {"RestartPolicy": {"Name": "unless-stopped"}, "AutoRemove": False},
                "Config": {
                    "Image": c.image,
                    "Tty": False,
                    "Labels": {"com.docker.compose.service": c.name},
                },
            }
        )

    def logs(name: str) -> httpx.Response:
        found = [c for c in world.containers if c.name == name]
        if not found:
            return missing()
        body = b"".join(
            _frame(1, f"{when.strftime('%Y-%m-%dT%H:%M:%S')}.000000000Z {line}\n".encode())
            for when, line in found[0].log
        )
        tail = request.url.params.get("tail")
        if tail and tail.isdigit():
            body = body  # the container's log is short: the whole of it is the tail
        return httpx.Response(200, content=body)

    parts = request.url.path.strip("/").split("/")
    if request.url.path == "/version":
        return ok({"Version": "28.0.0", "ApiVersion": "1.48"})
    if request.url.path == "/containers/json":
        return ok([summary(c) for c in world.containers])
    if len(parts) == 3 and parts[0] == "containers" and parts[2] == "json":
        return inspect(parts[1])
    if len(parts) == 3 and parts[0] == "containers" and parts[2] == "logs":
        return logs(parts[1])
    return missing()


def docker_options(_: Path, world: World) -> dict[str, Any]:
    return {"log_containers": [c.name for c in world.containers]}


# --- qbit_manage ----------------------------------------------------------------------------------

_WIDTH = 100


def _log_line(time: str, message: str, *, separator: bool = False) -> str:
    prefix = f"[{time},123] {'[qbit_manage.py:580]':<27} {'[INFO]':<10} "
    if separator:
        return prefix + f"{'|' + message.center(_WIDTH - 2) + '|':<{_WIDTH - 2}}"
    return prefix + f"| {message:<{_WIDTH - 2}} |"


def qbitmanage_options(directory: Path, world: World) -> dict[str, Any]:
    job = next(j for j in world.jobs if j.name == "qbit_manage")
    stamp = job.ran.strftime("%Y-%m-%d %H:%M:%S")
    body = [
        "Finished Run",
        "Total Torrents Tagged: 3",
        *([] if job.ok else ["Total Unregistered Torrents Removed: 0"]),
        "Executed Commands: cat_update, tag_update",
        "Run Time: 0:00:12",
    ]
    border = _log_line(stamp, "=" * _WIDTH, separator=True)
    lines = [
        border,
        _log_line(stamp, "Starting Run", separator=True),
        border,
        *([_log_line(stamp, f"Error: {job.note}")] if not job.ok else []),
        border,
        *(_log_line(stamp, m, separator=True) for m in body),
        border,
    ]
    path = directory / "qbit_manage.log"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"log_file": str(path)}


# --- Nginx Proxy Manager --------------------------------------------------------------------------


def npm_serve(world: World) -> Callable[[httpx.Request], httpx.Response]:
    def hosts() -> list[dict[str, Any]]:
        return [
            {
                "id": n,
                "domain_names": [h.domain],
                "forward_host": "192.0.2.30",
                "forward_port": h.port,
                "forward_scheme": "http",
                "access_list_id": 0,
                "certificate_id": 10 + n,
                "ssl_forced": True,
                "enabled": h.enabled,
                "meta": {"nginx_online": True, "nginx_err": None},
                "locations": [],
            }
            for n, h in enumerate(world.hosts, start=1)
        ]

    def certs(expand: bool) -> list[dict[str, Any]]:
        out = []
        for n, h in enumerate(world.hosts, start=1):
            row: dict[str, Any] = {
                "id": 10 + n,
                "provider": "letsencrypt",
                "nice_name": h.domain,
                "domain_names": [h.domain],
                "expires_on": (NOW + timedelta(days=h.cert_days)).strftime(
                    "%Y-%m-%dT%H:%M:%S.000Z"
                ),
                "meta": {},
            }
            if expand:
                row.update(proxy_hosts=[{"id": n}], redirection_hosts=[], dead_hosts=[], streams=[])
            out.append(row)
        return out

    def handle(request: httpx.Request) -> httpx.Response:
        def listed() -> httpx.Response:
            return ok(certs("expand" in request.url.params))

        return route(
            request,
            {
                "/api/tokens": lambda: ok(
                    {
                        "token": "fake-header.fake-payload.fake-signature",
                        "expires": "2099-01-01T00:00:00.000Z",
                    }
                ),
                "/api/": lambda: ok(
                    {
                        "status": "OK",
                        "setup": True,
                        "version": {"major": 2, "minor": 17, "revision": 1},
                    }
                ),
                "/api/nginx/proxy-hosts": lambda: ok(hosts()),
                "/api/nginx/certificates": listed,
                "/api/nginx/access-lists": lambda: ok([]),
            },
        )

    return handle

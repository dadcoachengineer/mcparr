"""A Transmission RPC server that answers as the real one does (rpc-server.cc, rpcimpl.cc at 4.0.6
and 4c99ee7, old protocol): the credential is checked before the session id, a wrong or missing one
is 401, a good one without the id is 409 with it, and every failure of a method is HTTP 200 with a
``result`` that is not ``success``. A request is answered with only the fields it asks for, an
unknown field is ignored, and ``torrent-get`` with no field is an error. Every method that would
change something, and every one that reaches out, is recorded in :attr:`FakeTransmission.mutated`,
so a test can prove none was sent. All values are made up."""

from __future__ import annotations

import base64
import json
from collections.abc import Callable, Mapping
from typing import Any

import httpx

SESSION_ID = "fakeSessionId0123456789abcdefABCDEF0123456789abcd"
USER = "fake-user"
PASSWORD = "fake-password-0000"
PASSKEY = "9f8e7d6c5b4a39281706f5e4d3c2b1a0"
QUERY_KEY = "0a1b2c3d4e5f60718293a4b5c6d7e8f9"
DOWNLOAD_DIR = "/data/downloads"
HOST = "tracker.example.org"

# Everything that changes a torrent or the session, starts a download or reaches out.
WRITES = frozenset(
    {
        "torrent-add",
        "torrent-remove",
        "torrent-set",
        "torrent-set-location",
        "torrent-rename-path",
        "torrent-start",
        "torrent-start-now",
        "torrent-stop",
        "torrent-verify",
        "torrent-reannounce",
        "session-set",
        "session-close",
        "blocklist-update",
        "port-test",
        "queue-move-top",
        "queue-move-up",
        "queue-move-down",
        "queue-move-bottom",
        "group-set",
    }
)

SESSION: dict[str, Any] = {
    "version": "4.0.6 (38c164933e)",
    "rpc-version": 17,
    "rpc-version-minimum": 14,
    "rpc-version-semver": "5.3.0",
    "alt-speed-enabled": False,
    "alt-speed-down": 50,
    "alt-speed-up": 10,
    "speed-limit-down": 8000,
    "speed-limit-down-enabled": True,
    "speed-limit-up": 2000,
    "speed-limit-up-enabled": False,
    "seedRatioLimit": 2.0,
    "seedRatioLimited": True,
    "idle-seeding-limit": 30,
    "idle-seeding-limit-enabled": False,
    "download-dir": DOWNLOAD_DIR,
    "units": {"speed-bytes": 1000, "size-bytes": 1000, "memory-bytes": 1024},
    # What a request that names no fields would also get, and no tool may.
    "config-dir": "/config",
    "incomplete-dir": "/data/incomplete",
    "blocklist-url": f"https://lists.example.net/{PASSKEY}/level1.gz",
    "default-trackers": f"https://{HOST}/{PASSKEY}/announce",
    "script-torrent-done-filename": "/scripts/done.sh",
    "session-id": SESSION_ID,
}
STATS: dict[str, Any] = {
    "activeTorrentCount": 3,
    "downloadSpeed": 2048,
    "pausedTorrentCount": 5,
    "torrentCount": 30,
    "uploadSpeed": 1024,
    "cumulative-stats": {"uploadedBytes": 9, "downloadedBytes": 8, "filesAdded": 7},
    "current-stats": {"uploadedBytes": 98765432, "downloadedBytes": 123456789, "secondsActive": 5},
}


def tracker(host: str = HOST, key: str = PASSKEY, query: str = QUERY_KEY) -> dict[str, Any]:
    return {
        "announce": f"https://{host}:443/{key}/announce?uk={query}",
        "id": 0,
        "scrape": f"https://{host}:443/{key}/scrape?uk={query}",
        "sitename": host.split(".")[-2],
        "tier": 0,
    }


def torrent(index: int = 0, **extra: Any) -> dict[str, Any]:
    """A seeding torrent, as ``torrent-get`` gives it with every field that exists."""
    row: dict[str, Any] = {
        "id": index + 1,
        "name": f"Show.S01E{index:02d}.1080p",
        "status": 6,
        "percentDone": 1,
        "uploadRatio": 1.52,
        "sizeWhenDone": 1073741824,
        "totalSize": 1073741824,
        "secondsSeeding": 86400,
        "addedDate": 1765000000 + index,
        "doneDate": 1765003600,
        "activityDate": 1765090000,
        "labels": ["tv"],
        "isPrivate": True,
        "error": 0,
        "errorString": "",
        "trackers": [tracker()],
        "seedRatioMode": 0,
        "seedRatioLimit": 2.0,
        "seedIdleMode": 0,
        "seedIdleLimit": 30,
        # What a request for every field would also get, and no tool may.
        "hashString": "8c212779b4abde7c6bc608063a0d008b7e40ce32",
        "downloadDir": "/data/downloads/tv",
        "magnetLink": f"magnet:?xt=urn:btih:8c21&tr=https%3A%2F%2F{HOST}%2F{PASSKEY}%2Fannounce",
        "comment": "uploaded by someone@example.com",
        "creator": "mktorrent 1.1",
        "peers": [{"address": "203.0.113.9", "clientName": "FakeClient"}],
        "torrentFile": f"/config/torrents/{PASSKEY}.torrent",
        "trackerList": f"https://{HOST}/{PASSKEY}/announce",
    }
    row.update(extra)
    return row


class FakeTransmission:
    """One server. ``users`` is None for no sign-in (the default of Transmission), else the
    (user, password) it wants. ``calls`` has the method and arguments of each RPC answered."""

    def __init__(
        self,
        torrents: list[dict[str, Any]] | None = None,
        *,
        users: tuple[str, str] | None = None,
        session: Mapping[str, Any] | None = None,
        stats: Mapping[str, Any] | None = None,
        session_id: str = SESSION_ID,
        brute_force_limit: int | None = None,
        free: Callable[[str], dict[str, Any] | str] | None = None,
    ) -> None:
        self.torrents = torrents if torrents is not None else [torrent()]
        self.users = users
        self.session = dict(SESSION if session is None else session)
        self.stats = dict(STATS if stats is None else stats)
        self.session_id = session_id
        self.brute_force_limit = brute_force_limit
        self.failures = 0
        self.free = free
        self.requests: list[httpx.Request] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.mutated: list[str] = []
        self.statuses: list[int] = []
        self.sizes: list[int] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        response = self._answer(request)
        self.statuses.append(response.status_code)
        self.sizes.append(len(response.content))
        return response

    def _authorized(self, request: httpx.Request) -> bool:
        if self.users is None:
            return True
        want = base64.b64encode(f"{self.users[0]}:{self.users[1]}".encode()).decode()
        return bool(request.headers.get("authorization") == f"Basic {want}")

    def _answer(self, request: httpx.Request) -> httpx.Response:
        if self.brute_force_limit is not None and self.failures >= self.brute_force_limit:
            return httpx.Response(403)
        if not self._authorized(request):
            self.failures += 1
            return httpx.Response(
                401,
                headers={"WWW-Authenticate": 'Basic realm="Transmission"'},
                text="<h1>401: Unauthorized</h1>",
            )
        self.failures = 0
        if request.url.path != "/transmission/rpc":
            return httpx.Response(404)
        if request.headers.get("x-transmission-session-id") != self.session_id:
            return httpx.Response(
                409,
                headers={"X-Transmission-Session-Id": self.session_id},
                text="<p>Resend the request with the session header from this answer.</p>",
            )
        if request.method != "POST":
            return httpx.Response(405)
        return self._rpc(json.loads(request.content))

    def _rpc(self, body: Any) -> httpx.Response:
        if not isinstance(body, dict):
            return httpx.Response(
                200, json={"result": "request must be an Object", "arguments": {}}
            )
        method = body.get("method")
        arguments = body.get("arguments") or {}
        self.calls.append((str(method), arguments))
        if method in WRITES:
            self.mutated.append(str(method))
            return httpx.Response(200, json={"result": "success", "arguments": {}})
        if method == "session-get":
            return self._reply(self._pick(self.session, arguments.get("fields")))
        if method == "session-stats":
            return self._reply(self.stats)
        if method == "torrent-get":
            fields = arguments.get("fields")
            if not isinstance(fields, list) or not fields:
                return self._reply({}, "no fields specified")
            return self._reply({"torrents": [self._pick(t, fields) for t in self.torrents]})
        if method == "free-space":
            return self._free(arguments.get("path"))
        return self._reply({}, "method name not recognized")

    @staticmethod
    def _pick(source: Any, fields: Any) -> Any:
        if not isinstance(source, Mapping):
            return source
        if not isinstance(fields, list):
            return dict(source)
        return {k: source[k] for k in fields if isinstance(k, str) and k in source}

    @staticmethod
    def _reply(arguments: Mapping[str, Any], result: str = "success") -> httpx.Response:
        return httpx.Response(200, json={"arguments": dict(arguments), "result": result})

    def _free(self, path: object) -> httpx.Response:
        if not isinstance(path, str):
            return self._reply({}, "directory path argument is missing")
        if not (path.startswith("/") or path[1:3] == ":\\"):
            return self._reply({}, "directory path is not absolute")
        if self.free is not None:
            answer = self.free(path)
            if isinstance(answer, str):
                return self._reply({"path": path, "size-bytes": -1, "total_size": -1}, answer)
            return self._reply(answer)
        return self._reply(
            {"path": path, "size-bytes": 1_500_000_000_000, "total_size": 4 * 10**12}
        )

    @property
    def methods(self) -> list[str]:
        return [m for m, _ in self.calls]

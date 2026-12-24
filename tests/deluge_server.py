"""A Deluge Web UI for tests, hand-built from ``deluge/ui/web`` (json_api.py, auth.py, read at
deluge-2.2.0): everything is ``POST /json``, an answer is HTTP 200 with ``result`` and ``error``,
a method needs the ``_session_id`` cookie of a login (error code 1 otherwise), an unknown method
is code 2, and ``core.get_torrents_status`` with no keys gives every field."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from email.utils import formatdate
from typing import Any

import httpx

PASSWORD = "fake-password-0000"
PASSKEY = "0123456789abcdef0123456789abcdef"
ANNOUNCE = f"https://tracker.example.org/{PASSKEY}/announce?passkey={PASSKEY}"
NOW = 1_800_000_000.0


def torrent(name: str, **extra: Any) -> dict[str, Any]:
    """One torrent's status, with every key the request names and some it does not."""
    base: dict[str, Any] = {
        "name": name,
        "state": "Seeding",
        "progress": 100.0,
        "ratio": 1.52,
        "total_size": 1073741824,
        "seeding_time": 86400,
        "time_added": 1_765_000_000,
        "completed_time": 1_765_003_600,
        "time_since_transfer": 90,
        "tracker_host": "example.org",
        "private": True,
        "label": "tv",
        "trackers": [
            {
                "url": ANNOUNCE,
                "tier": 0,
                "fails": 0,
                "last_error": f"timeout contacting {ANNOUNCE}",
                "message": f"Not registered {ANNOUNCE}",
                "endpoints": [{"local_endpoint": "203.0.113.9:6881", "message": ANNOUNCE}],
            }
        ],
        # What Deluge holds and the request does not name:
        "message": f"OK {ANNOUNCE}",
        "tracker_status": f"Announce OK: {ANNOUNCE}",
        "download_location": "/data/torrents/tv",
        "save_path": "/data/torrents/tv",
        "comment": "uploaded by someone@example.com",
        "files": [{"path": "Show/Show.S01E01.mkv", "size": 1073741824}],
        "peers": [{"ip": "203.0.113.7:51413", "client": "Fake 1.0"}],
        "stop_at_ratio": True,
        "stop_ratio": 2.0,
    }
    base.update(extra)
    return base


def session_cookie(n: int) -> str:
    sid = hashlib.sha256(f"fake-session-{n}".encode()).hexdigest()
    return f"{sid}{sum(ord(c) for c in sid)}"


class Deluge:
    """Answers each method as the Web UI does. ``library`` maps a hash to a torrent."""

    def __init__(self, library: Mapping[str, dict[str, Any]] | None = None) -> None:
        self.library = dict(library or {})
        self.live: set[str] = set()
        self.logins = 0
        self.connected = True
        self.label_plugin = True
        self.labels = ["tv", "movies"]
        self.old_labels_answer = False  # keep answering label.get_labels with the plugin off
        self.password = PASSWORD
        self.timeout = 3600  # the Web UI's session_timeout
        self.leak = False  # answer with every key, whatever was asked
        self.paused = False
        self.requests: list[dict[str, Any]] = []
        self.cookies: list[str | None] = []
        self.session_status: dict[str, Any] = {
            "payload_download_rate": 204800.7,
            "payload_upload_rate": 1024.0,
            "dht.dht_nodes": 312,
            "net.has_incoming_connections": 1,
            "net.recv_payload_bytes": 123456789,
            "net.sent_payload_bytes": 98765432,
            "net.recv_bytes": 1,  # not asked for
        }
        self.config: dict[str, Any] = {
            "max_download_speed": -1.0,
            "max_upload_speed": 500.0,
            "stop_seed_at_ratio": True,
            "stop_seed_ratio": 2.0,
            "remove_seed_at_ratio": False,
            "proxy": {"password": "never"},  # not asked for
        }
        self.free = 5_000_000_000
        self.version = "2.2.0"
        self.failing: dict[str, dict[str, Any]] = {}  # method -> an error object
        self.status: dict[str, int] = {}  # method -> an HTTP status

    def reply(
        self, body: Mapping[str, Any], result: Any = None, error: Any = None
    ) -> httpx.Response:
        return httpx.Response(200, json={"id": body["id"], "result": result, "error": error})

    def forget(self) -> None:
        self.live.clear()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/json"
        assert request.headers["content-type"] == "application/json"
        body = json.loads(request.content)
        self.requests.append(body)
        cookie = request.headers.get("cookie")
        self.cookies.append(cookie)
        method = body["method"]
        if method in self.status:
            return httpx.Response(self.status[method])
        if method == "auth.login":
            (password,) = body["params"]
            if password != self.password:
                return self.reply(body, False)
            self.logins += 1
            value = session_cookie(self.logins)
            self.live.add(f"_session_id={value}")
            ends = formatdate(usegmt=True, timeval=self.expiry())
            headers = {
                "set-cookie": f"_session_id={value}; Expires={ends}; Path=/",
                "date": formatdate(usegmt=True),
            }
            return httpx.Response(
                200, json={"id": body["id"], "result": True, "error": None}, headers=headers
            )
        if cookie not in self.live:
            return self.reply(body, None, {"message": "Not authenticated", "code": 1})
        if method in self.failing:
            return self.reply(body, None, self.failing[method])
        return self.dispatch(method, body)

    def expiry(self) -> float:
        import time

        return time.time() + self.timeout

    def dispatch(self, method: str, body: Mapping[str, Any]) -> httpx.Response:
        params = body["params"]
        if method == "web.connected":
            return self.reply(body, self.connected)
        known = {
            "daemon.get_version",
            "core.get_torrents_status",
            "core.get_session_status",
            "core.get_free_space",
            "core.is_session_paused",
            "core.get_config_values",
            "core.get_enabled_plugins",
        } | ({"label.get_labels"} if self.label_plugin or self.old_labels_answer else set())
        if not self.connected or method not in known:
            return self.reply(body, None, {"message": "Unknown method", "code": 2})
        if method == "daemon.get_version":
            return self.reply(body, self.version)
        if method == "core.is_session_paused":
            return self.reply(body, self.paused)
        if method == "core.get_free_space":
            return self.reply(body, self.free)
        if method == "core.get_enabled_plugins":
            return self.reply(body, ["Label"] if self.label_plugin else [])
        if method == "label.get_labels":
            return self.reply(body, sorted(self.labels))
        if method == "core.get_session_status":
            (keys,) = params
            return self.reply(
                body, {k: self.session_status[k] for k in keys if k in self.session_status}
            )
        if method == "core.get_config_values":
            (keys,) = params
            return self.reply(body, {k: self.config.get(k) for k in keys})
        filter_dict, keys, _ = params
        assert filter_dict == {}
        return self.reply(
            body,
            {
                h: item
                if (self.leak or not keys or not isinstance(item, dict))
                else {k: item[k] for k in keys if k in item}
                for h, item in self.shown().items()
            },
        )

    def shown(self) -> dict[str, dict[str, Any]]:
        """The library as Deluge shows it: no ``label`` key at all when the plugin is off."""
        if self.label_plugin:
            return self.library
        return {
            h: {k: v for k, v in t.items() if k != "label"} if isinstance(t, dict) else t
            for h, t in self.library.items()
        }

    @property
    def methods(self) -> list[str]:
        return [r["method"] for r in self.requests]

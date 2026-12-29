"""Made-up Sonarr, Radarr and Lidarr that keep every request and do what their editors and
monitor endpoints do, and a server with every action of the three switched on."""

from __future__ import annotations

import contextlib
import copy
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any, Final

import httpx
import pytest
import yaml

from mcparr.cli import tool_names
from mcparr.db import Database
from mcparr.health import Health
from mcparr.http import HttpApp
from mcparr.kinds import KINDS
from mcparr.runtime import Runtime, load_runtime
from mcparr.service import McpService
from mcparr.token_watch import TokenWatch
from mcparr.tokens import make_token, set_token_tier
from mcparr.writes import shipped
from mcparr.writes.classes import Tier
from mcparr.writes.journal import Journal
from writes.preview_rig import Client

KEY: Final = "fake-api-key-0000"
CLIENT_NAME: Final = "scripted"
ARTIST_MBID: Final = "00000000-0000-4000-8000-000000000001"
HOSTS: Final = {"sonarr": "192.0.2.10", "radarr": "192.0.2.11", "lidarr": "192.0.2.12"}
NAMES: Final = [spec.name for spec in shipped.ACTIONS]
# The tags MCParr may change, one written with capitals: the apps store labels in lower case.
ALLOWED: Final = ("Anime", "kids", "keep", "made-up", "made-up-4k")
Fault = Callable[[httpx.Request], Awaitable[httpx.Response]]

PROFILES: Final = [{"id": 4, "name": "HD Made-Up", "items": []}, {"id": 6, "name": "UHD"}]
TAGS: Final = [{"id": 1, "label": "anime"}, {"id": 2, "label": "kids"}, {"id": 3, "label": "keep"}]


class FakeArr:
    """One made-up app. ``auto`` stands for the auto tagging rules, run on every editor save."""

    def __init__(self, kind: str) -> None:
        self.kind = kind
        self.api = "/api/v1" if kind == "lidarr" else "/api/v3"
        self.noun = {"sonarr": "series", "radarr": "movie", "lidarr": "artist"}[kind]
        self.ids_key = {"sonarr": "seriesIds", "radarr": "movieIds", "lidarr": "artistIds"}[kind]
        common: dict[str, Any] = {
            "id": 7,
            "monitored": True,
            "qualityProfileId": 4,
            "tags": [3],
            "path": "/media/made-up/The Made-Up Lighthouse",
            "rootFolderPath": "/media/made-up/",
            "extra": {"of a later app": [1, None]},
        }
        self.item: dict[str, Any] = {
            "sonarr": {**common, "title": "The Made-Up Lighthouse", "year": 2019, "tvdbId": 900001},
            "radarr": {**common, "title": "The Made-Up Lighthouse", "year": 2019, "tmdbId": 800001},
            "lidarr": {
                **common,
                "artistName": "The Made-Up Band",
                "foreignArtistId": ARTIST_MBID,
                "metadataProfileId": 1,
            },
        }[kind]
        self.profiles: Any = copy.deepcopy(PROFILES)
        self.metadata_profiles: Any = [{"id": 1, "name": "Standard"}]
        self.tags: Any = copy.deepcopy(TAGS)
        self.queue: Any = {"records": [], "totalRecords": 0}
        parent = {"sonarr": "seriesId", "lidarr": "artistId"}.get(kind, "")
        self.children: Any = []
        if kind == "sonarr":
            self.children = [
                {
                    "id": 100 + number,
                    parent: 7,
                    "seasonNumber": 1,
                    "episodeNumber": number,
                    "title": f"Made-Up Part {number}",
                    "monitored": number == 3,
                }
                for number in (3, 1, 2)
            ]
        if kind == "lidarr":
            self.children = [
                {
                    "id": 200 + number,
                    parent: 7,
                    "title": f"Made-Up Album {number}",
                    "releaseDate": f"200{number}-01-01T00:00:00Z",
                    "monitored": number == 3,
                }
                for number in (3, 1, 2)
            ]
        self.status = {
            "appName": kind.capitalize(),
            "instanceName": f"Fake {kind}",
            "startTime": "2030-01-01T00:00:00Z",
        }
        self.auto: Callable[[dict[str, Any]], None] = lambda item: None
        self.log: list[tuple[str, str]] = []
        self.queries: list[dict[str, str]] = []
        self.sent: list[tuple[str, str, bytes]] = []
        self.faults: dict[tuple[str, str], Fault] = {}

    @property
    def writes(self) -> list[tuple[str, str]]:
        return [call for call in self.log if call[0] != "GET"]

    def body(self) -> Any:
        ((_, _, content),) = self.sent
        return json.loads(content)

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["x-api-key"] == KEY
        path = request.url.path.removeprefix(self.api)
        call = (request.method, path)
        self.log.append(call)
        self.queries.append(dict(request.url.params))
        if request.method != "GET":
            assert not request.url.query
            self.sent.append((*call, request.content))
        fault = self.faults.get(call)
        if fault is not None:
            return await fault(request)
        return self.serve(request)

    def serve(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix(self.api)
        body = json.loads(request.content) if request.content else {}
        if request.method == "GET":
            lists: dict[str, Any] = {
                "/system/status": self.status,
                "/tag": self.tags,
                "/qualityprofile": self.profiles,
                "/metadataprofile": self.metadata_profiles,
                "/queue": self.queue,
            }
            if path in lists:
                return httpx.Response(200, json=lists[path])
            if path == f"/{self.noun}/{self.item['id']}":
                return httpx.Response(200, json=self.item)
            if path in ("/episode", "/album"):
                # Never the whole library.
                assert request.url.params[f"{self.noun}Id"] == "7"
                return httpx.Response(200, json=self.children)
        if request.method == "POST" and path == "/tag":
            self.tags.append({"id": 9, "label": body["label"]})
            return httpx.Response(201, json=self.tags[-1])
        if request.method == "PUT" and path in ("/episode/monitor", "/album/monitor"):
            ids = body["episodeIds" if path.startswith("/episode") else "albumIds"]
            known = {child["id"]: child for child in self.children}
            for one in ids:
                if one in known:
                    known[one]["monitored"] = body["monitored"]
            status = 202 if set(ids) <= set(known) else 500
            return httpx.Response(status, json=[])
        if request.method == "PUT" and path == f"/{self.noun}/editor":
            if body[self.ids_key] != [self.item["id"]]:
                return httpx.Response(500, json={"message": "Expected query to return 1 rows"})
            for key in ("monitored", "qualityProfileId"):
                if key in body:
                    self.item[key] = body[key]
            if body.get("applyTags") == "add":
                self.item["tags"] = sorted(set(self.item["tags"]) | set(body["tags"]))
            elif body.get("applyTags") == "remove":
                self.item["tags"] = sorted(set(self.item["tags"]) - set(body["tags"]))
            self.auto(self.item)
            return httpx.Response(200 if self.kind == "radarr" else 202, json=[self.item])
        return httpx.Response(404, json={"message": "NotFound"})

    def stored_then(self, status: int) -> Fault:
        """The change is made, and then the app answers ``status``."""

        async def fault(request: httpx.Request) -> httpx.Response:
            self.serve(request)
            return httpx.Response(status, json={"message": "APPTEXT", "description": "APPTEXT"})

        return fault

    def stored_then_cut(self) -> Fault:
        async def fault(request: httpx.Request) -> httpx.Response:
            self.serve(request)
            raise httpx.ReadTimeout("fake: no answer", request=request)

        return fault


def answer(status: int, content: object = None) -> Fault:
    async def fault(_: httpx.Request) -> httpx.Response:
        if isinstance(content, bytes):
            return httpx.Response(status, content=content)
        return httpx.Response(status, json=content)

    return fault


def switches(*, confirmers: str | None = "model", writes: dict[str, Any] | None = None) -> Any:
    """Every action on. With ``confirmers`` "model" each one the owner may delegate is."""
    delegable = [spec.name for spec in shipped.ACTIONS if spec.owner_may_delegate]
    found: dict[str, Any] = {
        "enabled": True,
        "instances": {
            kind: {
                "local": True,
                "actions": {name: True for name in NAMES if name.startswith(f"{kind}_")},
            }
            for kind in HOSTS
        },
        "person_clients": [CLIENT_NAME],
        "tags": {"allowed": list(ALLOWED)},
    }
    if confirmers is not None:
        found["confirmers"] = {name: confirmers for name in delegable}
    return {**found, **(writes or {})}


class ArrRig:
    """One server over ``data_dir`` with an instance of each app, named as its kind."""

    def __init__(
        self,
        data_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        writes: dict[str, Any] | None = None,
    ) -> None:
        # What ships, whatever another test put in its place.
        data_dir.mkdir(exist_ok=True)
        self.data_dir = data_dir
        config = {
            "instances": [
                {
                    "kind": kind,
                    "name": kind,
                    "url": f"http://{host}:8000",
                    "credential": {"api_key": {"env": "ARR_KEY"}},
                }
                for kind, host in HOSTS.items()
            ],
            "server": {
                "http_transport": {"enabled": True},
                "allowed_hosts": ["127.0.0.1", "localhost"],
            },
            "writes": switches() if writes is None else writes,
        }
        (data_dir / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
        self.db = Database(data_dir / "mcparr.db")
        for host in HOSTS.values():
            self.db.confirm_binding("env:ARR_KEY", f"http://{host}:8000")
        self.health = Health()
        self.apps = {kind: FakeArr(kind) for kind in HOSTS}
        self.service = McpService(
            runtime=self.load(),
            kinds=KINDS,
            db=self.db,
            health=self.health,
            transport=httpx.MockTransport(self.route),
            writes_enabled=True,
        )
        self.values = {}
        for who in ("local", "second"):
            self.values[who] = make_token(data_dir, who)
            set_token_tier(data_dir, who, Tier.LOCAL)
        assert self.service.change_log is not None
        assert self.service.change_log.record(self.service.runtime.writes)
        assert self.service.harness is not None
        assert self.service.harness.lease.acquire()
        self.watch = TokenWatch(data_dir)
        self.app = HttpApp(
            self.service.server, lambda: self.service.runtime, tokens=lambda: self.watch.current
        )

    def load(self) -> Runtime:
        return load_runtime(
            self.data_dir,
            kinds={name: kind.schema for name, kind in KINDS.items()},
            tools=tool_names(KINDS),
            env={"ARR_KEY": KEY},
            create_credentials=True,
            actions={spec.name: spec for spec in shipped.ACTIONS},
        )

    async def route(self, request: httpx.Request) -> httpx.Response:
        (kind,) = (kind for kind, host in HOSTS.items() if host == request.url.host)
        return await self.apps[kind](request)

    def rows(self) -> list[dict[str, object]]:
        return [r for r in Journal(self.db).rows() if r["event"] != "config"]

    @contextlib.asynccontextmanager
    async def running(self) -> AsyncIterator[Client]:
        async with self.app.lifespan():
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://localhost:9797", timeout=30
            ) as http:
                yield Client(self, http)  # type: ignore[arg-type]

"""A server with the real Sonarr action over HTTP, a fake Sonarr that keeps every request, and
the means to call the action as a client of either era does."""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from test_http import INITIALIZE, MCP_HEADERS

from mcparr.cli import tool_names
from mcparr.db import Database
from mcparr.health import Health
from mcparr.http import HttpApp
from mcparr.kinds import KINDS
from mcparr.runtime import Runtime, load_runtime
from mcparr.service import McpService
from mcparr.token_watch import TokenWatch
from mcparr.tokens import current_tokens, make_token, set_token_tier
from mcparr.writes import shipped
from mcparr.writes.actions.sonarr import SET_MONITORED
from mcparr.writes.classes import Tier
from mcparr.writes.journal import Journal
from mcparr.writes.spec import ActionSpec
from writes.action_fixtures import register
from writes.test_action_sonarr import SERIES_ID, TVDB_ID, FakeSonarr
from writes.test_tier_http import ask, message

NAME = "sonarr_set_monitored"
INSTANCE = "sonarr-main"
URL = "http://192.0.2.10:8989/sonarr"
OTHER_URL = "http://192.0.2.11:8989"
ORIGIN = "http://192.0.2.10:8989"
KEY = "fake-api-key-0000"
# A second app's key: held by MCParr, and never sent to Sonarr.
OTHER_KEY = "fake-other-key-1111"
MODERN = "2026-07-28"
ARGUMENTS: dict[str, Any] = {"series_id": SERIES_ID, "tvdb_id": TVDB_ID, "monitored": False}

SONARR: dict[str, Any] = {
    "kind": "sonarr",
    "name": INSTANCE,
    "url": URL,
    "credential": {"api_key": {"env": "SONARR_KEY"}},
}
RADARR: dict[str, Any] = {
    "kind": "radarr",
    "name": "films",
    "url": OTHER_URL,
    "credential": {"api_key": {"env": "OTHER_KEY"}},
}
SWITCHES: dict[str, Any] = {
    "enabled": True,
    "instances": {INSTANCE: {"local": True, "actions": {NAME: True}}},
    # The action asks a person unless the owner gives it to the assistant. Most tests here are
    # about the code the assistant confirms with.
    "confirmers": {NAME: "model"},
}


def document(writes: object = SWITCHES, instances: list[Any] | None = None) -> dict[str, Any]:
    found: dict[str, Any] = {
        "instances": [SONARR, RADARR] if instances is None else instances,
        "server": {"http_transport": {"enabled": True}},
    }
    if writes is not None:
        found["writes"] = writes
    return found


class Rig:
    """One server process over ``data_dir``."""

    def __init__(
        self,
        data_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        config: dict[str, Any] | None = None,
        action: ActionSpec | None = SET_MONITORED,
        lease: bool = True,
        other_key: str = OTHER_KEY,
    ) -> None:
        data_dir.mkdir(exist_ok=True)
        self.data_dir = data_dir
        self.env = {"SONARR_KEY": KEY, "OTHER_KEY": other_key}
        register(monkeypatch, *(() if action is None else (action,)))
        self.write(document() if config is None else config)
        self.db = Database(data_dir / "mcparr.db")
        self.db.confirm_binding("env:SONARR_KEY", ORIGIN)
        self.db.confirm_binding("env:OTHER_KEY", OTHER_URL)
        self.health = Health()
        self.sonarr = FakeSonarr()
        self.service = McpService(
            runtime=self.load(create=True),
            kinds=KINDS,
            db=self.db,
            health=self.health,
            transport=httpx.MockTransport(self.sonarr),
            writes_enabled=True,
        )
        self.values: dict[str, str] = {}
        # A later process over the same folder keeps the tokens it finds there.
        found = {token.name for token in current_tokens(data_dir).tokens}
        for who in (w for w in ("read", "local", "second") if w not in found):
            self.values[who] = make_token(data_dir, who)
            set_token_tier(data_dir, who, Tier.READ if who == "read" else Tier.LOCAL)
        self.record()
        if lease and action is not None:
            assert self.service.harness is not None
            assert self.service.harness.lease.acquire()
        self.watch = TokenWatch(data_dir)
        self.app = HttpApp(
            self.service.server, lambda: self.service.runtime, tokens=lambda: self.watch.current
        )

    def write(self, config: dict[str, Any]) -> None:
        (self.data_dir / "config.yaml").write_text(
            yaml.safe_dump(json.loads(json.dumps(config))), encoding="utf-8"
        )

    def load(self, *, create: bool = False) -> Runtime:
        return load_runtime(
            self.data_dir,
            kinds={name: kind.schema for name, kind in KINDS.items()},
            tools=tool_names(KINDS),
            env=self.env,
            create_credentials=create,
            actions={spec.name: spec for spec in shipped.ACTIONS},
        )

    def record(self) -> None:
        assert self.service.change_log is not None
        assert self.service.change_log.record(self.service.runtime.writes)

    def reload(self, config: dict[str, Any]) -> None:
        """A reload as the server does it, with the settings recorded."""
        self.write(config)
        self.service.use(self.load())
        self.record()

    def token_id(self, who: str) -> str:
        return next(t.id for t in current_tokens(self.data_dir).tokens if t.name == who)

    @property
    def previews(self) -> Any:
        assert self.service.harness is not None
        return self.service.harness.previews

    def rows(self) -> list[dict[str, object]]:
        """The journal's rows of calls: the record of the settings left out."""
        return [r for r in Journal(self.db).rows() if r["event"] != "config"]

    @contextlib.asynccontextmanager
    async def running(self) -> AsyncIterator[Client]:
        async with self.app.lifespan():
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://localhost:9797", timeout=30
            ) as http:
                yield Client(self, http)


class Client:
    def __init__(self, rig: Rig, http: httpx.AsyncClient) -> None:
        self.rig = rig
        self.http = http
        self._sessions: dict[tuple[str, str], dict[str, str]] = {}

    async def headers(self, who: str, capabilities: dict[str, Any] | None = None) -> dict[str, str]:
        key = (who, self.rig.values[who])
        if key not in self._sessions:
            headers = {**MCP_HEADERS, "authorization": f"Bearer {self.rig.values[who]}"}
            started = await self.http.post("/mcp", json=INITIALIZE, headers=headers)
            assert started.status_code == 200, started.text
            headers["mcp-session-id"] = started.headers["mcp-session-id"]
            done = {"jsonrpc": "2.0", "method": "notifications/initialized"}
            await self.http.post("/mcp", json=done, headers=headers)
            self._sessions[key] = headers
        return self._sessions[key]

    async def call(
        self,
        arguments: dict[str, Any] | None = None,
        *,
        who: str = "local",
        name: str = NAME,
    ) -> dict[str, Any]:
        sent = dict(ARGUMENTS) if arguments is None else arguments
        headers = await self.headers(who)
        response = await ask(self.http, headers, "tools/call", name=name, arguments=sent)
        found: dict[str, Any] = message(response)["result"]
        return found

    async def modern(
        self,
        arguments: dict[str, Any] | None = None,
        *,
        who: str = "local",
        capabilities: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        headers = {
            **MCP_HEADERS,
            "authorization": f"Bearer {self.rig.values[who]}",
            "mcp-protocol-version": MODERN,
            "mcp-method": "tools/call",
            "mcp-name": NAME,
        }
        meta = {
            "io.modelcontextprotocol/protocolVersion": MODERN,
            "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1"},
            "io.modelcontextprotocol/clientCapabilities": capabilities or {},
        }
        sent = dict(ARGUMENTS) if arguments is None else arguments
        response = await ask(
            self.http, headers, "tools/call", name=NAME, arguments=sent, _meta=meta
        )
        found: dict[str, Any] = message(response)["result"]
        return found


def said(result: dict[str, Any]) -> str:
    """The text of a result."""
    return "\n".join(block["text"] for block in result["content"] if block["type"] == "text")


def code_of(result: dict[str, Any]) -> str:
    return str(result["structuredContent"]["confirm_token"])

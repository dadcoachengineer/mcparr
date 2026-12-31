"""The interface's API over a service with writes enabled, a logged-in admin and, where a test
registers them, fixture actions."""

from __future__ import annotations

import contextlib
import time
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any

import httpx
import yaml
from fake_kinds import FAKE_SERVICE_KINDS
from test_service import ARR, FAKE_KEY

from mcparr.cli import tool_names
from mcparr.db import DB_FILE, Database
from mcparr.health import Health
from mcparr.http import HttpApp
from mcparr.kinds import ServiceKind
from mcparr.runtime import Runtime, load_runtime
from mcparr.service import McpService
from mcparr.token_watch import TokenWatch
from mcparr.web import auth
from mcparr.web.api import WebState, build_api
from mcparr.web.writes import running_state
from writes.journal_rig import Clock, Rig

PASSWORD = "fake-password-0000"
ORIGIN = "http://localhost:9797"


class Site:
    def __init__(
        self,
        data_dir: Path,
        *,
        kinds: Mapping[str, ServiceKind] = FAKE_SERVICE_KINDS,
        instances: list[dict[str, Any]] | None = None,
        lease: bool = True,
        env: Mapping[str, str] | None = None,
        **config: Any,
    ) -> None:
        self.data_dir = data_dir
        self.kinds = kinds
        self.env = {"ARR_KEY": FAKE_KEY, **(env or {})}
        written = {
            "instances": instances or [ARR],
            "server": {"http_transport": {"enabled": True}},
            **config,
        }
        (data_dir / "config.yaml").write_text(yaml.safe_dump(written), encoding="utf-8")
        self.db = Database(data_dir / DB_FILE)
        for entry in written["instances"]:
            self.db.confirm_binding("env:ARR_KEY", entry["url"])
        self.health = Health()
        self.service = McpService(
            runtime=self.load(create=True),
            kinds=kinds,
            db=self.db,
            health=self.health,
            writes_enabled=True,
        )
        assert self.service.change_log is not None
        self.log = self.service.change_log
        self.journal = self.service.journal
        # A running server takes the lease in its own task, and records what it starts with.
        if lease:
            assert self.service.harness is not None
            assert self.service.harness.lease.acquire()
        self.log.record(self.service.runtime.writes)
        self.watch = TokenWatch(data_dir)
        self.state = WebState(
            db=self.db,
            data_dir=data_dir,
            health=self.health,
            kinds=kinds,
            tools=tool_names(kinds),
            env=self.env,
            changes=self.log,
            actions=self.service.actions.actions,
            apply=self.reload,
            journal=self.journal,
            running=lambda: running_state(self.service),
            tokens=self.watch,
        )
        self.app = HttpApp(
            self.service.server,
            lambda: self.service.runtime,
            build_api(self.state, data_dir / "no-interface"),
        )
        auth.create_admin(self.db, data_dir, "admin", PASSWORD)

    def load(self, *, create: bool = False) -> Runtime:
        return load_runtime(
            self.data_dir,
            kinds={k: v.schema for k, v in self.kinds.items()},
            tools=tool_names(self.kinds),
            env=self.env,
            create_credentials=create,
        )

    async def reload(self, seconds: float = 0.0) -> bool:
        """What the server's reloader does after a save: take the file and record it."""
        self.service.use(self.load())
        return self.log.record(self.service.runtime.writes)

    @contextlib.asynccontextmanager
    async def client(self) -> AsyncIterator[httpx.AsyncClient]:
        """A logged-in browser."""
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="http://localhost:9797",
            headers={"origin": ORIGIN},
        ) as c:
            answer = await c.post("/api/v1/login", json={"username": "admin", "password": PASSWORD})
            c.headers["x-csrf-token"] = answer.json()["csrf_token"]
            yield c

    def config(self) -> Any:
        return yaml.safe_load((self.data_dir / "config.yaml").read_text())

    def files(self) -> set[str]:
        return {p.name for p in self.data_dir.iterdir()}

    def rows(self) -> list[dict[str, object]]:
        return self.journal.rows()

    def rig(self) -> Rig:
        """A second writer of the same journal, a little in the past, holding the lease."""
        rig = Rig(self.data_dir, wall=Clock(time.time() - 100))
        assert rig.lease.acquire()
        return rig

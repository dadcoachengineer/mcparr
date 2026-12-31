"""The Instances API (section 7): forms from kinds, saving, deleting, bindings and Test."""

from __future__ import annotations

import contextlib
import dataclasses
import itertools
import json
import logging
import os
import threading
import time
from collections.abc import AsyncIterator, Callable, Mapping
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
import yaml
from fake_kinds import FAKE_KINDS, FAKE_SERVICE_KINDS

from mcparr import files
from mcparr.cli import tool_names
from mcparr.config import CONFIG_FILE, KindSchema, part_label
from mcparr.credentials import (
    CREDENTIAL_FILE,
    open_credential_file,
    read_credential_file,
    save_credential_file,
)
from mcparr.db import Database
from mcparr.health import Health
from mcparr.http import HttpApp
from mcparr.kinds import KINDS
from mcparr.kinds.base import ServiceKind
from mcparr.outbound import down
from mcparr.outbound.rules import RequestList
from mcparr.runtime import Runtime, load_runtime
from mcparr.service import McpService
from mcparr.tools.stack import ProbeResult
from mcparr.web import api, auth
from mcparr.web import instances as inst
from mcparr.web.api import (
    TEST_LIMIT_PER_CLIENT,
    TEST_WINDOW_SECONDS,
    TESTS_AT_ONCE,
    InstanceTestSlots,
    WebState,
    build_api,
)

pytestmark = pytest.mark.anyio

ORIGIN = "http://localhost:9797"
PASSWORD = "fake-password-0000"
SECRET = "fake-api-key-SECRET-0001"
URL = "http://192.0.2.10:8989"
TOOLS = tool_names(FAKE_SERVICE_KINDS)


class Net:
    """A fake network that records every request that reaches it."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    reply: Callable[[httpx.Request], httpx.Response] | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.reply is not None:
            return self.reply(request)
        return httpx.Response(200, json={"version": "4.0.1.0", "appName": "Fake"})


class Site:
    def __init__(
        self,
        data_dir: Path,
        env: dict[str, str] | None = None,
        kinds: Mapping[str, ServiceKind] = FAKE_SERVICE_KINDS,
    ) -> None:
        self.data_dir = data_dir
        self.env = env or {}
        self.kinds = kinds
        open_credential_file(data_dir, create=True)
        self.db = Database(data_dir / "mcparr.db")
        self.net = Net()
        self.state = WebState(
            db=self.db,
            data_dir=data_dir,
            health=Health(),
            kinds=kinds,
            tools=tool_names(kinds),
            env=self.env,
            transport=httpx.MockTransport(self.net.handler),
        )
        runtime = self.runtime()
        service = McpService(
            runtime=runtime,
            kinds=kinds,
            db=self.db,
            health=Health(),
            transport=httpx.MockTransport(self.net.handler),
        )
        self.state.choices = service.choices_context
        self.state.log_check = service.check_log
        self.app = HttpApp(service.server, lambda: runtime, build_api(self.state))
        auth.create_admin(self.db, data_dir, "admin", PASSWORD)

    def runtime(self) -> Runtime:
        return load_runtime(
            self.data_dir,
            kinds={k: v.schema for k, v in self.kinds.items()},
            tools=tool_names(self.kinds),
            env=self.env,
        )

    @contextlib.asynccontextmanager
    async def client(self, address: str = "127.0.0.1") -> AsyncIterator[httpx.AsyncClient]:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app, client=(address, 50000)),
            base_url="http://localhost:9797",
            headers={"origin": ORIGIN},
        ) as c:
            response = await c.post(
                "/api/v1/login", json={"username": "admin", "password": PASSWORD}
            )
            assert response.status_code == 200
            c.headers["x-csrf-token"] = response.json()["csrf_token"]
            yield c

    def config(self) -> dict[str, Any]:
        loaded = yaml.safe_load((self.data_dir / CONFIG_FILE).read_text())
        assert isinstance(loaded, dict)
        return loaded

    def stored(self) -> dict[str, Any]:
        data = json.loads((self.data_dir / CREDENTIAL_FILE).read_text())
        stored = data["stored"]
        assert isinstance(stored, dict)
        return stored


@pytest.fixture
def site(tmp_path: Path) -> Site:
    return Site(tmp_path)


def arr(
    name: str = "main", url: str = URL, value: str | None = SECRET, **extra: Any
) -> dict[str, Any]:
    credential: dict[str, Any] = {"source": "stored"}
    if value is not None:
        credential["value"] = value
    return {
        "kind": "fakearr",
        "name": name,
        "url": url,
        "credential": {"api_key": credential},
        "options": {},
        **extra,
    }


async def revision(c: httpx.AsyncClient) -> str:
    value: str = (await c.get("/api/v1/instances")).json()["revision"]
    return value


async def create(c: httpx.AsyncClient, instance: dict[str, Any], **body: Any) -> httpx.Response:
    return await c.post(
        "/api/v1/instances",
        json={"revision": await revision(c), "instance": instance, **body},
    )


# --- forms and listing --------------------------------------------------------------------------


async def test_kinds_describe_their_forms(site: Site) -> None:
    async with site.client() as c:
        kinds = {k["name"]: k for k in (await c.get("/api/v1/kinds")).json()["kinds"]}
    assert kinds["fakearr"]["url_required"] is True
    assert kinds["fakearr"]["credential_parts"] == [
        {"name": "api_key", "label": "API key", "required": True, "secret": True}
    ]
    assert kinds["fakearr"]["alternatives"] == []
    assert "page_size" in kinds["fakearr"]["options"]["properties"]
    assert kinds["fakearr"]["testable"] is True
    assert kinds["fakefile"]["url_required"] is False
    # A kind the picker has no label for is shown by its name, last.
    assert (kinds["fakearr"]["title"], kinds["fakearr"]["group"]) == ("fakearr", "Other")
    assert kinds["fakearr"]["group_rank"] == len(inst.KIND_GROUPS) - 1
    assert kinds["fakearr"]["also"] == []


def test_every_registered_kind_has_a_picker_label_and_no_label_is_stale() -> None:
    assert set(inst.KIND_LABELS) == set(KINDS)
    assert {label.group for label in inst.KIND_LABELS.values()} <= set(inst.KIND_GROUPS)
    titles = [label.title.casefold() for label in inst.KIND_LABELS.values()]
    assert len(titles) == len(set(titles))


def test_a_labelled_kind_is_shown_by_its_app_name() -> None:
    views = {v["name"]: v for v in inst.kind_views({"seerr": KINDS["seerr"]})}
    assert (views["seerr"]["title"], views["seerr"]["group"]) == ("Seerr", "Media")
    assert views["seerr"]["also"] == ["Overseerr", "Jellyseerr"]
    assert views["seerr"]["group_rank"] == inst.KIND_GROUPS.index("Media")


async def test_the_instance_routes_need_a_session(site: Site) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=site.app),
        base_url="http://localhost:9797",
        headers={"origin": ORIGIN},
    ) as c:
        assert (await c.get("/api/v1/instances")).status_code == 401
        assert (await c.get("/api/v1/kinds")).status_code == 401
        response = await c.post("/api/v1/instances", json={"revision": "", "instance": arr()})
        assert response.status_code == 401


# --- saving -------------------------------------------------------------------------------------


async def test_a_save_confirms_the_credential_for_its_address_with_no_password(
    site: Site,
) -> None:
    async with site.client() as c:
        saved = await create(c, arr())
        assert saved.status_code == 201
        listed = (await c.get("/api/v1/instances")).json()
    for text in (saved.text, json.dumps(listed)):
        assert SECRET not in text
    assert listed["instances"][0]["credential"] == {"api_key": {"source": "stored", "set": True}}
    assert listed["instances"][0]["confirmed"] is True
    assert site.config()["instances"][0]["credential"] == {"api_key": {"stored": True}}
    assert SECRET not in (site.data_dir / CONFIG_FILE).read_text()
    assert site.stored() == {"main": {"api_key": SECRET}}
    assert site.db.is_bound("stored:main.api_key", "http://192.0.2.10:8989")
    runtime = site.runtime()
    assert runtime.credentials_for("main", site.db) == {"api_key": SECRET}


@pytest.mark.parametrize("password", ["not-the-password", PASSWORD])
async def test_a_password_sent_with_a_change_is_an_unknown_field(site: Site, password: str) -> None:
    # Bar 1 of #369: only the change of the username or the password reads a password.
    async with site.client() as c:
        current = await revision(c)
        body: dict[str, Any] = {"revision": current, "password": password}
        responses = [
            await c.post("/api/v1/instances", json={**body, "instance": arr()}),
            await c.put("/api/v1/instances/main", json={**body, "instance": arr()}),
            await c.post("/api/v1/instances/test", json={"instance": arr(), "password": password}),
            await c.post("/api/v1/instances/main/confirm", json=body),
            await c.request("DELETE", "/api/v1/instances/main", json=body),
            await c.put("/api/v1/tools", json={**body, "tools": {}}),
            await c.put("/api/v1/settings/general", json={**body, "server": {}}),
            await c.post(
                "/api/v1/settings/tokens",
                json={"name": "laptop", "revision": "x", "password": password},
            ),
            await c.put(
                "/api/v1/settings/tokens/laptop",
                json={"name": "phone", "revision": "x", "password": password},
            ),
            await c.request(
                "DELETE",
                "/api/v1/settings/tokens/laptop",
                json={"revision": "x", "password": password},
            ),
            await c.put("/api/v1/settings/logging", json={**body, "destinations": []}),
            await c.post(
                "/api/v1/settings/logging/test",
                json={"destination": {"name": "x", "host": "192.0.2.5"}, "password": password},
            ),
        ]
    assert [r.status_code for r in responses] == [400] * len(responses)
    # Refused for the field itself, not for some other fault in the body.
    assert all("the body must be an object" in r.json()["error"] for r in responses)
    assert site.net.requests == []
    assert not (site.data_dir / CONFIG_FILE).exists()


async def test_a_wrong_password_for_the_login_change_counts_as_a_failed_login(
    site: Site,
) -> None:
    site.state.logins = auth.RateLimiter(per_client=2)
    body = {"username": "owner", "password": "wrong-password-00"}
    async with site.client() as c:
        for _ in range(2):
            assert (await c.put("/api/v1/settings/login", json=body)).status_code == 403
        right = {"username": "owner", "password": PASSWORD}
        assert (await c.put("/api/v1/settings/login", json=right)).status_code == 429


async def test_a_stale_revision_is_refused(site: Site) -> None:
    async with site.client() as c:
        stale = await revision(c)
        assert (await create(c, arr())).status_code == 201
        response = await c.post(
            "/api/v1/instances",
            json={"revision": stale, "instance": arr("second")},
        )
    assert response.status_code == 409
    assert [i["name"] for i in site.config()["instances"]] == ["main"]


async def test_editing_keeps_a_stored_value_and_its_binding(site: Site) -> None:
    async with site.client() as c:
        await create(c, arr())
        edited = await c.put(
            "/api/v1/instances/main",
            json={"revision": await revision(c), "instance": arr(value=None, enabled=False)},
        )
    assert edited.status_code == 200
    assert site.config()["instances"][0]["enabled"] is False
    assert site.stored() == {"main": {"api_key": SECRET}}
    assert (site.data_dir / inst.BACKUP_FILE).exists()
    assert (site.data_dir / CONFIG_FILE).read_text().startswith("# Written by MCParr")


async def test_a_new_url_is_confirmed_by_the_save_that_writes_it(site: Site) -> None:
    async with site.client() as c:
        await create(c, arr())
        moved = arr(url="http://192.0.2.99:8989", value=None)
        saved = await c.put(
            "/api/v1/instances/main", json={"revision": await revision(c), "instance": moved}
        )
    assert saved.status_code == 200
    assert saved.json()["instance"]["confirmed"] is True
    assert site.db.is_bound("stored:main.api_key", "http://192.0.2.99:8989")
    assert not site.db.is_bound("stored:main.api_key", "http://192.0.2.10:8989")
    assert site.runtime().credentials_for("main", site.db) == {"api_key": SECRET}


async def test_a_rename_moves_the_stored_value_and_its_binding(site: Site) -> None:
    async with site.client() as c:
        await create(c, arr())
        renamed = arr("renamed", value=None)
        saved = await c.put(
            "/api/v1/instances/main", json={"revision": await revision(c), "instance": renamed}
        )
    assert saved.status_code == 200
    assert site.stored() == {"renamed": {"api_key": SECRET}}
    assert not site.db.is_bound("stored:main.api_key", "http://192.0.2.10:8989")
    assert site.db.is_bound("stored:renamed.api_key", "http://192.0.2.10:8989")
    assert site.runtime().credentials_for("renamed", site.db) == {"api_key": SECRET}


async def test_deleting_removes_the_instance_its_value_and_bindings(site: Site) -> None:
    async with site.client() as c:
        await create(c, arr())
        response = await c.request(
            "DELETE", "/api/v1/instances/main", json={"revision": await revision(c)}
        )
        missing = await c.request(
            "DELETE", "/api/v1/instances/main", json={"revision": await revision(c)}
        )
    assert response.status_code == 200
    assert missing.status_code == 404
    assert site.config().get("instances", []) == []
    assert site.stored() == {}
    assert not site.db.is_bound("stored:main.api_key", "http://192.0.2.10:8989")


@pytest.mark.parametrize(
    ("instance", "message"),
    [
        ({**arr(), "kind": "nothing"}, "kind"),
        ({**arr(), "name": "Not A Name"}, "name"),
        ({**arr(), "url": "ftp://192.0.2.10"}, "The URL must start with"),
        (arr(value=None), "Enter a value for api key."),
        (arr(value="  "), "Enter a value for api key."),
        (arr(value="two\nlines"), "control characters"),
        ({**arr(), "credential": {"api_key": {"source": "env", "env": "NOT_SET"}}}, "NOT_SET"),
        ({**arr(), "credential": {"api_key": {"source": "magic"}}}, "source"),
        ({**arr(), "options": {"page_size": "many"}}, "Page size: must be a whole"),
        ({**arr(), "extra": 1}, "unknown fields"),
    ],
)
async def test_an_invalid_instance_is_refused_and_nothing_is_written(
    site: Site, instance: dict[str, Any], message: str
) -> None:
    async with site.client() as c:
        response = await create(c, instance)
    assert response.status_code == 400
    assert message in response.json()["error"]
    assert not (site.data_dir / CONFIG_FILE).exists()


async def test_an_env_reference_is_saved_as_a_reference(tmp_path: Path) -> None:
    site = Site(tmp_path, env={"ARR_KEY": SECRET})
    instance = {**arr(), "credential": {"api_key": {"source": "env", "env": "ARR_KEY"}}}
    async with site.client() as c:
        assert (await create(c, instance)).status_code == 201
        listed = (await c.get("/api/v1/instances")).json()
    assert site.config()["instances"][0]["credential"] == {"api_key": {"env": "ARR_KEY"}}
    assert listed["instances"][0]["credential"]["api_key"] == {"source": "env", "env": "ARR_KEY"}
    assert site.stored() == {}


async def test_a_broken_config_file_is_not_overwritten(site: Site) -> None:
    (site.data_dir / CONFIG_FILE).write_text("instances: [unclosed\n")
    async with site.client() as c:
        listed = (await c.get("/api/v1/instances")).json()
        response = await c.post("/api/v1/instances", json={"revision": None, "instance": arr()})
    assert "fix config.yaml first" in listed["error"]
    assert response.status_code == 409
    assert (site.data_dir / CONFIG_FILE).read_text() == "instances: [unclosed\n"


async def test_the_written_file_keeps_its_mode_and_other_settings(site: Site) -> None:
    path = site.data_dir / CONFIG_FILE
    path.write_text("server:\n  log_level: debug\n  port: 9999\n")
    path.chmod(0o640)
    async with site.client() as c:
        assert (await create(c, arr())).status_code == 201
    assert path.stat().st_mode & 0o777 == 0o640
    assert site.config()["server"] == {"log_level": "debug", "port": 9999}
    assert (site.data_dir / inst.BACKUP_FILE).read_text().startswith("server:")


# --- Test ---------------------------------------------------------------------------------------


async def test_test_sends_only_the_status_request_and_records_no_binding(site: Site) -> None:
    async with site.client() as c:
        result = await c.post("/api/v1/instances/test", json={"instance": arr()})
    assert result.json() == {
        "state": "ok",
        "version": "4.0.1.0",
        "detail": None,
        "reason": None,
        "login_withheld": False,
    }
    assert [(r.method, r.url.path) for r in site.net.requests] == [("GET", "/api/v3/system/status")]
    assert site.net.requests[0].headers["x-api-key"] == SECRET
    assert SECRET not in result.text
    assert not site.db.is_bound("stored:main.api_key", "http://192.0.2.10:8989")
    assert not (site.data_dir / CONFIG_FILE).exists()


async def test_test_of_a_saved_instance_uses_its_stored_value(site: Site) -> None:
    async with site.client() as c:
        await create(c, arr())
        result = await c.post(
            "/api/v1/instances/test", json={"instance": arr(value=None), "original": "main"}
        )
    assert result.json()["state"] == "ok"
    assert site.net.requests[-1].headers["x-api-key"] == SECRET


async def test_test_reports_an_unreachable_instance(
    site: Site, caplog: pytest.LogCaptureFixture
) -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    site.state.transport = httpx.MockTransport(down)
    with caplog.at_level(logging.INFO, logger="mcparr"):
        async with site.client() as c:
            result = await c.post("/api/v1/instances/test", json={"instance": arr()})
    assert result.json()["state"] == "unreachable"
    # No "can't be reached" line knows this one, so the Test's line is not left out (#688).
    logged = [r.getMessage() for r in caplog.records if "tested:" in r.getMessage()]
    assert logged == ["instance main tested: unreachable [unreachable] (unreachable)"]


def _refused_connection(request: httpx.Request) -> httpx.Response:
    try:
        raise ConnectionRefusedError(61, "refused")
    except ConnectionRefusedError as cause:
        raise httpx.ConnectError("all attempts failed") from cause


def _never_answered(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("x", request=request)


@pytest.mark.parametrize(
    ("handler", "what", "reason"),
    [
        (_refused_connection, "connection refused", "unreachable"),
        (_never_answered, "timed out", "timed out"),
    ],
    ids=["refused", "timed out"],
)
async def test_a_test_of_an_app_that_is_down_is_one_log_line(
    site: Site,
    caplog: pytest.LogCaptureFixture,
    handler: Callable[[httpx.Request], httpx.Response],
    what: str,
    reason: str,
) -> None:
    """#688. The "can't be reached" line is one a minute, so a later Test within that minute,
    which gets none, keeps its own line: each Test leaves one, also after one that worked."""
    down.line._last.clear()
    up, gone = site.state.transport, httpx.MockTransport(handler)
    said: list[list[tuple[int, str]]] = []
    answers = []
    with caplog.at_level(logging.DEBUG, logger="mcparr"):
        async with site.client() as c:
            for transport in (gone, gone, up, gone):
                site.state.transport = transport
                caplog.clear()
                result = await c.post("/api/v1/instances/test", json={"instance": arr()})
                answers.append((result.json()["state"], result.json()["detail"]))
                said.append(
                    [
                        (r.levelno, r.getMessage())
                        for r in caplog.records
                        if "tested:" in r.getMessage() or "reached:" in r.getMessage()
                    ]
                )
    down.line._last.clear()
    line = (logging.WARNING, f"fakearr (main): can't be reached: {what}")
    tested = f"instance main tested: unreachable [{reason}] ({reason})"
    worked = (logging.INFO, "instance main tested: ok")
    assert said == [
        [line, (logging.DEBUG, tested)],
        [(logging.INFO, tested)],
        [worked],
        [(logging.INFO, tested)],
    ]
    # The page is told the same each time.
    assert answers == [("unreachable", reason)] * 2 + [("ok", None), ("unreachable", reason)]


async def test_a_failed_test_is_logged_with_its_reason(
    site: Site, caplog: pytest.LogCaptureFixture
) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="no")

    site.state.transport = httpx.MockTransport(refuse)
    with caplog.at_level(logging.INFO, logger="mcparr"):
        async with site.client() as c:
            result = await c.post("/api/v1/instances/test", json={"instance": arr()})
    assert result.json()["detail"] == "request failed (HTTP 401)"
    # #421: the word Activity records for the same failure, in the answer and the log.
    assert result.json()["reason"] == "refused"
    logged = [r.getMessage() for r in caplog.records if "tested:" in r.getMessage()]
    assert logged == ["instance main tested: error [refused] (request failed (HTTP 401))"]


async def test_a_test_answers_with_the_reason_of_a_failure_and_none_for_a_success(
    site: Site,
) -> None:
    async with site.client() as c:
        worked = (await c.post("/api/v1/instances/test", json={"instance": arr()})).json()
        site.state.transport = httpx.MockTransport(lambda request: httpx.Response(404))
        failed = (await c.post("/api/v1/instances/test", json={"instance": arr()})).json()
    assert (worked["state"], worked["reason"]) == ("ok", None)
    assert (failed["state"], failed["reason"]) == ("error", "not found")


async def test_test_of_a_file_kind_checks_its_paths(site: Site, tmp_path: Path) -> None:
    folder = tmp_path / "mounted"
    folder.mkdir()
    entry = {"kind": "fakefile", "name": "files", "options": {"folder": str(folder)}}
    missing = {**entry, "options": {"folder": str(tmp_path / "missing")}}
    async with site.client() as c:
        ok = await c.post("/api/v1/instances/test", json={"instance": entry})
        gone = await c.post("/api/v1/instances/test", json={"instance": missing})
    assert ok.json()["state"] == "ok"
    assert gone.json()["state"] == "error"
    assert "is not there" in gone.json()["detail"]
    assert site.net.requests == []


async def test_test_of_a_file_kind_refuses_a_file_where_a_folder_is_needed(
    site: Site, tmp_path: Path
) -> None:
    # #72: the tool would then fail with NotADirectoryError.
    (tmp_path / "book.epub").write_bytes(b"x")
    entry = {
        "kind": "fakefile",
        "name": "files",
        "options": {"folder": str(tmp_path / "book.epub")},
    }
    async with site.client() as c:
        result = await c.post("/api/v1/instances/test", json={"instance": entry})
    assert result.json()["state"] == "error"
    assert result.json()["detail"] == f"{tmp_path / 'book.epub'} is not a folder"


async def test_test_of_a_hung_mount_ends_at_its_deadline(
    site: Site, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #190: the path check is left behind, as a tool's read is, and Test answers.
    mount = threading.Event()

    def hung(kind: object, instance: object) -> ProbeResult:
        mount.wait(10)
        return ProbeResult("ok")

    monkeypatch.setattr(inst, "check_paths", hung)
    monkeypatch.setattr(inst, "PATH_CHECK_SECONDS", 0.2)
    entry = {"kind": "fakefile", "name": "files", "options": {"folder": str(tmp_path)}}
    try:
        with anyio.fail_after(5):
            async with site.client() as c:
                response = await c.post("/api/v1/instances/test", json={"instance": entry})
    finally:
        mount.set()
    assert response.status_code == 200
    assert response.json()["state"] == "error"
    assert response.json()["detail"] == "the paths did not answer within 0.2 seconds"


async def test_test_of_a_kind_read_both_ways_ends_its_path_check_in_time(
    site: Site, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Calibre-Web's ingest folder: the probe answers, then its paths are checked with a deadline.
    mount = threading.Event()

    def hung(kind: object, instance: object) -> ProbeResult:
        mount.wait(10)
        return ProbeResult("ok")

    both = dataclasses.replace(FAKE_SERVICE_KINDS["fakearr"], paths=lambda _: [tmp_path])
    site.state.kinds = {**FAKE_SERVICE_KINDS, "fakearr": both}
    monkeypatch.setattr(inst, "check_paths", hung)
    monkeypatch.setattr(inst, "PATH_CHECK_SECONDS", 0.2)
    try:
        with anyio.fail_after(5):
            async with site.client() as c:
                result = await c.post("/api/v1/instances/test", json={"instance": arr()})
    finally:
        mount.set()
    assert [(r.method, r.url.path) for r in site.net.requests] == [("GET", "/api/v3/system/status")]
    assert result.json()["state"] == "error"
    assert result.json()["detail"] == "the paths did not answer within 0.2 seconds"


async def test_test_of_a_file_kind_with_every_read_place_taken(
    site: Site, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(files, "_reads", threading.BoundedSemaphore(1))
    files._reads.acquire()
    entry = {"kind": "fakefile", "name": "files", "options": {"folder": str(tmp_path)}}
    async with site.client() as c:
        response = await c.post("/api/v1/instances/test", json={"instance": entry})
    assert response.json()["state"] == "error"
    assert response.json()["detail"] == "too many file reads are under way; try again later"


async def test_tests_are_limited_per_client_even_with_no_credential(
    site: Site, tmp_path: Path
) -> None:
    site.state.tests = auth.RateLimiter(per_client=2, overall=100, window_seconds=600)
    entry = {"kind": "fakefile", "name": "files", "options": {"folder": str(tmp_path)}}
    async with site.client() as c:
        answers = [await c.post("/api/v1/instances/test", json={"instance": entry}) for _ in "abc"]
    assert [a.status_code for a in answers] == [200, 200, 429]
    assert answers[2].json()["error"] == "too many tests; try again later"
    assert int(answers[2].headers["retry-after"]) > 0


def test_the_default_test_limits(site: Site) -> None:
    state = WebState(db=site.db, data_dir=site.data_dir, health=Health())
    taken = [state.tests.reserve("192.0.2.1", now=0.0) for _ in range(TEST_LIMIT_PER_CLIENT)]
    assert taken == [0] * TEST_LIMIT_PER_CLIENT
    assert state.tests.reserve("192.0.2.1", now=1.0) > 0
    # The window slides: the earliest attempts age out.
    assert state.tests.reserve("192.0.2.1", now=TEST_WINDOW_SECONDS + 1) == 0
    assert [state.test_slots.take() for _ in range(TESTS_AT_ONCE)] == [True] * TESTS_AT_ONCE
    assert state.test_slots.take() is False
    state.test_slots.release()
    assert state.test_slots.take() is True


async def test_a_refused_draft_uses_no_test(site: Site) -> None:
    site.state.tests = auth.RateLimiter(per_client=1, overall=100, window_seconds=600)
    async with site.client() as c:
        bad = await c.post("/api/v1/instances/test", json={"instance": {**arr(), "kind": "nope"}})
        ok = await c.post("/api/v1/instances/test", json={"instance": arr()})
    assert bad.status_code == 400
    assert ok.json()["state"] == "ok"


async def test_only_a_few_tests_run_at_once_and_a_finished_one_frees_its_slot(site: Site) -> None:
    site.state.test_slots = InstanceTestSlots(1)
    entered, release = anyio.Event(), anyio.Event()

    async def held(request: httpx.Request) -> httpx.Response:
        entered.set()
        await release.wait()
        return httpx.Response(200, json={"version": "4.0.1.0"})

    site.state.transport = httpx.MockTransport(held)
    body = {"instance": arr()}
    answers: list[httpx.Response] = []
    async with site.client() as c:
        async with anyio.create_task_group() as group:

            async def first() -> None:
                answers.append(await c.post("/api/v1/instances/test", json=body))

            group.start_soon(first)
            with anyio.fail_after(5):
                await entered.wait()
            busy = await c.post("/api/v1/instances/test", json=body)
            release.set()
        after = await c.post("/api/v1/instances/test", json=body)
    assert busy.status_code == 429
    assert busy.json()["error"] == "other tests are running; try again shortly"
    assert answers[0].json()["state"] == "ok"
    assert after.json()["state"] == "ok"


async def test_a_busy_refusal_uses_no_attempt(site: Site) -> None:
    site.state.tests = auth.RateLimiter(per_client=2, overall=100, window_seconds=600)
    site.state.test_slots = InstanceTestSlots(1)
    entered, release = anyio.Event(), anyio.Event()

    async def held(request: httpx.Request) -> httpx.Response:
        entered.set()
        await release.wait()
        return httpx.Response(200, json={"version": "4.0.1.0"})

    site.state.transport = httpx.MockTransport(held)
    body = {"instance": arr()}
    async with site.client() as c:
        async with anyio.create_task_group() as group:
            group.start_soon(lambda: c.post("/api/v1/instances/test", json=body))
            with anyio.fail_after(5):
                await entered.wait()
            busy = [await c.post("/api/v1/instances/test", json=body) for _ in range(3)]
            release.set()
        after = await c.post("/api/v1/instances/test", json=body)
        limited = await c.post("/api/v1/instances/test", json=body)
    assert {b.json()["error"] for b in busy} == {"other tests are running; try again shortly"}
    assert after.json()["state"] == "ok"
    assert limited.json()["error"] == "too many tests; try again later"


async def test_a_busy_log_export_test_uses_no_attempt(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    site.state.tests = auth.RateLimiter(per_client=1, overall=100, window_seconds=600)
    site.state.test_slots = InstanceTestSlots(1)
    sent: list[object] = []

    async def probe(destination: object, **_: object) -> None:
        sent.append(destination)

    monkeypatch.setattr(api, "send_probe", probe)
    body = {
        "destination": {"name": "collector", "host": "192.0.2.9", "port": 514, "transport": "tcp"},
    }
    async with site.client() as c:
        assert site.state.test_slots.take()
        busy = await c.post("/api/v1/settings/logging/test", json=body)
        site.state.test_slots.release()
        after = await c.post("/api/v1/settings/logging/test", json=body)
    assert busy.status_code == 429
    assert busy.json()["error"] == "other tests are running; try again shortly"
    assert after.status_code == 200
    assert len(sent) == 1


async def test_the_overall_cap_holds_back_a_client_that_has_tested_before(
    site: Site, tmp_path: Path
) -> None:
    site.state.tests = auth.RateLimiter(per_client=100, overall=3, window_seconds=600)
    entry = {"kind": "fakefile", "name": "files", "options": {"folder": str(tmp_path)}}
    url = "/api/v1/instances/test"
    async with (
        site.client("192.0.2.1") as bob,
        site.client("192.0.2.2") as alice,
        site.client("192.0.2.3") as carol,
    ):
        assert (await bob.post(url, json={"instance": entry})).status_code == 200
        for _ in range(2):
            assert (await alice.post(url, json={"instance": entry})).status_code == 200
        held_back = await bob.post(url, json={"instance": entry})
        newcomer = await carol.post(url, json={"instance": entry})
    assert held_back.status_code == 429
    assert held_back.json()["error"] == "too many tests; try again later"
    assert int(held_back.headers["retry-after"]) > 0
    assert newcomer.status_code == 200


async def test_a_failed_test_frees_its_slot(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    site.state.test_slots = InstanceTestSlots(1)

    async def broken(*_: object, **__: object) -> ProbeResult:
        raise RuntimeError("the test broke")

    monkeypatch.setattr(inst, "run_test", broken)
    body = {"instance": arr()}
    async with site.client() as c:
        with pytest.raises(RuntimeError, match="the test broke"):
            await c.post("/api/v1/instances/test", json=body)
        assert site.state.test_slots.take()
        site.state.test_slots.release()
        monkeypatch.undo()
        second = await c.post("/api/v1/instances/test", json=body)
    assert second.json()["state"] == "ok"


def test_the_written_document_round_trips(site: Site) -> None:
    raw = (
        b"server:\n  trusted_proxies: ['192.0.2.0/24']\n  allowed_hosts: [mcparr.example.com]\n"
        b"instances:\n- kind: fakearr\n  name: main\n  url: http://192.0.2.10:8989\n"
        b"  credential:\n    api_key: {file: /run/secrets/key, format: dotenv, key: KEY}\n"
    )
    config = inst.parse_bytes(raw, FAKE_SERVICE_KINDS, TOOLS)
    written = inst.write_config(site.data_dir, config, inst.read_config_bytes(site.data_dir))
    assert inst.parse_bytes(written, FAKE_SERVICE_KINDS, TOOLS) == config


def test_a_hand_edit_since_the_read_is_kept_and_the_write_refused(site: Site) -> None:
    # #23: the file is compared with what the change was planned against just before it is
    # replaced, so a hand edit in between is not overwritten, and no backup is written over.
    path = site.data_dir / CONFIG_FILE
    path.write_bytes(b"server:\n  port: 9797\n")
    planned = inst.read_config_bytes(site.data_dir)
    config = inst.parse_bytes(planned, FAKE_SERVICE_KINDS, TOOLS)
    path.write_bytes(b"server:\n  port: 9798\n")
    with pytest.raises(inst.InstanceError) as refused:
        inst.write_config(site.data_dir, config, planned)
    assert refused.value.status == 409
    assert path.read_bytes() == b"server:\n  port: 9798\n"
    assert not (site.data_dir / inst.BACKUP_FILE).exists()


async def test_a_hand_edit_during_a_save_writes_nothing(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The edit lands after the save read config.yaml and before it writes: no credential file
    # is written either, so no stored value is left without its config (#20, #23).
    async with site.client() as c:
        await create(c, arr())
        stored = site.stored()
        rev = await revision(c)
        edited = (site.data_dir / CONFIG_FILE).read_text() + "# a hand edit\n"
        checked = inst.check_references

        def edit_then_check(*args: Any) -> None:
            (site.data_dir / CONFIG_FILE).write_text(edited)
            checked(*args)

        monkeypatch.setattr(inst, "check_references", edit_then_check)
        response = await c.post(
            "/api/v1/instances",
            json={
                "revision": rev,
                "instance": arr("second", value="fake-second-0004"),
            },
        )
    assert response.status_code == 409
    assert (site.data_dir / CONFIG_FILE).read_text() == edited
    assert site.stored() == stored


# --- the draft parser ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ("not an object", "must be an object"),
        ({**arr(), "kind": 5}, "kind must be text"),
        ({**arr(), "name": "x" * 65}, "1 to 32 characters"),
        ({**arr(), "url": 5}, "url must be text"),
        ({**arr(), "enabled": "yes"}, "enabled must be true or false"),
        ({**arr(), "options": []}, "options must be an object"),
        ({**arr(), "credential": []}, "credential must be an object"),
        ({**arr(), "credential": {f"p{i}": {"source": "stored"} for i in range(17)}}, "at most 16"),
        ({**arr(), "credential": {"api_key": "plain"}}, "must be an object"),
        ({**arr(), "credential": {"api_key": {"source": "stored", "x": 1}}}, "unknown fields"),
        ({**arr(), "credential": {"api_key": {"source": "env", "x": 1}}}, "unknown fields"),
        ({**arr(), "credential": {"api_key": {"source": "file", "x": 1}}}, "unknown fields"),
        (
            {**arr(), "credential": {"api_key": {"source": "file", "file": "/k", "format": "xml"}}},
            "format",
        ),
        ({**arr(), "credential": {"api_key": {"source": "stored", "value": 5}}}, "must be text"),
    ],
)
def test_the_draft_parser_refuses_malformed_forms(data: object, message: str) -> None:
    with pytest.raises(inst.InstanceError, match=message) as caught:
        inst.parse_draft(data)
    assert caught.value.status == 400


def test_a_file_reference_draft_becomes_a_reference() -> None:
    draft = inst.parse_draft(
        {
            **arr(),
            "url": "",
            "credential": {
                "api_key": {"source": "file", "file": "/run/k.env", "format": "dotenv", "key": "K"}
            },
        }
    )
    assert "url" not in draft.entry
    assert draft.entry["credential"] == {
        "api_key": {"file": "/run/k.env", "format": "dotenv", "key": "K"}
    }
    assert draft.new_values == {}


async def test_a_file_reference_is_listed_without_its_contents(tmp_path: Path) -> None:
    key_file = tmp_path / "key.txt"
    key_file.write_text(SECRET + "\n")
    (tmp_path / "data").mkdir()
    site = Site(tmp_path / "data")
    instance = {**arr(), "credential": {"api_key": {"source": "file", "file": str(key_file)}}}
    async with site.client() as c:
        assert (await create(c, instance)).status_code == 201
        listed = (await c.get("/api/v1/instances")).text
    assert SECRET not in listed
    assert json.loads(listed)["instances"][0]["credential"]["api_key"] == {
        "source": "file",
        "file": str(key_file),
        "format": "raw",
        "key": None,
    }


async def test_an_unknown_instance_cannot_be_edited_or_tested(site: Site) -> None:
    async with site.client() as c:
        edited = await c.put(
            "/api/v1/instances/ghost",
            json={"revision": await revision(c), "instance": arr("ghost")},
        )
        tested = await c.post(
            "/api/v1/instances/test", json={"instance": arr(), "original": "ghost"}
        )
        bad_original = await c.post(
            "/api/v1/instances/test", json={"instance": arr(), "original": 5}
        )
    assert edited.status_code == 404
    assert tested.status_code == 404
    assert bad_original.status_code == 400


# --- review round 1 on #18 ----------------------------------------------------------------------

VICTIM = "http://198.51.100.9:8989"


async def test_a_save_replaces_the_stale_binding_of_a_hand_deleted_instance(site: Site) -> None:
    async with site.client() as c:
        await create(c, arr())
        await create(c, arr("victim", url=VICTIM, value="fake-victim-key-0002"))
        # A hand edit deletes victim; its binding stays in the database.
        document = site.config()
        document["instances"] = [i for i in document["instances"] if i["name"] != "victim"]
        (site.data_dir / CONFIG_FILE).write_text(yaml.safe_dump(document))
        assert site.db.is_bound("stored:victim.api_key", "http://198.51.100.9:8989")
        # A rename to that name is a new binding the save writes, never the old one reused: the
        # old one is dropped, and main's binding goes with main's name.
        renamed = await c.put(
            "/api/v1/instances/main",
            json={"revision": await revision(c), "instance": arr("victim", url=VICTIM, value=None)},
        )
    assert renamed.status_code == 200
    assert site.db.is_bound("stored:victim.api_key", "http://198.51.100.9:8989")
    assert not site.db.is_bound("stored:main.api_key", "http://192.0.2.10:8989")
    assert site.runtime().credentials_for("victim", site.db) == {"api_key": SECRET}


async def test_a_stored_value_is_bound_to_one_origin_only(site: Site) -> None:
    async with site.client() as c:
        await create(c, arr())
        moved = arr(url=VICTIM, value=None)
        await c.put(
            "/api/v1/instances/main",
            json={"revision": await revision(c), "instance": moved},
        )
        assert not site.db.is_bound("stored:main.api_key", "http://192.0.2.10:8989")
        assert site.db.is_bound("stored:main.api_key", "http://198.51.100.9:8989")
        # Moving back is a new confirmation by the save: the other address's binding is gone.
        back = await c.put(
            "/api/v1/instances/main",
            json={"revision": await revision(c), "instance": arr(value=None)},
        )
    assert back.status_code == 200
    assert site.db.is_bound("stored:main.api_key", "http://192.0.2.10:8989")
    assert not site.db.is_bound("stored:main.api_key", "http://198.51.100.9:8989")


async def test_a_source_swap_drops_the_stored_value_and_its_binding(tmp_path: Path) -> None:
    site = Site(tmp_path, env={"ARR_KEY": SECRET})
    async with site.client() as c:
        await create(c, arr())
        swapped = {**arr(), "credential": {"api_key": {"source": "env", "env": "ARR_KEY"}}}
        response = await c.put(
            "/api/v1/instances/main",
            json={"revision": await revision(c), "instance": swapped},
        )
    assert response.status_code == 200
    assert site.stored() == {}
    assert not site.db.is_bound("stored:main.api_key", "http://192.0.2.10:8989")


def retired(site: Site) -> dict[str, Any]:
    data = json.loads((site.data_dir / CREDENTIAL_FILE).read_text())
    found = data.get("retired", {})
    assert isinstance(found, dict)
    return found


async def test_a_replaced_stored_value_is_still_held_but_never_sent(site: Site) -> None:
    # #148: an app's log can still hold the value it replaced.
    async with site.client() as c:
        await create(c, arr())
        before = time.time()
        saved = await c.put(
            "/api/v1/instances/main",
            json={
                "revision": await revision(c),
                "instance": arr(value="fake-new-key-0005"),
            },
        )
        after = time.time()
    assert saved.status_code == 200
    [entry] = retired(site)["main"]
    assert entry["value"] == SECRET
    assert before + 30 * 86_400 - 1 <= entry["until"] <= after + 30 * 86_400
    runtime = site.runtime()
    assert sorted(runtime.held_values()) == sorted([SECRET, "fake-new-key-0005"])
    assert runtime.credentials_for("main", site.db) == {"api_key": "fake-new-key-0005"}
    # Saving again without a new value changes nothing.
    async with site.client() as c:
        again = await c.put(
            "/api/v1/instances/main",
            json={"revision": await revision(c), "instance": arr(value=None, enabled=False)},
        )
    assert again.status_code == 200
    assert [e["value"] for e in retired(site)["main"]] == [SECRET]


async def test_old_values_follow_a_rename_and_go_with_the_instance(site: Site) -> None:
    async with site.client() as c:
        await create(c, arr())
        await c.put(
            "/api/v1/instances/main",
            json={
                "revision": await revision(c),
                "instance": arr(value="fake-new-key-0005"),
            },
        )
        await c.put(
            "/api/v1/instances/main",
            json={
                "revision": await revision(c),
                "instance": arr("renamed", value=None),
            },
        )
        assert [e["value"] for e in retired(site)["renamed"]] == [SECRET]
        assert "main" not in retired(site)
        deleted = await c.request(
            "DELETE", "/api/v1/instances/renamed", json={"revision": await revision(c)}
        )
    assert deleted.status_code == 200
    assert retired(site) == {}
    assert site.runtime().held_values() == []


async def test_a_rename_with_a_new_value_holds_the_old_one_under_the_new_name(site: Site) -> None:
    async with site.client() as c:
        await create(c, arr())
        saved = await c.put(
            "/api/v1/instances/main",
            json={
                "revision": await revision(c),
                "instance": arr("renamed", value="fake-new-key-0005"),
            },
        )
    assert saved.status_code == 200
    assert [e["value"] for e in retired(site)["renamed"]] == [SECRET]
    assert "main" not in retired(site)


@pytest.mark.parametrize("fails", [False, True])
async def test_a_stored_user_name_changed_in_the_interface_stays_a_user_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    # #333: the old user name is held as one, flagged in the file; the old password is a
    # credential. The masker finds the old user name as main does.
    def login(user: str, password: str) -> dict[str, Any]:
        stored = {"source": "stored"}
        return {
            "kind": "fakelogin",
            "name": "router",
            "url": "http://192.0.2.13:8080",
            "credential": {
                "username": {**stored, "value": user},
                "password": {**stored, "value": password},
            },
            "options": {},
        }

    fakelogin = ServiceKind(
        schema=FAKE_KINDS["fakelogin"],
        request_list=RequestList(kind="fakelogin", rules=()),
        probe=None,
    )
    site = Site(tmp_path, kinds={**FAKE_SERVICE_KINDS, "fakelogin": fakelogin})
    async with site.client() as c:
        created = await create(c, login("admin", "fake-r-pass-0001"))
        assert created.status_code == 201, created.text
        if fails:
            # The interim file, left when a second credential write fails, marks it the same way
            # (here it is the final file, so none is needed).
            calls: list[int] = []

            def first_only(*args: Any) -> None:
                calls.append(1)
                if len(calls) > 1:
                    raise OSError(28, "No space left on device")
                save_credential_file(*args)

            monkeypatch.setattr(api, "save_credential_file", first_only)
        saved = await c.put(
            "/api/v1/instances/router",
            json={
                "revision": await revision(c),
                "instance": login("operator", "fake-r-pass-0002"),
            },
        )
    assert saved.status_code == 200
    entries = {e["value"]: e.get("user_name") for e in retired(site)["router"]}
    assert entries == {"admin": True, "fake-r-pass-0001": None}
    assert "admin" in site.runtime().held_user_names()


async def test_a_source_swap_holds_the_dropped_stored_value(tmp_path: Path) -> None:
    site = Site(tmp_path, env={"ARR_KEY": "fake-env-key-0006"})
    async with site.client() as c:
        await create(c, arr())
        swapped = {**arr(), "credential": {"api_key": {"source": "env", "env": "ARR_KEY"}}}
        await c.put(
            "/api/v1/instances/main",
            json={"revision": await revision(c), "instance": swapped},
        )
    assert [e["value"] for e in retired(site)["main"]] == [SECRET]
    assert sorted(site.runtime().held_values()) == sorted([SECRET, "fake-env-key-0006"])


async def test_zero_days_keeps_no_old_value(site: Site) -> None:
    (site.data_dir / CONFIG_FILE).write_text(
        yaml.safe_dump({"server": {"changed_credentials_held_days": 0}}), encoding="utf-8"
    )
    async with site.client() as c:
        await create(c, arr())
        await c.put(
            "/api/v1/instances/main",
            json={
                "revision": await revision(c),
                "instance": arr(value="fake-new-key-0005"),
            },
        )
    assert retired(site) == {}


async def test_a_file_reference_that_cannot_be_read_is_refused_and_writes_nothing(
    site: Site,
) -> None:
    probe = {**arr(), "credential": {"api_key": {"source": "file", "file": "/nonexistent/key"}}}
    async with site.client() as c:
        saved = await create(c, probe)
        tested = await c.post("/api/v1/instances/test", json={"instance": probe})
    for response in (saved, tested):
        assert response.status_code == 400
    assert not (site.data_dir / CONFIG_FILE).exists()


@pytest.mark.parametrize("step", ["create", "rename", "delete"])
async def test_a_failed_write_leaves_files_a_reload_accepts(
    site: Site, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    async with site.client() as c:
        await create(c, arr())
        before = (site.data_dir / CONFIG_FILE).read_text()

        def fail(*args: Any, **kwargs: Any) -> bytes:
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(inst, "write_config", fail)
        if step == "create":
            response = await create(c, arr("second", value="fake-second-0004"))
        elif step == "rename":
            response = await c.put(
                "/api/v1/instances/main",
                json={
                    "revision": await revision(c),
                    "instance": arr("renamed", value=None),
                },
            )
        else:
            response = await c.request(
                "DELETE", "/api/v1/instances/main", json={"revision": await revision(c)}
            )
    assert response.status_code == 500
    assert "could not be written" in response.json()["error"]
    assert (site.data_dir / CONFIG_FILE).read_text() == before
    assert site.runtime().credentials_for("main", site.db) == {"api_key": SECRET}


async def test_test_reports_an_unusable_path_without_failing(site: Site) -> None:
    for folder in ("/" + "x" * 5000, "/dev/null/below"):
        entry = {"kind": "fakefile", "name": "files", "options": {"folder": folder}}
        async with site.client() as c:
            response = await c.post("/api/v1/instances/test", json={"instance": entry})
        assert response.status_code == 200
        assert response.json()["state"] == "error"


async def test_a_failed_path_test_is_logged_with_the_path_the_page_shows(
    site: Site, caplog: pytest.LogCaptureFixture
) -> None:
    entry = {"kind": "fakefile", "name": "files", "options": {"folder": "/srv/missing"}}
    with caplog.at_level(logging.INFO, logger="mcparr"):
        async with site.client() as c:
            response = await c.post("/api/v1/instances/test", json={"instance": entry})
    detail = response.json()["detail"]
    assert "/srv/missing" in detail
    logged = [r.getMessage() for r in caplog.records if "tested:" in r.getMessage()]
    assert logged == [f"instance files tested: error [not found] ({detail})"]


async def test_a_symlinked_config_is_written_through(site: Site, tmp_path: Path) -> None:
    real = tmp_path / "mounted-config.yaml"
    real.write_text("server:\n  port: 9999\n")
    (site.data_dir / CONFIG_FILE).symlink_to(real)
    async with site.client() as c:
        assert (await create(c, arr())).status_code == 201
    assert (site.data_dir / CONFIG_FILE).is_symlink()
    assert "main" in real.read_text()


# --- a confirmed Test counts for the Save that follows it (#102) ---------------------------------


# --- an address changed by hand ------------------------------------------------------------------


def hand_edit(site: Site, **changes: Any) -> None:
    """Change the saved instance in config.yaml as a person with a text editor would."""
    document = site.config()
    document["instances"][0].update(changes)
    (site.data_dir / CONFIG_FILE).write_text(yaml.safe_dump(document))


async def confirm(c: httpx.AsyncClient, name: str = "main", **body: Any) -> httpx.Response:
    return await c.post(
        f"/api/v1/instances/{name}/confirm", json={"revision": await revision(c), **body}
    )


async def listed(c: httpx.AsyncClient) -> dict[str, Any]:
    instances: list[dict[str, Any]] = (await c.get("/api/v1/instances")).json()["instances"]
    return instances[0]


async def test_an_address_changed_by_hand_gets_no_credential_until_it_is_confirmed(
    site: Site,
) -> None:
    async with site.client() as c:
        await create(c, arr())
        hand_edit(site, url=VICTIM)
        assert (await listed(c))["confirmed"] is False
        assert site.runtime().credentials_for("main", site.db) is None
        confirmed = await confirm(c)
        assert confirmed.status_code == 200
        assert confirmed.json()["instance"]["confirmed"] is True
        assert (await listed(c))["confirmed"] is True
    assert site.db.is_bound("stored:main.api_key", "http://198.51.100.9:8989")
    assert not site.db.is_bound("stored:main.api_key", "http://192.0.2.10:8989")
    assert site.runtime().credentials_for("main", site.db) == {"api_key": SECRET}
    assert SECRET not in confirmed.text


async def test_a_save_that_changes_something_else_does_not_confirm_a_hand_edited_address(
    site: Site,
) -> None:
    async with site.client() as c:
        await create(c, arr())
        hand_edit(site, url=VICTIM)
        saved = await c.put(
            "/api/v1/instances/main",
            json={
                "revision": await revision(c),
                "instance": arr(url=VICTIM, value=None, enabled=False),
            },
        )
        assert saved.status_code == 200
        assert saved.json()["instance"]["confirmed"] is False
        assert (await listed(c))["confirmed"] is False
        assert site.runtime().credentials_for("main", site.db) is None
        # The form that names a different address is a change of address: that save confirms it.
        moved = await c.put(
            "/api/v1/instances/main",
            json={
                "revision": await revision(c),
                "instance": arr(url="http://192.0.2.77:8989", value=None),
            },
        )
    assert moved.json()["instance"]["confirmed"] is True
    assert site.db.is_bound("stored:main.api_key", "http://192.0.2.77:8989")


async def test_confirming_names_the_revision_it_was_shown(site: Site) -> None:
    async with site.client() as c:
        await create(c, arr())
        shown = await revision(c)
        hand_edit(site, url=VICTIM)  # the file changed after the page was loaded
        late = await c.post("/api/v1/instances/main/confirm", json={"revision": shown})
        unknown = await confirm(c, "nobody")
    assert late.status_code == 409
    assert unknown.status_code == 404
    assert not site.db.is_bound("stored:main.api_key", "http://198.51.100.9:8989")


async def test_a_hand_edit_just_before_the_binding_is_not_confirmed_unseen(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with site.client() as c:
        await create(c, arr())
        hand_edit(site, url=VICTIM)
        planned = inst.plan_confirm

        def edit_after_planning(*args: Any) -> Any:
            found = planned(*args)
            hand_edit(site, url="http://192.0.2.66:8989")
            return found

        monkeypatch.setattr(inst, "plan_confirm", edit_after_planning)
        response = await confirm(c)
    assert response.status_code == 409
    for origin in (VICTIM, "http://192.0.2.66:8989"):
        assert not site.db.is_bound("stored:main.api_key", origin)


async def test_confirming_a_confirmed_instance_changes_nothing(site: Site) -> None:
    async with site.client() as c:
        await create(c, arr())
        again = await confirm(c)
    assert again.status_code == 200
    assert again.json()["instance"]["confirmed"] is True
    assert site.db.is_bound("stored:main.api_key", "http://192.0.2.10:8989")


async def test_an_env_reference_changed_by_hand_is_confirmed_by_the_click(tmp_path: Path) -> None:
    site = Site(tmp_path, env={"ARR_KEY": SECRET})
    async with site.client() as c:
        await create(c, {**arr(), "credential": {"api_key": {"source": "env", "env": "ARR_KEY"}}})
        hand_edit(site, url=VICTIM)
        assert site.runtime().credentials_for("main", site.db) is None
        assert (await confirm(c)).status_code == 200
    assert site.runtime().credentials_for("main", site.db) == {"api_key": SECRET}


async def test_test_sends_the_credential_to_an_unsaved_address_and_confirms_nothing(
    site: Site,
) -> None:
    async with site.client() as c:
        await create(c, arr())
        result = await c.post(
            "/api/v1/instances/test",
            json={"instance": arr(url=VICTIM, value=None), "original": "main"},
        )
        hand_edit(site, url="http://192.0.2.88:8989")
        await c.post(
            "/api/v1/instances/test",
            json={"instance": arr(url="http://192.0.2.88:8989", value=None), "original": "main"},
        )
        shown = await listed(c)
    assert result.json()["state"] == "ok"
    assert [str(r.url) for r in site.net.requests] == [
        f"{VICTIM}/api/v3/system/status",
        "http://192.0.2.88:8989/api/v3/system/status",
    ]
    assert {r.headers["x-api-key"] for r in site.net.requests} == {SECRET}
    assert shown["confirmed"] is False
    assert not site.db.is_bound("stored:main.api_key", "http://198.51.100.9:8989")
    assert not site.db.is_bound("stored:main.api_key", "http://192.0.2.88:8989")


async def test_long_values_changed_again_keep_the_credential_file_readable(site: Site) -> None:
    values = [f"fake{i:02d}" + "é" * 4090 for i in range(3)]
    async with site.client() as c:
        await create(c, arr(value=values[0]))
        for value in values[1:]:
            saved = await c.put(
                "/api/v1/instances/main",
                json={
                    "revision": await revision(c),
                    "instance": arr(value=value),
                },
            )
            assert saved.status_code == 200
        listed = await c.get("/api/v1/instances")
    assert listed.status_code == 200
    assert "error" not in listed.json() or not listed.json()["error"]
    assert (site.data_dir / CREDENTIAL_FILE).stat().st_size <= 64 * 1024
    assert site.runtime().resolved["main"]["api_key"].value == values[-1]


async def test_a_value_too_long_for_the_credential_file_is_refused(site: Site) -> None:
    async with site.client() as c:
        for name in ("one", "two"):
            await create(c, arr(name, value="é" * 4096))
        before = (site.data_dir / CREDENTIAL_FILE).read_bytes()
        refused = await c.post(
            "/api/v1/instances",
            json={
                "revision": await revision(c),
                "instance": arr("three", value="é" * 4096),
            },
        )
    assert refused.status_code == 422
    assert "too large" in refused.json()["error"]
    assert (site.data_dir / CREDENTIAL_FILE).read_bytes() == before


async def test_a_save_that_changes_nothing_leaves_the_credential_file(site: Site) -> None:
    async with site.client() as c:
        await create(c, arr())
        path = site.data_dir / CREDENTIAL_FILE
        before = path.stat().st_mtime_ns
        saved = await c.put(
            "/api/v1/instances/main",
            json={"revision": await revision(c), "instance": arr(value=None)},
        )
    assert saved.status_code == 200
    assert path.stat().st_mtime_ns == before


async def test_a_rename_too_long_to_write_beside_the_old_name_is_refused(site: Site) -> None:
    # A rename writes the new name's values beside the old name's before config.yaml changes.
    async with site.client() as c:
        await create(c, arr("one", value="é" * 4096))
        await create(c, arr(value="è" * 4096))
        before = (site.data_dir / CREDENTIAL_FILE).read_bytes()
        refused = await c.put(
            "/api/v1/instances/main",
            json={
                "revision": await revision(c),
                "instance": arr("renamed", value="ê" * 4096),
            },
        )
    assert refused.status_code == 422
    assert "too large" in refused.json()["error"]
    assert (site.data_dir / CREDENTIAL_FILE).read_bytes() == before


def _fail(*args: Any, **kwargs: Any) -> bytes:
    raise OSError(28, "No space left on device")


async def test_a_failed_create_leaves_no_stored_value_behind(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #20: the credential file is written first; when config.yaml then cannot be, it is put
    # back, so the new value is not kept with no instance.
    async with site.client() as c:
        await create(c, arr())
        before = (site.data_dir / CREDENTIAL_FILE).read_bytes()
        monkeypatch.setattr(inst, "write_config", _fail)
        failed = await create(c, arr("ghost", value="fake-ghost-0005"))
    assert failed.status_code == 500
    assert (site.data_dir / CREDENTIAL_FILE).read_bytes() == before


async def test_a_hand_edit_during_the_write_leaves_no_stored_value_behind(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The edit lands after the credential file is written and before config.yaml is replaced:
    # write_config's own check refuses it, and the credential file is put back (#20, #23).
    async with site.client() as c:
        await create(c, arr())
        before = (site.data_dir / CREDENTIAL_FILE).read_bytes()
        edited = (site.data_dir / CONFIG_FILE).read_text() + "# a hand edit\n"
        saved = save_credential_file

        def save_then_edit(*args: Any) -> None:
            saved(*args)
            (site.data_dir / CONFIG_FILE).write_text(edited)

        monkeypatch.setattr(api, "save_credential_file", save_then_edit)
        response = await create(c, arr("ghost", value="fake-ghost-0005"))
    assert response.status_code == 409
    assert (site.data_dir / CONFIG_FILE).read_text() == edited
    assert (site.data_dir / CREDENTIAL_FILE).read_bytes() == before


async def test_a_replaced_value_is_held_whatever_step_fails(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    # R4: the interim file holds the value it replaces, so when config.yaml cannot be written
    # and the credential file cannot be put back either, the old value is still removed.
    async with site.client() as c:
        await create(c, arr())
        saved = save_credential_file
        calls: list[int] = []

        def first_only(*args: Any) -> None:
            calls.append(1)
            if len(calls) > 1:
                raise OSError(28, "No space left on device")
            saved(*args)

        monkeypatch.setattr(api, "save_credential_file", first_only)
        monkeypatch.setattr(inst, "write_config", _fail)
        response = await c.put(
            "/api/v1/instances/main",
            json={
                "revision": await revision(c),
                "instance": arr(value="fake-new-key-0005"),
            },
        )
    assert response.status_code == 500
    assert len(calls) == 2
    assert site.stored()["main"] == {"api_key": "fake-new-key-0005"}
    assert SECRET in site.runtime().held_values()


async def test_an_instance_removed_by_hand_keeps_its_stored_value(site: Site) -> None:
    # A save of another instance leaves it alone: restoring the entry brings the instance back.
    async with site.client() as c:
        await create(c, arr())
        await create(c, arr("other", value="fake-other-0006"))
        full = (site.data_dir / CONFIG_FILE).read_text()
        config = site.config()
        config["instances"] = [i for i in config["instances"] if i["name"] != "other"]
        (site.data_dir / CONFIG_FILE).write_text(yaml.safe_dump(config))
        saved = await c.put(
            "/api/v1/instances/main",
            json={"revision": await revision(c), "instance": arr(value=None)},
        )
    assert saved.status_code == 200
    assert site.stored()["other"] == {"api_key": "fake-other-0006"}
    (site.data_dir / CONFIG_FILE).write_text(full)
    assert site.runtime().credentials_for("other", site.db) == {"api_key": "fake-other-0006"}


async def test_a_save_that_stores_nothing_new_still_drops_expired_values(site: Site) -> None:
    # #148: a save writes the credential file when only its old values change.
    async with site.client() as c:
        await create(c, arr())
        await c.put(
            "/api/v1/instances/main",
            json={
                "revision": await revision(c),
                "instance": arr(value="fake-new-key-0005"),
            },
        )
        path = site.data_dir / CREDENTIAL_FILE
        data = json.loads(path.read_text())
        data["retired"]["main"][0]["until"] = 1000
        path.write_text(json.dumps(data))
        saved = await c.put(
            "/api/v1/instances/main",
            json={"revision": await revision(c), "instance": arr(value=None, enabled=False)},
        )
    assert saved.status_code == 200
    assert retired(site) == {}


async def test_a_failure_after_the_config_is_written_keeps_both_values(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A rename with a new value whose last credential write fails: the config names the new
    # instance, which resolves; the old value is still stored, so still removed from answers.
    async with site.client() as c:
        await create(c, arr())
        rev = await revision(c)
        calls: list[int] = []

        def first_only(*args: Any) -> None:
            calls.append(1)
            if len(calls) > 1:
                raise OSError(28, "No space left on device")
            save_credential_file(*args)

        monkeypatch.setattr(api, "save_credential_file", first_only)
        response = await c.put(
            "/api/v1/instances/main",
            json={
                "revision": rev,
                "instance": arr("renamed", value="fake-new-key-0005"),
            },
        )
    assert response.status_code == 500
    assert [i["name"] for i in site.config()["instances"]] == ["renamed"]
    runtime = site.runtime()
    assert runtime.credentials_for("renamed", site.db) == {"api_key": "fake-new-key-0005"}
    assert SECRET in runtime.held_values()


async def test_a_test_refused_as_over_the_limit_frees_its_slot(site: Site) -> None:
    site.state.tests = auth.RateLimiter(per_client=1, overall=100, window_seconds=600)
    site.state.test_slots = InstanceTestSlots(1)
    body = {"instance": arr()}
    async with site.client() as c:
        ok = await c.post("/api/v1/instances/test", json=body)
        refused = [await c.post("/api/v1/instances/test", json=body) for _ in range(3)]
    assert ok.json()["state"] == "ok"
    assert {r.json()["error"] for r in refused} == {"too many tests; try again later"}
    assert site.state.test_slots.take()


# --- a file source may not read MCParr's own files ---------------------------------------


def _own_file_instance(path: Path, **extra: Any) -> dict[str, Any]:
    source = {"source": "file", "file": str(path), "format": "raw"}
    return {**arr(), "credential": {"api_key": source}, **extra}


@pytest.mark.parametrize("enabled", [True, False])
async def test_save_and_test_refuse_a_file_source_naming_an_own_file(
    site: Site, tmp_path: Path, enabled: bool
) -> None:
    link = tmp_path / "elsewhere"
    link.symlink_to(site.data_dir, target_is_directory=True)
    hard = tmp_path / "hard"
    os.link(site.data_dir / "mcparr.db", hard)
    for path in (
        hard,
        site.data_dir / CREDENTIAL_FILE,
        site.data_dir / "mcparr.db",
        site.data_dir / CONFIG_FILE,
        link / CREDENTIAL_FILE,
        site.data_dir / "sub" / ".." / CREDENTIAL_FILE,
    ):
        instance = _own_file_instance(path, enabled=enabled)
        async with site.client() as c:
            saved = await create(c, instance)
            tested = await c.post("/api/v1/instances/test", json={"instance": instance})
        assert saved.status_code == 400
        assert "MCParr's own files" in saved.json()["error"]
        assert tested.status_code == 400
        assert "MCParr's own files" in tested.json()["error"]
    assert site.net.requests == []
    assert not (site.data_dir / CONFIG_FILE).exists()


async def test_save_accepts_a_key_file_kept_in_the_data_directory(
    site: Site,
) -> None:
    key = site.data_dir / "arr.key"
    key.write_text(SECRET, encoding="utf-8")
    async with site.client() as c:
        assert (await create(c, _own_file_instance(key))).status_code == 201


async def test_a_save_made_while_default_is_revoked_does_not_bring_it_back(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #464: the save read the credential file, then the command line revoked `default`; the save's
    # write of the stored value must not put the hash back from the file it read.
    from mcparr.tokens import replace_default, revoke_token
    from mcparr.web import api

    replace_default(site.data_dir)
    read = api._workspace

    armed: list[bool] = []

    def meanwhile(state: api.WebState) -> Any:
        found = read(state)
        if armed:
            armed.clear()
            revoke_token(site.data_dir, "default")
        return found

    monkeypatch.setattr(api, "_workspace", meanwhile)
    async with site.client() as c:
        current = await revision(c)
        armed.append(True)
        saved = await c.post("/api/v1/instances", json={"revision": current, "instance": arr()})
        assert saved.status_code == 201, saved.text
        assert not armed
    credentials = read_credential_file(site.data_dir / "credentials.json")
    assert credentials.stored == {"main": {"api_key": SECRET}}
    assert credentials.mcp_token_sha256 is None


# --- a save keeps what is stored (#682) ---------------------------------------------------------


def _stored_sets(schema: KindSchema) -> list[tuple[str, ...]]:
    """Each set of parts an instance of ``schema`` may have stored, but for none at all."""
    parts = sorted(schema.credential_parts)
    sets = []
    for size in range(1, len(parts) + 1):
        for chosen in map(set, itertools.combinations(parts, size)):
            alternatives = chosen & set().union(*schema.alternative_parts)
            together = chosen & schema.together_parts
            if (
                schema.required_parts <= chosen
                and (not schema.alternative_parts or alternatives in schema.alternative_parts)
                and (not together or together == schema.together_parts)
            ):
                sets.append(tuple(sorted(chosen)))
    return sets


STORED_CASES = [
    pytest.param(name, parts, id=f"{name}-{'+'.join(parts)}")
    for name, kind in KINDS.items()
    for parts in _stored_sets(kind.schema)
]


def test_every_kind_with_a_credential_has_a_stored_case() -> None:
    with_credential = {name for name, kind in KINDS.items() if kind.schema.credential_parts}
    assert {case.values[0] for case in STORED_CASES} == with_credential


@pytest.mark.parametrize(("kind", "parts"), STORED_CASES)
async def test_a_save_with_no_value_keeps_each_stored_value(
    tmp_path: Path, kind: str, parts: tuple[str, ...]
) -> None:
    site = Site(tmp_path, kinds=KINDS)
    values = {part: f"fake-{part.replace('_', '-')}-0000" for part in parts}
    typed = {part: {"source": "stored", "value": value} for part, value in values.items()}
    kept = {part: {"source": "stored"} for part in parts}
    base = {"kind": kind, "name": "main", "url": URL, "credential": kept, "options": {}}
    changes: list[dict[str, Any]] = [
        {},
        {"enabled": False},
        {"url": "http://192.0.2.99:8989"},
        {"name": "renamed", "friendly_name": "Fake app"},
    ]
    async with site.client() as c:
        made = await create(c, {**base, "credential": typed})
        assert made.status_code == 201, made.text
        previous = "main"
        for change in changes:
            saved = await c.put(
                f"/api/v1/instances/{previous}",
                json={"revision": await revision(c), "instance": {**base, **change}},
            )
            assert saved.status_code == 200, saved.text
            previous = change.get("name", previous)
            assert site.stored() == {previous: values}, change
            view = saved.json()["instance"]["credential"]
            assert view == {part: {"source": "stored", "set": True} for part in parts}
        confirmed = await confirm(c, previous)
        assert confirmed.status_code == 200
        assert site.stored() == {previous: values}


@pytest.mark.parametrize("name", ["main", "renamed"])
@pytest.mark.parametrize("left_out", [True, False], ids=["not set", "env"])
async def test_a_save_that_removes_a_stored_value_logs_its_label_alone(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, left_out: bool, name: str
) -> None:
    site = Site(tmp_path, env={"FAKE_KEY": "fake-env-key-0000"}, kinds=KINDS)
    base = {"kind": "shelfmark", "name": "main", "url": URL, "options": {}}
    stored = {"api_key": {"source": "stored", "value": SECRET}}
    after = {} if left_out else {"api_key": {"source": "env", "env": "FAKE_KEY"}}
    async with site.client() as c:
        await create(c, {**base, "credential": stored})
        for credential, to in (({"api_key": {"source": "stored"}}, "main"), (after, name)):
            caplog.clear()
            with caplog.at_level(logging.INFO, logger="mcparr"):
                saved = await c.put(
                    "/api/v1/instances/main",
                    json={
                        "revision": await revision(c),
                        "instance": {**base, "name": to, "credential": credential},
                    },
                )
            assert saved.status_code == 200, saved.text
            removed = [m for m in caplog.messages if "removed its stored" in m]
            expected = f"instance {to}: the save removed its stored {part_label('api_key')}"
            assert removed == ([expected] if credential is after else [])
            assert SECRET not in caplog.text
    assert site.stored() == {}


@pytest.mark.parametrize(
    ("kind", "parts", "sentence"),
    [
        ("qbittorrent", (), "Give one credential: User name and Password, or API key."),
        (
            "qbittorrent",
            ("username", "api_key"),
            "Give one credential: User name and Password, or API key.",
        ),
        ("transmission", ("username",), "Give User name and Password together, or neither."),
        ("threadfin", ("password",), "Give User name and Password together, or neither."),
    ],
)
async def test_parts_that_do_not_go_together_are_marked_at_the_credential(
    tmp_path: Path, kind: str, parts: tuple[str, ...], sentence: str
) -> None:
    site = Site(tmp_path, kinds=KINDS)
    credential = {part: {"source": "stored", "value": "fake-value-0000"} for part in parts}
    instance = {"kind": kind, "name": "main", "url": URL, "credential": credential, "options": {}}
    async with site.client() as c:
        checked = await c.post(
            "/api/v1/instances/check", json={"instance": instance, "saving": True}
        )
        saved = await create(c, instance)
    for answer in (checked, saved):
        assert answer.status_code == 400, answer.text
        assert answer.json()["field"] == "credential"
        assert answer.json()["problems"] == [
            {"field": "credential", "key": None, "message": sentence}
        ]

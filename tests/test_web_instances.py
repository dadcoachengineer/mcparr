"""The Instances API (section 7): forms from kinds, saving, deleting, bindings and Test."""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from fake_kinds import FAKE_SERVICE_KINDS

from mcparr.cli import tool_names
from mcparr.config import CONFIG_FILE
from mcparr.credentials import CREDENTIAL_FILE, open_credential_file
from mcparr.db import Database
from mcparr.health import Health
from mcparr.http import HttpApp
from mcparr.runtime import Runtime, load_runtime
from mcparr.service import McpService
from mcparr.web import auth
from mcparr.web import instances as inst
from mcparr.web.api import WebState, build_api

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

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(200, json={"version": "4.0.1.0", "appName": "Fake"})


class Site:
    def __init__(self, data_dir: Path, env: dict[str, str] | None = None) -> None:
        self.data_dir = data_dir
        self.env = env or {}
        open_credential_file(data_dir, create=True)
        self.db = Database(data_dir / "mcparr.db")
        self.net = Net()
        self.state = WebState(
            db=self.db,
            data_dir=data_dir,
            health=Health(),
            kinds=FAKE_SERVICE_KINDS,
            tools=TOOLS,
            env=self.env,
            transport=httpx.MockTransport(self.net.handler),
        )
        runtime = self.runtime()
        service = McpService(runtime=runtime, kinds=FAKE_SERVICE_KINDS, db=self.db, health=Health())
        self.app = HttpApp(service.server, lambda: runtime, build_api(self.state))
        auth.create_admin(self.db, data_dir, "admin", PASSWORD)

    def runtime(self) -> Runtime:
        return load_runtime(
            self.data_dir,
            kinds={k: v.schema for k, v in FAKE_SERVICE_KINDS.items()},
            tools=TOOLS,
            env=self.env,
        )

    @contextlib.asynccontextmanager
    async def client(self) -> AsyncIterator[httpx.AsyncClient]:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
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
    assert kinds["fakearr"]["credential_parts"] == [{"name": "api_key", "required": True}]
    assert "page_size" in kinds["fakearr"]["options"]["properties"]
    assert kinds["fakearr"]["testable"] is True
    assert kinds["fakefile"]["url_required"] is False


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


async def test_a_new_instance_needs_the_password_to_bind_its_credential(site: Site) -> None:
    async with site.client() as c:
        refused = await create(c, arr())
        assert refused.status_code == 403
        assert refused.json()["password_required"] is True
        wrong = await create(c, arr(), password="not-the-password")
        assert wrong.status_code == 403
        assert not (site.data_dir / CONFIG_FILE).exists()
        saved = await create(c, arr(), password=PASSWORD)
        assert saved.status_code == 201
        listed = (await c.get("/api/v1/instances")).json()
    for text in (refused.text, wrong.text, saved.text, json.dumps(listed)):
        assert SECRET not in text
    assert listed["instances"][0]["credential"] == {"api_key": {"source": "stored", "set": True}}
    assert listed["instances"][0]["confirmed"] is True
    assert site.config()["instances"][0]["credential"] == {"api_key": {"stored": True}}
    assert SECRET not in (site.data_dir / CONFIG_FILE).read_text()
    assert site.stored() == {"main": {"api_key": SECRET}}
    runtime = site.runtime()
    assert runtime.credentials_for("main", site.db) == {"api_key": SECRET}


async def test_a_wrong_password_counts_as_a_failed_login(site: Site) -> None:
    site.state.logins = auth.RateLimiter(per_client=2)
    async with site.client() as c:
        for _ in range(2):
            assert (await create(c, arr(), password="wrong-password-00")).status_code == 403
        assert (await create(c, arr(), password=PASSWORD)).status_code == 429


async def test_a_stale_revision_is_refused(site: Site) -> None:
    async with site.client() as c:
        stale = await revision(c)
        assert (await create(c, arr(), password=PASSWORD)).status_code == 201
        response = await c.post(
            "/api/v1/instances",
            json={"revision": stale, "instance": arr("second"), "password": PASSWORD},
        )
    assert response.status_code == 409
    assert [i["name"] for i in site.config()["instances"]] == ["main"]


async def test_editing_keeps_a_stored_value_and_its_binding(site: Site) -> None:
    async with site.client() as c:
        await create(c, arr(), password=PASSWORD)
        edited = await c.put(
            "/api/v1/instances/main",
            json={"revision": await revision(c), "instance": arr(value=None, enabled=False)},
        )
    assert edited.status_code == 200
    assert site.config()["instances"][0]["enabled"] is False
    assert site.stored() == {"main": {"api_key": SECRET}}
    assert (site.data_dir / inst.BACKUP_FILE).exists()
    assert (site.data_dir / CONFIG_FILE).read_text().startswith("# Written by MCParr")


async def test_a_new_url_needs_the_password_again(site: Site) -> None:
    async with site.client() as c:
        await create(c, arr(), password=PASSWORD)
        moved = arr(url="http://192.0.2.99:8989", value=None)
        refused = await c.put(
            "/api/v1/instances/main", json={"revision": await revision(c), "instance": moved}
        )
        assert refused.status_code == 403
        assert site.config()["instances"][0]["url"] == URL
        saved = await c.put(
            "/api/v1/instances/main",
            json={"revision": await revision(c), "instance": moved, "password": PASSWORD},
        )
    assert saved.status_code == 200
    assert site.runtime().credentials_for("main", site.db) == {"api_key": SECRET}


async def test_a_rename_moves_the_stored_value_and_needs_the_password(site: Site) -> None:
    async with site.client() as c:
        await create(c, arr(), password=PASSWORD)
        renamed = arr("renamed", value=None)
        refused = await c.put(
            "/api/v1/instances/main", json={"revision": await revision(c), "instance": renamed}
        )
        assert refused.status_code == 403
        saved = await c.put(
            "/api/v1/instances/main",
            json={"revision": await revision(c), "instance": renamed, "password": PASSWORD},
        )
    assert saved.status_code == 200
    assert site.stored() == {"renamed": {"api_key": SECRET}}
    assert not site.db.is_bound("stored:main.api_key", "http://192.0.2.10:8989")
    assert site.runtime().credentials_for("renamed", site.db) == {"api_key": SECRET}


async def test_deleting_removes_the_instance_its_value_and_bindings(site: Site) -> None:
    async with site.client() as c:
        await create(c, arr(), password=PASSWORD)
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
        ({**arr(), "url": "ftp://192.0.2.10"}, "url"),
        (arr(value=None), "enter a value"),
        (arr(value="  "), "enter a value"),
        (arr(value="two\nlines"), "control characters"),
        ({**arr(), "credential": {"api_key": {"source": "env", "env": "NOT_SET"}}}, "NOT_SET"),
        ({**arr(), "credential": {"api_key": {"source": "magic"}}}, "source"),
        ({**arr(), "options": {"page_size": "many"}}, "page_size"),
        ({**arr(), "extra": 1}, "unknown fields"),
    ],
)
async def test_an_invalid_instance_is_refused_and_nothing_is_written(
    site: Site, instance: dict[str, Any], message: str
) -> None:
    async with site.client() as c:
        response = await create(c, instance, password=PASSWORD)
    assert response.status_code == 400
    assert message in response.json()["error"]
    assert not (site.data_dir / CONFIG_FILE).exists()


async def test_an_env_reference_is_saved_as_a_reference(tmp_path: Path) -> None:
    site = Site(tmp_path, env={"ARR_KEY": SECRET})
    instance = {**arr(), "credential": {"api_key": {"source": "env", "env": "ARR_KEY"}}}
    async with site.client() as c:
        assert (await create(c, instance, password=PASSWORD)).status_code == 201
        listed = (await c.get("/api/v1/instances")).json()
    assert site.config()["instances"][0]["credential"] == {"api_key": {"env": "ARR_KEY"}}
    assert listed["instances"][0]["credential"]["api_key"] == {"source": "env", "env": "ARR_KEY"}
    assert site.stored() == {}


async def test_a_broken_config_file_is_not_overwritten(site: Site) -> None:
    (site.data_dir / CONFIG_FILE).write_text("instances: [unclosed\n")
    async with site.client() as c:
        listed = (await c.get("/api/v1/instances")).json()
        response = await c.post(
            "/api/v1/instances", json={"revision": None, "instance": arr(), "password": PASSWORD}
        )
    assert "fix config.yaml first" in listed["error"]
    assert response.status_code == 409
    assert (site.data_dir / CONFIG_FILE).read_text() == "instances: [unclosed\n"


async def test_the_written_file_keeps_its_mode_and_other_settings(site: Site) -> None:
    path = site.data_dir / CONFIG_FILE
    path.write_text("server:\n  log_level: debug\n  port: 9999\n")
    path.chmod(0o640)
    async with site.client() as c:
        assert (await create(c, arr(), password=PASSWORD)).status_code == 201
    assert path.stat().st_mode & 0o777 == 0o640
    assert site.config()["server"] == {"log_level": "debug", "port": 9999}
    assert (site.data_dir / inst.BACKUP_FILE).read_text().startswith("server:")


# --- Test ---------------------------------------------------------------------------------------


async def test_test_sends_only_the_status_request_and_records_no_binding(site: Site) -> None:
    async with site.client() as c:
        refused = await c.post("/api/v1/instances/test", json={"instance": arr()})
        assert refused.status_code == 403
        assert refused.json()["password_required"] is True
        assert site.net.requests == []
        result = await c.post(
            "/api/v1/instances/test", json={"instance": arr(), "password": PASSWORD}
        )
    assert result.json() == {"state": "ok", "version": "4.0.1.0", "detail": None}
    assert [(r.method, r.url.path) for r in site.net.requests] == [("GET", "/api/v3/system/status")]
    assert site.net.requests[0].headers["x-api-key"] == SECRET
    assert SECRET not in result.text
    assert not site.db.is_bound("stored:main.api_key", "http://192.0.2.10:8989")
    assert not (site.data_dir / CONFIG_FILE).exists()


async def test_test_of_a_saved_instance_uses_its_stored_value(site: Site) -> None:
    async with site.client() as c:
        await create(c, arr(), password=PASSWORD)
        result = await c.post(
            "/api/v1/instances/test", json={"instance": arr(value=None), "original": "main"}
        )
    assert result.json()["state"] == "ok"
    assert site.net.requests[-1].headers["x-api-key"] == SECRET


async def test_test_reports_an_unreachable_instance(site: Site) -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    site.state.transport = httpx.MockTransport(down)
    async with site.client() as c:
        result = await c.post(
            "/api/v1/instances/test", json={"instance": arr(), "password": PASSWORD}
        )
    assert result.json()["state"] == "unreachable"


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


def test_the_written_document_round_trips(site: Site) -> None:
    raw = (
        b"server:\n  trusted_proxies: ['192.0.2.0/24']\n  allowed_hosts: [mcparr.example.com]\n"
        b"instances:\n- kind: fakearr\n  name: main\n  url: http://192.0.2.10:8989\n"
        b"  credential:\n    api_key: {file: /run/secrets/key, format: dotenv, key: KEY}\n"
    )
    config = inst.parse_bytes(raw, FAKE_SERVICE_KINDS, TOOLS)
    written = inst.write_config(site.data_dir, config, raw)
    assert inst.parse_bytes(written, FAKE_SERVICE_KINDS, TOOLS) == config


# --- the draft parser ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ("not an object", "must be an object"),
        ({**arr(), "kind": 5}, "kind must be text"),
        ({**arr(), "name": "x" * 65}, "name must be text"),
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
        assert (await create(c, instance, password=PASSWORD)).status_code == 201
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
            json={"revision": await revision(c), "instance": arr("ghost"), "password": PASSWORD},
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

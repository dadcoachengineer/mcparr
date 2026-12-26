"""The Settings, General API (PRD section 7): server settings, the bearer token and the login."""

from __future__ import annotations

import contextlib
import logging
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from test_web_instances import ORIGIN, PASSWORD, Site

from mcparr.config import CONFIG_FILE, ENV_ALLOWED_HOSTS, ENV_BIND, Server
from mcparr.credentials import (
    CREDENTIAL_FILE,
    CredentialError,
    CredentialFile,
    read_credential_file,
    save_credential_file,
)
from mcparr.web import api

pytestmark = pytest.mark.anyio

NEW_PASSWORD = "fake-new-password-0001"


@pytest.fixture
def site(tmp_path: Path) -> Site:
    return Site(tmp_path)


async def general(c: httpx.AsyncClient) -> dict[str, Any]:
    body: dict[str, Any] = (await c.get("/api/v1/settings/general")).json()
    return body


async def save(c: httpx.AsyncClient, changes: dict[str, Any], **extra: Any) -> httpx.Response:
    current = await general(c)
    server = {**current["server"], **changes}
    return await c.put(
        "/api/v1/settings/general",
        json={"revision": current["revision"], "server": server, **extra},
    )


@contextlib.asynccontextmanager
async def anonymous(site: Site) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=site.app),
        base_url="http://localhost:9797",
        headers={"origin": ORIGIN},
    ) as c:
        yield c


async def login(c: httpx.AsyncClient, username: str, password: str) -> int:
    response = await c.post("/api/v1/login", json={"username": username, "password": password})
    return response.status_code


# --- the server section -------------------------------------------------------------------------


async def test_general_shows_the_settings_and_where_the_allowlists_come_from(site: Site) -> None:
    async with site.client() as c:
        body = await general(c)
    assert body["server"]["port"] == 9797
    assert body["server"]["http_transport"] == {"enabled": False}
    assert body["effective"]["allowed_hosts"] == {"values": ["localhost"], "source": "default"}
    assert body["effective"]["allowed_origins"]["source"] == "default"
    assert body["restart_fields"] == ["bind", "port", "url_base"]
    assert body["token_set"] is False
    assert body["username"] == "admin"


async def test_a_change_needs_no_password_and_takes_none(site: Site) -> None:
    async with site.client() as c:
        applied = await save(c, {"log_level": "debug"})
        refused = await save(c, {"log_level": "info"}, password=PASSWORD)
    assert applied.status_code == 200
    assert refused.status_code == 400
    assert site.runtime().config.server.log_level == "debug"


async def test_a_change_is_written_and_loads(site: Site) -> None:
    changes = {
        "log_level": "debug",
        "activity_retention_days": 7,
        "trusted_proxies": ["192.0.2.10"],
        "http_transport": {"enabled": True},
    }
    async with site.client() as c:
        response = await save(c, changes)
    assert response.status_code == 200
    assert response.json()["server"]["activity_retention_days"] == 7
    server = site.runtime().config.server
    assert server.log_level == "debug"
    assert server.activity_retention_days == 7
    assert [str(n) for n in server.trusted_proxies] == ["192.0.2.10/32"]
    assert server.http_transport.enabled is True


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"allowed_hosts": ["mcparr.example.com"]}, "Allowed hosts must include localhost"),
        ({"allowed_origins": ["https://mcparr.example.com"]}, "Allowed origins must include"),
        # A new port moves the default origins to it before the restart that would serve it.
        ({"port": 9898}, "Allowed origins must include http://localhost:9797"),
    ],
)
async def test_a_change_that_would_lock_out_this_page_is_refused(
    site: Site, changes: dict[str, Any], message: str
) -> None:
    async with site.client() as c:
        response = await save(c, changes)
    assert response.status_code == 400
    assert message in response.json()["error"]
    assert not (site.data_dir / CONFIG_FILE).exists()


async def test_a_new_port_is_saved_when_this_origin_stays_allowed(site: Site) -> None:
    changes = {"port": 9898, "allowed_origins": [ORIGIN, "http://localhost:9898"]}
    async with site.client() as c:
        response = await save(c, changes)
    assert response.status_code == 200
    assert site.runtime().config.server.port == 9898


async def test_the_environment_wins_over_the_hosts_in_the_file(tmp_path: Path) -> None:
    site = Site(tmp_path, env={ENV_ALLOWED_HOSTS: "localhost"})
    async with site.client() as c:
        response = await save(c, {"allowed_hosts": ["mcparr.example.com"]})
    assert response.status_code == 200
    assert response.json()["effective"]["allowed_hosts"] == {
        "values": ["localhost"],
        "source": "environment",
    }


async def test_an_unusable_environment_allowlist_is_shown_and_refuses_a_save(
    tmp_path: Path,
) -> None:
    # #25: a start refuses such a value, so only the interface's own copy of the environment is
    # given it here. The page reports the error rather than failing, and a save cannot pass the
    # reachability gate.
    site = Site(tmp_path)
    site.state.env = {ENV_ALLOWED_HOSTS: "not a host!"}
    async with site.client() as c:
        effective = (await general(c))["effective"]
        response = await save(c, {"allowed_hosts": ["localhost"]})
    assert list(effective) == ["error"]
    assert effective["error"].startswith("allowlist:")
    assert response.status_code == 400
    assert response.json()["error"].startswith("allowlist:")


async def test_the_bind_in_force_and_where_it_comes_from(tmp_path: Path) -> None:
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
    async with Site(tmp_path / "a").client() as c:
        assert (await general(c))["effective"]["bind"] == {
            "value": "127.0.0.1",
            "source": "default",
        }
    async with Site(tmp_path / "b", env={ENV_BIND: "::"}).client() as c:
        response = await save(c, {"bind": "192.0.2.4"})
        assert response.status_code == 200
        # The file keeps what was saved; the environment's value is what is in force.
        assert response.json()["server"]["bind"] == "192.0.2.4"
        assert response.json()["effective"]["bind"] == {"value": "::", "source": "environment"}


@pytest.mark.parametrize(
    "changes",
    [{"port": 0}, {"log_level": "LOUD"}, {"surprise": 1}, {"trusted_proxies": ["not-an-ip"]}],
)
async def test_an_invalid_setting_is_refused(site: Site, changes: dict[str, Any]) -> None:
    async with site.client() as c:
        response = await save(c, changes)
    assert response.status_code == 400
    assert not (site.data_dir / CONFIG_FILE).exists()


async def test_a_stale_settings_revision_is_refused(site: Site) -> None:
    async with site.client() as c:
        stale = (await general(c))["revision"]
        await save(c, {"log_level": "debug"})
        response = await c.put(
            "/api/v1/settings/general",
            json={"revision": stale, "server": {}},
        )
    assert response.status_code == 409


async def test_settings_need_a_session(site: Site) -> None:
    async with anonymous(site) as c:
        assert (await c.get("/api/v1/settings/general")).status_code == 401
        assert (await c.get("/api/v1/settings/tokens")).status_code == 401
        assert (await c.post("/api/v1/settings/tokens", json={})).status_code == 401


# --- the login ----------------------------------------------------------------------------------


async def test_changing_the_login_needs_the_password_and_ends_every_other_session(
    site: Site,
) -> None:
    async with site.client() as c, site.client() as other:
        old_cookie = c.cookies.get("mcparr_session")
        old_csrf = c.headers["x-csrf-token"]
        missing = await c.put(
            "/api/v1/settings/login", json={"username": "admin", "new_password": NEW_PASSWORD}
        )
        wrong = await c.put(
            "/api/v1/settings/login",
            json={"username": "admin", "new_password": NEW_PASSWORD, "password": "fake-wrong-0000"},
        )
        changed = await c.put(
            "/api/v1/settings/login",
            json={"username": "owner", "new_password": NEW_PASSWORD, "password": PASSWORD},
        )
        other_after = await other.get("/api/v1/tools")
        # The session that made the change goes on, with a new id and CSRF token.
        session = await c.get("/api/v1/session")
        new_csrf = changed.json()["csrf_token"]
        stale = await c.put(
            "/api/v1/settings/login", json={"username": "owner", "password": NEW_PASSWORD}
        )
        c.headers["x-csrf-token"] = new_csrf
        fresh = await c.put(
            "/api/v1/settings/login", json={"username": "owner", "password": NEW_PASSWORD}
        )
    assert missing.status_code == 400
    assert wrong.status_code == 403
    assert changed.status_code == 200
    assert changed.json()["username"] == "owner"
    assert changed.headers.get("cache-control") == "no-store"
    assert new_csrf != old_csrf
    assert c.cookies.get("mcparr_session") != old_cookie
    assert other_after.status_code == 401
    assert session.status_code == 200
    assert session.json() == {"username": "owner", "csrf_token": new_csrf}
    assert stale.status_code == 403
    assert fresh.status_code == 200
    async with anonymous(site) as c:
        assert await login(c, "admin", PASSWORD) == 401
        assert await login(c, "owner", PASSWORD) == 401
        assert await login(c, "owner", NEW_PASSWORD) == 200


async def test_the_username_can_change_alone(site: Site) -> None:
    async with site.client() as c:
        response = await c.put(
            "/api/v1/settings/login", json={"username": "owner", "password": PASSWORD}
        )
    assert response.status_code == 200
    async with anonymous(site) as c:
        assert await login(c, "owner", PASSWORD) == 200


@pytest.mark.parametrize(
    "body",
    [
        {"username": "owner", "new_password": "short"},
        {"username": "-bad name", "new_password": NEW_PASSWORD},
        {"username": 5},
        {"username": "owner", "new_password": 5},
    ],
)
async def test_an_invalid_login_is_refused_and_nothing_changes(
    site: Site, body: dict[str, Any]
) -> None:
    async with site.client() as c:
        response = await c.put("/api/v1/settings/login", json={**body, "password": PASSWORD})
    assert response.status_code == 400
    async with anonymous(site) as c:
        assert await login(c, "admin", PASSWORD) == 200


async def test_the_server_section_must_be_an_object(site: Site) -> None:
    async with site.client() as c:
        revision = (await general(c))["revision"]
        response = await c.put(
            "/api/v1/settings/general",
            json={"revision": revision, "server": "all"},
        )
    assert response.status_code == 400
    assert "must be an object" in response.json()["error"]


async def test_zero_days_takes_old_credential_values_off_the_disk_at_once(site: Site) -> None:
    # #148: an old stored value kept for a while leaves the credential file when holding is off.
    path = site.data_dir / CREDENTIAL_FILE
    credentials = read_credential_file(path)
    save_credential_file(
        site.data_dir,
        CredentialFile(
            credentials.install_secret, {}, None, {"main": {"fake-old-0007": 4_000_000_000}}
        ),
    )
    async with site.client() as c:
        kept = await save(c, {"log_level": "debug"})
        assert kept.status_code == 200
        assert read_credential_file(path).retired == {"main": {"fake-old-0007": 4_000_000_000}}
        off = await save(c, {"changed_credentials_held_days": 0})
    assert off.status_code == 200
    assert read_credential_file(path).retired == {}
    assert "fake-old-0007" not in path.read_text()


async def test_a_credential_file_that_cannot_be_pruned_does_not_fail_the_save(
    site: Site, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(*args: Any, **kwargs: Any) -> bool:
        raise CredentialError("credential file cannot be replaced: OSError")

    monkeypatch.setattr(api, "prune_retired", broken)
    async with site.client() as c:
        response = await save(c, {"changed_credentials_held_days": 0})
    assert response.status_code == 200
    assert site.runtime().config.server.changed_credentials_held_days == 0
    assert "old credential values could not be pruned: CredentialError" in caplog.text


async def test_saving_general_settings_is_logged_without_a_value(
    site: Site, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="mcparr.web"):
        async with site.client() as c:
            assert (await save(c, {"trusted_proxies": ["192.0.2.77"]})).status_code == 200
    [line] = [r.getMessage() for r in caplog.records if "were saved" in r.getMessage()]
    assert line == "the general settings (the server section of config.yaml) were saved"
    assert "192.0.2.77" not in caplog.text


async def test_every_wrong_number_is_named_with_its_own_words(site: Site) -> None:
    async with site.client() as c:
        answer = await save(
            c,
            {"activity_retention_days": 0, "log_retention_days": 9999, "port": 70000},
        )
    assert answer.status_code == 400
    body = answer.json()
    assert body["problems"] == [
        {"field": "server", "key": "port", "message": "must be at most 65535"},
        {"field": "server", "key": "activity_retention_days", "message": "must be at least 1"},
        {"field": "server", "key": "log_retention_days", "message": "must be at most 3650"},
    ]
    # The first sentence stays, for a page loaded before an upgrade.
    assert body["error"] == "Port must be at most 65535"


async def test_a_number_that_is_text_is_a_whole_number_problem(site: Site) -> None:
    async with site.client() as c:
        answer = await save(c, {"activity_retention_days": "abc", "log_retention_days": "x"})
    assert [p["message"] for p in answer.json()["problems"]] == ["must be a whole number"] * 2


async def test_a_wrong_number_changes_nothing_on_disk(site: Site) -> None:
    async with site.client() as c:
        before = await general(c)
        await save(c, {"activity_retention_days": 0})
        after = await general(c)
    assert after["server"] == before["server"]


@pytest.mark.parametrize(
    ("changes", "sentence"),
    [
        ({"bind": "localhost"}, "Bind address must be an IP address, such as 127.0.0.1 or 0.0.0.0"),
        ({"url_base": "a b"}, "URL base must be empty or a path such as /mcparr"),
        ({"trusted_proxies": ["x"]}, "Trusted proxies must hold only IP addresses or networks"),
    ],
)
async def test_a_field_is_named_once_and_by_the_pages_label(
    site: Site, changes: dict[str, Any], sentence: str
) -> None:
    async with site.client() as c:
        answer = await save(c, changes)
    assert answer.status_code == 400
    body = answer.json()
    assert body["error"] == sentence
    [problem] = body["problems"]
    assert not problem["message"].startswith(tuple(changes))


# A value each field of the section refuses. A field with no entry fails the test below, so a new
# field is given one, and with it a label.
REFUSED: dict[str, Any] = {
    "bind": "localhost",
    "port": 0,
    "url_base": "a b",
    "allowed_hosts": ["host:80"],
    "allowed_origins": ["host"],
    "trusted_proxies": ["x"],
    "http_transport": {"enabled": "maybe"},
    "log_level": "loud",
    "activity_retention_days": 0,
    "log_retention_days": "abc",
    "changed_credentials_held_days": -1,
    "keep_snapshots": "maybe",
}


async def test_every_field_is_refused_by_key_with_a_sentence_that_names_no_field(
    site: Site,
) -> None:
    assert set(REFUSED) == set(Server.model_fields)
    async with site.client() as c:
        answer = await save(c, REFUSED)
    assert answer.status_code == 400
    problems = answer.json()["problems"]
    assert [p["key"] for p in problems] == list(Server.model_fields)
    for problem in problems:
        words = problem["message"]
        named = (problem["key"], problem["key"].replace("_", " "))
        assert not words.lower().startswith(named), words
        assert words.startswith(("must ", "has ")), words


async def test_both_allowlists_that_would_shut_the_page_out_are_named(site: Site) -> None:
    async with site.client() as c:
        answer = await save(
            c,
            {
                "allowed_hosts": ["mcparr.example.com"],
                "allowed_origins": ["https://mcparr.example.com"],
            },
        )
    assert [p["key"] for p in answer.json()["problems"]] == ["allowed_hosts", "allowed_origins"]

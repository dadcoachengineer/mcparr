"""The interface API through the whole port: setup, login, sessions, CSRF, headers (section 7)."""

from __future__ import annotations

import ipaddress
import logging
import os
import re
import stat
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
import yaml

from mcparr.applog import CoalescedLog
from mcparr.credentials import new_mcp_token, open_credential_file, save_credential_file
from mcparr.db import Database
from mcparr.health import Health, Severity
from mcparr.http import HttpApp
from mcparr.kinds import KINDS
from mcparr.runtime import Runtime, load_runtime
from mcparr.service import McpService
from mcparr.web import api, auth
from mcparr.web.api import SESSION_COOKIE, WebState, build_api

pytestmark = pytest.mark.anyio

ORIGIN = "http://localhost:9797"
PASSWORD = "fake-password-0000"


class Site:
    def __init__(
        self,
        data_dir: Path,
        server: dict[str, Any] | None = None,
        env: dict[str, str] | None = None,
        static_dir: Path | None = None,
    ) -> None:
        (data_dir / "config.yaml").write_text(
            yaml.safe_dump({"server": server or {"http_transport": {"enabled": True}}}),
            encoding="utf-8",
        )
        self.data_dir = data_dir
        self.token, credentials = new_mcp_token(open_credential_file(data_dir, create=True))
        save_credential_file(data_dir, credentials)
        self.runtime: Runtime = load_runtime(
            data_dir, kinds={}, tools=frozenset({"stack_health"}), env=env or {}
        )
        self.db = Database(data_dir / "mcparr.db")
        self.health = Health()
        self.state = WebState(db=self.db, data_dir=data_dir, health=self.health)
        service = McpService(runtime=self.runtime, kinds=KINDS, db=self.db, health=self.health)
        static = static_dir if static_dir is not None else data_dir / "no-interface"
        self.app = HttpApp(service.server, lambda: self.runtime, build_api(self.state, static))

    def client(
        self, host: str = "localhost:9797", origin: str | None = ORIGIN
    ) -> httpx.AsyncClient:
        headers = {"origin": origin} if origin else {}
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url=f"http://{host}",
            headers=headers,
        )

    def admin(self, username: str = "admin") -> None:
        auth.create_admin(self.db, self.data_dir, username, PASSWORD)


@pytest.fixture
def site(tmp_path: Path) -> Site:
    return Site(tmp_path)


async def login(c: httpx.AsyncClient, password: str = PASSWORD) -> httpx.Response:
    return await c.post("/api/v1/login", json={"username": "admin", "password": password})


# --- first-run setup ----------------------------------------------------------------------------


async def test_first_run_setup_with_the_token(site: Site) -> None:
    auth.write_setup_token(site.data_dir)
    token = (site.data_dir / auth.SETUP_TOKEN_FILE).read_text().strip()
    assert stat.S_IMODE((site.data_dir / auth.SETUP_TOKEN_FILE).stat().st_mode) == 0o600
    site.health.set("admin", Severity.WARNING, "no administrator yet")
    async with site.client() as c:
        assert (await c.get("/api/v1/setup")).json() == {"setup_required": True}
        response = await c.post(
            "/api/v1/setup", json={"token": token, "username": "admin", "password": PASSWORD}
        )
        assert response.status_code == 201
        assert response.json()["username"] == "admin"
        assert (await c.get("/api/v1/system/status")).status_code == 200
        # The token is gone and setup is not found from now on.
        assert not (site.data_dir / auth.SETUP_TOKEN_FILE).exists()
        assert (await c.get("/api/v1/setup")).status_code == 404
        again = await c.post(
            "/api/v1/setup", json={"token": token, "username": "x", "password": PASSWORD}
        )
        assert again.status_code == 404
    assert site.health.messages() == []


async def test_setup_refuses_without_the_right_token(site: Site) -> None:
    auth.write_setup_token(site.data_dir)
    async with site.client() as c:
        for token in ["", "wrong", "x" * 5000]:
            response = await c.post(
                "/api/v1/setup", json={"token": token, "username": "admin", "password": PASSWORD}
            )
            assert response.status_code in (403, 429)
    assert site.db.admin() is None


async def test_setup_without_a_token_file_refuses(site: Site) -> None:
    async with site.client() as c:
        response = await c.post(
            "/api/v1/setup", json={"token": "", "username": "admin", "password": PASSWORD}
        )
    assert response.status_code == 403


async def test_wrong_setup_tokens_are_rate_limited(site: Site) -> None:
    auth.write_setup_token(site.data_dir)
    token = (site.data_dir / auth.SETUP_TOKEN_FILE).read_text().strip()
    body = {"username": "admin", "password": PASSWORD}
    async with site.client() as c:
        for _ in range(5):
            assert (await c.post("/api/v1/setup", json={**body, "token": "no"})).status_code == 403
        limited = await c.post("/api/v1/setup", json={**body, "token": token})
    assert limited.status_code == 429
    assert int(limited.headers["retry-after"]) > 0
    assert site.db.admin() is None


async def test_setup_validates_the_new_password(site: Site) -> None:
    auth.write_setup_token(site.data_dir)
    token = (site.data_dir / auth.SETUP_TOKEN_FILE).read_text().strip()
    async with site.client() as c:
        response = await c.post(
            "/api/v1/setup", json={"token": token, "username": "admin", "password": "short"}
        )
    assert response.status_code == 400
    assert "characters long" in response.json()["error"]
    assert (site.data_dir / auth.SETUP_TOKEN_FILE).exists()


async def test_an_admin_made_by_the_cli_ends_setup(site: Site) -> None:
    auth.write_setup_token(site.data_dir)
    site.admin()
    assert not (site.data_dir / auth.SETUP_TOKEN_FILE).exists()
    async with site.client() as c:
        assert (await c.get("/api/v1/setup")).status_code == 404


async def test_the_setup_token_is_never_logged_or_stored(
    site: Site, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    auth.write_setup_token(site.data_dir)
    token = (site.data_dir / auth.SETUP_TOKEN_FILE).read_text().strip()
    async with site.client() as c:
        await c.post("/api/v1/setup", json={"token": "no", "username": "a", "password": "b"})
        await c.post(
            "/api/v1/setup", json={"token": token, "username": "admin", "password": PASSWORD}
        )
    assert token not in caplog.text
    assert PASSWORD not in caplog.text
    raw = b"".join(p.read_bytes() for p in site.data_dir.glob("mcparr.db*"))
    assert token.encode() not in raw
    assert PASSWORD.encode() not in raw


# --- login and sessions -------------------------------------------------------------------------


async def test_login_is_always_required(site: Site) -> None:
    site.admin()
    async with site.client() as c:
        for path in ["/api/v1/system/status", "/api/v1/system/logs", "/api/v1/session"]:
            assert (await c.get(path)).status_code == 401


async def test_login_logout_and_the_session(site: Site) -> None:
    site.admin()
    async with site.client() as c:
        response = await login(c)
        assert response.status_code == 200
        cookie = response.headers["set-cookie"]
        assert f"{SESSION_COOKIE}=" in cookie
        assert "HttpOnly" in cookie
        assert "SameSite=strict" in cookie
        assert "Secure" not in cookie
        assert "Path=/" in cookie
        csrf = response.json()["csrf_token"]
        session = await c.get("/api/v1/session")
        assert session.json() == {"username": "admin", "csrf_token": csrf}
        assert (await c.post("/api/v1/logout", headers={"x-csrf-token": csrf})).status_code == 204
        assert (await c.get("/api/v1/system/status")).status_code == 401


async def test_the_stored_session_is_a_hash(site: Site) -> None:
    site.admin()
    async with site.client() as c:
        await login(c)
        cookie = c.cookies[SESSION_COOKIE]
    raw = b"".join(p.read_bytes() for p in site.data_dir.glob("mcparr.db*"))
    assert cookie.encode() not in raw


@pytest.mark.parametrize(
    ("username", "password"), [("admin", "wrong-password-00"), ("other", PASSWORD), ("", "")]
)
async def test_a_wrong_login_is_refused(site: Site, username: str, password: str) -> None:
    site.admin()
    async with site.client() as c:
        response = await c.post("/api/v1/login", json={"username": username, "password": password})
    assert response.status_code == 401
    assert response.json() == {"error": "the username or password is wrong"}
    assert "set-cookie" not in response.headers


async def test_login_without_an_admin_is_refused(site: Site) -> None:
    async with site.client() as c:
        assert (await login(c)).status_code == 401


async def test_failed_logins_are_rate_limited(site: Site) -> None:
    site.admin()
    async with site.client() as c:
        for _ in range(5):
            assert (await login(c, "wrong-password-00")).status_code == 401
        limited = await login(c)
    assert limited.status_code == 429
    assert "retry-after" in limited.headers


async def test_refused_logins_and_setups_are_logged_once_a_minute(
    site: Site, caplog: pytest.LogCaptureFixture
) -> None:
    # #12: the throttle is per client, so a client with many addresses could otherwise write a
    # database row per attempt. Each kind of refusal gets its own line.
    now = [1000.0]
    site.state.refusals = CoalescedLog(logging.getLogger("mcparr.web"), 60.0, lambda: now[0])
    caplog.set_level(logging.WARNING, logger="mcparr.web")
    auth.write_setup_token(site.data_dir)
    body = {"username": "admin", "password": PASSWORD}
    async with site.client() as c:
        for _ in range(3):
            assert (await c.post("/api/v1/setup", json={**body, "token": "no"})).status_code == 403
        site.admin()
        for _ in range(4):
            assert (await login(c, "wrong-password-00")).status_code == 401
        now[0] += 60.0
        assert (await login(c, "wrong-password-00")).status_code == 401
    lines = [r.getMessage() for r in caplog.records if r.name == "mcparr.web"]
    assert lines == [
        "setup refused: wrong setup token",
        "login refused",
        "login refused (and 3 more since the last such line)",
    ]


async def test_a_session_ends_when_idle_or_old(site: Site) -> None:
    site.admin()
    start = 1_000_000.0
    session = auth.start_session(site.db, now=start)
    assert auth.session_csrf(site.db, session.cookie, now=start + 120) == session.csrf
    late = start + 120 + auth.SESSION_IDLE_SECONDS + 1
    assert auth.session_csrf(site.db, session.cookie, now=late) is None
    assert auth.session_csrf(site.db, session.cookie, now=start + 130) is None
    old = auth.start_session(site.db, now=start)
    for step in range(1, 9):
        now = start + step * auth.SESSION_IDLE_SECONDS * 0.9
        if now - start > auth.SESSION_MAX_AGE_SECONDS:
            assert auth.session_csrf(site.db, old.cookie, now=now) is None
            break
        assert auth.session_csrf(site.db, old.cookie, now=now) == old.csrf
    else:
        pytest.fail("the session never reached its maximum age")
    auth.prune_sessions(site.db, now=start)


async def test_the_cookie_is_secure_over_https(tmp_path: Path) -> None:
    site = Site(tmp_path, env={"MCPARR_ALLOWED_ORIGINS": "https://mcparr.example.com"})
    site.runtime = load_runtime(
        tmp_path,
        kinds={},
        tools=frozenset({"stack_health"}),
        env={
            "MCPARR_ALLOWED_ORIGINS": "https://mcparr.example.com",
            "MCPARR_ALLOWED_HOSTS": "mcparr.example.com",
        },
    )
    site.admin()
    async with site.client("mcparr.example.com", "https://mcparr.example.com") as c:
        response = await login(c)
    assert response.status_code == 200
    assert "Secure" in response.headers["set-cookie"]


async def test_the_cookie_path_follows_the_url_base(tmp_path: Path) -> None:
    site = Site(tmp_path, {"url_base": "/mcparr"})
    site.admin()
    async with site.client() as c:
        assert (await login(c)).status_code == 404
        response = await c.post(
            "/mcparr/api/v1/login", json={"username": "admin", "password": PASSWORD}
        )
        assert response.status_code == 200
        assert "Path=/mcparr" in response.headers["set-cookie"]
        assert (await c.get("/mcparr/api/v1/system/status")).status_code == 200
        assert (await c.get("/api/v1/system/status")).status_code == 404


# --- CSRF and request shape ---------------------------------------------------------------------


async def test_a_change_needs_the_csrf_token(site: Site) -> None:
    site.admin()
    async with site.client() as c:
        await login(c)
        assert (await c.post("/api/v1/logout")).status_code == 403
        bad = await c.post("/api/v1/logout", headers={"x-csrf-token": "wrong"})
        assert bad.status_code == 403
        assert (await c.get("/api/v1/system/status")).status_code == 200


async def test_a_change_needs_an_origin_header(site: Site) -> None:
    site.admin()
    async with site.client(origin=None) as c:
        response = await login(c)
    assert response.status_code == 403
    assert response.json() == {"error": "a change needs an Origin header"}


async def test_a_foreign_origin_is_refused_before_the_api(site: Site) -> None:
    site.admin()
    async with site.client(origin="http://evil.example") as c:
        response = await login(c)
    assert response.status_code == 403
    assert response.text == "Origin not allowed\n"


@pytest.mark.parametrize(
    ("content", "content_type", "status"),
    [
        (b'{"username": "admin", "password": "x"}', "text/plain", 415),
        (b"username=admin&password=x", "application/x-www-form-urlencoded", 415),
        (b"not json", "application/json", 400),
        (b'["admin"]', "application/json", 400),
        (b'{"username": "admin"}', "application/json", 400),
        (b'{"username": "admin", "password": 5}', "application/json", 400),
        (b'{"username": "admin", "password": "x", "extra": "y"}', "application/json", 400),
        (b"\xff\xfe", "application/json", 400),
        (b'{"a": "' + b"x" * 70000 + b'"}', "application/json", 413),
    ],
)
async def test_bodies_are_strict_json(
    site: Site, content: bytes, content_type: str, status: int
) -> None:
    site.admin()
    async with site.client() as c:
        response = await c.post(
            "/api/v1/login", content=content, headers={"content-type": content_type}
        )
    assert response.status_code == status


async def test_a_huge_streamed_body_is_refused(site: Site) -> None:
    async def body() -> AsyncIterator[bytes]:
        for _ in range(100):
            yield b"x" * 1024

    async with site.client() as c:
        response = await c.post(
            "/api/v1/login", content=body(), headers={"content-type": "application/json"}
        )
    assert response.status_code == 413


# --- R7 and routing -----------------------------------------------------------------------------


async def test_the_mcp_bearer_token_opens_nothing_in_the_interface(site: Site) -> None:
    site.admin()
    async with site.client() as c:
        for path in ["/api/v1/system/status", "/api/v1/session"]:
            response = await c.get(path, headers={"authorization": f"Bearer {site.token}"})
            assert response.status_code == 401


# Every route of the interface, read from the source that registers them, so a route added
# without a place here is a route this test covers anyway.
_ROUTE = re.compile(r'route\("([^"]+)", (\w+), \[([^\]]*)\](, login=False)?\)')


# The only routes that work with no session. The source's own `login=False` is not trusted here.
PUBLIC = {
    ("GET", "/api/v1/setup"),
    ("POST", "/api/v1/setup"),
    ("POST", "/api/v1/login"),
    ("GET", "/api/v1/session"),
}


def registered_routes() -> list[tuple[str, str, bool]]:
    """(method, path, needs a session) for each route ``build_api`` registers."""
    source = Path(api.__file__).read_text(encoding="utf-8")
    found = [
        (method.strip(' "'), "/api/v1" + path.replace("{name}", "main"))
        for path, _, methods, _login in _ROUTE.findall(source)
        for method in methods.split(",")
    ]
    assert source.count('route("') == len(_ROUTE.findall(source))
    assert len(found) >= 25
    assert set(found) >= PUBLIC
    return [(m, p, (m, p) not in PUBLIC) for m, p in found]


def test_the_route_list_covers_the_changes_this_interface_makes() -> None:
    changes = {f"{m} {p}" for m, p, _ in registered_routes() if m not in ("GET", "HEAD")}
    assert {
        "POST /api/v1/instances/main/confirm",
        "POST /api/v1/instances/test",
        "POST /api/v1/instances/main/log-check",
        "POST /api/v1/settings/tokens",
        "PUT /api/v1/settings/tokens/main",
        "DELETE /api/v1/settings/tokens/main",
        "PUT /api/v1/settings/login",
        "PUT /api/v1/settings/general",
        "PUT /api/v1/settings/logging",
        "PUT /api/v1/settings/masking",
        "POST /api/v1/settings/logging/test",
        "PUT /api/v1/tools",
        "DELETE /api/v1/instances/main",
        "PUT /api/v1/settings/writes",
        "PUT /api/v1/settings/tokens/main/tier",
        "POST /api/v1/journal/verify",
        "POST /api/v1/journal/review",
        "POST /api/v1/journal/restored",
        "POST /api/v1/journal/remove-old",
    } <= changes


async def test_every_route_refuses_a_request_with_no_session(site: Site) -> None:
    site.admin()
    refused = []
    async with site.client() as c:
        for method, path, needs_session in registered_routes():
            if needs_session:
                response = await c.request(method, path, json={})
                refused.append((method, path, response.status_code))
    assert refused
    assert [r for r in refused if r[2] != 401] == []


async def test_every_route_refuses_the_mcp_bearer_token(site: Site) -> None:
    # R7: the assistant's token opens nothing under /api/v1, a login or a setup route included.
    site.admin()
    headers = {"authorization": f"Bearer {site.token}"}
    before = {p.name: p.read_bytes() for p in site.data_dir.iterdir() if p.is_file()}
    answers = []
    async with site.client() as c:
        for method, path, _ in registered_routes():
            response = await c.request(method, path, json={}, headers=headers)
            answers.append((method, path, response.status_code))
    assert [a for a in answers if a[2] < 400] == []
    assert [a for a in answers if a[2] == 429 or a[2] >= 500] == []
    after = {p.name: p.read_bytes() for p in site.data_dir.iterdir() if p.is_file()}
    assert {k: v for k, v in after.items() if k != "mcparr.db"} == {
        k: v for k, v in before.items() if k != "mcparr.db"
    }
    async with site.client() as c:
        # Not even with a session: the token adds nothing to it and takes nothing from it.
        await login(c)
        assert (await c.get("/api/v1/session", headers=headers)).status_code == 200


async def test_every_change_needs_the_csrf_token_and_an_origin(site: Site) -> None:
    site.admin()
    sent: list[tuple[str, str, int, int]] = []
    async with site.client() as c:
        csrf = (await login(c)).json()["csrf_token"]
        for method, path, needs_session in registered_routes():
            if not needs_session or method in ("GET", "HEAD"):
                continue
            without = await c.request(method, path, json={})
            wrong = await c.request(method, path, json={}, headers={"x-csrf-token": csrf + "x"})
            sent.append((method, path, without.status_code, wrong.status_code))
        assert sent
        assert [s for s in sent if (s[2], s[3]) != (403, 403)] == []
    async with site.client(origin=None) as c:
        await c.post("/api/v1/login", json={"username": "admin", "password": PASSWORD})
        for method, path, _ in registered_routes():
            if method not in ("GET", "HEAD"):
                assert (await c.request(method, path, json={})).status_code == 403
    assert yaml.safe_load((site.data_dir / "config.yaml").read_text()) == {
        "server": {"http_transport": {"enabled": True}}
    }


async def test_unknown_routes_and_methods(site: Site) -> None:
    site.admin()
    async with site.client() as c:
        await login(c)
        assert (await c.get("/api/v1/nothing")).json() == {"error": "not found"}
        assert (await c.get("/api/v2/system/status")).status_code == 503
        response = await c.delete("/api/v1/system/status")
        assert response.status_code == 405
        assert (await c.get("/")).status_code == 503


async def test_every_response_carries_the_security_headers(site: Site) -> None:
    site.admin()
    async with site.client() as c:
        responses = [
            await c.get("/api/v1/system/status"),
            await login(c),
            await c.get("/api/v1/nothing"),
            await c.get("/api/v1/system/status"),
        ]
    async with site.client(host="evil.example") as c:
        responses.append(await c.get("/api/v1/system/status"))
    for response in responses:
        csp = response.headers["content-security-policy"]
        assert "frame-ancestors 'none'" in csp
        assert "script-src 'self'" in csp
        assert "unsafe-inline" not in csp
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["cache-control"] == "no-store"


async def test_responses_are_json_never_html(site: Site) -> None:
    site.admin()
    site.db.add_log(
        time=1.0, level="WARNING", logger="x", process="server", message="<script>alert(1)</script>"
    )
    async with site.client() as c:
        await login(c)
        response = await c.get("/api/v1/system/logs")
    assert response.headers["content-type"] == "application/json"
    assert response.json()["records"][0]["message"] == "<script>alert(1)</script>"


# --- System -------------------------------------------------------------------------------------


async def test_system_status(site: Site) -> None:
    site.admin()
    site.health.set("tool:x", Severity.ERROR, "an instance is missing")
    async with site.client() as c:
        await login(c)
        status = (await c.get("/api/v1/system/status")).json()
    assert status["version"]
    assert status["data_directory"] == str(site.data_dir)
    assert status["health"] == [
        {"key": "tool:x", "severity": "error", "message": "an instance is missing"}
    ]


async def test_system_logs_page_and_filter(site: Site) -> None:
    site.admin()
    for i in range(5):
        site.db.add_log(
            time=float(i), level="INFO", logger="a", process="server", message=f"info {i}"
        )
    site.db.add_log(time=9.0, level="ERROR", logger="a", process="server", message="bad")
    async with site.client() as c:
        await login(c)
        first = (await c.get("/api/v1/system/logs", params={"limit": "2"})).json()
        assert [r["message"] for r in first["records"]] == ["bad", "info 4"]
        second = (
            await c.get(
                "/api/v1/system/logs", params={"limit": "2", "before": first["next_before"]}
            )
        ).json()
        assert [r["message"] for r in second["records"]] == ["info 3", "info 2"]
        errors = (await c.get("/api/v1/system/logs", params={"level": "error"})).json()
        assert [r["message"] for r in errors["records"]] == ["bad"]
        assert errors["next_before"] is None
        for params in [{"level": "loud"}, {"limit": "0"}, {"limit": "501"}, {"before": "-1"}]:
            assert (await c.get("/api/v1/system/logs", params=params)).status_code == 400


async def test_a_database_failure_is_a_503(site: Site) -> None:
    site.admin()
    async with site.client() as c:
        await login(c)
        site.db.path = site.data_dir / "gone" / "mcparr.db"
        response = await c.get("/api/v1/system/status")
    assert response.status_code == 503


async def test_an_unexpected_failure_is_a_bare_500(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    site.admin()

    def boom() -> list[Any]:
        raise RuntimeError("secret detail fake-key-0000")

    monkeypatch.setattr(site.health, "messages", boom)
    async with site.client() as c:
        await login(c)
        cookies = c.cookies
    transport = httpx.ASGITransport(app=site.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://localhost:9797", cookies=cookies
    ) as c:
        response = await c.get("/api/v1/system/status")
    assert response.status_code == 500
    assert "fake-key-0000" not in response.text


async def test_the_level_filter_works_on_records_the_log_handler_wrote(site: Site) -> None:
    from mcparr.applog import configure_logging

    site.admin()
    logger = configure_logging(site.db, process="server", level="debug", stdio=False)
    logging.getLogger("mcparr.test").info("an info record")
    logging.getLogger("mcparr.test").error("an error record")
    logger.handlers.clear()
    async with site.client() as c:
        await login(c)
        errors = (await c.get("/api/v1/system/logs", params={"level": "ERROR"})).json()
        infos = (await c.get("/api/v1/system/logs", params={"level": "INFO"})).json()
    assert [r["message"] for r in errors["records"]] == ["an error record"]
    assert {r["level"] for r in errors["records"]} == {"ERROR"}
    assert "an info record" in [r["message"] for r in infos["records"]]


# --- review round 1 on #13 ----------------------------------------------------------------------


def client_at(site: Site, address: str, **headers: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=site.app, client=(address, 50000)),
        base_url="http://localhost:9797",
        headers={"origin": ORIGIN, **headers},
    )


async def test_parallel_wrong_logins_are_counted_one_by_one(site: Site) -> None:
    site.admin()
    release = anyio.Event()
    statuses: list[int] = []

    async def slow_body() -> AsyncIterator[bytes]:
        await release.wait()
        yield b'{"username": "admin", "password": "wrong-password-00"}'

    async def one(c: httpx.AsyncClient) -> None:
        response = await c.post(
            "/api/v1/login", content=slow_body(), headers={"content-type": "application/json"}
        )
        statuses.append(response.status_code)

    async with site.client() as c, anyio.create_task_group() as group:
        for _ in range(20):
            group.start_soon(one, c)
        await anyio.sleep(0.1)
        release.set()
    assert statuses.count(401) == 5
    assert statuses.count(429) == 15


async def test_failures_elsewhere_do_not_lock_the_administrator_out(site: Site) -> None:
    site.admin()
    site.state.logins = auth.RateLimiter(per_client=2, overall=4, window_seconds=900)
    for attacker in ("192.0.2.1", "192.0.2.2"):
        async with client_at(site, attacker) as c:
            for _ in range(2):
                assert (await login(c, "wrong-password-00")).status_code == 401
            assert (await login(c, "wrong-password-00")).status_code == 429
    async with client_at(site, "192.0.2.50") as c:
        assert (await login(c)).status_code == 200


async def test_an_ipv6_client_is_counted_by_its_slash_64(site: Site) -> None:
    site.admin()
    for n in range(5):
        async with client_at(site, f"2001:db8::{n + 1}") as c:
            assert (await login(c, "wrong-password-00")).status_code == 401
    async with client_at(site, "2001:db8::ff") as c:
        assert (await login(c)).status_code == 429
    async with client_at(site, "2001:db8:0:1::1") as c:
        assert (await login(c)).status_code == 200


async def test_forwarded_for_counts_only_behind_a_trusted_proxy(site: Site) -> None:
    site.admin()
    proxy = "192.0.2.9"
    for n in range(5):
        async with client_at(site, proxy, **{"x-forwarded-for": f"198.51.100.{n}"}) as c:
            assert (await login(c, "wrong-password-00")).status_code == 401
    # Untrusted: the header is ignored, so all five failures were the proxy's.
    async with client_at(site, proxy, **{"x-forwarded-for": "198.51.100.77"}) as c:
        assert (await login(c)).status_code == 429
    site.state.logins = auth.RateLimiter()
    site.state.trusted_proxies = lambda: (ipaddress.ip_network("192.0.2.0/28"),)
    for _ in range(5):
        async with client_at(site, proxy, **{"x-forwarded-for": "198.51.100.1, 192.0.2.3"}) as c:
            assert (await login(c, "wrong-password-00")).status_code == 401
    async with client_at(site, proxy, **{"x-forwarded-for": "6.6.6.6, 198.51.100.1"}) as c:
        assert (await login(c)).status_code == 429  # the forged first hop is not believed
    async with client_at(site, proxy, **{"x-forwarded-for": "198.51.100.2"}) as c:
        assert (await login(c)).status_code == 200


async def test_a_dual_stack_peer_matches_an_ipv4_trusted_proxy(site: Site) -> None:
    # #15: the proxy reaches a dual-stack socket as ::ffff:192.0.2.9.
    site.admin()
    site.state.trusted_proxies = lambda: (ipaddress.ip_network("192.0.2.9/32"),)
    for _ in range(5):
        async with client_at(site, "::ffff:192.0.2.9", **{"x-forwarded-for": "198.51.100.1"}) as c:
            assert (await login(c, "wrong-password-00")).status_code == 401
    async with client_at(site, "::ffff:192.0.2.9", **{"x-forwarded-for": "198.51.100.2"}) as c:
        assert (await login(c)).status_code == 200  # another client behind the same proxy
    async with client_at(site, "::ffff:192.0.2.9", **{"x-forwarded-for": "198.51.100.1"}) as c:
        assert (await login(c)).status_code == 429
    async with client_at(site, "::ffff:198.51.100.1") as c:
        assert (await login(c)).status_code == 429  # a mapped client counts as its IPv4 address


@pytest.mark.parametrize("network", ["::ffff:192.0.2.9/128", "::ffff:0:0/96", "::/0"])
async def test_a_dual_stack_peer_matches_a_trusted_proxy_written_as_ipv6(
    site: Site, network: str
) -> None:
    site.admin()
    site.state.trusted_proxies = lambda: (ipaddress.ip_network(network),)
    for _ in range(5):
        async with client_at(site, "::ffff:192.0.2.9", **{"x-forwarded-for": "198.51.100.1"}) as c:
            assert (await login(c, "wrong-password-00")).status_code == 401
    async with client_at(site, "::ffff:192.0.2.9", **{"x-forwarded-for": "198.51.100.2"}) as c:
        assert (await login(c)).status_code == 200


async def test_a_mapped_forwarded_hop_matches_an_ipv4_trusted_proxy(site: Site) -> None:
    # An inner proxy on a dual-stack listener writes its hop as ::ffff:192.0.2.5.
    site.admin()
    site.state.trusted_proxies = lambda: (ipaddress.ip_network("192.0.2.0/28"),)
    forwarded = {"x-forwarded-for": "198.51.100.1, ::ffff:192.0.2.5"}
    for _ in range(5):
        async with client_at(site, "192.0.2.9", **forwarded) as c:
            assert (await login(c, "wrong-password-00")).status_code == 401
    async with client_at(site, "192.0.2.9", **{"x-forwarded-for": "198.51.100.2"}) as c:
        assert (await login(c)).status_code == 200  # the five were 198.51.100.1's, not the proxy's
    async with client_at(site, "192.0.2.9", **{"x-forwarded-for": "198.51.100.1"}) as c:
        assert (await login(c)).status_code == 429


async def test_a_forwarded_entry_with_a_port_ends_the_search(site: Site) -> None:
    # Entries are read from the nearest back; one that is not a plain address stops the walk, so
    # nothing further left, which the client could have written, is read.
    site.admin()
    site.state.trusted_proxies = lambda: (ipaddress.ip_network("192.0.2.0/28"),)
    forwarded = {"x-forwarded-for": "198.51.100.1, 192.0.2.5:4711"}
    for _ in range(5):
        async with client_at(site, "192.0.2.9", **forwarded) as c:
            assert (await login(c, "wrong-password-00")).status_code == 401
    async with client_at(site, "192.0.2.9", **{"x-forwarded-for": "198.51.100.7"}) as c:
        assert (await login(c)).status_code == 200  # the proxy's key was counted, not 198.51.100.7
    async with client_at(site, "192.0.2.9") as c:
        assert (await login(c)).status_code == 429  # the proxy's own key took the five


async def test_a_body_sent_too_slowly_is_a_408(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api, "BODY_READ_SECONDS", 0.2)

    async def body() -> AsyncIterator[bytes]:
        yield b'{"username": "admin", '
        await anyio.sleep(5)
        yield b'"password": "fake-password-0000"}'

    site.admin()
    with anyio.fail_after(3):
        async with site.client() as c:
            response = await c.post(
                "/api/v1/login", content=body(), headers={"content-type": "application/json"}
            )
    assert response.status_code == 408


async def test_a_right_setup_token_with_a_refused_password_is_not_a_failure(site: Site) -> None:
    # #15: only a wrong token counts against the setup limit.
    auth.write_setup_token(site.data_dir)
    token = (site.data_dir / auth.SETUP_TOKEN_FILE).read_text().strip()
    async with site.client() as c:
        for _ in range(6):
            response = await c.post(
                "/api/v1/setup", json={"token": token, "username": "admin", "password": "short"}
            )
            assert response.status_code == 400
        done = await c.post(
            "/api/v1/setup", json={"token": token, "username": "admin", "password": PASSWORD}
        )
    assert done.status_code == 201


@pytest.mark.parametrize(
    "content",
    [
        b"[" * 60_000,
        b'{"username": "\\ud800", "password": "fake-password-0000"}',
        b'{"username": "admin", "password": "\\udfff-fake-password"}',
    ],
)
async def test_hostile_json_is_a_400(site: Site, content: bytes) -> None:
    site.admin()
    async with site.client() as c:
        response = await c.post(
            "/api/v1/login", content=content, headers={"content-type": "application/json"}
        )
    assert response.status_code == 400


async def test_non_ascii_digits_are_refused(site: Site) -> None:
    site.admin()
    async with site.client() as c:
        await login(c)
        for value in ("\u00b2", "\u0661\u0662", "\uff15"):
            response = await c.get("/api/v1/system/logs", params={"before": value})
            assert response.status_code == 400


async def test_an_undeletable_setup_token_does_not_fail_setup(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    auth.write_setup_token(site.data_dir)
    token = (site.data_dir / auth.SETUP_TOKEN_FILE).read_text().strip()

    def refuse(self: Path, missing_ok: bool = False) -> None:
        raise PermissionError("read-only")

    monkeypatch.setattr(Path, "unlink", refuse)
    async with site.client() as c:
        response = await c.post(
            "/api/v1/setup", json={"token": token, "username": "admin", "password": PASSWORD}
        )
        assert response.status_code == 201
        again = await c.post(
            "/api/v1/setup", json={"token": token, "username": "other", "password": PASSWORD}
        )
    assert again.status_code == 404


async def test_without_a_built_interface_pages_say_so(site: Site) -> None:
    async with site.client() as c:
        response = await c.get("/")
        assert response.status_code == 503
        assert "not built" in response.text
        assert (await c.get("/api/v1/nothing")).status_code == 404


async def test_the_built_interface_is_served_after_the_api(tmp_path: Path) -> None:
    static = tmp_path / "static"
    (static / "assets").mkdir(parents=True)
    (static / "index.html").write_text("<!doctype html><title>MCParr</title>")
    (static / "assets" / "app.js").write_text("export {};")
    (tmp_path / "outside.txt").write_text("not served")
    os.symlink(tmp_path / "outside.txt", static / "assets" / "link.txt")
    (tmp_path / "data").mkdir()
    site = Site(tmp_path / "data", static_dir=static)
    async with site.client() as c:
        page = await c.get("/")
        assert page.status_code == 200
        assert "MCParr" in page.text
        assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
        assert (await c.get("/assets/app.js")).status_code == 200
        assert (await c.get("/assets/link.txt")).status_code == 404
        assert (await c.get("/assets/../../outside.txt")).status_code == 404
        assert (await c.get("/missing.js")).status_code == 404
        assert (await c.post("/", json={})).status_code == 405
        assert (await c.get("/api/v1/nothing")).json() == {"error": "not found"}
        assert (await c.post("/api/v1/system/status", json={})).status_code == 405

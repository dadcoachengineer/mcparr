"""A save on the Masking page, and a tool switched on or off, has applied when the request returns
(#408). Through a real server process over HTTP: the reloader polls every 2 seconds, and a save
used to leave the old setting in force for up to that long.

The fake kind of ``markers_service`` answers with one host name that its setting for ``address``
shows or masks, so a stale answer is one that shows what the last save said to mask, or the
reverse."""

from __future__ import annotations

import json
import os
import socket
import statistics
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
import yaml
from test_web_lookup import PASSWORD, Session

from mcparr.credentials import new_mcp_token, open_credential_file, save_credential_file
from mcparr.db import Database
from mcparr.web import auth

pytestmark = pytest.mark.anyio

TESTS = Path(__file__).parent
URL = "/api/v1/settings/masking"
HOST = "nas.example"
SHOWN = f"{HOST} is up"


class Lab:
    def __init__(self, base: str, data_dir: Path, token: str) -> None:
        self.base, self.data_dir, self.token = base, data_dir, token

    def set_case(self, **extra: Any) -> None:
        case = {"texts": [SHOWN], "declared": [[HOST, "address"]], **extra}
        (self.data_dir / "case.json").write_text(json.dumps(case), encoding="utf-8")

    def rows(self) -> list[Any]:
        return list(reversed(Database(self.data_dir / "mcparr.db").masking_changes(1000)))


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture
def lab(tmp_path: Path) -> Iterator[Lab]:
    port = _free_port()
    config = {
        "server": {
            "bind": "127.0.0.1",
            "port": port,
            "allowed_hosts": ["127.0.0.1"],
            "allowed_origins": [f"http://127.0.0.1:{port}"],
            "http_transport": {"enabled": True},
        },
        "instances": [{"kind": "fakenum", "name": "main"}],
    }
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    token, credentials = new_mcp_token(open_credential_file(tmp_path, create=True))
    save_credential_file(tmp_path, credentials)
    auth.create_admin(Database(tmp_path / "mcparr.db"), tmp_path, "admin", PASSWORD)
    found = Lab(f"http://127.0.0.1:{port}", tmp_path, token)
    found.set_case()
    process = subprocess.Popen(
        [sys.executable, str(TESTS / "markers_server.py"), str(tmp_path)],
        env={**os.environ, "PYTHONPATH": f"{TESTS}:{os.environ.get('PYTHONPATH', '')}"},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                break
            except OSError:
                if process.poll() is not None:
                    raise AssertionError(
                        process.stderr.read().decode() if process.stderr else ""
                    ) from None
                time.sleep(0.1)
        yield found
    finally:
        process.terminate()
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:  # pragma: no cover - a server that does not stop
            process.kill()
        if process.stderr:
            process.stderr.close()


@pytest.fixture
async def web(lab: Lab) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        base_url=lab.base, headers={"origin": lab.base}, timeout=30
    ) as client:
        logged = await client.post(
            "/api/v1/login", json={"username": "admin", "password": PASSWORD}
        )
        assert logged.status_code == 200
        client.headers["x-csrf-token"] = logged.json()["csrf_token"]
        yield client


@pytest.fixture
async def mcp(lab: Lab) -> AsyncIterator[Session]:
    session = Session(lab.base, lab.token)
    async with session.client:
        await session.open()
        yield session


async def revision(web: httpx.AsyncClient, url: str = URL) -> str:
    return str((await web.get(url)).json()["revision"])


async def save(web: httpx.AsyncClient, state: str, *, rev: str | None = None) -> httpx.Response:
    return await web.put(
        URL,
        json={
            "revision": rev or await revision(web),
            "services": {"fakenum": {"address": state}},
        },
    )


async def put_into(
    answers: dict[str, httpx.Response], web: httpx.AsyncClient, state: str, rev: str
) -> None:
    answers[state] = await save(web, state, rev=rev)


async def tool_names(mcp: Session) -> list[str]:
    listing = {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}}
    answer = await mcp.client.post("/mcp", json=listing, headers=mcp.headers)
    assert answer.status_code == 200, answer.text
    body = answer.text if answer.text.startswith("{") else answer.text.split("data: ", 1)[1]
    return [t["name"] for t in json.loads(body)["result"]["tools"]]


def shows(answer: str) -> bool:
    assert (HOST in answer) != ("REDACTED-HOST" in answer), answer
    return HOST in answer


async def test_a_call_right_after_a_save_never_sees_the_old_setting_in_60_saves(
    lab: Lab, web: httpx.AsyncClient, mcp: Session
) -> None:
    assert shows(await mcp.read()) is False
    took: list[float] = []
    for n in range(60):
        want = "show" if n % 2 == 0 else "mask"
        started = time.monotonic()
        saved = await save(web, want)
        assert saved.status_code == 200, saved.text
        assert saved.json()["applied"] is True
        answer = await mcp.read()
        took.append(time.monotonic() - started)
        assert shows(answer) is (want == "show"), (n, want)
    # one row for each change, by the web and the person, none from the file
    rows = lab.rows()
    assert [r.source for r in rows] == ["web"] * 60
    assert {r.actor for r in rows} == {"admin"}
    # A save doesn't wait for the poll, which comes every 2 seconds. The median says so, and one
    # slow moment of a busy machine doesn't change it.
    assert statistics.median(took) < 1.0


async def test_switching_a_tool_off_or_on_has_applied_when_the_save_returns(
    lab: Lab, web: httpx.AsyncClient, mcp: Session
) -> None:
    assert "fakenum_read" in await tool_names(mcp)
    for n in range(10):
        off = n % 2 == 0
        rev = await revision(web, "/api/v1/tools")
        saved = await web.put(
            "/api/v1/tools",
            json={
                "revision": rev,
                "tools": {
                    "default": "enabled",
                    "overrides": {"fakenum_read": "disabled"} if off else {},
                },
            },
        )
        assert saved.status_code == 200, saved.text
        assert saved.json()["applied"] is True
        assert ("fakenum_read" in await tool_names(mcp)) is not off
        assert ("no tool named" in await mcp.read()) is off


async def test_two_saves_at_the_same_moment_leave_one_winner_that_has_applied(
    lab: Lab, web: httpx.AsyncClient, mcp: Session
) -> None:
    for n in range(10):
        rev = await revision(web)
        first, second = ("show", "mask") if n % 2 == 0 else ("mask", "show")
        answers: dict[str, httpx.Response] = {}
        async with anyio.create_task_group() as group:
            group.start_soon(put_into, answers, web, first, rev)
            group.start_soon(put_into, answers, web, second, rev)
        codes = sorted(r.status_code for r in answers.values())
        assert codes == [200, 409], codes
        [winner] = [s for s, r in answers.items() if r.status_code == 200]
        assert answers[winner].json()["applied"] is True
        assert shows(await mcp.read()) is (winner == "show")
    assert {r.source for r in lab.rows()} == {"web"}


async def test_a_save_just_after_a_hand_edit_applies_both(
    lab: Lab, web: httpx.AsyncClient, mcp: Session
) -> None:
    path = lab.data_dir / "config.yaml"
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    document["tools"] = {"overrides": {"fakenum_read": "disabled"}}
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    saved = await save(web, "show")  # its revision is read after the edit
    assert saved.status_code == 200, saved.text
    assert saved.json()["applied"] is True
    assert "fakenum_read" not in await tool_names(mcp)  # the hand edit, applied with it
    document["tools"] = {}
    path.write_text(yaml.safe_dump({**document, "masking": document.get("masking")}), "utf-8")
    saved = await save(web, "mask")
    assert saved.json()["applied"] is True
    assert "fakenum_read" in await tool_names(mcp)
    assert shows(await mcp.read()) is False


async def test_a_save_with_a_revision_from_before_a_hand_edit_is_refused_and_logs_nothing(
    lab: Lab, web: httpx.AsyncClient, mcp: Session
) -> None:
    rev = await revision(web)
    path = lab.data_dir / "config.yaml"
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    document["masking"] = {"services": {"fakenum": {"address": "show"}}}
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    refused = await save(web, "mask", rev=rev)
    assert refused.status_code == 409
    with anyio.fail_after(30):  # the poll finds the hand edit
        while not shows(await mcp.read()):
            await anyio.sleep(0.2)
    assert [r.source for r in lab.rows()] == ["file"]


async def test_a_call_that_is_running_keeps_the_settings_it_began_with(
    lab: Lab, web: httpx.AsyncClient, mcp: Session
) -> None:
    lab.set_case(sleep=3.0)
    answers: list[str] = []

    async def slow() -> None:
        answers.append(await mcp.read())

    async with anyio.create_task_group() as group:
        group.start_soon(slow)
        await anyio.sleep(1.0)
        saved = await save(web, "show")
        assert saved.json()["applied"] is True
    assert shows(answers[0]) is False  # it began under the setting that masks
    lab.set_case()
    assert shows(await mcp.read()) is True


async def test_stale_text_is_never_returned_from_a_second_session_either(
    lab: Lab, web: httpx.AsyncClient, mcp: Session
) -> None:
    other = Session(lab.base, lab.token)
    async with other.client:
        await other.open()
        for n in range(10):
            want = "show" if n % 2 == 0 else "mask"
            assert (await save(web, want)).json()["applied"] is True
            assert shows(await other.read()) is (want == "show")

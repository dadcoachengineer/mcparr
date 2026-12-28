"""An instance deleted or renamed in the web interface takes its entry of ``writes`` with it."""

from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

import anyio
import pytest
import yaml
from fake_kinds import FAKE_SERVICE_KINDS
from test_web_instances import URL, Site, arr, create, revision

from mcparr.config import CONFIG_FILE
from mcparr.db import DatabaseError
from mcparr.service import McpService
from mcparr.web import api
from mcparr.web import instances as inst
from mcparr.writes.journal import HEAD_FILE, Journal
from mcparr.writes.settings import drop_instance
from writes.action_fixtures import action

pytestmark = pytest.mark.anyio

NAME = action().name
ENTRY = {"local": True, "actions": {NAME: True}}


def dumped(document: dict[str, Any]) -> str:
    return yaml.safe_dump(json.loads(json.dumps(document)))  # no YAML aliases


def site_with(tmp_path: Path, writes: dict[str, Any] | None, *names: str) -> Site:
    site = Site(tmp_path)
    (tmp_path / CONFIG_FILE).write_text(dumped({} if writes is None else {"writes": writes}))
    service = McpService(
        runtime=site.runtime(),
        kinds=FAKE_SERVICE_KINDS,
        db=site.db,
        health=site.state.health,
        writes_enabled=True,
    )
    site.state.changes = service.change_log
    site.state.actions = {NAME: action()}
    return site


def plans(site: Site) -> list[tuple[object, object, str]]:
    return [(r["detail"], r["client"], str(r["plan"])) for r in Journal(site.db).rows()]


async def added(site: Site, *names: str) -> None:
    async with site.client() as c:
        for name in names:
            assert (await create(c, arr(name))).status_code == 201


async def both_on(tmp_path: Path) -> Site:
    """Two instances, then the settings for both, as a hand edit recorded."""
    site = site_with(tmp_path, None)
    await added(site, "main", "spare")
    document = site.config()
    document["writes"] = {
        "enabled": True,
        "instances": {"main": ENTRY, "spare": ENTRY},
        "acting_user": {"main": 3},
    }
    (tmp_path / CONFIG_FILE).write_text(dumped(document))
    assert site.state.changes is not None
    site.state.changes.record(site.runtime().writes)
    return site


async def test_a_delete_drops_the_entry_in_the_same_save_and_records_who(tmp_path: Path) -> None:
    site = await both_on(tmp_path)
    async with site.client() as c:
        response = await c.request(
            "DELETE", "/api/v1/instances/main", json={"revision": await revision(c)}
        )
    assert response.status_code == 200
    assert site.config()["writes"] == {"enabled": True, "instances": {"spare": ENTRY}}
    detail, client, plan = plans(site)[-1]
    assert (detail, client) == ("source: web", "admin")
    assert "writes.instances.main.local: on -> not set" in plan
    await added(site, "main")
    assert site.runtime().writes.instances.get("main") is None


async def test_a_rename_drops_the_entry_of_the_old_name_and_of_the_new(tmp_path: Path) -> None:
    site = await both_on(tmp_path)
    document = site.config()
    document["writes"]["instances"]["third"] = ENTRY  # left by hand, with no instance
    (tmp_path / CONFIG_FILE).write_text(dumped(document))
    async with site.client() as c:
        response = await c.put(
            "/api/v1/instances/main",
            json={"revision": await revision(c), "instance": arr("third", value=None)},
        )
    assert response.status_code == 200, response.text
    assert site.config()["writes"] == {"enabled": True, "instances": {"spare": ENTRY}}
    assert plans(site)[-1][:2] == ("source: web", "admin")


async def test_a_new_instance_does_not_take_up_an_entry_left_by_hand(tmp_path: Path) -> None:
    site = site_with(tmp_path, {"enabled": True, "instances": {"main": ENTRY}})
    await added(site, "main")
    assert site.config()["writes"] == {"enabled": True}
    assert site.runtime().writes.instances == {}


async def test_a_save_under_the_same_name_keeps_the_entry_and_records_a_new_address(
    tmp_path: Path,
) -> None:
    site = await both_on(tmp_path)
    async with site.client() as c:
        response = await c.put(
            "/api/v1/instances/main",
            json={
                "revision": await revision(c),
                "instance": arr("main", url=URL.replace("10", "11")),
            },
        )
    assert response.status_code == 200, response.text
    assert set(site.config()["writes"]["instances"]) == {"main", "spare"}
    detail, client, plan = plans(site)[-1]
    assert (detail, client) == ("source: web", "admin")
    assert plan.startswith("writes.instance_is.main: ")


async def test_a_hand_edit_no_reload_has_seen_is_recorded_as_the_files(tmp_path: Path) -> None:
    site = await both_on(tmp_path)
    document = site.config()
    document["writes"]["tags"] = {"protected": ["by-hand"]}
    (tmp_path / CONFIG_FILE).write_text(dumped(document))
    async with site.client() as c:
        await c.request("DELETE", "/api/v1/instances/main", json={"revision": await revision(c)})
    (held, saved) = plans(site)[-2:]
    assert held[:2] == ("source: file", None)
    assert "by-hand" in held[2]
    assert saved[:2] == ("source: web", "admin")
    assert "by-hand" not in saved[2]


async def test_without_the_section_a_delete_makes_no_journal(tmp_path: Path) -> None:
    site = site_with(tmp_path, None)
    await added(site, "main")
    async with site.client() as c:
        await c.request("DELETE", "/api/v1/instances/main", json={"revision": await revision(c)})
    assert plans(site) == []
    assert not (tmp_path / HEAD_FILE).exists()
    assert "writes" not in site.config()


@pytest.mark.parametrize(
    ("section", "left"),
    [
        (None, None),
        ("text", "text"),
        ({"enabled": True}, {"enabled": True}),
        ({"instances": {"main": ENTRY}}, None),
        ({"instances": "text", "docker": {"main": {}}}, {"instances": "text"}),
        ({"notify_confirm": {"main": "model", "b": "model"}}, {"notify_confirm": {"b": "model"}}),
    ],
)
def test_what_is_dropped(section: object, left: object) -> None:
    assert drop_instance(section, "main") == left


async def test_a_save_and_a_delete_write_the_file_inside_their_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = await both_on(tmp_path)
    real = inst.write_config
    held: list[bool] = []

    def write(*args: Any) -> bytes:
        other = sqlite3.connect(site.db.path, timeout=0)
        try:
            other.execute("BEGIN IMMEDIATE")
            held.append(False)
            other.execute("ROLLBACK")
        except sqlite3.OperationalError:
            held.append(True)  # the record's transaction is open
        finally:
            other.close()
        return real(*args)

    monkeypatch.setattr(inst, "write_config", write)
    async with site.client() as c:
        changed = {
            "revision": await revision(c),
            "instance": arr("main", url=URL.replace("10", "11"), value="fake-key-0003"),
        }
        assert (await c.put("/api/v1/instances/main", json=changed)).status_code == 200
        body = {"revision": await revision(c)}
        response = await c.request("DELETE", "/api/v1/instances/spare", json=body)
    assert response.status_code == 200
    assert held == [True, True]
    assert [p[:2] for p in plans(site)[-2:]] == [("source: web", "admin")] * 2


async def test_a_save_is_made_and_recorded_where_who_saved_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = await both_on(tmp_path)
    changed = site.runtime().config.model_copy(update={"writes": {"enabled": True}})
    written: list[bool] = []

    def unread() -> None:
        raise DatabaseError("fake")

    monkeypatch.setattr(site.db, "admin", unread)
    api._record_writes(site.state, changed, write=lambda: written.append(True))
    assert written == [True]
    assert plans(site)[-1][:2] == ("source: web", None)


async def test_a_save_does_not_wait_for_a_locked_journal_and_is_recorded_as_the_pages(
    tmp_path: Path,
) -> None:
    site = await both_on(tmp_path)
    assert site.state.changes is not None
    gaps: list[float] = []

    async def beat() -> None:
        last = anyio.current_time()
        while True:
            await anyio.sleep(0.01)
            now = anyio.current_time()
            gaps.append(now - last)
            last = now

    async with site.client() as c:
        body = {
            "revision": await revision(c),
            "instance": arr("main", url=URL.replace("10", "11"), value="fake-key-0003"),
        }
        fd = os.open(tmp_path, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            async with anyio.create_task_group() as group:
                group.start_soon(beat)
                await anyio.sleep(0.02)
                start = time.monotonic()
                response = await c.put("/api/v1/instances/main", json=body)
                took = time.monotonic() - start
                await anyio.sleep(0.02)
                group.cancel_scope.cancel()
        finally:
            os.close(fd)
    assert response.status_code == 200, response.text
    assert took < 3
    assert max(gaps) < 3
    assert site.config()["instances"][0]["url"] == URL.replace("10", "11")
    assert site.state.changes.retry()
    detail, client, plan = plans(site)[-1]
    assert (detail, client) == ("source: web", "admin")
    assert plan.startswith("writes.instance_is.main: ")

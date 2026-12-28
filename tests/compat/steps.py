"""What an owner does in the tests, and what is read from a data folder."""

from __future__ import annotations

import re
import shutil
import sqlite3
import time
from pathlib import Path
from typing import Any

from writes.journal_rig import Clock, Rig

from compat.releases import PATIENCE, Server

ACTION = "sonarr_set_monitored"

# The end of sonarr_item's entry: its output model, then its own title.
ITEM_TITLE = re.compile(r'("title":"Items"(?:,"type":"object")?\},"title":"Sonarr series)"')


def rows(data: Path) -> dict[str, list[dict[str, Any]]]:
    """Every row of every table of ``mcparr.db``."""
    conn = sqlite3.connect(data / "mcparr.db")
    try:
        conn.row_factory = sqlite3.Row
        names = [
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            if not row[0].startswith("sqlite_")
        ]
        return {
            name: [dict(row) for row in conn.execute(f"SELECT * FROM {name}")]  # noqa: S608
            for name in names
        }
    finally:
        conn.close()


def lost(before: dict[str, list[dict[str, Any]]], data: Path) -> list[str]:
    """The rows of ``before`` that the database in ``data`` no longer holds, each named by its
    table. A column that came since is not looked at, nor when something was last used. Nor is
    the masking policy last logged: it is one row of the present state, which a release with new
    apps writes again."""
    now = rows(data)
    return [
        f"{table}: {row}"
        for table, kept in before.items()
        if table != "masking_snapshot"
        for row in kept
        if not any(_still(row) <= _still(other) for other in now.get(table, []))
    ]


def _still(row: dict[str, Any]) -> set[tuple[str, Any]]:
    """The row without the times that a use of a token or a session moves."""
    return {item for item in row.items() if item[0] not in ("last_used", "last_seen")}


def copy_of(data: Path, name: str) -> Path:
    return Path(shutil.copytree(data, data.parent / name))


def save_settings(server: Server, **settings: Any) -> None:
    now = server.web("GET", "/settings/general")
    server.web(
        "PUT",
        "/settings/general",
        revision=now["revision"],
        server={**now["server"], **settings},
    )


def make_token(server: Server, name: str) -> str:
    revision = server.web("GET", "/settings/tokens")["revision"]
    value: str = server.web("POST", "/settings/tokens", name=name, revision=revision)["token"]
    return value


def set_level(server: Server, name: str, tier: str) -> None:
    revision = server.web("GET", "/settings/tokens")["revision"]
    server.web("PUT", f"/settings/tokens/{name}/tier", tier=tier, revision=revision)


def switch_changes(server: Server, on: bool) -> None:
    """The Changes page: the main switch, the instance's class and the one action."""
    revision = server.web("GET", "/settings/writes")["revision"]
    instance = {"classes": {"local": on}, "actions": {ACTION: on}}
    changes = {"enabled": on, "instances": {"sonarr-main": instance}}
    server.web("PUT", "/settings/writes", revision=revision, changes=changes)


def offered(server: Server) -> list[str]:
    """The actions the Changes page says are in force for an instance."""
    view = server.web("GET", "/settings/writes")
    return [a["name"] for i in view["instances"] for a in i["actions"] if a["in_force"]]


def await_offered(server: Server, token: str) -> None:
    """The server takes the right to make changes after it starts to listen."""
    deadline = time.monotonic() + PATIENCE
    while ACTION not in server.tools(token):
        assert time.monotonic() < deadline, "the action was never offered"
        time.sleep(0.05)


def record_a_change(data: Path) -> None:
    """A change in the journal as this version records one: before the send, and its end. No
    server may be running: this takes the lease and gives it up."""
    rig = Rig(data, name="compat", wall=Clock(time.time()))
    assert rig.lease.acquire()
    try:
        rig.send(settle="applied")
    finally:
        rig.lease.release()


def as_now(text: str) -> str:
    """``text``, a list of tools as an older release sent it, with what has been changed on
    purpose since: ``sonarr_item`` got a title of its own (#645), in its annotations and itself.
    Nothing else of the list may differ."""
    text = text.replace(
        '"title":"Sonarr series"},"description":"One series by',
        '"title":"Sonarr series details"},"description":"One series by',
    )
    return ITEM_TITLE.sub(r'\1 details"', text)

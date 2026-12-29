"""The data folders that older releases made, kept as text under ``fixtures/<version>/``.

``database.sql`` is SQLite's own dump of ``mcparr.db``, the other files are those of the data
folder as the release left them, ``known.json`` holds what a test has to know (the made-up token
values, password and session cookie). ``fixtures/answers-0.6.3.json`` is what 0.6.3 answers on
such a folder to ``initialize``, ``server/discover`` and ``tools/list``.

They are made again from the git tags with ``python tests/compat/regenerate.py``. ``unpack``
puts a folder together: the app's port is filled in and every time is moved up to now, so that
nothing is pruned or expires because the fixture has aged.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

FIXTURES: Final = Path(__file__).with_name("fixtures")
# The files of a data folder, and the name each is kept under here: git ignores a file that is
# called credentials.json, wherever it is.
FILES: Final = {
    "config.yaml": "config.yaml",
    "credentials.json": "credentials.fixture.json",
    "tokens.json": "tokens.json",
}
# Stands for the port of the app the instance of the folder points at.
PORT: Final = "{APP_PORT}"
# Every column of the older releases that holds a time of day.
TIMES: Final = {
    "activity": ("time",),
    "app_log": ("time",),
    "admin": ("created_at",),
    "sessions": ("created_at", "last_seen"),
    "bindings": ("confirmed_at",),
    "app_snapshot": ("taken",),
    "token_use": ("last_used",),
    "token_name": ("time",),
    "masking_changes": ("time",),
    "login_rejections": ("time",),
}


@dataclass(frozen=True)
class Folder:
    version: str
    path: Path
    # Token names to their values.
    tokens: dict[str, str]
    password: str
    cookie: str


def answers() -> dict[str, list[str]]:
    """For each era, 0.6.3's greeting and list of tools."""
    found: dict[str, list[str]] = json.loads((FIXTURES / "answers-0.6.3.json").read_text())
    return found


def _private(path: Path, content: str) -> None:
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as handle:
        handle.write(content)


def unpack(version: str, into: Path, app_port: int) -> Folder:
    """The folder ``version`` made, in ``into``, which must not exist yet."""
    source = FIXTURES / version
    known: dict[str, Any] = json.loads((source / "known.json").read_text())
    shift = time.time() - known["made_at"]
    into.mkdir(mode=0o700)
    for name, kept in FILES.items():
        if not (source / kept).exists():
            continue
        text = (source / kept).read_text().replace(PORT, str(app_port))
        if name == "tokens.json":
            listed = json.loads(text)
            for token in listed["tokens"]:
                for key in ("made", "expires"):
                    if key in token:
                        token[key] += shift
            text = json.dumps(listed, indent=2, sort_keys=True)
        _private(into / name, text)
    sql = (source / "database.sql").read_text().replace(PORT, str(app_port))
    _private(into / "mcparr.db", "")
    conn = sqlite3.connect(into / "mcparr.db")
    try:
        conn.executescript(sql)
        have = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
        # The log of masking changes refuses an update: its guards step aside for the move.
        guards = conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'trigger'"
        ).fetchall()
        for name, _ in guards:
            conn.execute(f"DROP TRIGGER {name}")
        for table, columns in TIMES.items():
            if table in have:
                for column in columns:
                    conn.execute(f"UPDATE {table} SET {column} = {column} + ?", (shift,))  # noqa: S608
        for _, guard in guards:
            conn.execute(guard)
        conn.commit()
    finally:
        conn.close()
    return Folder(version, into, known["tokens"], known["password"], known["cookie"])

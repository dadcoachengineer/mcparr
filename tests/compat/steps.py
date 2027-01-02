"""What an owner does in the tests, and what is read from a data folder."""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
import time
from pathlib import Path
from typing import Any, Final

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
    apps writes again. Nor the lease of the right to make changes, which each server takes."""
    now = rows(data)
    return [
        f"{table}: {row}"
        for table, kept in before.items()
        if table not in ("masking_snapshot", "writes_lease")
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


def _or_null(kind: str, description: str, title: str, **more: object) -> str:
    """An optional argument's schema, as the tool list writes it."""
    return json.dumps(
        {
            "anyOf": [{**more, "type": kind}, {"type": "null"}],
            "default": None,
            "description": description,
            "title": title,
        },
        separators=(",", ":"),
    )


_STATUS = _or_null(
    "string",
    "Only series of this status",
    "Status",
    enum=["continuing", "ended", "upcoming", "deleted"],
)
_MONITORED = _or_null(
    "boolean", "true: only series Sonarr monitors; false: only those it does not", "Monitored"
)
_COMPLETE = _or_null(
    "boolean",
    "true: only complete series, as the tool's description says; false: only those that are not",
    "Complete",
)
_FILTERS = f'"status":{_STATUS},"monitored":{_MONITORED},"complete":{_COMPLETE}'
_SIZE = '"size_on_disk_bytes":{"anyOf":[{"type":"number"},{"type":"null"}],"title":"Size On Disk '
_ADDED = (
    'Bytes"},"added":{"anyOf":[{"type":"string"},{"type":"null"}],'
    '"description":"When Sonarr got the series (UTC)"'
)
_NOT_COUNTED = (
    '"episodes_not_counted":{"anyOf":[{"type":"integer"},{"type":"null"}],"description":'
    '"Episodes not in `episodes`: no file, and not monitored, not aired yet or with no air '
    'date","title":"Episodes Not Counted"},'
)

SERIES_CHANGES = (
    (
        "series with no episode files (`has_file`=false). Each row: Sonarr's id, title, year, "
        "status, seasons, episodes and those with files, size on disk, when Sonarr got it.",
        "series with no episode files (`has_file`=false). `status`, `monitored` and `complete` "
        "filter too. Complete: Sonarr counts at least one episode, and each one it counts has a "
        "file. It counts an episode that has a file, or is monitored and has aired, specials too. "
        "Each row: Sonarr's id, title, year, status, monitored, seasons, episodes counted, those "
        "with files and those not counted, size on disk, when Sonarr got it.",
    ),
    # The arguments end in one of two ways, by the protocol's order of a schema's keys.
    *(
        (f'"title":"Order"}}}},{end}', f'"title":"Order"}},{_FILTERS}}},{end}')
        for end in (
            '"type":"object","additionalProperties":false,"title":"SeriesInput"}',
            '"title":"SeriesInput"}',
        )
    ),
    (_SIZE + _ADDED, _NOT_COUNTED + _SIZE + _ADDED),
    (
        '"episodes_with_files","size_on_disk_bytes","added","tvdb_id"],"title":"SeriesRow"',
        '"episodes_with_files","episodes_not_counted","size_on_disk_bytes","added","tvdb_id"],'
        '"title":"SeriesRow"',
    ),
)


# What the library lists say of an entry a filter could not be answered for, as it is worded now.
_UNCLEAR: Final = ("(no size, date or flag)", "(no size, date, flag, status or episode numbers)")


# ``stack_health`` says why a caller is offered no change tool (#680).
_SWITCHED_OFF: Final = '"title":"Tools Switched Off","type":"integer"},'
_WITHHELD: Final = (
    '"changes_withheld":{"anyOf":[{"enum":["token_level","search_level","default_token","stdio"],'
    '"type":"string"},{"type":"null"}],"default":null,"description":"Set when this caller is '
    "offered no tool for any change switched on, or none for a search or approval that is on: "
    "token_level (the token's level allows none), search_level (it allows no search or "
    "approval), default_token (that token always stays read-only) or stdio (no change is made "
    'over stdio)","title":"Changes Withheld"},'
)
# As 0.9.0 sent it: no ``search_level``, which came with the searches.
_WITHHELD_0_9_0: Final = (
    '"changes_withheld":{"anyOf":[{"enum":["token_level","default_token","stdio"],'
    '"type":"string"},{"type":"null"}],"default":null,"description":"Set when changes are '
    "switched on and this caller is offered no tool for them: token_level (the token's level "
    "allows none), default_token (that token always stays read-only) or stdio (no change is "
    'made over stdio)","title":"Changes Withheld"},'
)


# A disabled instance left out of a long answer is listed with those that are well (#696).
_WELL: Final = (
    "The instances that are well and are not shown",
    "The instances that are well or disabled and are not shown",
)


def as_now(text: str) -> str:
    """``text``, a list of tools as an older release sent it, with what has been changed on
    purpose since: ``sonarr_item`` got a title of its own (#645), in its annotations and itself,
    and ``sonarr_series`` got three filters and a field (#646), and the library lists' note on
    what could not be answered names two more, and ``stack_health`` got ``changes_withheld`` (#680)
    and says that ``not_shown_well`` names disabled instances too (#696).
    From 0.9.0, which has all of that but the last, ``changes_withheld`` got ``search_level``.
    Nothing else of the list may differ."""
    if _WITHHELD_0_9_0 in text:
        return text.replace(_WITHHELD_0_9_0, _WITHHELD).replace(*_WELL)
    for old, new in (*SERIES_CHANGES, _UNCLEAR, _WELL):
        text = text.replace(old, new)
    text = text.replace(_SWITCHED_OFF, _SWITCHED_OFF + _WITHHELD)
    text = text.replace(
        '"title":"Sonarr series"},"description":"One series by',
        '"title":"Sonarr series details"},"description":"One series by',
    )
    return ITEM_TITLE.sub(r'\1 details"', text)

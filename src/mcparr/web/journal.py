"""The journal of changes, for the web interface: its entries, its state, its full check and what
the owner can do about it.

An entry is one change (one attempt) with its steps. A step is shown as it is stored: the journal
masked its texts when it wrote them, and nothing here looks behind a mask. The columns that hold
the digests of the chain, of a target and of a preview are not given out; the note of an accepted
restore names two digests of the chain, which are no secrets.

Every function reads the disk: call it from a worker thread.
"""

from __future__ import annotations

import hashlib
import logging
import math
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final

from mcparr.db import Database, DatabaseError
from mcparr.health import Health
from mcparr.web.instances import InstanceError
from mcparr.writes.journal import (
    HEALTH_PRUNE,
    Code,
    Journal,
    Problem,
    Refused,
    verify,
)

_log = logging.getLogger("mcparr.web")

PAGE: Final = 50
MAX_PAGE: Final = 200
EVENTS: Final = (
    "asked",
    "sending",
    "settled",
    "reconciled",
    "declined",
    "cancelled",
    "timed_out",
    "refused",
    "config",
    "start",
    "prune",
    "clock",
    "head_repaired",
    "restore_ack",
    "lease",
)
# What of a row the page is given.
_SHOWN: Final = (
    "time",
    "event",
    "outcome",
    "token_id",
    "tier",
    "client",
    "address",
    "tool",
    "instance",
    "class",
    "target",
    "plan",
    "confirmed_by",
    "latency_ms",
    "status",
    "detail",
)
# A change that needs a look: ended unknown, and neither reviewed nor found applied since.
_LOOK: Final = (
    "SELECT attempt FROM journal WHERE event = 'settled' AND outcome = 'unknown' AND attempt"
    " NOT IN (SELECT attempt FROM journal WHERE event = 'reconciled'"
    " AND (outcome IS NULL OR outcome = 'applied'))"
)
# Why the journal takes no change, as the page words it.
_KINDS: Final = {
    Code.LOCKED: "restored",
    Code.BROKEN: "broken",
    Code.NO_KEY: "no_key",
    Code.CLOCK: "clock",
}
_PROBLEMS: Final = {
    Problem.NO_KEY: "no_key",
    Problem.BAD_ROW: "broken",
    Problem.BAD_ANCHOR: "broken",
}
_UNWRITABLE: Final = "MCParr cannot write its journal now: see System, Logs"


def _plain(value: object) -> str | int | float | None:
    """A stored value as JSON can hold it; a hand edit can put anything in a column."""
    if isinstance(value, str):
        return value.encode("utf-8", "replace").decode("utf-8")
    if isinstance(value, int) or (isinstance(value, float) and math.isfinite(value)):
        return value
    return None


def _text(raw: bytes) -> str:
    return raw.decode("utf-8", "replace")


def entries(
    db: Database,
    *,
    event: str | None = None,
    attention: bool = False,
    before: int | None = None,
    limit: int = PAGE,
    token_names: Mapping[str, str],
    titles: Mapping[str, str],
) -> dict[str, Any]:
    """The changes, the one begun last first, each with all its rows. ``event`` and
    ``attention`` choose the changes, never the rows of one. ``titles`` names the actions of this
    build; a step of another tool has none."""
    where: list[str] = []
    values: list[object] = []
    if event is not None:
        where.append("attempt IN (SELECT attempt FROM journal WHERE event = ?)")
        values.append(event)
    if attention:
        where.append(f"attempt IN ({_LOOK})")
    chosen = f" WHERE {' AND '.join(where)}" if where else ""
    older = ""
    if before is not None:
        older = " HAVING MIN(id) < ?"
        values.append(before)
    query = (
        f"SELECT attempt, MIN(id) FROM journal{chosen}"  # noqa: S608 - fixed text
        f" GROUP BY attempt{older} ORDER BY MIN(id) DESC LIMIT ?"
    )
    try:
        with db.reading() as conn:
            conn.text_factory = _text
            found = conn.execute(query, (*values, limit + 1)).fetchall()
            more = len(found) > limit
            found = found[:limit]
            look = {row[0] for row in conn.execute(_LOOK)}
            shown = []
            for attempt, first in found:
                rows = conn.execute(
                    f"SELECT {', '.join(_SHOWN)} FROM journal"  # noqa: S608 - fixed names
                    " WHERE attempt IS ? ORDER BY id",
                    (attempt,),
                ).fetchall()
                steps = [dict(zip(_SHOWN, map(_plain, row), strict=True)) for row in rows]
                for step in steps:
                    named = token_names.get(str(step["token_id"]))
                    step["token"] = named if step["token_id"] is not None else None
                    step["title"] = titles.get(str(step["tool"]))
                shown.append(
                    {
                        "id": first,
                        "attempt": _plain(attempt),
                        "needs_look": attempt in look,
                        "steps": steps,
                    }
                )
            present = [row[0] for row in conn.execute("SELECT DISTINCT event FROM journal")]
    except sqlite3.Error as error:
        raise DatabaseError(f"the journal cannot be read: {type(error).__name__}") from None
    return {
        "entries": shown,
        "next_before": shown[-1]["id"] if more else None,
        "events": [name for name in EVENTS if name in present],
        "to_look_at": bool(look),
    }


def _restore_revision(data_dir: Path) -> str:
    """What a page saw of a head that does not match, to refuse an answer to another one."""
    try:
        report = verify(data_dir)
    except (DatabaseError, OSError, Refused):
        return ""
    seen = repr((report.problem, report.newest, report.head))
    return hashlib.sha256(seen.encode()).hexdigest()


def state(journal: Journal) -> dict[str, Any] | None:
    """Why no change can be made now, as far as a look without a full check can tell."""
    refused = journal.locked()
    if refused is None:
        return None
    kind = _KINDS.get(refused.code, "unreadable")
    found: dict[str, Any] = {"kind": kind}
    if kind == "restored":
        found["revision"] = _restore_revision(journal.data_dir)
    return found


def prune_held(health: Health) -> str | None:
    """What the journal says of old rows it did not remove."""
    return next((m.message for m in health.messages() if m.key == HEALTH_PRUNE), None)


def run_check(journal: Journal) -> dict[str, Any]:
    """The full check. A data directory with no journal is left without one."""
    try:
        report = journal.check()
    except (Refused, DatabaseError, sqlite3.Error, OSError):
        _log.warning("the journal was not checked", exc_info=True)
        return {"rows": 0, "removed": 0, "problem": "unreadable", "bad_row": None}
    problem: str | None = None
    if report.problem is not None:
        problem = _PROBLEMS.get(report.problem, "restored")
    else:
        refused = journal.locked()
        if refused is not None:
            problem = _KINDS.get(refused.code, "unreadable")
    return {
        "rows": report.rows,
        "removed": report.removed,
        "problem": problem,
        "bad_row": report.bad_row,
    }


def review(journal: Journal, attempt: str) -> None:
    """The owner has looked at a change whose outcome is unknown."""
    try:
        done = journal.mark_reviewed(attempt)
    except (Refused, DatabaseError, sqlite3.Error, OSError):
        raise InstanceError(409, _UNWRITABLE) from None
    if not done:
        raise InstanceError(409, "this change no longer needs a look: reload the page")
    try:
        # Also tells how many still need a look.
        journal.recover()
    except (Refused, DatabaseError, sqlite3.Error, OSError):
        _log.warning("the journal was not looked at again", exc_info=True)


def acknowledge_restore(journal: Journal, revision: str, by: str) -> None:
    """The owner says a backup was restored on purpose, of the mismatch the page showed."""
    now = state(journal)
    if now is None or now["kind"] != "restored" or now["revision"] != revision:
        raise InstanceError(409, "the journal changed since this page loaded: reload the page")
    try:
        journal.acknowledge_restore(by)
    except Refused as refused:
        why = {
            Code.BROKEN: "the journal also fails its check, which this cannot clear",
            Code.NO_KEY: "journal.key is missing or cannot be read, which this cannot clear",
        }.get(refused.code, _UNWRITABLE)
        raise InstanceError(409, why) from None


def remove_old(journal: Journal, health: Health, days: int) -> int:
    """The removal the journal held back as large, now that the owner asks for it."""
    if prune_held(health) is None:
        raise InstanceError(409, "no removal waits for you: reload the page")
    try:
        return journal.prune(days=days, allow_large=True).removed
    except (Refused, DatabaseError, sqlite3.Error, OSError):
        raise InstanceError(409, _UNWRITABLE) from None

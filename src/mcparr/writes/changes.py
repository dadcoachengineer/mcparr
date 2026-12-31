"""The record of changes to the settings of changes, in the journal.

A ``config`` row says who changed what, from what to what, and from where: ``web`` for a save in
the interface, ``file`` for a hand edit or anything else a reload found. The settings last
recorded are kept in ``writes_snapshot`` and updated in the transaction that appends the row, so
a change is recorded once, also over restarts and by two processes.

**No action is on before the settings that switch it on are in the journal**
(:meth:`ChangeLog.holds`), nor while the journal takes no change. Whether it does is kept in
memory, so that listing and calling tools read no disk and wait for no lock:
:meth:`ChangeLog.record` sets it, and :meth:`ChangeLog.look` asks again in a worker thread.
Sending does not rest on it: the journal refuses there by itself, under its lock. The answer
says that the journal is not locked and can be read, not that it takes a write: where it stops
taking writes while the settings last recorded are in force, their actions stay offered and
nothing is said until a row is tried or a change is about to be sent. Where the row
cannot be written the change stays in the file, no action is offered, and the record is tried
again at the caller's pace, as a try leaves nothing behind. A row that was written and is not
found again leaves one at each try, so those come ever further apart (:data:`LOST_DELAYS`),
until the settings change or MCParr starts. An installation with no ``writes`` section has
nothing to record: no row, no key and no head file are made. Only what the journal holds is
compared: settings changed to others that could not be recorded, and then back, leave no row
about the others.

**A row is never stored withheld.** The journal withholds a whole text that holds a value MCParr
holds, so each name and value of a change is looked at by itself and only that part is replaced;
the setting's own words stay. Those words and the names of MCParr's actions are shown as they
are, even where a held value is the same word. A row the journal would still alter is not written;
the address the save came from may be withheld.

While a record waits, the owner is told on Home only where the settings switch something on:
with nothing wanted, nothing is missing, and the journal's own message that it cannot be written
is taken down too. The log says it when it starts, when the reason changes and when it is over,
and, where something is switched on, at most once an hour in between.

Every method that records reads and writes the disk. It waits :data:`RECORD_WAIT_SECONDS` for
each lock and no longer: a busy journal leaves the record waiting.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import Final

import anyio

from mcparr.db import Database, DatabaseError
from mcparr.health import Health, Severity
from mcparr.writes.journal import (
    HEALTH_JOURNAL,
    Code,
    Entry,
    Journal,
    Refused,
    _is_full,
)
from mcparr.writes.settings import (
    ENDED_VALUE,
    TARGET_KEY,
    UNTIL_KEY,
    Policy,
    PolicyValue,
    WriteSettings,
)

_log = logging.getLogger("mcparr.writes.changes")

HEALTH_UNRECORDED: Final = "writes:unrecorded"
# The journal keeps 8000 characters of a row's plan, after masking: a change that needs more is
# written in several rows.
_ROW_CHARS: Final = 3000
_ITEM_CHARS: Final = 600
# How a setting's words end where they are longer than that. A list is never cut.
_CUT: Final = " [cut]"
# What the journal keeps of a client's name.
_CLIENT_CHARS: Final = 100
# The words a change is written in, which are MCParr's own and no value of anyone's.
_OWN_VALUES: Final = frozenset(
    {"person", "model", "every tag", "person for every action", "cannot be read", ENDED_VALUE}
)
_SWITCH: Final = "writes.enabled"
_UNTIL: Final = f"writes.{UNTIL_KEY}"
# The settings whose key names an instance, after the section's name.
_BY_INSTANCE: Final = frozenset(
    {"instances", "instance_is", "docker", "acting_user", "notify_confirm"}
)
# How long after each try that was written and not found again, the last one from then on.
LOST_DELAYS: Final = (10.0, 60.0, 300.0, 1800.0, 3600.0)
# The least between two lines that say the same about a record that waits.
LOG_SECONDS: Final = 3600.0
# How long a look at the journal may take before it counts as locked.
LOOK_SECONDS: Final = 2.0
# How long a record waits for each lock of the journal and the database. A save in the interface
# records on the event loop, and the retry and the reload hold ChangeLog's own lock meanwhile: a
# busy journal is left to the next try.
RECORD_WAIT_SECONDS: Final = 0.2


@dataclass(frozen=True)
class _Why:
    """Why a record waits: for the log, and in the owner's words."""

    log: str
    owner: str


_NOT_FOUND: Final = _Why(
    "written and not found again", "what was written to the journal was not found again"
)
_REFUSALS: Final = {
    Code.LOCKED: "the journal does not match the database, as after the database was restored",
    Code.BROKEN: "the journal is damaged",
    Code.NO_KEY: "the key that protects the journal is missing or cannot be read",
    Code.UNWRITABLE: "the journal cannot be written",
    Code.CLOCK: "the clock is earlier than the journal's last entry",
}
_FULL: Final = "the disk is full"
_WITHHELD: Final = _Why(
    "a row would be withheld",
    "a value MCParr keeps hidden stands in what would be written down",
)


def _why(error: Exception) -> _Why:
    # The journal refuses with the failure it met as the context. A full disk is told by that
    # failure, by the journal's own rule, and every other reason by the refusal's code.
    cause = error.__context__ if isinstance(error, Refused) else error
    full = isinstance(cause, Exception) and _is_full(cause)
    if isinstance(error, Refused):
        owner = _REFUSALS.get(error.code, "the journal refused the record")
        name = error.code.value
    else:
        owner, name = "the database cannot be read or written", type(error).__name__
    return _Why(f"{name}, disk full" if full else name, _FULL if full else owner)


class _Altered(Exception):
    """The journal would not keep a row as it was written."""


@dataclass(frozen=True)
class _Said:
    """The last line about a record that waits."""

    wanted: bool
    why: str
    at: float


@dataclass(frozen=True)
class _Lost:
    """Settings whose record was written and not found again: how often, and when next."""

    policy: Policy
    tries: int
    due: float


@dataclass(frozen=True)
class _Source:
    source: str = "file"
    actor: str | None = None
    address: str | None = None


def _shown(value: PolicyValue | None, part: Callable[[str], str]) -> str:
    if value is None:
        return "not set"
    if value is True:
        return "on"
    if value is False:
        return "off"
    if isinstance(value, list):
        return ", ".join(part(item) for item in value)
    if isinstance(value, str) and value in _OWN_VALUES:
        return value
    return part(str(value))  # a number too may be a value MCParr holds


def _named(key: str, part: Callable[[str], str], actions: Collection[str]) -> str:
    """``key`` with the names in it looked at; the settings' own words are left as they are."""
    words = key.split(".")
    if len(words) > 2 and words[1] in _BY_INSTANCE:
        words[2] = part(words[2])
    for at, before in ((4, "actions"), (2, "confirmers")):
        if len(words) > at and words[at - 1] == before and words[at] not in actions:
            words[at] = part(words[at])
    return ".".join(words)


def _same(one: Policy, other: Policy) -> bool:
    """Equal as stored: ``1`` and ``true`` are not."""
    return json.dumps(one, sort_keys=True) == json.dumps(other, sort_keys=True)


def _differences(
    old: Policy,
    new: Policy,
    part: Callable[[str], str] = str,
    actions: Collection[str] = (),
) -> list[tuple[str, str, PolicyValue | None]]:
    """Each setting that differs: its key, the words that say how, and what the snapshot holds
    for it once they are written (None: nothing). A list may take several, one after another.
    ``part`` is what each name and value is written as, and ``actions`` the names of MCParr's
    own actions."""
    found: list[tuple[str, str, PolicyValue | None]] = []
    for key in sorted(old.keys() | new.keys()):
        before, after = old.get(key), new.get(key)
        if type(before) is type(after) and before == after:
            continue
        if key.startswith(TARGET_KEY):
            # An app's name and a digest, both MCParr's own.
            was, now = (str(v) if v is not None else "not set" for v in (before, after))
        elif isinstance(after, list) and isinstance(before, str):
            # From "every tag" to a list: the list is then written as added to an empty one.
            empty: list[str] = []
            name = _named(key, part, actions)
            found.append((key, f"{name}: {_shown(before, part)} -> listed names", empty))
            found.extend((key, *step) for step in _list_steps(name, empty, after, part))
            continue
        elif isinstance(before, list) and isinstance(after, str):
            was, now = "listed names", _shown(after, part)
        elif isinstance(before, list) or isinstance(after, list):
            name = _named(key, part, actions)
            found.extend((key, *step) for step in _list_steps(name, before, after, part))
            continue
        else:
            was, now = _shown(before, part), _shown(after, part)
        text = f"{_named(key, part, actions)}: {was} -> {now}"
        if len(text) > _ITEM_CHARS:
            text = text[: _ITEM_CHARS - len(_CUT)] + _CUT
        found.append((key, text, after))
    return found


def _list_steps(
    name: str,
    before: PolicyValue | None,
    after: PolicyValue | None,
    part: Callable[[str], str],
) -> list[tuple[str, PolicyValue | None]]:
    """What a list of names gained and lost, in items of at most :data:`_ITEM_CHARS` characters
    (a name longer than that stands whole in its own), each with the list as it then stands. No
    name is left out or cut."""
    was = before if isinstance(before, list) else []
    now = after if isinstance(after, list) else []
    held = list(was)
    steps: list[tuple[str, PolicyValue | None]] = []
    for word, changed in (
        ("added", [n for n in now if n not in was]),
        ("removed", [n for n in was if n not in now]),
    ):
        lead = f"{name}: {word} "
        chunks: list[tuple[list[str], str]] = []
        for item in changed:
            shown = part(item)
            if chunks and len(lead) + len(chunks[-1][1]) + 2 + len(shown) <= _ITEM_CHARS:
                names, text = chunks[-1]
                chunks[-1] = ([*names, item], f"{text}, {shown}")
            else:
                chunks.append(([item], shown))
        for names, text in chunks:
            held = [*held, *names] if word == "added" else [n for n in held if n not in names]
            steps.append((lead + text, held))
    if not steps:
        return [(f"{name}: the same names, written another way", after)]
    steps[-1] = (steps[-1][0], after)
    return steps


def _read(stored: str | None) -> Policy:
    """A stored snapshot; one that cannot be read counts as none, so the settings in force are
    recorded again."""
    try:
        found = json.loads(stored) if stored is not None else {}
    except (ValueError, RecursionError):
        return {}
    return found if isinstance(found, dict) else {}


class ChangeLog:
    """One server's record of the settings of changes."""

    def __init__(
        self,
        db: Database,
        journal: Journal,
        health: Health,
        *,
        clock: Callable[[], float] = time.monotonic,
        part: Callable[[str, Collection[str]], str] | None = None,
        actions: Collection[str] = (),
        file: Callable[[], object] | None = None,
    ) -> None:
        """``file`` says what the settings file holds now, so that a retry records nothing that
        is no longer in it.

        ``part`` gives a name or a value of a change as the journal may keep it, told the
        names of MCParr's own that stand in it; without it the journal's own check is all."""
        self._db = db
        self._journal = journal
        self._health = health
        self._lock = threading.RLock()
        self._recorded: Policy = {}
        # The settings that wait, who changed them, and whether the file still holds them.
        self._pending: tuple[WriteSettings, _Source, Callable[[], bool] | None] | None = None
        self._file = file
        self._clock = clock
        self._lost: _Lost | None = None
        self._said: _Said | None = None
        self._part = part
        self._actions = frozenset(actions)
        # The texts of the row being written, each part looked at: the journal takes them whole.
        self.vouched: frozenset[str] = frozenset()
        # Whether the journal took changes when last asked: not before it has been.
        self._open = False
        # Held while a look is out, so that one that hangs is not joined by more.
        self._looking = threading.Lock()
        self._unlooked: float | None = None
        # How often record() has answered: a look that began before the last time is out of date.
        self._answers = 0
        # Whether a look that took too long took the actions away, which the log has said.
        self._slow = False
        # When looks began to find the journal taking no change.
        self._shut_since: float | None = None

    def _answer(self, taken: bool) -> None:
        self._open = taken
        self._answers += 1
        if taken:
            self._shut_since = None

    @property
    def open(self) -> bool:
        """Whether the journal took changes when last asked, from memory."""
        return self._open

    def shut_for(self) -> float:
        """Seconds since looks began to find that the journal takes no change, or 0."""
        since = self._shut_since
        return 0.0 if self._open or since is None else self._clock() - since

    def unwatched(self) -> None:
        """No look is made for now, so what the last one found counts no longer."""
        self._shut_since = None

    async def look(self) -> None:
        """Ask the journal, in a worker thread, whether it takes changes. A look that fails, that
        takes longer than :data:`LOOK_SECONDS` or that finds an earlier one still out counts as
        locked. A look that record() has answered since it began is dropped.

        A thread that hangs on the disk is left behind. A stop waits for it, and ends the process
        all the same when its time is up (:class:`mcparr.stop.StopGuard`)."""
        answers, found, began = self._answers, False, self._clock()
        with anyio.move_on_after(LOOK_SECONDS) as limit:
            found = await anyio.to_thread.run_sync(self._ask, abandon_on_cancel=True)
        if answers != self._answers:
            return
        if limit.cancelled_caught and self._open and not self._slow:
            _log.warning(
                "the journal did not answer in %g seconds; no action is offered until it does",
                LOOK_SECONDS,
            )
            self._slow = True
        elif found and self._slow:
            _log.warning("the journal answers again")
            self._slow = False
        self._open = found
        if found:
            self._shut_since = None
        elif self._shut_since is None:
            self._shut_since = began

    def _ask(self) -> bool:
        if not self._looking.acquire(blocking=False):
            return False
        try:
            return self._journal.locked() is None
        except Exception:  # noqa: BLE001 - whatever it is, the answer is locked
            now = self._clock()
            if self._unlooked is None or now - self._unlooked >= LOG_SECONDS:
                _log.exception("the journal was not looked at")
                self._unlooked = now
            return False
        finally:
            self._looking.release()

    @property
    def pending(self) -> bool:
        """Whether a change is waiting to be recorded."""
        return self._pending is not None

    def holds(self, settings: WriteSettings) -> bool:
        """Whether ``settings`` are what the journal holds and it took changes when last asked.
        It reads memory only."""
        if not _same(settings.policy(), self._recorded):
            return False
        return not settings.wants_changes or self._open

    def record(
        self,
        settings: WriteSettings,
        *,
        source: str = "file",
        actor: str | None = None,
        address: str | None = None,
        current: Callable[[], bool] | None = None,
        write: Callable[[], None] | None = None,
    ) -> bool:
        """Record what differs between ``settings`` and the settings last recorded. True if the
        journal now holds them.

        ``current`` says whether the file ``settings`` were read from is unchanged; if not,
        nothing is recorded, and the later reading is. ``write`` is a save that goes with the
        record: it runs inside the transaction, so that no reload records the change as a hand
        edit first. It also runs where the journal cannot be written: the file then holds the
        change and no action is on until it is recorded. What ``write`` raises is raised."""
        if source not in ("web", "file"):
            raise ValueError("source is web or file")
        who = _Source(source, actor if source == "web" else None, address)
        written = write is None
        failed: list[Exception] = []

        def save() -> bool:
            nonlocal written
            if not written and write is not None:
                written = True
                try:
                    write()
                except Exception as error:  # noqa: BLE001 - raised again outside the journal
                    failed.append(error)
            return not failed

        with self._lock:
            if self._pending is not None and source == "file":
                held, waiting, _ = self._pending
                if _same(held.policy(), settings.policy()):
                    who = waiting
            new = settings.policy()
            if self._lost is not None and not _same(self._lost.policy, new):
                self._lost = None  # other settings: their own tries, from the first
            unverified = False
            try:
                before = _read(self._db.writes_snapshot(busy=RECORD_WAIT_SECONDS))
                if _same(before, new):
                    # A reading the file no longer holds switches nothing on either.
                    if current is not None and not current():
                        return False
                    save()
                    # Nothing to write, but a locked journal still keeps changes off.
                    wanted = not failed and settings.wants_changes
                    if wanted and (refused := self._journal.locked(wait=RECORD_WAIT_SECONDS)):
                        self._wait(settings, who, _why(refused), current)
                        return False
                elif self._lost is not None and self._clock() < self._lost.due:
                    # Every try writes a row: not before its time. A save is still made.
                    save()
                    if failed:
                        raise failed[0]
                    self._pending = (settings, who, self._still(current))
                    return False
                while not _same(before, new):
                    stale = False

                    def decide(conn: sqlite3.Connection) -> Entry | None:
                        nonlocal stale
                        if current is not None and not current():
                            stale = True
                            return None
                        if not save():
                            return None
                        return self._row(conn, settings, new, who)

                    try:
                        recorded = self._journal.record_change(decide, wait=RECORD_WAIT_SECONDS)
                    finally:
                        self.vouched = frozenset()
                    if stale:
                        return False
                    if failed:
                        break
                    if recorded:
                        # The journal has moved on from what it held, whatever comes of the rest.
                        self._recorded = {}
                    unverified = recorded
                    # Each row leaves fewer items to write: one that did not counts as not
                    # written, so that this ends.
                    after = _read(self._db.writes_snapshot(busy=RECORD_WAIT_SECONDS))
                    if not _same(after, new) and (
                        not recorded
                        or len(_differences(after, new)) >= len(_differences(before, new))
                    ):
                        save()
                        if failed:
                            break
                        self._lose(settings, who, current)
                        return False
                    unverified = False
                    before = after
            except _Altered:
                self._wait(settings, who, _WITHHELD, current)
                return False
            except (Refused, DatabaseError, sqlite3.Error) as error:
                save()
                if not failed:
                    if unverified:
                        self._lose(settings, who, current)
                    else:
                        self._wait(settings, who, _why(error), current)
                    return False
            if failed:
                raise failed[0]
            self._recorded = new
            # Where something is wanted, the journal has just taken a row or said it would.
            self._answer(settings.wants_changes)
            if self._pending is not None:
                # A record that failed said the journal cannot be written. Where this one had
                # nothing to write, as after a setting was put back, only a look takes that down.
                self._journal.look_again(wait=RECORD_WAIT_SECONDS)
            self._pending = None
            self._lost = None
            self._health.clear(HEALTH_UNRECORDED)
            if self._said is not None:
                _log.warning("the change settings are recorded again")
            self._said = None
        return True

    def record_end(self, settings: WriteSettings, current: Callable[[], bool]) -> bool:
        """Record that the main switch of ``settings`` turned off at its time limit, where the
        journal still holds it as on until then. False where there was nothing to record or it
        could not be: one that waits is tried again by :meth:`retry`.

        ``current`` says whether the file is as it was, as for :meth:`record`. A process whose
        settings are older than what another recorded since writes nothing."""
        if not settings.ended:
            return False
        with self._lock:
            new = settings.policy()
            until = new[_UNTIL]

            def stands() -> bool:
                # The end changes the switch and nothing else. Where the journal holds anything
                # else that differs, another process recorded it since: a row from here would
                # say that it was changed back, which nobody did.
                stored = _read(self._db.writes_snapshot(busy=RECORD_WAIT_SECONDS))
                differ = {k for k in stored.keys() | new.keys() if stored.get(k) != new.get(k)}
                return differ <= {_SWITCH} and current()

            if self._recorded.get(_UNTIL) != until or self._recorded.get(_SWITCH) is not True:
                return False
            try:
                return self.record(settings, current=stands)
            except (DatabaseError, sqlite3.Error) as error:
                # stands() could not read the journal, also while a failed record was being set
                # to wait. Nothing counts as recorded, so the next look tries again.
                _log.debug("the end of the time limit is not recorded yet: %s", error)
                return False

    def _row(
        self, conn: sqlite3.Connection, settings: WriteSettings, new: Policy, who: _Source
    ) -> Entry | None:
        """The next row, each of its parts looked at. Raises _Altered, which takes the whole
        transaction back, where the journal would not keep it as it is."""
        own = {*settings.targets, *settings.instances}
        if who.actor is not None:
            own.add(who.actor)

        def part(text: str) -> str:
            text = text.encode("utf-8", "replace").decode("utf-8")
            return text if self._part is None else self._part(text, own)

        entry = _next_row(conn, new, who, part, self._actions)
        if entry is None:
            return None
        self.vouched = frozenset(t for t in (entry.plan, entry.client, entry.detail) if t)
        # The address is not the change's: where it is withheld, the row is written without it.
        kept = self._journal._stored(dataclasses.replace(entry, address=None))
        client = None if entry.client is None else entry.client[:_CLIENT_CHARS]
        if (kept["plan"], kept["client"], kept["detail"]) != (entry.plan, client, entry.detail):
            raise _Altered
        return entry

    def retry(self) -> bool:
        """Try again to record a change that is waiting. True if none waits any more."""
        # Held from reading what waits to recording it, so that a newer record made meanwhile
        # is not followed by the older one.
        with self._lock:
            if self._pending is None:
                return True
            settings, who, current = self._pending
            return self.record(
                settings, source=who.source, actor=who.actor, address=who.address, current=current
            )

    def _still(self, current: Callable[[], bool] | None) -> Callable[[], bool] | None:
        """For a record that waits: whether the file still holds what it holds now. A file that
        has moved on already, as ``current`` says, never does again."""
        file = self._file
        if file is None:
            return current
        seen = file()
        if current is not None and not current():
            return lambda: False
        return lambda: file() == seen

    def _lose(
        self, settings: WriteSettings, who: _Source, current: Callable[[], bool] | None
    ) -> None:
        """A row was written and what it records is not there: off, and tried ever later."""
        tries = 0 if self._lost is None else self._lost.tries
        delay = LOST_DELAYS[min(tries, len(LOST_DELAYS) - 1)]
        self._lost = _Lost(settings.policy(), tries + 1, self._clock() + delay)
        self._wait(settings, who, _NOT_FOUND, current)

    def _wait(
        self,
        settings: WriteSettings,
        who: _Source,
        why: _Why,
        current: Callable[[], bool] | None,
    ) -> None:
        self._pending = (settings, who, self._still(current))
        # What the journal holds may have moved on before the failure: nothing counts as
        # recorded until a record says so.
        self._recorded = {}
        self._answer(False)
        wanted = settings.wants_changes
        if wanted:
            self._health.set(
                HEALTH_UNRECORDED,
                Severity.ERROR,
                "Changes are off. MCParr reads your apps as before, but it cannot record the "
                f"change settings in its journal: {why.owner}. No change is made until it can. "
                "To check the journal, open the Journal page or run `mcparr journal verify`; "
                "MCParr's log says more.",
            )
        else:
            self._health.clear(HEALTH_UNRECORDED)
            self._health.clear(HEALTH_JOURNAL)
        said, now = self._said, self._clock()
        new = said is None or (said.wanted, said.why) != (wanted, why.log)
        if wanted:
            if new or (said is not None and now - said.at >= LOG_SECONDS):
                _log.error("the change settings were not recorded (%s)", why.log)
                self._said = _Said(wanted, why.log, now)
        elif new:
            _log.warning(
                "the change settings wait to be recorded (%s); nothing is switched on", why.log
            )
            self._said = _Said(wanted, why.log, now)


def _next_row(
    conn: sqlite3.Connection,
    new: Policy,
    who: _Source,
    part: Callable[[str], str],
    actions: Collection[str],
) -> Entry | None:
    """The row for the next part of what differs from the snapshot, which is moved on by as
    much; None where nothing differs."""
    stored = conn.execute("SELECT policy FROM writes_snapshot WHERE id = 1").fetchone()
    old = _read(None if stored is None else str(stored[0]))
    taken: list[str] = []
    size = 0
    found = _differences(old, new, part, actions)
    # The end of a time limit is nobody's save: a row of its own, said to be what it is.
    if old.get(_SWITCH) is True and new.get(_SWITCH) == ENDED_VALUE:
        found = [one for one in found if one[0] == _SWITCH]
        who = _Source("time limit")
    for key, text, stands in found:
        if taken and size + len(text) > _ROW_CHARS:
            break
        taken.append(text)
        size += len(text) + 2
        if stands is None:
            old.pop(key, None)
        else:
            old[key] = stands
    if not taken:
        return None
    conn.execute(
        "INSERT INTO writes_snapshot (id, policy, revision) VALUES (1, ?, 1)"
        " ON CONFLICT (id) DO UPDATE SET policy = excluded.policy,"
        " revision = writes_snapshot.revision + 1",
        (json.dumps(old, sort_keys=True),),
    )
    return Entry(
        client=None if who.actor is None else part(who.actor),
        address=who.address,
        plan="; ".join(taken),
        detail=f"source: {who.source}",
        declared=(),
    )

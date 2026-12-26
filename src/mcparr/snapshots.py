"""Small snapshots of the apps, so ``stack_timeline`` can say what changed (#537).

A look at an app is taken by a call of ``stack_health`` or ``stack_timeline``, at most once in six
hours for each instance. It holds a time, whether the app answered, its version (as it is if it has
the form of a version, else a keyed code), how many warnings and errors it reported, and one keyed
code for each warning; for the arrs' root folders a keyed code of each path with its free bytes,
and for Docker two keyed codes for each container, of its name and its id (#623). Never a title, a
name, a path, an id or a message of an app.

A code is an HMAC-SHA256 under a key derived from the installation's secret with a label of its own,
as :mod:`mcparr.person_code` makes a person's code. Nobody who reads the database file can test a
guessed warning against it without the secret, and a code cannot be turned back into a text. The
key lives in the call being run (:func:`deriving`), so a failure to get it is a look not taken.

A look that fails, or a database that is locked or broken, never costs the answer of the call that
took it (:meth:`Snapshots.take` logs it and goes on). Looks are kept 30 days, and deleted when an
instance is removed or renamed, when its address changes (it is another server then) and when the
setting ``server.keep_snapshots`` is turned off.
"""

from __future__ import annotations

import contextlib
import contextvars
import logging
import re
import time
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Final, Literal

import anyio

from mcparr import download_code
from mcparr.db import SNAPSHOT_GAP_SECONDS, Database, DatabaseError, SnapshotRow
from mcparr.kinds.base import MAX_ROSTER, Listed, Place

_log = logging.getLogger("mcparr.snapshots")

# A label no other code has: it starts with a NUL byte.
_LABEL: Final = b"\x00mcparr snapshot code v1"
# Containers have codes of their own: no warning's or path's code can be one of them.
_CONTAINER_LABEL: Final = b"\x00mcparr snapshot container code v1"
_KEY: contextvars.ContextVar[bytes | None] = contextvars.ContextVar("snapshot_key", default=None)
_CONTAINER_KEY: contextvars.ContextVar[bytes | None] = contextvars.ContextVar(
    "snapshot_container_key", default=None
)
MAX_CODES: Final = 50
# Digits and dots with at most a short suffix: 4.0.8.1234, 2.3.1-beta1, 1.40.0+build5.
_PLAIN: Final = re.compile(r"[0-9]{1,9}(?:\.[0-9]{1,9}){0,4}(?:[-+][0-9A-Za-z.]{1,12})?")
# Free space is worth a line when it fell by at least this much AND by this share of what the place
# had at the earlier look. A media stack moves tens of gigabytes a day in ordinary downloads, so a
# smaller fall is noise on a big disk; and 50 GB is 5% of a 1 TB disk's room, so a share alone would
# call a small disk's every download a trend. Both must hold.
SPACE_MIN_BYTES: Final = 50_000_000_000
SPACE_MIN_SHARE: Final = 0.10
MAX_PLACES: Final = 20
# All the time one call gives the database for its looks, read and write together.
DB_SECONDS: Final = 1.0
# Two apps on one disk give one line: the figures at both looks agree within this share.
SAME_DISK: Final = 0.005
# A look older than this many windows before ``since`` is not compared with.
OLD_WINDOWS: Final = 2


@contextlib.contextmanager
def deriving(secret: bytes) -> Iterator[None]:
    """Within this block :func:`code` derives codes from ``secret``."""
    token = _KEY.set(download_code.derive_key(secret, _LABEL))
    containers = _CONTAINER_KEY.set(download_code.derive_key(secret, _CONTAINER_LABEL))
    try:
        yield
    finally:
        _CONTAINER_KEY.reset(containers)
        _KEY.reset(token)


def code(text: str) -> str:
    """The keyed code of ``text``; an error outside a call that has the installation's key."""
    key = _KEY.get()
    if key is None:
        raise RuntimeError("a snapshot code is derived inside a tool call")
    return "sc-" + download_code.letters(key, _bytes(text))


def _bytes(text: str) -> bytes:
    # A lone surrogate, which an app's JSON can hold, must not take the answer down.
    return text.encode("utf-8", "surrogatepass")


def has_key() -> bool:
    return _KEY.get() is not None


def version_of(version: str | None) -> str | None:
    """The version as it is if it has the form of one, else its keyed code (``h`` and the code):
    an app's other text is not kept. None stays None."""
    if version is None:
        return None
    text = version.strip()
    # A plain "v" before the digits is no part of the version: v2.19.2 and 2.19.2 are one.
    if text[:1] in ("v", "V") and text[1:2].isdigit():
        text = text[1:]
    if _PLAIN.fullmatch(text) is not None:
        return text
    return "h:" + code(text)


def _numbers(version: str) -> tuple[int, ...] | None:
    match = re.match(r"[0-9]+(?:\.[0-9]+)*", version)
    if version.startswith("h:") or match is None:
        return None
    return tuple(int(part) for part in match.group().split("."))


@dataclass(frozen=True)
class Look:
    """What a probe gave, as ``stack_health`` hands it to :func:`row`."""

    kind: str
    instance: str
    address: str | None
    answered: bool
    version: str | None
    warnings: int | None
    errors: int | None
    texts: Sequence[str]
    places: Sequence[Place] = ()
    # Not given: the app did not answer in the time this call had. Kept as a mark, not as a look.
    cut: bool = False
    # The whole list of its containers, or None where it was not read whole (#623).
    containers: Sequence[Listed] | None = None


def container_codes(instance: str, listed: Sequence[Listed] | None) -> tuple[str, ...] | None:
    """A ``name.id`` pair of keyed codes for each container; None for no list, or one longer than
    is kept."""
    if listed is None or len(listed) > MAX_ROSTER:
        return None
    pairs = {f"{name_code(instance, c.name)}.{ident_code(instance, c.ident)}" for c in listed}
    return tuple(sorted(pairs))


def _container_code(what: str, instance: str, text: str) -> str:
    key = _CONTAINER_KEY.get()
    if key is None:
        raise RuntimeError("a snapshot code is derived inside a tool call")
    return download_code.letters(key, _bytes("\0".join((what, instance, text))))


def name_code(instance: str, name: str) -> str:
    """The code that stands for a container's name in :func:`container_codes`: the same name on
    another Docker has another code."""
    return _container_code("name", instance, name)


def ident_code(instance: str, ident: str) -> str:
    """As :func:`name_code`, for its id."""
    return _container_code("id", instance, ident)


def row(look: Look, now: float) -> SnapshotRow:
    """The row that keeps ``look``: counts, and keyed codes only, for any text."""
    codes = tuple(sorted({code(text) for text in look.texts}))[:MAX_CODES]
    return SnapshotRow(
        kind=look.kind,
        instance=look.instance,
        taken=now,
        answered=look.answered,
        version=version_of(look.version),
        warnings=look.warnings,
        errors=look.errors,
        codes=codes,
        address=code(look.address or ""),
        space=tuple(f"{code(place.path)}:{place.free}" for place in look.places[:MAX_PLACES]),
        cut=look.cut,
        containers=container_codes(look.instance, look.containers),
    )


class Snapshots:
    """The looks, in MCParr's database. One call of a tool makes one of these, and every read or
    write it makes shares ``DB_SECONDS`` in all: a database that another process holds locked
    costs the call that long and no more, and the answer goes without the looks."""

    def __init__(self, db: Database, clock: Callable[[], float] | None = None) -> None:
        self._db = db
        # Read at each call, so a test that sets the world's clock for a module sets it here too.
        self._clock = clock if clock is not None else lambda: time.time()
        # What every deletion of the looks raises, as read when this store first asked the
        # database; a deletion after that stops this store's write (in the database's transaction).
        self._epoch: int | None = None
        self._left = DB_SECONDS

    def _read_epoch(self) -> int | None:
        if self._epoch is None:
            self._epoch = self._db.snapshot_epoch()
        return self._epoch

    async def _within[T](self, work: Callable[[], T], otherwise: T, what: str) -> T:
        """``work`` in a worker thread, in what is left of this store's second: ``otherwise`` if
        it is out, or the database fails (said in the log, never raised)."""
        if self._left <= 0:
            return otherwise
        began = anyio.current_time()
        try:
            with anyio.move_on_after(self._left) as scope:
                found = await anyio.to_thread.run_sync(work, abandon_on_cancel=True)
        except (DatabaseError, RuntimeError, ValueError, OSError):
            self._left -= anyio.current_time() - began
            _log.warning("snapshots were not %s", what, exc_info=True)
            return otherwise
        self._left -= anyio.current_time() - began
        if scope.cancelled_caught:
            self._left = 0.0
            _log.warning("snapshots were not %s: the database took too long", what)
            return otherwise
        return found

    async def take(self, looks: Sequence[Look], *, now: float | None = None) -> int:
        """Keep a look of each instance not looked at within six hours; never raises. Returns how
        many were kept."""
        if not looks:
            return 0
        moment = self._clock() if now is None else now

        def write() -> int:
            rows = [row(look, moment) for look in looks]
            return self._db.snapshot_take(rows, now=moment, epoch=self._read_epoch())

        return await self._within(write, 0, "taken")

    async def due(self, instances: Collection[tuple[str, str]]) -> set[tuple[str, str]]:
        """The instances to look at: none within the last six hours (or an hour, where the last
        was not given); none if the database cannot be read in time (then nothing is asked of an
        app for a look that could not be kept)."""

        def ask() -> set[tuple[str, str]]:
            self._read_epoch()
            return self._db.snapshot_due(instances, self._clock())

        return await self._within(ask, set(), "read")

    async def unanswered(
        self, instances: Collection[tuple[str, str]]
    ) -> set[tuple[str, str]] | None:
        """The instances marked as not having given a look that was due; None if the database
        cannot be read in time."""
        return await self._within(lambda: self._db.snapshot_unanswered(instances), None, "read")

    async def looks(
        self, instances: Collection[tuple[str, str]], at: float
    ) -> dict[tuple[str, str], tuple[SnapshotRow | None, SnapshotRow | None]] | None:
        """The nearest look at or before ``at`` and the latest look, for each instance; None if
        the database cannot be read in time."""
        return await self._within(lambda: self._db.snapshot_looks(instances, at), None, "read")


type Skipped = Literal["no_earlier_look", "earlier_too_old", "no_later_look", "address_changed"]
type Add = Callable[..., None]
type What = Literal[
    "version_changed",
    "version_went_back",
    "warnings_new",
    "warnings_cleared",
    "stopped_answering",
    "answering_again",
]


@dataclass(frozen=True)
class Change:
    kind: str
    instance: str
    what: What
    before: str | None
    after: str | None
    count: int | None
    earlier: float
    later: float


@dataclass(frozen=True)
class SpaceChange:
    """Free space that fell at a place: ``apps`` are the (kind, instance) that report it, more than
    one where their figures say they share a disk."""

    apps: tuple[tuple[str, str], ...]
    before: int
    after: int
    earlier: float
    later: float
    places: int = 1


@dataclass(frozen=True)
class Comparison:
    changes: list[Change]
    space: list[SpaceChange]
    # Instances whose free space was compared (both looks had a place in common).
    space_compared: list[tuple[str, str]]
    # Instances compared (whatever they showed), and those that were not, by why.
    compared: list[tuple[str, str]]
    skipped: dict[Skipped, list[tuple[str, str]]]
    earlier: dict[tuple[str, str], float]
    later: dict[tuple[str, str], float]
    # What was read at both looks, by field: an app that was down at one, or whose list or version
    # was not read at one, was not compared in that field.
    versions_compared: int = 0
    warnings_compared: int = 0
    # Down at both looks: nothing but that can be said of them.
    down_at_both: list[tuple[str, str]] = field(default_factory=list)


def _not_comparable(
    earlier: SnapshotRow | None, latest: SnapshotRow | None, since: float, window: float
) -> Skipped | None:
    """Why these two looks can't be compared, or None where they can."""
    if earlier is None:
        return "no_earlier_look"
    if since - earlier.taken > OLD_WINDOWS * window:
        return "earlier_too_old"
    if latest is None or latest.taken <= earlier.taken:
        return "no_later_look"
    if latest.address != earlier.address:
        return "address_changed"
    return None


def compare(
    looks: dict[tuple[str, str], tuple[SnapshotRow | None, SnapshotRow | None]],
    *,
    since: float,
    now: float,
    no_space: Collection[tuple[str, str]] = (),
) -> Comparison:
    """What differs between the nearest look at or before ``since`` and the latest look of each
    instance. An instance with no earlier look, one more than twice the window older than
    ``since``, no later look than the earlier one, or another address then, is not compared and
    says so. The free space of the instances in ``no_space`` is not compared: what is switched off
    for them is said nowhere."""
    changes: list[Change] = []
    drops: list[SpaceChange] = []
    space_compared: list[tuple[str, str]] = []
    compared: list[tuple[str, str]] = []
    skipped: dict[Skipped, list[tuple[str, str]]] = {}
    earlier_at: dict[tuple[str, str], float] = {}
    later_at: dict[tuple[str, str], float] = {}
    versions = 0
    lists = 0
    down: list[tuple[str, str]] = []
    window = max(now - since, 1.0)
    for key in sorted(looks):
        earlier, latest = looks[key]
        why = _not_comparable(earlier, latest, since, window)
        if why is not None or earlier is None or latest is None:
            skipped.setdefault(why or "no_earlier_look", []).append(key)
            continue
        compared.append(key)
        if earlier.answered and latest.answered:
            versions += earlier.version is not None and latest.version is not None
            lists += earlier.warnings is not None and latest.warnings is not None
        elif not earlier.answered and not latest.answered:
            down.append(key)
        earlier_at[key] = earlier.taken
        later_at[key] = latest.taken
        changes.extend(_differences(key, earlier, latest))
        found, seen = ([], False) if key in no_space else _space(key, earlier, latest)
        drops.extend(found)
        if seen:
            space_compared.append(key)
    return Comparison(
        changes,
        _one_line_a_disk(drops),
        space_compared,
        compared,
        skipped,
        earlier_at,
        later_at,
        versions_compared=versions,
        warnings_compared=lists,
        down_at_both=down,
    )


type Unlisted = Literal["no_list", "none_in_common"]


@dataclass(frozen=True)
class Removals:
    """The containers of the earlier look that the later one no longer has: ``gone`` is their name
    and id codes. ``why`` says instead why nothing can be said."""

    instance: tuple[str, str]
    why: Skipped | Unlisted | None
    gone: tuple[tuple[str, str], ...] = ()
    earlier: float = 0.0
    later: float = 0.0


def removals(
    key: tuple[str, str],
    earlier: SnapshotRow | None,
    latest: SnapshotRow | None,
    *,
    since: float,
    now: float,
) -> Removals:
    """What was removed between two looks. A container is removed only if neither its name nor its
    id is in the later list: one made anew keeps its name, a renamed one its id. Both lists must
    be whole, and at least one container must be in both, else it may be another Docker."""
    skipped = _not_comparable(earlier, latest, since, max(now - since, 1.0))
    if skipped is not None or earlier is None or latest is None:
        return Removals(key, skipped or "no_earlier_look")
    if earlier.containers is None or latest.containers is None:
        return Removals(key, "no_list")
    before = [pair.partition(".")[::2] for pair in earlier.containers]
    after = [pair.partition(".")[::2] for pair in latest.containers]
    names = {name for name, _ in after}
    ids = {ident for _, ident in after}
    if before and not ids & {ident for _, ident in before}:
        return Removals(key, "none_in_common")
    gone = {(name, ident) for name, ident in before if name not in names and ident not in ids}
    return Removals(key, None, tuple(sorted(gone)), earlier.taken, latest.taken)


def _places(row: SnapshotRow) -> dict[str, int]:
    found: dict[str, int] = {}
    for item in row.space:
        place, _, free = item.rpartition(":")
        if place and free.isdigit():
            found[place] = int(free)
    return found


def _space(
    key: tuple[str, str], earlier: SnapshotRow, latest: SnapshotRow
) -> tuple[list[SpaceChange], bool]:
    """The places where free space fell by enough, and whether any place was in both looks."""
    if not (earlier.answered and latest.answered):
        return [], False
    before, after = _places(earlier), _places(latest)
    common = before.keys() & after.keys()
    found = [
        SpaceChange((key,), before[p], after[p], earlier.taken, latest.taken)
        for p in sorted(common)
        if before[p] - after[p] >= SPACE_MIN_BYTES
        and before[p] - after[p] >= SPACE_MIN_SHARE * before[p]
    ]
    return found, bool(common)


def _one_line_a_disk(drops: list[SpaceChange]) -> list[SpaceChange]:
    """Places whose figures agree at both looks are one disk: one line, naming each app."""
    lines: list[SpaceChange] = []
    for drop in sorted(drops, key=lambda d: (-(d.before - d.after), d.apps)):
        for index, line in enumerate(lines):
            room = SAME_DISK * max(line.before, drop.before)
            if abs(line.before - drop.before) <= room and abs(line.after - drop.after) <= room:
                apps = tuple(sorted({*line.apps, *drop.apps}))
                lines[index] = replace(
                    line,
                    apps=apps,
                    earlier=min(line.earlier, drop.earlier),
                    places=line.places + drop.places,
                )
                break
        else:
            lines.append(drop)
    return lines


@dataclass(frozen=True)
class SpaceFree:
    """The room left at one place at a look: ``apps`` are the (kind, instance) that report it,
    ``places`` how many root folders gave the figure, and ``taken`` is the time of the look that
    ``free`` is from."""

    apps: tuple[tuple[str, str], ...]
    free: int
    taken: float
    places: int = 1


def free_space(latest: Mapping[tuple[str, str], SnapshotRow]) -> list[SpaceFree]:
    """The free space at each place of the latest look of each instance, the least free first.
    Places whose figures agree (:data:`SAME_DISK`), of one app or of several, are probably one
    disk: one line, with the newest look's figure and time."""
    found = [
        (row.taken, free, key) for key, row in latest.items() for free in _places(row).values()
    ]
    lines: list[SpaceFree] = []
    for taken, free, key in sorted(found, key=lambda f: (-f[0], f[1], f[2])):
        for index, line in enumerate(lines):
            if abs(line.free - free) <= SAME_DISK * max(line.free, free):
                lines[index] = replace(
                    line, apps=tuple(sorted({*line.apps, key})), places=line.places + 1
                )
                break
        else:
            lines.append(SpaceFree((key,), free, taken))
    return sorted(lines, key=lambda line: (line.free, line.apps))


def _differences(key: tuple[str, str], earlier: SnapshotRow, latest: SnapshotRow) -> list[Change]:
    found: list[Change] = []

    def add(
        what: What,
        before: str | None = None,
        after: str | None = None,
        count: int | None = None,
    ) -> None:
        found.append(
            Change(key[0], key[1], what, before, after, count, earlier.taken, latest.taken)
        )

    if earlier.answered and not latest.answered:
        add("stopped_answering")
    elif latest.answered and not earlier.answered:
        add("answering_again")
    if earlier.answered and latest.answered:
        _versions(earlier, latest, add)
        _warnings(earlier, latest, add)
    return found


def _versions(earlier: SnapshotRow, latest: SnapshotRow, add: Add) -> None:
    if earlier.version is None or latest.version is None or earlier.version == latest.version:
        return
    # One kept as a code and one as it is were written by different rules, not by a change.
    if earlier.version.startswith("h:") != latest.version.startswith("h:"):
        return
    before, after = _numbers(earlier.version), _numbers(latest.version)
    plain = not earlier.version.startswith("h:") and not latest.version.startswith("h:")
    shown_before = earlier.version if plain else None
    shown_after = latest.version if plain else None
    if before is not None and after is not None and after < before:
        add("version_went_back", shown_before, shown_after)
    else:
        add("version_changed", shown_before, shown_after)


def _warnings(earlier: SnapshotRow, latest: SnapshotRow, add: Add) -> None:
    # A list that was not read in either look says nothing (None is not zero).
    if earlier.warnings is None or latest.warnings is None:
        return
    new = set(latest.codes) - set(earlier.codes)
    gone = set(earlier.codes) - set(latest.codes)
    if new:
        add("warnings_new", None, None, len(new))
    if gone:
        add("warnings_cleared", None, None, len(gone))


__all__ = [
    "SNAPSHOT_GAP_SECONDS",
    "Change",
    "Comparison",
    "Look",
    "Snapshots",
    "SpaceChange",
    "code",
    "compare",
    "deriving",
    "row",
    "version_of",
]

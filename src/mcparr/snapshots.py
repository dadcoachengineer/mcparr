"""Small snapshots of the apps, so ``stack_timeline`` can say what changed (#537).

A look at an app is taken only by a call of ``stack_health``, which makes the requests it needs
anyway, and at most once in six hours for each instance. It holds a time, whether the app answered,
its version (as it is if it has the form of a version, else a keyed code), how many warnings and
errors it reported, and one keyed code for each warning. Never a title, a name, a path or a
message of an app, and no free space or other number of the app's: no request that a call does
not make anyway gives one.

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
from collections.abc import Callable, Collection, Iterator, Sequence
from dataclasses import dataclass
from typing import Final, Literal

import anyio

from mcparr import download_code
from mcparr.db import SNAPSHOT_GAP_SECONDS, Database, DatabaseError, SnapshotRow

_log = logging.getLogger("mcparr.snapshots")

# A label no other code has: it starts with a NUL byte.
_LABEL: Final = b"\x00mcparr snapshot code v1"
_KEY: contextvars.ContextVar[bytes | None] = contextvars.ContextVar("snapshot_key", default=None)
MAX_CODES: Final = 50
# Digits and dots with at most a short suffix: 4.0.8.1234, 2.3.1-beta1, 1.40.0+build5.
_PLAIN: Final = re.compile(r"[0-9]{1,9}(?:\.[0-9]{1,9}){0,4}(?:[-+][0-9A-Za-z.]{1,12})?")
# A look older than this many windows before ``since`` is not compared with.
OLD_WINDOWS: Final = 2


@contextlib.contextmanager
def deriving(secret: bytes) -> Iterator[None]:
    """Within this block :func:`code` derives codes from ``secret``."""
    token = _KEY.set(download_code.derive_key(secret, _LABEL))
    try:
        yield
    finally:
        _KEY.reset(token)


def code(text: str) -> str:
    """The keyed code of ``text``; an error outside a call that has the installation's key."""
    key = _KEY.get()
    if key is None:
        raise RuntimeError("a snapshot code is derived inside a tool call")
    return "sc-" + download_code.letters(key, text.encode("utf-8"))


def has_key() -> bool:
    return _KEY.get() is not None


def version_of(version: str | None) -> str | None:
    """The version as it is if it has the form of one, else its keyed code (``h`` and the code):
    an app's other text is not kept. None stays None."""
    if version is None:
        return None
    text = version.strip()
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
    )


class Snapshots:
    """The looks, in MCParr's database."""

    def __init__(self, db: Database, clock: Callable[[], float] = time.time) -> None:
        self._db = db
        self._clock = clock

    async def take(self, looks: Sequence[Look], *, now: float | None = None) -> int:
        """Keep a look of each instance not looked at within six hours; never raises. Returns how
        many were kept."""
        if not looks:
            return 0
        moment = self._clock() if now is None else now
        try:
            rows = [row(look, moment) for look in looks]
            return await anyio.to_thread.run_sync(lambda: self._db.snapshot_take(rows, now=moment))
        except (DatabaseError, RuntimeError, ValueError, OSError):
            _log.warning("snapshots were not taken", exc_info=True)
            return 0

    async def looks(
        self, instances: Collection[tuple[str, str]], at: float
    ) -> dict[tuple[str, str], tuple[SnapshotRow | None, SnapshotRow | None]] | None:
        """The nearest look at or before ``at`` and the latest look, for each instance; None if
        the database cannot be read."""
        try:
            return await anyio.to_thread.run_sync(lambda: self._db.snapshot_looks(instances, at))
        except DatabaseError:
            _log.warning("snapshots were not read", exc_info=True)
            return None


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
class Comparison:
    changes: list[Change]
    # Instances compared (whatever they showed), and those that were not, by why.
    compared: list[tuple[str, str]]
    skipped: dict[Skipped, list[tuple[str, str]]]
    earlier: dict[tuple[str, str], float]
    later: dict[tuple[str, str], float]


def compare(
    looks: dict[tuple[str, str], tuple[SnapshotRow | None, SnapshotRow | None]],
    *,
    since: float,
    now: float,
) -> Comparison:
    """What differs between the nearest look at or before ``since`` and the latest look of each
    instance. An instance with no earlier look, one more than twice the window older than
    ``since``, no later look than the earlier one, or another address then, is not compared and
    says so."""
    changes: list[Change] = []
    compared: list[tuple[str, str]] = []
    skipped: dict[Skipped, list[tuple[str, str]]] = {}
    earlier_at: dict[tuple[str, str], float] = {}
    later_at: dict[tuple[str, str], float] = {}
    window = max(now - since, 1.0)
    for key in sorted(looks):
        earlier, latest = looks[key]
        why: Skipped | None = None
        if earlier is None:
            why = "no_earlier_look"
        elif since - earlier.taken > OLD_WINDOWS * window:
            why = "earlier_too_old"
        elif latest is None or latest.taken <= earlier.taken:
            why = "no_later_look"
        elif latest.address != earlier.address:
            why = "address_changed"
        if why is not None or earlier is None or latest is None:
            skipped.setdefault(why or "no_earlier_look", []).append(key)
            continue
        compared.append(key)
        earlier_at[key] = earlier.taken
        later_at[key] = latest.taken
        changes.extend(_differences(key, earlier, latest))
    return Comparison(changes, compared, skipped, earlier_at, later_at)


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
    "code",
    "compare",
    "deriving",
    "row",
    "version_of",
]

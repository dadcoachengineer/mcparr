"""The log of changes to what each service shows (#333, step 4).

A row says which service, which kind of value, the old and the new state (``show`` or ``mask``),
what made the change (``web`` with the administrator's name, or ``file``) and when. It never holds
a value or any text from ``config.yaml``: service and kind names are MCParr's own, and a note is
one of the fixed codes below.

What the log compares is the *effective* policy, the one the masker uses, with the policy last
logged (``masking_snapshot``). So an entry that has no effect (a service not yet on the masker, a
kind it lacks) is not a change. It is logged when a later release moves the service and the entry
starts to have an effect (note ``moved``).

A hand edit has no author MCParr can know. The row says ``file``, with no name, and the time MCParr
noticed it. A change found when a process starts, made while MCParr was off, has the note
``startup``.

Notes are comma-separated codes from :data:`NOTE_MEANINGS`, which is what a page shows for each. A
change a person made on the web page has none of ``first``, ``moved`` or ``startup``: those say
how MCParr found a change in the file.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from typing import Final

from mcparr.db import Database, MaskingChange, MaskingUpdate
from mcparr.masking_policy import KindMasking, MaskPolicy, Problem, Report, ValueKind, defaults

_log = logging.getLogger("mcparr.masking")

SHOW: Final = "show"
MASK: Final = "mask"
SOURCES: Final = frozenset({"web", "file"})
NOTE_MEANINGS: Final = {
    "first": "Nothing was logged before: the first start after an upgrade, with this entry "
    "already in the file.",
    "moved": "The service has just moved to the shared masker, and this entry was already in "
    "the file.",
    "startup": "Found when MCParr started, so made while it was off or not yet logged.",
    "V1": "The masking section could not be read at all: every service shows nothing.",
    "V5": "The entry for this kind was neither show nor mask: the kind is masked.",
    "V9": "MCParr failed on the masking section and fell to the strict side.",
}


def state_of(policy: MaskPolicy) -> dict[str, list[str]]:
    """The policy as logged: each service on the masker and the kinds it shows, sorted."""
    return {service: sorted(kinds) for service, kinds in sorted(policy.shown.items())}


def _kinds(names: list[str]) -> frozenset[ValueKind]:
    """The kinds a logged policy names, leaving out one this release does not know."""
    known = {kind.value: kind for kind in ValueKind}
    return frozenset(known[name] for name in names if name in known)


def strictest(policy: MaskPolicy) -> MaskPolicy:
    """``policy`` with every service showing nothing, not even a descriptive kind."""
    return MaskPolicy({service: frozenset() for service in policy.shown})


def widens(old: MaskPolicy, new: MaskPolicy) -> bool:
    """Whether ``new`` shows a kind of value that ``old`` did not."""
    return any(kinds - old.shown_for(service) for service, kinds in new.shown.items())


def _notes(
    service: str,
    kind: ValueKind,
    reports: tuple[Report, ...],
    *,
    source: str,
    first: bool,
    moved: bool,
    startup: bool,
) -> str | None:
    codes: list[str] = []
    for report in reports:
        if report.problem is Problem.STRUCTURE:
            codes.append("V1")
        elif report.problem is Problem.UNREADABLE:
            codes.append("V9")
        elif (
            report.problem is Problem.BAD_VALUE
            and service in report.services
            and (not report.values or kind in report.values)
        ):
            codes.append("V5")
    if source == "file":
        if first:
            codes.append("first")
        elif moved:
            codes.append("moved")
        if startup:
            codes.append("startup")
    return ",".join(dict.fromkeys(codes)) or None


class MaskingLog:
    """Writes the log. ``kinds`` says what each service offers: with no entry a service shows
    its defaults, the state it is taken to have been in before it was first logged. A logged
    kind the service no longer offers is not part of what it showed."""

    def __init__(
        self,
        db: Database,
        kinds: Mapping[str, KindMasking],
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._db = db
        self._baseline = defaults(kinds)
        self._offered = {name: k.values for name, k in kinds.items()}
        self._clock = clock
        self._warned_full = False

    def record(
        self,
        policy: MaskPolicy,
        *,
        source: str = "file",
        actor: str | None = None,
        reports: tuple[Report, ...] = (),
        startup: bool = False,
        current: Callable[[], bool] | None = None,
        apply: Callable[[], None] | None = None,
    ) -> bool:
        """Log what differs between ``policy`` and the policy last logged, one row for each
        service and kind, and make ``policy`` the one last logged. Returns False, logging nothing,
        if ``current`` says the file ``policy`` came from has changed again since it was read (the
        caller then reads it again); a later reading is the one that is logged, so a slow process
        cannot write an older state over a newer one.

        ``apply`` runs while the write lock is held, once the log has accepted ``policy`` and
        before the rows are stored. A web save writes ``config.yaml`` there, so a process that
        reloads meanwhile finds either the old file and the old log, or the new of both, and
        never logs the save as a hand edit. If it raises, nothing is logged and it propagates.
        """
        if source not in SOURCES:
            raise ValueError("source is web or file")
        new = state_of(policy)
        stale = False
        asked: list[MaskingChange] = []

        def decide(logged: dict[str, list[str]] | None) -> MaskingUpdate | None:
            nonlocal stale
            if current is not None and not current():
                stale = True
                return None
            if apply is not None:
                apply()
            if logged == new:
                return None
            now = self._clock()
            changes: list[MaskingChange] = []
            for service, shown_now in sorted(policy.shown.items()):
                known = logged is not None and service in logged
                before = (
                    _kinds(logged[service]) & self._offered.get(service, frozenset())
                    if logged is not None and known
                    else self._baseline.get(service, frozenset())
                )
                for kind in sorted(shown_now ^ before):
                    changes.append(
                        MaskingChange(
                            time=now,
                            service=service,
                            kind=kind.value,
                            from_state=SHOW if kind in before else MASK,
                            to_state=SHOW if kind in shown_now else MASK,
                            source=source,
                            actor=actor if source == "web" else None,
                            note=_notes(
                                service,
                                kind,
                                reports,
                                source=source,
                                first=logged is None,
                                moved=not known,
                                startup=startup,
                            ),
                        )
                    )
            asked.extend(changes)
            return MaskingUpdate(new, changes)

        stored = self._db.update_masking(decide)
        if stale:
            return False
        if stored is None:
            return True
        self._say(asked)
        if len(stored) < len(asked) and not self._warned_full:
            self._warned_full = True
            _log.warning(
                "the masking change log is full: later changes are in the application log only"
            )
        return True

    def _say(self, stored: list[MaskingChange]) -> None:
        for change in stored:
            suffix = f" ({change.note})" if change.note else ""
            _log.info(
                "masking: %s %s %s->%s by %s%s",
                change.service,
                change.kind,
                change.from_state,
                change.to_state,
                change.source,
                suffix,
            )

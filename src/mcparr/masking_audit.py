"""The log of changes to what each service shows (#333, step 4).

A row says which service, which kind of value, the old and the new state (``show`` or ``mask``),
what made the change (``web`` with the administrator's name, or ``file``) and when. It never holds
a value or any text from ``config.yaml``: service and kind names are MCParr's own, and a note is
one of the fixed codes below.

What the log compares is the *effective* policy, the one the masker uses, with the policy last
logged (``masking_snapshot``). So an entry that has no effect (a kind the service lacks, an
unknown service) is not a change. It is logged when a later release gives the service that kind
and the entry starts to have an effect (note ``moved``).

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
    "first": "Logging began after this was already in config.yaml, so who set it and when is not "
    "known.",
    "moved": "This service has only now started to follow these settings. The entry was already "
    "in config.yaml, so it counts from now on.",
    "startup": "Found when MCParr started: config.yaml changed while MCParr was off, or MCParr "
    "stopped in the middle of a save.",
    "V1": "The masking section of config.yaml could not be read, so every kind of value on this "
    "page is masked, for each service listed here. Fix the section, or save here to replace it.",
    "V5": "This entry was neither show nor mask, so this kind of value stays masked. Fix it in "
    "config.yaml, or save here to replace it.",
    "V9": "MCParr failed while reading the masking section, so every kind of value on this page "
    "is masked, for each service listed here. Check config.yaml, or save here to replace the "
    "section.",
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

    def _diff(
        self,
        logged: dict[str, list[str]] | None,
        policy: MaskPolicy,
        *,
        source: str,
        actor: str | None,
        reports: tuple[Report, ...],
        startup: bool,
        now: float,
    ) -> list[MaskingChange]:
        """The rows that take the policy last logged (``logged``) to ``policy``."""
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
        return changes

    def record(
        self,
        policy: MaskPolicy,
        *,
        source: str = "file",
        actor: str | None = None,
        reports: tuple[Report, ...] = (),
        startup: bool = False,
        current: Callable[[], bool] | None = None,
        file_held: tuple[MaskPolicy, tuple[Report, ...]] | None = None,
        apply: Callable[[], None] | None = None,
        undo: Callable[[], None] | None = None,
    ) -> bool:
        """Log what differs between ``policy`` and the policy last logged, one row for each
        service and kind, and make ``policy`` the one last logged. Returns False, logging nothing,
        if ``current`` says the file ``policy`` came from has changed again since it was read (the
        caller then reads it again); a later reading is the one that is logged, so a slow process
        cannot write an older state over a newer one.

        A web save passes what the file held before it (``file_held``, a policy and its reports).
        If that differs from the log, a hand edit that no process has reloaded yet, it is logged
        first as a ``file`` change, and the save's own rows, by ``web``, then name only what the
        person changed on the page.

        ``apply`` is a change that goes with this one, a web save's ``config.yaml``. It runs after
        the rows are inserted and before they are committed, so the file and the log are both
        changed or both as they were: if it raises, nothing is logged, and if the commit fails
        after it, ``undo`` puts the file back. A process that dies between the two leaves the file
        changed and the log not, which the next start logs as a ``file`` change.
        """
        if source not in SOURCES:
            raise ValueError("source is web or file")
        new = state_of(policy)
        stale = False

        def decide(logged: dict[str, list[str]] | None) -> MaskingUpdate | None:
            nonlocal stale
            if current is not None and not current():
                stale = True
                return None
            now = self._clock()
            changes: list[MaskingChange] = []
            from_state = logged
            if file_held is not None:
                held, held_reports = file_held
                changes += self._diff(
                    logged,
                    held,
                    source="file",
                    actor=None,
                    reports=held_reports,
                    startup=startup,
                    now=now,
                )
                from_state = state_of(held)
            if from_state != new:
                changes += self._diff(
                    from_state,
                    policy,
                    source=source,
                    actor=actor,
                    reports=reports,
                    startup=startup,
                    now=now,
                )
            if logged == new:
                if apply is None:
                    return None
                return MaskingUpdate(new, [], apply, undo, store=False)
            return MaskingUpdate(new, changes, apply, undo)

        stored = self._db.update_masking(decide)
        if stale:
            return False
        if stored is None:
            return True
        self._say(stored)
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

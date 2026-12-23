"""Which kinds of value each service shows or masks (#333, step 4).

A setting is for one service and one kind of value, and says ``show`` or ``mask``. A kind with no
entry follows its default, which comes from its rating (AGENTS.md, Sensitive fields): identifying
kinds are masked, descriptive ones are shown. A credential can never be shown.

A kind is listed for a service if its results can hold it and the masker can find it there: by its
shape in any free text (``address``, ``email``, and ``file_path`` as step 4b does it), because
MCParr holds it (``user_name``), or because the adapter returns it in a field it can declare
(``tracker_name``, ``display_name``, ``irc_nick``, and ``file_path`` where a path is a field). A
kind nothing can find in a service's text is not listed, as a setting for it would do nothing.

This module resolves ``config.yaml``'s ``masking`` section to a :class:`MaskPolicy`. It never
raises on what a person wrote there: an entry that cannot be read fails to the strict side (the
kind is masked, or the entry is ignored), and each kind of problem is one line in the application
log that names only what MCParr itself has (a service, a kind of value), never the file's text.
The policy is read for each call of a tool, once, by :mod:`mcparr.safety.shown`.

::

    masking:
      services:
        qbittorrent:
          address: show
        plex:
          file_path: mask
"""

from __future__ import annotations

import hashlib
import logging
import threading
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Final, Protocol

_log = logging.getLogger("mcparr.masking")

MAX_SERVICES: Final = 64
MAX_KINDS: Final = 8


class ValueKind(StrEnum):
    """A kind of value in a result, as config.yaml and the interface name it."""

    CREDENTIAL = "credential"
    ADDRESS = "address"
    EMAIL = "email"
    USER_NAME = "user_name"
    IRC_NICK = "irc_nick"
    FILE_PATH = "file_path"
    TRACKER_NAME = "tracker_name"
    DISPLAY_NAME = "display_name"


# Rated descriptive (AGENTS.md): shown unless a person masks them. Every other kind is masked by
# default, and the credential is masked always.
DEFAULT_SHOWN: Final = frozenset(
    {ValueKind.FILE_PATH, ValueKind.TRACKER_NAME, ValueKind.DISPLAY_NAME}
)
# The kinds no setting can show (R4).
LOCKED: Final = frozenset({ValueKind.CREDENTIAL})


@dataclass(frozen=True)
class KindMasking:
    """What a service kind offers a setting: the kinds of value it can show, and whether its text
    goes through the shared masker (only then does a setting reach it)."""

    values: frozenset[ValueKind]
    on_masker: bool


class _Declares(Protocol):
    @property
    def values(self) -> frozenset[ValueKind]: ...


# The kinds that pass what they declare to the shared masker (``text(..., declared=...)``): Uptime
# Kuma, qBittorrent, Nginx Proxy Manager and autobrr (the values of each IRC network). The kinds
# that moved to it with ``use_masker`` are in ``kinds.common``. Together they are the one record of
# which kinds a setting reaches.
DECLARING: Final = frozenset({"kuma", "qbittorrent", "npm", "autobrr"})


def on_masker() -> frozenset[str]:
    """The kinds whose text goes through the shared masker, the only path a setting reaches."""
    from mcparr.kinds import common  # here: the kinds import this module

    return DECLARING | frozenset(getattr(common, "_MASKER_KINDS", ()))


def capabilities(kinds: Mapping[str, _Declares]) -> dict[str, KindMasking]:
    """Each service kind's :class:`KindMasking`, from what the kind declares and the record of
    which kinds are on the masker."""
    moved = on_masker()
    return {name: KindMasking(kind.values, name in moved) for name, kind in kinds.items()}


class Problem(StrEnum):
    STRUCTURE = "structure"  # the section is not a mapping of services, or is far too large
    UNKNOWN = "unknown"  # a service, kind of value or key MCParr has not got
    NOT_MOVED = "not_moved"  # a service that has not moved to the shared masker
    NOT_HAD = "not_had"  # a kind of value the service does not have
    CREDENTIAL = "credential"  # an entry for the credential
    BAD_VALUE = "bad_value"  # a value that is neither show nor mask
    UNREADABLE = "unreadable"  # MCParr failed on the section: the strict side


@dataclass(frozen=True)
class Report:
    """One kind of problem, how many entries had it, and the services and kinds of value it names
    where MCParr knows them."""

    problem: Problem
    count: int
    services: tuple[str, ...] = ()
    values: tuple[ValueKind, ...] = ()


@dataclass(frozen=True)
class MaskPolicy:
    """What each service shows: the kinds of value its results may show beyond the credential.

    ``shown`` holds a service only if it is on the shared masker. Any other service shows nothing
    here: its text is masked as it always was.
    """

    shown: Mapping[str, frozenset[ValueKind]] = field(default_factory=dict)
    # The kinds of value each of those services can show (:class:`KindMasking`): a kind a person
    # has not shown, and the service offers, is masked, also where it is shown by default. Not part
    # of what makes two policies equal.
    offered: Mapping[str, frozenset[ValueKind]] = field(default_factory=dict, compare=False)

    def __post_init__(self) -> None:
        if any(not LOCKED.isdisjoint(kinds) for kinds in self.shown.values()):
            raise ValueError("a credential is never shown (R4)")

    def shown_for(self, service: str) -> frozenset[ValueKind]:
        return self.shown.get(service, frozenset())

    def offered_for(self, service: str) -> frozenset[ValueKind]:
        return self.offered.get(service, frozenset())

    def beyond_default(self, service: str) -> frozenset[ValueKind]:
        """The kinds this service shows that it does not show by default."""
        return self.shown_for(service) - DEFAULT_SHOWN


@dataclass(frozen=True)
class Resolved:
    policy: MaskPolicy
    reports: tuple[Report, ...] = ()


def _offers(kinds: Mapping[str, KindMasking]) -> dict[str, frozenset[ValueKind]]:
    return {name: k.values for name, k in kinds.items() if k.on_masker}


def defaults(kinds: Mapping[str, KindMasking]) -> dict[str, frozenset[ValueKind]]:
    """What each service on the shared masker shows with no entry at all."""
    return {name: DEFAULT_SHOWN & k.values for name, k in kinds.items() if k.on_masker}


def resolve(raw: object, kinds: Mapping[str, KindMasking]) -> Resolved:
    """The policy ``raw`` gives for ``kinds``, and never an exception: a failure of MCParr's own
    on a section it did not expect gives the strictest policy and an UNREADABLE report."""
    try:
        return _resolve(raw, kinds)
    except Exception:  # noqa: BLE001 - nothing a person wrote may stop MCParr or widen a policy
        return Resolved(
            MaskPolicy(
                {name: frozenset() for name, k in kinds.items() if k.on_masker}, _offers(kinds)
            ),
            (Report(Problem.UNREADABLE, 1),),
        )


def _resolve(raw: object, kinds: Mapping[str, KindMasking]) -> Resolved:
    """The policy ``raw`` (the ``masking`` section as loaded) gives for ``kinds``.

    Never raises. A section that is not a mapping of services, or is too large, gives the
    strictest policy: nothing shown, not even a descriptive kind.
    """
    if raw is None:
        return Resolved(MaskPolicy(defaults(kinds), _offers(kinds)))
    strictest = Resolved(
        MaskPolicy({name: frozenset() for name, k in kinds.items() if k.on_masker}, _offers(kinds)),
        (Report(Problem.STRUCTURE, 1),),
    )
    if not isinstance(raw, Mapping):
        return strictest
    services = raw.get("services", {})
    if not isinstance(services, Mapping) or len(services) > MAX_SERVICES:
        return strictest
    counts: Counter[Problem] = Counter()
    names: dict[Problem, set[str]] = {}
    values: dict[Problem, set[ValueKind]] = {}

    def note(problem: Problem, service: str | None = None, kind: ValueKind | None = None) -> None:
        counts[problem] += 1
        if service is not None:
            names.setdefault(problem, set()).add(service)
        if kind is not None:
            values.setdefault(problem, set()).add(kind)

    for key in raw:
        if key != "services":
            note(Problem.UNKNOWN)
    shown = defaults(kinds)
    for service, entries in services.items():
        offered = kinds.get(service) if isinstance(service, str) else None
        if offered is None:
            note(Problem.UNKNOWN)
            continue
        if not offered.on_masker:
            note(Problem.NOT_MOVED, service)
            continue
        if not isinstance(entries, Mapping) or len(entries) > MAX_KINDS:
            # Cannot be read: this service shows nothing, descriptive kinds too.
            note(Problem.BAD_VALUE, service)
            shown[service] = frozenset()
            continue
        now = set(shown[service])
        for key, setting in entries.items():
            try:
                value = ValueKind(key) if isinstance(key, str) else None
            except ValueError:
                value = None
            if value is None:
                note(Problem.UNKNOWN)
            elif value in LOCKED:
                note(Problem.CREDENTIAL, service, value)
            elif value not in offered.values:
                note(Problem.NOT_HAD, service, value)
            elif isinstance(setting, str) and setting == "show":
                now.add(value)
            elif isinstance(setting, str) and setting == "mask":
                now.discard(value)
            else:
                note(Problem.BAD_VALUE, service, value)
                now.discard(value)
        shown[service] = frozenset(now)
    reports = tuple(
        Report(
            problem,
            counts[problem],
            tuple(sorted(names.get(problem, ()))),
            tuple(sorted(values.get(problem, ()))),
        )
        for problem in Problem
        if counts[problem]
    )
    return Resolved(MaskPolicy(shown, _offers(kinds)), reports)


_LINES: Final = {
    Problem.STRUCTURE: (
        "masking in config.yaml is not a mapping of services, or is too large: "
        "every service shows nothing"
    ),
    Problem.UNKNOWN: (
        "masking in config.yaml has {count} entries naming a service, a kind of value or a key "
        "MCParr does not have: ignored"
    ),
    Problem.NOT_MOVED: (
        "masking in config.yaml has an entry for a service that has not moved to the shared "
        "masker ({services}): ignored"
    ),
    Problem.NOT_HAD: (
        "masking in config.yaml has an entry for a kind of value the service does not have "
        "({services}: {values}): ignored"
    ),
    Problem.CREDENTIAL: (
        "masking in config.yaml has an entry for the credential ({services}): "
        "a credential can never be shown, so it stays masked"
    ),
    Problem.BAD_VALUE: (
        "masking in config.yaml has {count} entries that are neither show nor mask "
        "({services}): masked. YAML reads yes and true as true, not as show: write show"
    ),
    Problem.UNREADABLE: (
        "masking in config.yaml could not be read (an internal error): every service shows nothing"
    ),
}


_logged_lock = threading.Lock()
_logged_digest: str | None = None


def _digest(raw: object) -> str | None:
    """A fingerprint of the section as loaded, for any structure YAML can give (mixed key types,
    dates, bytes, deep nesting). ``repr`` follows the file's own order, and a section that cannot
    be fingerprinted gives None, which is logged each time rather than raised."""
    try:
        return hashlib.sha256(repr(raw).encode("utf-8", "backslashreplace")).hexdigest()
    except (RecursionError, MemoryError, ValueError):
        return None


def log_reports(reports: tuple[Report, ...], raw: object) -> None:
    """One application-log line per kind of problem, once for each change of the section ``raw``
    (a reload for another reason, or of the same text, says nothing again). Names only services
    and kinds of value that MCParr has, never text from the file."""
    global _logged_digest
    digest = _digest(raw)
    with _logged_lock:
        if digest is not None and digest == _logged_digest:
            return
        _logged_digest = digest
    for report in reports:
        _log.warning(
            _LINES[report.problem].format(
                count=report.count,
                services=", ".join(report.services),
                values=", ".join(report.values),
            )
        )

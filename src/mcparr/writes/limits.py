"""How many changes may be made, how often a person is asked, and what pauses a tool.

**Where the counts come from.** The journal. Every limit but the preview budget is read from its
rows with SQL, and the check of a change about to be sent runs inside the transaction that records
it (:meth:`Limits.check`), so two tasks or two processes cannot both take the last place. What
this process has read or allowed is also kept in memory on the monotonic clock: a row is as young
as the younger of its two ages, so a wall clock set forward reopens nothing while the server runs,
and one set back makes rows count for longer, never shorter.

**What counts.** A change recorded as about to be sent counts against its class, however it ended:
an unknown outcome counts as made, and an outcome that arrives later is not a second change. A
question to a person counts from its ``asked`` row, answered or not. A failure counts once for
its attempt, from the first row that shows it, also one learned late. A refusal by a limit, or
before any preview token, counts for nothing (:class:`Reason`).

**What a row must carry.** ``token_id``, ``tool``, the class, ``target_ref`` as
:func:`target_reference` makes it, and on a ``refused`` row its :class:`Reason` as the detail. A
value that is missing or cannot be read matches everything, and counts.

**A journal that went back.** A restored database reuses row ids. When a restore is first seen
acknowledged, what was kept in memory from before it is dropped. Where the newest row is older
than one this process has read, or a row it knows is now another, and no new acknowledgement is
there, nothing can be told: every call is refused until the server is started again.

**Held in memory only.** The preview budget.

After a backup was restored on purpose, what happened before is unknown, so every limit starts
full: the caps and the prompt budget for an hour, a pause for as long as it is set to. After its
hour a cap counts only the changes recorded since the restore was acknowledged.

Every method reads the disk: call it from a worker thread.
"""

from __future__ import annotations

import hashlib
import logging
import math
import shutil
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import Final, NamedTuple

from mcparr.db import Database, DatabaseError
from mcparr.health import Health, Severity
from mcparr.writes.classes import ActionClass
from mcparr.writes.journal import (
    _DISK_FULL,
    HEALTH_DISK,
    LOW_FREE_BYTES,
    MIN_FREE_BYTES,
)
from mcparr.writes.settings import NOT_SENT_AT_LIMIT, NOTHING_TRIED

_log = logging.getLogger("mcparr.writes.limits")

HOUR: Final = 3600.0
DAY: Final = 86400.0
# No limit looks further back: the longest pause and the window of failures before it.
_HORIZON: Final = DAY + HOUR

# Of one tool within an hour, this many close it.
FAILURES: Final = 3
DECLINES: Final = 3
UNANSWERED: Final = 3

MAX_PER_HOUR: Final = 10_000
MAX_PER_DAY: Final = 100_000
MAX_PROMPTS: Final = 1_000
MAX_MINUTES: Final = 1_440
MAX_BULK: Final = 25


class Reason(Enum):
    """The detail of a ``refused`` row."""

    LIMIT = "limit"
    """A limit refused it. It counts for nothing."""
    GATE = "gate"
    """Refused before any preview token or prompt. It counts for nothing."""
    AFTER_TOKEN = "after_token"  # noqa: S105 - a reason, not a secret
    """Refused after a valid preview token: a failure of the tool."""
    TOO_FAST = "too_fast"
    BAD_ANSWER = "bad_answer"
    ELICIT_ERROR = "elicit_error"
    NO_FORM = "no_form"
    PROMPT_FATIGUE = "prompt_fatigue"
    VOIDED = "voided"
    """A question that no answer could send any longer: the settings were reloaded, or the
    token's level changed. Nothing failed, so it counts neither as a failure of the tool nor
    toward a target's cooldown. The question itself still counts against the prompt limit."""
    UNSENT = "voided; not sent"
    """One of several requests of a change that was left unsent. It counts for nothing and
    pauses nothing."""
    PLAYING = "voided; playing"
    """Refused after a yes or a code because the container's media server was playing. Counted
    as ``VOIDED``, by the part before ``;``: nothing failed."""


# How far the two clocks may differ, in seconds, for a time left to be told.
CLOCKS_AGREE: Final = 60.0
_QUIET: Final = frozenset({Reason.LIMIT.value, Reason.GATE.value})
# A reason that is not one of these, or cannot be read, counts in all three.
_NOT_A_FAILURE: Final = frozenset(
    {
        Reason.ELICIT_ERROR.value,
        Reason.NO_FORM.value,
        Reason.PROMPT_FATIGUE.value,
        Reason.VOIDED.value,
    }
)
_NO_COOLDOWN: Final = frozenset({Reason.AFTER_TOKEN.value, Reason.VOIDED.value})
# The detail of the end of a question that a stopping server ended: nobody did anything, so it
# counts neither toward the pause for unanswered questions nor toward a target's cooldown.
SERVER_STOPPED: Final = "the server stopped"


class Limit(Enum):
    """Which limit refused."""

    HOURLY = "changes per hour for this class"
    DAILY = "changes per day for this class"
    PREVIEWS = "previews per hour"
    PROMPTS = "questions to a person per hour"
    COOLDOWN = "a pause for this target"
    BREAKER = "a pause for this tool"
    BULK = "items in one call"
    RESTORED = "the pause after a restored backup"
    DISK = "free space for MCParr's data"
    UNREADABLE = "MCParr's journal could not be read"
    REWOUND = "MCParr's journal went back to an earlier state"
    CLOCK = "the clock could not be read"
    CALL = "the call could not be counted"
    APART = "a wait after a change to the same thing"


# Refusals that are no limit reached: the owner has something to look at.
_FAULTS: Final = frozenset({Limit.UNREADABLE, Limit.REWOUND, Limit.CLOCK, Limit.CALL})


@dataclass(frozen=True)
class Refusal:
    """Why nothing may be sent. ``ends_in`` is in seconds, None where it is not known or would
    tell of another caller. It never holds a count, and no cap but what one call can hold."""

    limit: Limit
    ends_in: float | None = None
    settings_unread: bool = False
    """Some of the limit settings could not be read, and the strictest was used."""
    why: str | None = None
    """What the caller's own token did that paused this target, in MCParr's words. None for every
    other refusal, and where another caller's call is the latest."""
    most: int | None = None
    """For too many items in one call: the owner's cap."""
    fits: int | None = None
    """For a call of several requests that is larger than a cap of its class, so that waiting
    cannot help: how many one call can hold."""
    own_question: bool = False
    """A question of the caller's own token about this is open."""
    words: str = ""
    """For :attr:`Limit.APART`: the action's sentences, with the request's name before them in a
    call of several."""

    @property
    def tell_owner(self) -> bool:
        """Whether the caller of the limits should raise a health message."""
        return self.settings_unread or self.limit in _FAULTS

    @property
    def named(self) -> str:
        """Which limit, in MCParr's words, with the owner's cap where it has one."""
        cap = "" if self.most is None else f" (at most {self.most})"
        return f"{self.limit.value}{cap}"

    @property
    def recorded(self) -> str:
        """Which limit and why, as the detail of the journal's row holds it after its reason:
        MCParr's own words, with no time left and nothing of another caller."""
        return self.named if self.why is None else f"{self.named}; {self.why}"

    @property
    def lasts(self) -> str | None:
        """How long it still holds, where that may be told."""
        if self.ends_in is None:
            return None
        minutes = max(1, math.ceil(self.ends_in / 60))
        return f"ends in about {minutes} minute{'' if minutes == 1 else 's'}"

    @property
    def again(self) -> str:
        """For :attr:`Limit.APART`: when to ask again."""
        if self.ends_in is None:
            return "Ask again in a few minutes."
        minutes = max(1, math.ceil(self.ends_in / 60))
        unit = "minute" if minutes == 1 else "minutes"
        return f"Ask again in about {minutes} {unit}."

    @property
    def message(self) -> str:
        if self.limit is Limit.APART:
            return f"{self.words} {self.again} Nothing was sent."
        text = f"Refused by a limit: {self.named}. Nothing was sent."
        if self.fits is not None:
            text = (
                f"{text} This call is larger than that limit: send at most {self.fits} in one call."
                if self.fits
                else f"{text} That limit is 0, so no change fits it."
            )
        if self.settings_unread:
            text = f"{text} Some limit settings cannot be read."
        if self.lasts is not None:
            text = f"{text} It {self.lasts}."
        if self.why is not None:
            text = f"{text} The pause is there because {self.why}."
        return text


@dataclass(frozen=True)
class Caps:
    """One class's caps. None is switched off."""

    per_hour: int | None
    per_day: int | None


_CLASSES: Final = frozenset(one.value for one in ActionClass)
_NONE_ALLOWED: Final = Caps(0, 0)
DEFAULT_CAPS: Final[Mapping[ActionClass, Caps]] = MappingProxyType(
    {
        ActionClass.LOCAL: Caps(60, 300),
        ActionClass.EXTERNAL: Caps(20, 100),
        ActionClass.INDEXER: Caps(20, 100),
        ActionClass.DESTRUCTIVE: Caps(3, 10),
    }
)


def _fits(value: object, low: int, high: int) -> bool:
    return type(value) is int and low <= value <= high


def _cap(value: object, high: int) -> int | None:
    """A cap as given, off, or none allowed where it cannot be read."""
    if value is None or (type(value) is int and 0 <= value <= high):
        return value
    return 0


@dataclass(frozen=True, kw_only=True)
class LimitSettings:
    """The limits. None is switched off. A value out of bounds or of another type is replaced by
    the strictest one. ``problems`` names what :meth:`read` could not use."""

    caps: Mapping[ActionClass, Caps] = field(default_factory=lambda: DEFAULT_CAPS)
    preview_per_hour: int | None = 300
    prompt_per_hour: int | None = 6
    cooldown_minutes: int | None = 10
    pause_minutes: int | None = 60
    bulk_max: int = MAX_BULK
    problems: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        caps = {}
        for cls in ActionClass:
            found = self.caps.get(cls) if isinstance(self.caps, Mapping) else None
            if isinstance(found, Caps):
                caps[cls] = Caps(
                    _cap(found.per_hour, MAX_PER_HOUR), _cap(found.per_day, MAX_PER_DAY)
                )
            else:
                caps[cls] = _NONE_ALLOWED
        checked: dict[str, object] = {
            "caps": MappingProxyType(caps),
            "preview_per_hour": _cap(self.preview_per_hour, MAX_PER_HOUR),
            "prompt_per_hour": _cap(self.prompt_per_hour, MAX_PROMPTS),
        }
        for name in ("cooldown_minutes", "pause_minutes"):
            value = getattr(self, name)
            usable = value is None or _fits(value, 1, MAX_MINUTES)
            checked[name] = value if usable else MAX_MINUTES
        checked["bulk_max"] = self.bulk_max if _fits(self.bulk_max, 1, MAX_BULK) else 0
        for name, value in checked.items():
            object.__setattr__(self, name, value)

    @classmethod
    def strictest(cls, problem: str) -> LimitSettings:
        return cls(
            caps={},
            preview_per_hour=0,
            prompt_per_hour=0,
            cooldown_minutes=MAX_MINUTES,
            pause_minutes=MAX_MINUTES,
            bulk_max=0,
            problems=(problem,),
        )

    @classmethod
    def read(cls, raw: object) -> LimitSettings:
        """The limits of a parsed ``limits`` section, as written by a person. A key that is
        absent keeps its default; ``off`` (or false) switches a limit off."""
        if raw is None:
            return cls()
        if not isinstance(raw, Mapping):
            return cls.strictest("limits: not a mapping")
        problems: list[str] = []
        values: dict[str, object] = {}
        caps = dict(DEFAULT_CAPS)
        classes = {one.value: one for one in ActionClass}
        for key, value in raw.items():
            if key in classes:
                caps[classes[key]] = _read_caps(key, value, caps[classes[key]], problems)
            elif key in _SIMPLE:
                low, high, may_be_off = _SIMPLE[key]
                off = may_be_off and (value is False or value == "off")
                if not off and not _fits(value, low, high):
                    means = _UNREAD.get(key, "the strictest is used")
                    problems.append(f"limits.{key}: cannot be read, so {means}")
                    value = -1
                values[key] = None if off else value
            elif key not in _OTHER_KEYS:
                problems.append("limits: an unknown key is ignored")
        # A value that could not be read is -1 here, which is out of every bound.
        return cls(caps=caps, problems=tuple(problems), **values)  # type: ignore[arg-type]


# Each key's bounds, and whether it may be switched off.
_SIMPLE: Final[Mapping[str, tuple[int, int, bool]]] = MappingProxyType(
    {
        "preview_per_hour": (0, MAX_PER_HOUR, True),
        "prompt_per_hour": (0, MAX_PROMPTS, True),
        "cooldown_minutes": (1, MAX_MINUTES, True),
        "pause_minutes": (1, MAX_MINUTES, True),
        "bulk_max": (1, MAX_BULK, False),
    }
)
# What the strictest comes to, for a number that no field of the interface shows.
_UNREAD: Final[Mapping[str, str]] = MappingProxyType(
    {
        "prompt_per_hour": "no question is asked and a change a person confirms is refused",
        "bulk_max": "no change of several items at once is allowed",
    }
)
# The same bounds, for the interface that sets these numbers.
BOUNDS: Final = _SIMPLE
# Keys of the same section that other parts of MCParr read.
_OTHER_KEYS: Final = frozenset({"preview_minutes", "elicit_seconds", "min_person_ms"})


def _read_caps(name: str, raw: object, default: Caps, problems: list[str]) -> Caps:
    if not isinstance(raw, Mapping) or set(raw) - {"per_hour", "per_day"}:
        problems.append(f"limits.{name}: cannot be read, so nothing of this class is allowed")
        return _NONE_ALLOWED
    found: dict[str, int | None] = {}
    for key, high in (("per_hour", MAX_PER_HOUR), ("per_day", MAX_PER_DAY)):
        value = raw.get(key, getattr(default, key))
        if value is False or value == "off":
            found[key] = None
        elif _fits(value, 0, high):
            found[key] = value
        else:
            problems.append(
                f"limits.{name}.{key}: cannot be read, so nothing of this class is allowed"
            )
            found[key] = 0
    return Caps(**found)


def held_back(raw: object, action_class: ActionClass) -> str | None:
    """Why the limits of a parsed ``limits`` section do not let a change of ``action_class`` run
    without a question: ``unread``, ``hourly`` (no limit an hour), ``wait`` (no wait between
    repeats), or None where they do. Whatever cannot be read is a reason to ask."""
    settings = LimitSettings.read(raw)
    if settings.problems:
        return "unread"
    if settings.caps[action_class].per_hour is None:
        return "hourly"
    return "wait" if settings.cooldown_minutes is None else None


def target_reference(instance: str, identity: str) -> str:
    """What a row's ``target_ref`` column holds: a name for one target of one instance that no
    masking changes, which the cooldown is counted by."""
    text = f"{len(instance)}:{instance}{identity}"
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:32]


@dataclass(frozen=True, kw_only=True)
class Subject:
    """One call, as the limits count it. ``attempt`` is the journal's id for it."""

    token_id: str
    tool: str
    instance: str
    action_class: ActionClass
    attempt: str = ""
    identity: str = ""
    """The target's stable identity, once a plan has it."""
    parts: tuple[str, ...] = ()
    """The identity of each thing the change takes, as :attr:`~mcparr.writes.spec.Plan.parts`."""
    sends: int = 1
    """The requests that have to fit the caps: all of them, before the first of several."""
    unasked: bool = False
    """Whether this is about sending the change without a question to anyone."""
    asked: tuple[str, ...] = ()
    """Each item of the list as the caller named it, for :meth:`Limits.together`."""
    apart: tuple[tuple[str, str], ...] = ()
    """What each request is of, as :attr:`~mcparr.writes.spec.Apart.key` gives it."""
    apart_seconds: float = 0.0
    apart_words: str = ""

    @property
    def references(self) -> frozenset[str]:
        """The journal's names for the target and for each of its parts."""
        names = (self.identity, *self.parts)
        return frozenset(target_reference(self.instance, one) for one in names if one)


class _Row(NamedTuple):
    id: int | None
    time: object
    attempt: str
    event: str
    outcome: object
    token_id: object
    tool: object
    cls: object
    target_ref: object
    detail: object

    @property
    def reason(self) -> str:
        return str(self.detail).split(";", 1)[0].strip()


class _Seen(NamedTuple):
    row: _Row
    # The monotonic time the row counts from.
    since: float


class _Aged(NamedTuple):
    age: float
    row: _Row
    # Recorded before the restore that was last acknowledged: it counts for no cap.
    before_restore: bool = False


_SELECT: Final = (
    "SELECT id, time, attempt, event, outcome, token_id, tool, class, target_ref, detail"
    " FROM journal WHERE time > ? AND ("
    "event IN ('sending', 'asked', 'declined', 'cancelled', 'timed_out', 'restore_ack')"
    # A later outcome is added only to an unknown one, so a failure is always the latest.
    " OR (event IN ('settled', 'reconciled') AND outcome IN ('failed', 'drift'))"
    " OR (event = 'refused' AND NOT (IFNULL(detail, '') IN ('limit', 'gate')"
    " OR IFNULL(detail, '') GLOB 'limit;*' OR IFNULL(detail, '') GLOB 'gate;*')))"
)


def _same(stored: object, wanted: str) -> bool:
    """Whether a row may be of ``wanted``: it is, or what it is of cannot be told. A value with
    a ``[`` holds a mask's marker in place of what was there."""
    return not isinstance(stored, str) or "[" in stored or stored == wanted


def _same_class(stored: object, wanted: ActionClass) -> bool:
    """As :func:`_same`: a class this version does not know cannot be told either."""
    return stored not in _CLASSES or stored == wanted.value


def _free_in(ages: list[float], cap: int, window: float) -> float | None:
    """Seconds until fewer than ``cap`` of ``ages`` (all inside ``window``) are left."""
    if cap < 1:
        return None
    return window - sorted(ages)[cap - 1]


# The most things one token has held at once, of one class. Past it, everything that token sends
# without a question waits.
HELD_MOST: Final = 1000


class _Coming(NamedTuple):
    """What a call of several holds while it goes on: see :meth:`Limits.together`."""

    cls: str
    token_id: str
    asked: tuple[str, ...]
    why: str


class _Unknown(Exception):
    """The rows that count cannot be told."""

    def __init__(self, limit: Limit) -> None:
        super().__init__(limit.value)
        self.limit = limit


def _marked(refusal: Refusal | None, settings: LimitSettings) -> Refusal | None:
    """``refusal``, saying so where settings could not be read."""
    if refusal is None or not settings.problems:
        return refusal
    return replace(refusal, settings_unread=True)


class SendCheck:
    """The check the journal runs inside the transaction that records a change. ``refusal`` is
    why it refused."""

    def __init__(self, limits: Limits, subject: Subject) -> None:
        self._limits = limits
        self._subject = subject
        self.refusal: Refusal | None = None
        self.marked = False
        """Whether it wrote down when :attr:`Subject.apart` was sent."""

    def __call__(self, conn: sqlite3.Connection) -> str | None:
        self.refusal = self._limits._allow_send(conn, self._subject)
        self.marked = self.refusal is None and bool(self._subject.apart)
        return None if self.refusal is None else self.refusal.message

    def release(self) -> None:
        """Called when the journal refused to record the change: give back the place that was
        taken, if the journal holds nothing of it as sent."""
        self._limits._release(self._subject.attempt)


# For how long after a restored backup each limit refuses, or None where it is off. The refusals
# and the note of the pause both read these.


def _caps_hold(caps: Caps) -> float | None:
    return None if caps.per_hour is None and caps.per_day is None else HOUR


def _cooldown_hold(settings: LimitSettings) -> float | None:
    return None if settings.cooldown_minutes is None else settings.cooldown_minutes * 60.0


def _pause_hold(settings: LimitSettings) -> float | None:
    return None if settings.pause_minutes is None else settings.pause_minutes * 60.0


def _prompt_hold(settings: LimitSettings) -> float | None:
    return None if settings.prompt_per_hour is None else HOUR


class Limits:
    """The limits of one data directory, as the server that sends applies them. ``settings`` is
    asked at every check; if it fails, nothing is allowed."""

    def __init__(
        self,
        db: Database,
        *,
        settings: Callable[[], LimitSettings] = LimitSettings,
        health: Health | None = None,
        wall: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        disk_free: Callable[[Path], int] | None = None,
    ) -> None:
        self._db = db
        self._settings = settings
        self._health = health if health is not None else Health()
        self._wall = wall
        self._monotonic = monotonic
        self._disk_free = disk_free or (lambda path: shutil.disk_usage(path).free)
        # Taken only inside a database transaction, never around one.
        self._lock = threading.Lock()
        self._seen: dict[int, _Seen] = {}
        # Allowed here, and not yet read back from the journal: sends and prompts by attempt.
        self._sent: dict[str, _Seen] = {}
        self._asked: dict[str, _Seen] = {}
        self._previews: dict[str, deque[float]] = {}
        # When each thing of :class:`~mcparr.writes.spec.Apart` was last sent, by the wall clock,
        # as the database holds it, and for those this process sent the monotonic time too.
        self._marks: dict[str, float] = {}
        self._marked: dict[str, tuple[float, float]] = {}
        # A row names one target. What else a change of several things takes is kept here, by
        # attempt, so that each thing waits by itself. After a restart only the same set waits.
        # Its own lock, never held around a read of the disk.
        self._memory = threading.Lock()
        self._parts: dict[str, tuple[float, frozenset[str]]] = {}
        # The questions that are open, by attempt: whose, and what each is about.
        self._questions: dict[str, tuple[str, frozenset[str]]] = {}
        # What a change held that needed a person where its client could not be asked, which has
        # no row: by class, token and reference, when and why.
        self._held: dict[tuple[str, str, str], tuple[float, str]] = {}
        # Where that was full (:data:`HELD_MOST`): by class and token, when and why.
        self._full: dict[tuple[str, str], tuple[float, str]] = {}
        # What the calls of several that are going on hold, by the mark each was given.
        self._coming: dict[object, _Coming] = {}
        # The newest row read, by id and mac, and the restores seen acknowledged.
        self._top: tuple[int, str] | None = None
        self._restores: set[str] = set()

    # --- what a call asks ----------------------------------------------------------------------

    def preview(self, subject: Subject) -> Refusal | None:
        """Before anything is read from an app for a preview. A preview that is allowed is
        counted; a refused one is not."""

        def judge(rows: list[_Aged], settings: LimitSettings) -> Refusal | None:
            refusal = self._disk() or self._judge(rows, settings, subject)
            if refusal is not None or settings.preview_per_hour is None:
                return refusal
            now = self._monotonic()
            times = self._previews.setdefault(subject.token_id, deque())
            while times and now - times[0] >= HOUR:
                times.popleft()
            if len(times) >= settings.preview_per_hour:
                ages = [now - at for at in times]
                return Refusal(Limit.PREVIEWS, _free_in(ages, settings.preview_per_hour, HOUR))
            times.append(now)
            return None

        return self._ask(judge)

    def confirm(self, subject: Subject) -> Refusal | None:
        """On the call that confirms, before anything else is done for it, and after a plan has
        given the target. It counts nothing."""

        def judge(rows: list[_Aged], settings: LimitSettings) -> Refusal | None:
            return self._disk() or self._judge(rows, settings, subject)

        return self._ask(judge)

    def prompt(self, subject: Subject) -> Refusal | None:
        """Before a person is asked. A prompt that is allowed is counted at once, whatever the
        answer, and once for each attempt. Its ``asked`` row is recorded, under the same
        attempt, before the question is shown."""
        if not subject.attempt:
            return Refusal(Limit.CALL)

        def judge(rows: list[_Aged], settings: LimitSettings) -> Refusal | None:
            refusal = self._judge(rows, settings, subject)
            if refusal is not None:
                return refusal
            cap = settings.prompt_per_hour
            if cap is not None:
                asked = self._prompts(rows, subject.token_id)
                if subject.attempt not in asked:
                    hold = _prompt_hold(settings)
                    restored = None if hold is None else self._restored(rows, hold)
                    if restored is not None:
                        return Refusal(Limit.RESTORED, restored)
                    ages = [age for age in asked.values() if age < HOUR]
                    if len(ages) >= cap:
                        return Refusal(Limit.PROMPTS, _free_in(ages, cap, HOUR))
            self._asked.setdefault(subject.attempt, self._provisional(subject, "asked"))
            self.remember(subject)
            # Under the lock that a send is judged under: one of the two sees the other.
            with self._memory:
                self._questions[subject.attempt] = (subject.token_id, subject.references)
            return None

        return self._ask(judge)

    def question_over(self, attempt: str) -> None:
        """The question of ``attempt`` has its end, or never went out."""
        with self._memory:
            self._questions.pop(attempt, None)

    def remember(self, subject: Subject) -> None:
        """Keep what the change of ``subject.attempt`` takes, for the rows that attempt gets."""
        if not subject.attempt or not subject.parts:
            return
        now = self._monotonic()
        with self._memory:
            for attempt, (at, _) in list(self._parts.items()):
                if now - at >= _HORIZON:
                    del self._parts[attempt]
            self._parts[subject.attempt] = (now, subject.references)

    def unasked(self, subject: Subject) -> None:
        """A change that needs a person was refused because its client cannot be asked, and the
        owner lets its action run without a question: what it takes is not sent without one for
        as long as after a question, so that the things of one call are not sent one by one at
        once. It stops nothing else: no question, and no change that a person or a code confirms.
        A call that is refused again while it lasts does not make it last longer."""
        self._hold(
            subject.action_class.value,
            subject.token_id,
            subject.references,
            why="nobody could be asked about it",
        )

    def together(self, subject: Subject) -> object:
        """A call names several items of an action that the owner lets run without a question:
        from now, before anything can refuse it, none of :attr:`Subject.asked` is sent without
        one. The mark that comes back is for :meth:`together_over`."""
        mark = object()
        coming = _Coming(
            cls=subject.action_class.value,
            token_id=subject.token_id,
            asked=subject.asked,
            why="it was asked for together with others",
        )
        with self._memory:
            self._coming[mark] = coming
        return mark

    def together_over(self, mark: object, *, held: bool) -> None:
        """The call that :meth:`together` gave ``mark`` is over. With ``held`` its items wait as
        after :meth:`unasked`; without, which is for a refusal about an item itself, the others
        are as free as they were."""
        with self._memory:
            coming = self._coming.pop(mark, None)
        if coming is not None and held:
            self._hold(coming.cls, coming.token_id, coming.asked, why=coming.why)

    def _hold(self, cls: str, token_id: str, references: Collection[str], *, why: str) -> None:
        window = _cooldown_hold(self._read_settings()) or DAY
        now = self._monotonic()
        with self._memory:
            self._held = {key: one for key, one in self._held.items() if now - one[0] < window}
            mine = sum(key[:2] == (cls, token_id) for key in self._held)
            for reference in references:
                key = (cls, token_id, reference)
                if key in self._held:
                    continue
                if mine >= HELD_MOST:
                    self._full[(cls, token_id)] = (now, why)
                    break
                self._held[key] = (now, why)
                mine += 1

    def _open_question(self, subject: Subject) -> Refusal | None:
        """Why a change is not sent without a question beside one that is open about it. Another
        token is told what the pause for a target would tell it, and no more."""
        with self._memory:
            found = [
                token_id
                for token_id, references in self._questions.values()
                if not references.isdisjoint(subject.references)
            ]
        if subject.token_id in found:
            why = "a question about it is still open"
            return Refusal(Limit.COOLDOWN, why=why, own_question=True)
        return Refusal(Limit.COOLDOWN) if found else None

    def _remembered(self, attempt: str) -> frozenset[str]:
        with self._memory:
            found = self._parts.get(attempt)
        return frozenset() if found is None else found[1]

    def check(self, subject: Subject) -> SendCheck:
        """What ``Journal.append_sending`` takes as its ``check``."""
        return SendCheck(self, subject)

    def bulk(self, items: int) -> Refusal | None:
        """Whether one call may name this many items. None of them is as refused as too many."""
        settings = self._read_settings()
        if 0 < items <= settings.bulk_max:
            return None
        return _marked(Refusal(Limit.BULK, most=settings.bulk_max), settings)

    def restore_left(self, classes: Collection[ActionClass], *, person: bool) -> float | None:
        """Seconds until the last refusal for an acknowledged restore ends for actions of
        ``classes``, or None. ``person`` says a person confirms one of them, so that the
        questions to a person count too."""
        found: float | None = None

        def judge(rows: list[_Aged], settings: LimitSettings) -> Refusal | None:
            nonlocal found
            holds = [_caps_hold(settings.caps[cls]) for cls in classes]
            if classes:
                holds += [_cooldown_hold(settings), _pause_hold(settings)]
            if person:
                holds.append(_prompt_hold(settings))
            longest = max((hold for hold in holds if hold is not None), default=None)
            if longest is not None:
                found = self._restored(rows, longest)
            return None

        self._ask(judge)
        return found

    def after_unanswered(self, attempt: str) -> Refusal | None:
        """The pause that the next call of the same token would meet for the tool or the target
        of the question of ``attempt``, which closed without an answer. It counts nothing."""

        def judge(rows: list[_Aged], settings: LimitSettings) -> Refusal | None:
            ends = (one.row for one in rows if one.row.event == "timed_out")
            row = next((row for row in ends if row.attempt == attempt), None)
            if row is None or row.cls not in _CLASSES:
                return None
            subject = Subject(
                token_id=str(row.token_id),
                tool=str(row.tool),
                instance="",
                action_class=ActionClass(row.cls),
                attempt=attempt,
            )
            return self._breaker(rows, settings, subject) or self._cooldown(
                rows, settings, subject, str(row.target_ref)
            )

        return self._ask(judge)

    def apart(self, subject: Subject) -> Refusal | None:
        """Whether a request of ``subject`` comes too soon after another of the same thing, and
        nothing else of the limits. It counts nothing."""
        return self._ask(lambda rows, settings: self._too_soon(subject))

    def not_sent(self, attempt: str) -> None:
        """The request of ``attempt`` did not leave: it holds nothing back."""
        try:
            with self._db.transaction() as conn:
                conn.execute("DELETE FROM writes_apart WHERE attempt = ?", (attempt,))
        except DatabaseError:
            _log.exception("a wait after a request that was not sent stays")

    def observe(self) -> None:
        """Read what the journal holds now into memory. Called after an outcome is recorded, so
        that a clock set forward before the next call does not lose it."""
        self._ask(lambda rows, settings: None)

    # --- inside --------------------------------------------------------------------------------

    def _ask(self, judge: Callable[[list[_Aged], LimitSettings], Refusal | None]) -> Refusal | None:
        settings = self._read_settings()
        try:
            # The lock first: a snapshot taken before it could be older than what was read.
            with self._lock, self._db.reading() as conn:
                return _marked(judge(self._rows(conn), settings), settings)
        except _Unknown as unknown:
            return _marked(Refusal(unknown.limit), settings)
        except DatabaseError:
            _log.exception("the limits were not read")
            return _marked(Refusal(Limit.UNREADABLE), settings)

    def _allow_send(self, conn: sqlite3.Connection, subject: Subject) -> Refusal | None:
        settings = self._read_settings()
        with self._lock:
            try:
                rows = self._rows(conn)
            except _Unknown as unknown:
                return _marked(Refusal(unknown.limit), settings)
            except sqlite3.Error:
                _log.exception("the limits were not read")
                return _marked(Refusal(Limit.UNREADABLE), settings)
            if not subject.attempt or not subject.identity:
                return _marked(Refusal(Limit.CALL), settings)
            refusal = self._open_question(subject) if subject.unasked else None
            refusal = refusal or self._judge(rows, settings, subject)
            if refusal is None:
                self._sent[subject.attempt] = self._provisional(subject, "sending")
                self._mark(conn, subject)
                # For a send with no question: a later call for one of its things waits too.
                self.remember(subject)
            return _marked(refusal, settings)

    def _mark(self, conn: sqlite3.Connection, subject: Subject) -> None:
        """In the transaction of the ``sending`` row, so that of two calls one sees the other."""
        wall, mono = self._wall(), self._monotonic()
        # One row for each thing ever sent, and none is removed by age: a clock set forward must
        # not drop one that is fresh.
        for reference, _ in subject.apart:
            conn.execute(
                "INSERT OR REPLACE INTO writes_apart (ref, attempt, sent_at) VALUES (?, ?, ?)",
                (reference, subject.attempt, wall),
            )
            self._marked[reference] = (wall, mono)

    def _too_soon(self, subject: Subject) -> Refusal | None:
        """As :meth:`_rows` last read it. The age is the smaller of the two clocks', and a time
        left is told only where they agree. Of several things too soon the longest wait is told,
        and none where one of theirs cannot be, so that the next refusal tells no longer one."""
        early: list[tuple[float | None, str]] = []
        for reference, name in subject.apart:
            sent_at = self._marks.get(reference)
            if sent_at is None:
                continue
            walled = self._wall() - sent_at
            here = self._marked.get(reference)
            if here is not None and here[0] == sent_at:
                kept = self._monotonic() - here[1]
                agree = abs(walled - kept) <= CLOCKS_AGREE
            else:
                kept, agree = walled, walled >= -CLOCKS_AGREE
            age = max(0.0, min(walled, kept))
            if age < subject.apart_seconds:
                early.append((subject.apart_seconds - age if agree else None, name))
        if not early:
            return None
        left, name = max(early, key=lambda one: math.inf if one[0] is None else one[0])
        said = subject.apart_words
        words = f"{name}: {said}" if subject.sends > 1 else said
        return Refusal(Limit.APART, left, words=words)

    def _release(self, attempt: str) -> None:
        try:
            # The write lock: a commit still under way ends before the journal is asked.
            with self._db.transaction() as conn:
                found = conn.execute(
                    "SELECT 1 FROM journal WHERE attempt = ? AND event = 'sending'", (attempt,)
                ).fetchone()
                if found is None:
                    with self._lock:
                        self._sent.pop(attempt, None)
        except DatabaseError:
            _log.exception("a place under the limits was not given back")

    def _read_settings(self) -> LimitSettings:
        try:
            settings = self._settings()
        except Exception:  # noqa: BLE001 - settings that cannot be read allow nothing
            _log.exception("the limits' settings were not read")
            return LimitSettings.strictest("limits: cannot be read")
        if not isinstance(settings, LimitSettings):
            return LimitSettings.strictest("limits: cannot be read")
        return settings

    def _provisional(self, subject: Subject, event: str) -> _Seen:
        target = None
        if subject.identity:
            target = target_reference(subject.instance, subject.identity)
        row = _Row(
            None,
            self._wall(),
            subject.attempt,
            event,
            None,
            subject.token_id,
            subject.tool,
            subject.action_class.value,
            target,
            None,
        )
        return _Seen(row, self._monotonic())

    def _continues(self, conn: sqlite3.Connection, seen: tuple[int, str]) -> bool:
        """Whether the journal still holds the row once read as its newest, or removed it with
        age."""
        number, mac = seen
        found = conn.execute("SELECT mac FROM journal WHERE id = ?", (number,)).fetchone()
        if found is not None:
            return bool(found[0] == mac)
        anchor = conn.execute("SELECT through_id, hash FROM journal_anchor WHERE id = 1").fetchone()
        if anchor is None:
            return False
        return bool(number < anchor[0] or (number == anchor[0] and mac == anchor[1]))

    def _current(self, conn: sqlite3.Connection, rows: list[_Row]) -> None:
        """Hold the memory against what was just read. Raises _Unknown for a journal that went
        back with no acknowledged restore."""
        restores = {row.attempt for row in rows if row.event == "restore_ack"}
        if restores - self._restores:
            # What is in memory is of the journal before the restore, whose ids are used again.
            self._restores |= restores
            self._seen.clear()
            self._sent.clear()
            self._top = None
        elif self._top is not None and not self._continues(conn, self._top):
            raise _Unknown(Limit.REWOUND)
        for row in rows:
            known = self._seen.get(int(str(row.id)))
            if known is not None and known.row.attempt != row.attempt:
                raise _Unknown(Limit.REWOUND)
        top = conn.execute("SELECT id, mac FROM journal ORDER BY id DESC LIMIT 1").fetchone()
        self._top = None if top is None else (int(top[0]), str(top[1]))

    def _rows(self, conn: sqlite3.Connection) -> list[_Aged]:
        """The rows that may count, each with its age: the smaller of the wall clock's and the
        monotonic clock's. Raises _Unknown where they cannot be told."""
        wall, mono = self._wall(), self._monotonic()
        if not (math.isfinite(wall) and math.isfinite(mono)):
            raise _Unknown(Limit.CLOCK)
        walled: dict[int, float] = {}
        rows = [_Row(*found) for found in conn.execute(_SELECT, (wall - _HORIZON,))]
        self._current(conn, rows)
        self._marks = dict(conn.execute("SELECT ref, sent_at FROM writes_apart"))
        # The newest acknowledged restore of the rows just read, never one only remembered.
        restored = max((int(str(row.id)) for row in rows if row.event == "restore_ack"), default=0)
        for row in rows:
            number = int(str(row.id))
            when = row.time
            walled[number] = max(0.0, wall - when) if isinstance(when, float) else 0.0
            known = self._seen.get(number)
            if known is None:
                since = mono - walled[number]
                if row.event == "sending" and row.attempt in self._sent:
                    since = self._sent.pop(row.attempt).since
                self._seen[number] = _Seen(row, since)
        aged: list[_Aged] = []
        for number, seen in list(self._seen.items()):
            age = mono - seen.since
            if age >= _HORIZON:
                del self._seen[number]
                continue
            aged.append(_Aged(min(age, walled.get(number, age)), seen.row, number < restored))
        for attempt, seen in list(self._sent.items()):
            age = mono - seen.since
            if age >= _HORIZON:
                del self._sent[attempt]
                continue
            when = seen.row.time
            if isinstance(when, float):
                age = min(age, max(0.0, wall - when))
            aged.append(_Aged(age, seen.row))
        for attempt, seen in list(self._asked.items()):
            if mono - seen.since >= HOUR:
                del self._asked[attempt]
        return aged

    def _disk(self) -> Refusal | None:
        """Every change is written to the journal first, so none starts on a full disk."""
        try:
            free = self._disk_free(self._db.path.parent)
        except OSError:
            free = 0
        if free >= LOW_FREE_BYTES:
            self._health.clear(HEALTH_DISK)
        if free >= MIN_FREE_BYTES:
            return None
        self._health.set(HEALTH_DISK, Severity.ERROR, _DISK_FULL)
        return Refusal(Limit.DISK)

    @staticmethod
    def _restored(rows: Iterable[_Aged], window: float) -> float | None:
        """Seconds left of ``window`` since a restored backup was acknowledged, or None."""
        ages = [one.age for one in rows if one.row.event == "restore_ack" and one.age < window]
        return window - min(ages) if ages else None

    def _judge(
        self, rows: list[_Aged], settings: LimitSettings, subject: Subject
    ) -> Refusal | None:
        """The wait after the same thing, the caps of the class, the tool's pause and the
        target's."""
        if (early := self._too_soon(subject)) is not None:
            return early
        caps = settings.caps[subject.action_class]
        # First: a call of several that no wait can make fit is told so, never a time.
        set_caps = [
            (limit, cap)
            for limit, cap in ((Limit.HOURLY, caps.per_hour), (Limit.DAILY, caps.per_day))
            if cap is not None
        ]
        if subject.sends > 1 and set_caps:
            limit, least = min(set_caps, key=lambda one: one[1])
            if subject.sends > least:
                return Refusal(limit, fits=min(least, settings.bulk_max))
        hold = _caps_hold(caps)
        restored = None if hold is None else self._restored(rows, hold)
        sent = [
            one.age
            for one in rows
            if one.row.event == "sending"
            and not one.before_restore
            and _same(one.row.token_id, subject.token_id)
            and _same_class(one.row.cls, subject.action_class)
        ]
        # The longer window first: its refusal is the one that lasts.
        for limit, cap, window in (
            (Limit.DAILY, caps.per_day, DAY),
            (Limit.HOURLY, caps.per_hour, HOUR),
        ):
            if cap is None:
                continue
            if restored is not None:
                return Refusal(Limit.RESTORED, restored)
            ages = [age for age in sent if age < window]
            if len(ages) + subject.sends > cap:
                return Refusal(limit, _free_in(ages, cap - subject.sends + 1, window))
        return self._breaker(rows, settings, subject) or self._cooldown(rows, settings, subject)

    def _cooldown(
        self,
        rows: list[_Aged],
        settings: LimitSettings,
        subject: Subject,
        target: str | None = None,
    ) -> Refusal | None:
        """``target`` is the row's reference, for a caller that has no identity to make it of."""
        window = _cooldown_hold(settings)
        if window is None or not (subject.identity or target):
            return None
        restored = self._restored(rows, window)
        if restored is not None:
            return Refusal(Limit.RESTORED, restored)
        target = target or target_reference(subject.instance, subject.identity)
        # Any thing of this change against any thing of an earlier one.
        mine = {target} | subject.references
        stopped = {one.row.attempt for one in rows if _nothing_tried(one.row)}
        recent = [
            one
            for one in rows
            if one.age < window
            and one.row.attempt not in stopped
            and _starts_cooldown(one.row)
            and _same_class(one.row.cls, subject.action_class)
            and (
                any(_may_be_target(one.row.target_ref, name) for name in mine)
                or not mine.isdisjoint(self._remembered(one.row.attempt))
            )
        ]
        found: list[tuple[float, object, str | None]] = []
        if recent:
            youngest = min(recent, key=lambda one: one.age)
            # A row whose target cannot be told may be of another: nothing is said of this one.
            known = youngest.row.target_ref in mine or not mine.isdisjoint(
                self._remembered(youngest.row.attempt)
            )
            why = _why_cooled(youngest) if known else None
            found.append((youngest.age, youngest.row.token_id, why))
        if subject.unasked:
            found.extend(self._held_for(subject, mine, window))
        if not found:
            return None
        age, token_id, why = min(found, key=lambda one: one[0])
        if token_id != subject.token_id:
            return Refusal(Limit.COOLDOWN)
        return Refusal(Limit.COOLDOWN, window - age, why=why)

    def _held_for(
        self, subject: Subject, mine: set[str], window: float
    ) -> list[tuple[float, object, str | None]]:
        """The holds of :meth:`unasked` and :meth:`together` on any of ``mine`` or of the items
        asked for, as the rows of a pause are told."""
        now = self._monotonic()
        with self._memory:
            held = list(self._held.items())
            # One that is going on counts in full.
            held += [
                ((one.cls, one.token_id, reference), (now, one.why))
                for one in self._coming.values()
                for reference in one.asked
            ]
        found: list[tuple[float, object, str | None]] = [
            (now - at, token_id, why)
            for (cls, token_id, reference), (at, why) in held
            if now - at < window
            and cls == subject.action_class.value
            and (reference in mine or reference in subject.asked)
        ]
        with self._memory:
            full = self._full.get((subject.action_class.value, subject.token_id))
        if full is not None and now - full[0] < window:
            found.append((now - full[0], subject.token_id, full[1]))
        return found

    def _breaker(
        self, rows: list[_Aged], settings: LimitSettings, subject: Subject
    ) -> Refusal | None:
        pause = _pause_hold(settings)
        if pause is None:
            return None
        restored = self._restored(rows, pause)
        if restored is not None:
            return Refusal(Limit.RESTORED, restored)
        of_tool = [one for one in rows if _same(one.row.tool, subject.tool)]
        ends: list[float] = []
        own = True
        for counts, threshold in (
            (_is_failure, FAILURES),
            (_is_decline, DECLINES),
            (_is_unanswered, UNANSWERED),
        ):
            # Once for each attempt, by the row recorded first, so that a row added later
            # never moves it in time. By id, not by age: a clock set back can mislead ages.
            once: dict[str, _Aged] = {}
            counted = [one for one in of_tool if counts(one.row)]
            for one in sorted(counted, key=lambda one: one.row.id or 0, reverse=True):
                once[one.row.attempt] = one
            group = sorted(once.values(), key=lambda one: one.age)
            for newest in range(len(group) - threshold + 1):
                together = group[newest : newest + threshold]
                first, last = together[0], together[-1]
                if first.age < pause and last.age - first.age <= HOUR:
                    ends.append(pause - first.age)
                    own = own and all(one.row.token_id == subject.token_id for one in together)
                    break
        if not ends:
            return None
        return Refusal(Limit.BREAKER, max(ends) if own else None)

    def _prompts(self, rows: list[_Aged], token_id: str) -> dict[str, float]:
        """The attempts for which this token had a person asked, each with its youngest age."""
        now = self._monotonic()
        asked: dict[str, float] = {}
        for attempt, seen in self._asked.items():
            if seen.row.token_id == token_id:
                asked[attempt] = now - seen.since
        for one in rows:
            if one.row.event == "asked" and _same(one.row.token_id, token_id):
                attempt = one.row.attempt
                asked[attempt] = min(one.age, asked.get(attempt, one.age))
        return asked


def _is_failure(row: _Row) -> bool:
    if row.event in ("settled", "reconciled"):
        return row.outcome in ("failed", "drift") and not _nothing_tried(row)
    return row.event == "refused" and row.reason not in _NOT_A_FAILURE | _QUIET


def _nothing_tried(row: _Row) -> bool:
    """The end of a change that was stopped before its request by the time limit of the main
    switch, or because one of several was no longer as it was asked about: nothing was tried, so
    it pauses neither the target nor the tool."""
    if row.event != "settled" or row.outcome != "failed":
        return False
    parts = str(row.detail).split("; ")
    return parts[0] == NOT_SENT_AT_LIMIT or (
        parts[0].startswith("not sent: ") and NOTHING_TRIED in parts[1:]
    )


def _is_decline(row: _Row) -> bool:
    return row.event == "declined"


def _ended_by_the_server(row: _Row) -> bool:
    return row.event == "cancelled" and row.reason == SERVER_STOPPED


def _is_unanswered(row: _Row) -> bool:
    if _ended_by_the_server(row):
        return False
    if row.event in ("cancelled", "timed_out"):
        return True
    return row.event == "refused" and row.reason == Reason.PROMPT_FATIGUE.value


def _starts_cooldown(row: _Row) -> bool:
    if _ended_by_the_server(row):
        return False
    if row.event in ("sending", "declined", "cancelled", "timed_out"):
        return True
    return row.event == "refused" and row.reason not in _NO_COOLDOWN | _QUIET


_QUESTION_ENDS: Final = MappingProxyType(
    {
        "declined": "the last question about it ended in a no",
        "cancelled": "the last question about it was cancelled",
        "timed_out": "the last question about it was not answered",
        "refused": "the last try was refused",
    }
)


def _why_cooled(one: _Aged) -> str | None:
    """What the row that paused a target was, for the caller whose own row it is."""
    if one.row.event != "sending":
        return _QUESTION_ENDS.get(one.row.event)
    # "Tried": the row stands for a change that was made, refused by the app or never known.
    minutes = int(one.age // 60)
    if minutes < 1:
        ago = "less than a minute ago"
    else:
        ago = f"{minutes} minute{'' if minutes == 1 else 's'} ago"
    return f"a change to it was tried {ago}"


def _may_be_target(stored: object, target: str) -> bool:
    return not isinstance(stored, str) or "[" in stored or stored == target

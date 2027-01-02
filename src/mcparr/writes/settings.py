"""The ``writes`` section of ``config.yaml``: what the owner switches on for changes.

The section is absent by default, and then nothing is on. :func:`resolve` is the one reader of it,
and fails to the strict side: a value that cannot be read, or a key this build does not know,
never switches anything on, and is named in :attr:`WriteSettings.problems`. Where it restricts
(who confirms, protected tags, containers that may be restarted) the stricter choice is taken
instead. The one setting that loosens is ``model`` under ``confirmers``, and only for an action
whose spec lets the owner delegate it. For an action marked ``at_once`` it means that nobody is
asked, which the limits can still take back (:func:`~mcparr.writes.limits.held_back`).

An action is on for an instance only if every one of these says so: ``writes.enabled``, the
instance's switch for the action's class, and the instance's switch for the action by its own
name. Nothing else switches one on: not ``tools.default``, not a wildcard, and not the class
switch alone, so an action that a later release adds stays off.

``writes.enabled_until`` limits the main switch in time: a UTC time at which changes turn off, the
other switches left as they are. Whether it has passed is asked of the clock each time the switch is
read (:attr:`WriteSettings.enabled`), and an end once seen stays ended for this process, so a clock
set back does not switch changes on again. A quoted time that cannot be read keeps changes off. An
impossible one without quotes (30 February, 24:00) is a YAML mistake: the whole file is refused
before this reader sees it, as with any other.

Nothing :func:`resolve` reads stops a start (PRD rule R6). A ``model`` confirmer for an action that
cannot be delegated, a destructive one included, leaves the person to confirm, and a restart target
that is the instance's own proxy is never restarted. Both are named as problems.
"""

from __future__ import annotations

import calendar
import copy
import hashlib
import re
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from typing import Final, cast

from mcparr.config import Instance, is_name, proxy_hosts
from mcparr.safety.masker import ignorable
from mcparr.writes.classes import PERSON_EFFECTS, ActionClass, Confirmer
from mcparr.writes.journal import MAX_RETENTION_DAYS, MIN_RETENTION_DAYS, RETENTION_DAYS
from mcparr.writes.spec import ActionSpec, Plan, PlanRefused, person_effects, person_reasons

# The person settings and a preview's life. writes/elicit.py and writes/token.py hold the same
# bounds and refuse a value outside them, so only a value inside them is handed on.
PREVIEW_MINUTES: Final = 5
MIN_PREVIEW_MINUTES: Final = 1
MAX_PREVIEW_MINUTES: Final = 30
# For a handshake-era client alone: it is how long the call waits. On 2026-07-28 no call waits, and
# a question lives as long as its preview, at least four minutes, whatever this says.
ELICIT_SECONDS: Final = 90
MIN_ELICIT_SECONDS: Final = 10
MAX_ELICIT_SECONDS: Final = 300
MIN_PERSON_MS: Final = 1500
# The least that can be set: the part that asks a person takes no lower floor.
LEAST_PERSON_MS: Final = 500
MAX_PERSON_MS: Final = 600_000

# The sections keyed by an instance's name: an entry goes with its instance.
INSTANCE_SECTIONS: Final = ("instances", "docker", "acting_user", "notify_confirm")
# In the record, which instance a name stood for when its entry was recorded.
TARGET_KEY: Final = "writes.instance_is."

# How long the main switch can be turned on for from the page, in seconds: 1, 4 and 24 hours.
DURATIONS: Final = (3600, 14400, 86400)
UNTIL_KEY: Final = "enabled_until"
# What the record holds for the main switch once its time has run out.
ENDED_VALUE: Final = "off at its time limit"
# The refusal of a change after that.
ENDED_AT_LIMIT: Final = (
    "Allow changes turned off at its time limit. Turn it on again under Settings, Changes."
)
# What the journal says of a change that the end stopped between its row ``sending`` and its
# request. No pause starts on it.
NOT_SENT_AT_LIMIT: Final = f"not sent: {ENDED_AT_LIMIT.removesuffix('.')}"
# Beside why one request of a change was left out: it is no longer as it was asked about, so
# nothing was tried. It is no failure, and no pause starts on it.
NOTHING_TRIED: Final = "nothing was tried"
_UTC_TIME: Final = re.compile(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(\.\d{1,6})?(Z|\+00:00)")
# The end times this process has seen pass, and how many it has seen.
_ENDED: set[float] = set()
_ENDS_SEEN: list[float] = []

_ACTION_NAME: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")
_CONTAINER: Final = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}")
_MAX_LISTED: Final = 200
_MAX_TEXT: Final = 100
TAG_LISTS: Final = ("allowed", "protected")
RESTART_LISTS: Final = ("restartable", "safe_to_bounce", "essential")
# Beside them under writes.docker.<d>: a container's name to the instance of its media server.
MEDIA_KEY: Final = "media_servers"
MEDIA_KINDS: Final = ("plex", "jellyfin", "emby")
_CLASSES: Final = {cls.value: cls for cls in ActionClass}
_TOP: Final = frozenset(
    {
        "enabled",
        UNTIL_KEY,
        "instances",
        "limits",
        "confirmers",
        "tags",
        "docker",
        "journal_retention_days",
        "acting_user",
        "notify_confirm",
        "person_clients",
    }
)
# The limits themselves are read by the code that counts them, which takes the strictest value for
# one it cannot read. Named here so that an unknown key is told and a change is recorded.
_CAP_KEYS: Final = ("per_hour", "per_day")
_LIMIT_KEYS: Final = (
    "preview_per_hour",
    "prompt_per_hour",
    "cooldown_minutes",
    "pause_minutes",
    "bulk_max",
)
_PERSON_KEYS: Final = ("preview_minutes", "elicit_seconds", "min_person_ms")

type PolicyValue = bool | int | str | list[str]
type Policy = dict[str, PolicyValue]


def _clock() -> float:
    """The wall clock, read where a decision is made."""
    return time.time()


def _has_ended(until: float) -> bool:
    """Whether ``until`` has passed, now or at any earlier look of this process."""
    if until in _ENDED:
        return True
    if _clock() < until:
        return False
    _ENDED.add(until)
    _ENDS_SEEN.append(until)
    return True


def ends_seen() -> int:
    """How many time limits this process has seen run out: a preview that saw fewer than there
    are now was made before the switch turned off."""
    return len(_ENDS_SEEN)


def new_end(seconds: int) -> str:
    """The end of a time limit of ``seconds`` from now, as ``writes.enabled_until`` holds it: what
    a save writes. A new save starts a new limit, whatever ended before."""
    end = datetime.fromtimestamp(int(_clock()) + seconds, UTC)
    _ENDED.discard(end.timestamp())
    return end.strftime("%Y-%m-%dT%H:%M:%SZ")


def _utc_time(value: object) -> float | None:
    """``value`` as a Unix time, or None where it is not a time that says it is in UTC. YAML
    reads an unquoted time as a time, a quoted one as text."""
    if isinstance(value, str):
        if not _UTC_TIME.fullmatch(value):
            return None
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime) or value.utcoffset() != timedelta(0):
        return None
    try:
        # Whole seconds, counted as an integer: as a float, the last fraction of 9999 rounds up
        # to the year 10000, which nothing can show.
        until = float(calendar.timegm(value.utctimetuple()))
        shown_time(until)
    except (ValueError, OverflowError, OSError):
        return None
    return until


def shown_time(until: float) -> str:
    """``until`` as a person reads it."""
    # Not strftime, which does not give every year four digits on every system.
    shown = datetime.fromtimestamp(until, UTC).replace(tzinfo=None)
    return f"{shown.isoformat(sep=' ')} UTC"


@dataclass(frozen=True)
class InstanceSwitches:
    """What is switched on for one instance."""

    classes: frozenset[ActionClass] = frozenset()
    actions: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Tags:
    """``protected`` is None where it cannot be read: then every tag is protected."""

    allowed: frozenset[str] = frozenset()
    protected: frozenset[str] | None = frozenset()
    # Of what cannot be read: its place in config.yaml, and the name at fault, as it can be seen.
    faults: tuple[tuple[str, str | None], ...] = field(default=(), compare=False)


# The refusal of a tag that the owner does not allow, one text for every app's change of tags.
TAG_NOT_ALLOWED: Final = (
    "MCParr changes only the tags its owner allows in Settings, Changes (or writes.tags.allowed "
    "in config.yaml), and one of these is not there."
)


def unread_tags(settings: Tags, wanted: str) -> PlanRefused:
    """The refusal where a tag list cannot be read: which one, and the name at fault where one
    is."""
    place, name = next(
        (fault for fault in settings.faults if fault[0] in (wanted, "writes.tags")),
        (wanted, None),
    )
    return PlanRefused(
        "tags_unread",
        f"MCParr cannot read {place}, so no tag is changed. Its owner can see why under "
        "Settings, Changes, or in config.yaml.",
        names=() if name is None else (name,),
    )


@dataclass(frozen=True)
class Restarts:
    """The containers of one Docker instance. ``restartable`` never holds an essential one, and
    ``safe_to_bounce`` is part of it."""

    restartable: frozenset[str] = frozenset()
    safe_to_bounce: frozenset[str] = frozenset()
    essential: frozenset[str] = frozenset()
    # ``media_servers`` as written: a container to the name of its media server's instance, or
    # None. A container that has a key is tied, whatever the value; one with no key is not.
    media: Mapping[str, str | None] = field(default_factory=dict)
    # As :attr:`Tags.faults`: where this is not empty, the lists were not read and hold nothing.
    faults: tuple[tuple[str, str | None], ...] = field(default=(), compare=False)


def _empty() -> Mapping[str, object]:
    return MappingProxyType({})


@dataclass(frozen=True, kw_only=True)
class WriteSettings:
    """The settings of changes as they are in force. The default is what an installation without
    the section has: nothing on."""

    # ``writes.enabled`` as written, and the time it turns off, None where it has no limit.
    # Whether changes are on now is :attr:`enabled`.
    switch_on: bool = False
    until: float | None = None
    instances: Mapping[str, InstanceSwitches] = field(default_factory=dict)
    # Actions that a person confirms by the owner's choice.
    person_actions: frozenset[str] = frozenset()
    # Actions that the owner gave to the assistant: only ones whose spec allows it.
    model_actions: frozenset[str] = frozenset()
    # True where the confirmers cannot be read: then a person confirms every action.
    all_person: bool = False
    tags: Tags = Tags()
    docker: Mapping[str, Restarts] = field(default_factory=dict)
    acting_user: Mapping[str, int] = field(default_factory=dict)
    # The instances whose owner lets the model confirm a request that notifies.
    notify_model: frozenset[str] = frozenset()
    preview_minutes: int = PREVIEW_MINUTES
    elicit_seconds: int = ELICIT_SECONDS
    min_person_ms: int = MIN_PERSON_MS
    person_clients: frozenset[str] = frozenset()
    journal_retention_days: int = RETENTION_DAYS
    # The ``limits`` section as written (a copy), for the code that counts.
    limits: object = None
    problems: tuple[str, ...] = ()
    # Each configured instance's app and a digest of its address.
    targets: Mapping[str, str] = field(default_factory=dict)

    @property
    def ended(self) -> bool:
        """Whether the main switch has turned off at its time limit."""
        return self.switch_on and self.until is not None and _has_ended(self.until)

    @property
    def seconds_left(self) -> int | None:
        """The whole seconds until the main switch turns off, 0 once it has; None where it is
        off as written or has no limit."""
        if not self.switch_on or self.until is None:
            return None
        return 0 if self.ended else int(self.until - _clock())

    @property
    def enabled(self) -> bool:
        """Whether the main switch is in force now, by the clock."""
        return self.switch_on and not self.ended

    @property
    def wants_changes(self) -> bool:
        """Whether anything is switched on: the main switch, and an instance with a class and an
        action."""
        return self.enabled and any(s.classes and s.actions for s in self.instances.values())

    def on(self, action: ActionSpec, instance: Instance) -> bool:
        """Whether ``action`` is switched on for ``instance``."""
        switches = self.instances.get(instance.name)
        return (
            self.enabled is True
            and instance.enabled
            and instance.kind == action.service
            and switches is not None
            and action.cls in switches.classes
            and action.name in switches.actions
        )

    def instances_on(self, action: ActionSpec, instances: Iterable[Instance]) -> list[str]:
        return [instance.name for instance in instances if self.on(action, instance)]

    def confirmer(self, action: ActionSpec, plan: Plan | None = None) -> Confirmer:
        """Who confirms ``action`` here: a person where ``plan`` gives a reason, which nothing
        below lifts, or an effect of the action or the owner says so, then the assistant where
        the owner delegated it, else what the action says. Without a ``plan``, who confirms a
        change of the action that gives no reason."""
        if plan is not None and person_reasons(action, plan):
            return Confirmer.PERSON
        if person_effects(action) or self.all_person or action.name in self.person_actions:
            return Confirmer.PERSON
        if action.owner_may_delegate and action.name in self.model_actions:
            return Confirmer.MODEL
        return action.confirmed_by

    def policy(self) -> Policy:
        """Everything in force that differs from the default, one value per setting: what a
        record of a change compares. Empty where there is no section."""
        found: Policy = {}
        if self.switch_on:
            found["writes.enabled"] = ENDED_VALUE if self.ended else True
            if self.until is not None:
                found[f"writes.{UNTIL_KEY}"] = shown_time(self.until)
        for name, switches in self.instances.items():
            for cls in switches.classes:
                found[f"writes.instances.{name}.{cls.value}"] = True
            for action in switches.actions:
                found[f"writes.instances.{name}.actions.{action}"] = True
        for action in self.person_actions:
            found[f"writes.confirmers.{action}"] = "person"
        if self.all_person:
            found["writes.confirmers"] = "person for every action"
        else:
            for action in self.model_actions:
                found[f"writes.confirmers.{action}"] = "model"
        if self.tags.allowed:
            found["writes.tags.allowed"] = sorted(self.tags.allowed)
        if self.tags.protected is None:
            found["writes.tags.protected"] = "every tag"
        elif self.tags.protected:
            found["writes.tags.protected"] = sorted(self.tags.protected)
        for name, restarts in self.docker.items():
            for key in ("restartable", "safe_to_bounce", "essential"):
                if containers := getattr(restarts, key):
                    found[f"writes.docker.{name}.{key}"] = sorted(containers)
            for container, tied in restarts.media.items():
                server = tied if tied is not None and is_name(tied) else "no instance"
                found[f"writes.docker.{name}.{MEDIA_KEY}.{container}"] = server
        for name, user in self.acting_user.items():
            found[f"writes.acting_user.{name}"] = user
        for name in self.notify_model:
            found[f"writes.notify_confirm.{name}"] = "model"
        if self.person_clients:
            found["writes.person_clients"] = sorted(self.person_clients)
        for key, value, default in (
            ("limits.preview_minutes", self.preview_minutes, PREVIEW_MINUTES),
            ("limits.elicit_seconds", self.elicit_seconds, ELICIT_SECONDS),
            ("limits.min_person_ms", self.min_person_ms, MIN_PERSON_MS),
            ("journal_retention_days", self.journal_retention_days, RETENTION_DAYS),
        ):
            if value != default:
                found[f"writes.{key}"] = value
        _limit_policy(self.limits, found)
        # An entry is for the instance it was recorded for: the same name on another app or
        # address is a change, recorded before anything is on for it.
        named = {name for name, s in self.instances.items() if s.classes or s.actions}
        named |= {name for name, r in self.docker.items() if r != Restarts()}
        named |= set(self.acting_user) | self.notify_model
        # The media server a container is tied to: a changed address is recorded too.
        named |= {tied for r in self.docker.values() for tied in r.media.values() if tied}
        for name in named & set(self.targets):
            found[f"{TARGET_KEY}{name}"] = self.targets[name]
        return found


def _target(instance: Instance) -> str:
    address = hashlib.sha256((instance.url or "").encode("utf-8", "replace")).hexdigest()
    return f"{instance.kind} {address[:12]}"


def _retie(docker: object, name: str, to: str | None) -> bool:
    """Change each tie to the media server ``name`` into one to ``to``. A tie is never removed:
    with None the container stays tied, to nothing, and is not restarted."""
    changed = False
    for entry in docker.values() if isinstance(docker, dict) else ():
        ties = entry.get(MEDIA_KEY) if isinstance(entry, dict) else None
        if not isinstance(ties, dict):
            continue
        for container, tied in list(ties.items()):
            if tied == name:
                ties[container] = to
                changed = True
    return changed


def drop_instance(section: object, name: str, *, renamed_to: str | None = None) -> object:
    """``section`` without what it holds for the instance ``name``: what a delete or a rename
    writes, so that another instance of that name inherits no opt-in. A container tied to it as
    its media server stays tied: to ``renamed_to``, which only restricts, or to nothing. None
    where nothing is left."""
    if not isinstance(section, Mapping):
        return section
    kept = copy.deepcopy(dict(section))
    removed = False
    for key in INSTANCE_SECTIONS:
        entries = kept.get(key)
        if isinstance(entries, dict) and name in entries:
            del entries[name]
            removed = True
            if not entries:
                del kept[key]
    if _retie(kept.get("docker"), name, renamed_to):
        removed = True
    if not removed:
        return section
    return kept or None


def _scalar(value: object) -> PolicyValue:
    if type(value) in (bool, int) and _short(value):
        return value  # type: ignore[return-value]
    if isinstance(value, str) and len(value) <= 16:
        return value
    return "cannot be read"


def _limit_policy(limits: object, found: Policy) -> None:
    if limits is None:
        return
    if not isinstance(limits, Mapping):
        found["writes.limits"] = "cannot be read"
        return
    for cls in _CLASSES:
        if cls not in limits:
            continue
        caps = limits[cls]
        if not isinstance(caps, Mapping) or set(caps) - set(_CAP_KEYS):
            found[f"writes.limits.{cls}"] = "cannot be read"
            continue
        for key in _CAP_KEYS:
            if key in caps:
                found[f"writes.limits.{cls}.{key}"] = _scalar(caps[key])
    for key in _LIMIT_KEYS:
        if key in limits:
            found[f"writes.limits.{key}"] = _scalar(limits[key])


def visible(name: str) -> str:
    """``name`` with each character that does not show written as its code, so that a person who
    reads it can find it."""
    return "".join(
        c
        if c.isprintable() and not ignorable(c)
        else f"\\u{ord(c):04X}"
        if ord(c) <= 0xFFFF
        else f"\\U{ord(c):08X}"
        for c in name
    )


def _bad_name(value: object, *, containers: bool = False) -> str | None:
    """The first name of a list that cannot be read, as it can be seen, or None where the fault
    is not one name's."""
    for name in value if isinstance(value, list) else []:
        if isinstance(name, str) and name and name_list_fault([name], containers=containers):
            return visible(name)
    return None


def name_list_fault(value: object, *, containers: bool) -> str | None:
    """Why ``value``, a list of tags or of containers, cannot be read, or None where it can."""
    if value is None:
        return None
    if not isinstance(value, list):
        return "not a list of names"
    if len(value) > _MAX_LISTED:
        return f"more than {_MAX_LISTED} names"
    for name in value:
        if not isinstance(name, str) or not name:
            return "a name is empty or not text"
        if len(name) > _MAX_TEXT:
            return f"a name is longer than {_MAX_TEXT} characters"
        # A name is compared as written, so one that looks like another is not taken: what a
        # reader of the file or the page sees is what is compared.
        if name.isprintable() and name != name.strip():
            return f"'{visible(name)}' has a space at its start or end"
        hidden = next(
            (at for at, c in enumerate(name, 1) if not c.isprintable() or ignorable(c)), None
        )
        if hidden is not None:
            return (
                f"'{visible(name)}' has a hidden character, U+{ord(name[hidden - 1]):04X}, "
                f"at position {hidden}"
            )
        if containers and not _CONTAINER.fullmatch(name):
            return (
                f"{_shown(name)} is not a container name: use letters, digits, _ . and -, "
                "starting with a letter or digit"
            )
    return None


def media_fault(value: object) -> str | None:
    """Why ``value``, a ``media_servers`` mapping, cannot be read, or None where it can. Which
    instance a value names is not asked here."""
    if value is None:
        return None
    if not isinstance(value, Mapping):
        return "not container names, each with an instance's name"
    if fault := name_list_fault(list(value), containers=True):
        return fault
    if any(tied is not None and not isinstance(tied, str) for tied in value.values()):
        return "a value is not an instance's name"
    return None


def lists_of(entry: object, keys: tuple[str, ...]) -> dict[str, list[str]] | None:
    """The lists of ``writes.tags`` (``TAG_LISTS``) or of one instance under ``writes.docker``
    (``RESTART_LISTS``) as written, or None where the reader cannot read the whole of it: then
    every tag is protected, or nothing is restarted."""
    if entry is None:
        entry = {}
    containers = keys == RESTART_LISTS
    beside = {MEDIA_KEY} if containers else set()
    if not isinstance(entry, Mapping) or set(entry) - set(keys) - beside:
        return None
    if containers and media_fault(entry.get(MEDIA_KEY)) is not None:
        return None
    if any(name_list_fault(entry.get(key), containers=containers) for key in keys):
        return None
    return {key: list(entry.get(key) or []) for key in keys}


class _Reader:
    """Reads the parts of the section, noting what cannot be used."""

    def __init__(self) -> None:
        self.problems: list[str] = []

    def note(self, path: str, why: str) -> None:
        self.problems.append(f"{path}: {why}")

    def mapping(self, value: object, path: str) -> Mapping[object, object] | None:
        """``value`` as a mapping, an absent one as an empty mapping, or None."""
        if value is None:
            return {}
        if isinstance(value, Mapping):
            return value
        self.note(path, "not a set of named values")
        return None

    def flag(self, value: object, path: str) -> bool:
        if value is True or value is False:
            return value
        self.note(path, "not on or off, so it is off")
        return False

    def whole(self, value: object, path: str, low: int, high: int, instead: int) -> int:
        if type(value) is int and low <= value <= high:
            return value
        self.note(path, f"not a whole number from {low} to {high}, so {instead} is used")
        return instead

    def names(self, value: object, path: str, *, containers: bool = False) -> frozenset[str]:
        """A list of names; raises ValueError where it cannot be read as one."""
        if (fault := name_list_fault(value, containers=containers)) is not None:
            self.note(path, fault)
            raise ValueError(path)
        return frozenset(cast(list[str], value or []))

    def entries(self, value: object, path: str, known: set[str] | None) -> dict[str, object]:
        """A mapping keyed by instance name. An entry of an instance that is not configured is
        told of and left out."""
        found: dict[str, object] = {}
        for name, entry in (self.mapping(value, path) or {}).items():
            if not isinstance(name, str) or not is_name(name):
                self.note(path, "a key is not an instance's name")
            elif known is not None and name not in known:
                self.note(f"{path}.{name}", "no instance has this name")
            else:
                found[name] = entry
        return found

    def switches(
        self,
        name: str,
        entry: object,
        kind: str | None,
        actions: Mapping[str, ActionSpec] | None,
    ) -> InstanceSwitches:
        path = f"writes.instances.{name}"
        classes: set[ActionClass] = set()
        switched: set[str] = set()
        for key, value in (self.mapping(entry, path) or {}).items():
            if isinstance(key, str) and key in _CLASSES:
                if self.flag(value, f"{path}.{key}"):
                    classes.add(_CLASSES[key])
            elif key == "actions":
                for action, on in (self.mapping(value, f"{path}.actions") or {}).items():
                    if not isinstance(action, str) or not _ACTION_NAME.fullmatch(action):
                        self.note(f"{path}.actions", "a key is not an action's name")
                        continue
                    if actions is not None and (
                        action not in actions or actions[action].service != kind
                    ):
                        # Kept: the release that has it then finds the owner's choice.
                        self.note(f"{path}.actions.{action}", "no action of this app has this name")
                    if self.flag(on, f"{path}.actions.{action}"):
                        switched.add(action)
            else:
                self.note(path, f"unknown key {_shown(key)} is ignored")
        return InstanceSwitches(frozenset(classes), frozenset(switched))

    def confirmers(
        self, value: object, actions: Mapping[str, ActionSpec] | None
    ) -> tuple[frozenset[str], frozenset[str], bool]:
        """The actions a person is to confirm, those given to the assistant, and whether a
        person confirms every action."""
        entries = self.mapping(value, "writes.confirmers")
        if entries is None:
            return frozenset(), frozenset(), True
        person: set[str] = set()
        model: set[str] = set()
        everyone = False
        for action, who in entries.items():
            # A mistyped name could be the one the owner wants a person for, so then a person
            # confirms every action.
            named = isinstance(action, str) and _ACTION_NAME.fullmatch(action) is not None
            if not named or (actions is not None and action not in actions):
                self.note(
                    "writes.confirmers",
                    f"no action is named {_shown(action)}, so a person confirms every action: "
                    "correct the name or remove the entry",
                )
                everyone = True
                continue
            path = f"writes.confirmers.{action}"
            if who == "model":
                spec = None if actions is None else actions.get(str(action))
                if spec is None:
                    continue
                if spec.owner_may_delegate:
                    model.add(str(action))
                elif spec.confirmed_by is Confirmer.PERSON or spec.effects & PERSON_EFFECTS:
                    self.note(path, "a person confirms this action, whatever is set")
                continue
            if who != "person":
                self.note(path, "not model or person, so a person confirms")
            person.add(str(action))
        return frozenset(person), frozenset(model), everyone

    def tags(self, value: object) -> Tags:
        entry = self.mapping(value, "writes.tags")
        if entry is None or set(entry) - set(TAG_LISTS):
            if entry is not None:
                self.note("writes.tags", "an unknown key, so every tag is protected")
            return Tags(protected=None, faults=(("writes.tags", None),))
        read: dict[str, frozenset[str]] = {}
        faults: list[tuple[str, str | None]] = []
        for key in TAG_LISTS:
            path = f"writes.tags.{key}"
            try:
                read[key] = self.names(entry.get(key), path)
            except ValueError:
                faults.append((path, _bad_name(entry.get(key))))
        return Tags(read.get("allowed", frozenset()), read.get("protected"), tuple(faults))

    def restarts(
        self,
        name: str,
        entry: object,
        hosts: frozenset[str],
        kinds: Mapping[str, str] | None,
    ) -> Restarts:
        """``kinds`` maps each configured instance to its app, None where that is not asked."""
        path = f"writes.docker.{name}"
        found = self.mapping(entry, path)
        if found is None or set(found) - set(RESTART_LISTS) - {MEDIA_KEY}:
            if found is not None:
                self.note(path, "an unknown key, so nothing may be restarted")
            return Restarts(faults=((path, None),))
        read: list[frozenset[str]] = []
        faults: list[tuple[str, str | None]] = []
        for key in RESTART_LISTS:
            try:
                read.append(self.names(found.get(key), f"{path}.{key}", containers=True))
            except ValueError:
                faults.append((f"{path}.{key}", _bad_name(found.get(key), containers=True)))
        if (fault := media_fault(found.get(MEDIA_KEY))) is not None:
            self.note(f"{path}.{MEDIA_KEY}", fault)
            faults.append((f"{path}.{MEDIA_KEY}", None))
        if faults:
            return Restarts(faults=tuple(faults))
        restartable, safe, essential = read
        for key, listed in (("restartable", restartable), ("safe_to_bounce", safe)):
            if any(c.casefold() in hosts for c in listed):
                self.note(f"{path}.{key}", "names the instance's own proxy, never restarted")
        kept = frozenset(c for c in restartable - essential if c.casefold() not in hosts)
        media = dict(cast("Mapping[str, str | None]", found.get(MEDIA_KEY) or {}))
        for container, tied in media.items():
            where = f"{path}.{MEDIA_KEY}.{visible(container)}"
            if kinds is not None and (tied is None or kinds.get(tied) not in MEDIA_KINDS):
                why = "no Plex, Jellyfin or Emby instance of this name, so it is not restarted"
                self.note(where, why)
            if container not in restartable:
                self.note(where, "no container of this name is under May be restarted")
        return Restarts(kept, safe & kept, essential, media)


def _short(value: object) -> bool:
    """Whether ``value`` is a whole number a setting could hold, and can be written out."""
    return isinstance(value, int) and value.bit_length() < 64


def _shown(key: object) -> str:
    if isinstance(key, int) and not _short(key):
        return "a number"
    return repr(key)[:40]


def resolve(
    raw: object,
    instances: Iterable[Instance] | None = None,
    actions: Mapping[str, ActionSpec] | None = None,
) -> WriteSettings:
    """The settings ``raw`` (the parsed ``writes`` section) gives. ``instances`` and ``actions``
    are those configured and shipped; where one is None, names are not checked against it."""
    if raw is None:
        return WriteSettings()
    read = _Reader()
    section = read.mapping(raw, "writes")
    if section is None:
        return WriteSettings(problems=tuple(read.problems))
    configured = None if instances is None else {i.name: i for i in instances}
    names = None if configured is None else set(configured)
    unknown = [key for key in section if key not in _TOP]
    for key in unknown:
        read.note("writes", f"unknown key {_shown(key)}, so nothing is switched on")
    enabled = False
    if "enabled" in section:
        enabled = read.flag(section["enabled"], "writes.enabled") and not unknown
    until: float | None = None
    if UNTIL_KEY in section:
        until = _utc_time(section[UNTIL_KEY])
        if until is None:
            read.note(
                f"writes.{UNTIL_KEY}",
                "not a UTC time such as 2026-01-31T18:00:00Z, so changes are off",
            )
            enabled = False
    switches = {
        name: read.switches(
            name,
            entry,
            None if configured is None else configured[name].kind,
            actions,
        )
        for name, entry in read.entries(section.get("instances"), "writes.instances", names).items()
    }
    person_actions, model_actions, all_person = read.confirmers(section.get("confirmers"), actions)
    hosts = {} if configured is None else {n: proxy_hosts(i.url) for n, i in configured.items()}
    kinds = None if configured is None else {n: i.kind for n, i in configured.items()}
    docker = {
        name: read.restarts(name, entry, hosts.get(name, frozenset()), kinds)
        for name, entry in read.entries(section.get("docker"), "writes.docker", names).items()
    }
    if not isinstance(section.get("docker"), Mapping | None):
        unread = Restarts(faults=(("writes.docker", None),))
        docker = dict.fromkeys(configured or (), unread)
    acting_user: dict[str, int] = {}
    for name, user in read.entries(section.get("acting_user"), "writes.acting_user", names).items():
        if type(user) is int and 0 < user < 2**31:
            acting_user[name] = user
        else:
            read.note(f"writes.acting_user.{name}", "not a user's number")
    notify_model: set[str] = set()
    notify = read.entries(section.get("notify_confirm"), "writes.notify_confirm", names)
    for name, who in notify.items():
        if who == "model":
            notify_model.add(name)
        elif who != "person":
            read.note(f"writes.notify_confirm.{name}", "not model or person, so a person confirms")
    try:
        person_clients = read.names(section.get("person_clients"), "writes.person_clients")
    except ValueError:
        person_clients = frozenset()
    days = RETENTION_DAYS
    if "journal_retention_days" in section:
        # A number that cannot be read keeps the records longest: nothing is removed by mistake.
        days = read.whole(
            section["journal_retention_days"],
            "writes.journal_retention_days",
            MIN_RETENTION_DAYS,
            MAX_RETENTION_DAYS,
            MAX_RETENTION_DAYS,
        )
    person = {
        "preview_minutes": (MIN_PREVIEW_MINUTES, MAX_PREVIEW_MINUTES, PREVIEW_MINUTES),
        "elicit_seconds": (MIN_ELICIT_SECONDS, MAX_ELICIT_SECONDS, ELICIT_SECONDS),
        "min_person_ms": (LEAST_PERSON_MS, MAX_PERSON_MS, MIN_PERSON_MS),
    }
    timers = {key: default for key, (_low, _high, default) in person.items()}
    limits = section.get("limits")
    entry = read.mapping(limits, "writes.limits")
    for key, value in (entry or {}).items():
        if isinstance(key, str) and key in person:
            low, high, default = person[key]
            timers[key] = read.whole(value, f"writes.limits.{key}", low, high, default)
        elif not (isinstance(key, str) and (key in _CLASSES or key in _LIMIT_KEYS)):
            read.note("writes.limits", f"unknown key {_shown(key)} is ignored")
    return WriteSettings(
        switch_on=enabled,
        until=until,
        instances=switches,
        person_actions=person_actions,
        model_actions=model_actions,
        all_person=all_person,
        tags=read.tags(section.get("tags")),
        docker=docker,
        acting_user=acting_user,
        notify_model=frozenset(notify_model),
        preview_minutes=timers["preview_minutes"],
        elicit_seconds=timers["elicit_seconds"],
        min_person_ms=timers["min_person_ms"],
        person_clients=person_clients,
        journal_retention_days=days,
        limits=copy.deepcopy(limits),
        problems=tuple(read.problems),
        targets={n: _target(i) for n, i in (configured or {}).items()},
    )


def weakened(raw: object, actions: Mapping[str, ActionSpec]) -> frozenset[str]:
    """The destructive actions ``raw`` asks the model to confirm. A person confirms them all the
    same, and a save from the page adds none."""
    confirmers = raw.get("confirmers") if isinstance(raw, Mapping) else None
    if not isinstance(confirmers, Mapping):
        return frozenset()
    return frozenset(
        name
        for name, who in confirmers.items()
        if who == "model"
        and isinstance(name, str)
        and (spec := actions.get(name)) is not None
        and spec.cls is ActionClass.DESTRUCTIVE
    )

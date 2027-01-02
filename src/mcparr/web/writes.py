"""The settings of changes, for the web interface: what is in force, and a save.

The page is given what it shows and sends back only what was changed on it (:func:`page_view`,
:func:`plan_patch`), so what the section holds beside that, a key this version does not know
included, is written back as it was. A save goes through the same checked, atomic writer as the
other pages, with their revision check. What is written is read by
the one resolver (:mod:`mcparr.writes.settings`), so a value that cannot be read switches nothing
on here either, and the view names it. The record in the journal is made with the write.
"""

from __future__ import annotations

import copy
import functools
import json
import logging
import sys
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import UTC, datetime
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, NamedTuple, cast

import yaml

from mcparr import yamlstrict
from mcparr.config import MAX_CONFIG_BYTES, Config, ConfigError, Instance, parse_config, proxy_hosts
from mcparr.safety.redact import HeldSecrets
from mcparr.web.instances import (
    InstanceError,
    Workspace,
    config_document,
    dump_config,
    ensure_unchanged,
    instance_labels,
    kind_schemas,
    read_config_bytes,
    write_config,
)
from mcparr.web.masking import title_of as app_title
from mcparr.writes.changes import ChangeLog
from mcparr.writes.classes import (
    ActionClass,
    Confirmer,
    PersonReason,
    Tier,
    allows,
    may_ask_clauses,
    may_ask_words,
)
from mcparr.writes.guard import refused_names
from mcparr.writes.journal import (
    MAX_RETENTION_DAYS,
    MIN_RETENTION_DAYS,
    RETENTION_DAYS,
    Journal,
)
from mcparr.writes.limits import (
    BOUNDS,
    DEFAULT_CAPS,
    MAX_PER_DAY,
    MAX_PER_HOUR,
    LimitSettings,
    held_back,
)
from mcparr.writes.settings import (
    DURATIONS,
    MAX_PREVIEW_MINUTES,
    MEDIA_KEY,
    MEDIA_KINDS,
    MIN_PREVIEW_MINUTES,
    PREVIEW_MINUTES,
    RESTART_LISTS,
    TAG_LISTS,
    TARGET_KEY,
    UNTIL_KEY,
    WriteSettings,
    lists_of,
    name_list_fault,
    new_end,
    resolve,
    weakened,
)
from mcparr.writes.spec import ActionSpec, OwnerSetting

if TYPE_CHECKING:
    from mcparr.service import McpService

_log = logging.getLogger("mcparr.web")

# One plain sentence for the owner on what an action can do. An action without one here shows the
# first sentence of its description.
OWNER_SENTENCES: Final[Mapping[str, str]] = {
    "docker_restart_container": "Restarts one container listed as restartable in Settings, "
    "Changes (or config.yaml); work running in that app is lost.",
    "sonarr_set_monitored": "Monitors or unmonitors one series; Sonarr's automatic checks can "
    "then download episodes of a series that is monitored.",
    "qbittorrent_set_category": "Sets one torrent's category; other tools may act on the category.",
    "qbittorrent_change_tags": "Adds or removes tags of one torrent, only those allowed in "
    "Settings, Changes (or config.yaml); other tools may act on a tag.",
    "seerr_decline_request": "Declines one pending request; the person who asked, and Seerr's "
    "notification channels, can be told, and MCParr can't undo it.",
    "seerr_approve_request": "Approves pending requests; Radarr or Sonarr can then search your "
    "indexers and download, the person who asked can be told, and MCParr can't undo it.",
    "sonarr_set_episodes_monitored": "Monitors or unmonitors episodes of a series; Sonarr's "
    "automatic checks can then download the monitored ones.",
    "sonarr_set_quality_profile": "Sets a series' quality profile; Sonarr can then download "
    "upgrades or other releases.",
    "sonarr_change_tags": "Adds or removes a series' tags, only those allowed in "
    "Settings, Changes (or config.yaml); tags steer downloads, so this can start or drop one.",
    "sonarr_search_episode": "Searches your indexers for episodes you name; Sonarr can download "
    "what it picks, also replacing a file.",
    "radarr_search_movie": "Searches your indexers for movies you name; Radarr can download "
    "what it picks, also replacing a file.",
    "lidarr_search_album": "Searches your indexers for albums you name; Lidarr can download "
    "what it picks, also replacing files.",
    "sonarr_create_tag": "Creates one tag in Sonarr, on nothing, only one allowed in "
    "Settings, Changes (or config.yaml).",
    "radarr_set_monitored": "Monitors or unmonitors one movie; Radarr's automatic checks can "
    "then download a movie that is monitored. Saving can unmatch a queued download.",
    "radarr_set_quality_profile": "Sets a movie's quality profile; Radarr can then download an "
    "upgrade or another release. Saving can unmatch a queued download.",
    "radarr_change_tags": "Adds or removes a movie's tags, only those allowed in "
    "Settings, Changes (or config.yaml); tags steer downloads, so this can start or drop one."
    " Saving can unmatch a queued download.",
    "radarr_create_tag": "Creates one tag in Radarr, on nothing, only one allowed in "
    "Settings, Changes (or config.yaml).",
    "lidarr_set_albums_monitored": "Monitors or unmonitors albums of an artist; Lidarr's "
    "automatic checks can then download the monitored ones.",
    "lidarr_set_quality_profile": "Sets an artist's quality profile; Lidarr can then download "
    "upgrades or other releases.",
    "lidarr_change_tags": "Adds or removes an artist's tags, only those allowed in "
    "Settings, Changes (or config.yaml); tags steer downloads, so this can start or drop one.",
    "lidarr_create_tag": "Creates one tag in Lidarr, on nothing, only one allowed in "
    "Settings, Changes (or config.yaml).",
}


# Why MCParr asks although the owner chose "No one" (limits.held_back).
_HELD_BACK: Final = {
    "hourly": "No hourly limit, so it asks me.",
    "wait": "No wait between repeats, so it asks me.",
    "unread": "A limit can't be read, so it asks me.",
}


class Limit(NamedTuple):
    """A number the page offers: the default and bounds of the code that counts it."""

    default: int
    low: int
    high: int
    may_be_off: bool


RETENTION_KEY: Final = "journal_retention_days"


def _simple(key: str) -> Limit:
    low, high, may_be_off = BOUNDS[key]
    default: int = getattr(LimitSettings(), key)
    return Limit(default, low, high, may_be_off)


# The numbers the page offers that are not a class's caps, with the defaults and bounds of the
# code that counts them.
SIMPLE_LIMITS: Final[Mapping[str, Limit]] = {
    "preview_per_hour": _simple("preview_per_hour"),
    "cooldown_minutes": _simple("cooldown_minutes"),
    "pause_minutes": _simple("pause_minutes"),
    "preview_minutes": Limit(PREVIEW_MINUTES, MIN_PREVIEW_MINUTES, MAX_PREVIEW_MINUTES, False),
    RETENTION_KEY: Limit(RETENTION_DAYS, MIN_RETENTION_DAYS, MAX_RETENTION_DAYS, False),
}
_CANNOT_EDIT: Final = (
    "the limits in config.yaml cannot be read, so they are not changed here: correct that file"
)
_CANNOT_REPLACE: Final = (
    "config.yaml holds something in the writes section that cannot be read where this change "
    "would be written, so nothing is changed here: correct that file"
)


def _settings(config: Config, actions: Mapping[str, ActionSpec]) -> WriteSettings:
    return resolve(config.writes, config.instances, actions)


def _plain(section: object) -> object:
    """The section as JSON can hold it, or None where it cannot (a hand edit's bytes, say)."""
    try:
        return json.loads(json.dumps(section, allow_nan=False))
    except (TypeError, ValueError):
        return None


def writes_view(
    ws: Workspace, actions: Mapping[str, ActionSpec], changes: ChangeLog
) -> dict[str, Any]:
    """What the page shows: the section as written, what is in force and what cannot be used."""
    settings = _settings(ws.config, actions)
    return {
        "revision": ws.revision,
        "section": _plain(ws.config.writes),
        "in_force": {
            key: value for key, value in settings.policy().items() if not key.startswith(TARGET_KEY)
        },
        "problems": list(settings.problems),
        # False: no action is offered until the journal holds these settings.
        "recorded": changes.holds(settings),
        "actions": [
            {
                "name": action.name,
                "title": action.title,
                "service": action.service,
                "class": action.cls.value,
                "effects": sorted(effect.value for effect in action.effects),
                "confirmer": settings.confirmer(action).value,
                "instances": settings.instances_on(action, ws.config.instances),
            }
            for action in actions.values()
        ],
        "instances": [
            {"name": i.name, "kind": i.kind, "enabled": i.enabled} for i in ws.config.instances
        ],
    }


def plan_writes(ws: Workspace, data: object, actions: Mapping[str, ActionSpec]) -> Config:
    """The config with ``data`` as its ``writes`` section, checked; an empty one removes it."""
    if not isinstance(data, dict):
        raise InstanceError(400, "writes is an object")
    document = config_document(ws.config)
    document.pop("writes", None)
    if data:
        document["writes"] = data
    # One already in the file does not hold up a save, which may be the one that switches off.
    if added := sorted(weakened(data, actions) - weakened(ws.config.writes, actions)):
        raise InstanceError(
            400,
            f"config.yaml: writes.confirmers.{added[0]}: a destructive action is confirmed by a "
            "person",
        )
    try:
        config = parse_config(document, kinds=kind_schemas(ws.kinds), tools=ws.tools)
    except ConfigError as error:
        raise InstanceError(400, str(error)) from None
    # Refused here, not at the next start: a file that would be too large or too deep to read.
    try:
        written = dump_config(config)
        yamlstrict.load(written.decode("utf-8"))
    except (yamlstrict.StrictYamlError, yaml.YAMLError, ValueError, RecursionError):
        raise InstanceError(400, "writes cannot be written to config.yaml") from None
    if len(written) > MAX_CONFIG_BYTES:
        raise InstanceError(400, "config.yaml would be too large")
    return config


def save_writes(
    ws: Workspace,
    config: Config,
    actions: Mapping[str, ActionSpec],
    changes: ChangeLog,
    *,
    actor: str | None,
    address: str | None = None,
) -> bool:
    """Write ``config``, which :func:`plan_writes` gave, and record the change. False where it
    is saved but not yet recorded: then no action is offered until it is."""
    ensure_unchanged(ws.data_dir, ws.raw)
    # What the file held before, a hand edit no reload has seen yet included, is recorded as
    # the file's, so that the record of this save names only what was changed here.
    # Not where the file has moved on meanwhile, as under another save: what was read here is then
    # no longer anybody's, and writing it down would record a change that never happened.
    changes.record(
        _settings(ws.config, actions),
        current=lambda: read_config_bytes(ws.data_dir) == ws.raw,
    )

    def write() -> None:
        write_config(ws.data_dir, config, ws.raw)

    try:
        return changes.record(
            _settings(config, actions), source="web", actor=actor, address=address, write=write
        )
    except OSError as error:
        _log.error("the change settings could not be written: %s", type(error).__name__)
        raise InstanceError(
            500, f"the change could not be written: {type(error).__name__}; see MCParr's log"
        ) from None


# --- what the page shows and sends back ---------------------------------------------------------


def _mapping(value: object) -> Mapping[Any, Any]:
    return value if isinstance(value, Mapping) else {}


def _sentence(action: ActionSpec) -> str:
    """What the page says of an action, with when a person is asked whatever is set."""
    said = OWNER_SENTENCES.get(action.name)
    if said is None:
        first, stop, _ = action.description.partition(". ")
        said = f"{first}." if stop else first
    when = may_ask_words(action.may_ask)
    return said if when is None else f"{said} {when}"


def limits_offered(actions: Mapping[str, ActionSpec]) -> dict[str, Limit]:
    """The numbers this build's actions are held to, and no other."""
    found: dict[str, Limit] = {}
    if not actions:
        return found
    for cls in ActionClass:
        if any(action.cls is cls for action in actions.values()):
            caps = DEFAULT_CAPS[cls]
            hourly, daily = caps.per_hour or 0, caps.per_day or 0
            found[f"{cls.value}.per_hour"] = Limit(hourly, 0, MAX_PER_HOUR, True)
            found[f"{cls.value}.per_day"] = Limit(daily, 0, MAX_PER_DAY, True)
    return {**found, **SIMPLE_LIMITS}


class Running(NamedTuple):
    """What the running server holds, beside what ``config.yaml`` says."""

    # The configuration it serves from: the last it took.
    config: Config
    # For each action, the instances it is offered for to a token whose level allows it.
    offered: Mapping[str, Sequence[str]]
    # Whether it holds the right to make changes, which one server of a data directory has.
    lease: bool
    # The Unix time the pause after a restored backup ends, or None where there is none.
    paused_until: float | None = None
    # The values it stores only as a user name: a name that holds one is refused in every change,
    # and the page warns of it. No password or key: a warning would confirm a guess of one.
    user_names: frozenset[str] = frozenset()
    # When Allow changes turns off, as a Unix time and as whole seconds from now; None where it
    # has no time limit or is off.
    ends: float | None = None
    seconds_left: int | None = None


def running_state(service: McpService) -> Running:
    """What ``service`` offers now. Reads the disk: call it from a worker thread."""
    config = service.runtime.config
    lease = service.harness is not None and service.harness.lease.held
    offered = {
        action.name: names
        for action in service.actions.actions.values()
        if (names := service.offered_instances(action))
    }
    left = None
    if service.harness is not None:
        left = service.harness.restore_left()
    until = None if left is None else time.time() + left
    runtime = service.runtime
    writes = runtime.writes
    return Running(
        config,
        offered,
        lease,
        until,
        runtime.held_user_names(),
        writes.until if writes.switch_on else None,
        writes.seconds_left,
    )


def _form(value: object) -> str:
    """``value`` as text that two readings share only where they say the same, whatever types its
    keys have."""
    if isinstance(value, Mapping):
        entries = sorted(f"{_form(key)}:{_form(one)}" for key, one in value.items())
        return "{" + ",".join(entries) + "}"
    if isinstance(value, list | tuple):
        return "[" + ",".join(map(_form, value)) + "]"
    return f"{type(value).__name__} {value!r}"


def _unchanged(file: object, running: object) -> bool:
    """Whether two readings of a section say the same: a 1 for a true does not."""
    try:
        return _form(file) == _form(running)
    except RecursionError:
        return False


def running_view(
    ws: Workspace | None,
    actions: Mapping[str, ActionSpec],
    changes: ChangeLog,
    journal: Journal | None,
    running: Running | None,
) -> dict[str, Any]:
    """What the server does now, told apart from what the file says: what it offers, whether
    ``ws``, the file as read, is what it runs, and what keeps changes off."""
    if running is None:
        return {
            "offered": None,
            "file_in_force": False,
            "journal_locked": False,
            "record_waiting": changes.pending,
            "no_lease": False,
            "paused_until": None,
        }
    labels = instance_labels(running.config)
    wanted = _settings(running.config, actions).wants_changes
    return {
        "offered": [
            {
                "title": actions[name].title,
                "instances": [labels.get(one, one) for one in names],
            }
            for name, names in running.offered.items()
        ],
        "file_in_force": ws is not None
        and _unchanged(ws.config.writes, running.config.writes)
        and ws.config.instances == running.config.instances,
        # Looked at only where there is a journal: a fresh install gets no file by being asked.
        "journal_locked": journal is not None and journal.exists() and journal.locked() is not None,
        "record_waiting": changes.pending,
        "no_lease": wanted and not running.lease,
        "paused_until": running.paused_until,
    }


def _in_force(settings: WriteSettings, limits: LimitSettings, key: str) -> int | None:
    """The number the code that counts it takes from the file: the strictest where the file's
    cannot be read. None is no limit."""
    if key == RETENTION_KEY:
        return settings.journal_retention_days
    if key == "preview_minutes":
        return settings.preview_minutes
    found: object
    if "." in key:
        cls, name = key.split(".")
        found = getattr(limits.caps[ActionClass(cls)], name)
    else:
        found = getattr(limits, key)
    return found if isinstance(found, int) else None


def _limit_view(
    section: Mapping[Any, Any], settings: WriteSettings, key: str, limit: Limit
) -> dict[str, Any]:
    """What the file holds for one number: ``default``, ``set``, ``off`` or ``unreadable``, and
    what is taken from it."""
    limits = section.get("limits")
    holder: object = section if key == RETENTION_KEY else ({} if limits is None else limits)
    name = key
    if "." in key and isinstance(holder, Mapping):
        cls, name = key.split(".")
        entry = holder.get(cls, {})
        holder = entry if isinstance(entry, Mapping) else None
        if holder is not None and set(holder) - {"per_hour", "per_day"}:
            holder = None
    value: int | None = None
    if not isinstance(holder, Mapping):
        state = "unreadable"
    elif name not in holder:
        state, value = "default", limit.default
    elif limit.may_be_off and (holder[name] is False or holder[name] == "off"):
        state = "off"
    elif type(holder[name]) is int and limit.low <= holder[name] <= limit.high:
        state, value = "set", holder[name]
    else:
        state = "unreadable"
    return {
        "key": key,
        "value": value,
        "state": state,
        "in_force": _in_force(settings, LimitSettings.read(limits), key),
        "default": limit.default,
        "min": limit.low,
        "max": limit.high,
    }


def _no_one(action: ActionSpec, settings: WriteSettings) -> dict[str, Any]:
    """What the page says under "No one", with the numbers in force, and whether the limits make
    MCParr ask all the same."""
    held = held_back(settings.limits, action.cls)
    if held is not None:
        return {"asks": True, "line": _HELD_BACK[held]}
    caps = LimitSettings.read(settings.limits).caps[action.cls]
    line = f"No question, up to {caps.per_hour} an hour"
    if caps.per_day is not None:
        line = f"{line}, {caps.per_day} a day"
    line = f"{line}."
    if PersonReason.SHOW in action.may_ask:
        line = f"No question for one movie,{line.removeprefix('No question,')}"
        line = f"{line} Asks me for shows, or more than one."
    elif PersonReason.MANY in action.may_ask:
        line = f"{line} Asks me for more than one."
    return {"asks": False, "line": line}


def _confirmers_view(
    ws: Workspace, actions: Mapping[str, ActionSpec], settings: WriteSettings
) -> list[dict[str, object]]:
    """Who confirms each action that the owner may delegate, one entry for all instances."""
    kinds = {instance.kind for instance in ws.config.instances}
    return [
        {
            "name": action.name,
            "title": action.title,
            "app": app_title(action.service),
            "confirmer": settings.confirmer(action).value,
            "asks_anyway": may_ask_clauses(action.may_ask),
            # The second choice of such an action is that nobody is asked.
            "at_once": _no_one(action, settings) if action.at_once else None,
        }
        for action in actions.values()
        if action.owner_may_delegate and action.service in kinds
    ]


def _unmarked_limits(limits: object, shown: Sequence[Mapping[str, Any]]) -> list[str]:
    """What the limits could not be read from that no field of the page is marked for, worded as
    the other problems are. The section as a whole and an unknown key are among those already."""
    marked = {view["key"] for view in shown if view["state"] == "unreadable"}
    found = []
    for problem in LimitSettings.read(limits).problems:
        key = problem.partition(":")[0].removeprefix("limits.")
        if key != "limits" and not {key, f"{key}.per_hour"} & marked:
            found.append(f"writes.{problem}")
    return found


def _reading(actions: Mapping[str, ActionSpec], setting: OwnerSetting) -> set[str]:
    """The kinds of app that have an action which reads ``setting``."""
    return {action.service for action in actions.values() if setting in action.owner_settings}


def _tags_view(ws: Workspace, actions: Mapping[str, ActionSpec]) -> dict[str, Any] | None:
    """The owner's tag lists as written, or None where no configured app's action reads them."""
    reading = _reading(actions, OwnerSetting.TAGS)
    apps = sorted({app_title(i.kind) for i in ws.config.instances if i.kind in reading})
    if not apps:
        return None
    written = ws.config.writes
    found = None
    if written is None or isinstance(written, Mapping):
        found = lists_of(_mapping(written).get("tags"), TAG_LISTS)
    lists = {key: [] if found is None else found[key] for key in TAG_LISTS}
    # The changes that read the lists: the page says whether one is on.
    changes = _reading_actions(actions, OwnerSetting.TAGS)
    return {"apps": apps, "actions": changes, "readable": found is not None, **lists}


def _reading_actions(actions: Mapping[str, ActionSpec], setting: OwnerSetting) -> list[str]:
    """The names of the actions that read ``setting``."""
    return [action.name for action in actions.values() if setting in action.owner_settings]


@functools.cache
def _folds() -> Mapping[str, str]:
    """Each character that ``str.casefold`` changes, with what it gives: the page compares two
    names the way MCParr does, also one that is typed and not saved."""
    characters = map(chr, range(sys.maxunicode + 1))
    return MappingProxyType({c: c.casefold() for c in characters if c.casefold() != c})


def _proxy_names(url: str | None, names: Sequence[str]) -> list[str]:
    hosts = proxy_hosts(url)
    return [name for name in names if name.casefold() in hosts]


def _containers_view(ws: Workspace, actions: Mapping[str, ActionSpec]) -> list[dict[str, Any]]:
    """The container lists as written, of each instance whose app's action reads them."""
    reading = _reading(actions, OwnerSetting.RESTARTS)
    written = ws.config.writes
    section = _mapping(written).get("docker")
    whole = written is None or isinstance(written, Mapping)
    labels = instance_labels(ws.config)
    listed = []
    for instance in ws.config.instances:
        if instance.kind not in reading:
            continue
        found = None
        if whole and (section is None or isinstance(section, Mapping)):
            found = lists_of(_mapping(section).get(instance.name), RESTART_LISTS)
        lists = {key: [] if found is None else found[key] for key in RESTART_LISTS}
        ties: Mapping[Any, Any] = {}
        if found is not None:
            ties = _mapping(_mapping(_mapping(section).get(instance.name)).get(MEDIA_KEY))
        servers = _media_servers(ws.config)
        listed.append(
            {
                "name": instance.name,
                "label": labels.get(instance.name, instance.name),
                "app": app_title(instance.kind),
                "enabled": instance.enabled,
                "readable": found is not None,
                # What a container of the instance's own proxy goes by: never restarted.
                "proxy": sorted(proxy_hosts(instance.url)),
                # The changes that restart: the page says whether one is on.
                "actions": [
                    action.name
                    for action in actions.values()
                    if action.service == instance.kind
                    and OwnerSetting.RESTARTS in action.owner_settings
                ],
                # The changes that restart and that the owner may give to the assistant.
                "restart_actions": [
                    action.name
                    for action in actions.values()
                    if action.service == instance.kind
                    and OwnerSetting.RESTARTS in action.owner_settings
                    and action.owner_may_delegate
                ],
                **lists,
                # One row for each media server, with the containers tied to it.
                "media": [
                    {
                        "name": server.name,
                        "label": labels.get(server.name, server.name),
                        "enabled": server.enabled,
                        "containers": sorted(c for c, tied in ties.items() if tied == server.name),
                    }
                    for server in servers
                ],
                # Containers tied to what is no media server here: they are not restarted.
                "media_broken": sorted(
                    c for c, tied in ties.items() if tied not in {s.name for s in servers}
                ),
            }
        )
    return listed


def _media_servers(config: Config) -> list[Instance]:
    return [instance for instance in config.instances if instance.kind in MEDIA_KINDS]


def _mark_refused(
    lists: Mapping[str, Any],
    user_names: frozenset[str],
    tag_forms: Collection[Callable[[str], str]],
) -> None:
    """Add to each card of lists the saved names that the guard refuses for a stored user name:
    the tags that may be changed, as written or in a form of ``tag_forms``, and the containers
    that may be restarted, which are compared and sent as written."""
    held = HeldSecrets(user_names, user_names=user_names)
    if (tags := lists.get("tags")) is not None:
        tags["refused"] = [
            name
            for name in tags["allowed"]
            if refused_names([name, *(form(name) for form in tag_forms)], held)
        ]
    for one in lists.get("containers", ()):
        one["refused"] = refused_names(one["restartable"], held)


def _main_switch(section: Mapping[Any, Any], settings: WriteSettings) -> dict[str, Any]:
    """The main switch as the page is given it. It is as the file has it, except that one that
    its time limit keeps off reads as off, so that turning it on is a change to save. The end is
    the one the file holds also where something else keeps changes off, so that it can be taken
    away; ``seconds_left`` is None there, since nothing is running to it."""
    ended = settings.ended
    unread = UNTIL_KEY in section and settings.until is None
    until = settings.until if section.get("enabled") is True else None
    return {
        "enabled": section.get("enabled") is True and not (ended or unread),
        # The end of the limit, whether or not it has passed; None where there is none.
        "enabled_until": None
        if until is None
        else f"{datetime.fromtimestamp(until, UTC).replace(tzinfo=None).isoformat()}Z",
        "seconds_left": settings.seconds_left,
        "time_limit_ended": ended,
    }


def _search_token_missing(
    ws: Workspace,
    actions: Mapping[str, ActionSpec],
    settings: WriteSettings,
    token_levels: Collection[Tier] | None,
) -> bool:
    """Whether a search or an approval is switched on and no token in use has a level that
    allows it. False where the tokens cannot be read: that is not known."""
    if token_levels is None or any(allows(t, ActionClass.INDEXER) for t in token_levels):
        return False
    return any(
        action.cls is ActionClass.INDEXER and settings.instances_on(action, ws.config.instances)
        for action in actions.values()
    )


def page_view(
    ws: Workspace,
    actions: Mapping[str, ActionSpec],
    changes: ChangeLog,
    *,
    journal: Journal | None,
    running: Running | None,
    token_levels: Collection[Tier] | None,
) -> dict[str, Any]:
    """:func:`writes_view` as the page is given it: the switches as the file has them, what the
    running server offers, and the numbers this build counts. The section itself is not in it."""
    view = writes_view(ws, actions, changes)
    settings = _settings(ws.config, actions)
    section = _mapping(ws.config.writes)
    entries = _mapping(section.get("instances"))
    labels = instance_labels(ws.config)
    offered = {} if running is None else running.offered
    listed = []
    for instance in ws.config.instances:
        mine = [action for action in actions.values() if action.service == instance.kind]
        if not mine:
            continue
        entry = _mapping(entries.get(instance.name))
        switched = _mapping(entry.get("actions"))
        listed.append(
            {
                "name": instance.name,
                "label": labels.get(instance.name, instance.name),
                "app": app_title(instance.kind),
                "enabled": instance.enabled,
                "classes": {
                    action.cls.value: entry.get(action.cls.value) is True for action in mine
                },
                "actions": [
                    {
                        "name": action.name,
                        "title": action.title,
                        "sentence": _sentence(action),
                        "class": action.cls.value,
                        "asks_a_person": settings.confirmer(action) is Confirmer.PERSON,
                        "asks_anyway": may_ask_clauses(action.may_ask),
                        "at_once": action.at_once,
                        "on": switched.get(action.name) is True,
                        "in_force": instance.name in offered.get(action.name, ()),
                    }
                    for action in mine
                ],
            }
        )
    limits = [_limit_view(section, settings, k, v) for k, v in limits_offered(actions).items()]
    # Only where an action reads them: an answer without them offers no list.
    lists: dict[str, Any] = {}
    if (tags := _tags_view(ws, actions)) is not None:
        lists["tags"] = tags
    if containers := _containers_view(ws, actions):
        lists["containers"] = containers
    if lists:
        lists["fold"] = dict(_folds())
    kinds = {instance.kind for instance in ws.config.instances}
    tag_forms = {a.tag_form for a in actions.values() if a.tag_form and a.service in kinds}
    _mark_refused(lists, frozenset() if running is None else running.user_names, tag_forms)
    return {
        **lists,
        "revision": view["revision"],
        "has_actions": bool(actions),
        **_main_switch(section, settings),
        "instances": listed,
        "confirmers": _confirmers_view(ws, actions, settings),
        # True where writes.confirmers cannot be read: then no choice of the assistant counts.
        "all_person": settings.all_person,
        "limits": limits,
        "problems": view["problems"] + _unmarked_limits(section.get("limits"), limits),
        "tokens_allowed": None if token_levels is None else len(token_levels),
        "search_token_missing": _search_token_missing(ws, actions, settings, token_levels),
        **running_view(ws, actions, changes, journal, running),
    }


def _refuse(why: str) -> InstanceError:
    return InstanceError(400, why)


def _asked(value: object, keys: set[str], what: str) -> dict[str, Any]:
    """``value`` as a set of named changes, each of a name this build offers."""
    if not isinstance(value, dict) or set(value) - keys:
        raise _refuse(f"{what} holds a change this page does not offer")
    return value


def _switch(holder: dict[Any, Any], key: str, value: object) -> None:
    """On is written out. Off is written only over a switch that is there: nothing is off too."""
    if type(value) is not bool:
        raise _refuse(f"{key} is on or off")
    if value or key in holder:
        holder[key] = value


def _child(holder: dict[Any, Any], key: str) -> dict[Any, Any]:
    """A copy of the set of values under ``key``, put there once it holds something. What is
    there and is no set of values is not written over."""
    found = holder.get(key)
    if found is None:
        return {}
    if not isinstance(found, Mapping):
        raise _refuse(_CANNOT_REPLACE)
    return dict(found)


def _keep(holder: dict[Any, Any], key: str, child: dict[Any, Any]) -> None:
    if child:
        holder[key] = child


def _set_confirmers(
    ws: Workspace,
    section: dict[Any, Any],
    value: object,
    actions: Mapping[str, ActionSpec],
) -> None:
    delegable = {name for name, action in actions.items() if action.owner_may_delegate}
    asked = _asked(value, delegable, "confirmers")
    if not asked:
        return
    confirmers = _child(section, "confirmers")
    for name, who in asked.items():
        if who not in (Confirmer.PERSON.value, Confirmer.MODEL.value):
            raise _refuse(f"{name} is confirmed by a person or by the model")
        if who == Confirmer.MODEL.value:
            if _settings(ws.config, actions).all_person:
                raise _refuse(
                    "writes.confirmers in config.yaml cannot be read, so a person confirms "
                    "every action: correct that file"
                )
            confirmers[name] = who
        elif name in confirmers:
            # A person is what the action has without an entry: written only over one.
            confirmers[name] = who
    _keep(section, "confirmers", confirmers)


def _list_change(value: object, key: str, *, containers: bool) -> list[str]:
    """``value`` as the list to write, or InstanceError (400) naming the field ``key``."""
    fault = "not a list of names" if value is None else None
    fault = fault or name_list_fault(value, containers=containers)
    if fault is not None:
        where = (
            f"writes.docker.{key.removeprefix('containers.')}" if containers else f"writes.{key}"
        )
        raise InstanceError(400, f"{where}: {fault}", field=key)
    return list(dict.fromkeys(cast(list[str], value)))


def _set_list(holder: dict[Any, Any], key: str, names: list[str]) -> None:
    """An empty list is written only over one that is there: none is empty too."""
    if names or key in holder:
        holder[key] = names


def _set_tags(
    ws: Workspace, section: dict[Any, Any], value: object, actions: Mapping[str, ActionSpec]
) -> None:
    offered = set(TAG_LISTS) if _tags_view(ws, actions) is not None else set()
    asked = _asked(value, offered, "tags")
    if not asked:
        return
    # A list typed over what cannot be read would end the protection of every tag.
    if lists_of(section.get("tags"), TAG_LISTS) is None:
        raise _refuse(_CANNOT_REPLACE)
    tags = _child(section, "tags")
    for key, names in asked.items():
        _set_list(tags, key, _list_change(names, f"tags.{key}", containers=False))
    _keep(section, "tags", tags)


def _set_containers(
    ws: Workspace, section: dict[Any, Any], value: object, actions: Mapping[str, ActionSpec]
) -> None:
    reading = _reading(actions, OwnerSetting.RESTARTS)
    instances = {i.name: i for i in ws.config.instances if i.kind in reading}
    wanted = _asked(value, set(instances), "containers")
    if not wanted:
        return
    docker = _child(section, "docker")
    servers = {server.name for server in _media_servers(ws.config)}
    for name, change in wanted.items():
        asked = _asked(change, {*RESTART_LISTS, MEDIA_KEY}, name)
        if not asked:
            continue
        before = lists_of(docker.get(name), RESTART_LISTS)
        if before is None:
            raise _refuse(_CANNOT_REPLACE)
        entry = _child(docker, name)
        if MEDIA_KEY in asked:
            _set_media(entry, name, asked.pop(MEDIA_KEY), servers)
        for key, names in asked.items():
            field = f"containers.{name}.{key}"
            listed = _list_change(names, field, containers=True)
            # One already in the file does not hold up a save, which may take another out.
            new = [one for one in listed if one not in before[key]]
            if key != "essential" and (proxy := _proxy_names(instances[name].url, new)):
                why = f"this instance's own proxy is never restarted: {proxy[0]}"
                raise InstanceError(400, f"writes.docker.{name}.{key}: {why}", field=field)
            _set_list(entry, key, listed)
        # Also when the last tie of an entry with nothing else is cleared.
        if entry:
            docker[name] = entry
        else:
            docker.pop(name, None)
    if docker:
        section["docker"] = docker
    else:
        section.pop("docker", None)


def _set_media(entry: dict[Any, Any], docker: str, value: object, servers: set[str]) -> None:
    """Write ``media_servers`` of one Docker instance. The page sends the containers of each
    media server's row that was edited, and under ``""`` the containers whose broken tie the owner
    cleared: a broken tie that is not named stays, so a save cannot take out one its page never
    showed. The file holds the map by container."""
    rows = _asked(value, {*servers, ""}, f"{docker}.{MEDIA_KEY}")
    ties = dict(entry.get(MEDIA_KEY) or {})
    names = {
        server: _list_change(listed, f"containers.{docker}.{MEDIA_KEY}.{server}", containers=True)
        for server, listed in rows.items()
    }
    cleared = names.pop("", [])
    for container, tied in list(ties.items()):
        broken = tied not in servers
        if tied in names or (broken and container in cleared):
            del ties[container]
    for server, listed in names.items():
        for container in listed:
            if ties.get(container) in servers:
                field = f"containers.{docker}.{MEDIA_KEY}.{server}"
                why = f"{container} is under another server too: a container has one"
                raise InstanceError(400, f"writes.docker.{docker}.{MEDIA_KEY}: {why}", field=field)
            ties[container] = server
    if ties:
        entry[MEDIA_KEY] = ties
    else:
        entry.pop(MEDIA_KEY, None)


def _set_main(section: dict[Any, Any], top: Mapping[str, Any]) -> None:
    """The main switch and its time limit. A save that does not name the switch leaves both as
    they are. Turned on with a ``duration``, it gets an end that far from now, or none where the
    duration is None. Turned on without one, an end still to come stays, whatever else in the
    section keeps changes off."""
    if "duration" in top and top.get("enabled") is not True:
        raise _refuse("a duration goes with turning Allow changes on")
    if "enabled" not in top:
        return
    _switch(section, "enabled", top["enabled"])
    if top["enabled"] is False:
        section.pop(UNTIL_KEY, None)
    elif "duration" in top:
        duration = top["duration"]
        if duration is None:
            section.pop(UNTIL_KEY, None)
        elif type(duration) is int and duration in DURATIONS:
            section[UNTIL_KEY] = new_end(duration)
        else:
            allowed = ", ".join(map(str, DURATIONS))
            raise _refuse(f"duration is one of {allowed} seconds, or null for no limit")
    elif UNTIL_KEY in section:
        alone = {"enabled": True, UNTIL_KEY: section[UNTIL_KEY]}
        if not resolve(alone).enabled:
            section.pop(UNTIL_KEY)


def plan_patch(ws: Workspace, patch: object, actions: Mapping[str, ActionSpec]) -> dict[Any, Any]:
    """The ``writes`` section as it would be with ``patch``, the changes made on the page: the
    main switch and how long it is on for, the switches of instances and actions of this build,
    who confirms the actions that can be delegated, its numbers, and the lists of tags and
    containers that an action of this build reads. Raises InstanceError (400) for anything else."""
    offers = {"enabled", "duration", "instances", "limits", "confirmers", "tags", "containers"}
    top = _asked(patch, offers, "the change")
    if not actions:
        raise _refuse("this version has no change to switch on")
    if not top:
        raise _refuse("nothing was changed")
    before = ws.config.writes
    if before is not None and not isinstance(before, Mapping):
        raise _refuse(_CANNOT_REPLACE)
    section: dict[Any, Any] = copy.deepcopy(dict(before or {}))
    _set_main(section, top)
    kinds = {instance.name: instance.kind for instance in ws.config.instances}
    wanted = _asked(top.get("instances", {}), set(kinds), "instances")
    instances = _child(section, "instances") if wanted else {}
    for name, change in wanted.items():
        mine = {a.name: a for a in actions.values() if a.service == kinds[name]}
        parts = _asked(change, {"classes", "actions"}, name)
        entry = _child(instances, name)
        classes = {a.cls.value for a in mine.values()}
        for cls, value in _asked(parts.get("classes", {}), classes, name).items():
            _switch(entry, cls, value)
        if asked := _asked(parts.get("actions", {}), set(mine), name):
            switched = _child(entry, "actions")
            for action, value in asked.items():
                _switch(switched, action, value)
            _keep(entry, "actions", switched)
        _keep(instances, name, entry)
    _keep(section, "instances", instances)
    _set_confirmers(ws, section, top.get("confirmers", {}), actions)
    _set_tags(ws, section, top.get("tags", {}), actions)
    _set_containers(ws, section, top.get("containers", {}), actions)
    offered = limits_offered(actions)
    numbers = _asked(top.get("limits", {}), set(offered), "limits")
    for key, value in numbers.items():
        limit = offered[key]
        if type(value) is not int or not limit.low <= value <= limit.high:
            raise _refuse(f"{key} is a whole number from {limit.low} to {limit.high}")
        _set_limit(section, key, value)
    return section


def _set_limit(section: dict[Any, Any], key: str, value: int) -> None:
    if key == RETENTION_KEY:
        section[key] = value
        return
    # What cannot be read counts as the strictest: a number written into it here would bring
    # the defaults back for the rest.
    if section.get("limits") is not None and not isinstance(section["limits"], Mapping):
        raise _refuse(_CANNOT_EDIT)
    limits = _child(section, "limits")
    if "." in key:
        cls, name = key.split(".")
        entry = limits.get(cls, {})
        if not isinstance(entry, Mapping) or set(entry) - {"per_hour", "per_day"}:
            raise _refuse(_CANNOT_EDIT)
        limits[cls] = {**entry, name: value}
    else:
        limits[key] = value
    section["limits"] = limits

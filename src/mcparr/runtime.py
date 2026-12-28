"""The running configuration: ``config.yaml``, the credential file and every resolved credential.

:func:`load_runtime` validates all of it together, as startup does (PRD rule R6): a bad config, an
unusable credential file or a reference that does not resolve to a plain string stops startup. The
same function runs on every reload; a reload that fails keeps the running configuration (section 7).

:meth:`Runtime.credentials_for` applies the origin binding rule of section 7: an instance's
credential is handed out only if every part's source is bound to that instance's origin.
"""

from __future__ import annotations

import dataclasses
import logging
import time
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

import httpx

from mcparr import yamlstrict
from mcparr.config import (
    CONFIG_FILE,
    MAX_CONFIG_BYTES,
    Allowlist,
    Bind,
    Config,
    ConfigError,
    CredentialSource,
    FileReference,
    KindSchema,
    effective_allowlists,
    effective_bind,
    load_config,
)
from mcparr.credentials import (
    CREDENTIAL_FILE,
    DATA_MARKER,
    MAX_RETIRED_PER_INSTANCE,
    CredentialError,
    CredentialFile,
    open_credential_file,
    resolve_reference,
    source_identity,
)
from mcparr.db import Database
from mcparr.files import read_regular
from mcparr.masking_policy import KindMasking, MaskPolicy, Report, log_reports, resolve
from mcparr.outbound.client import origin_of
from mcparr.writes import settings as write_settings
from mcparr.writes.settings import WriteSettings
from mcparr.writes.spec import ActionSpec

_log = logging.getLogger("mcparr.runtime")
# The credential parts that hold a user name, not a secret (#300, #333).
USER_NAME_PARTS: Final = frozenset({"username"})


@dataclass(frozen=True)
class ResolvedCredential:
    """One credential part: where it comes from and its value. The value never appears in repr."""

    identity: str
    value: str = field(repr=False)


@dataclass(frozen=True)
class Runtime:
    config: Config
    credentials: CredentialFile = field(repr=False)
    resolved: Mapping[str, Mapping[str, ResolvedCredential]] = field(repr=False)
    allowed_hosts: Allowlist
    allowed_origins: Allowlist
    bind: Bind
    watched: tuple[Path, ...]
    # Values held but not handed out: those of disabled instances, any stored value, and old
    # stored values the credential file still holds (#148).
    also_held: tuple[str, ...] = field(default=(), repr=False)
    # Every value each instance has now, whatever its source: what a reload compares (#148).
    held_by_instance: Mapping[str, frozenset[str]] = field(default_factory=dict, repr=False)
    # Old values that changed while MCParr ran, by instance, held until a time (#148).
    changed: Mapping[str, Mapping[str, float]] = field(default_factory=dict, repr=False)
    # Values held as a user name, and values held as any other part, of any instance, enabled
    # or not, from any source, or as an old stored value (#333). One held as both is a secret.
    user_name_values: frozenset[str] = field(default=frozenset(), repr=False)
    secret_values: frozenset[str] = field(default=frozenset(), repr=False)
    # The values each instance holds only as a user name, and of its changed values, those it
    # held only as a user name (#333).
    user_names_by_instance: Mapping[str, frozenset[str]] = field(default_factory=dict, repr=False)
    changed_user_names: Mapping[str, frozenset[str]] = field(default_factory=dict, repr=False)
    # What each service shows of each kind of value (#333). Nothing reads it yet.
    policy: MaskPolicy = field(default_factory=MaskPolicy)
    # What in the masking section could not be read, by kind of problem (the change log notes it).
    masking_reports: tuple[Report, ...] = ()
    # What is switched on for changes: nothing, without a ``writes`` section.
    writes: WriteSettings = field(default_factory=WriteSettings)

    def credentials_for(self, instance: str, db: Database) -> dict[str, str] | None:
        """The instance's credential parts if every one is bound to its origin; otherwise None.

        An instance with no credential parts gets an empty mapping.
        """
        config = next((i for i in self.config.instances if i.name == instance), None)
        if config is None or not config.enabled:
            return None
        parts = self.resolved.get(instance, {})
        if not parts:
            return {}
        if config.url is None:
            return None
        origin = origin_string(config.url)
        if all(db.is_bound(part.identity, origin) for part in parts.values()):
            return {name: part.value for name, part in parts.items()}
        return None

    def held_values(self) -> list[str]:
        """Every credential value MCParr holds, for every instance, enabled or not: the values
        it removes from what it sends back. A user name is held too: a password typed in its
        place would otherwise be written back in full by an app that logs a failed login."""
        resolved = (part.value for parts in self.resolved.values() for part in parts.values())
        changed = (value for values in self.changed.values() for value in values)
        return list(dict.fromkeys([*resolved, *self.also_held, *changed]))

    def held_user_names(self) -> frozenset[str]:
        """The values :meth:`held_values` holds only as a user name, for any instance, enabled or
        disabled, from the config, the environment or the credential file, now or as an old
        value: never as a password, a key or any other part (#333)."""
        names: set[str] = set()
        secrets: set[str] = set()
        for name, values in self.changed.items():
            was_name = self.changed_user_names.get(name, frozenset())
            for value in values:
                (names if value in was_name else secrets).add(value)
        return (self.user_name_values | names) - self.secret_values - secrets

    def unbound_instances(self, db: Database) -> list[str]:
        """Names of enabled instances whose credential is not yet bound to their origin."""
        return [
            i.name
            for i in self.config.instances
            if i.enabled and self.resolved.get(i.name) and self.credentials_for(i.name, db) is None
        ]


def is_new_data_dir(data_dir: Path) -> bool:
    """True before the first start: no shared database and no credential file yet.

    Startup checks this before it opens the database, which creates the marker.
    """
    return not _present(data_dir / DATA_MARKER) and not _present(data_dir / CREDENTIAL_FILE)


def _present(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    except OSError as error:
        raise CredentialError(
            f"data directory cannot be read: {type(error).__name__}; check its owner and mode"
        ) from None
    return True


def watch_candidates(data_dir: Path) -> tuple[Path, ...]:
    """Files a reload should watch even when ``config.yaml`` does not load: the config, the
    credential file and every referenced file the config names. Never raises."""
    paths = [data_dir / CONFIG_FILE, data_dir / CREDENTIAL_FILE]
    try:
        data = yamlstrict.load(read_regular(data_dir / CONFIG_FILE, MAX_CONFIG_BYTES).decode())
        instances = data.get("instances") if isinstance(data, dict) else None
        for instance in instances if isinstance(instances, list) else []:
            credential = instance.get("credential") if isinstance(instance, dict) else None
            for source in credential.values() if isinstance(credential, dict) else []:
                file = source.get("file") if isinstance(source, dict) else None
                if isinstance(file, str) and file.startswith("/") and "\x00" not in file:
                    paths.append(Path(file))
    except Exception:  # noqa: BLE001 - only a hint for the reloader, which must not die
        return tuple(paths[:2])
    return tuple(dict.fromkeys(paths))


def renamed(old: Config, new: Config) -> dict[str, str]:
    """The instances of ``new`` taken for a rename of one of ``old``, new name to old: an instance
    gone and one added in the same reload, paired by app and address when only one pair has
    them, then, if one of each is left, by app alone (an interface save changes one instance)."""
    gone = [i for i in old.instances if i.name not in {n.name for n in new.instances}]
    added = [i for i in new.instances if i.name not in {o.name for o in old.instances}]
    pairs: dict[str, str] = {}
    for instance in list(added):
        key = (instance.kind, instance.url)
        matches = [g for g in gone if (g.kind, g.url) == key]
        if len(matches) == 1 and sum((a.kind, a.url) == key for a in added) == 1:
            pairs[instance.name] = matches[0].name
            gone.remove(matches[0])
            added.remove(instance)
    if len(gone) == 1 and len(added) == 1 and gone[0].kind == added[0].kind:
        pairs[added[0].name] = gone[0].name
    return pairs


def carry_changed(old: Runtime, new: Runtime, *, now: float | None = None) -> Runtime:
    """``new``, a reload of ``old``, also holding every value an instance had in ``old`` and no
    longer has, for the configured days from ``now``, with the old values ``old`` still held (#148).
    A renamed instance (see :func:`renamed`) keeps what it held under its old name. Nothing is
    carried for an instance ``new`` no longer has, or when the days are 0, and at most
    :data:`MAX_RETIRED_PER_INSTANCE` per instance, those held longest. These are kept in memory
    only, so a restart drops them: an old stored value is also kept in the credential file, where
    it already was."""
    moment = time.time() if now is None else now
    days = new.config.server.changed_credentials_held_days
    changed: dict[str, dict[str, float]] = {}
    changed_user_names: dict[str, frozenset[str]] = {}
    if days > 0:
        until = moment + days * 86_400
        was = renamed(old.config, new.config)
        for instance in new.config.instances:
            name = instance.name
            before = was.get(name, name)
            current = new.held_by_instance.get(name, frozenset())
            entries = {v: u for v, u in old.changed.get(before, {}).items() if u > moment}
            # Whether each was held only as a user name: an old value as it was carried, one
            # that changed now as the instance held it.
            was_name = set(old.changed_user_names.get(before, frozenset())) & set(entries)
            for value in old.held_by_instance.get(before, frozenset()) - current:
                entries[value] = until
                was_name.discard(value)
                if value in old.user_names_by_instance.get(before, frozenset()):
                    was_name.add(value)
            kept = sorted(
                ((v, u) for v, u in entries.items() if v not in current),
                key=lambda entry: entry[1],
                reverse=True,
            )[:MAX_RETIRED_PER_INSTANCE]
            if kept:
                changed[name] = dict(kept)
                if names := frozenset(was_name & changed[name].keys()):
                    changed_user_names[name] = names
    return dataclasses.replace(new, changed=changed, changed_user_names=changed_user_names)


# The most values Test used, unsaved, held at once (#281): the last few Tests' worth, so Tests
# sent one after another cannot grow what every answer is searched for.
MAX_UNSAVED_HELD: Final = 32


class UnsavedValues:
    """Credential values the interface's Test used that the running configuration did not have,
    still held after the Test (#281): an app can write one into its log, and a later tool call
    read it back. Held, as a changed value is, for ``server.changed_credentials_held_days`` from
    the Test (0 holds none), and only in this process's memory: an unsaved value is never
    written down, so a restart drops them and another process on the same data directory never
    held them. At most :data:`MAX_UNSAVED_HELD`, those sent last. Never shown in repr."""

    def __init__(self) -> None:
        self._entries: dict[str, tuple[str, float]] = {}
        # Changes whenever the values held do, so a cache of them knows to rebuild.
        self.revision = 0

    def add(
        self,
        instance: str,
        values: Iterable[str],
        *,
        held: Collection[str],
        days: int,
        now: float,
    ) -> bool:
        """Hold each of ``values`` not in ``held``, the values instances have now, for ``days``
        from ``now``, under the name of the instance tested. One held already starts its time
        again and counts as sent last. True if anything changed."""
        if days <= 0:
            return False
        fresh = [v for v in dict.fromkeys(values) if v and v not in held]
        if not fresh:
            return False
        until = now + days * 86_400
        for value in fresh:
            self._entries.pop(value, None)
            self._entries[value] = (instance, until)
        self._drop(lambda _value, entry_until: entry_until <= now)
        for value in list(self._entries)[: max(0, len(self._entries) - MAX_UNSAVED_HELD)]:
            del self._entries[value]
        self.revision += 1
        return True

    def prune(self, *, held: Collection[str], days: int, now: float) -> None:
        """On a reload: drop values past their time, those an instance now has (``held``), and
        all of them when ``days`` is 0."""
        self._drop(lambda value, until: days <= 0 or until <= now or value in held)

    def held(self, *, now: float) -> dict[str, dict[str, float]]:
        """The values held at ``now``, by the name of the instance tested, each with its end
        time: one past its time is left out even before it is dropped."""
        by_instance: dict[str, dict[str, float]] = {}
        for value, (instance, until) in self._entries.items():
            if until > now:
                by_instance.setdefault(instance, {})[value] = until
        return by_instance

    def _drop(self, gone: Callable[[str, float], bool]) -> None:
        dropped = [value for value, (_, until) in self._entries.items() if gone(value, until)]
        for value in dropped:
            del self._entries[value]
        if dropped:
            self.revision += 1


def origin_string(url: str) -> str:
    scheme, host, port = origin_of(httpx.URL(url))
    shown = f"[{host}]" if ":" in host else host
    return f"{scheme}://{shown}:{port}"


def load_runtime(
    data_dir: Path,
    *,
    kinds: Mapping[str, KindSchema],
    tools: frozenset[str],
    env: Mapping[str, str],
    create_credentials: bool = False,
    masking: Mapping[str, KindMasking] | None = None,
    actions: Mapping[str, ActionSpec] | None = None,
) -> Runtime:
    """Load and validate everything. Raises :class:`ConfigError` or :class:`CredentialError`.

    ``create_credentials`` is set only for the first start of a data directory (see
    :func:`is_new_data_dir`); a reload never creates the credential file.
    ``actions`` are the actions MCParr has, which the settings of changes are checked against.
    """
    config = load_config(data_dir / CONFIG_FILE, kinds=kinds, tools=tools)
    resolved_policy = resolve(config.masking, masking if masking is not None else {})
    log_reports(resolved_policy.reports, config.masking)
    writes = write_settings.resolve(config.writes, config.instances, actions)
    for problem in writes.problems:
        _log.warning("config.yaml: %s", problem)
    hosts, origins = effective_allowlists(config, env)
    bind = effective_bind(config, env)
    credentials = open_credential_file(data_dir, create=create_credentials)
    resolved: dict[str, dict[str, ResolvedCredential]] = {}
    also_held: list[str] = [
        value for parts in credentials.stored.values() for value in parts.values()
    ]
    # Each value by the instance and the part it is held as: one also held as any other part is
    # a credential.
    user_names: dict[str, set[str]] = {}
    secrets: dict[str, set[str]] = {}

    def held_as(name: str, part: str, values: Iterable[str]) -> None:
        (user_names if part in USER_NAME_PARTS else secrets).setdefault(name, set()).update(values)

    for name, stored in credentials.stored.items():
        for part, value in stored.items():
            held_as(name, part, [value])
    if config.server.changed_credentials_held_days > 0:
        now = time.time()
        for name, old_values in credentials.retired.items():
            was_name = credentials.retired_user_names.get(name, frozenset())
            for value, until in old_values.items():
                if until > now:
                    also_held.append(value)
                    # An old stored value is a user name only if written as one (#333).
                    held = user_names if value in was_name else secrets
                    held.setdefault(name, set()).add(value)
    by_instance: dict[str, set[str]] = {
        name: set(parts.values()) for name, parts in credentials.stored.items()
    }
    watched: list[Path] = [data_dir / CONFIG_FILE, data_dir / CREDENTIAL_FILE]
    for instance in config.instances:
        parts: dict[str, ResolvedCredential] = {}
        for part, source in instance.credential.items():
            if isinstance(source, FileReference):
                watched.append(source.file)
            if not instance.enabled:
                values = _resolve_if_possible(
                    source, instance.name, part, credentials, env, data_dir
                )
                also_held.extend(values)
                held_as(instance.name, part, values)
                by_instance.setdefault(instance.name, set()).update(values)
                continue
            value = resolve_reference(
                source,
                instance=instance.name,
                part=part,
                credentials=credentials,
                env=env,
                data_dir=data_dir,
            )
            by_instance.setdefault(instance.name, set()).add(value)
            held_as(instance.name, part, [value])
            identity = source_identity(source, instance=instance.name, part=part)
            parts[part] = ResolvedCredential(identity, value)
        if parts:
            resolved[instance.name] = parts
    return Runtime(
        config=config,
        policy=resolved_policy.policy,
        writes=writes,
        masking_reports=resolved_policy.reports,
        credentials=credentials,
        resolved=resolved,
        allowed_hosts=hosts,
        allowed_origins=origins,
        bind=bind,
        watched=tuple(dict.fromkeys(watched)),
        also_held=tuple(also_held),
        held_by_instance={name: frozenset(values) for name, values in by_instance.items()},
        user_name_values=frozenset().union(*user_names.values()),
        secret_values=frozenset().union(*secrets.values()),
        user_names_by_instance={
            name: frozenset(values - secrets.get(name, set()))
            for name, values in user_names.items()
        },
    )


def _resolve_if_possible(
    source: CredentialSource,
    instance: str,
    part: str,
    credentials: CredentialFile,
    env: Mapping[str, str],
    data_dir: Path,
) -> list[str]:
    """A disabled instance's value, to hold; nothing if it does not resolve, which a disabled
    instance may do without stopping startup."""
    try:
        return [
            resolve_reference(
                source,
                instance=instance,
                part=part,
                credentials=credentials,
                env=env,
                data_dir=data_dir,
            )
        ]
    except CredentialError:
        return []


__all__ = [
    "USER_NAME_PARTS",
    "ConfigError",
    "CredentialError",
    "ResolvedCredential",
    "Runtime",
    "load_runtime",
    "origin_string",
]

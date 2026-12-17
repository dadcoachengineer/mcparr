"""The running configuration: ``config.yaml``, the credential file and every resolved credential.

:func:`load_runtime` validates all of it together, as startup does (PRD rule R6): a bad config, an
unusable credential file or a reference that does not resolve to a plain string stops startup. The
same function runs on every reload; a reload that fails keeps the running configuration (section 7).

:meth:`Runtime.credentials_for` applies the origin binding rule of section 7: an instance's
credential is handed out only if every part's source is bound to that instance's origin.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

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
    part_is_secret,
)
from mcparr.credentials import (
    CREDENTIAL_FILE,
    DATA_MARKER,
    CredentialError,
    CredentialFile,
    open_credential_file,
    resolve_reference,
    source_identity,
)
from mcparr.db import Database
from mcparr.files import read_regular
from mcparr.outbound.client import origin_of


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
    # Values held but not handed out: those of disabled instances, and any stored value.
    also_held: tuple[str, ...] = field(default=(), repr=False)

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
        """Every secret credential value MCParr holds, for every instance, enabled or not: the
        values it removes from what it sends back. A user name is not secret, and is left."""
        resolved = (
            part.value
            for parts in self.resolved.values()
            for name, part in parts.items()
            if part_is_secret(name)
        )
        return list(dict.fromkeys([*resolved, *self.also_held]))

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
) -> Runtime:
    """Load and validate everything. Raises :class:`ConfigError` or :class:`CredentialError`.

    ``create_credentials`` is set only for the first start of a data directory (see
    :func:`is_new_data_dir`); a reload never creates the credential file.
    """
    config = load_config(data_dir / CONFIG_FILE, kinds=kinds, tools=tools)
    hosts, origins = effective_allowlists(config, env)
    bind = effective_bind(config, env)
    credentials = open_credential_file(data_dir, create=create_credentials)
    resolved: dict[str, dict[str, ResolvedCredential]] = {}
    also_held: list[str] = [
        value
        for parts in credentials.stored.values()
        for part, value in parts.items()
        if part_is_secret(part)
    ]
    watched: list[Path] = [data_dir / CONFIG_FILE, data_dir / CREDENTIAL_FILE]
    for instance in config.instances:
        parts: dict[str, ResolvedCredential] = {}
        for part, source in instance.credential.items():
            if isinstance(source, FileReference):
                watched.append(source.file)
            if not instance.enabled:
                if part_is_secret(part):
                    also_held.extend(
                        _resolve_if_possible(source, instance.name, part, credentials, env)
                    )
                continue
            value = resolve_reference(
                source, instance=instance.name, part=part, credentials=credentials, env=env
            )
            identity = source_identity(source, instance=instance.name, part=part)
            parts[part] = ResolvedCredential(identity, value)
        if parts:
            resolved[instance.name] = parts
    return Runtime(
        config=config,
        credentials=credentials,
        resolved=resolved,
        allowed_hosts=hosts,
        allowed_origins=origins,
        bind=bind,
        watched=tuple(dict.fromkeys(watched)),
        also_held=tuple(also_held),
    )


def _resolve_if_possible(
    source: CredentialSource,
    instance: str,
    part: str,
    credentials: CredentialFile,
    env: Mapping[str, str],
) -> list[str]:
    """A disabled instance's value, to hold; nothing if it does not resolve, which a disabled
    instance may do without stopping startup."""
    try:
        return [
            resolve_reference(
                source, instance=instance, part=part, credentials=credentials, env=env
            )
        ]
    except CredentialError:
        return []


__all__ = [
    "ConfigError",
    "CredentialError",
    "ResolvedCredential",
    "Runtime",
    "load_runtime",
    "origin_string",
]

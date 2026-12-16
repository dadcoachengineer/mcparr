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

from mcparr.config import (
    CONFIG_FILE,
    Allowlist,
    Config,
    ConfigError,
    FileReference,
    KindSchema,
    effective_allowlists,
    load_config,
)
from mcparr.credentials import (
    CREDENTIAL_FILE,
    CredentialError,
    CredentialFile,
    open_credential_file,
    resolve_reference,
    source_identity,
)
from mcparr.db import Database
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
    watched: tuple[Path, ...]

    def credentials_for(self, instance: str, db: Database) -> dict[str, str] | None:
        """The instance's credential parts if every one is bound to its origin; otherwise None.

        An instance with no credential parts gets an empty mapping.
        """
        parts = self.resolved.get(instance, {})
        if not parts:
            return {}
        config = next(i for i in self.config.instances if i.name == instance)
        if config.url is None:
            return None
        origin = origin_string(config.url)
        if all(db.is_bound(part.identity, origin) for part in parts.values()):
            return {name: part.value for name, part in parts.items()}
        return None

    def unbound_instances(self, db: Database) -> list[str]:
        """Names of enabled instances whose credential is not yet bound to their origin."""
        return [
            i.name
            for i in self.config.instances
            if i.enabled and self.resolved.get(i.name) and self.credentials_for(i.name, db) is None
        ]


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
) -> Runtime:
    """Load and validate everything. Raises :class:`ConfigError` or :class:`CredentialError`."""
    config = load_config(data_dir / CONFIG_FILE, kinds=kinds, tools=tools)
    hosts, origins = effective_allowlists(config, env)
    credentials = open_credential_file(data_dir)
    resolved: dict[str, dict[str, ResolvedCredential]] = {}
    watched: list[Path] = [data_dir / CONFIG_FILE, data_dir / CREDENTIAL_FILE]
    for instance in config.instances:
        parts: dict[str, ResolvedCredential] = {}
        for part, source in instance.credential.items():
            if isinstance(source, FileReference):
                watched.append(source.file)
            if not instance.enabled:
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
        watched=tuple(dict.fromkeys(watched)),
    )


__all__ = [
    "ConfigError",
    "CredentialError",
    "ResolvedCredential",
    "Runtime",
    "load_runtime",
    "origin_string",
]

"""Credentials: the ``0600`` credential file and credential references (PRD rules R1 and R6, section
8).

The credential file, ``credentials.json`` in the data directory, is created at MCParr's first start
and always holds the per-install secret, even when every credential is a reference. It is created
atomically: written in full to a private temporary file, then linked into place, which fails if
another process got there first; the loser reads the winner's file. A credential file that exists
but cannot be read, is not valid, or is readable by group or others stops startup.

A reference names where a credential lives instead: an environment variable, or a file read as
``raw`` (the whole file, trimmed), ``dotenv`` (the value of ``KEY=``) or ``yaml`` (a dotted path).
A referenced value that is not a plain, non-empty string is refused.

No function here logs or returns a credential value in an error.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

import yaml

from mcparr.config import (
    CredentialSource,
    EnvReference,
    FileFormat,
    FileReference,
    StoredCredential,
)

CREDENTIAL_FILE: Final = "credentials.json"
_SECRET_BYTES: Final = 32
_FORMAT_VERSION: Final = 1


class CredentialError(Exception):
    """A credential or the credential file is unusable. The message never holds a value."""


@dataclass(frozen=True)
class CredentialFile:
    """The parsed credential file."""

    install_secret: bytes
    stored: Mapping[str, Mapping[str, str]] = field(default_factory=dict)

    def fingerprint(self, value: str) -> str:
        """An HMAC-SHA256 of a credential value under the install secret, as hex."""
        return hmac.new(self.install_secret, value.encode("utf-8"), hashlib.sha256).hexdigest()


def _parse(raw: bytes) -> CredentialFile:
    try:
        data = json.loads(raw)
    except ValueError:
        raise CredentialError("credential file is not valid JSON") from None
    if not isinstance(data, dict) or data.get("version") != _FORMAT_VERSION:
        raise CredentialError("credential file has an unknown format")
    try:
        secret = base64.b64decode(data["install_secret"], validate=True)
    except (KeyError, TypeError, ValueError):
        raise CredentialError("credential file has no valid install secret") from None
    if len(secret) != _SECRET_BYTES:
        raise CredentialError("credential file has no valid install secret")
    stored = data.get("stored", {})
    if not isinstance(stored, dict) or not all(
        isinstance(instance, str)
        and isinstance(parts, dict)
        and all(isinstance(k, str) and isinstance(v, str) and v for k, v in parts.items())
        for instance, parts in stored.items()
    ):
        raise CredentialError("credential file has invalid stored credentials")
    return CredentialFile(secret, {name: dict(parts) for name, parts in stored.items()})


def _serialize(credentials: CredentialFile) -> bytes:
    return json.dumps(
        {
            "version": _FORMAT_VERSION,
            "install_secret": base64.b64encode(credentials.install_secret).decode("ascii"),
            "stored": {name: dict(parts) for name, parts in credentials.stored.items()},
        },
        indent=2,
        sort_keys=True,
    ).encode("utf-8")


def _write_private_temp(directory: Path, content: bytes) -> Path:
    fd, name = tempfile.mkstemp(prefix=".credentials.", dir=directory)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, content)
        os.fsync(fd)
    finally:
        os.close(fd)
    return Path(name)


def read_credential_file(path: Path) -> CredentialFile:
    """Read and check an existing credential file."""
    try:
        info = path.stat()
        if not stat.S_ISREG(info.st_mode):
            raise CredentialError("credential file is not a regular file")
        if info.st_mode & 0o077:
            raise CredentialError("credential file is readable by others: set its mode to 0600")
        raw = path.read_bytes()
    except CredentialError:
        raise
    except OSError as error:
        raise CredentialError(f"credential file cannot be read: {type(error).__name__}") from None
    return _parse(raw)


def open_credential_file(data_dir: Path) -> CredentialFile:
    """Read the credential file, creating it with a new install secret if it does not exist."""
    path = data_dir / CREDENTIAL_FILE
    if path.exists() or path.is_symlink():
        return read_credential_file(path)
    fresh = CredentialFile(secrets.token_bytes(_SECRET_BYTES))
    temp = _write_private_temp(data_dir, _serialize(fresh))
    try:
        os.link(temp, path)
    except FileExistsError:
        return read_credential_file(path)
    finally:
        temp.unlink()
    return read_credential_file(path)


def save_credential_file(data_dir: Path, credentials: CredentialFile) -> None:
    """Replace the credential file atomically, keeping mode ``0600``."""
    path = data_dir / CREDENTIAL_FILE
    temp = _write_private_temp(data_dir, _serialize(credentials))
    try:
        os.replace(temp, path)
    except OSError:
        with contextlib.suppress(FileNotFoundError):
            temp.unlink()
        raise


def _dotenv_value(text: str, key: str) -> str | None:
    found: str | None = None
    for line in text.splitlines():
        match = re.match(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$", line)
        if not match or match.group(1) != key:
            continue
        value = match.group(2)
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        found = value
    return found


def _yaml_value(text: str, key: str) -> object:
    try:
        node: object = yaml.safe_load(text)
    except yaml.YAMLError:
        raise CredentialError("referenced YAML file is not valid YAML or uses a tag") from None
    for part in key.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def _plain(value: object, where: str) -> str:
    if not isinstance(value, str):
        raise CredentialError(f"{where}: the referenced value is not a plain string")
    value = value.strip()
    if not value:
        raise CredentialError(f"{where}: the referenced value is empty")
    return value


def resolve_reference(
    source: CredentialSource,
    *,
    instance: str,
    part: str,
    credentials: CredentialFile,
    env: Mapping[str, str],
) -> str:
    """The credential value a source names; a :class:`CredentialError` names only the source."""
    where = f"instance {instance!r}, credential {part!r}"
    if isinstance(source, StoredCredential):
        value = credentials.stored.get(instance, {}).get(part)
        if value is None:
            raise CredentialError(f"{where}: no stored value; enter it in the web interface")
        return value
    if isinstance(source, EnvReference):
        if source.env not in env:
            raise CredentialError(f"{where}: environment variable {source.env} is not set")
        return _plain(env[source.env], where)
    if isinstance(source, FileReference):
        try:
            text = source.file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as error:
            raise CredentialError(
                f"{where}: referenced file cannot be read: {type(error).__name__}"
            ) from None
        if source.format is FileFormat.RAW:
            return _plain(text, where)
        key = source.key or ""
        found: object
        if source.format is FileFormat.DOTENV:
            found = _dotenv_value(text, key)
        else:
            found = _yaml_value(text, key)
        if found is None:
            raise CredentialError(f"{where}: key {key} is not in the referenced file")
        return _plain(found, where)
    raise CredentialError(f"{where}: unknown credential source")  # pragma: no cover


def source_identity(source: CredentialSource, *, instance: str, part: str) -> str:
    """A stable name for a credential's source, used to key its confirmed origin bindings."""
    if isinstance(source, StoredCredential):
        return f"stored:{instance}.{part}"
    return source.identity

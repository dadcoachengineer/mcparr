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
import dataclasses
import fcntl
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import stat
import tempfile
import threading
import time
from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

import yaml

from mcparr import yamlstrict
from mcparr.config import (
    CredentialSource,
    EnvReference,
    FileFormat,
    FileReference,
    StoredCredential,
)
from mcparr.files import FileTooLargeError, read_regular

_log = logging.getLogger(__name__)

CREDENTIAL_FILE: Final = "credentials.json"
_SECRET_BYTES: Final = 32
_FORMAT_VERSION: Final = 1
_MAX_FILE_BYTES: Final = 64 * 1024
_STALE_TEMP_SECONDS: Final = 60.0
# The names tempfile.mkstemp gives with the prefix below: eight characters of its alphabet.
_TEMP_PREFIX: Final = ".credentials."
_TEMP_NAME: Final = re.compile(r"\.credentials\.[a-z0-9_]{8}")
DATA_MARKER: Final = "mcparr.db"
_SHA256_HEX: Final = re.compile(r"[0-9a-f]{64}")
# The most old values kept for one instance (#148): the ones held longest are dropped first.
MAX_RETIRED_PER_INSTANCE: Final = 16
_DAY_SECONDS: Final = 86_400


class CredentialError(Exception):
    """A credential or the credential file is unusable. The message never holds a value."""


@dataclass(frozen=True)
class CredentialFile:
    """The parsed credential file."""

    install_secret: bytes
    stored: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    mcp_token_sha256: str | None = field(default=None, repr=False)
    # Old values of stored parts, still held (never handed out) until a time, in seconds since
    # the epoch, by instance (#148).
    retired: Mapping[str, Mapping[str, int]] = field(default_factory=dict, repr=False)
    # Of each instance's old values, those it held only as a user name (#333). Written as a flag
    # on the entry; an entry without one, as earlier versions wrote it, is a credential.
    retired_user_names: Mapping[str, frozenset[str]] = field(default_factory=dict, repr=False)

    def retired_until(self, now: float) -> list[str]:
        """Every old stored value still held at ``now``."""
        return [v for values in self.retired.values() for v, until in values.items() if until > now]

    def fingerprint(self, value: str) -> str:
        """An HMAC-SHA256 of a credential value under the install secret, as hex."""
        return hmac.new(self.install_secret, value.encode("utf-8"), hashlib.sha256).hexdigest()

    def mcp_token_matches(self, token: str) -> bool:
        """True if ``token`` is the HTTP transport's bearer token. Constant-time."""
        if self.mcp_token_sha256 is None:
            return False
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        return hmac.compare_digest(digest, self.mcp_token_sha256)


# What starts the value of a new ``default`` token. ``default`` is 7 characters and the id of a
# named token is 8, so the value is never read as a named token's (``tokens._VALUE_ID``). One made
# before this has no prefix and works as before: only its hash is stored.
DEFAULT_TOKEN_PREFIX: Final = "mcp_default_"  # noqa: S105 - a prefix, no secret


def new_default_value() -> str:
    """The value of a new ``default`` bearer token. The log masker knows it by its prefix."""
    return DEFAULT_TOKEN_PREFIX + secrets.token_urlsafe(32)


def new_mcp_token(credentials: CredentialFile) -> tuple[str, CredentialFile]:
    """A new bearer token for the HTTP transport, and the credential file holding only its hash."""
    token = new_default_value()
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    return token, dataclasses.replace(credentials, mcp_token_sha256=digest)


def _parse(raw: bytes) -> CredentialFile:
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        raise CredentialError("credential file is not valid JSON") from None
    version = data.get("version") if isinstance(data, dict) else None
    if not isinstance(data, dict) or type(version) is not int or version != _FORMAT_VERSION:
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
    token_hash = data.get("mcp_token_sha256")
    if token_hash is not None and not (
        isinstance(token_hash, str) and _SHA256_HEX.fullmatch(token_hash)
    ):
        raise CredentialError("credential file has an invalid MCP token hash")
    return CredentialFile(
        secret,
        {name: dict(parts) for name, parts in stored.items()},
        token_hash,
        *_parse_retired(data.get("retired", {})),
    )


def _parse_retired(
    data: object,
) -> tuple[dict[str, dict[str, int]], dict[str, frozenset[str]]]:
    """The ``retired`` section: by instance, a list of ``{"value": ..., "until": ...}``, each
    with ``"user_name": true`` if the instance held it only as a user name (#333); and those."""
    retired: dict[str, dict[str, int]] = {}
    user_names: dict[str, frozenset[str]] = {}
    if not isinstance(data, dict):
        raise CredentialError("credential file has invalid old credentials")
    for instance, entries in data.items():
        if not isinstance(instance, str) or not isinstance(entries, list):
            raise CredentialError("credential file has invalid old credentials")
        values: dict[str, int] = {}
        names: set[str] = set()
        secrets: set[str] = set()
        for entry in entries:
            value = entry.get("value") if isinstance(entry, dict) else None
            until = entry.get("until") if isinstance(entry, dict) else None
            flag = entry.get("user_name", False) if isinstance(entry, dict) else None
            if not isinstance(value, str) or not value or type(until) is not int:
                raise CredentialError("credential file has invalid old credentials")
            if type(flag) is not bool:
                raise CredentialError("credential file has invalid old credentials")
            values[value] = max(until, values.get(value, until))
            (names if flag else secrets).add(value)
        retired[instance] = values
        if names - secrets:
            user_names[instance] = frozenset(names - secrets)
    return retired, user_names


def _serialize(credentials: CredentialFile) -> bytes:
    data: dict[str, object] = {
        "version": _FORMAT_VERSION,
        "install_secret": base64.b64encode(credentials.install_secret).decode("ascii"),
        "stored": {name: dict(parts) for name, parts in credentials.stored.items()},
    }
    if credentials.mcp_token_sha256 is not None:
        data["mcp_token_sha256"] = credentials.mcp_token_sha256
    retired = {
        name: [
            {"value": v, "until": u}
            | ({"user_name": True} if v in credentials.retired_user_names.get(name, ()) else {})
            for v, u in sorted(values.items(), key=lambda e: e[1])
        ]
        for name, values in credentials.retired.items()
        if values
    }
    if retired:
        data["retired"] = retired
    return json.dumps(
        data,
        indent=2,
        sort_keys=True,
    ).encode("utf-8")


def _write_private_temp(directory: Path, content: bytes) -> Path:
    """Write ``content`` in full to a new ``0600`` file in ``directory`` and check it parses."""
    try:
        fd, name = tempfile.mkstemp(prefix=_TEMP_PREFIX, dir=directory)
    except OSError as error:
        raise CredentialError(f"data directory cannot be written: {type(error).__name__}") from None
    temp = Path(name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        if temp.read_bytes() != content:
            raise CredentialError("credential file was not written in full")
    except OSError as error:
        temp.unlink(missing_ok=True)
        raise CredentialError(
            f"credential file cannot be written: {type(error).__name__}"
        ) from None
    except CredentialError:
        temp.unlink(missing_ok=True)
        raise
    return temp


def _remove_stale_temps(directory: Path) -> None:
    """Remove temporary credential files a killed process left behind; they hold a secret.

    Only files older than a minute go, so another process's write in flight is left alone.
    """
    cutoff = time.time() - _STALE_TEMP_SECONDS
    with contextlib.suppress(OSError):
        for temp in directory.iterdir():
            if not _TEMP_NAME.fullmatch(temp.name):
                continue
            with contextlib.suppress(OSError):
                info = temp.lstat()
                if stat.S_ISREG(info.st_mode) and info.st_mtime < cutoff:
                    temp.unlink()


def _sync_directory(directory: Path) -> None:
    with contextlib.suppress(OSError):
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def read_credential_file(path: Path) -> CredentialFile:
    """Read and check an existing credential file."""
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise CredentialError("credential file is not a regular file")
        if info.st_mode & 0o077:
            raise CredentialError("credential file is readable by others: set its mode to 0600")
        raw = read_regular(path, _MAX_FILE_BYTES)
    except CredentialError:
        raise
    except FileTooLargeError:
        raise CredentialError("credential file is too large") from None
    except OSError as error:
        raise CredentialError(f"credential file cannot be read: {type(error).__name__}") from None
    return _parse(raw)


def _read_settled(path: Path) -> CredentialFile:
    """Read a credential file another process may still be writing (no-hard-link fallback)."""
    for _ in range(50):
        try:
            return read_credential_file(path)
        except CredentialError as error:
            if "not valid JSON" not in str(error):
                raise
        time.sleep(0.02)
    return read_credential_file(path)


def open_credential_file(data_dir: Path, *, create: bool) -> CredentialFile:
    """Read the credential file; if it is missing and ``create`` is set, create it.

    ``create`` is set only at the first start of a data directory. A credential file that goes
    missing later stops startup instead of being replaced: a new install secret would silently
    reset every stored login rejection (R1).
    """
    path = data_dir / CREDENTIAL_FILE
    _remove_stale_temps(data_dir)
    if path.exists() or path.is_symlink():
        return read_credential_file(path)
    if not create:
        raise CredentialError(
            "credential file is missing, but this data directory was used before: restore "
            f"{CREDENTIAL_FILE} from a backup, or remove {DATA_MARKER} to start a new install"
        )
    content = _serialize(CredentialFile(secrets.token_bytes(_SECRET_BYTES)))
    temp = _write_private_temp(data_dir, content)
    try:
        os.link(temp, path)
    except FileExistsError:
        return read_credential_file(path)
    except OSError:
        # No hard links on this filesystem: create the final name exclusively instead.
        return _create_exclusive(path, content)
    finally:
        temp.unlink(missing_ok=True)
    _sync_directory(data_dir)
    return read_credential_file(path)


def _create_exclusive(path: Path, content: bytes) -> CredentialFile:
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return _read_settled(path)
    except OSError as error:
        raise CredentialError(
            f"credential file cannot be created: {type(error).__name__}"
        ) from None
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as error:
        path.unlink(missing_ok=True)
        raise CredentialError(
            f"credential file cannot be written: {type(error).__name__}"
        ) from None
    _sync_directory(path.parent)
    return read_credential_file(path)


def with_retired(
    credentials: CredentialFile,
    name: str,
    values: list[str],
    *,
    previous: str | None = None,
    now: float,
    days: int,
    user_names: Collection[str] = (),
) -> CredentialFile:
    """``credentials`` with ``values``, stored values the instance ``name`` no longer has, held
    for ``days`` from ``now`` under ``name``, with what it held as ``previous`` before a rename.
    Expired values of every instance are dropped, and every old value when ``days`` is 0; at most
    :data:`MAX_RETIRED_PER_INSTANCE` are kept per instance, ``values`` first, then those held
    longest. A value it has again (in ``credentials.stored``) is not held as old. ``user_names``
    are the ``values`` it held only as a user name; an old value is marked one only if it was
    one each time it was held, under either name (#333)."""
    pruned = without_expired(credentials, now=now, days=days)
    merged = {k: dict(v) for k, v in pruned.retired.items()}
    names = {k: set(v) for k, v in pruned.retired_user_names.items()}
    entries = merged.pop(name, {})
    was_name = names.pop(name, set()) & set(entries)
    if previous is not None and previous != name:
        before = merged.pop(previous, {})
        before_names = names.pop(previous, set())
        for value, until in before.items():
            if value in entries and (value in was_name) != (value in before_names):
                was_name.discard(value)
            elif value in before_names:
                was_name.add(value)
            entries[value] = max(until, entries.get(value, until))
    current = set(credentials.stored.get(name, {}).values())
    added: dict[str, int] = {}
    if days > 0:
        until = int(now) + days * _DAY_SECONDS
        for value in values:
            if value not in current:
                held_before = value in entries
                added[value] = max(until, entries.pop(value, until))
                if value in user_names and (not held_before or value in was_name):
                    was_name.add(value)
                else:
                    was_name.discard(value)
    rest = sorted(
        ((v, u) for v, u in entries.items() if v not in current),
        key=lambda entry: entry[1],
        reverse=True,
    )
    kept = [*added.items(), *rest][:MAX_RETIRED_PER_INSTANCE]
    if kept:
        merged[name] = dict(kept)
        if kept_names := frozenset(was_name & merged[name].keys()):
            names[name] = set(kept_names)
    return dataclasses.replace(
        credentials,
        retired=merged,
        retired_user_names={k: frozenset(v & merged.get(k, {}).keys()) for k, v in names.items()},
    )


def without_expired(credentials: CredentialFile, *, now: float, days: int) -> CredentialFile:
    """``credentials`` without the old values past their time, or without any when ``days`` is
    0, which turns holding them off."""
    kept = {
        name: {v: u for v, u in values.items() if u > now}
        for name, values in credentials.retired.items()
        if days > 0
    }
    return dataclasses.replace(credentials, retired={k: v for k, v in kept.items() if v})


def prune_retired(data_dir: Path, *, now: float, days: int) -> bool:
    """Rewrite the credential file without the old values :func:`without_expired` drops, so a
    value is not kept on disk past its time (#148). Returns True if the file was rewritten.
    Call it where the interface writes the file, never from another thread, or a write is lost."""
    with credential_lock(data_dir):
        credentials = read_credential_file(data_dir / CREDENTIAL_FILE)
        pruned = without_expired(credentials, now=now, days=days)
        if pruned.retired == credentials.retired:
            return False
        save_credential_file(data_dir, pruned)
        return True


def without_retired(credentials: CredentialFile, name: str) -> CredentialFile:
    """``credentials`` without any old value of the instance ``name``, which is removed."""
    merged = {k: dict(v) for k, v in credentials.retired.items() if k != name}
    return dataclasses.replace(credentials, retired=merged)


def _fitted(credentials: CredentialFile) -> tuple[CredentialFile, int]:
    """``credentials`` without the old values held shortest, as few as it takes for the file to
    be no larger than the reader accepts, and how many were dropped (#148). Of values held
    until the same time, an instance's later one goes first: its values are newest first."""
    order = sorted(
        (
            (name, value, until, -place)
            for name, values in credentials.retired.items()
            for place, (value, until) in enumerate(values.items())
        ),
        key=lambda entry: (entry[2], entry[3]),
    )
    retired = {name: dict(values) for name, values in credentials.retired.items()}
    fitted, dropped = credentials, 0
    while len(_serialize(fitted)) > _MAX_FILE_BYTES and dropped < len(order):
        name, value, _, _ = order[dropped]
        del retired[name][value]
        dropped += 1
        fitted = dataclasses.replace(credentials, retired=retired)
    return fitted, dropped


def fits(credentials: CredentialFile) -> bool:
    """Whether :func:`save_credential_file` can write ``credentials``, old values dropped as
    it would drop them."""
    return len(_serialize(_fitted(credentials)[0])) <= _MAX_FILE_BYTES


LOCK_FILE: Final = "tokens.lock"
LOCK_SECONDS: Final = 5.0
_LOCKS = threading.local()


@contextlib.contextmanager
def credential_lock(data_dir: Path) -> Iterator[None]:
    """One writer at a time of the credential file and ``tokens.json``, across the processes of
    this version (the server and the command line). A thread that holds it may take it again.
    Only this version takes it: 0.6.1 does not, so a 0.6.1 process writing at the same moment can
    still lose a change (#464)."""
    held: set[str] | None = getattr(_LOCKS, "held", None)
    if held is None:
        held = _LOCKS.held = set()
    key = str(data_dir)
    if key in held:
        yield
        return
    fd = os.open(data_dir / LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + LOCK_SECONDS
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise CredentialError(
                        "the credentials are being changed by another process"
                    ) from None
                time.sleep(0.02)
        held.add(key)
        try:
            yield
        finally:
            held.discard(key)
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def save_credential_file(data_dir: Path, credentials: CredentialFile) -> None:
    """Replace the credential file atomically, keeping mode ``0600``. Old values are dropped,
    those held shortest first, if the file would otherwise be too large to read back; a file
    still too large without them is refused, and the one on disk is kept."""
    with credential_lock(data_dir):
        _save_credential_file(data_dir, credentials)


def _save_credential_file(data_dir: Path, credentials: CredentialFile) -> None:
    path = data_dir / CREDENTIAL_FILE
    credentials, dropped = _fitted(credentials)
    if dropped:
        _log.warning("%d old credential values dropped to keep the credential file small", dropped)
    content = _serialize(credentials)
    if len(content) > _MAX_FILE_BYTES:
        raise CredentialError("the credential file would be too large: store shorter values")
    temp = _write_private_temp(data_dir, content)
    try:
        os.replace(temp, path)
    except OSError as error:
        temp.unlink(missing_ok=True)
        raise CredentialError(
            f"credential file cannot be replaced: {type(error).__name__}"
        ) from None
    _sync_directory(data_dir)


def replace_private_file(data_dir: Path, name: str, content: bytes, *, max_bytes: int) -> None:
    """Replace ``data_dir/name`` atomically with ``content``, mode ``0600``, as the credential file
    is replaced: written in full to a private temporary file, then moved into place."""
    if len(content) > max_bytes:
        raise CredentialError(f"{name} would be too large")
    temp = _write_private_temp(data_dir, content)
    try:
        os.replace(temp, data_dir / name)
    except OSError as error:
        temp.unlink(missing_ok=True)
        raise CredentialError(f"{name} cannot be replaced: {type(error).__name__}") from None
    _sync_directory(data_dir)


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
        node: object = yamlstrict.load(text)
    except (yaml.YAMLError, yamlstrict.StrictYamlError, RecursionError):
        raise CredentialError(
            "referenced YAML file is not valid YAML, or uses a tag, an alias or a duplicate key"
        ) from None
    for part in key.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


OWN_DATA_REFUSAL: Final = (
    "a credential file cannot be one of MCParr's own files (credentials.json, mcparr.db, "
    "config.yaml and the others it writes in its data directory)"
)
# What MCParr itself writes in its data directory: the credential file, the database with its
# SQLite side files, config.yaml with its backup, the setup token, the token list, and the key and
# head file of the journal of changes (mcparr.writes.journal); and the temporary files
# the writers make (``tempfile.mkstemp``: the prefix and eight characters) before they move
# one into place. Any other file there, a key file kept by the operator, is read as anywhere.
_OWN_NAMES: Final = frozenset(
    {
        CREDENTIAL_FILE,
        DATA_MARKER,
        f"{DATA_MARKER}-wal",
        f"{DATA_MARKER}-shm",
        f"{DATA_MARKER}-journal",
        "config.yaml",
        "config.yaml.bak",
        "setup-token",
        "tokens.json",
        "tokens.lock",
        "journal.key",
        "journal.head",
    }
)
_OWN_TEMP: Final = re.compile(
    r"\.(?:credentials|config\.yaml|config\.yaml\.bak|setup-token|journal\.key|journal\.head)"
    r"\.[A-Za-z0-9_]{8}"
)


class OwnDataError(CredentialError):
    """A file source names one of MCParr's own files."""


def _own_name(name: str) -> bool:
    return name in _OWN_NAMES or _OWN_TEMP.fullmatch(name) is not None


def is_own_file(path: Path, data_dir: Path) -> bool:
    """Whether ``path`` is one of MCParr's own files: by its name, with links and ``..``
    resolved, or by its identity, so a hard link to one, another spelling of its name, and the
    file that one of them is itself a link to are found too."""
    try:
        resolved = Path(os.path.realpath(path))
        root = Path(os.path.realpath(data_dir))
    except (OSError, ValueError):
        return True  # cannot tell: refuse
    if resolved.parent == root and _own_name(resolved.name):
        return True
    try:
        info = os.stat(resolved)
    except (OSError, ValueError):
        return False  # nothing there to read
    return (info.st_dev, info.st_ino) in _own_file_ids(data_dir)


def _own_file_ids(data_dir: Path) -> set[tuple[int, int]]:
    """The (device, inode) of each of MCParr's own files, of its target where one is a link. In a
    directory that cannot be listed, the files with a fixed name are looked up by it."""
    try:
        with os.scandir(data_dir) as entries:
            names = {entry.name for entry in entries if _own_name(entry.name)}
    except OSError:
        names = set(_OWN_NAMES)
    ids: set[tuple[int, int]] = set()
    for name in names:
        try:
            info = os.stat(data_dir / name)
        except OSError:
            continue
        ids.add((info.st_dev, info.st_ino))
    return ids


def _read_reference(path: Path, data_dir: Path) -> str:
    """A referenced file's text: a regular file of at most 64 KiB, so a FIFO cannot hang startup.

    One of MCParr's own files is refused before it is opened, and once more by the identity of
    the file that was opened, so a link swapped in after the first check does not get past it. The
    identities are read both before and after the opening, as MCParr replaces its files.
    """
    if is_own_file(path, data_dir):
        raise OwnDataError(OWN_DATA_REFUSAL)
    own = _own_file_ids(data_dir)

    def refuse_own(info: os.stat_result) -> None:
        if (info.st_dev, info.st_ino) in own | _own_file_ids(data_dir):
            raise OwnDataError(OWN_DATA_REFUSAL)

    return read_regular(path, _MAX_FILE_BYTES, check=refuse_own).decode("utf-8")


def _plain(value: object, where: str) -> str:
    if not isinstance(value, str):
        raise CredentialError(f"{where}: the referenced value is not a plain string")
    value = value.strip()
    if not value:
        raise CredentialError(f"{where}: the referenced value is empty")
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in value):
        raise CredentialError(f"{where}: the referenced value holds control characters")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise CredentialError(f"{where}: the referenced value is not valid UTF-8") from None
    return value


def resolve_reference(
    source: CredentialSource,
    *,
    instance: str,
    part: str,
    credentials: CredentialFile,
    env: Mapping[str, str],
    data_dir: Path,
) -> str:
    """The credential value a source names; a :class:`CredentialError` names only the source.

    A file source may not read one of MCParr's own files in ``data_dir`` (:func:`_read_reference`).
    """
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
            text = _read_reference(source.file, data_dir)
        except OwnDataError as error:
            raise OwnDataError(f"{where}: {error}") from None
        except (OSError, ValueError) as error:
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

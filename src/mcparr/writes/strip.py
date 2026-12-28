"""``mcparr config strip-writes``: take the ``writes`` section out of ``config.yaml``.

A release from before changes refuses to start with the section (PRD rule R6), so it is removed
before going back to one. Only its lines are cut: comments, order and quoting elsewhere stay as
they are, and so is the file's owner. The file as it was is copied first. Where the section cannot
be cut out without changing anything else, nothing is changed and the reason is said.
"""

from __future__ import annotations

import contextlib
import os
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import yaml
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

from mcparr import yamlstrict
from mcparr.config import CONFIG_FILE, MAX_CONFIG_BYTES
from mcparr.files import FileTooLargeError, read_regular

COPY_FILE: Final = "config.yaml.before-strip-writes"
_MAX_COPIES: Final = 100
_KEY: Final = "writes"


class StripError(Exception):
    """The section was not removed; the message says why."""


@dataclass(frozen=True)
class Stripped:
    removed: str
    copy: Path


def _end(node: Node, found: int) -> int:
    """Where the last thing written in ``node`` ends. A block collection's own end mark is at
    the next token, after any comment in between, so its parts are asked."""
    if isinstance(node, ScalarNode):
        written = node.end_mark.index > node.start_mark.index
        return max(found, node.end_mark.index) if written else found
    if isinstance(node, MappingNode) and not node.flow_style:
        for key, value in node.value:
            found = _end(value, _end(key, found))
        return found
    if isinstance(node, SequenceNode) and not node.flow_style:
        for item in node.value:
            found = _end(item, found)
        return found
    return max(found, node.end_mark.index)


def _cut(text: str) -> tuple[str, str] | None:
    """``text`` without the section, and what was cut; None where there is no section."""
    data = yamlstrict.load(text)
    if not isinstance(data, dict) or _KEY not in data:
        return None
    root = yaml.compose(text, Loader=yaml.SafeLoader)
    assert isinstance(root, MappingNode)  # noqa: S101 - the document loaded as a mapping
    found = [
        (key, value)
        for key, value in root.value
        if isinstance(key, ScalarNode) and key.value == _KEY
    ]
    if len(found) != 1:
        raise StripError("the writes section is not written on lines of its own")
    key, value = found[0]
    start = text.rfind("\n", 0, key.start_mark.index) + 1
    if text[start : key.start_mark.index].strip("\ufeff \t"):
        raise StripError("the writes section is not written on lines of its own")
    end = _end(value, key.end_mark.index)
    if not text[:end].endswith("\n"):
        newline = text.find("\n", end)
        end = len(text) if newline < 0 else newline + 1
    if start == 0 and text.startswith("\ufeff"):
        start = 1  # the mark that says how the file is encoded stays
    result = text[:start] + text[end:]
    rest = {name: value for name, value in data.items() if name != _KEY}
    after = yamlstrict.load(result)
    if (after if after is not None else {}) != rest:
        raise StripError("the writes section cannot be cut out without changing other settings")
    return result, text[start:end]


def _owner(path: Path) -> tuple[int, int]:
    info = path.stat()
    return info.st_uid, info.st_gid


def _give(fd: int, owner: tuple[int, int]) -> None:
    """Make the new file ``fd`` the old one's owner's: a run as root must not leave a file the
    server cannot read."""
    info = os.fstat(fd)
    if (info.st_uid, info.st_gid) == owner:
        return
    try:
        os.fchown(fd, *owner)
    except PermissionError:
        raise StripError(
            "config.yaml belongs to another user, and the new file cannot be given to them: "
            "run this as that user"
        ) from None


def _fill(fd: int, content: bytes, mode: int, owner: tuple[int, int]) -> None:
    with os.fdopen(fd, "wb") as handle:
        _give(handle.fileno(), owner)
        os.fchmod(handle.fileno(), mode)
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())


def _keep_copy(path: Path, content: bytes, mode: int, owner: tuple[int, int]) -> Path:
    """``content`` in a new file beside ``path``; an earlier copy is never written over."""
    for number in range(_MAX_COPIES):
        copy = path.with_name(COPY_FILE if number == 0 else f"{COPY_FILE}.{number}")
        try:
            fd = os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        except FileExistsError:
            continue
        try:
            _fill(fd, content, mode, owner)
        except BaseException:
            with contextlib.suppress(OSError):
                copy.unlink()
            raise
        return copy
    raise StripError("there are too many copies already; remove some")


def _replace(path: Path, raw: bytes, content: bytes, mode: int, owner: tuple[int, int]) -> None:
    """Put ``content`` in the place of ``path``, unless it no longer holds ``raw``."""
    fd, temp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        _fill(fd, content, mode, owner)
        if read_regular(path, MAX_CONFIG_BYTES) != raw:
            raise StripError("config.yaml changed while it was read")
        os.replace(temp, path)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(temp)


def strip_writes(data_dir: Path) -> Stripped | None:
    """Remove the section from ``config.yaml`` in ``data_dir``; None where there is none."""
    path = data_dir / CONFIG_FILE
    try:
        if path.is_symlink():
            # The file the link names, so the link (a mounted config, say) stays in place.
            path = path.resolve(strict=True)
        raw = read_regular(path, MAX_CONFIG_BYTES)
        cut = _cut(raw.decode("utf-8"))
        if cut is None:
            return None
        text, removed = cut
        mode = stat.S_IMODE(path.stat().st_mode)
        owner = _owner(path)
        copy = _keep_copy(data_dir / CONFIG_FILE, raw, mode, owner)
        try:
            _replace(path, raw, text.encode("utf-8"), mode, owner)
        except BaseException:
            with contextlib.suppress(OSError):
                copy.unlink()
            raise
    except FileNotFoundError:
        raise StripError("there is no config.yaml in the data directory") from None
    except (OSError, FileTooLargeError, UnicodeDecodeError) as error:
        raise StripError(f"config.yaml cannot be read or written: {type(error).__name__}") from None
    except (yaml.YAMLError, yamlstrict.StrictYamlError):
        raise StripError("config.yaml is not valid YAML") from None
    return Stripped(removed, copy)

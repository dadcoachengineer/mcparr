"""Bounded reads of files MCParr does not control (``config.yaml``, credential files, references).

A file is opened without blocking and read only if it is a regular file, and never past a size
cap, so a FIFO, a device or a huge file can neither hang a process nor exhaust its memory.
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path


class NotRegularFileError(OSError):
    """The path names a FIFO, a device, a socket or a directory."""


class FileTooLargeError(ValueError):
    """The file is larger than the cap."""


def read_regular(path: Path, max_bytes: int) -> bytes:
    """The bytes of the regular file at ``path`` (symbolic links followed), at most ``max_bytes``.

    Raises OSError (FileNotFoundError, NotRegularFileError, ...) or FileTooLargeError.
    """
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise NotRegularFileError(f"{path.name} is not a regular file")
        chunks: list[bytes] = []
        size = 0
        while size <= max_bytes:
            chunk = os.read(fd, max_bytes + 1 - size)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
    finally:
        os.close(fd)
    if size > max_bytes:
        raise FileTooLargeError(f"{path.name} is larger than {max_bytes} bytes")
    return b"".join(chunks)


def read_tail(path: Path, max_bytes: int) -> tuple[bytes, bool]:
    """The last ``max_bytes`` of the regular file at ``path``, and whether it began earlier.

    A log is read from its end: the most recent records are there, and a file of any size costs
    at most ``max_bytes``. Raises OSError (FileNotFoundError, NotRegularFileError, ...).
    """
    return _read_part(path, max_bytes, from_end=True)


def read_head(path: Path, max_bytes: int) -> tuple[bytes, bool]:
    """The first ``max_bytes`` of the regular file at ``path``, and whether it goes on.

    Raises OSError (FileNotFoundError, NotRegularFileError, ...).
    """
    return _read_part(path, max_bytes, from_end=False)


def _read_part(path: Path, max_bytes: int, *, from_end: bool) -> tuple[bytes, bool]:
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise NotRegularFileError(f"{path.name} is not a regular file")
        size = os.fstat(fd).st_size
        start = max(0, size - max_bytes) if from_end else 0
        os.lseek(fd, start, os.SEEK_SET)
        chunks: list[bytes] = []
        read = 0
        while read < max_bytes:
            chunk = os.read(fd, max_bytes - read)
            if not chunk:
                break
            chunks.append(chunk)
            read += len(chunk)
    finally:
        os.close(fd)
    return b"".join(chunks), (start > 0 if from_end else size > read)


class TooManyEntriesError(OSError):
    """The folder holds more entries than the cap."""


def file_names(folder: Path, max_entries: int) -> list[str]:
    """The names of the regular files in ``folder`` (not followed into links), at most
    ``max_entries`` entries of any kind.

    A folder is listed, never walked: no subfolder is entered. Raises OSError (FileNotFoundError,
    NotADirectoryError, TooManyEntriesError, ...).
    """
    names: list[str] = []
    with os.scandir(folder) as entries:
        for seen, entry in enumerate(entries, start=1):
            if seen > max_entries:
                raise TooManyEntriesError(f"{folder.name} holds more than {max_entries} entries")
            if entry.is_file(follow_symlinks=False):
                names.append(entry.name)
    return names


@dataclass(frozen=True)
class FoundFile:
    """A regular file found under a folder: its path from that folder, size and modified time."""

    parts: tuple[str, ...]
    size: int
    modified: float


def walk_files(folder: Path, max_depth: int, max_entries: int) -> tuple[list[FoundFile], bool]:
    """The regular files under ``folder`` and up to ``max_depth`` subfolders down, and whether
    every entry was seen.

    No link is followed, to a file or a folder. The walk stops after ``max_entries`` entries of
    any kind. A subfolder deeper than ``max_depth``, or one that cannot be read, is left out, and
    so is a file that goes before it is looked at; the first two make the listing incomplete.
    Raises OSError if ``folder`` itself cannot be listed.
    """
    found: list[FoundFile] = []
    complete = True
    seen = 0
    pending: list[tuple[tuple[str, ...], str]] = [((), os.fspath(folder))]
    while pending:
        where, path = pending.pop()
        try:
            with os.scandir(path) as entries:
                for entry in entries:
                    seen += 1
                    if seen > max_entries:
                        return found, False
                    if entry.is_dir(follow_symlinks=False):
                        if len(where) < max_depth:
                            pending.append(((*where, entry.name), entry.path))
                        else:
                            complete = False
                    elif entry.is_file(follow_symlinks=False):
                        try:
                            info = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        found.append(FoundFile((*where, entry.name), info.st_size, info.st_mtime))
        except OSError:
            if not where:
                raise
            complete = False
    return found, complete

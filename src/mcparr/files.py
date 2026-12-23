"""Bounded reads of files MCParr does not control (``config.yaml``, credential files, references).

A file is opened without blocking and read only if it is a regular file, and never past a size
cap, so a FIFO, a device or a huge file can neither hang a process nor exhaust its memory.
"""

from __future__ import annotations

import os
import stat
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import anyio.to_thread


class NotRegularFileError(OSError):
    """The path names a FIFO, a device, a socket or a directory."""


class FileTooLargeError(ValueError):
    """The file is larger than the cap."""


class FileReadsStuckError(OSError):
    """Too many file reads are under way (some may wait on a hung mount) to start another."""


# File reads that may run at once, across the process, counting reads whose call has ended but
# whose thread still waits on a hung mount (#186).
FILE_READS_AT_ONCE: Final = 8
_reads = threading.BoundedSemaphore(FILE_READS_AT_ONCE)


async def read_in_thread[*Args, Result](read: Callable[[*Args], Result], *args: *Args) -> Result:
    """``read(*args)`` in a worker thread, for a tool reading a mounted file or folder (#186).

    The read is abandoned when its call is cancelled (the call deadline), so a hung network mount
    holds neither the call nor the worker threads the rest of MCParr uses: an abandoned read goes
    on in the background and frees its place when the mount answers or fails. At most
    ``FILE_READS_AT_ONCE`` reads run at once, abandoned ones included; past that a read fails at
    once with :class:`FileReadsStuckError` rather than start another thread.
    """
    if not _reads.acquire(blocking=False):
        raise FileReadsStuckError("too many file reads are under way")
    # Whichever comes first takes it: the thread, which then frees the place when it ends, or a
    # cancel before the thread started, which frees it here.
    claim = threading.Lock()

    def run() -> Result:
        if not claim.acquire(blocking=False):  # cancelled before it started: its place is free
            raise FileReadsStuckError("the read was cancelled before it started")
        try:
            return read(*args)
        finally:
            _reads.release()

    try:
        return await anyio.to_thread.run_sync(run, abandon_on_cancel=True)
    except BaseException:
        if claim.acquire(blocking=False):
            _reads.release()
        raise


def read_regular(
    path: Path, max_bytes: int, *, check: Callable[[os.stat_result], None] | None = None
) -> bytes:
    """The bytes of the regular file at ``path`` (symbolic links followed), at most ``max_bytes``.

    ``check`` is called with the opened file's ``fstat`` before any byte is read, and may raise to
    refuse it: it judges the file that is read, not a path that may change after.

    Raises OSError (FileNotFoundError, NotRegularFileError, ...) or FileTooLargeError.
    """
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise NotRegularFileError(f"{path.name} is not a regular file")
        if check is not None:
            check(info)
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


def feed_regular(
    path: Path, max_bytes: int, feed: Callable[[bytes], None], *, chunk_bytes: int
) -> None:
    """Pass the bytes of the regular file at ``path`` (symbolic links followed) to ``feed``, in
    pieces of at most ``chunk_bytes``, so the whole file is never held at once.

    A file larger than ``max_bytes`` when it is opened is refused before any of it is read, and
    one that grows past it while it is read is refused there: so whoever ``feed`` gives the bytes
    to must keep nothing it was given if this raises. Raises OSError (FileNotFoundError,
    NotRegularFileError, ...) or FileTooLargeError.
    """
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise NotRegularFileError(f"{path.name} is not a regular file")
        if info.st_size > max_bytes:
            raise FileTooLargeError(f"{path.name} is larger than {max_bytes} bytes")
        size = 0
        while chunk := os.read(fd, min(chunk_bytes, max_bytes + 1 - size)):
            size += len(chunk)
            if size > max_bytes:
                raise FileTooLargeError(f"{path.name} is larger than {max_bytes} bytes")
            feed(chunk)
    finally:
        os.close(fd)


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


@contextmanager
def regular_file(path: Path) -> Iterator[int]:
    """An open descriptor of the regular file at ``path``, for reads at given places
    (:func:`read_at`): a log searched back from its end in parts is opened once. ``path`` itself
    is never followed if it is a link, even one swapped in after its folder was listed.

    Raises OSError (FileNotFoundError, NotRegularFileError, a link's ELOOP, ...).
    """
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise NotRegularFileError(f"{path.name} is not a regular file")
        yield fd
    finally:
        os.close(fd)


def read_at(fd: int, start: int, length: int) -> bytes:
    """At most ``length`` bytes of an open file from ``start``: fewer at its end."""
    chunks: list[bytes] = []
    read = 0
    while read < length:
        chunk = os.pread(fd, length - read, start + read)
        if not chunk:
            break
        chunks.append(chunk)
        read += len(chunk)
    return b"".join(chunks)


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


_FOLDER: Final = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0)
# A subfolder is never a link: one swapped in after the folder was listed is refused, not followed.
_SUBFOLDER: Final = _FOLDER | os.O_NOFOLLOW


@dataclass(frozen=True)
class FoundFile:
    """A regular file found under a folder: its path from that folder, size and modified time."""

    parts: tuple[str, ...]
    size: int
    modified: float


def walk_files(folder: Path, max_depth: int, max_entries: int) -> tuple[list[FoundFile], bool]:
    """The regular files under ``folder`` and up to ``max_depth`` subfolders down, and whether
    every entry was seen.

    ``folder`` is opened as given, and no link under it is followed, to a file or a folder: each
    subfolder is opened from its parent's open descriptor and refused if it is a link, even one
    swapped in after it was listed. The walk stops after ``max_entries`` entries of any kind. A
    subfolder deeper than ``max_depth`` or one that cannot be read is left out, and so is an entry
    whose type or size cannot be told; each makes the listing incomplete. An entry that goes before
    it is looked at is left out too. Raises OSError if ``folder`` itself cannot be listed.
    """
    found: list[FoundFile] = []
    complete = True
    seen = 0

    def scan(fd: int, where: tuple[str, ...]) -> bool:
        """Adds the files under the open folder ``fd``; False once the entry cap is passed."""
        nonlocal complete, seen
        folders: list[str] = []
        with os.scandir(fd) as entries:
            for entry in entries:
                seen += 1
                if seen > max_entries:
                    return False
                try:
                    is_folder = entry.is_dir(follow_symlinks=False)
                    is_file = not is_folder and entry.is_file(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                except OSError:
                    complete = False
                    continue
                if is_folder:
                    if len(where) < max_depth:
                        folders.append(entry.name)
                    else:
                        complete = False
                elif is_file:
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    except OSError:
                        complete = False
                        continue
                    found.append(FoundFile((*where, entry.name), info.st_size, info.st_mtime))
        for name in folders:
            try:
                child = os.open(name, _SUBFOLDER, dir_fd=fd)
            except FileNotFoundError:
                continue
            except OSError:
                complete = False
                continue
            try:
                if not scan(child, (*where, name)):
                    return False
            except OSError:
                complete = False
            finally:
                os.close(child)
        return True

    top = os.open(folder, _FOLDER)
    try:
        if not scan(top, ()):
            return found, False
    finally:
        os.close(top)
    return found, complete

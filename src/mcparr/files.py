"""Bounded reads of files MCParr does not control (``config.yaml``, credential files, references).

A file is opened without blocking and read only if it is a regular file, and never past a size
cap, so a FIFO, a device or a huge file can neither hang a process nor exhaust its memory.
"""

from __future__ import annotations

import os
import stat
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

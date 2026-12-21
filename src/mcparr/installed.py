"""The MCParr release installed on disk now, which ``stack_health`` compares with the running one
(#315).

A process answers as the release it started as. After an upgrade in place, the release on disk is
newer, and the process says so only if it reads its own metadata again. The standard library's
``importlib.metadata`` keeps each folder's listing until the folder's modification time changes, and
searches every folder on the import path, so this reads MCParr's own ``dist-info`` folder directly.
"""

from __future__ import annotations

import os
import stat
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path
from typing import Final

from mcparr.files import NotRegularFileError

NAME: Final = "mcparr"
# The headers of METADATA, where Version is, end at its first blank line, near the top.
MAX_HEADER_BYTES: Final = 16 * 1024


def _install_folder() -> Path | None:
    try:
        located = distribution(NAME).locate_file("")
    except PackageNotFoundError:
        return None
    return located if isinstance(located, Path) else None


# The folder that held MCParr's dist-info when this process started.
INSTALL_FOLDER: Final = _install_folder()


def _read_start(path: Path) -> bytes:
    """At most ``MAX_HEADER_BYTES`` from the start of the regular file at ``path``. Opened without
    blocking and checked to be a regular file, so a pipe or device in its place is refused."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise NotRegularFileError(f"{path.name} is not a regular file")
        return os.read(fd, MAX_HEADER_BYTES)
    finally:
        os.close(fd)


def installed_version(folder: Path | None = INSTALL_FOLDER) -> str | None:
    """The version of the one MCParr installed in ``folder``, read from its METADATA now, or None
    when there is no single MCParr there (during an upgrade, say) or its version can't be read.

    Lists the names in ``folder``, to find MCParr's own ``mcparr-*.dist-info`` folder, reads the
    start of that folder's METADATA, and keeps or returns nothing else. It blocks on a slow disk, so
    ``stack_health`` runs it in a worker thread with a deadline. The caller checks the value's form.
    """
    if folder is None:
        return None
    try:
        found = list(folder.glob(f"{NAME}-*.dist-info"))
        if len(found) != 1:
            return None
        head = _read_start(found[0] / "METADATA")
    except OSError:
        return None
    for line in head.decode("utf-8", errors="replace").splitlines():
        if not line.strip():
            break
        if line[0] in " \t":  # a folded continuation of the header before
            continue
        name, colon, value = line.partition(":")
        if colon and name.strip().lower() == "version":
            return value.strip()
    return None

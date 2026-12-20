"""The MCParr release installed on disk now, which ``stack_health`` compares with the running one
(#315).

A process answers as the release it started as. After an upgrade in place, the release on disk is
newer, and the process says so only if it reads its own metadata again. The standard library's
``importlib.metadata`` keeps each folder's listing until the folder's modification time changes, and
searches every folder on the import path, so this reads MCParr's own ``dist-info`` folder directly.
"""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path
from typing import Final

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


def installed_version(folder: Path | None = INSTALL_FOLDER) -> str | None:
    """The version of the one MCParr installed in ``folder``, read from its METADATA now, or None
    when there is no single MCParr there (during an upgrade, say) or its version can't be read.

    Lists only the names of ``folder``'s ``mcparr-*.dist-info`` entries and reads the start of one
    file. The caller checks the value's form.
    """
    if folder is None:
        return None
    try:
        found = list(folder.glob(f"{NAME}-*.dist-info"))
        if len(found) != 1:
            return None
        with (found[0] / "METADATA").open("rb") as file:
            head = file.read(MAX_HEADER_BYTES)
    except OSError:
        return None
    for line in head.decode("utf-8", errors="replace").splitlines():
        if not line.strip():
            break
        name, colon, value = line.partition(":")
        if colon and name.strip().lower() == "version":
            return value.strip()
    return None

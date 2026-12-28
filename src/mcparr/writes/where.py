"""Where an exception was raised, for a log that must not hold its message."""

from __future__ import annotations

import traceback
from pathlib import Path


def where(error: BaseException) -> str:
    """Where ``error`` was raised, as file names and lines: its message may hold an address, a
    key or an app's text, so it is never written to the log."""
    frames = traceback.extract_tb(error.__traceback__)[-4:]
    return " < ".join(f"{Path(f.filename).name}:{f.lineno}" for f in reversed(frames)) or "?"

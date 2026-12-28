"""Health messages: what Home and ``stack_health`` report about MCParr itself (PRD section
7).

A message is set under a key (for example ``config`` or ``binding:sonarr-main``) and cleared under
the same key when the condition ends. Messages are written by MCParr's code, never copied from a
service.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from enum import StrEnum


class Severity(StrEnum):
    INFO = "info"
    """Nothing to act on: something worth knowing that works as intended."""
    WARNING = "warning"
    ERROR = "error"


@dataclass(frozen=True)
class HealthMessage:
    key: str
    severity: Severity
    message: str
    until: float | None = None
    """The Unix time the condition ends, where that is known."""


class Health:
    """The current health messages of this process."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._messages: dict[str, HealthMessage] = {}
        self._ends: dict[str, float] = {}

    def set(
        self, key: str, severity: Severity, message: str, *, until: float | None = None
    ) -> None:
        """Set a message; one with ``until`` (a Unix time) is no longer reported from then on, for
        a condition known to end then (#281)."""
        with self._lock:
            self._messages[key] = HealthMessage(key, severity, message, until)
            if until is None:
                self._ends.pop(key, None)
            else:
                self._ends[key] = until

    def clear(self, key: str) -> None:
        with self._lock:
            self._messages.pop(key, None)
            self._ends.pop(key, None)

    def clear_prefix(self, prefix: str) -> None:
        with self._lock:
            for key in [k for k in self._messages if k.startswith(prefix)]:
                del self._messages[key]
                self._ends.pop(key, None)

    def messages(self) -> list[HealthMessage]:
        now = time.time()
        with self._lock:
            ended = {key for key, until in self._ends.items() if until <= now}
            current = [m for m in self._messages.values() if m.key not in ended]
            return sorted(current, key=lambda m: m.key)

"""Health messages: what System, Status and ``stack_health`` report about MCParr itself (PRD section
7).

A message is set under a key (for example ``config`` or ``binding:sonarr-main``) and cleared under
the same key when the condition ends. Messages are written by MCParr's code, never copied from a
service.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from enum import StrEnum


class Severity(StrEnum):
    WARNING = "warning"
    ERROR = "error"


@dataclass(frozen=True)
class HealthMessage:
    key: str
    severity: Severity
    message: str


class Health:
    """The current health messages of this process."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._messages: dict[str, HealthMessage] = {}

    def set(self, key: str, severity: Severity, message: str) -> None:
        with self._lock:
            self._messages[key] = HealthMessage(key, severity, message)

    def clear(self, key: str) -> None:
        with self._lock:
            self._messages.pop(key, None)

    def clear_prefix(self, prefix: str) -> None:
        with self._lock:
            for key in [k for k in self._messages if k.startswith(prefix)]:
                del self._messages[key]

    def messages(self) -> list[HealthMessage]:
        with self._lock:
            return sorted(self._messages.values(), key=lambda m: m.key)

"""Reload on change (PRD section 7).

Every MCParr process watches ``config.yaml``, the credential file and every referenced credential
file. When one changes, it loads the whole runtime again. On success it hands the new runtime to the
caller, which rebuilds its tool registry and notifies its MCP clients; on failure it keeps the
running configuration and raises a health message until a later load succeeds.

Watching is by polling a fingerprint (size, modification time and SHA-256) of each file, so it needs
no platform file-watching support and sees a replace-by-rename.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Final

import anyio

from mcparr.config import ConfigError
from mcparr.credentials import CredentialError
from mcparr.health import Health, Severity
from mcparr.runtime import Runtime

HEALTH_KEY: Final = "config"
DEFAULT_INTERVAL_SECONDS: Final = 2.0

type Fingerprint = tuple[int, int, str] | None

_log = logging.getLogger("mcparr.reload")


def fingerprint(path: Path) -> Fingerprint:
    """Size, modification time and content hash of ``path``; None if it cannot be read."""
    try:
        info = path.stat()
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None
    return info.st_size, info.st_mtime_ns, digest


class Reloader:
    """Loads a new runtime when a watched file changes; keeps the old one if the load fails."""

    def __init__(
        self,
        runtime: Runtime,
        load: Callable[[], Runtime],
        on_change: Callable[[Runtime], None],
        health: Health,
    ) -> None:
        self.runtime = runtime
        self._load = load
        self._on_change = on_change
        self._health = health
        self._seen = self._fingerprints(runtime.watched)

    @staticmethod
    def _fingerprints(paths: Sequence[Path]) -> dict[Path, Fingerprint]:
        return {path: fingerprint(path) for path in paths}

    def _poll(self) -> Runtime | None:
        """A new runtime if a watched file changed and loads; otherwise None."""
        current = self._fingerprints(list(self._seen))
        if current == self._seen:
            return None
        self._seen = current
        try:
            runtime = self._load()
        except (ConfigError, CredentialError) as error:
            self._health.set(
                HEALTH_KEY,
                Severity.ERROR,
                f"configuration not reloaded, the running one is kept: {error}",
            )
            _log.warning("configuration not reloaded: %s", error)
            return None
        self._seen = self._fingerprints(runtime.watched)
        return runtime

    def _apply(self, runtime: Runtime) -> None:
        self.runtime = runtime
        self._health.clear(HEALTH_KEY)
        self._on_change(runtime)
        _log.info("configuration reloaded")

    def check(self) -> bool:
        """Reload if a watched file changed. Returns True if a new runtime was applied."""
        runtime = self._poll()
        if runtime is None:
            return False
        self._apply(runtime)
        return True

    async def run(self, interval: float = DEFAULT_INTERVAL_SECONDS) -> None:
        """Check forever, every ``interval`` seconds: load in a worker thread, apply on the loop."""
        while True:
            await anyio.sleep(interval)
            runtime = await anyio.to_thread.run_sync(self._poll)
            if runtime is not None:
                self._apply(runtime)

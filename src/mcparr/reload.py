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
import stat
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Final

import anyio

from mcparr.config import ConfigError
from mcparr.credentials import CredentialError
from mcparr.files import FileTooLargeError, NotRegularFileError, read_regular
from mcparr.health import Health, Severity
from mcparr.runtime import Runtime, carry_changed

HEALTH_KEY: Final = "config"
DEFAULT_INTERVAL_SECONDS: Final = 2.0
MAX_HASHED_BYTES: Final = 1024 * 1024

type Fingerprint = tuple[int, int, str] | None

_log = logging.getLogger("mcparr.reload")


def fingerprint(path: Path) -> Fingerprint:
    """Size, modification time and content hash of ``path``; None if it cannot be read.

    Only a regular file up to 1 MiB is hashed; anything else is fingerprinted by its metadata.
    """
    try:
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_HASHED_BYTES:
            return info.st_size, info.st_mtime_ns, f"mode:{info.st_mode}"
        digest = hashlib.sha256(read_regular(path, MAX_HASHED_BYTES)).hexdigest()
    except (NotRegularFileError, FileTooLargeError):
        return info.st_size, info.st_mtime_ns, "changed"
    except (OSError, ValueError):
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
        watch: Callable[[], Sequence[Path]] | None = None,
        notify: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.runtime = runtime
        self._load = load
        self._on_change = on_change
        self._notify = notify
        self._health = health
        self._watch = watch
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
            if runtime.credentials.install_secret != self.runtime.credentials.install_secret:
                raise CredentialError(
                    "the credential file now holds a different install secret; restore the "
                    "original, or restart MCParr to accept it"
                )
        except (ConfigError, CredentialError) as error:
            self._refuse(str(error))
            return None
        except Exception as error:  # noqa: BLE001 - a failed reload must keep the running config
            _log.exception("configuration not reloaded")
            self._refuse(f"unexpected {type(error).__name__}; see MCParr's log")
            return None
        self._seen = self._fingerprints(runtime.watched)
        # A credential that changed is still held for a while: old log lines may hold it (#148).
        return carry_changed(self.runtime, runtime)

    def _refuse(self, reason: str) -> None:
        """Keep the running runtime, say why, and also watch the files the failed config names."""
        self._health.set(
            HEALTH_KEY,
            Severity.ERROR,
            f"configuration not reloaded, the running one is kept: {reason}",
        )
        _log.warning("configuration not reloaded: %s", reason)
        if self._watch is None:
            return
        try:
            extra = [path for path in self._watch() if path not in self._seen]
        except Exception:  # noqa: BLE001 - watching is best effort; the loop must not die
            _log.exception("files named by the failed configuration are not watched")
            return
        for path in extra:
            self._seen[path] = fingerprint(path)

    def _apply(self, runtime: Runtime) -> bool:
        try:
            self._on_change(runtime)
        except Exception as error:  # noqa: BLE001 - a failed apply must keep the running config
            _log.exception("configuration not applied")
            self._refuse(f"unexpected {type(error).__name__} while applying; see MCParr's log")
            return False
        self.runtime = runtime
        self._health.clear(HEALTH_KEY)
        _log.info("configuration reloaded")
        return True

    def check(self) -> bool:
        """Reload if a watched file changed. Returns True if a new runtime was applied."""
        runtime = self._poll()
        if runtime is None:
            return False
        return self._apply(runtime)

    async def run(self, interval: float = DEFAULT_INTERVAL_SECONDS) -> None:
        """Check forever, every ``interval`` seconds: load in a worker thread, apply on the loop.

        After a new runtime is applied, ``notify`` (if given) is awaited, to tell MCP clients.
        """
        while True:
            await anyio.sleep(interval)
            runtime = await anyio.to_thread.run_sync(self._poll)
            if runtime is None or not self._apply(runtime) or self._notify is None:
                continue
            try:
                await self._notify()
            except Exception:  # noqa: BLE001 - a lost notification must not end reloading
                _log.exception("clients not told about the new tool list")

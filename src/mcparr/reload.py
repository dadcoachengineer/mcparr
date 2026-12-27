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
import threading
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Final

import anyio

from mcparr.config import ConfigError
from mcparr.credentials import CredentialError
from mcparr.files import FileTooLargeError, NotRegularFileError, read_regular
from mcparr.health import Health, Severity
from mcparr.masking_audit import widens
from mcparr.runtime import Runtime, carry_changed

HEALTH_KEY: Final = "config"
DEFAULT_INTERVAL_SECONDS: Final = 2.0
MAX_HASHED_BYTES: Final = 1024 * 1024
# How long telling MCP clients about a new tool list may take before it is given up.
NOTIFY_SECONDS: Final = 10.0

type Fingerprint = tuple[int, int, str] | None
# Logs a runtime's masking policy. It gets the runtime and a test that its config file has not
# changed since it was read, and returns False, having logged nothing, if the test fails.
type Audit = Callable[[Runtime, Callable[[], bool]], bool]

# What a file is marked with to be read again at the next poll.
_RETRY: Final[Fingerprint] = (-1, -1, "retry")

_log = logging.getLogger("mcparr.reload")


async def tell_in_time(notify: Callable[[], Awaitable[None]]) -> None:
    """Tell MCP clients with ``notify``. A client that does not answer is given up on after
    :data:`NOTIFY_SECONDS`, so that the caller's loop goes on."""
    try:
        with anyio.fail_after(NOTIFY_SECONDS):
            await notify()
    except Exception:  # noqa: BLE001 - a lost notification must not end the caller's loop
        _log.exception("clients not told about the new tool list")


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
        audit: Audit | None = None,
    ) -> None:
        self.runtime = runtime
        self._audit = audit
        self._unchanged: Callable[[], bool] = lambda: True
        # A served runtime whose masking policy could not be logged (a narrowing), and the test
        # that its file is unchanged; logged at a later poll.
        self._unlogged: tuple[Runtime, Callable[[], bool]] | None = None
        # The last reason a load, a log write or an apply was refused. Asked again for the same
        # reason (a widening held back by a locked database, poll after poll), the warning and the
        # health message are not repeated.
        self._last_refusal: str | None = None
        # Loading and logging run in a worker thread, one at a time.
        self._busy = threading.Lock()
        # The runtime that load_and_log returned and that is not served yet. A reload that gave
        # up waiting for the worker thread leaves it here for the next one to serve.
        self._ready: Runtime | None = None
        # Reloads, the poll's and a save's, run one at a time, from the load to the notice.
        self._turn = anyio.Lock()
        # Set when a runtime was served and clients have not been told about the tool list.
        # :meth:`tell_clients` says it, in the poll's loop: the answer to a save never waits for a
        # client.
        self._to_tell = False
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
        """A new runtime if a watched file changed and loads, and none changed again meanwhile;
        otherwise None."""
        self._log_unlogged()
        current = self._fingerprints(list(self._seen))
        if current == self._seen:
            return None
        self._seen = current
        config = self.runtime.watched[0]
        before = current.get(config)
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
            # Not the file's own contents (an unreadable file, a full disk): the file may be fine,
            # so it is read again at the next poll. The log and the health message say it once.
            reason = f"unexpected {type(error).__name__}; see MCParr's log"
            if reason != self._last_refusal:
                _log.exception("configuration not reloaded")
            self._refuse(reason, once=True)
            self.retry()
            return None
        after = self._fingerprints(runtime.watched)
        if any(after.get(path, seen) != seen for path, seen in current.items()):
            # A file was written while it was loaded, so what was read may be half of it (an editor
            # empties a file and then writes it). It is not served, and the next poll reads the
            # files again, as ``_seen`` holds what they were before this load (#445).
            return None
        self._seen = after
        self._unchanged = lambda: fingerprint(config) == before
        # A credential that changed is still held for a while: old log lines may hold it (#148).
        return carry_changed(self.runtime, runtime)

    def _refuse(self, reason: str, *, once: bool = False, watch: bool = True) -> None:
        """Keep the running runtime, say why, and also watch the files the failed config names.
        With ``once``, nothing is said again if the last refusal had this very reason. Without
        ``watch``, no file is looked at: for the event loop, which a slow disk must not hold."""
        if once and reason == self._last_refusal:
            return
        self._last_refusal = reason
        self._health.set(
            HEALTH_KEY,
            Severity.ERROR,
            f"configuration not reloaded, the running one is kept: {reason}",
        )
        _log.warning("configuration not reloaded: %s", reason)
        if self._watch is None or not watch:
            return
        try:
            extra = [path for path in self._watch() if path not in self._seen]
        except Exception:  # noqa: BLE001 - watching is best effort; the loop must not die
            _log.exception("files named by the failed configuration are not watched")
            return
        for path in extra:
            self._seen[path] = fingerprint(path)

    def retry(self) -> None:
        """Read the config file again at the next poll, though it has not changed: the runtime
        being served was held back because its policy could not be logged."""
        self._seen[self.runtime.watched[0]] = _RETRY

    def missed(self, before: Fingerprint) -> bool:
        """Whether the config file has changed since ``before``, its fingerprint from before the
        runtime a process starts with was read, and this first looked at it: a change that no
        poll would find (#445)."""
        return self._seen[self.runtime.watched[0]] != before

    def _log_unlogged(self) -> None:
        """Log a served policy that could not be logged when it was served, once the log works.
        A file that has changed since is logged by its newer reading, which also holds this."""
        if self._unlogged is None or self._audit is None:
            return
        runtime, unchanged = self._unlogged
        try:
            self._audit(runtime, unchanged)
        except Exception as error:  # noqa: BLE001 - try again at the next poll
            _log.warning("masking change still not logged: %s", type(error).__name__)
            return
        self._unlogged = None

    def _log_masking(self, runtime: Runtime) -> bool:
        """Log the runtime's masking policy before it is served, so no setting takes effect before
        it can be logged. False means do not serve it now. A file that changed again since it was
        read is read again at the next poll. If the log cannot be written, a policy that shows
        nothing more than the running one is served all the same, and one that shows more waits."""
        if self._audit is None:
            return True
        try:
            if self._audit(runtime, self._unchanged):
                return True
        except Exception as error:  # noqa: BLE001 - a log that cannot be written must not stop a narrowing
            if not widens(self.runtime.policy, runtime.policy):
                _log.warning("masking change not logged: %s", type(error).__name__)
                self._unlogged = (runtime, self._unchanged)
                return True
            self._refuse(
                f"{type(error).__name__} while logging a masking change; see MCParr's log",
                once=True,
            )
        self.retry()
        return False

    def load_and_log(self) -> Runtime | None:
        """The part of a reload that touches the disk and the database: for a worker thread, never
        the event loop. Loads a changed config and logs its masking policy. Returns the runtime to
        serve, or None if nothing changed or it must not be served now (a load that failed, a file
        that changed again, a log that cannot be written for a policy that shows more). Logged
        first, then served: no policy that shows more is returned before it is logged."""
        with self._busy:
            runtime = self._poll()
            if runtime is None or not self._log_masking(runtime):
                return None
            self._ready = runtime
            return runtime

    def serve(self, runtime: Runtime) -> bool:
        """Serve a runtime that :meth:`load_and_log` returned: for the event loop, with no disk or
        database access of its own beyond what ``on_change`` does. True if it is now served.

        If ``on_change`` fails, the log already holds this runtime's policy, so the running one
        stays and the file is read again at the next poll. That poll logs nothing (the policy is
        the logged one) and tries to serve it again."""
        try:
            self._on_change(runtime)
        except Exception as error:  # noqa: BLE001 - a failed apply must keep the running config
            _log.exception("configuration not applied")
            self._refuse(
                f"unexpected {type(error).__name__} while applying; see MCParr's log", once=True
            )
            self.retry()
            return False
        self.runtime = runtime
        if self._ready is runtime:
            self._ready = None
        self._last_refusal = None
        self._health.clear(HEALTH_KEY)
        _log.info("configuration reloaded")
        return True

    def check(self) -> bool:
        """Reload if a watched file changed, all in the calling thread. Returns True if a new
        runtime was applied."""
        runtime = self.load_and_log()
        return runtime is not None and self.serve(runtime)

    def settled(self) -> bool:
        """Whether the files that are watched are as the served runtime was read from them, and no
        refusal stands: what a save that asked for a reload can tell the person. False, without
        waiting, while a worker thread is still at work."""
        if not self._busy.acquire(blocking=False):
            return False
        try:
            return (
                self._ready is None
                and self._last_refusal is None
                and self._fingerprints(list(self._seen)) == self._seen
            )
        finally:
            self._busy.release()

    async def reload(self, timeout: float | None = None) -> bool:
        """Look for a change now, as the poll does: load and log in a worker thread, serve on the
        loop. One reload at a time, whoever asks: a save that comes while the poll is at work waits
        for it, then looks again. Returns whether the served runtime is the one of the files now
        (:meth:`settled`). Raises ``TimeoutError`` if waiting for its turn and the load take longer
        than ``timeout`` seconds: the worker thread then finishes on its own, the next reload
        serves what it loaded, and the health message says the change is waiting. MCP clients are
        not waited for: see :meth:`tell_clients`."""
        try:
            return await self._cycle(timeout, ask=True)
        except TimeoutError:
            self._refuse(
                "the change is saved and is applied as soon as it can be", once=True, watch=False
            )
            raise

    async def _cycle(self, timeout: float | None, *, ask: bool = False) -> bool:
        """One reload. With ``ask``, returns whether it :meth:`settled`: asked before the turn is
        given up, as the next reload at work would make the answer no, and False if the disk takes
        longer than what is left of ``timeout``."""
        end = None if timeout is None else anyio.current_time() + timeout

        def left() -> float | None:
            return None if end is None else max(0.0, end - anyio.current_time())

        with anyio.fail_after(left()):
            await self._turn.acquire()
        try:
            with anyio.fail_after(left()):
                await anyio.to_thread.run_sync(self.load_and_log, abandon_on_cancel=True)
            runtime, self._ready = self._ready, None
            if runtime is not None and self.serve(runtime):
                self._to_tell = True
            settled = False
            if ask:
                with anyio.move_on_after(left()):
                    settled = await anyio.to_thread.run_sync(self.settled, abandon_on_cancel=True)
            return settled
        finally:
            self._turn.release()

    async def tell_clients(self) -> None:
        """Tell MCP clients that the tool list changed, if a runtime was served since they were
        told. A client that does not answer is given up on after :data:`NOTIFY_SECONDS`."""
        if not self._to_tell or self._notify is None:
            return
        self._to_tell = False
        await tell_in_time(self._notify)

    async def run(self, interval: float = DEFAULT_INTERVAL_SECONDS) -> None:
        """Check forever, every ``interval`` seconds, as :meth:`reload` does, and tell MCP clients
        of a new tool list, whether the poll or a save served it."""
        while True:
            await anyio.sleep(interval)
            await self._cycle(None)
            await self.tell_clients()

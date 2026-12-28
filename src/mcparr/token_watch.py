"""The bearer tokens in force, read apart from ``config.yaml`` (#464).

A reload of the whole configuration that fails keeps the old state, so a token revoked meanwhile
would go on working for as long as the file stayed broken. The tokens are therefore read on their
own, from the credential file (``default``'s hash) and ``tokens.json`` (the rest), and a fault in
one of the other files never reaches them.

Three things bring a change in: a request or an open response asks for :attr:`TokenWatch.current`,
which compares the two files' metadata with what was read and reads them again if one differs (two
``stat`` calls); this server's own web interface calls :meth:`TokenWatch.refresh` before it
answers, so its own change is in force when the answer is given; and :meth:`TokenWatch.run` polls
the files' contents every 2 seconds, which finds a change the metadata did not show (a file
rewritten in place with the same size and modification time).

A ``default`` whose hash cannot be checked against the credential file is ``read``.

A ``tokens.json`` that cannot be used leaves ``default`` alone in force and refuses every named
token (closed): none that was revoked can come back, and the health message says so. A credential
file that cannot be read keeps the ``default`` hash last read.
"""

from __future__ import annotations

import dataclasses
import logging
import os
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import anyio

from mcparr.credentials import CREDENTIAL_FILE, CredentialError, open_credential_file
from mcparr.reload import Fingerprint, fingerprint
from mcparr.tokens import (
    DEFAULT_NAME,
    TOKENS_FILE,
    TokenError,
    TokenSet,
    default_only,
    load_tokens,
)
from mcparr.writes.classes import Tier

POLL_SECONDS: Final = 2.0
# What to do about a token file that cannot be used. Said once, here, for health and for ``check``.
REPAIR_HINT: Final = (
    "Repair the file, or remove it and make the tokens again with `mcparr token make NAME`"
)

type _Stat = tuple[int, int, int] | None

_log = logging.getLogger("mcparr.tokens")


def _stat(path: Path) -> _Stat:
    try:
        info = os.stat(path, follow_symlinks=False)
    except OSError:
        return None
    return info.st_ino, info.st_mtime_ns, info.st_size


@dataclass(frozen=True)
class _Read:
    """What one look at the two files found. All of it belongs together, so it is replaced as a
    whole and never changed."""

    tokens: TokenSet
    # What is wrong, as a sentence with no value in it: None while both files are usable.
    problem: str | None
    # The metadata and the contents, both taken before the files were read, so that a change made
    # during the read is seen by the next look.
    stats: tuple[_Stat, _Stat]
    contents: tuple[Fingerprint, Fingerprint]


class TokenWatch:
    """The tokens in force now, and what is wrong with the files they come from, if anything.

    Any thread may ask. A read takes no lock, so no one waits for another's read of a slow disk.
    What it found is published whole, and only if no read that began later has published: no
    caller is given a list older than the files were when it asked."""

    def __init__(self, data_dir: Path, on_change: Callable[[], None] | None = None) -> None:
        self._data_dir = data_dir
        self.on_change = on_change
        # Held only to hand over what was read, never while reading or telling.
        self._lock = threading.Lock()
        # The reads begun so far, the last of them to publish, and the last to read the
        # credential file, with the hash it found there.
        self._begun = 0
        self._published = 0
        self._hash_read = 0
        self._default_hash: str | None = None
        # The changes not yet told, each with the problem to log for it, and whether a thread is
        # telling them.
        self._untold: deque[str | None] = deque()
        self._telling = False
        self._read = _Read(TokenSet(), None, (None, None), (None, None))
        self.refresh()

    def _stats(self) -> tuple[_Stat, _Stat]:
        return (
            _stat(self._data_dir / CREDENTIAL_FILE),
            _stat(self._data_dir / TOKENS_FILE),
        )

    def _fingerprints(self) -> tuple[Fingerprint, Fingerprint]:
        return (
            fingerprint(self._data_dir / CREDENTIAL_FILE),
            fingerprint(self._data_dir / TOKENS_FILE),
        )

    @property
    def current(self) -> TokenSet:
        """The tokens in force. Reads the two files again if either has changed since."""
        return self.snapshot()[0]

    @property
    def problem(self) -> str | None:
        """What was wrong at the last read."""
        return self._read.problem

    def snapshot(self) -> tuple[TokenSet, str | None]:
        """:attr:`current` with the problem of the same read."""
        read = self._read
        if self._stats() != read.stats:
            read = self._look()
        return read.tokens, read.problem

    def refresh(self) -> TokenSet:
        """Read both files now. For the writer of a change, which must be in force before it
        answers."""
        return self._look().tokens

    def _look(self) -> _Read:
        """Read both files, publish what they hold and tell of a change. Returns what is
        published after the telling: this read, or one that began after it (``on_change`` may
        itself make one)."""
        with self._lock:
            self._begun += 1
            number = self._begun
        found = self._load(number)
        with self._lock:
            if number > self._published:
                self._published = number
                before, self._read = self._read, found
                if (before.tokens, before.problem) != (found.tokens, found.problem):
                    new = found.problem if found.problem != before.problem else None
                    self._untold.append(new)
        self._tell()
        return self._read

    def _load(self, number: int) -> _Read:
        stats = self._stats()
        contents = self._fingerprints()
        problems: list[str] = []
        unchecked = False
        try:
            digest = open_credential_file(self._data_dir, create=False).mcp_token_sha256
        except CredentialError as error:
            unchecked = True
            with self._lock:
                digest = self._default_hash
            problems.append(
                "the credential file cannot be read, so the default token last read is kept, and "
                f"is read-only meanwhile: {error}"
            )
        else:
            # Kept at once, so that a later read which cannot open the file has it. The newest
            # read is the one that began last, not the one that got to the file last: a read
            # that began earlier never puts its hash over this one.
            with self._lock:
                if number > self._hash_read:
                    self._hash_read, self._default_hash = number, digest
        try:
            tokens = load_tokens(self._data_dir, digest)
        except TokenError as error:
            tokens = default_only(digest)
            problems.append(
                f"{TOKENS_FILE} cannot be used, so every named token is refused and only the "
                f"default token works: {error}. {REPAIR_HINT}"
            )
        if unchecked:
            # Whether default is still the token its tier was given to cannot be told.
            tokens = TokenSet(
                tuple(
                    dataclasses.replace(t, tier=Tier.READ) if t.id == DEFAULT_NAME else t
                    for t in tokens.tokens
                )
            )
        return _Read(tokens, "; ".join(problems) or None, stats, contents)

    def _tell(self) -> None:
        """Log and call :attr:`on_change` for each change published, once each, one at a time and
        with no lock held. A thread that finds another telling leaves its change to that one and
        goes on, as does ``on_change`` itself where it looks at the files again. An
        ``on_change`` that raises is logged, and the changes behind it are still told."""
        with self._lock:
            if self._telling:
                return
            self._telling = True
        try:
            while True:
                with self._lock:
                    if not self._untold:
                        self._telling = False
                        return
                    problem = self._untold.popleft()
                if problem is not None:
                    _log.error("%s", problem)
                if self.on_change is not None:
                    try:
                        self.on_change()
                    except Exception:  # noqa: BLE001 - the changes behind it are still told
                        _log.exception("a change of the tokens was not passed on")
        except BaseException:
            with self._lock:
                self._telling = False
            raise

    async def run(self) -> None:
        """Poll the files' contents, for a change their metadata did not show."""
        while True:
            await anyio.sleep(POLL_SECONDS)
            contents = await anyio.to_thread.run_sync(self._fingerprints)
            if contents != self._read.contents:
                self.refresh()

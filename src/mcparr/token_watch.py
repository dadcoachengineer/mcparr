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

A ``tokens.json`` that cannot be used leaves ``default`` alone in force and refuses every named
token (closed): none that was revoked can come back, and the health message says so. A credential
file that cannot be read keeps the ``default`` hash last read.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from pathlib import Path
from typing import Final

import anyio

from mcparr.credentials import CREDENTIAL_FILE, CredentialError, open_credential_file
from mcparr.reload import Fingerprint, fingerprint
from mcparr.tokens import TOKENS_FILE, TokenError, TokenSet, default_only, load_tokens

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


class TokenWatch:
    """The tokens in force now, and what is wrong with the files they come from, if anything."""

    def __init__(self, data_dir: Path, on_change: Callable[[], None] | None = None) -> None:
        self._data_dir = data_dir
        self.on_change = on_change
        self._default_hash: str | None = None
        self._set = TokenSet()
        self._stats: tuple[_Stat, _Stat] = (None, None)
        self._contents = (
            fingerprint(data_dir / CREDENTIAL_FILE),
            fingerprint(data_dir / TOKENS_FILE),
        )
        # What is wrong, as a sentence with no value in it: None while both files are usable.
        self.problem: str | None = None
        self._last_logged: str | None = None
        self.refresh()

    def _fingerprints(self) -> tuple[Fingerprint, Fingerprint]:
        return (
            fingerprint(self._data_dir / CREDENTIAL_FILE),
            fingerprint(self._data_dir / TOKENS_FILE),
        )

    @property
    def current(self) -> TokenSet:
        """The tokens in force. Reads the two files again if either has changed since."""
        stats = (
            _stat(self._data_dir / CREDENTIAL_FILE),
            _stat(self._data_dir / TOKENS_FILE),
        )
        if stats != self._stats:
            self.refresh()
        return self._set

    def refresh(self) -> TokenSet:
        """Read both files now. For the writer of a change, which must be in force before it
        answers."""
        before, was = self._set, self.problem
        self._stats = (
            _stat(self._data_dir / CREDENTIAL_FILE),
            _stat(self._data_dir / TOKENS_FILE),
        )
        self._contents = self._fingerprints()
        problems: list[str] = []
        try:
            self._default_hash = open_credential_file(self._data_dir, create=False).mcp_token_sha256
        except CredentialError as error:
            problems.append(
                "the credential file cannot be read, so the default token last read is kept: "
                f"{error}"
            )
        try:
            self._set = load_tokens(self._data_dir, self._default_hash)
        except TokenError as error:
            self._set = default_only(self._default_hash)
            problems.append(
                f"{TOKENS_FILE} cannot be used, so every named token is refused and only the "
                f"default token works: {error}. {REPAIR_HINT}"
            )
        self.problem = "; ".join(problems) or None
        if self.problem != self._last_logged:
            if self.problem is not None:
                _log.error("%s", self.problem)
            self._last_logged = self.problem
        if self.on_change is not None and (before, was) != (self._set, self.problem):
            self.on_change()
        return self._set

    async def run(self) -> None:
        """Poll the files' contents, for a change their metadata did not show."""
        while True:
            await anyio.sleep(POLL_SECONDS)
            contents = await anyio.to_thread.run_sync(self._fingerprints)
            if contents != self._contents:
                self.refresh()

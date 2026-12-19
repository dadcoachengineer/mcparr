"""The web interface's administrator, setup token, sessions and rate limits (PRD section 7).

- There is one administrator. It is created with ``mcparr admin create`` or, on the first
  visit, with the one-time setup token. The token exists only while no administrator exists:
  each server start without one writes a new token to ``setup-token`` in the data directory
  (mode ``0600``), never to a log, the database or an export, and creating the administrator,
  however it happens, deletes it.
- Passwords are hashed with Argon2id (argon2-cffi's RFC 9106 low-memory profile).
- A session is a random cookie value; the database keeps only its SHA-256 hash, with a CSRF token
  that every change must carry. A session ends after :data:`SESSION_IDLE_SECONDS` without use or
  :data:`SESSION_MAX_AGE_SECONDS` after login.
- Failed logins and wrong setup tokens are rate-limited per client address and overall.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import logging
import os
import re
import secrets
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from mcparr.db import Database

_log = logging.getLogger("mcparr.web.auth")

SETUP_TOKEN_FILE: Final = "setup-token"  # noqa: S105 - a file name, not a token
SESSION_IDLE_SECONDS: Final = 24 * 3600.0
SESSION_MAX_AGE_SECONDS: Final = 7 * 24 * 3600.0
_TOUCH_EVERY_SECONDS: Final = 60.0
MIN_PASSWORD_LENGTH: Final = 12
MAX_PASSWORD_LENGTH: Final = 1024
_USERNAME: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_MAX_TOKEN_FILE_BYTES: Final = 1024

_hasher: Final = PasswordHasher()
# Verified against when no administrator exists, so a login takes the same time either way.
_DUMMY_HASH: Final = _hasher.hash(secrets.token_urlsafe(16))


class AuthError(ValueError):
    """A username or password that cannot be used, or an administrator that cannot be created."""


def check_username(username: str) -> str:
    if not _USERNAME.fullmatch(username):
        raise AuthError(
            "a username is 1 to 64 letters, digits, '.', '_' or '-', and starts with a letter or "
            "digit"
        )
    return username


def check_password(password: str) -> str:
    if not MIN_PASSWORD_LENGTH <= len(password) <= MAX_PASSWORD_LENGTH:
        raise AuthError(
            f"a password is {MIN_PASSWORD_LENGTH} to {MAX_PASSWORD_LENGTH} characters long"
        )
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in password):
        raise AuthError("a password cannot hold control characters")
    return password


def hash_password(password: str) -> str:
    return _hasher.hash(check_password(password))


def verify_password(password_hash: str | None, password: str) -> bool:
    """Constant-work check of ``password`` against a stored hash (None: no administrator)."""
    try:
        return _hasher.verify(password_hash or _DUMMY_HASH, password) and password_hash is not None
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def login_matches(db: Database, username: str, password: str) -> bool:
    admin = db.admin()
    hashed = admin.password_hash if admin is not None else None
    password_ok = verify_password(hashed, password[:MAX_PASSWORD_LENGTH])
    name_ok = admin is not None and hmac.compare_digest(
        admin.username.encode("utf-8"), username.encode("utf-8")
    )
    return password_ok and name_ok


# --- the setup token ----------------------------------------------------------------------------


def write_setup_token(data_dir: Path) -> None:
    """Write a new setup token to ``setup-token`` (mode ``0600``), replacing any older one."""
    token = secrets.token_urlsafe(24)
    fd, temp = tempfile.mkstemp(prefix=".setup-token.", dir=data_dir)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            handle.write(token + "\n")
        os.replace(temp, data_dir / SETUP_TOKEN_FILE)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise


def remove_setup_token(data_dir: Path) -> None:
    """Delete the setup token. A failure is logged, never raised: the token is refused anyway
    once an administrator exists, because setup checks for one first."""
    try:
        (data_dir / SETUP_TOKEN_FILE).unlink()
    except FileNotFoundError:
        pass
    except OSError as error:
        _log.warning("the setup token file could not be deleted: %s", type(error).__name__)


def setup_token_matches(data_dir: Path, token: str) -> bool:
    path = data_dir / SETUP_TOKEN_FILE
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as handle:
            stored = handle.read(_MAX_TOKEN_FILE_BYTES).strip()
    except OSError:
        return False
    if not stored:
        return False
    return hmac.compare_digest(stored, token.strip().encode("utf-8", "replace"))


def create_admin(db: Database, data_dir: Path, username: str, password: str) -> None:
    """Create the administrator and delete the setup token. Raises AuthError if one exists."""
    hashed = hash_password(password)
    if not db.create_admin(check_username(username), hashed):
        raise AuthError("an administrator already exists")
    remove_setup_token(data_dir)


def change_login(db: Database, username: str, new_password: str | None) -> None:
    """Set the administrator's username and, if given, password; every session ends (the web
    interface then gives the session that made the change a new one)."""
    admin = db.admin()
    if admin is None:
        raise AuthError("there is no administrator")
    hashed = admin.password_hash if new_password is None else hash_password(new_password)
    if not db.update_admin(check_username(username), hashed):
        raise AuthError("there is no administrator")


# --- sessions -----------------------------------------------------------------------------------


def session_key(cookie: str) -> str:
    """What a session is known by in the server's memory: never the cookie itself."""
    return _session_hash(cookie)


def _session_hash(cookie: str) -> str:
    return hashlib.sha256(cookie.encode("utf-8", "replace")).hexdigest()


@dataclass(frozen=True)
class NewSession:
    cookie: str
    csrf: str


def start_session(db: Database, now: float | None = None) -> NewSession:
    cookie = secrets.token_urlsafe(32)
    csrf = secrets.token_urlsafe(32)
    db.add_session(_session_hash(cookie), csrf, time.time() if now is None else now)
    return NewSession(cookie, csrf)


def session_csrf(db: Database, cookie: str | None, now: float | None = None) -> str | None:
    """The CSRF token of a live session, refreshing its last use; None if there is none."""
    if not cookie:
        return None
    current = time.time() if now is None else now
    id_hash = _session_hash(cookie)
    session = db.session(id_hash)
    if session is None:
        return None
    if (
        current - session.last_seen > SESSION_IDLE_SECONDS
        or current - session.created_at > SESSION_MAX_AGE_SECONDS
    ):
        db.remove_session(id_hash)
        return None
    if current - session.last_seen > _TOUCH_EVERY_SECONDS:
        db.touch_session(id_hash, current)
    return session.csrf


def end_session(db: Database, cookie: str | None) -> None:
    if cookie:
        db.remove_session(_session_hash(cookie))


def prune_sessions(db: Database, now: float | None = None) -> None:
    db.prune_sessions(
        now=time.time() if now is None else now,
        idle_seconds=SESSION_IDLE_SECONDS,
        max_age_seconds=SESSION_MAX_AGE_SECONDS,
    )


# --- rate limits --------------------------------------------------------------------------------


class RateLimiter:
    """Counts failures in a sliding window, per client and overall, in this process.

    An attempt is reserved before the password or token is checked and counts as a failure until
    :meth:`succeeded` refunds it, so attempts sent in parallel cannot all pass one check. A success
    refunds only its own attempt: the client's earlier failures still count (#15). The
    overall limit holds back only clients that have failed already: a client with a clean record
    always gets its attempt, so failures from elsewhere cannot lock the administrator out.
    """

    def __init__(
        self, *, per_client: int = 5, overall: int = 30, window_seconds: float = 900.0
    ) -> None:
        self._per_client = per_client
        self._overall = overall
        self._window = window_seconds
        self._lock = threading.Lock()
        self._failures: dict[str, list[float]] = {}
        self._all: list[float] = []

    def _trim(self, now: float) -> None:
        cutoff = now - self._window
        self._all = [t for t in self._all if t > cutoff]
        for key in list(self._failures):
            kept = [t for t in self._failures[key] if t > cutoff]
            if kept:
                self._failures[key] = kept
            else:
                del self._failures[key]

    def reserve(self, client: str, now: float | None = None) -> int:
        """Take one attempt for ``client``: 0 if taken, else the seconds until it may try."""
        current = time.monotonic() if now is None else now
        with self._lock:
            self._trim(current)
            waits = []
            mine = self._failures.get(client, [])
            if len(mine) >= self._per_client:
                waits.append(mine[-self._per_client] + self._window - current)
            if mine and len(self._all) >= self._overall:
                waits.append(self._all[-self._overall] + self._window - current)
            if waits:
                return max(1, int(max(waits)) + 1)
            self._failures.setdefault(client, []).append(current)
            self._all.append(current)
            return 0

    def succeeded(self, client: str) -> None:
        """Refund the attempt that succeeded, ``client``'s latest. Its earlier failures still
        count, so a client sharing an address with the administrator gets no fresh guesses each
        time the administrator logs in (#15)."""
        with self._lock:
            mine = self._failures.get(client)
            if not mine:
                return
            stamp = mine.pop()
            if stamp in self._all:
                self._all.remove(stamp)

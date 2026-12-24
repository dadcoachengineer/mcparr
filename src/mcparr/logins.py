"""Bind a kind's login to one instance's credential and to the stored rejections (PRD rule R1)."""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
import time
from collections.abc import Mapping

import anyio

from mcparr.credentials import CredentialFile
from mcparr.db import Database, DatabaseError, LoginRetryClaim
from mcparr.kinds.base import ServiceKind
from mcparr.outbound.login import LoginGate, LoginStanding, SessionCache, SessionKey

_log = logging.getLogger("mcparr.logins")


class LoginLocks:
    """One lock per credential (by its HMAC), shared by every caller of one process: tool calls,
    the status check and the interface's Test. A login waits for the one before it with the same
    credential, whatever the instance is called, so a rejection is stored before the next login
    with that credential is tried (R1)."""

    def __init__(self) -> None:
        self._locks: dict[str, anyio.Lock] = {}
        # The sessions of the kinds whose login gives a token with an end time, in memory only.
        self.sessions = SessionCache()
        # Which pairs of a credential and an app were accepted, and who holds a credential's turn.
        self.standing = LoginStanding()

    def __call__(self, digest: str) -> anyio.Lock:
        return self._locks.setdefault(digest, anyio.Lock())


def app_lease_key(digest: str, address: SessionKey) -> str:
    """The lease row of one app's logins with a credential: a hash, so that no address is written
    in the database (#515)."""
    return hashlib.sha256(f"{digest}\x00{address[1:]!r}".encode()).hexdigest()


def credential_hmac(credential_file: CredentialFile, credentials: Mapping[str, str]) -> str:
    """The HMAC of an instance's whole credential, under the install secret: a rejection's key."""
    return credential_file.fingerprint(json.dumps(sorted(credentials.items())))


def login_gate(
    kind: ServiceKind,
    instance: str,
    credentials: Mapping[str, str],
    db: Database,
    credential_file: CredentialFile,
    locks: LoginLocks,
    *,
    retry: int | None = None,
    testing: bool = False,
) -> LoginGate | None:
    """The gate a client of ``instance`` logs in through, or None if ``kind`` has no login or the
    credential is not one it logs in with. A rejection is recorded under ``instance`` but found
    by the credential alone, whatever an instance is called now or wherever it points, so neither
    a rename nor another spelling of its address frees it (#166).

    ``retry`` is the rejection mark (:meth:`Database.login_rejection_mark`) taken when the
    administrator asked, by its own button, for one more try (#46). Under the gate's lock, just
    before the login, the retry claims it (:meth:`Database.claim_login_retry`), once: a rejection
    stored since the mark, or another retry's claim made since, withholds it. The claimed
    rejections stay in place, and withhold the credential from every other caller, until the login
    succeeds; only then are they cleared. A ban, an error, a cancel or a crash leaves them.

    The gate's lease, in the database and keyed by the credential like the lock, is held by one
    process at a time (#286), so the server and a ``--stdio`` process never both send a login
    with one credential before either has stored its outcome."""
    if kind.login is None or not kind.login.applies_to(credentials):
        return None
    digest = credential_hmac(credential_file, credentials)
    holder = secrets.token_hex(16)
    mark = retry
    claimed: LoginRetryClaim | None = None

    def is_rejected() -> bool:
        nonlocal mark, claimed
        if mark is None:
            return db.is_login_rejected(digest)
        up_to, mark = mark, None
        claimed = db.claim_login_retry(digest, up_to)
        if claimed is None:
            return True
        if claimed.rejected:
            _log.info("instance %s: a rejected login is tried once more", instance)
        return False

    def on_success() -> None:
        if claimed is not None and claimed.rejected:
            db.clear_login_rejection(digest, claimed.seq)
            _log.info("instance %s: the login was accepted; its rejection is cleared", instance)

    def take_lease(seconds: float) -> bool:
        return db.take_login_lease(digest, holder, now=time.time(), seconds=seconds)

    def take_app_lease(seconds: float, address: SessionKey) -> bool:
        return db.take_login_lease(
            app_lease_key(digest, address), holder, now=time.time(), seconds=seconds
        )

    def release_app_lease(address: SessionKey) -> None:
        try:
            db.release_login_lease(app_lease_key(digest, address), holder)
        except DatabaseError:
            _log.warning(
                "instance %s: the login lease could not be released; it ends on its own", instance
            )

    def record_rejection() -> None:
        db.record_login_rejection(instance, digest)
        # A rejection ends every acceptance of the credential, at every app (#515).
        locks.standing.forget(digest)

    def release_lease() -> None:
        try:
            db.release_login_lease(digest, holder)
        except DatabaseError:
            # The login's own outcome matters more to the caller: the lease ends on its own.
            _log.warning(
                "instance %s: the login lease could not be released; it ends on its own", instance
            )

    return LoginGate(
        form=kind.login,
        credentials=dict(credentials),
        is_rejected=is_rejected,
        record_rejection=record_rejection,
        lock=locks(digest),
        on_success=on_success,
        take_lease=take_lease,
        release_lease=release_lease,
        rejected_meanwhile=lambda: retry is None and db.is_login_rejected(digest),
        sessions=locks.sessions,
        session_key=digest,
        use_sessions=retry is None,
        honor_pause=not testing,
        standing=locks.standing,
        take_app_lease=take_app_lease,
        release_app_lease=release_app_lease,
    )


def is_login_withheld(
    kind: ServiceKind,
    credentials: Mapping[str, str],
    db: Database,
    credential_file: CredentialFile,
) -> bool:
    """True if a client of ``kind`` holding ``credentials`` would send no login, because a login
    with this credential was rejected before (R1)."""
    if kind.login is None or not kind.login.applies_to(credentials):
        return False
    return db.is_login_rejected(credential_hmac(credential_file, credentials))

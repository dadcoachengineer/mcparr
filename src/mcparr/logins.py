"""Bind a kind's login to one instance's credential and to the stored rejections (PRD rule R1)."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping

import anyio

from mcparr.credentials import CredentialFile
from mcparr.db import Database, LoginRetryClaim
from mcparr.kinds.base import ServiceKind
from mcparr.outbound.login import LoginGate

_log = logging.getLogger("mcparr.logins")


class LoginLocks:
    """One lock per credential (by its HMAC), shared by every caller of one process: tool calls,
    the status check and the interface's Test. A login waits for the one before it with the same
    credential, whatever the instance is called, so a rejection is stored before the next login
    with that credential is tried (R1)."""

    def __init__(self) -> None:
        self._locks: dict[str, anyio.Lock] = {}

    def __call__(self, digest: str) -> anyio.Lock:
        return self._locks.setdefault(digest, anyio.Lock())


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
) -> LoginGate | None:
    """The gate a client of ``instance`` logs in through, or None if ``kind`` has no login or the
    credential is not one it logs in with. A rejection is recorded under ``instance`` but found
    by the credential alone, whatever an instance is called now or wherever it points, so neither
    a rename nor another spelling of its address frees it (#166).

    ``retry`` is the rejection mark (:meth:`Database.login_rejection_mark`) taken when the
    administrator's password confirmed one more try (#46). Under the gate's lock, just before the
    login, the retry claims it (:meth:`Database.claim_login_retry`), once: a rejection stored
    since the mark, or another retry's claim made since, withholds it. The claimed rejections stay
    in place, and withhold the credential from every other caller, until the login succeeds; only
    then are they cleared. A ban, an error, a cancel or a crash leaves them."""
    if kind.login is None or not kind.login.applies_to(credentials):
        return None
    digest = credential_hmac(credential_file, credentials)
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

    return LoginGate(
        form=kind.login,
        credentials=dict(credentials),
        is_rejected=is_rejected,
        record_rejection=lambda: db.record_login_rejection(instance, digest),
        lock=locks(digest),
        on_success=on_success,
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

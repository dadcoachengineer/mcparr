"""Bind a kind's login to one instance's credential and to the stored rejections (PRD rule R1)."""

from __future__ import annotations

import json
from collections.abc import Mapping

import anyio

from mcparr.credentials import CredentialFile
from mcparr.db import Database
from mcparr.kinds.base import ServiceKind
from mcparr.outbound.login import LoginGate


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
) -> LoginGate | None:
    """The gate a client of ``instance`` logs in through, or None if ``kind`` has no login or the
    credential is not one it logs in with. A rejection is recorded under ``instance`` but found
    by the credential alone, whatever an instance is called now or wherever it points, so neither
    a rename nor another spelling of its address frees it (#166)."""
    if kind.login is None or not kind.login.applies_to(credentials):
        return None
    digest = credential_hmac(credential_file, credentials)
    return LoginGate(
        form=kind.login,
        credentials=dict(credentials),
        is_rejected=lambda: db.is_login_rejected(digest),
        record_rejection=lambda: db.record_login_rejection(instance, digest),
        lock=locks(digest),
    )

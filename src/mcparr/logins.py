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
    """One lock per login target (see :func:`target_hmac`), shared by every caller of one process:
    tool calls, the status check and the interface's Test. A login waits for the one before it to
    the same app, address and credential, whatever the instance is called, so a rejection is stored
    before the next such login is tried (R1)."""

    def __init__(self) -> None:
        self._locks: dict[str, anyio.Lock] = {}

    def __call__(self, target: str) -> anyio.Lock:
        return self._locks.setdefault(target, anyio.Lock())


def credential_hmac(credential_file: CredentialFile, credentials: Mapping[str, str]) -> str:
    """The HMAC of an instance's whole credential, under the install secret: how MCParr 0.2.4 and
    earlier keyed a rejection, still read so that none of those is tried again."""
    return credential_file.fingerprint(json.dumps(sorted(credentials.items())))


def target_hmac(
    credential_file: CredentialFile, kind: str, url: str, credentials: Mapping[str, str]
) -> str:
    """The HMAC, under the install secret, of what a login is sent to and with: the app, its
    address and the whole credential. A rejection is keyed by it, not by the instance's name, so
    renaming an instance does not free a rejected login (#166)."""
    return credential_file.fingerprint(
        json.dumps([kind, url.rstrip("/"), sorted(credentials.items())])
    )


def login_gate(
    kind: ServiceKind,
    instance: str,
    url: str,
    credentials: Mapping[str, str],
    db: Database,
    credential_file: CredentialFile,
    locks: LoginLocks,
) -> LoginGate | None:
    """The gate a client of ``instance`` at ``url`` logs in through, or None if ``kind`` has no
    login or the credential is not one it logs in with."""
    if kind.login is None or not kind.login.applies_to(credentials):
        return None
    target = target_hmac(credential_file, kind.schema.name, url, credentials)
    # A rejection stored before #166 was keyed by the credential alone: honoured for any instance.
    before = credential_hmac(credential_file, credentials)
    return LoginGate(
        form=kind.login,
        credentials=dict(credentials),
        is_rejected=lambda: db.is_login_rejected(target, before),
        record_rejection=lambda: db.record_login_rejection(instance, target),
        lock=locks(target),
    )

"""A login before a service's reads, never retried on MCParr's own once rejected (PRD rule R1).

qBittorrent bans an address after repeated failed logins, so a rejected login is stored in the
shared database, found by an HMAC of the credential alone (section 8, #166), and every process
reads it before logging in: no login with that credential is sent again until it changes or the
administrator confirms one retry with their password (#46), whatever the instance is called or
however its address is written. A login with one credential is sent by one process at a time, under
a lease in that database, so another process waits for its outcome (#286).

A kind with a login describes it with :class:`LoginForm`; the server binds it to one instance's
credential and to the rejection store as a :class:`LoginGate`, which a
:class:`~mcparr.outbound.client.ServiceClient` runs once, before its first read.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import anyio

from mcparr.outbound.rules import Scalar

if TYPE_CHECKING:
    from mcparr.outbound.client import Response


class LoginRejected(Exception):
    """The service answered the login, and refused the credential. ``reason`` is a fixed phrase
    the failure carries (never the service's text): a kind that tells a wrong credential from one
    that lacks a right gives each its own."""

    def __init__(self, reason: str = "login rejected") -> None:
        super().__init__(reason)
        self.reason = reason


class LoginAnswerUnexpected(Exception):
    """The answer to a login is not one the service gives: neither a login nor a refusal, so
    nothing is stored and no earlier rejection is cleared."""


@dataclass(frozen=True)
class LoginForm:
    """How a kind logs in.

    ``rule`` names the login request on the kind's request list. ``fields`` gives its form fields
    from the instance's credential. ``session`` reads a successful answer: the ``Cookie`` header
    value to send with every read (or None if the service sent no session), or raises
    :class:`LoginRejected` if the answer refuses the credential, or :class:`LoginAnswerUnexpected`
    if it is neither. A refusal by HTTP status is given by ``rejected_statuses``. ``parts`` are the
    credential parts the login sends: a credential without them (qBittorrent's API key) is sent
    another way, and no login is made.

    ``rules``, if given, are the only requests that log in first: a read of another rule is sent
    without one, so its answer is still had when the login fails. ``body_key``, if given, says that
    what ``session`` returns is not a cookie but a token that is sent as this key of the JSON body
    of each request whose rule takes that key (Threadfin's API); it is kept in memory for the
    client's life and never stored. ``session`` may return None for an answer that gives none.
    """

    rule: str
    fields: Callable[[Mapping[str, str]], Mapping[str, Scalar]]
    session: Callable[[Response], str | None]
    rejected_statuses: frozenset[int] = frozenset({401})
    parts: frozenset[str] = frozenset()
    rules: frozenset[str] = frozenset()
    body_key: str | None = None

    def logs_in_before(self, rule: str) -> bool:
        """Whether a request of ``rule`` is sent only after the login."""
        return not self.rules or rule in self.rules

    def applies_to(self, credentials: Mapping[str, str]) -> bool:
        """Whether a client holding ``credentials`` logs in."""
        return self.parts <= credentials.keys()


@dataclass(frozen=True)
class LoginGate:
    """One instance's login with one credential, bound to the rejection store.

    ``is_rejected`` reads whether this credential was ever rejected, under any instance;
    ``record_rejection`` stores a rejection under this instance. ``on_success`` runs once a login
    is accepted, before any read: a retry clears the rejections it claimed there (#46), so only a
    login that worked frees the credential. ``lock`` serializes the logins of one process with one
    credential, so a rejection is stored before the next login is tried. ``take_lease`` does the
    same across processes (#286): it takes this credential's lease in the shared database for the
    seconds given, or returns False while another process holds it; ``release_lease`` gives it
    back once the login's outcome is stored. ``rejected_meanwhile`` is read while waiting for the
    lease: a credential already rejected is withheld at once. A retry's gate never says so, since
    the retry may claim that rejection once it holds the lease.
    """

    form: LoginForm
    credentials: Mapping[str, str] = field(repr=False)
    is_rejected: Callable[[], bool]
    record_rejection: Callable[[], None]
    lock: anyio.Lock = field(default_factory=anyio.Lock)
    on_success: Callable[[], None] = lambda: None
    take_lease: Callable[[float], bool] = lambda _: True
    release_lease: Callable[[], None] = lambda: None
    rejected_meanwhile: Callable[[], bool] = lambda: False

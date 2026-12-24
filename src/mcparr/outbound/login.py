"""A login before a service's reads, never retried on MCParr's own once rejected (PRD rule R1).

qBittorrent bans an address after repeated failed logins, so a rejected login is stored in the
shared database, found by an HMAC of the credential alone (section 8, #166), and every process
reads it before logging in: no login with that credential is sent again until it changes or the
administrator asks for one retry by its own button (#46), whatever the instance is called or
however its address is written. A login with one credential is sent by one process at a time, under
a lease in that database, so another process waits for its outcome (#286).

A kind with a login describes it with :class:`LoginForm`; the server binds it to one instance's
credential and to the rejection store as a :class:`LoginGate`, which a
:class:`~mcparr.outbound.client.ServiceClient` runs once, before its first read.
"""

from __future__ import annotations

import re
import time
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


class LoginUnusable(Exception):
    """The service answered the login, and the account cannot be used as it is (Nginx Proxy
    Manager's two-factor challenge): the credential was right, so nothing is stored as a rejection.
    ``reason`` is a fixed text of the kind's own, never any of the answer."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Session:
    """What a login gave: the header value to send with every read, and, if the service says how
    long it lasts, when it ends (seconds since 1970). The value is a credential."""

    value: str = field(repr=False)
    expires: float | None = None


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

    A kind whose session is a token with an end time (Nginx Proxy Manager's) returns a
    :class:`Session` from ``session`` and names the ``header`` that carries it; the session is then
    kept in memory (:class:`SessionCache`) and used until it is near its end, so a login is not
    sent for each call. ``ended_statuses`` are the statuses of a read that mean the session is no
    longer good: it is forgotten, and the next call logs in (the read is not sent again).
    ``ended_answer``, if given, is asked of the answer to a read that succeeded (HTTP 200) and says
    whether it is the service's way of saying the session is no longer good (Deluge's
    ``error.code`` 1): the session is forgotten, one login is sent, and the read is sent again once.
    A second such answer is an error, and no login is sent again for ``backoff_seconds``, so a
    service that refuses every session cannot make a login for every call.
    ``rejected_body``, if given, is asked of the first bytes of an error answer whose status is in
    ``checked_statuses`` (a subset of ``rejected_statuses``; any other status there is a rejection
    whatever the body). Where it says yes the credential is rejected, as the service's own answer
    for a wrong login. Else ``not_a_refusal`` is asked: a fixed reason text for a body that is
    surely about something else (the service's validation error, a web server's answer to a plain
    request on a TLS port) makes the answer an error with the pause, nothing stored. Any other
    body is held back like a rejection (a later version may word its answer another way, and a
    refused login is never sent again on its own), with ``unrecognized_reason`` as its message.
    The functions see the bytes and return a bool or a fixed text, so none of the body is shown
    or kept.
    ``session_required`` makes an answer with no session an error. ``backoff_seconds`` is how long
    no login is sent after one that ended in an HTTP error that is not a rejection (a rate limit,
    say), so a loop of calls cannot become a loop of logins.
    """

    rule: str
    fields: Callable[[Mapping[str, str]], Mapping[str, Scalar]]
    session: Callable[[Response], str | Session | None]
    rejected_statuses: frozenset[int] = frozenset({401})
    rejected_body: Callable[[bytes], bool] | None = None
    checked_statuses: frozenset[int] = frozenset()
    not_a_refusal: Callable[[bytes], str | None] = lambda _: None
    unrecognized_reason: str = "login rejected"
    parts: frozenset[str] = frozenset()
    rules: frozenset[str] = frozenset()
    body_key: str | None = None
    header: str = "Cookie"
    ended_statuses: frozenset[int] = frozenset()
    ended_answer: Callable[[Response], bool] | None = None
    session_required: bool = False
    backoff_seconds: float = 0.0

    def logs_in_before(self, rule: str) -> bool:
        """Whether a request of ``rule`` is sent only after the login."""
        return not self.rules or rule in self.rules

    def applies_to(self, credentials: Mapping[str, str]) -> bool:
        """Whether a client holding ``credentials`` logs in."""
        return self.parts <= credentials.keys()


@dataclass(frozen=True)
class SessionHandshake:
    """An API that refuses a request with ``status`` and offers a session id in a ``header`` of
    that answer (Transmission's 409 and ``X-Transmission-Session-Id``). The client takes the id,
    sends it on this and every later request, and repeats the refused request once: a second
    refusal is an error. No login is sent, so nothing is stored as a rejection. The id is held
    like a session: masked in every text. An id that does not match ``pattern`` is not taken: the
    default is 8 to 128 letters and digits, which is what Transmission 4.0.6 makes
    (``libtransmission/session-id.cc``, read 2026-12-24: a pool of the ten digits and the 52
    letters). Its ``docs/rpc-spec.md``, 2.3.1, says to take the id from the 409 and resend."""

    header: str
    status: int = 409
    pattern: re.Pattern[str] = field(default_factory=lambda: re.compile(r"[A-Za-z0-9]{8,128}"))

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[A-Za-z0-9-]{1,64}", self.header):
            raise ValueError("a handshake header is a plain header name")
        if not 400 <= self.status < 500:
            raise ValueError("a handshake status is a client error")

    def offered(self, headers: Mapping[str, str]) -> str | None:
        """The id in ``headers``, or None if there is none, or it is not the shape expected."""
        value = headers.get(self.header)
        return value if value is not None and self.pattern.fullmatch(value) else None


type SessionKey = tuple[str, str, str, int, str]

MAX_SEEN = 64
_COOKIE = re.compile(r"[A-Za-z0-9_.-]{1,64}=([^\s=;,]{8,})")


class SessionCache:
    """The sessions a process holds, in memory only, for the kinds whose login gives a token with
    an end time. A session is found by its credential's HMAC and the instance's origin and path,
    so a token is never sent to another address; one this close to its end (``margin`` seconds) is
    not used. It also holds, by the same key, the time before which no login is sent again."""

    def __init__(self, clock: Callable[[], float] = time.time, margin: float = 60.0) -> None:
        self._clock = clock
        self._margin = margin
        self._sessions: dict[SessionKey, Session] = {}
        self._blocked: dict[SessionKey, float] = {}
        # Every token this process was given, newest last and at most MAX_SEEN, so the service
        # holds it (masks it in every text it returns or logs) after its session has ended. A
        # change of ``revision`` tells the service to build its held values again; ``on_new`` is
        # called with a new one.
        self._seen: dict[str, None] = {}
        self.revision = 0
        self.on_new: Callable[[], None] | None = None

    def held_values(self) -> tuple[str, ...]:
        return tuple(self._seen)

    def hold(self, value: str) -> None:
        """Hold ``value`` (a session id the service gave, not a login's) in every text, without
        keeping it for use."""
        self._note(Session(value))

    def _note(self, session: Session) -> None:
        value = session.value
        # A cookie (``name=value``): the value alone is held too, since a text may show only it.
        cookie = _COOKIE.fullmatch(value)
        fresh = [
            v for v in {value, value.rpartition(" ")[2], cookie.group(1) if cookie else ""} if v
        ]
        if all(v in self._seen for v in fresh):
            # Held already: it moves to the newest place, so the ones that fall off the end when
            # more come are those that were given longest ago, not one still in use.
            for value in fresh:
                self._seen.pop(value)
                self._seen[value] = None
            return
        for value in fresh:
            self._seen.pop(value, None)
            self._seen[value] = None
        for value in list(self._seen)[: max(0, len(self._seen) - MAX_SEEN)]:
            del self._seen[value]
        self.revision += 1
        if self.on_new is not None:
            self.on_new()

    def get(self, key: SessionKey) -> Session | None:
        session = self._sessions.get(key)
        if session is None:
            return None
        if session.expires is None or session.expires - self._margin <= self._clock():
            del self._sessions[key]
            return None
        return session

    def put(self, key: SessionKey, session: Session) -> None:
        """Keep ``session`` if it has an end time that is not yet near; drop every one that has
        ended."""
        self._note(session)
        now = self._clock()
        self._sessions = {
            k: s
            for k, s in self._sessions.items()
            if s.expires is not None and s.expires - self._margin > now
        }
        if session.expires is not None and session.expires - self._margin > now:
            self._sessions[key] = session

    def drop(self, key: SessionKey, only: str | None = None) -> None:
        """Forget the session kept for ``key``. With ``only``, forget it just if it is still that
        value: a call whose session ended must not drop the newer one another call has logged in
        and stored since."""
        kept = self._sessions.get(key)
        if kept is not None and (only is None or kept.value == only):
            del self._sessions[key]

    def block(self, key: SessionKey, seconds: float) -> None:
        now = self._clock()
        self._blocked = {k: t for k, t in self._blocked.items() if t > now}
        self._blocked[key] = now + seconds

    def unblock(self, key: SessionKey) -> None:
        self._blocked.pop(key, None)

    def blocked(self, key: SessionKey) -> float:
        """Seconds before a login may be sent again; 0 if one may."""
        return max(0.0, self._blocked.get(key, 0.0) - self._clock())


class LoginStanding:
    """What a process knows of its logins, in memory only (#515).

    A login with a credential that no app has yet accepted is sent by one caller at a time, and
    the others wait for its outcome: a wrong one is stored before the next is sent (R1). A login
    that an app has *accepted* is known to be right for that app, and for no other: a ban belongs
    to one app, and a password that is right for one says nothing of another. So an acceptance is
    kept for the pair of the credential and the app's address (:data:`SessionKey`), and a call to
    that app no longer waits for a login to another app that shares the credential. It ends with a
    rejection of the credential (by any caller, any app: that is how a rejection is stored), a
    changed credential (its key is another) or a restart. Where a call waits, ``holder`` says for
    whom."""

    def __init__(self) -> None:
        self._accepted: set[SessionKey] = set()
        self._own: dict[SessionKey, anyio.Lock] = {}
        self._holders: dict[str, str] = {}

    def is_accepted(self, address: SessionKey) -> bool:
        return address in self._accepted

    def accept(self, address: SessionKey) -> None:
        self._accepted.add(address)

    def forget(self, digest: str) -> None:
        """A rejection of this credential: no acceptance of it stands."""
        for address in [a for a in self._accepted if a[0] == digest]:
            self._accepted.discard(address)

    def own_lock(self, address: SessionKey) -> anyio.Lock:
        """Logins to one app with an accepted credential go one at a time, as each is a request
        to that app, but never behind a login to another."""
        return self._own.setdefault(address, anyio.Lock())

    def hold(self, digest: str, instance: str) -> None:
        self._holders[digest] = instance

    def release(self, digest: str, instance: str) -> None:
        if self._holders.get(digest) == instance:
            del self._holders[digest]

    def holder(self, digest: str) -> str | None:
        """The instance whose login holds the turn for this credential, if one does."""
        return self._holders.get(digest)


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

    ``sessions`` is the process's :class:`SessionCache` and ``session_key`` the credential's HMAC,
    for a form that gives a session with an end time; ``use_sessions`` is false for a retry, which
    must send a login.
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
    sessions: SessionCache | None = field(default=None, repr=False)
    session_key: str = field(default="", repr=False)
    use_sessions: bool = True
    honor_pause: bool = True
    standing: LoginStanding = field(default_factory=LoginStanding, repr=False)
    # The lease of an accepted app's logins (#515): one process at a time sends a login to that app
    # with the credential, so a password changed there is tried once, not once for each process.
    take_app_lease: Callable[[float, SessionKey], bool] = lambda *_: True
    release_app_lease: Callable[[SessionKey], None] = lambda _: None

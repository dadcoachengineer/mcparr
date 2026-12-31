"""The only HTTP client MCParr uses to reach a service (PRD rules R1 and R4).

:class:`GuardedTransport` checks every request at the transport, as finally sent: it must go to the
instance's own origin, match a rule on the kind's :class:`~mcparr.outbound.rules.RequestList`, and
carry a timeout for every phase. The client never follows a redirect and ignores the environment
(no proxy settings, no ``.netrc`` credentials, no ``SSL_CERT_FILE``). Errors are
:class:`ServiceError`, which carries the service, instance and HTTP status, never the URL.
"""

from __future__ import annotations

import hashlib
import ipaddress
import math
import re
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from typing import Any, Final, Protocol

import anyio
import httpx

from mcparr import left_out, reasons
from mcparr.outbound import down
from mcparr.outbound.jsonarray import ArrayReader, NotAnArray
from mcparr.outbound.login import (
    LoginAnswerUnexpected,
    LoginGate,
    LoginRejected,
    LoginUnusable,
    Session,
    SessionCache,
    SessionHandshake,
    SessionKey,
)
from mcparr.outbound.rules import (
    ArgValue,
    RequestList,
    RequestNotAllowed,
    Scalar,
    build_request,
)

DEFAULT_TIMEOUT_SECONDS: Final = 10.0
DEFAULT_DEADLINE_SECONDS: Final = 30.0
DEFAULT_MAX_RESPONSE_BYTES: Final = 16 * 1024 * 1024
MAX_STREAMED_BYTES: Final = 128 * 1024 * 1024
"""The largest JSON array :meth:`ServiceClient.send_each` reads: it keeps one element at a time."""
LOGIN_LEASE_MARGIN_SECONDS: Final = 30.0
"""How long a login lease outlasts the longest a login can take, for its database writes (#286)."""
LOGIN_LEASE_POLL_SECONDS: Final = 0.1
_TIMEOUT_PHASES: Final = ("connect", "read", "write", "pool")
_HOST_NAME: Final = re.compile(
    r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?(?:\.[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?)*"
)
_HEADER_NAME: Final = re.compile(r"[A-Za-z0-9!#$%&'*+.^_`|~-]{1,64}")
_HEADER_VALUE: Final = re.compile(r"[\x20-\x7e\t]{0,8192}")


def origin_of(url: httpx.URL) -> tuple[str, str, int]:
    """Scheme, lower-case host and port (the scheme's default when absent) of ``url``.

    Refuses a URL that is not http or https, has no host, or carries user information.
    """
    scheme = url.scheme.lower()
    if scheme not in {"http", "https"} or not url.host:
        raise ValueError("an instance URL must be http or https with a host")
    if url.userinfo:
        raise ValueError("an instance URL must not carry user information")
    host = url.host.lower()
    if not _HOST_NAME.fullmatch(host):
        try:
            ipaddress.ip_address(host)
        except ValueError:
            raise ValueError("an instance URL needs a valid host name or address") from None
    port = url.port if url.port is not None else (443 if scheme == "https" else 80)
    if not 0 < port < 65536:
        raise ValueError("an instance URL's port must be 1 to 65535")
    return scheme, host, port


class Matcher(Protocol):
    """What a guarded transport asks of a list of requests: its service kind, and a
    :class:`~mcparr.outbound.rules.RequestNotAllowed` for a request that is not on it."""

    @property
    def kind(self) -> str: ...

    def match(self, request: httpx.Request, base_path: str = "") -> object: ...


class GuardedTransport(httpx.AsyncBaseTransport):
    """Refuses, before it reaches the network, any request that rule R1 does not allow."""

    def __init__(
        self,
        inner: httpx.AsyncBaseTransport,
        request_list: Matcher,
        base_url: httpx.URL,
    ) -> None:
        self._inner = inner
        self._request_list = request_list
        self._origin = origin_of(base_url)
        self._base_path = base_url.raw_path.decode("ascii").split("?")[0]

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        kind = self._request_list.kind
        try:
            same_origin = origin_of(request.url) == self._origin
        except ValueError:
            same_origin = False
        if not same_origin:
            raise RequestNotAllowed(f"{kind}: a request to another origin is not allowed")
        timeout = request.extensions.get("timeout")
        if not isinstance(timeout, dict) or any(timeout.get(p) is None for p in _TIMEOUT_PHASES):
            raise RequestNotAllowed(f"{kind}: a request without a timeout is not allowed")
        if not isinstance(request.stream, httpx.ByteStream):
            raise RequestNotAllowed(f"{kind}: a streaming request body is not allowed")
        self._request_list.match(request, self._base_path)
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


# The fixed words for an address that cannot be read.
BAD_ADDRESS: Final = "an instance URL is not a valid URL"


def check_base_url(base_url: str) -> httpx.URL:
    """``base_url`` as a URL an instance may have. A refusal is a ValueError in fixed words, so
    that no piece of the address, a password in it included, is quoted."""
    # A UnicodeError (a bad punycode host, a lone surrogate) quotes what it could not read. It is
    # a ValueError itself: origin_of's own plain ones pass with their words.
    try:
        url = httpx.URL(base_url)
        origin_of(url)
    except (httpx.InvalidURL, UnicodeError):
        raise ValueError(BAD_ADDRESS) from None
    return url


def make_client(
    base_url: str,
    request_list: RequestList,
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    transport: httpx.AsyncBaseTransport | None = None,
) -> httpx.AsyncClient:
    """An ``httpx.AsyncClient`` whose every request passes :class:`GuardedTransport`."""
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be a finite positive number")
    url = check_base_url(base_url)
    return httpx.AsyncClient(
        transport=GuardedTransport(
            transport or httpx.AsyncHTTPTransport(trust_env=False), request_list, url
        ),
        follow_redirects=False,
        timeout=httpx.Timeout(timeout),
        trust_env=False,
    )


class ServiceError(Exception):
    """A failed request to a service. Its message names the service, instance and status, no URL.

    ``code`` is the word Activity records for it (one of :data:`mcparr.reasons.REASONS`), given
    where the error is raised and never read from ``reason``; none given is ``internal`` (#421)."""

    def __init__(
        self,
        kind: str,
        instance: str,
        reason: str,
        status: int | None = None,
        code: str = reasons.INTERNAL,
    ) -> None:
        self.kind = kind
        self.instance = instance
        self.reason = reason
        self.status = status
        self.code = code
        # What failed, where the connection did and the log has its line (mcparr.outbound.down).
        self.down: str | None = None
        # Whether that line was written for this failure, and not only counted.
        self.down_said = False
        # The first bytes of an error answer, kept only where a login form asks for them (see
        # LoginForm.rejected_body): never part of the message or of repr.
        self.answer_body = b""
        status_text = f" (HTTP {status})" if status is not None else ""
        super().__init__(f"{kind} instance {instance!r}: {reason}{status_text}")


# How much of a login's error answer a kind may look at (LoginForm.rejected_body).
ANSWER_BODY_BYTES: Final = 4096


class ResponseTooLarge(ServiceError):
    """The answer was larger than MCParr reads."""

    def __init__(self, kind: str, instance: str, reason: str) -> None:
        super().__init__(kind, instance, reason, code=reasons.TOO_LARGE)


class LoginWithheld(ServiceError):
    """No login was sent: this credential's login was rejected before (R1)."""

    def __init__(self, kind: str, instance: str) -> None:
        super().__init__(
            kind,
            instance,
            "a login with this credential was rejected, by this or another instance; change "
            "the credential, or retry it from the instance's Test in the web interface",
            code=reasons.REFUSED,
        )


class LoginPaused(ServiceError):
    """No login was sent: the last one with this credential ended in an HTTP error that is not a
    rejection (a rate limit, say), and the kind waits before the next."""

    def __init__(self, kind: str, instance: str, seconds: float) -> None:
        super().__init__(
            kind,
            instance,
            f"the last login failed; none is sent for another {math.ceil(seconds)} seconds",
            code=reasons.APP_ERROR,
        )


class LoginConfiguration(ServiceError):
    """The login worked, but the account cannot be used as it is: the reason is the kind's own
    fixed text. Nothing is stored as a rejection, since the credential was right."""

    def __init__(self, kind: str, instance: str, reason: str) -> None:
        super().__init__(kind, instance, reason, code=reasons.REFUSED)


@dataclass(frozen=True)
class Response:
    """A successful response: its status and body, read within the size cap."""

    status: int
    content: bytes
    headers: httpx.Headers


# Headers that would change where or how a request is sent, which no credential needs.
FORBIDDEN_HEADERS: Final = frozenset(
    {
        "host",
        "content-length",
        "content-type",
        "transfer-encoding",
        "connection",
        "te",
        "upgrade",
        "expect",
        "proxy-authorization",
        "x-http-method-override",
        "x-http-method",
        "x-method-override",
        "x-original-url",
        "x-rewrite-url",
        "x-forwarded-host",
        "forwarded",
    }
)


@dataclass(frozen=True)
class _Waiting:
    """Who a call is waiting for: the instance whose login holds the turn, or a process."""

    holder: str | None
    digest: str = ""


class ServiceClient:
    """Sends the requests of one service instance, by rule name, through its own guarded client.

    ``headers`` carry the instance's credential (``X-Api-Key``, ``X-Plex-Token``); a header that
    would change where or how a request is sent is refused. ``transport`` replaces the network
    transport, for tests; the guard always wraps it.
    """

    def __init__(
        self,
        instance: str,
        base_url: str,
        request_list: RequestList,
        *,
        headers: Mapping[str, str] | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        deadline: float = DEFAULT_DEADLINE_SECONDS,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        transport: httpx.AsyncBaseTransport | None = None,
        login: LoginGate | None = None,
        handshake: SessionHandshake | None = None,
        sessions: SessionCache | None = None,
        body_credentials: Mapping[str, str] | None = None,
    ) -> None:
        if not math.isfinite(deadline) or deadline < timeout:
            raise ValueError("deadline must be finite and at least the timeout")
        self._deadline = deadline
        self._timeout = timeout
        self.instance = instance
        self.kind = request_list.kind
        self._base_url = base_url
        self._request_list = request_list
        self._max_response_bytes = max_response_bytes
        self._headers = dict(headers or {})
        refused = {name.lower() for name in self._headers} & FORBIDDEN_HEADERS
        if refused:
            raise ValueError(f"{self.kind}: headers {sorted(refused)} cannot be set")
        for name, value in self._headers.items():
            if not _HEADER_NAME.fullmatch(name) or not _HEADER_VALUE.fullmatch(value):
                raise ValueError(f"{self.kind}: a header name or value holds invalid characters")
        self._client = make_client(base_url, request_list, timeout=timeout, transport=transport)
        self._login = login
        self._handshake = handshake
        if handshake is not None and handshake.header.lower() in FORBIDDEN_HEADERS:
            raise ValueError(f"{self.kind}: the header {handshake.header!r} cannot be set")
        # Where a session id the service offers is held, so that it is masked in every text.
        self._sessions = sessions if sessions is not None else (login.sessions if login else None)
        self._body_credentials = dict(body_credentials or {})
        self._logged_in = False
        # A token from the login, in memory only, for a kind whose login gives one (Threadfin).
        self._token: str | None = None
        self._session_value: str | None = None
        # Set while this client waits for another instance's login with the same credential, and
        # until the wait ends (#515): a call whose deadline passes meanwhile was not answered
        # slowly by its own app, and is not called timed out.
        self._waiting: _Waiting | None = None

    @property
    def signed_in(self) -> bool:
        """Whether a login of this client was accepted."""
        return self._logged_in

    @property
    def session_value(self) -> str | None:
        """What the login gave this client (a cookie, ``Bearer <token>``, or a body token), or the
        session id its service offered (:class:`~mcparr.outbound.login.SessionHandshake`): a
        credential, which a kind may declare so that it is masked wherever it shows."""
        return self._session_value

    @property
    def origin(self) -> tuple[str, str, int]:
        """The scheme, lower-case host and port (the scheme's default when absent) this client's
        instance is asked at. For a kind that compares it with an address an app reports; never
        to be returned."""
        return origin_of(httpx.URL(self._base_url))

    @property
    def can_sign_in(self) -> bool:
        """Whether this client holds a login, which its first read of a rule that needs one runs."""
        return self._login is not None

    @property
    def holds_token(self) -> bool:
        """Whether a login of this client gave a token (a kind whose API may need none)."""
        return self._token is not None

    @property
    def host(self) -> str:
        """The host of the instance's address, without port, path or credentials."""
        return httpx.URL(self._base_url).host

    @property
    def port(self) -> int:
        """The port of the instance's address, the scheme's own where it names none."""
        url = httpx.URL(self._base_url)
        return url.port or (443 if url.scheme == "https" else 80)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def sign_in(self) -> dict[str, str]:
        """Log in as before a read, and give the headers a later request of this instance
        carries: its credential, and what the login gave."""
        if self._login is None:
            return dict(self._headers)
        with anyio.move_on_after(self._deadline):
            await self._log_in(self._login)
            return dict(self._headers)
        raise self._deadline_error()

    def forget_session(self) -> None:
        """Drop the session this client's login gave, so that the next call logs in."""
        if self._login is not None:
            self._forget(self._login)

    async def send(
        self,
        rule_name: str,
        *,
        path: Mapping[str, ArgValue] | None = None,
        query: Mapping[str, Scalar] | None = None,
        body: Mapping[str, Scalar] | None = None,
    ) -> Response:
        request = self._build(rule_name, path=path, query=query, body=body)
        with anyio.move_on_after(self._deadline):
            if (
                self._login is not None
                and not self._logged_in
                and self._login.form.logs_in_before(rule_name)
            ):
                await self._log_in(self._login)
            if self._token is not None and self._login is not None:
                request = self._with_token(
                    self._login, rule_name, path=path, query=query, body=body
                )
            request.headers.update(self._headers)
            response = await self._read(request)
            gate = self._login
            if (
                gate is None
                or gate.form.ended_answer is None
                or not gate.form.logs_in_before(rule_name)
                or not gate.form.ended_answer(response)
            ):
                return response
            # The service answered that the session is no longer good: one new login, and this
            # read once more. A second such answer is the error, and a pause on logins.
            await self._renew(gate)
            request.headers.pop(gate.form.header, None)
            request.headers.update(self._headers)
            response = await self._read(request)
            if gate.form.ended_answer(response):
                self._forget(gate)
                self._pause(gate, self._session_key(gate))
                raise ServiceError(
                    self.kind,
                    self.instance,
                    "the session was refused right after a login",
                    code=reasons.REFUSED,
                )
            return response
        raise self._deadline_error()

    def _forget(self, gate: LoginGate) -> None:
        """End this client's session and the one the process holds for its credential."""
        key = self._session_key(gate)
        if key is not None and gate.sessions is not None:
            gate.sessions.drop(key, only=self._session_value)
        self._logged_in = False

    async def _renew(self, gate: LoginGate) -> None:
        """Forget the session and log in again (:meth:`_log_in` still withholds a credential that
        was rejected and honors a pause)."""
        self._forget(gate)
        self._headers.pop(gate.form.header, None)
        self._session_value = None
        await self._log_in(gate)

    def _with_token(
        self,
        gate: LoginGate,
        rule_name: str,
        *,
        path: Mapping[str, ArgValue] | None,
        query: Mapping[str, Scalar] | None,
        body: Mapping[str, Scalar] | None,
    ) -> httpx.Request:
        """The request again, with the login's token as its body key, if its rule takes one. The
        rule still decides: a request that would not match it is refused as any other (R1)."""
        key = gate.form.body_key
        rule = self._request_list.rule(rule_name)
        if key is None or key not in rule.free_body:
            return self._build(rule_name, path=path, query=query, body=body)
        return self._build(
            rule_name, path=path, query=query, body={**(body or {}), key: self._token}
        )

    def _build(
        self,
        rule_name: str,
        *,
        path: Mapping[str, ArgValue] | None = None,
        query: Mapping[str, Scalar] | None = None,
        body: Mapping[str, Scalar] | None = None,
    ) -> httpx.Request:
        """The request of ``rule_name``, with the kind's body credential if its rule takes one."""
        rule = self._request_list.rule(rule_name)
        return build_request(
            self._request_list,
            rule_name,
            self._base_url,
            path=path,
            query=query,
            body=body,
            auth=self._body_credentials if rule.auth_body else None,
        )

    def fingerprint(self) -> str:
        """A short digest of the address and the headers this client sends (its credential), to
        tell whether what was read with another client is of the same instance as it is now. The
        digest says nothing of either."""
        parts = [self._base_url, *(f"{k}={v}" for k, v in sorted(self._headers.items()))]
        parts.extend(f"{k}={v}" for k, v in sorted(self._body_credentials.items()))
        return hashlib.sha256("\0".join(parts).encode()).hexdigest()[:16]

    async def send_each(
        self,
        rule_name: str,
        on_element: Callable[[Any], None],
        *,
        path: Mapping[str, ArgValue] | None = None,
        query: Mapping[str, Scalar] | None = None,
        within: str | None = None,
        keep: Collection[str] = (),
        kept: dict[str, Any] | None = None,
        max_element_chars: int | None = None,
        rows: Collection[str] = (),
    ) -> httpx.Headers:
        """Send ``rule_name``; call ``on_element`` with each element of the JSON array it answers.

        With ``within``, the answer is an object and the array is its member of that name (a
        JSON-RPC answer, ``{"result": [...]}``): the other members are skipped, except
        those named in ``keep``, whose values go into ``kept`` (an ``error`` member says what an
        answer with no array held).

        The array is read as it arrives, one element at a time, so an answer of up to
        :data:`MAX_STREAMED_BYTES` costs the memory of one element and of what ``on_element`` keeps
        (a whole library, read to match a title). An answer that is not one array is a
        :class:`ServiceError`. ``max_element_chars`` raises the longest element read, for an answer
        whose elements hold lists of their own (:class:`~mcparr.outbound.jsonarray.ArrayReader`
        has the default). With ``rows``, the keys of which every row of the app's answer has at
        least one: an element that is not an object holding one is left out and counted
        (:mod:`mcparr.left_out`), and an answer with elements of which none can be read is a
        :class:`ServiceError`, never an empty list. Returns the answer's headers, which a caller
        may read (a time server's ``Date``); every other caller ignores them.
        """
        request = self._build(rule_name, path=path, query=query)
        seen = readable = 0
        if rows:
            each = on_element

            def on_element(element: Any) -> None:
                nonlocal seen, readable
                seen += 1
                if isinstance(element, dict) and any(key in element for key in rows):
                    readable += 1
                    each(element)

        reader = (
            ArrayReader(on_element, within=within, keep=keep, kept=kept)
            if max_element_chars is None
            else ArrayReader(
                on_element,
                max_element_chars=max_element_chars,
                within=within,
                keep=keep,
                kept=kept,
            )
        )
        with anyio.move_on_after(self._deadline):
            if (
                self._login is not None
                and not self._logged_in
                and self._login.form.logs_in_before(rule_name)
            ):
                await self._log_in(self._login)
            request.headers.update(self._headers)
            malformed = unreadable = too_long = False
            try:
                answer = await self._read(request, reader=reader)
                reader.close()
            except NotAnArray as error:
                malformed = True
                too_long = "too long" in str(error)
            if rows and not malformed and seen > 0:
                if readable == 0:
                    unreadable = True
                else:
                    left_out.note(seen - readable)
            # Raised outside the except block, as every failure here is: no context to carry.
            if malformed or unreadable:
                raise ServiceError(
                    self.kind,
                    self.instance,
                    (
                        "an element of the answer is longer than MCParr reads"
                        if too_long
                        else "answer is not a JSON list"
                    )
                    if malformed
                    else "the answer is not in the expected shape",
                    code=reasons.UNEXPECTED_ANSWER,
                )
            return answer.headers
        raise self._deadline_error()

    def _deadline_error(self) -> ServiceError:
        """The error of a call whose deadline passed: its own app's, unless it was still waiting
        for another instance's login with the same credential, which is said as that."""
        waiting = self.waiting_error()
        if waiting is None:
            return self.timed_out()
        return waiting

    def waiting_error(self) -> ServiceError | None:
        """The error of a call that is still waiting for another instance's login, or None. It
        names the instance that holds the turn now, not the one it began to wait for."""
        waiting = self._waiting
        if waiting is None:
            return None
        holder = waiting.holder
        if self._login is not None and waiting.digest:
            holder = self._login.standing.holder(waiting.digest) or holder
        who = f" ({holder})" if holder else ""
        return ServiceError(
            self.kind,
            self.instance,
            f"waited for another instance with the same login{who}, which hasn't answered; "
            "this app was not asked",
            code=reasons.WAITED,
        )

    async def _log_in(self, gate: LoginGate) -> None:
        """Log in once, unless this credential's login was rejected before (R1).

        A login that an app accepted with this credential is known to be right for that app: a
        later call to it waits for no login to another app (#515). Any other login waits its turn.

        While another process holds the credential's login lease, wait for it (#286): its login's
        outcome is stored before it gives the lease back. A lease whose process ended expires. A
        credential already rejected is withheld at once, not after the wait.
        """
        address = self._address_key(gate)
        if gate.use_sessions and address is not None and gate.standing.is_accepted(address):
            # Right for this app: one login at a time to it, and none behind another app's.
            async with gate.standing.own_lock(address):
                if self._logged_in or self._from_memory(gate):
                    return
                # Everything else of a login still holds: the pause after a failed login, the
                # stored rejection (in _send_login) and one login at a time across processes,
                # for this app. Only the wait for another app's login is gone.
                await self._check_pause(gate)
                await self._lease_and_send(gate, address, with_credential=False)
            return
        digest = gate.session_key
        waiting = _Waiting(gate.standing.holder(digest) if digest else None, digest)
        if gate.lock.locked():
            self._waiting = waiting
        # A cancel while waiting leaves ``_waiting`` set, for the error the deadline gives.
        await gate.lock.acquire()
        self._waiting = None
        if digest:
            gate.standing.hold(digest, self.instance)
        try:
            if self._logged_in:
                return
            if self._from_memory(gate):
                return
            await self._check_pause(gate)
            await self._lease_and_send(gate, address, with_credential=True)
        finally:
            if digest:
                gate.standing.release(digest, self.instance)
            gate.lock.release()

    async def _check_pause(self, gate: LoginGate) -> None:
        if (paused := self._paused(gate)) > 0:
            # A login refused since then, a person's Test, is what there is to say.
            if await anyio.to_thread.run_sync(gate.rejected_meanwhile):
                raise LoginWithheld(self.kind, self.instance)
            raise LoginPaused(self.kind, self.instance, paused)

    async def _lease_and_send(
        self, gate: LoginGate, address: SessionKey | None, *, with_credential: bool
    ) -> None:
        """Take the leases in the database (another process may hold one), send the login, give
        them back once its outcome is stored.

        A login to an app that has not accepted the credential takes the credential's lease, then
        the app's; one to an app that has takes the app's alone. The order is always the
        credential's first, and a holder of the app's never waits for the credential's, so two
        processes cannot wait for each other. Both are let go of whichever way this ends."""
        # The login can outlast this call's deadline by one timeout (see _send_login).
        seconds = self._deadline + self._timeout + LOGIN_LEASE_MARGIN_SECONDS
        taken: list[Callable[[], None]] = []
        try:
            if with_credential:
                await self._take_lease(gate, gate.take_lease, seconds, address)
                taken.append(gate.release_lease)
            if address is not None:
                await self._take_lease(
                    gate, lambda s: gate.take_app_lease(s, address), seconds, address
                )
                taken.append(lambda: gate.release_app_lease(address))
            self._waiting = None
            await self._send_login(gate)
        finally:
            with anyio.CancelScope(shield=True):
                for release in reversed(taken):
                    await anyio.to_thread.run_sync(release)

    async def _take_lease(
        self,
        gate: LoginGate,
        take: Callable[[float], bool],
        seconds: float,
        address: SessionKey | None,
    ) -> None:
        while not await anyio.to_thread.run_sync(take, seconds):
            if await anyio.to_thread.run_sync(gate.rejected_meanwhile):
                # Another process stored a rejection while this waited: no acceptance of the
                # credential stands here either.
                gate.standing.forget(gate.session_key)
                raise LoginWithheld(self.kind, self.instance)
            # Another process holds the lease: it is waited for, and said so if the deadline
            # passes meanwhile.
            self._waiting = _Waiting("another MCParr process")
            await anyio.sleep(LOGIN_LEASE_POLL_SECONDS)
        self._waiting = None

    def _from_memory(self, gate: LoginGate) -> bool:
        """Take the session this process holds for the credential at this address, if one is
        still good."""
        key = self._session_key(gate)
        if key is not None and gate.sessions is not None:
            kept = gate.sessions.get(key)
            if kept is not None:
                self._headers[gate.form.header] = self._session_value = kept.value
                self._logged_in = True
                return True
        return False

    def _paused(self, gate: LoginGate) -> float:
        """Seconds before a login may be sent, after one that ended in an error that was no
        rejection."""
        key = self._session_key(gate)
        if key is None or gate.sessions is None or not gate.honor_pause:
            return 0.0
        return gate.sessions.blocked(key)

    async def _send_login(self, gate: LoginGate) -> None:
        if await anyio.to_thread.run_sync(gate.is_rejected):
            # Another process stored a rejection: no acceptance of the credential stands here.
            gate.standing.forget(gate.session_key)
            raise LoginWithheld(self.kind, self.instance)
        request = build_request(
            self._request_list,
            gate.form.rule,
            self._base_url,
            body=gate.form.fields(gate.credentials),
        )
        request.headers.update(self._headers)
        # Once sent, the login runs to its answer, so a cancel cannot lose a rejection the service
        # has counted (#286). It ends one timeout past the call's deadline at the latest, so an
        # answer that is arriving as the deadline fires is still read. No answer by then stores
        # nothing, as a login that times out does.
        answer: Response | ServiceError | None = None
        offered: list[str] = []
        deadline = anyio.current_effective_deadline() + self._timeout
        with anyio.CancelScope(shield=True, deadline=deadline):
            try:
                answer = await self._exchange(
                    request,
                    error_body_limit=ANSWER_BODY_BYTES if gate.form.rejected_body else 0,
                    offered=offered if self._handshake else None,
                )
            except ServiceError as error:
                answer = error
        key = self._session_key(gate)
        if answer is None:
            self._pause(gate, key)
            raise self.timed_out()
        rejected = False
        reason = "login rejected"
        session: str | Session | None = None
        # An API that checks the credential before it checks the session id (Transmission) answers
        # a good one with its refusal and the id: that is the login's answer, and the id is taken.
        handshake = self._handshake
        if (
            isinstance(answer, ServiceError)
            and handshake is not None
            and offered
            and answer.status == handshake.status
        ):
            status = answer.status
            self._take_session_id(offered[0])
        elif isinstance(answer, ServiceError):
            if answer.status == 403:
                self._pause(gate, key)
                raise ServiceError(
                    self.kind,
                    self.instance,
                    "login refused; the address may be banned",
                    403,
                    reasons.REFUSED,
                )
            form = gate.form
            if answer.status not in form.rejected_statuses:
                self._pause(gate, key)
                raise answer
            status = answer.status
            if form.rejected_body is not None and status in form.checked_statuses:
                if form.rejected_body(answer.answer_body):
                    rejected = True
                elif (why := form.not_a_refusal(answer.answer_body)) is not None:
                    self._pause(gate, key)
                    raise ServiceError(self.kind, self.instance, why, status, reasons.APP_ERROR)
                else:
                    rejected, reason = True, form.unrecognized_reason
            else:
                rejected = True
        else:
            status = answer.status
            try:
                session = gate.form.session(answer)
            except LoginRejected as refusal:
                rejected, reason = True, refusal.reason
            except LoginAnswerUnexpected:
                self._pause(gate, key)
                raise ServiceError(
                    self.kind,
                    self.instance,
                    "unexpected login answer",
                    code=reasons.UNEXPECTED_ANSWER,
                ) from None
            except LoginUnusable as unusable:
                # The credential was right: nothing is stored, and the reason is the kind's own.
                self._pause(gate, key)
                raise LoginConfiguration(self.kind, self.instance, unusable.reason) from None
        if rejected:
            # The service has counted a failed login: store it whatever happens next.
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(gate.record_rejection)
            raise ServiceError(self.kind, self.instance, reason, status, reasons.REFUSED)
        value = session.value if isinstance(session, Session) else session
        if value is None and gate.form.session_required:
            self._pause(gate, key)
            raise ServiceError(
                self.kind, self.instance, "unexpected login answer", code=reasons.UNEXPECTED_ANSWER
            )
        if value is not None:
            if not _HEADER_VALUE.fullmatch(value) or gate.form.header.lower() in FORBIDDEN_HEADERS:
                self._pause(gate, key)
                raise ServiceError(
                    self.kind,
                    self.instance,
                    "unexpected login answer",
                    code=reasons.UNEXPECTED_ANSWER,
                )
            self._session_value = value
            if gate.form.body_key is None:
                self._headers[gate.form.header] = value
            else:
                self._token = value
        # The login worked: a retry's claimed rejections are cleared whatever happens next.
        with anyio.CancelScope(shield=True):
            await anyio.to_thread.run_sync(gate.on_success)
        # And no pause is left from an earlier one, whoever sent this login, a person's Test too.
        address = self._address_key(gate)
        if address is not None and gate.sessions is not None:
            gate.sessions.unblock(address)
        if isinstance(session, Session) and key is not None and gate.sessions is not None:
            gate.sessions.put(key, session)
        self._logged_in = True
        # This app accepted the credential: later calls to it wait for no other app's login.
        if address is not None:
            gate.standing.accept(address)

    def _session_key(self, gate: LoginGate) -> SessionKey | None:
        """Where this instance's session is kept: its credential and its address, so a token is
        never sent to another one. None for a gate that keeps none."""
        return self._address_key(gate) if gate.use_sessions else None

    def _address_key(self, gate: LoginGate) -> SessionKey | None:
        if gate.sessions is None or not gate.session_key:
            return None
        scheme, host, port = origin_of(httpx.URL(self._base_url))
        path = httpx.URL(self._base_url).raw_path.decode("ascii").split("?")[0].rstrip("/")
        return gate.session_key, scheme, host, port, path

    def _pause(self, gate: LoginGate, key: SessionKey | None) -> None:
        """After a login that ended in an HTTP error that is no rejection, send none for the
        kind's backoff, so calls made in a loop are not logins made in a loop."""
        if key is not None and gate.sessions is not None and gate.form.backoff_seconds > 0:
            gate.sessions.block(key, gate.form.backoff_seconds)

    async def _read(self, request: httpx.Request, *, reader: ArrayReader | None = None) -> Response:
        """A read after the login: one the service refuses as no longer logged in ends the session
        (the next call logs in), and is not sent again."""
        offered: list[str] = []
        try:
            try:
                return await self._exchange(
                    request, reader=reader, offered=offered if self._handshake else None
                )
            except ServiceError:
                handshake = self._handshake
                if not (handshake and offered):
                    raise
            # The service offered a session id: it is sent with this request again, once, and
            # with every later one. A second refusal is the error it is.
            self._take_session_id(offered[0])
            request.headers[handshake.header] = offered[0]
            return await self._exchange(request, reader=reader)
        except ServiceError as error:
            gate = self._login
            if (
                gate is not None
                and self._handshake is not None
                and self._logged_in
                and error.status in gate.form.rejected_statuses
            ):
                # A service whose login is answered by its session id (Transmission) checks the
                # credential on every request: this refusal of a read is a rejection the login
                # could not see, so it is stored and the credential is not sent again (R1).
                with anyio.CancelScope(shield=True):
                    await anyio.to_thread.run_sync(gate.record_rejection)
            if gate is not None and error.status in gate.form.ended_statuses:
                key = self._session_key(gate)
                if key is not None and gate.sessions is not None:
                    gate.sessions.drop(key, only=self._session_value)
            raise

    def _take_session_id(self, value: str) -> None:
        """Send ``value``, the session id the service offered, with every later request, and hold
        it so that it is masked in every text."""
        handshake = self._handshake
        if handshake is None:
            raise ValueError("no session id is offered without a handshake")
        self._headers[handshake.header] = value
        self._session_value = value
        if self._sessions is not None:
            self._sessions.hold(value)

    @staticmethod
    async def _first_bytes(response: httpx.Response, limit: int) -> bytes:
        """At most ``limit`` bytes of an error answer; none if it cannot be read."""
        content = bytearray()
        try:
            async for chunk in response.aiter_bytes():
                content.extend(chunk[: limit - len(content)])
                if len(content) >= limit:
                    break
        except httpx.HTTPError:
            return b""
        return bytes(content)

    def _not_reached(self, failed: ServiceError, caught: httpx.HTTPError | None) -> ServiceError:
        """``failed``, with the log's line for it where the connection itself failed."""
        if caught is not None and (what := down.connection_failure(caught)) is not None:
            failed.down = what
            failed.down_said = down.say_down(self.kind, self.instance, what, caught)
        return failed

    def timed_out(self) -> ServiceError:
        """The error of a request that MCParr's own deadline ended, with the log's line for it."""
        failed = ServiceError(self.kind, self.instance, "timed out", code=reasons.TIMED_OUT)
        failed.down = down.TIMED_OUT
        failed.down_said = down.say_down(self.kind, self.instance, down.TIMED_OUT)
        return failed

    async def _exchange(
        self,
        request: httpx.Request,
        *,
        reader: ArrayReader | None = None,
        error_body_limit: int = 0,
        offered: list[str] | None = None,
    ) -> Response:
        # Each failure is raised outside its except block, so the original httpx exception, whose
        # text holds the URL, is neither the cause nor the context of the ServiceError.
        failure: str | None = None
        caught: httpx.HTTPError | None = None
        response: httpx.Response | None = None
        try:
            response = await self._client.send(request, stream=True, follow_redirects=False)
        except httpx.TimeoutException as error:
            failure, caught = "timed out", error
        except httpx.HTTPError as error:
            failure, caught = "unreachable", error
        if response is None:
            raise self._not_reached(
                ServiceError(
                    self.kind,
                    self.instance,
                    failure or "unreachable",
                    code=reasons.TIMED_OUT if failure == "timed out" else reasons.UNREACHABLE,
                ),
                caught,
            )
        try:
            if 300 <= response.status_code < 400:
                raise ServiceError(
                    self.kind,
                    self.instance,
                    "redirect refused",
                    response.status_code,
                    reasons.UNEXPECTED_ANSWER,
                )
            if response.status_code >= 400:
                failed = ServiceError(
                    self.kind,
                    self.instance,
                    "request failed",
                    response.status_code,
                    reasons.for_status(response.status_code),
                )
                handshake = self._handshake
                if (
                    offered is not None
                    and handshake is not None
                    and response.status_code == handshake.status
                    and (value := handshake.offered(response.headers)) is not None
                ):
                    offered.append(value)
                if error_body_limit > 0:
                    failed.answer_body = await self._first_bytes(response, error_body_limit)
                raise failed
            # Read whole, up to the client's limit; or, for a reader, passed on as it arrives, up
            # to the larger limit of a streamed array.
            limit = self._max_response_bytes if reader is None else MAX_STREAMED_BYTES
            content = bytearray()
            size = 0
            interrupted = False
            late = False
            try:
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > limit:
                        break
                    if reader is None:
                        content.extend(chunk)
                    else:
                        reader.feed(chunk)
            except httpx.TimeoutException as error:
                interrupted = late = True
                caught = error
            except httpx.HTTPError as error:
                interrupted = True
                caught = error
            if interrupted:
                raise self._not_reached(
                    ServiceError(
                        self.kind,
                        self.instance,
                        "response interrupted",
                        code=reasons.TIMED_OUT if late else reasons.UNREACHABLE,
                    ),
                    caught,
                )
            if size > limit:
                raise ResponseTooLarge(self.kind, self.instance, "response too large")
            return Response(response.status_code, bytes(content), response.headers)
        finally:
            await response.aclose()

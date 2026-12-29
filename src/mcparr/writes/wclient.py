"""The client that sends one change to a service, once (PRD rules R1 and R4).

A :class:`WriteClient` holds one action's write rules and one instance. It sends one request, of
one rule, and only if the request as finally sent matches that rule. It follows no redirect,
retries nothing and sends nothing again after a new login. What happened is one of four things:

* the app answered with success: :meth:`WriteClient.send` returns the answer;
* :class:`WriteRefused`: the app answered that it will not do it;
* :class:`WriteUnknown`: the request may have reached the app, and what it did cannot be told;
* :class:`WriteNotSent`, or :class:`~mcparr.outbound.rules.RequestNotAllowed`: nothing left.

A client that is given the request a plan expects sends that one and no other, and one that is
given none sends nothing by a :class:`~mcparr.writes.wrules.WriteRule`, whose values only the
expected request ties to what was previewed.

A second call of :meth:`WriteClient.send` raises :class:`ClientUsed`, which says nothing of the
first: :attr:`WriteClient.state` does, and is what a record of the change is made from. A cancel
aside, ``send`` raises nothing else.

A kind with a cookie login logs in through the same lease and rejection store as the reads
(:mod:`mcparr.outbound.login`).
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Callable, Mapping
from enum import Enum
from typing import Final

import anyio
import anyio.lowlevel
import httpx

from mcparr import reasons
from mcparr.outbound.client import (
    BAD_ADDRESS,
    DEFAULT_DEADLINE_SECONDS,
    DEFAULT_MAX_RESPONSE_BYTES,
    DEFAULT_TIMEOUT_SECONDS,
    GuardedTransport,
    Response,
    ServiceClient,
    ServiceError,
    check_base_url,
)
from mcparr.outbound.login import LoginGate, SessionCache
from mcparr.outbound.rules import (
    ArgValue,
    RequestList,
    RequestNotAllowed,
    RequestRule,
    Scalar,
)
from mcparr.writes.spec import ExpectedRequest
from mcparr.writes.wrules import WriteList, WriteRule, build_write_request

_log = logging.getLogger("mcparr.writes")

# The longest a change may ask to wait for its answer.
MAX_WAIT_SECONDS: Final = 300.0
# The request's headers start to leave: the last moment at which it can still be stopped.
_SENDING: Final = "http11.send_request_headers.started"


class WriteNotSent(ServiceError):
    """Nothing was sent to the app."""


class WriteRefused(ServiceError):
    """The app answered the request with a refusal."""


class WriteUnknown(ServiceError):
    """The request may have reached the app: it cannot be told whether the app did it."""


class ClientUsed(Exception):
    """A second call of :meth:`WriteClient.send`. It is not a :class:`WriteNotSent`: the first
    request may be on its way, or may have reached the app."""


class SendState(Enum):
    """What became of the one request of a :class:`WriteClient`."""

    UNUSED = "unused"
    """:meth:`WriteClient.send` has not been called."""
    PREPARING = "preparing"
    """In flight, and nothing of the change has left yet: a login, say."""
    SENDING = "sending"
    """In flight, and the app may have it."""
    ANSWERED = "answered"
    REFUSED = "refused"
    UNKNOWN = "unknown"
    NOT_SENT = "not_sent"


class _Stopped(Exception):
    """The check refused as the request was about to leave."""


def _type(error: BaseException) -> str:
    """All that is logged of an error: its text may hold the URL or a credential."""
    return type(error).__name__


type _Wire = tuple[str, str, bytes, bytes]


def _wire(rule: str, request: httpx.Request) -> _Wire:
    """A request as it goes out, but for its headers and its origin, which the guard holds."""
    return rule, request.method, request.url.raw_path, request.content


class _Pinned:
    """The match of a guarded transport: the one rule this send is for, and the one request where
    the client was given it."""

    def __init__(
        self, write_list: WriteList, rule: str, read: bytes | None, expected: _Wire | None
    ) -> None:
        self._expected = expected
        self._write_list = write_list
        self._rule = rule
        self._read = read

    @property
    def kind(self) -> str:
        return self._write_list.kind

    def match(self, request: httpx.Request, base_path: str = "") -> None:
        self._write_list.check(self._rule, request, base_path, self._read)
        if self._expected is not None and _wire(self._rule, request) != self._expected:
            raise RequestNotAllowed(f"{self.kind}: the request is not the one the plan expects")


class WriteClient:
    """Sends one request of ``write_list`` to one instance. It can be used once.

    ``check`` runs just before the request leaves, and again as its first bytes are about to be
    written; where it raises, or returns anything but None, nothing is sent (a writer lease that
    was lost, say). ``read`` is the object the plan read, which a
    :class:`~mcparr.writes.wrules.RoundTripRule` sends back.
    The client keeps its own copy, taken as it is built: build it, or copy the object, before an
    action's code can reach that object, or a change made to it goes unseen.

    ``headers`` carry the instance's credential. ``request_list`` is the kind's list for reading,
    of which only the login rule is taken, for ``login``.

    ``expected`` is the one request that may be sent, compared byte for byte; it is built here,
    and a later change to its values is not seen. One that is off its rule raises
    :class:`~mcparr.outbound.rules.RequestNotAllowed` here.
    """

    def __init__(
        self,
        instance: str,
        base_url: str,
        write_list: WriteList,
        *,
        check: Callable[[], object],
        read: object = None,
        expected: ExpectedRequest | None = None,
        headers: Mapping[str, str] | None = None,
        request_list: RequestList | None = None,
        login: LoginGate | None = None,
        sessions: SessionCache | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        deadline: float = DEFAULT_DEADLINE_SECONDS,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be a finite positive number")
        kind = write_list.kind
        rules: tuple[RequestRule, ...] = ()
        if login is not None:
            if request_list is None or request_list.kind != kind:
                raise ValueError(f"{kind}: a login needs the kind's own request list")
            if login.form.body_key is not None:
                raise ValueError(f"{kind}: a token sent in the body cannot write")
            rules = (request_list.rule(login.form.rule),)
        # The address is checked before anything else reads it, and the expected request is
        # built before the signer: a refusal here leaves no client open.
        check_base_url(base_url)
        # As JSON, so that no later change to the object reaches what a body is compared with.
        self._read = None if read is None else json.dumps(read, allow_nan=False).encode()
        self.wait = 0.0
        """Seconds this change may take to be answered, where the plan says more than usual."""
        self._expected: _Wire | None = None
        if expected is not None:
            if expected.wait is not None:
                if not 0 < expected.wait <= MAX_WAIT_SECONDS:
                    raise ValueError(f"a change waits at most {MAX_WAIT_SECONDS:g} seconds")
                self.wait = expected.wait
            try:
                built = build_write_request(
                    write_list,
                    expected.rule,
                    base_url,
                    path=expected.path,
                    query=expected.query,
                    body=expected.body,
                    read=self._read,
                )
            except httpx.InvalidURL:
                # An address near the length limit that the request's path pushes over it.
                raise ValueError(BAD_ADDRESS) from None
            self._expected = _wire(expected.rule, built)
        # Reads nothing: it logs in, holds the credential's headers and checks the address.
        self._signer = ServiceClient(
            instance,
            base_url,
            RequestList(kind, rules),
            headers=headers,
            timeout=timeout,
            deadline=deadline,
            transport=transport,
            login=login,
            sessions=sessions,
        )
        self.instance = instance
        self.kind = kind
        self._base_url = base_url
        self._write_list = write_list
        self._check = check
        self._login = login
        self._timeout = timeout
        self._deadline = deadline
        self._max_response_bytes = max_response_bytes
        self._transport = transport
        self._state = SendState.UNUSED

    @property
    def session_value(self) -> str | None:
        """What the login gave: a credential, to be masked wherever it shows."""
        return self._signer.session_value

    @property
    def state(self) -> SendState:
        """What became of the one request. It is final once ``send`` has returned or raised,
        a cancel included."""
        return self._state

    async def aclose(self) -> None:
        await self._signer.aclose()

    async def send(
        self,
        rule_name: str,
        *,
        path: Mapping[str, ArgValue] | None = None,
        query: Mapping[str, Scalar] | None = None,
        body: Mapping[str, object] | None = None,
    ) -> Response:
        """Send the request of ``rule_name`` once. A cancel before the request leaves sends
        nothing; after that, the request runs to its answer or its deadline."""
        if self._state is not SendState.UNUSED:
            raise ClientUsed(f"{self.kind}: this client was used")
        self._state = SendState.PREPARING
        try:
            return await self._attempt(rule_name, path, query, body)
        finally:
            # Left by an error or a cancel that named no outcome.
            if self._state is SendState.PREPARING:
                self._state = SendState.NOT_SENT
            elif self._state is SendState.SENDING:
                self._state = SendState.UNKNOWN

    async def _attempt(
        self,
        rule_name: str,
        path: Mapping[str, ArgValue] | None,
        query: Mapping[str, Scalar] | None,
        body: Mapping[str, object] | None,
    ) -> Response:
        # Built and matched before any login, so a request off its rule costs the app nothing.
        request = self._request(rule_name, path, query, body)
        self._hold_to_expected(rule_name, request)
        request.headers.update(await self._sign_in())
        read = max(self._timeout, self.wait)
        request.extensions["timeout"] = httpx.Timeout(self._timeout, read=read).as_dict()
        await anyio.lowlevel.checkpoint_if_cancelled()
        longest = max(self._deadline, self.wait + self._timeout) if self.wait else self._deadline
        with anyio.CancelScope(shield=True, deadline=anyio.current_time() + longest):
            return await self._send_once(rule_name, request)
        raise self._unknown("timed out", reasons.TIMED_OUT)

    def _request(
        self,
        rule_name: str,
        path: Mapping[str, ArgValue] | None,
        query: Mapping[str, Scalar] | None,
        body: Mapping[str, object] | None,
    ) -> httpx.Request:
        try:
            return build_write_request(
                self._write_list,
                rule_name,
                self._base_url,
                path=path,
                query=query,
                body=body,
                read=self._read,
            )
        except RequestNotAllowed:
            raise
        except Exception as error:  # noqa: BLE001 - nothing was sent, whatever failed
            _log.error("instance %s: a change was not built: %s", self.instance, _type(error))
        raise self._not_sent("the request could not be built", reasons.INTERNAL)

    def _hold_to_expected(self, rule_name: str, request: httpx.Request) -> None:
        if self._expected is None:
            if isinstance(self._write_list.rule(rule_name), WriteRule):
                raise RequestNotAllowed(f"{self.kind}: {rule_name} needs the expected request")
        elif _wire(rule_name, request) != self._expected:
            raise RequestNotAllowed(f"{self.kind}: the request is not the one the plan expects")

    async def _sign_in(self) -> dict[str, str]:
        failed: WriteNotSent
        try:
            return await self._signer.sign_in()
        except ServiceError as error:
            failed = self._not_sent(error.reason, error.code, error.status)
        except Exception as error:  # noqa: BLE001 - the change was not sent, whatever failed
            _log.error("instance %s: the login failed: %s", self.instance, _type(error))
            failed = self._not_sent("the login failed", reasons.INTERNAL)
        raise failed

    def _run_check(self) -> None:
        try:
            allowed = self._check() is None
        except Exception:  # noqa: BLE001 - a check that fails in any way stops the change
            allowed = False
        if not allowed:
            _log.warning("instance %s: a change was stopped before it was sent", self.instance)
            raise _Stopped

    async def _trace(self, name: str, _: Mapping[str, object]) -> None:
        if name == _SENDING:
            self._run_check()

    async def _send_once(self, rule_name: str, request: httpx.Request) -> Response:
        inner = self._transport or httpx.AsyncHTTPTransport(trust_env=False, retries=0)
        # A transport only: no client that could follow a redirect, keep a cookie or send again.
        guard = GuardedTransport(
            inner,
            _Pinned(self._write_list, rule_name, self._read, self._expected),
            httpx.URL(self._base_url),
        )
        request.extensions["trace"] = self._trace
        # Each failure is raised outside its except block, so that no httpx error, whose text
        # holds the URL, is its cause or context.
        failure: ServiceError
        try:
            self._run_check()
            self._state = SendState.SENDING
            response = await guard.handle_async_request(request)
            try:
                answer = await self._answer(response)
                self._state = SendState.ANSWERED
                return answer
            finally:
                # A new scope, so that the connection is closed past the deadline too.
                with anyio.CancelScope(shield=True):
                    await response.aclose()
        except (_Stopped, RequestNotAllowed):
            failure = self._not_sent("the change is no longer allowed", reasons.REFUSED)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            failure = self._not_sent("unreachable", reasons.UNREACHABLE)
        except httpx.TimeoutException:
            failure = self._unknown("timed out", reasons.TIMED_OUT)
        except httpx.HTTPError:
            failure = self._unknown("the connection was cut", reasons.UNREACHABLE)
        except ServiceError as error:
            failure = error
        except Exception as error:  # noqa: BLE001 - whatever failed, the request may have left
            _log.error("instance %s: sending failed: %s", self.instance, _type(error))
            failure = self._unknown("sending failed", reasons.INTERNAL)
        finally:
            if self._transport is None:
                await self._close(inner)
        if isinstance(failure, WriteNotSent):
            self._state = SendState.NOT_SENT
        elif isinstance(failure, WriteRefused):
            self._state = SendState.REFUSED
        else:
            self._state = SendState.UNKNOWN
        raise failure

    async def _close(self, transport: httpx.AsyncBaseTransport) -> None:
        with anyio.CancelScope(shield=True):
            try:
                await transport.aclose()
            except Exception as error:  # noqa: BLE001 - it must not replace what was answered
                _log.warning("instance %s: closing failed: %s", self.instance, _type(error))

    async def _answer(self, response: httpx.Response) -> Response:
        status = response.status_code
        form = self._login.form if self._login is not None else None
        if 400 <= status < 500 and status != 408:
            reason = "the app refused the change"
            if form is not None and status in {401, 403} | form.ended_statuses:
                # Not sent again, and no login now: the next call logs in.
                self._signer.forget_session()
                reason = "the session ended, or the account may not do this"
            raise WriteRefused(self.kind, self.instance, reason, status, reasons.for_status(status))
        if not 200 <= status < 300:
            # A server error, a gateway's timeout or a redirect can each follow a change made.
            raise self._unknown(
                "the app did not say whether it did it", reasons.for_status(status), status
            )
        content = bytearray()
        async for chunk in response.aiter_bytes():
            content.extend(chunk)
            if len(content) > self._max_response_bytes:
                raise self._unknown("response too large", reasons.TOO_LARGE, status)
        answer = Response(status, bytes(content), response.headers)
        if form is not None and form.ended_answer is not None and form.ended_answer(answer):
            self._signer.forget_session()
            raise WriteRefused(
                self.kind, self.instance, "the session ended", status, reasons.REFUSED
            )
        return answer

    def _not_sent(self, reason: str, code: str, status: int | None = None) -> WriteNotSent:
        return WriteNotSent(self.kind, self.instance, reason, status, code)

    def _unknown(self, reason: str, code: str, status: int | None = None) -> WriteUnknown:
        return WriteUnknown(self.kind, self.instance, reason, status, code)

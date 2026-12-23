"""The only HTTP client MCParr uses to reach a service (PRD rules R1 and R4).

:class:`GuardedTransport` checks every request at the transport, as finally sent: it must go to the
instance's own origin, match a rule on the kind's :class:`~mcparr.outbound.rules.RequestList`, and
carry a timeout for every phase. The client never follows a redirect and ignores the environment
(no proxy settings, no ``.netrc`` credentials, no ``SSL_CERT_FILE``). Errors are
:class:`ServiceError`, which carries the service, instance and HTTP status, never the URL.
"""

from __future__ import annotations

import ipaddress
import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final

import anyio
import httpx

from mcparr.outbound.jsonarray import ArrayReader, NotAnArray
from mcparr.outbound.login import LoginAnswerUnexpected, LoginGate, LoginRejected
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


class GuardedTransport(httpx.AsyncBaseTransport):
    """Refuses, before it reaches the network, any request that rule R1 does not allow."""

    def __init__(
        self,
        inner: httpx.AsyncBaseTransport,
        request_list: RequestList,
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
    try:
        url = httpx.URL(base_url)
    except httpx.InvalidURL:
        raise ValueError("an instance URL is not a valid URL") from None
    origin_of(url)
    return httpx.AsyncClient(
        transport=GuardedTransport(
            transport or httpx.AsyncHTTPTransport(trust_env=False), request_list, url
        ),
        follow_redirects=False,
        timeout=httpx.Timeout(timeout),
        trust_env=False,
    )


class ServiceError(Exception):
    """A failed request to a service. Its message names the service, instance and status, no URL."""

    def __init__(self, kind: str, instance: str, reason: str, status: int | None = None) -> None:
        self.kind = kind
        self.instance = instance
        self.reason = reason
        self.status = status
        status_text = f" (HTTP {status})" if status is not None else ""
        super().__init__(f"{kind} instance {instance!r}: {reason}{status_text}")


class ResponseTooLarge(ServiceError):
    """The answer was larger than MCParr reads."""


class LoginWithheld(ServiceError):
    """No login was sent: this credential's login was rejected before (R1)."""

    def __init__(self, kind: str, instance: str) -> None:
        super().__init__(
            kind,
            instance,
            "a login with this credential was rejected, by this or another instance; change "
            "the credential, or retry it from the instance's Test in the web interface",
        )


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
        self._logged_in = False
        # A token from the login, in memory only, for a kind whose login gives one (Threadfin).
        self._token: str | None = None

    @property
    def signed_in(self) -> bool:
        """Whether a login of this client was accepted."""
        return self._logged_in

    @property
    def can_sign_in(self) -> bool:
        """Whether this client holds a login, which its first read of a rule that needs one runs."""
        return self._login is not None

    @property
    def holds_token(self) -> bool:
        """Whether a login of this client gave a token (a kind whose API may need none)."""
        return self._token is not None

    async def aclose(self) -> None:
        await self._client.aclose()

    async def send(
        self,
        rule_name: str,
        *,
        path: Mapping[str, ArgValue] | None = None,
        query: Mapping[str, Scalar] | None = None,
        body: Mapping[str, Scalar] | None = None,
    ) -> Response:
        request = build_request(
            self._request_list, rule_name, self._base_url, path=path, query=query, body=body
        )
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
            return await self._exchange(request)
        raise ServiceError(self.kind, self.instance, "timed out")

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
            return build_request(
                self._request_list, rule_name, self._base_url, path=path, query=query, body=body
            )
        return build_request(
            self._request_list,
            rule_name,
            self._base_url,
            path=path,
            query=query,
            body={**(body or {}), key: self._token},
        )

    async def send_each(
        self,
        rule_name: str,
        on_element: Callable[[Any], None],
        *,
        path: Mapping[str, ArgValue] | None = None,
        query: Mapping[str, Scalar] | None = None,
    ) -> None:
        """Send ``rule_name``; call ``on_element`` with each element of the JSON array it answers.

        The array is read as it arrives, one element at a time, so an answer of up to
        :data:`MAX_STREAMED_BYTES` costs the memory of one element and of what ``on_element`` keeps
        (a whole library, read to match a title). An answer that is not one array is a
        :class:`ServiceError`.
        """
        request = build_request(
            self._request_list, rule_name, self._base_url, path=path, query=query
        )
        reader = ArrayReader(on_element)
        with anyio.move_on_after(self._deadline):
            if (
                self._login is not None
                and not self._logged_in
                and self._login.form.logs_in_before(rule_name)
            ):
                await self._log_in(self._login)
            request.headers.update(self._headers)
            malformed = False
            try:
                await self._exchange(request, reader=reader)
                reader.close()
            except NotAnArray:
                malformed = True
            # Raised outside the except block, as every failure here is: no context to carry.
            if malformed:
                raise ServiceError(self.kind, self.instance, "answer is not a JSON list")
            return
        raise ServiceError(self.kind, self.instance, "timed out")

    async def _log_in(self, gate: LoginGate) -> None:
        """Log in once, unless this credential's login was rejected before (R1).

        While another process holds the credential's login lease, wait for it (#286): its login's
        outcome is stored before it gives the lease back. A lease whose process ended expires. A
        credential already rejected is withheld at once, not after the wait.
        """
        async with gate.lock:
            if self._logged_in:
                return
            # The login can outlast this call's deadline by one timeout (see _send_login).
            seconds = self._deadline + self._timeout + LOGIN_LEASE_MARGIN_SECONDS
            try:
                while not await anyio.to_thread.run_sync(gate.take_lease, seconds):
                    if await anyio.to_thread.run_sync(gate.rejected_meanwhile):
                        raise LoginWithheld(self.kind, self.instance)
                    await anyio.sleep(LOGIN_LEASE_POLL_SECONDS)
                await self._send_login(gate)
            finally:
                with anyio.CancelScope(shield=True):
                    await anyio.to_thread.run_sync(gate.release_lease)

    async def _send_login(self, gate: LoginGate) -> None:
        if await anyio.to_thread.run_sync(gate.is_rejected):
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
        deadline = anyio.current_effective_deadline() + self._timeout
        with anyio.CancelScope(shield=True, deadline=deadline):
            try:
                answer = await self._exchange(request)
            except ServiceError as error:
                answer = error
        if answer is None:
            raise ServiceError(self.kind, self.instance, "timed out")
        rejected = False
        reason = "login rejected"
        if isinstance(answer, ServiceError):
            if answer.status == 403:
                raise ServiceError(
                    self.kind, self.instance, "login refused; the address may be banned", 403
                )
            if answer.status not in gate.form.rejected_statuses:
                raise answer
            rejected, status = True, answer.status
        else:
            status = answer.status
            try:
                cookie = gate.form.session(answer)
            except LoginRejected as refusal:
                rejected, reason = True, refusal.reason
            except LoginAnswerUnexpected:
                raise ServiceError(self.kind, self.instance, "unexpected login answer") from None
        if rejected:
            # The service has counted a failed login: store it whatever happens next.
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(gate.record_rejection)
            raise ServiceError(self.kind, self.instance, reason, status)
        if cookie is not None:
            if not _HEADER_VALUE.fullmatch(cookie):
                raise ServiceError(self.kind, self.instance, "unexpected login answer")
            if gate.form.body_key is None:
                self._headers["Cookie"] = cookie
            else:
                self._token = cookie
        # The login worked: a retry's claimed rejections are cleared whatever happens next.
        with anyio.CancelScope(shield=True):
            await anyio.to_thread.run_sync(gate.on_success)
        self._logged_in = True

    async def _exchange(
        self, request: httpx.Request, *, reader: ArrayReader | None = None
    ) -> Response:
        # Each failure is raised outside its except block, so the original httpx exception, whose
        # text holds the URL, is neither the cause nor the context of the ServiceError.
        failure: str | None = None
        response: httpx.Response | None = None
        try:
            response = await self._client.send(request, stream=True, follow_redirects=False)
        except httpx.TimeoutException:
            failure = "timed out"
        except httpx.HTTPError:
            failure = "unreachable"
        if response is None:
            raise ServiceError(self.kind, self.instance, failure or "unreachable")
        try:
            if 300 <= response.status_code < 400:
                raise ServiceError(
                    self.kind, self.instance, "redirect refused", response.status_code
                )
            if response.status_code >= 400:
                raise ServiceError(self.kind, self.instance, "request failed", response.status_code)
            # Read whole, up to the client's limit; or, for a reader, passed on as it arrives, up
            # to the larger limit of a streamed array.
            limit = self._max_response_bytes if reader is None else MAX_STREAMED_BYTES
            content = bytearray()
            size = 0
            interrupted = False
            try:
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > limit:
                        break
                    if reader is None:
                        content.extend(chunk)
                    else:
                        reader.feed(chunk)
            except httpx.HTTPError:
                interrupted = True
            if interrupted:
                raise ServiceError(self.kind, self.instance, "response interrupted")
            if size > limit:
                raise ResponseTooLarge(self.kind, self.instance, "response too large")
            return Response(response.status_code, bytes(content), response.headers)
        finally:
            await response.aclose()

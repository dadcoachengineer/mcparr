"""The web interface's API, ``{url_base}/api/v1`` (PRD section 7).

It sits behind the port's Host and Origin allowlists (:mod:`mcparr.http`) and adds:

- login, always: every route but setup, login and the session check needs a session cookie
  (``HttpOnly``, ``SameSite=Strict``, ``Secure`` when the page is served over HTTPS). The MCP
  bearer token opens nothing here (R7);
- for every request that changes something (any method but GET and HEAD): an ``Origin`` header
  (which the allowlist has already checked), a JSON body of at most :data:`MAX_BODY_BYTES`, and,
  once logged in, the session's CSRF token in ``X-CSRF-Token``;
- on every response: a content security policy without inline script and with
  ``frame-ancestors 'none'``, and ``no-store`` caching;
- JSON only, so text from services and logs reaches the browser as data, never as HTML.

``{url_base}/healthz`` says whether MCParr is up, without a login (:mod:`mcparr.web.healthz`).
Every other path serves the built interface (``ui/``, built into ``static/``), a single page that
routes by the URL fragment, so it works under any URL base.
"""

from __future__ import annotations

import contextlib
import dataclasses
import functools
import hmac
import ipaddress
import json
import logging
import platform
import sqlite3
import time
from collections.abc import Awaitable, Callable, Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

import anyio
import httpx
from starlette._utils import get_route_path
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from mcparr import __version__, reasons
from mcparr import tokens as tokens_mod
from mcparr.applog import REFUSAL_LOG_SECONDS, CoalescedLog
from mcparr.config import NAME_RULE, Config, ConfigError, part_label
from mcparr.credentials import (
    CredentialError,
    CredentialFile,
    credential_lock,
    open_credential_file,
    prune_retired,
    save_credential_file,
)
from mcparr.db import ACTIVITY_FILTERS, Database, DatabaseError
from mcparr.forwarded import Network, client_address
from mcparr.health import Health
from mcparr.kinds.base import ServiceKind
from mcparr.kinds.docker_check import LogCheck
from mcparr.logexport.exporter import default_hostname, send_probe
from mcparr.logexport.transport import EXPORT_ERRORS
from mcparr.logins import LoginLocks
from mcparr.masking_audit import MaskingLog
from mcparr.masking_policy import KindMasking, Resolved, capabilities, resolve
from mcparr.outbound.client import ServiceError
from mcparr.safety.markers import Table
from mcparr.safety.masker import mask_for_log
from mcparr.safety.redact import holding_also, without_held
from mcparr.token_watch import TokenWatch
from mcparr.tools.registry import BadArguments, NotFound, ToolContext, ToolError
from mcparr.web import apps as apps_page
from mcparr.web import auth, media_containers
from mcparr.web import home as home_page
from mcparr.web import instances as inst
from mcparr.web import journal as journal_page
from mcparr.web import logging_settings as logging_page
from mcparr.web import lookup as lookup_page
from mcparr.web import masking as masking_page
from mcparr.web import settings as settings_page
from mcparr.web import tools as tools_page
from mcparr.web import writes as writes_page
from mcparr.web.healthz import HEALTH_PATH, HealthCheck
from mcparr.web.states import StateBoard
from mcparr.writes import settings as write_settings
from mcparr.writes.changes import ChangeLog
from mcparr.writes.classes import Tier
from mcparr.writes.classes import allows as tier_allows
from mcparr.writes.journal import Entry, Journal, Refused
from mcparr.writes.spec import ActionSpec

API_PREFIX: Final = "/api/v1"
SESSION_COOKIE: Final = "mcparr_session"
CSRF_HEADER: Final = "x-csrf-token"
MAX_BODY_BYTES: Final = 64 * 1024
# How long a request body may take to arrive (#15).
BODY_READ_SECONDS: Final = 10.0
MAX_LOG_PAGE: Final = 500
MAX_FILTER_LENGTH: Final = 200
# Test sends a request to an address the draft names, so it is limited even for a kind that sends
# no credential: per client and overall in a sliding window, and a few at a time.
TEST_LIMIT_PER_CLIENT: Final = 60
TEST_LIMIT_OVERALL: Final = 120
TEST_WINDOW_SECONDS: Final = 600.0
TESTS_AT_ONCE: Final = 4
SECURITY_HEADERS: Final[tuple[tuple[bytes, bytes], ...]] = (
    (
        b"content-security-policy",
        b"default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        b"font-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; "
        b"form-action 'self'; frame-ancestors 'none'",
    ),
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"no-referrer"),
    (b"cross-origin-opener-policy", b"same-origin"),
    (b"cross-origin-resource-policy", b"same-origin"),
)
_SAFE_METHODS: Final = frozenset({"GET", "HEAD"})
_ALL_METHODS: Final = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
STATIC_DIR: Final = Path(__file__).parent / "static"
_LEVELS: Final = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")

_log = logging.getLogger("mcparr.web")
# How long the answer to a rename waits for its name to be kept for Activity.
RENAME_NOTE_SECONDS: Final = 1.0


class InstanceTestSlots:
    """How many Tests may run at once in this process. A Test that finds none free is refused,
    not queued, so held slots cannot pile up waiting requests."""

    def __init__(self, size: int = TESTS_AT_ONCE) -> None:
        self._free = size

    def take(self) -> bool:
        if self._free <= 0:
            return False
        self._free -= 1
        return True

    def release(self) -> None:
        self._free += 1


def _test_limiter() -> auth.RateLimiter:
    return auth.RateLimiter(
        per_client=TEST_LIMIT_PER_CLIENT,
        overall=TEST_LIMIT_OVERALL,
        window_seconds=TEST_WINDOW_SECONDS,
    )


@dataclass
class WebState:
    """What the API reads: the server process's database, data directory and health."""

    db: Database
    data_dir: Path
    health: Health
    started_at: float = field(default_factory=time.time)
    logins: auth.RateLimiter = field(default_factory=auth.RateLimiter)
    setups: auth.RateLimiter = field(default_factory=auth.RateLimiter)
    # Every Test counts, and none is refunded: the limit is on requests sent, not on failures.
    tests: auth.RateLimiter = field(default_factory=_test_limiter)
    test_slots: InstanceTestSlots = field(default_factory=InstanceTestSlots)
    trusted_proxies: Callable[[], tuple[Network, ...]] = field(default=lambda: ())
    kinds: Mapping[str, ServiceKind] = field(default_factory=dict)
    tools: frozenset[str] = frozenset()
    env: Mapping[str, str] = field(default_factory=dict, repr=False)
    transport: httpx.AsyncBaseTransport | None = None
    # The MCP service's, so Test and tool calls never log in to one instance at once (R1).
    login_locks: LoginLocks = field(default_factory=LoginLocks)
    # The MCP service's, so the values a Test sends stay held after it (#281).
    hold_tested: Callable[[str, Iterable[str]], None] = field(default=lambda _name, _values: None)
    # The MCP service's table of numbered markers and its held credentials, which the Lookup page
    # reads (#333, 4h). A reload that cannot clean the table builds a new one, so the page asks for
    # the table at each request and never keeps one: a number of an old table would be shown as if
    # it were still true. It gives None where this process has no MCP service.
    markers: Callable[[], Table | None] = field(default=lambda: None, repr=False)
    # Without it the page does not answer (fail closed): it must be given where the table is.
    credentials: Callable[[], Collection[str]] | None = field(default=None, repr=False)
    # Applies what a save wrote to config.yaml in this process, now and not at the next poll
    # (#408): the server's reloader. None where the process has none.
    apply: Callable[[float], Awaitable[bool]] | None = field(default=None, repr=False)
    # The server's record of the settings of changes, and the actions it judges them by.
    changes: ChangeLog | None = field(default=None, repr=False)
    actions: Mapping[str, ActionSpec] = field(default_factory=dict)
    # What the running server offers of them, read from the disk: the Changes page says this
    # beside what config.yaml holds. None where the process has no MCP service.
    running: Callable[[], writes_page.Running] | None = field(default=None, repr=False)
    # The server's journal of changes, the same one the service writes.
    journal: Journal | None = field(default=None, repr=False)
    # The bearer tokens in force in this process, read again by a route that changes them before
    # it answers (#464). None where this process has none (a test, a process with no server).
    tokens: TokenWatch | None = field(default=None, repr=False)
    # A refused login, setup or password check, once a minute each (#12): the throttle is
    # per client, and a client with many addresses could otherwise write a row per attempt.
    refusals: CoalescedLog = field(default_factory=lambda: CoalescedLog(_log, REFUSAL_LOG_SECONDS))
    # The kept state of each instance, shared by Home and Instances (#460, #462). None where this
    # process has no MCP service to probe through: the route then says so.
    states: StateBoard | None = field(default=None, repr=False)
    # The MCP service's context for the tool that lists an option's names (#503), by tool. None
    # where this process has no MCP service.
    choices: Callable[[str], ToolContext] | None = field(default=None, repr=False)
    # The MCP service's log check (#480): an instance and a container in, counts out. None where
    # this process has no MCP service.
    log_check: Callable[[str, str], Awaitable[LogCheck]] | None = field(default=None, repr=False)


APPLY_SECONDS: Final = 8.0


async def _applied(state: WebState) -> bool | None:
    """Apply what a save just wrote to ``config.yaml`` in this process, through its reloader, and
    say whether it has applied: False if the file was refused, the log of changes could not be
    written, or it took longer than :data:`APPLY_SECONDS`. The save is done either way, and the
    reloader's next poll tries again. None where this process has no reloader (#408)."""
    if state.apply is None:
        return None
    try:
        return await state.apply(APPLY_SECONDS)
    except TimeoutError:
        _log.warning("a saved change was not applied within %g seconds", APPLY_SECONDS)
    except Exception as error:  # noqa: BLE001 - the save is done; say that it is not applied
        _log.error("a saved change was not applied: %s", type(error).__name__)
    return False


# What a save is, for the one place that waits for it: every route that changes something the
# running server reads (config.yaml, the credential file, a binding) and that the page reports as
# saved. A route is such a save unless it is named here, so one added later waits too (#530).
NOT_SAVES: Final = frozenset(
    {
        ("POST", "/setup"),
        ("POST", "/login"),
        ("POST", "/logout"),
        ("PUT", "/settings/login"),
        ("POST", "/settings/logging/test"),
        ("POST", "/lookup"),
        ("POST", "/instances/test"),
        ("POST", "/instances/check"),
        ("POST", "/settings/general/check"),
        ("POST", "/instances/{name}/log-check"),
        # A token change is in force in this process before its answer (TokenWatch.refresh), so
        # these wait for nothing from the reloader of the configuration (#464).
        ("POST", "/settings/tokens"),
        ("PUT", "/settings/tokens/{name}"),
        ("DELETE", "/settings/tokens/{name}"),
        ("PUT", "/settings/tokens/{name}/tier"),
        # This one waits itself, so that its answer says what the server offers then.
        ("PUT", "/settings/writes"),
        # These change the journal, which nothing has to load again.
        ("POST", "/journal/verify"),
        ("POST", "/journal/review"),
        ("POST", "/journal/restored"),
        ("POST", "/journal/remove-old"),
    }
)


async def _with_applied(state: WebState, response: Response) -> Response:
    """The answer of a save that succeeded, once what it saved is in force in this process (the
    reloader has served it, #408), with ``applied``: True, or False where it is not yet (the file
    was refused, or it took longer than :data:`APPLY_SECONDS`). A token made, a transport switched
    off, an address or an instance changed were each in force only at the reloader's next poll, up
    to 2 seconds later: the old token let in, the new one refused (#530). Left as it is where this
    process has no reloader."""
    if not 200 <= response.status_code < 300:
        return response
    applied = await _applied(state)
    if applied is None or not isinstance(response, JSONResponse):
        return response
    try:
        body = json.loads(bytes(response.body))
    except ValueError:
        return response
    if not isinstance(body, dict) or "applied" in body:
        return response
    skipped = {"content-length", "content-type"}
    headers = {k: v for k, v in response.headers.items() if k.lower() not in skipped}
    return JSONResponse(
        {**body, "applied": applied}, status_code=response.status_code, headers=headers
    )


class _Refused(Exception):
    def __init__(self, status: int, message: str, headers: Mapping[str, str] | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.headers = dict(headers or {})


def _error(status: int, message: str, headers: Mapping[str, str] | None = None) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status, headers=dict(headers or {}))


def _client(request: Request, trusted: tuple[Network, ...]) -> str:
    """The key the rate limits count: the client's IPv4 address, or its IPv6 /64, as
    :func:`mcparr.forwarded.client_address` resolves it."""
    client = client_address(request, trusted)
    if client is None:
        return "unknown"
    if isinstance(client, ipaddress.IPv6Address):
        if client.ipv4_mapped is not None:
            return str(client.ipv4_mapped)
        return str(ipaddress.IPv6Network((client, 64), strict=False))
    return str(client)


def _is_https(request: Request) -> bool:
    origin = request.headers.get("origin", "")
    return request.url.scheme == "https" or origin.lower().startswith("https://")


def _check_text(value: object, depth: int = 0) -> None:
    """Refuse lone surrogates anywhere in a parsed body: they cannot be written or compared."""
    if isinstance(value, str):
        value.encode("utf-8")
    elif isinstance(value, dict):
        for key, item in value.items():
            _check_text(key, depth + 1)
            _check_text(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _check_text(item, depth + 1)


async def _read_json(request: Request) -> object:
    """The request's JSON body: application/json, at most MAX_BODY_BYTES, valid UTF-8 text."""
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type != "application/json":
        raise _Refused(415, "the body must be application/json")
    length = request.headers.get("content-length")
    if length is not None and (not length.isdigit() or int(length) > MAX_BODY_BYTES):
        raise _Refused(413, "the body is too large")
    body = b""
    try:
        # A deadline for the whole body, so a client that sends it slowly cannot hold the
        # request open (#15).
        with anyio.fail_after(BODY_READ_SECONDS):
            async for chunk in request.stream():
                body += chunk
                if len(body) > MAX_BODY_BYTES:
                    raise _Refused(413, "the body is too large")
    except TimeoutError:
        raise _Refused(408, "the body was not sent in time") from None
    try:
        data = json.loads(body.decode("utf-8"))
        _check_text(data)
    except (UnicodeDecodeError, UnicodeEncodeError, ValueError, RecursionError):
        raise _Refused(400, "the body is not valid JSON") from None
    return data


async def _json_body(request: Request, keys: frozenset[str]) -> dict[str, str]:
    data = await _read_json(request)
    if (
        not isinstance(data, dict)
        or set(data) != keys
        or not all(isinstance(v, str) for v in data.values())
    ):
        raise _Refused(400, f"the body must be an object with the string fields {sorted(keys)}")
    return data


async def _json_object(
    request: Request, required: frozenset[str], optional: frozenset[str] = frozenset()
) -> dict[str, Any]:
    data = await _read_json(request)
    if not isinstance(data, dict) or not required <= set(data) <= required | optional:
        raise _Refused(
            400,
            f"the body must be an object with the fields {sorted(required)}"
            + (f" and optionally {sorted(optional)}" if optional else ""),
        )
    return data


def _set_session_cookie(response: Response, request: Request, cookie: str) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        cookie,
        max_age=int(auth.SESSION_MAX_AGE_SECONDS),
        path=request.scope.get("root_path") or "/",
        secure=_is_https(request),
        httponly=True,
        samesite="strict",
    )


def _clear_session_cookie(response: Response, request: Request) -> None:
    response.delete_cookie(
        SESSION_COOKIE,
        path=request.scope.get("root_path") or "/",
        secure=_is_https(request),
        httponly=True,
        samesite="strict",
    )


type Handler = Callable[[Request, WebState], Awaitable[Response]]


def _route(
    state: WebState, handler: Handler, *, login: bool, saves: bool = False
) -> Callable[[Request], Awaitable[Response]]:
    """Wrap a handler with the checks every route shares."""

    async def endpoint(request: Request) -> Response:
        try:
            if request.method not in _SAFE_METHODS and "origin" not in request.headers:
                raise _Refused(403, "a change needs an Origin header")
            if login:
                csrf = auth.session_csrf(state.db, request.cookies.get(SESSION_COOKIE))
                if csrf is None:
                    raise _Refused(401, "login required")
                if request.method not in _SAFE_METHODS:
                    sent = request.headers.get(CSRF_HEADER, "")
                    if not hmac.compare_digest(sent.encode("utf-8", "replace"), csrf.encode()):
                        raise _Refused(403, "the CSRF token is missing or wrong")
            response = await handler(request, state)
            return await _with_applied(state, response) if saves else response
        except _Refused as refused:
            return _error(refused.status, refused.message, refused.headers)
        except DatabaseError:
            _log.exception("web request failed: database unavailable")
            return _error(503, "the database is unavailable; see MCParr's log")

    # Whether this route waits for what it saved to be in force: a test looks for one that does not.
    endpoint.saves = saves  # type: ignore[attr-defined]
    return endpoint


# --- setup and login ----------------------------------------------------------------------------


async def _setup_state(request: Request, state: WebState) -> Response:
    if state.db.admin() is not None:
        raise _Refused(404, "not found")
    return JSONResponse({"setup_required": True})


async def _setup(request: Request, state: WebState) -> Response:
    if state.db.admin() is not None:
        raise _Refused(404, "not found")
    body = await _json_body(request, frozenset({"token", "username", "password"}))
    # The attempt is taken after the body is read, with no await before the check, so requests
    # sent in parallel are counted one by one.
    client = _client(request, state.trusted_proxies())
    wait = state.setups.reserve(client)
    if wait:
        raise _Refused(429, "too many attempts; try again later", {"Retry-After": str(wait)})
    if not auth.setup_token_matches(state.data_dir, body["token"]):
        state.refusals("setup refused: wrong setup token")
        raise _Refused(403, "the setup token is wrong")
    # The token is right, so the attempt is refunded even if the password is refused (#15).
    state.setups.succeeded(client)
    try:
        auth.create_admin(state.db, state.data_dir, body["username"], body["password"])
    except auth.AuthError as error:
        if state.db.admin() is not None:
            raise _Refused(404, "not found") from None
        raise _Refused(400, str(error)) from None
    state.health.clear("admin")
    _log.info("administrator created through first-run setup")
    return _logged_in(request, state, body["username"], status=201)


def _logged_in(request: Request, state: WebState, username: str, *, status: int) -> Response:
    session = auth.start_session(state.db)
    response = JSONResponse({"username": username, "csrf_token": session.csrf}, status_code=status)
    _set_session_cookie(response, request, session.cookie)
    return response


async def _login(request: Request, state: WebState) -> Response:
    body = await _json_body(request, frozenset({"username", "password"}))
    client = _client(request, state.trusted_proxies())
    wait = state.logins.reserve(client)
    if wait:
        raise _Refused(429, "too many failed logins; try again later", {"Retry-After": str(wait)})
    if not auth.login_matches(state.db, body["username"], body["password"]):
        state.refusals("login refused")
        raise _Refused(401, "the username or password is wrong")
    state.logins.succeeded(client)
    _log.info("administrator logged in")
    return _logged_in(request, state, body["username"], status=200)


async def _logout(request: Request, state: WebState) -> Response:
    auth.end_session(state.db, request.cookies.get(SESSION_COOKIE))
    response = Response(status_code=204)
    _clear_session_cookie(response, request)
    return response


async def _session(request: Request, state: WebState) -> Response:
    csrf = auth.session_csrf(state.db, request.cookies.get(SESSION_COOKIE))
    admin = state.db.admin()
    if csrf is None or admin is None:
        raise _Refused(401, "login required")
    return JSONResponse({"username": admin.username, "csrf_token": csrf})


# --- System -------------------------------------------------------------------------------------


def _changes_on(state: WebState) -> dict[str, Any] | None:
    """What the line "Changes are on" on every page goes by: not None only while the server
    offers a change that can be made, so not while changes are paused. None also where that
    can't be told, and then the pages say nothing. Reads the disk."""
    if state.running is None:
        return None
    try:
        running = state.running()
    except Exception as error:  # noqa: BLE001 - the status is answered whatever fails here
        _log.warning("whether changes are on was not read (%s)", type(error).__name__)
        return None
    if not running.offered or running.paused_until is not None:
        return None
    return {"until": running.ends, "seconds_left": running.seconds_left}


async def _status(request: Request, state: WebState) -> Response:
    changes = await anyio.to_thread.run_sync(_changes_on, state)
    return JSONResponse(
        {
            "changes": changes,
            "version": __version__,
            "python": platform.python_version(),
            "platform": f"{platform.system()} {platform.machine()}".strip(),
            "data_directory": str(state.data_dir),
            "started_at": state.started_at,
            "health": [
                {"key": m.key, "severity": m.severity.value, "message": m.message}
                | ({} if m.until is None else {"until": m.until})
                for m in state.health.messages()
            ],
        }
    )


def _int_param(request: Request, name: str, *, low: int, high: int) -> int | None:
    value = request.query_params.get(name)
    if value is None:
        return None
    # The length first: int() itself refuses a number of thousands of digits.
    if (
        not (value.isascii() and value.isdigit())
        or len(value) > len(str(high))
        or not low <= int(value) <= high
    ):
        raise _Refused(400, f"{name} must be a whole number from {low} to {high}")
    return int(value)


async def _logs(request: Request, state: WebState) -> Response:
    level = request.query_params.get("level", "DEBUG").upper()
    if level not in _LEVELS:
        raise _Refused(400, f"level must be one of {', '.join(_LEVELS)}")
    before = _int_param(request, "before", low=1, high=2**63 - 1)
    limit = _int_param(request, "limit", low=1, high=MAX_LOG_PAGE) or 100
    records = state.db.recent_logs(before_id=before, min_level=level, limit=limit)
    return JSONResponse(
        {
            "records": [
                {
                    "id": r.id,
                    "time": r.time,
                    "level": r.level.upper(),
                    "logger": r.logger,
                    "process": r.process,
                    "message": r.message,
                }
                for r in records
            ],
            "next_before": records[-1].id if len(records) == limit else None,
        }
    )


def _labels(state: WebState) -> dict[str, str]:
    """The friendly names of the instances the configuration has now (#468); none where it cannot
    be read."""
    try:
        return inst.instance_labels(_workspace(state).config)
    except inst.InstanceError:
        return {}


def _token_labels(state: WebState) -> dict[str, str]:
    """What Activity calls each token it has seen: its name now while it is on the list (a rename
    follows the history), else its last name and ``(revoked)``. Where the list cannot be read the
    last name stands alone: not known is not revoked."""
    last = state.db.token_names()
    try:
        live = {t.id: t.name for t in tokens_mod.current_tokens(state.data_dir).tokens}
    except CredentialError:
        return dict(last)
    labels = {i: f"{name} (revoked)" for i, name in last.items()}
    return {**labels, **live}


async def _activity(request: Request, state: WebState) -> Response:
    filters: dict[str, str] = {}
    for name in ACTIVITY_FILTERS:
        value = request.query_params.get(name)
        if value is not None:
            if len(value) > MAX_FILTER_LENGTH:
                raise _Refused(400, f"{name} is too long")
            filters[name] = value
    before = _int_param(request, "before", low=1, high=2**63 - 1)
    limit = _int_param(request, "limit", low=1, high=MAX_LOG_PAGE) or 100
    records = state.db.activity_page(before_id=before, filters=filters, limit=limit)
    return JSONResponse(
        {
            "entries": [
                {
                    "id": r.id,
                    "time": r.entry.time,
                    "client": r.entry.client,
                    "tool": r.entry.tool,
                    "instance": r.entry.instance,
                    "arguments": r.entry.arguments,
                    "outcome": r.entry.outcome,
                    "duration_ms": r.entry.duration_ms,
                    "result_bytes": r.entry.result_bytes,
                    "transport": r.entry.transport,
                    "address": r.entry.address,
                    "masking_shown": r.entry.masking_shown,
                    "reason": r.entry.reason,
                    "token": r.entry.token_id,
                    "token_name": r.entry.token_name,
                }
                for r in records
            ],
            "next_before": records[-1].id if len(records) == limit else None,
            "values": state.db.activity_values(),
            "labels": _labels(state),
            "token_labels": _token_labels(state),
        }
    )


async def _not_found(request: Request, error: Exception) -> Response:
    return _error(404, "not found")


async def _server_error(request: Request, error: Exception) -> Response:
    _log.error("web request failed: unexpected %s", type(error).__name__)
    return _error(500, "internal error; see MCParr's log")


async def _not_built(request: Request) -> Response:
    return PlainTextResponse(
        "The web interface is not built into this copy of MCParr: run `npm run build` in ui/.\n",
        status_code=503,
    )


# --- Instances (section 7) ----------------------------------------------------------------------


def _workspace(state: WebState) -> inst.Workspace:
    raw = inst.read_config_bytes(state.data_dir)
    try:
        config = inst.parse_bytes(raw, state.kinds, state.tools)
    except ConfigError as error:
        raise inst.InstanceError(409, f"fix config.yaml first: {error}") from None
    try:
        credentials = open_credential_file(state.data_dir, create=False)
    except CredentialError as error:
        raise inst.InstanceError(409, f"fix the credential file first: {error}") from None
    return inst.Workspace(
        raw=raw,
        config=config,
        credentials=credentials,
        kinds=state.kinds,
        tools=state.tools,
        env=state.env,
        db=state.db,
        data_dir=state.data_dir,
    )


def _instance_error(error: inst.InstanceError) -> Response:
    body: dict[str, Any] = {"error": error.message}
    if error.field is not None:
        body["field"] = error.field
        body["suggestion"] = error.suggestion
    if error.problems:
        body["problems"] = [
            {"field": p.field, "key": p.key, "message": p.message} for p in error.problems
        ]
    return JSONResponse(body, status_code=error.status)


def _check_password(request: Request, state: WebState, password: str) -> None:
    """Check the administrator's password, sent again to change the username or the password: the
    only change that asks for it.

    It counts against the login limits, so a stolen session cannot guess it."""
    admin = state.db.admin()
    if admin is None:
        raise _Refused(403, "the password is wrong")
    client = _client(request, state.trusted_proxies())
    wait = state.logins.reserve(client)
    if wait:
        raise _Refused(429, "too many failed logins; try again later", {"Retry-After": str(wait)})
    if not auth.login_matches(state.db, admin.username, password):
        state.refusals("password check refused")
        raise _Refused(403, "the password is wrong")
    state.logins.succeeded(client)


def _revision(body: Mapping[str, Any], ws: inst.Workspace) -> None:
    if body.get("revision") != ws.revision:
        raise inst.InstanceError(409, inst.CHANGED_SINCE_LOADED)


def _record_writes(
    state: WebState,
    config: Config,
    *,
    current: Callable[[], bool] | None = None,
    write: Callable[[], None] | None = None,
) -> None:
    """Record in the journal the settings of changes ``config`` gives: as the file's, where
    ``current`` still says that the file holds what they were read from, or with ``write``, the
    save made here, as this interface's. ``write`` runs with the record, so that
    no reload records the change as a hand edit first. Where it cannot be recorded, the save is
    made all the same and no action is offered."""
    if state.changes is None:
        if write is not None:
            write()
        return
    settings = write_settings.resolve(config.writes, config.instances, state.actions)
    if write is None:
        state.changes.record(settings, current=current)
        return
    actor = None
    try:
        admin = state.db.admin()
        actor = None if admin is None else admin.username
    except (DatabaseError, sqlite3.Error) as error:
        # The save, and what it undoes if it fails, must not be lost to the name of who saved.
        _log.warning("who saved was not read: %s", type(error).__name__)
    state.changes.record(settings, source="web", actor=actor, write=write)


def _record_file_writes(state: WebState, ws: inst.Workspace) -> None:
    """Record what ``ws`` read from the file as the file's. Not where the file has moved on, as
    under a save of the change settings: the reading would be written down as a hand edit that
    nobody made."""
    _record_writes(
        state, ws.config, current=lambda: inst.read_config_bytes(state.data_dir) == ws.raw
    )


def _apply(state: WebState, ws: inst.Workspace, change: inst.Change) -> str:
    """Write a validated change so that a failure at any step leaves files a reload accepts:
    first every stored value either config needs, then config.yaml, then the bindings, and last
    the stored values the new config no longer needs. If config.yaml is not replaced, the
    credential file is put back as it was, so no stored value is left without its instance (#20)."""
    # One lock for every writer of the credential file, so a token revoked or replaced meanwhile
    # (the command line, another request) is not put back by a file read before it (#464).
    try:
        with credential_lock(state.data_dir):
            return _apply_locked(state, ws, change)
    except CredentialError as error:
        _log.error("the change could not be written: %s", type(error).__name__)
        raise inst.InstanceError(
            500, f"the change could not be written: {type(error).__name__}; see MCParr's log"
        ) from None


def _carrying_token(state: WebState, credentials: CredentialFile) -> CredentialFile:
    """``credentials`` with the bearer token's hash the file on disk holds now, which a change
    to instances never makes and must not undo."""
    current = open_credential_file(state.data_dir, create=False)
    return dataclasses.replace(credentials, mcp_token_sha256=current.mcp_token_sha256)


def _apply_locked(state: WebState, ws: inst.Workspace, change: inst.Change) -> str:
    # write_config refuses to replace a config.yaml edited since ws read it (#23).
    interim = change.interim.stored != ws.credentials.stored
    written: list[bytes] = []

    def write() -> None:
        written.append(inst.write_config(state.data_dir, change.config, ws.raw))

    try:
        if interim:
            save_credential_file(state.data_dir, _carrying_token(state, change.interim))
        _record_writes(state, change.config, write=write)
    except (OSError, CredentialError, inst.InstanceError) as error:
        if interim:
            _restore_credentials(state, ws)
        if isinstance(error, inst.InstanceError):
            raise
        _log.error("the change could not be written: %s", type(error).__name__)
        raise inst.InstanceError(
            500, f"the change could not be written: {type(error).__name__}; see MCParr's log"
        ) from None
    try:
        for identity in change.removed_identities:
            state.db.remove_bindings(identity)
        _bind(state, change.unbound)
        # Written if it differs from the file on disk, in its stored values or only in the old
        # values it holds (#148): an expired value leaves the file at any save of an instance (a
        # delete drops only its own).
        if change.credentials != (change.interim if interim else ws.credentials):
            save_credential_file(state.data_dir, _carrying_token(state, change.credentials))
    except (OSError, CredentialError) as error:
        _log.error("the change could not be written: %s", type(error).__name__)
        raise inst.InstanceError(
            500, f"the change could not be written: {type(error).__name__}; see MCParr's log"
        ) from None
    return inst.revision_of(written[0])


def _bind(state: WebState, unbound: Iterable[tuple[str, str]]) -> None:
    """Confirm each credential for its address."""
    for identity, origin in unbound:
        if identity.startswith("stored:"):
            # A stored value is bound to one origin only, so no older binding can return.
            state.db.remove_bindings(identity)
        state.db.confirm_binding(identity, origin)


def _restore_credentials(state: WebState, ws: inst.Workspace) -> None:
    """Put the credential file back as ``ws`` read it, after a change whose config was not
    written. If that fails too, the interim file stays: a reload accepts it, and it holds each
    value the change replaced (R4)."""
    try:
        save_credential_file(state.data_dir, _carrying_token(state, ws.credentials))
    except (OSError, CredentialError) as error:
        _log.error("the credential file could not be put back: %s", type(error).__name__)


def _unknown_overrides(state: WebState) -> tuple[bytes, list[str], Config] | None:
    try:
        raw = inst.read_config_bytes(state.data_dir)
    except inst.InstanceError:
        return None
    found = tools_page.unknown_overrides(raw, state.kinds, state.tools)
    return None if found is None else (raw, *found)


async def _tools(request: Request, state: WebState) -> Response:
    try:
        ws = _workspace(state)
    except inst.InstanceError as error:
        body: dict[str, Any] = {"revision": None, "error": error.message, "tools": []}
        found = _unknown_overrides(state)
        if found is not None:
            # The one problem the page can fix: switches for tools this MCParr does not have.
            raw, names, _ = found
            body["unknown_overrides"] = names
            body["config_revision"] = inst.revision_of(raw)
        return JSONResponse(body)
    return JSONResponse(
        {
            "revision": ws.revision,
            "default": ws.config.tools.default.value,
            "tools": tools_page.tool_views(state.kinds, ws.config),
        }
    )


async def _save_tools(request: Request, state: WebState) -> Response:
    body = await _json_object(request, required=frozenset({"revision", "tools"}))
    try:
        ws = _workspace(state)
        _revision(body, ws)
        config = tools_page.plan_tools(ws, body["tools"])
        try:
            raw = inst.write_config(state.data_dir, config, ws.raw)
        except OSError as error:
            _log.error("the tool switches could not be written: %s", type(error).__name__)
            raise inst.InstanceError(
                500, f"the change could not be written: {type(error).__name__}; see MCParr's log"
            ) from None
    except inst.InstanceError as error:
        return _instance_error(error)
    return JSONResponse(
        {
            "revision": inst.revision_of(raw),
            "default": config.tools.default.value,
            "tools": tools_page.tool_views(state.kinds, config),
        }
    )


async def _drop_unknown_overrides(request: Request, state: WebState) -> Response:
    """Remove from ``config.yaml`` the switches of tools this MCParr does not have, when they are
    its only problem: exactly the names the page showed, at the revision it showed them (#23)."""
    body = await _json_object(request, required=frozenset({"revision", "names"}))
    try:
        found = _unknown_overrides(state)
        if found is None:
            raise inst.InstanceError(409, "config.yaml has no unknown tools to remove; reload")
        raw, names, config = found
        if body["revision"] != inst.revision_of(raw) or body["names"] != names:
            raise inst.InstanceError(409, inst.CHANGED_SINCE_LOADED)
        try:
            inst.write_config(state.data_dir, config, raw)
        except OSError as error:
            _log.error("config.yaml could not be written: %s", type(error).__name__)
            raise inst.InstanceError(
                500, f"the change could not be written: {type(error).__name__}; see MCParr's log"
            ) from None
    except inst.InstanceError as error:
        return _instance_error(error)
    _log.info("the switches of %d unknown tools were removed from config.yaml", len(names))
    return await _tools(request, state)


def _single_header(request: Request, name: str) -> str | None:
    values = request.headers.getlist(name)
    return values[0] if len(values) == 1 else None


async def _general(request: Request, state: WebState) -> Response:
    try:
        ws = _workspace(state)
    except inst.InstanceError as error:
        return JSONResponse({"revision": None, "error": error.message})
    admin = state.db.admin()
    return JSONResponse(
        settings_page.general_view(ws, state.env, admin.username if admin else None)
    )


def _checked_general(
    request: Request, state: WebState, ws: inst.Workspace, server: object
) -> Config:
    host, origin = _single_header(request, "host"), _single_header(request, "origin")
    return settings_page.check_general(ws, server, state.env, host, origin)


async def _check_general(request: Request, state: WebState) -> Response:
    """What a Save of these settings would refuse, with nothing written (#619): the page asks it
    where it holds a value it cannot send, so that every wrong field is marked at once."""
    body = await _json_object(request, required=frozenset({"server"}))
    try:
        _checked_general(request, state, _workspace(state), body["server"])
    except inst.InstanceError as error:
        return _instance_error(error)
    return JSONResponse({})


async def _save_general(request: Request, state: WebState) -> Response:
    body = await _json_object(request, required=frozenset({"revision", "server"}))
    try:
        ws = _workspace(state)
        _revision(body, ws)
        config = _checked_general(request, state, ws, body["server"])
        try:
            raw = inst.write_config(state.data_dir, config, ws.raw)
        except OSError as error:
            _log.error("the settings could not be written: %s", type(error).__name__)
            raise inst.InstanceError(
                500, f"the change could not be written: {type(error).__name__}; see MCParr's log"
            ) from None
        written = dataclasses.replace(ws, raw=raw, config=config)
        _log.info("the general settings (the server section of config.yaml) were saved")
        # Turned off: the snapshots of the apps are deleted now, not at the next hourly prune.
        if not config.server.keep_snapshots:
            try:
                await anyio.to_thread.run_sync(state.db.snapshot_clear)
            except DatabaseError as error:
                _log.error("the snapshots could not be deleted: %s", error)
                raise inst.InstanceError(
                    500, "the setting is saved, but the snapshots could not be deleted: see the log"
                ) from None
        # 0 takes every old credential value off the disk now (#148). A shorter time does not:
        # each value's time was fixed when it was stored, and the hourly prune takes it off.
        try:
            prune_retired(
                state.data_dir, now=time.time(), days=config.server.changed_credentials_held_days
            )
        except CredentialError as error:
            _log.error("old credential values could not be pruned: %s", type(error).__name__)
    except inst.InstanceError as error:
        return _instance_error(error)
    admin = state.db.admin()
    return JSONResponse(
        settings_page.general_view(written, state.env, admin.username if admin else None)
    )


# --- Tokens (#464) ------------------------------------------------------------------------------

# What the page cannot know, said as such: a null is "not known", never "none".
_NOT_KNOWN: Final = None


def _token_view(
    token: tokens_mod.Token,
    used: Mapping[str, float] | None,
    calls: Mapping[str, tuple[str, str | None]],
    now: float,
) -> dict[str, Any]:
    # ``used`` is None where the database could not be read: then "never used" is not known, and
    # ``last_used_known`` is false, which a page must not show as a token nobody used.
    last = None if used is None else used.get(token.id)
    client, address = calls.get(token.id, (None, None))
    return {
        "id": token.id,
        "name": token.name,
        "made": token.made,
        "expires": token.expires,
        "last_used": last,
        "last_used_known": used is not None,
        "state": token.state(now),
        "tier": token.tier.value,
        # The file holds a level for it that is not taken.
        "tier_fault": token.tier_fault,
        # From Activity: the latest recorded tool call of the token. None is not known, not none: a
        # token that connected and listed tools only, or was used before 0.6.2, has no call.
        "last_client": client,
        "last_address": address,
        # The MCP library keeps the sessions, and MCParr has no count of them.
        "open_sessions": _NOT_KNOWN,
    }


def _highest_tier(state: WebState) -> Tier:
    """The least level that allows every action of this build: no token is raised above what
    they need."""
    return next(t for t in Tier if all(tier_allows(t, a.cls) for a in state.actions.values()))


def _levels(state: WebState) -> list[dict[str, Any]]:
    """Each level a token can be given here, with the actions it allows."""
    highest = _highest_tier(state)
    found = []
    for tier in Tier:
        allowed = [a.title for a in state.actions.values() if tier_allows(tier, a.cls)]
        found.append({"tier": tier.value, "actions": allowed})
        if tier is highest:
            break
    return found


def _token_list(state: WebState, now: float | None = None) -> dict[str, Any]:
    moment = time.time() if now is None else now
    try:
        current = tokens_mod.current_tokens(state.data_dir)
    except CredentialError as error:
        raise inst.InstanceError(409, f"fix the token files first: {error}") from None
    used: dict[str, float] | None
    calls: dict[str, tuple[str, str | None]] = {}
    try:
        used = state.db.token_last_used(moment)
        calls = state.db.token_last_calls()
    except DatabaseError:
        used = None
    return {
        "revision": current.revision,
        "max": tokens_mod.MAX_TOKENS,
        "levels": _levels(state),
        "tokens": [_token_view(t, used, calls, moment) for t in current.tokens],
    }


async def _tokens(request: Request, state: WebState) -> Response:
    try:
        return JSONResponse(_token_list(state))
    except inst.InstanceError as error:
        return _instance_error(error)


def _token_change(error: tokens_mod.TokenError) -> inst.InstanceError:
    """A refused change as the page is told. Both 409s are said in words that name no secret."""
    if isinstance(error, tokens_mod.StaleTokens):
        return _StaleTokens(409, "the tokens changed since this page loaded: reload and try again")
    if isinstance(error, tokens_mod.TokenConflict):
        return inst.InstanceError(409, str(error))
    if isinstance(error, tokens_mod.TokenInvalid):
        return inst.InstanceError(400, str(error))
    return inst.InstanceError(409, f"fix the token files first: {error}")


class _StaleTokens(inst.InstanceError):
    """A change drawn from an older list, so the page can tell it from a name in use."""


def _token_error(error: inst.InstanceError) -> Response:
    body: dict[str, Any] = {"error": error.message}
    if isinstance(error, _StaleTokens):
        body["code"] = "stale"
    return JSONResponse(body, status_code=error.status)


def _in_force(state: WebState, listed: dict[str, Any]) -> dict[str, Any]:
    """``listed`` with ``applied``: True where this process has the tokens in force already."""
    return {**listed, "applied": True} if state.tokens is not None else listed


def _token_write[T](state: WebState, action: Callable[[], T], *, refresh: bool = True) -> T:
    try:
        result = action()
        if refresh and state.tokens is not None:
            # In force in this process before the answer is given.
            state.tokens.refresh()
        return result
    except tokens_mod.TokenError as error:
        raise _token_change(error) from None
    except (OSError, CredentialError) as error:
        _log.error("the token files could not be written: %s", type(error).__name__)
        raise inst.InstanceError(
            500, f"the tokens could not be written: {type(error).__name__}; see MCParr's log"
        ) from None


def _revision_of(body: Mapping[str, Any]) -> str:
    revision = body["revision"]
    if not isinstance(revision, str):
        raise _Refused(400, "revision must be text")
    return revision


async def _make_token(request: Request, state: WebState) -> Response:
    """Make a token beside the others and show it once. It never replaces one."""
    body = await _json_object(
        request, required=frozenset({"name", "revision"}), optional=frozenset({"expires", "tier"})
    )
    name, expires = body["name"], body.get("expires", "never")
    if not isinstance(name, str) or not isinstance(expires, str | None):
        raise _Refused(400, "name and expires must be text")
    tier = _level_of(body.get("tier", Tier.READ.value))
    address = _client(request, state.trusted_proxies())
    when = time.time()

    def make() -> str:
        until = tokens_mod.parse_expires(
            "never" if expires is None else expires, when, for_page=True
        )
        write = functools.partial(
            tokens_mod.make_token,
            state.data_dir,
            name,
            until,
            now=when,
            expected=_revision_of(body),
        )
        if tier is Tier.READ:
            return write()
        _check_raise(state, name, tier)
        token_id = tokens_mod.new_token_id(
            state.data_dir, name, until, now=when, expected=_revision_of(body)
        )
        with _recorded_raise(
            state,
            token_id,
            name,
            Tier.READ,
            tier,
            f"made, level {Tier.READ.value} -> {tier.value}",
            address,
            refused="the token was not made: the journal cannot record its level, see Journal. "
            "A read-only token can still be made",
        ):
            return write(tier=tier, token_id=token_id)

    try:
        value = await anyio.to_thread.run_sync(
            functools.partial(_token_write, state, make, refresh=False)
        )
    except inst.InstanceError as error:
        return _token_error(error)
    _log.info("a bearer token was made for the HTTP transport")
    applied = True
    try:
        if state.tokens is not None:
            state.tokens.refresh()
    except (OSError, CredentialError, DatabaseError) as error:
        _log.warning("the tokens could not be read after one was made: %s", type(error).__name__)
        applied = False
    # The token is on the list now, and this answer is the only place its value is shown. A list
    # that cannot be read after the write must not take the value away: it is given without the
    # list, and the page loads the list again.
    try:
        shown: dict[str, Any] = await anyio.to_thread.run_sync(_token_list, state, when)
        shown = _in_force(state, shown)
    except (inst.InstanceError, OSError, CredentialError, DatabaseError) as error:
        _log.warning(
            "the list of tokens could not be read after one was made: %s", type(error).__name__
        )
        shown = {
            "list_unavailable": True,
            "notes": ["The token is made. The list could not be read: load it again."],
        }
    if not applied:
        shown = {**shown, "applied": False}
    return JSONResponse(
        {**shown, "token": value, "name": name}, headers={"Cache-Control": "no-store"}
    )


async def _rename_token(request: Request, state: WebState) -> Response:
    body = await _json_object(request, frozenset({"name", "revision"}))
    new = body["name"]
    if not isinstance(new, str):
        raise _Refused(400, "name must be text")
    old = request.path_params["name"]
    renamed: list[tokens_mod.Renamed] = []
    try:
        _token_write(
            state,
            lambda: renamed.append(
                tokens_mod.rename_token(state.data_dir, old, new, expected=_revision_of(body))
            ),
        )
        listed = _token_list(state)
    except inst.InstanceError as error:
        return _token_error(error)
    # After the tokens' lock is gone, and off the loop. The answer waits a moment at most; a write
    # that is still waiting for a locked database ends or fails by itself, and a stop does not
    # wait for it.
    with anyio.move_on_after(RENAME_NOTE_SECONDS):
        await anyio.to_thread.run_sync(
            functools.partial(tokens_mod.keep_renamed_name, state.data_dir, renamed[0]),
            abandon_on_cancel=True,
        )
    _log.info("a bearer token was renamed")
    if renamed and renamed[0].had is not Tier.READ and old != new:
        lost = tokens_mod.Lost(renamed[0].token_id, renamed[0].had)
        await _record_lower(request, state, old, lost, f"renamed to {new}")
    return JSONResponse(_in_force(state, listed))


async def _revoke_token(request: Request, state: WebState) -> Response:
    body = await _json_object(request, frozenset({"revision"}))
    name = request.path_params["name"]
    revoked: list[tokens_mod.Lost] = []
    try:
        _token_write(
            state,
            lambda: revoked.append(
                tokens_mod.revoke_token(state.data_dir, name, expected=_revision_of(body))
            ),
        )
        listed = _token_list(state)
    except inst.InstanceError as error:
        return _token_error(error)
    _log.info("a bearer token was revoked")
    if revoked and revoked[0].tier is not Tier.READ:
        await _record_lower(request, state, name, revoked[0], "revoked")
    return JSONResponse(_in_force(state, listed))


def _record_tier(
    state: WebState, token_id: str, name: str, tier: Tier, words: str, address: str
) -> bool:
    """A change of a token's level, in the journal. False where it could not be recorded."""
    if state.journal is None:
        return False
    try:
        admin = state.db.admin()
    except DatabaseError:
        _log.error("a change of a token's level was not recorded in the journal")
        return False
    entry = Entry(
        token_id=token_id,
        tier=tier.value,
        client=admin.username if admin else None,
        address=address,
        # The name last: a name such as "password" followed by a colon would be masked with what
        # follows it.
        plan=f"{words} (token {name})",
        detail="source: web",
        declared=(),
    )
    try:
        state.journal.record("config", entry)
    except (Refused, DatabaseError, OSError):
        _log.error("a change of a token's level was not recorded in the journal")
        return False
    return True


async def _record_lower(
    request: Request, state: WebState, name: str, lost: tokens_mod.Lost, what: str
) -> None:
    """A token that lost its level. It is done whether or not it can be recorded."""
    words = f"{what}, level {lost.tier.value} -> read"
    address = _client(request, state.trusted_proxies())
    await anyio.to_thread.run_sync(
        _record_tier, state, lost.token_id, name, Tier.READ, words, address
    )


def _level_of(value: object) -> Tier:
    tier = next((t for t in Tier if t.value == value), None)
    if tier is None:
        raise _Refused(400, "that is not a level")
    return tier


def _check_raise(state: WebState, name: str, tier: Tier) -> None:
    """Refuse a level above ``read`` that the token of this name may not be given."""
    if name == tokens_mod.DEFAULT_NAME:
        raise tokens_mod.TokenInvalid(
            "default is the token from before tokens had names, and it stays read-only: "
            "make a new token and give that one the level"
        )
    if list(Tier).index(tier) > list(Tier).index(_highest_tier(state)):
        raise tokens_mod.TokenInvalid("no change in this version needs that level")


@contextlib.contextmanager
def _recorded_raise(
    state: WebState,
    token_id: str,
    name: str,
    had: Tier,
    tier: Tier,
    words: str,
    address: str,
    *,
    refused: str,
) -> Iterator[None]:
    """Record a raise before the block writes it, and say so where the block could not. Where it
    cannot be recorded, ``refused`` is raised and the block does not run."""
    if not _record_tier(state, token_id, name, tier, words, address):
        raise tokens_mod.TokenConflict(refused)
    try:
        yield
    except (tokens_mod.TokenError, OSError, CredentialError):
        _record_tier(state, token_id, name, had, f"{words} was not made", address)
        raise


async def _set_tier(request: Request, state: WebState) -> Response:
    """Give a token a level. A raise is recorded before it is made, and not made where it cannot
    be recorded; a level is lowered whatever the journal says."""
    body = await _json_object(request, frozenset({"tier", "revision"}))
    name = request.path_params["name"]
    tier = _level_of(body["tier"])
    address = _client(request, state.trusted_proxies())

    def change() -> None:
        revision = _revision_of(body)
        current = tokens_mod.current_tokens(state.data_dir)
        token = next((t for t in current.tokens if t.name == name), None)
        if token is None or current.revision != revision:
            raise tokens_mod.StaleTokens("the tokens changed")
        # A level that could not be read is written again even where the choice is the same.
        if tier is token.tier and not token.tier_fault:
            return
        # A level is higher than another if it allows what the other does not.
        raising = list(Tier).index(tier) > list(Tier).index(token.tier)
        had = "not readable" if token.tier_fault else token.tier.value
        words = f"level {had} -> {tier.value}"
        write = functools.partial(
            tokens_mod.set_token_tier, state.data_dir, name, tier, expected=revision
        )
        if not raising:
            write()
            _record_tier(state, token.id, name, tier, words, address)
            return
        _check_raise(state, name, tier)
        with _recorded_raise(
            state,
            token.id,
            name,
            token.tier,
            tier,
            words,
            address,
            refused="the level was not raised: the journal cannot record it, see Journal",
        ):
            write()

    try:
        await anyio.to_thread.run_sync(
            functools.partial(_token_write, state, change, refresh=False)
        )
        if state.tokens is not None:
            state.tokens.refresh()
        listed = await anyio.to_thread.run_sync(_token_list, state)
    except inst.InstanceError as error:
        return _token_error(error)
    return JSONResponse(_in_force(state, listed))


async def _change_login(request: Request, state: WebState) -> Response:
    body = await _json_object(
        request,
        required=frozenset({"username", "password"}),
        optional=frozenset({"new_password"}),
    )
    username, password, new_password = body["username"], body["password"], body.get("new_password")
    if (
        not isinstance(username, str)
        or not isinstance(password, str)
        or not (new_password is None or isinstance(new_password, str))
    ):
        raise _Refused(400, "username, password and new_password must be text")
    _check_password(request, state, password)
    try:
        auth.change_login(state.db, username, new_password)
    except auth.AuthError as error:
        raise _Refused(400, str(error)) from None
    admin = state.db.admin()
    if admin is None:
        raise _Refused(400, "there is no administrator")
    # Every session ended with the change, so one opened with the old password is cut off. The
    # session that made it has just given the password, and is given a new session id and CSRF
    # token in place of its old ones.
    _log.info("the administrator's login was changed; every other session ended")
    return _logged_in(request, state, admin.username, status=200)


async def _logging(request: Request, state: WebState) -> Response:
    try:
        ws = _workspace(state)
    except inst.InstanceError as error:
        return JSONResponse({"revision": None, "error": error.message, "destinations": []})
    return JSONResponse(logging_page.logging_view(ws, state.health))


async def _save_logging(request: Request, state: WebState) -> Response:
    body = await _json_object(request, required=frozenset({"revision", "destinations"}))
    try:
        ws = _workspace(state)
        _revision(body, ws)
        config = logging_page.plan_logging(ws, body["destinations"])
        try:
            raw = inst.write_config(state.data_dir, config, ws.raw)
        except OSError as error:
            _log.error("the log export settings could not be written: %s", type(error).__name__)
            raise inst.InstanceError(
                500, f"the change could not be written: {type(error).__name__}; see MCParr's log"
            ) from None
        written = dataclasses.replace(ws, raw=raw, config=config)
        _log.info("the log export settings (the log destinations) were saved")
    except inst.InstanceError as error:
        return _instance_error(error)
    return JSONResponse(logging_page.logging_view(written, state.health))


def _take_test_slot(request: Request, state: WebState) -> None:
    """Take a Test slot, then reserve the client's attempt, so a Test refused as busy does not
    use one up. Raises 429 if refused; the slot is held on return and the caller releases it."""
    if not state.test_slots.take():
        raise _Refused(429, "other tests are running; try again shortly", {"Retry-After": "5"})
    wait = state.tests.reserve(_client(request, state.trusted_proxies()))
    if wait:
        state.test_slots.release()
        raise _Refused(429, "too many tests; try again later", {"Retry-After": str(wait)})


async def _test_logging(request: Request, state: WebState) -> Response:
    """Send one test record to a destination, saved or not (PRD section 7)."""
    body = await _json_object(request, required=frozenset({"destination"}))
    try:
        destination = logging_page.parse_destination(body["destination"])
    except inst.InstanceError as error:
        return _instance_error(error)
    # Counted with the instances' Tests (#38).
    _take_test_slot(request, state)
    try:
        problem = logging_page.ca_file_problem(destination)
        if problem is not None:
            return JSONResponse({"ok": False, "error": problem})
        await send_probe(destination, hostname=default_hostname(), now=time.time())
    except EXPORT_ERRORS as error:
        return JSONResponse({"ok": False, "error": logging_page.probe_failure(error)})
    finally:
        state.test_slots.release()
    return JSONResponse({"ok": True})


# --- Settings, Masking (#333) -------------------------------------------------------------------


def _masking_kinds(state: WebState) -> dict[str, KindMasking]:
    return capabilities(state.kinds)


async def _masking(request: Request, state: WebState) -> Response:
    try:
        ws = _workspace(state)
    except inst.InstanceError as error:
        return JSONResponse({"revision": None, "error": error.message, "services": []})
    return JSONResponse(masking_page.masking_view(ws, _masking_kinds(state)))


def _write_masking(
    state: WebState,
    ws: inst.Workspace,
    caps: Mapping[str, KindMasking],
    config: Config,
    resolved: Resolved,
) -> bytes:
    """Write ``config`` (the masking settings, and with them whatever else the caller changed) and
    log the masking changes, together: the rows are inserted, then the file written, then both
    committed, so a failure at any point leaves the file and the log both as they were (and a
    process that dies between the write and the commit leaves the file changed, which the next
    start logs as a file change). What the file held before, if no process has reloaded it yet, is
    logged first as a file change, so the rows by the web name only what was changed here."""
    admin = state.db.admin()
    log = MaskingLog(state.db, caps)
    written_raw: list[bytes] = []
    held = resolve(ws.config.masking, caps)

    def write() -> None:
        written_raw.append(inst.write_config(state.data_dir, config, ws.raw))

    def put_back() -> None:
        if written_raw:
            inst.restore_config(state.data_dir, ws.raw, written_raw[0])

    try:
        log.record(
            resolved.policy,
            source="web",
            actor=admin.username if admin else None,
            reports=resolved.reports,
            file_held=(held.policy, held.reports),
            apply=write,
            undo=put_back,
        )
    except OSError as error:
        _log.error("the masking settings could not be written: %s", type(error).__name__)
        raise inst.InstanceError(
            500, f"the change could not be written: {type(error).__name__}; see MCParr's log"
        ) from None
    return written_raw[0]


async def _save_masking(request: Request, state: WebState) -> Response:
    body = await _json_object(request, required=frozenset({"revision", "services"}))
    caps = _masking_kinds(state)
    try:
        ws = _workspace(state)
        _revision(body, ws)
        config, resolved = masking_page.plan_masking(ws, caps, body["services"])
        raw = _write_masking(state, ws, caps, config, resolved)
        written = dataclasses.replace(ws, raw=raw, config=config)
    except inst.InstanceError as error:
        return _instance_error(error)
    return JSONResponse(masking_page.masking_view(written, caps))


async def _masking_changes(request: Request, state: WebState) -> Response:
    limit = _int_param(request, "limit", low=1, high=masking_page.MAX_CHANGES)
    before = _int_param(request, "before", low=1, high=2**63 - 1)
    return JSONResponse(
        masking_page.changes_view(state.db, limit or masking_page.DEFAULT_CHANGES, before)
    )


# --- changes: their settings and the journal -----------------------------------------------------


def _tokens_allowed(state: WebState) -> int | None:
    """How many tokens in use have a level above read; None where that cannot be told."""
    try:
        tokens = tokens_mod.current_tokens(state.data_dir).tokens
    except CredentialError:
        return None
    now = time.time()
    return sum(1 for t in tokens if t.tier is not Tier.READ and not t.expired(now))


def _writes_answer(state: WebState, ws: inst.Workspace) -> dict[str, Any]:
    if state.changes is None:
        raise inst.InstanceError(503, "this process records no change settings")
    return writes_page.page_view(
        ws,
        state.actions,
        state.changes,
        journal=state.journal,
        running=None if state.running is None else state.running(),
        tokens_allowed=_tokens_allowed(state),
    )


async def _writes(request: Request, state: WebState) -> Response:
    def read() -> dict[str, Any]:
        try:
            ws = _workspace(state)
        except inst.InstanceError as error:
            if state.changes is None:
                raise
            # A file that cannot be used does not stop what the server offers from being said.
            running = None if state.running is None else state.running()
            now = writes_page.running_view(
                None, state.actions, state.changes, state.journal, running
            )
            said = {"revision": None, "error": error.message}
            return {**said, "has_actions": bool(state.actions), **now}
        return _writes_answer(state, ws)

    try:
        return JSONResponse(await anyio.to_thread.run_sync(read))
    except inst.InstanceError as error:
        return _instance_error(error)


async def _save_writes(request: Request, state: WebState) -> Response:
    body = await _json_object(request, frozenset({"revision", "changes"}))
    address = _client(request, state.trusted_proxies())

    def save() -> None:
        ws = _workspace(state)
        _revision(body, ws)
        if state.changes is None:
            raise inst.InstanceError(503, "this process records no change settings")
        data = writes_page.plan_patch(ws, body["changes"], state.actions)
        config = writes_page.plan_writes(ws, data, state.actions)
        admin = state.db.admin()
        writes_page.save_writes(
            ws,
            config,
            state.actions,
            state.changes,
            actor=admin.username if admin else None,
            address=address,
        )

    try:
        await anyio.to_thread.run_sync(save)
        # The server takes the file before the answer says what it offers (NOT_SAVES).
        applied = await _applied(state)
        answer = await anyio.to_thread.run_sync(lambda: _writes_answer(state, _workspace(state)))
    except inst.InstanceError as error:
        return _instance_error(error)
    return JSONResponse(answer if applied is None else {**answer, "applied": applied})


def _journal_of(state: WebState) -> Journal:
    if state.journal is None:
        raise inst.InstanceError(503, "this process has no journal")
    return state.journal


def _names(state: WebState) -> dict[str, str]:
    """What the Changes page calls each instance the configuration has now: its friendly name,
    else the app's name where the instance is named as the app, else its own name."""
    try:
        instances = _workspace(state).config.instances
    except inst.InstanceError:
        return {}
    labels = _labels(state)
    return {
        i.name: labels.get(i.name)
        or (masking_page.title_of(i.kind) if i.name == i.kind else i.name)
        for i in instances
    }


async def _journal(request: Request, state: WebState) -> Response:
    event = request.query_params.get("event")
    if event is not None and event not in journal_page.EVENTS:
        raise _Refused(400, "event is not one the journal records")
    attention = request.query_params.get("attention")
    if attention not in (None, "1"):
        raise _Refused(400, "attention must be 1")
    before = _int_param(request, "before", low=1, high=2**63 - 1)
    limit = _int_param(request, "limit", low=1, high=journal_page.MAX_PAGE)

    def read() -> dict[str, Any]:
        journal = _journal_of(state)
        page = journal_page.entries(
            state.db,
            event=event,
            attention=attention is not None,
            before=before,
            limit=limit or journal_page.PAGE,
            token_names=_token_labels(state),
            titles={name: action.title for name, action in state.actions.items()},
        )
        return {
            **page,
            "labels": _labels(state),
            "names": _names(state),
            # Every action of this build, offered or not: an older setting names one too.
            "actions": {
                name: {
                    "title": action.title,
                    "app": masking_page.title_of(action.service),
                    "class": action.cls.value,
                    # Who confirms it is then said as "No one", not as the assistant.
                    "at_once": action.at_once,
                }
                for name, action in state.actions.items()
            },
            "state": journal_page.state(journal),
            "prune_held": journal_page.prune_held(state.health),
        }

    try:
        return JSONResponse(await anyio.to_thread.run_sync(read))
    except inst.InstanceError as error:
        return _instance_error(error)


async def _journal_verify(request: Request, state: WebState) -> Response:
    await _json_object(request, frozenset())

    def check() -> dict[str, Any]:
        return journal_page.run_check(_journal_of(state))

    try:
        return JSONResponse(await anyio.to_thread.run_sync(check))
    except inst.InstanceError as error:
        return _instance_error(error)


async def _journal_review(request: Request, state: WebState) -> Response:
    body = await _json_object(request, frozenset({"attempt"}))
    attempt = body["attempt"]
    if not isinstance(attempt, str) or len(attempt) > MAX_FILTER_LENGTH:
        raise _Refused(400, "attempt must be text")

    def review() -> None:
        journal_page.review(_journal_of(state), attempt)

    try:
        await anyio.to_thread.run_sync(review)
    except inst.InstanceError as error:
        return _instance_error(error)
    return JSONResponse({})


async def _journal_restored(request: Request, state: WebState) -> Response:
    body = await _json_object(request, frozenset({"revision"}))
    revision = _revision_of(body)

    def acknowledge() -> None:
        admin = state.db.admin()
        by = admin.username if admin else ""
        journal_page.acknowledge_restore(_journal_of(state), revision, by)

    try:
        await anyio.to_thread.run_sync(acknowledge)
    except inst.InstanceError as error:
        return _instance_error(error)
    _log.info("a restored backup was acknowledged in the interface")
    return JSONResponse({})


async def _journal_remove_old(request: Request, state: WebState) -> Response:
    await _json_object(request, frozenset())

    def remove() -> int:
        config = _workspace(state).config
        days = write_settings.resolve(config.writes).journal_retention_days
        return journal_page.remove_old(_journal_of(state), state.health, days)

    try:
        removed = await anyio.to_thread.run_sync(remove)
    except inst.InstanceError as error:
        return _instance_error(error)
    return JSONResponse({"removed": removed})


# --- Tools and Masking, one page (#461) ----------------------------------------------------------


async def _apps(request: Request, state: WebState) -> Response:
    try:
        ws = _workspace(state)
    except inst.InstanceError as error:
        body: dict[str, Any] = {
            "revision": None,
            "error": error.message,
            "apps": [],
            "shared": [],
            "problems": [],
        }
        found = _unknown_overrides(state)
        if found is not None:
            raw, names, _ = found
            body["unknown_overrides"] = names
            body["config_revision"] = inst.revision_of(raw)
        return JSONResponse(body)
    return JSONResponse(apps_page.apps_view(ws, state.kinds, _masking_kinds(state)))


async def _save_apps(request: Request, state: WebState) -> Response:
    """One save for the tool switches and the masking settings: both are checked, then one write
    puts both in ``config.yaml`` (and the log of masking changes with it), or neither is written.
    One answer says whether the saved file has applied, which is the same for both halves."""
    body = await _json_object(
        request, required=frozenset({"revision"}), optional=frozenset({"tools", "services"})
    )
    caps = _masking_kinds(state)
    try:
        ws = _workspace(state)
        _revision(body, ws)
        config, resolved = apps_page.plan_apps(ws, caps, body)
        if resolved is not None:
            raw = _write_masking(state, ws, caps, config, resolved)
        else:
            try:
                raw = inst.write_config(state.data_dir, config, ws.raw)
            except OSError as error:
                _log.error("the tool switches could not be written: %s", type(error).__name__)
                raise inst.InstanceError(
                    500,
                    f"the change could not be written: {type(error).__name__}; see MCParr's log",
                ) from None
        written = dataclasses.replace(ws, raw=raw, config=config)
    except inst.InstanceError as error:
        return _instance_error(error)
    return JSONResponse(apps_page.apps_view(written, state.kinds, caps))


# --- Lookup (#333, 4h) ---------------------------------------------------------------------------


async def _lookup_page(request: Request, state: WebState) -> Response:
    return JSONResponse(lookup_page.page_view(state.markers()))


async def _lookup(request: Request, state: WebState) -> Response:
    """What the markers in a question stand for. A POST, so that what a person pastes is in no
    URL and so in no access log; it changes nothing. No refusal below repeats the question."""
    body = await _json_object(request, required=frozenset({"text"}))
    text = lookup_page.check(body)
    if text is None:
        raise _Refused(400, f"text must be a string of at most {lookup_page.MAX_TEXT} characters")
    table = state.markers()
    if table is not None:
        if state.credentials is None:
            _log.error("the lookup page has no check against the credentials; it answers nothing")
            raise _Refused(503, "the lookup is unavailable; see MCParr's log")
        try:
            held = state.credentials()
        except Exception as error:  # noqa: BLE001 - nothing is shown that was not checked
            _log.error(
                "the lookup page could not read the held credentials: %s", type(error).__name__
            )
            raise _Refused(503, "the lookup is unavailable; see MCParr's log") from None
    else:
        held = ()
    return JSONResponse(lookup_page.lookup_view(text, table, held))


async def _home(request: Request, state: WebState) -> Response:
    try:
        ws = _workspace(state)
    except inst.InstanceError as error:
        return JSONResponse(
            {"error": error.message, "activity": home_page.activity_view(state.db, time.time())}
        )
    return JSONResponse(home_page.home_view(ws, state.db, _masking_kinds(state)))


async def _states(request: Request, state: WebState) -> Response:
    if state.states is None:
        raise _Refused(503, "the states are unavailable in this process")
    refresh = request.query_params.get("refresh") == "1"
    return JSONResponse(await state.states.read(refresh=refresh))


async def _kinds(request: Request, state: WebState) -> Response:
    return JSONResponse({"kinds": inst.kind_views(state.kinds), "name_rule": NAME_RULE})


async def _instances(request: Request, state: WebState) -> Response:
    try:
        ws = _workspace(state)
    except inst.InstanceError as error:
        return JSONResponse({"revision": None, "error": error.message, "instances": []})
    return JSONResponse(
        {
            "revision": ws.revision,
            "instances": [
                inst.instance_view(i, ws.credentials, state.db) for i in ws.config.instances
            ],
        }
    )


async def _save(request: Request, state: WebState, previous: str | None) -> Response:
    body = await _json_object(request, frozenset({"revision", "instance"}))
    try:
        ws = _workspace(state)
        _revision(body, ws)
        draft = inst.read_draft(ws, body["instance"], previous, saving=True)
        change = inst.plan_save(ws, draft, previous)
        inst.check_references(ws, change)
        # What the file holds now is recorded as the file's, then the save as this page's.
        _record_file_writes(state, ws)
        revision = _apply(state, ws, change)
    except inst.InstanceError as error:
        return _instance_error(error)
    assert change.instance is not None  # noqa: S101 - plan_save always returns the instance
    _log.info("instance %s saved", change.instance.name)
    # A stored value the save took away is said, by its part's label and never its value (#682).
    had = ws.credentials.stored.get(previous, {}) if previous is not None else {}
    for part in sorted(set(had) - set(change.stored)):
        _log.info(
            "instance %s: the save removed its stored %s", change.instance.name, part_label(part)
        )
    return JSONResponse(
        {
            "revision": revision,
            "instance": inst.instance_view(change.instance, change.credentials, state.db),
        },
        status_code=201 if previous is None else 200,
    )


async def _check_instance(request: Request, state: WebState) -> Response:
    """What a Save or a Test of this draft would refuse at its fields, with nothing written and
    nothing sent to an app (#619): the page asks it where it holds a value it cannot send."""
    body = await _json_object(request, frozenset({"instance", "saving"}), frozenset({"original"}))
    original, saving = body.get("original"), body["saving"]
    if original is not None and not isinstance(original, str):
        raise _Refused(400, "original must be an instance name")
    if not isinstance(saving, bool):
        raise _Refused(400, "saving must be true or false")
    try:
        inst.read_draft(_workspace(state), body["instance"], original, saving=saving)
    except inst.InstanceError as error:
        return _instance_error(error)
    return JSONResponse({})


async def _create_instance(request: Request, state: WebState) -> Response:
    return await _save(request, state, None)


async def _replace_instance(request: Request, state: WebState) -> Response:
    return await _save(request, state, request.path_params["name"])


async def _delete_instance(request: Request, state: WebState) -> Response:
    body = await _json_object(request, frozenset({"revision"}))
    name = request.path_params["name"]
    try:
        ws = _workspace(state)
        _revision(body, ws)
        change = inst.plan_delete(ws, name)
        _record_file_writes(state, ws)
        revision = _apply(state, ws, change)
    except inst.InstanceError as error:
        return _instance_error(error)
    _log.info("instance %s deleted", name)
    return JSONResponse({"revision": revision})


async def _confirm_instance(request: Request, state: WebState) -> Response:
    """Confirm the saved instance's address for its credentials: the one act that does it for an
    address changed by hand in ``config.yaml``. It names the revision the page showed, so it
    confirms that address and no other."""
    body = await _json_object(request, frozenset({"revision"}))
    name = request.path_params["name"]
    try:
        ws = _workspace(state)
        _revision(body, ws)
        instance, unbound = inst.plan_confirm(ws, name)
        # Read again just before the binding, as a Save does when it writes: an edit made since
        # the page loaded is not confirmed unseen.
        inst.ensure_unchanged(state.data_dir, ws.raw)
        try:
            _bind(state, unbound)
        except OSError as error:
            _log.error("the address could not be confirmed: %s", type(error).__name__)
            raise inst.InstanceError(
                500, f"the address could not be confirmed: {type(error).__name__}; see MCParr's log"
            ) from None
    except inst.InstanceError as error:
        return _instance_error(error)
    _log.info("the address of instance %s was confirmed for its credentials", name)
    return JSONResponse({"instance": inst.instance_view(instance, ws.credentials, state.db)})


async def _instance_choices(request: Request, state: WebState) -> Response:
    """The names an option of a saved instance can be chosen from, read from the app now (#503).
    Where they cannot be read the answer says why and holds no names: the page then lets them be
    typed. Counted with the Tests, since it sends a request to the app."""
    name = request.path_params["name"]
    option = request.path_params["option"]
    try:
        ws = _workspace(state)
    except inst.InstanceError as error:
        return _instance_error(error)
    instance = next((i for i in ws.config.instances if i.name == name), None)
    kind = state.kinds.get(instance.kind) if instance is not None else None
    if instance is None or kind is None or option not in kind.choices:
        return _error(404, "not found")
    if state.choices is None:
        return JSONResponse({"names": None, "reason": reasons.INTERNAL, "error": "not available"})
    _take_test_slot(request, state)
    try:
        context = state.choices(kind.choices[option].tool)
        found = await inst.read_choices(context, kind, name, option)
    except (ToolError, ServiceError) as error:
        _log.info("the names for %s of instance %s could not be read: %s", option, name, error)
        return JSONResponse(
            {
                "names": None,
                "reason": reasons.of(error),
                "error": without_held(mask_for_log(str(error))),
            }
        )
    finally:
        state.test_slots.release()
    items = media_containers.grouped(found)
    return JSONResponse({"names": [str(i["name"]) for i in items], "items": items})


async def _check_log(request: Request, state: WebState) -> Response:
    """Count what MCParr would hide in the recent log of one container of a Docker instance (#480).
    The answer is integers and one flag: no line, value, container name or address, and the
    application log gets one line without the container. Only the interface reaches it: no tool
    does (R7). It sends the two requests ``docker_logs`` may, to the saved, confirmed address, and
    takes a Test slot, so it cannot be used to hammer an app."""
    body = await _json_object(request, frozenset({"container"}))
    container = body["container"]
    if not isinstance(container, str) or not 0 < len(container) <= 128:
        raise _Refused(400, "container must be a container's name")
    name = request.path_params["name"]
    try:
        ws = _workspace(state)
    except inst.InstanceError as error:
        return _instance_error(error)
    instance = next((i for i in ws.config.instances if i.name == name), None)
    if instance is None or instance.kind != "docker":
        return _error(404, "not found")
    if state.log_check is None:
        return JSONResponse({"error": "not available", "reason": reasons.INTERNAL}, status_code=503)
    _take_test_slot(request, state)
    try:
        found = await state.log_check(name, container)
    except TimeoutError:
        _log.info("a log check on instance %s timed out", name)
        return JSONResponse(
            {"error": "Docker did not answer in time", "reason": reasons.TIMED_OUT},
            status_code=504,
        )
    except NotFound:
        return JSONResponse(
            {"error": "Docker has no container of that name", "reason": reasons.NOT_FOUND},
            status_code=404,
        )
    except BadArguments as error:
        return JSONResponse({"error": str(error), "reason": reasons.BAD_ARGUMENTS}, status_code=400)
    except (ToolError, ServiceError) as error:
        _log.info("a log check on instance %s failed: %s", name, type(error).__name__)
        return JSONResponse(
            {"error": without_held(mask_for_log(str(error))), "reason": reasons.of(error)},
            status_code=502,
        )
    finally:
        state.test_slots.release()
    _log.info("a log check ran on instance %s", name)
    return JSONResponse(
        {
            "lines_read": found.lines_read,
            "lines_asked": found.lines_asked,
            "lines_checked": found.lines_checked,
            "lines_available": found.lines_available,
            "stopped": found.stopped,
            "tracker_links": found.counts.tracker_links,
            "links_with_login": found.counts.links_with_login,
            "emails": found.counts.emails,
            "addresses": found.counts.addresses,
            "other_values": found.counts.other_values,
            "already_hidden": found.already_hidden,
        }
    )


async def _test_instance(request: Request, state: WebState) -> Response:
    body = await _json_object(
        request, frozenset({"instance"}), frozenset({"original", "retry_login"})
    )
    original = body.get("original")
    if original is not None and not isinstance(original, str):
        raise _Refused(400, "original must be an instance name")
    retry_login = body.get("retry_login", False)
    if not isinstance(retry_login, bool):
        raise _Refused(400, "retry_login must be true or false")
    try:
        ws = _workspace(state)
        plan = inst.plan_test(ws, inst.read_draft(ws, body["instance"], original), original)
        # A retry sends a credential the app refused once already, so it is its own request, and
        # a Test without it never sends one (R1, #46). The mark is taken here: this retry may
        # claim no rejection, or other retry's claim, made after it.
        retry_mark = state.db.login_rejection_mark() if retry_login else None
        values = inst.test_values(ws, plan)
    except inst.InstanceError as error:
        return _instance_error(error)
    # No await from here to take(), so Tests sent in parallel are counted one by one.
    _take_test_slot(request, state)
    try:
        # The values sent are held, saved or not, for the Test's own log lines (#134) and after
        # it, for what an app that logged one hands back later (#281).
        state.hold_tested(plan.instance.name, values.values())
        with holding_also(values.values()):
            result = await inst.run_test(
                plan,
                values,
                state.transport,
                ws.db,
                ws.credentials,
                state.login_locks,
                retry_login=retry_mark,
            )
            # What the app answered is hidden of the values held now, as of the Test's own: a
            # session id the app gave in this very answer is held from the moment it is kept.
            result = dataclasses.replace(
                result,
                version=None if result.version is None else without_held(result.version),
                detail=None if result.detail is None else without_held(result.detail),
            )
            # The same short reason the interface shows (a status or a cause), never a URL or
            # credential.
            # The word Activity records for the same failures (mcparr.reasons), then the page's.
            why = f" [{result.reason}]" if result.reason else ""
            reason = f" ({mask_for_log(result.detail)})" if result.detail else ""
            # Debug where the "can't be reached" line of this very failure says it all (#688).
            # That line is one a minute, so a Test whose own was only counted keeps this one.
            _log.log(
                logging.DEBUG if result.logged_down else logging.INFO,
                "instance %s tested: %s%s%s",
                plan.instance.name,
                result.state,
                why,
                reason,
            )
    finally:
        state.test_slots.release()
    return JSONResponse(
        {
            "state": result.state,
            "version": result.version,
            "detail": result.detail,
            "reason": result.reason,
            "login_withheld": inst.login_withheld(ws, plan, values),
        }
    )


def build_api(state: WebState, static_dir: Path = STATIC_DIR) -> ASGIApp:
    """The interface's ASGI app: the API, then the built interface's files. The caller sets
    ``root_path`` to the URL base."""

    known: set[str] = set()

    def route(path: str, handler: Handler, methods: list[str], *, login: bool = True) -> Route:
        known.add(f"{API_PREFIX}{path}")
        saves = any(
            method not in ("GET", "HEAD") and (method, path) not in NOT_SAVES for method in methods
        )
        return Route(
            f"{API_PREFIX}{path}", _route(state, handler, login=login, saves=saves), methods=methods
        )

    async def api_fallback(request: Request) -> Response:
        # A known path reached with another method lands here too.
        if get_route_path(request.scope) in known:
            return _error(405, "method not allowed")
        return _error(404, "not found")

    app = Starlette(
        routes=[
            route("/setup", _setup_state, ["GET"], login=False),
            route("/setup", _setup, ["POST"], login=False),
            route("/login", _login, ["POST"], login=False),
            route("/logout", _logout, ["POST"]),
            route("/session", _session, ["GET"], login=False),
            route("/system/status", _status, ["GET"]),
            route("/system/logs", _logs, ["GET"]),
            route("/activity", _activity, ["GET"]),
            route("/apps", _apps, ["GET"]),
            route("/apps", _save_apps, ["PUT"]),
            route("/tools", _tools, ["GET"]),
            route("/tools", _save_tools, ["PUT"]),
            route("/tools/drop-unknown", _drop_unknown_overrides, ["POST"]),
            route("/settings/general", _general, ["GET"]),
            route("/settings/general", _save_general, ["PUT"]),
            route("/settings/general/check", _check_general, ["POST"]),
            route("/settings/tokens", _tokens, ["GET"]),
            route("/settings/tokens", _make_token, ["POST"]),
            route("/settings/tokens/{name}", _rename_token, ["PUT"]),
            route("/settings/tokens/{name}", _revoke_token, ["DELETE"]),
            route("/settings/tokens/{name}/tier", _set_tier, ["PUT"]),
            route("/settings/writes", _writes, ["GET"]),
            route("/settings/writes", _save_writes, ["PUT"]),
            route("/journal", _journal, ["GET"]),
            route("/journal/verify", _journal_verify, ["POST"]),
            route("/journal/review", _journal_review, ["POST"]),
            route("/journal/restored", _journal_restored, ["POST"]),
            route("/journal/remove-old", _journal_remove_old, ["POST"]),
            route("/settings/login", _change_login, ["PUT"]),
            route("/settings/logging", _logging, ["GET"]),
            route("/settings/logging", _save_logging, ["PUT"]),
            route("/settings/logging/test", _test_logging, ["POST"]),
            route("/settings/masking", _masking, ["GET"]),
            route("/settings/masking", _save_masking, ["PUT"]),
            route("/settings/masking/changes", _masking_changes, ["GET"]),
            route("/lookup", _lookup_page, ["GET"]),
            route("/lookup", _lookup, ["POST"]),
            route("/kinds", _kinds, ["GET"]),
            route("/states", _states, ["GET"]),
            route("/home", _home, ["GET"]),
            route("/instances", _instances, ["GET"]),
            route("/instances", _create_instance, ["POST"]),
            route("/instances/test", _test_instance, ["POST"]),
            route("/instances/check", _check_instance, ["POST"]),
            route("/instances/{name}", _replace_instance, ["PUT"]),
            route("/instances/{name}/confirm", _confirm_instance, ["POST"]),
            route("/instances/{name}/choices/{option}", _instance_choices, ["GET"]),
            route("/instances/{name}/log-check", _check_log, ["POST"]),
            route("/instances/{name}", _delete_instance, ["DELETE"]),
            Route(HEALTH_PATH, HealthCheck(state.db).answer, methods=["GET"]),
            Route(f"{API_PREFIX}/{{rest:path}}", api_fallback, methods=_ALL_METHODS),
            Route(API_PREFIX, api_fallback, methods=_ALL_METHODS),
            (
                Mount("/", StaticFiles(directory=static_dir, html=True))
                if (static_dir / "index.html").is_file()
                else Route("/{rest:path}", _not_built, methods=["GET", "HEAD"])
            ),
        ],
        exception_handlers={404: _not_found, 405: _method_not_allowed, Exception: _server_error},
    )
    return _with_headers(app)


async def _method_not_allowed(request: Request, error: Exception) -> Response:
    return _error(405, "method not allowed")


def _with_headers(app: ASGIApp) -> ASGIApp:
    async def wrapped(scope: Scope, receive: Receive, send: Send) -> None:
        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers: list[Any] = list(message.get("headers", []))
                present = {name.lower() for name, _ in headers}
                headers.extend(h for h in SECURITY_HEADERS if h[0] not in present)
                if b"cache-control" not in present:
                    headers.append((b"cache-control", b"no-store"))
                message = {**message, "headers": headers}
            await send(message)

        await app(scope, receive, send_with_headers)

    return wrapped

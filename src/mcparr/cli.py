"""The ``mcparr`` command.

- ``mcparr``: the server process. It serves the HTTP port (section 8): the web interface's API,
  behind a login, and MCP at ``/mcp`` when the HTTP transport is switched on, behind a bearer
  token; both behind the Host and Origin allowlists. While no administrator exists, each start
  writes a new one-time setup token to ``setup-token`` in the data directory. It prunes the
  shared database by the retention settings, and is the only process that exports logs to the
  configured syslog destinations.
- ``mcparr --stdio``: serve MCP over standard input and output, for a local client that starts
  MCParr itself. Its log goes to standard error and the shared database, never to standard output.
- ``mcparr check``: validate the configuration, the credential file and every reference, as startup
  does, and exit 0 if they load.
- ``mcparr token``: create a new bearer token for the HTTP transport. It is printed once and kept
  only as a hash; a running server picks it up at its next reload.
- ``mcparr admin create [--username NAME]``: create the web interface's administrator. The
  password is prompted for, twice, and never taken as an argument.
- ``mcparr journal verify``: walk the journal of changes and compare its head file, naming the
  first bad row. It changes and creates nothing.
- ``mcparr config strip-writes``: remove the ``writes`` section from ``config.yaml``, which an
  earlier release refuses to start with, keeping a copy of the file.

The data directory is ``--data-dir``, else ``$MCPARR_DATA_DIR``, else ``mcparr`` in the user's
config directory. It is created with mode ``0700`` if missing.
"""

from __future__ import annotations

import argparse
import dataclasses
import functools
import getpass
import ipaddress
import logging
import math
import os
import socket
import sqlite3
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Final

import anyio
import uvicorn
from mcp.server.stdio import stdio_server

from mcparr import __version__
from mcparr.applog import configure_logging, mask_early_records, set_level
from mcparr.config import CONFIG_FILE, Bind, Config, ConfigError
from mcparr.credentials import (
    CredentialError,
    prune_retired,
)
from mcparr.db import Database, DatabaseError
from mcparr.health import Health, Severity
from mcparr.http import HttpApp
from mcparr.kinds import KINDS, ServiceKind
from mcparr.logexport.exporter import Exporter
from mcparr.masking_audit import MaskingLog, strictest
from mcparr.masking_policy import capabilities
from mcparr.reload import (
    HEALTH_KEY,
    Audit,
    Fingerprint,
    Reloader,
    fingerprint,
    tell_in_time,
)
from mcparr.runtime import (
    Runtime,
    is_new_data_dir,
    load_runtime,
    watch_candidates,
)
from mcparr.safety.redact import HeldSecrets, hold_for_process
from mcparr.service import McpService, build_action_registry, build_registry
from mcparr.stdio_drain import serve_until_answered
from mcparr.stop import (
    ANSWERS_SECONDS,
    GRACE_SECONDS,
    Server,
    StopGuard,
    watch_uvicorn,
)
from mcparr.token_cli import ACTIONS as TOKEN_ACTIONS
from mcparr.token_cli import run as token_run
from mcparr.token_watch import REPAIR_HINT, TokenWatch
from mcparr.tokens import EXPIRES_HELP, TOKENS_FILE, WARN_SECONDS, TokenError, load_tokens
from mcparr.tools.stack import StackSources, check_install
from mcparr.web import auth
from mcparr.web.api import WebState, build_api
from mcparr.web.states import StateBoard
from mcparr.web.writes import running_state
from mcparr.writes import journal as changes_journal
from mcparr.writes.changes import ChangeLog
from mcparr.writes.journal import Journal, Refused
from mcparr.writes.strip import StripError, strip_writes

ENV_DATA_DIR: Final = "MCPARR_DATA_DIR"
HTTP_HEALTH_KEY: Final = "http:token"
HTTP_EXPIRING_KEY: Final = "http:token-expiring"
HTTP_EXPIRED_KEY: Final = "http:token-expired"
HTTP_FILES_KEY: Final = "http:token-files"
HTTP_TIER_KEY: Final = "http:token-tier"
TOKEN_HEALTH_SECONDS: Final = 600.0
WARN_DAYS: Final = WARN_SECONDS // 86_400
ADMIN_HEALTH_KEY: Final = "admin"
PRUNE_INTERVAL_SECONDS: Final = 3600.0
INSTALL_CHECK_SECONDS: Final = 600.0
# How often a change of settings that could not be recorded is tried again.
CHANGE_RETRY_SECONDS: Final = 10.0
# How often the journal is asked whether it takes changes, while something is switched on.
JOURNAL_LOOK_SECONDS: Final = 5.0
# How often the server looks whether the main switch's time limit has run out.
LIMIT_LOOK_SECONDS: Final = 1.0
# After the first look at the journal, one more once a change cut off by the last stop is old
# enough to be ended; then hourly.
JOURNAL_SECOND_LOOK_SECONDS: Final = changes_journal.RECOVER_AFTER_SECONDS + 5.0
ADMIN_POLL_SECONDS: Final = 5.0
EXIT_FAILED: Final = 1
DATABASE_FILE: Final = "mcparr.db"
EXIT_CONFIG: Final = 2

_log = logging.getLogger("mcparr.cli")


def default_data_dir(env: Mapping[str, str]) -> Path:
    if env.get(ENV_DATA_DIR):
        return Path(env[ENV_DATA_DIR])
    base = Path(env["XDG_CONFIG_HOME"]) if env.get("XDG_CONFIG_HOME") else Path.home() / ".config"
    return base / "mcparr"


def unreachable_warning(runtime: Runtime) -> str | None:
    """The warning for a server bound to every IPv4 or every IPv6 address that still answers only
    ``localhost``."""
    bind = ipaddress.ip_address(runtime.bind.value)
    if bind.is_unspecified and runtime.allowed_hosts.source == "default":
        return (
            f"bound to every IPv{bind.version} address, but the Host allowlist holds only "
            "localhost: set "
            "server.allowed_hosts or MCPARR_ALLOWED_HOSTS to reach MCParr by another name"
        )
    return None


class ListenError(Exception):
    """The server's port could not be opened (in use, say): one line for the operator (#12)."""


def _escaped(character: str) -> str:
    """A character as a Python escape: ``\\x0a``, or ``\\u202e`` above 0xff, so it reads as one."""
    code = ord(character)
    if code <= 0xFF:
        return f"\\x{code:02x}"
    return f"\\u{code:04x}" if code <= 0xFFFF else f"\\U{code:08x}"


def listen(bind: str, port: int) -> socket.socket:
    """A socket bound to the server's address and port, opened before uvicorn starts so a port in
    use is one line and exit code 2, not uvicorn's exit inside a task group (#12)."""
    ipv6 = ipaddress.ip_address(bind).version == 6
    family = socket.AF_INET6 if ipv6 else socket.AF_INET
    sock: socket.socket | None = None
    try:
        # Resolved as asyncio resolved it, so an IPv6 scope (2001:db8::1%eth0) keeps its interface:
        # a plain (address, port) pair would bind scope 0.
        flags = socket.AI_NUMERICHOST | socket.AI_PASSIVE
        address = socket.getaddrinfo(bind, port, family, socket.SOCK_STREAM, 0, flags)[0][4]
        sock = socket.socket(family, socket.SOCK_STREAM)
        # As asyncio set them when uvicorn bound the port itself: address reuse on POSIX, so a
        # quick restart can take the port back, and an IPv6 address (``::`` too) IPv6 only.
        if os.name == "posix":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if ipv6:
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        sock.bind(address)
        # Listening at once, so a second start cannot bind the same port too (address reuse lets
        # it until one listens) and fail later inside uvicorn; uvicorn listens again, harmlessly.
        sock.listen()
    except (OSError, ValueError) as error:
        # A gaierror is an OSError; a ValueError (a UnicodeError, whose class differs between
        # Python versions) is a scope the IDNA codec refuses, too long or a lone surrogate.
        if sock is not None:
            sock.close()
        if isinstance(error, OSError):
            reason = error.strerror or type(error).__name__
        else:
            reason = "the scope is not a usable interface name"
        # The address is the operator's own, but an IPv6 scope can hold any character.
        shown = "".join(c if c.isprintable() else _escaped(c) for c in bind)
        raise ListenError(f"cannot listen on {shown} port {port}: {reason}") from None
    return sock


_BIND_SOURCES: Final = {
    "environment": "MCPARR_BIND",
    "config": "server.bind",
    "default": "the default",
}


def bind_described(bind: Bind) -> str:
    """Which addresses the server listens on, in words: the log removes IP addresses, so the
    address itself would read as ``[REDACTED-IP]`` (#12)."""
    address = ipaddress.ip_address(bind.value)
    family = f"IPv{address.version}"
    # An IPv6 socket is IPv6 only (listen), so :: is every IPv6 address, not every address.
    where = (
        f"every {family} address"
        if address.is_unspecified
        else f"{family} loopback only"
        if address.is_loopback
        else f"one {family} address"
    )
    return f"{where}, from {_BIND_SOURCES[bind.source]}"


def tool_names(kinds: Mapping[str, ServiceKind]) -> frozenset[str]:
    """Every tool name, for validating the allowlist (R6). Sources are unused when only naming."""
    sources = StackSources(instances=tuple, kinds=kinds, messages=list)
    return build_registry(kinds, sources).names


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mcparr",
        description="An MCP server for a self-hosted media stack. Changes are off by default.",
    )
    parser.add_argument("--version", action="version", version=f"mcparr {__version__}")
    parser.add_argument("--data-dir", type=Path, help=f"data directory (default: ${ENV_DATA_DIR})")
    parser.add_argument("--stdio", action="store_true", help="serve MCP over stdin and stdout")
    parser.add_argument(
        "command",
        nargs="?",
        choices=["check", "token", "admin", "journal", "config"],
        help="check: validate and exit; token: make a new bearer token for the HTTP transport "
        "named default (token make NAME, token list, token revoke NAME and token rename OLD NEW "
        "work on the named ones); admin create: create the web interface's administrator; "
        "journal verify: check the journal of changes; config strip-writes: remove the writes "
        "section before going back to an earlier release",
    )
    parser.add_argument("action", nargs="?", help=argparse.SUPPRESS)
    parser.add_argument("names", nargs="*", help=argparse.SUPPRESS)
    parser.add_argument(
        "--expires", default="never", help=f"a token's expiry (token make): {EXPIRES_HELP}"
    )
    parser.add_argument(
        "--username", default="admin", help="the administrator's name (admin create)"
    )
    return parser


def _prepare(data_dir: Path) -> None:
    data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)


def _load(
    data_dir: Path,
    kinds: Mapping[str, ServiceKind],
    env: Mapping[str, str],
    *,
    first_start: bool = False,
) -> Runtime:
    """Load the runtime. Only a process's first load may create the credential file, and only in a
    new data directory; every reload passes ``first_start=False``. The bearer tokens are not part
    of it: a fault in ``config.yaml`` must not keep a revoked token alive
    (:mod:`mcparr.token_watch`)."""
    schemas = {name: kind.schema for name, kind in kinds.items()}
    names = tool_names(kinds)
    actions = build_action_registry(kinds, names, writes_enabled=True).actions
    create = first_start and is_new_data_dir(data_dir)
    return load_runtime(
        data_dir,
        kinds=schemas,
        tools=names,
        env=env,
        create_credentials=create,
        masking=capabilities(kinds),
        actions=actions,
    )


MASKING_START_READS: Final = 3


def masking_log(db: Database, kinds: Mapping[str, ServiceKind]) -> MaskingLog:
    """The log of changes to the masking policy: a service with no entry is taken to have shown
    its defaults before it was first logged."""
    return MaskingLog(db, capabilities(kinds))


def logged_reload(log: MaskingLog, changes: ChangeLog | None = None) -> Audit:
    """What the reloader runs before it serves a reloaded runtime: log its masking policy and,
    in the server, record its settings of changes."""

    def audit(runtime: Runtime, current: Callable[[], bool]) -> bool:
        if not log.record(runtime.policy, reports=runtime.masking_reports, current=current):
            return False
        # A record that fails does not hold the reload back: no action is offered until it is
        # made, and a change that switches something off counts at once.
        if changes is not None:
            changes.record(runtime.writes, current=current)
        return True

    return audit


def record_start(
    log: MaskingLog,
    runtime: Runtime,
    before: Fingerprint,
    reload: Callable[[], Runtime],
    config: Path,
    health: Health,
) -> tuple[Runtime, bool]:
    """Log the masking policy a process starts with, which can differ from the one last logged:
    the file was edited while MCParr was off, or this is the first start after an upgrade.
    ``before`` is ``config``'s fingerprint from before ``runtime`` was read. If the file changes
    again while it is being logged, it is read again, up to :data:`MASKING_START_READS` times.

    Returns the runtime to serve and whether its policy is logged. If it could not be (the file
    kept changing, or the database is locked, read-only or full), the runtime serves the strictest
    policy, a health message says so, and the caller makes the reloader try again at its next
    poll, as :meth:`Reloader._log_masking` does for a reload."""
    reason = "config.yaml kept changing"
    try:
        for _ in range(MASKING_START_READS):
            unchanged = (lambda seen: lambda: fingerprint(config) == seen)(before)
            if log.record(
                runtime.policy, reports=runtime.masking_reports, startup=True, current=unchanged
            ):
                return runtime, True
            before = fingerprint(config)
            runtime = reload()
    except (DatabaseError, sqlite3.Error) as error:
        reason = f"the database could not be written ({type(error).__name__})"
    _log.warning("masking policy not logged at start, so every service shows nothing: %s", reason)
    health.set(
        HEALTH_KEY,
        Severity.ERROR,
        f"the masking settings could not be logged ({reason}): every service shows nothing "
        "until they can be",
    )
    return dataclasses.replace(runtime, policy=strictest(runtime.policy)), False


def process_reloader(
    service: McpService,
    data_dir: Path,
    kinds: Mapping[str, ServiceKind],
    env: Mapping[str, str],
    health: Health,
    *,
    also: Callable[[Runtime], None] | None = None,
    audit: Audit | None = None,
) -> Reloader:
    """The reloader of an MCParr process (the server or a stdio one): on a change it serves the
    new runtime, applies its log level, then runs ``also``."""

    def use(new: Runtime) -> None:
        service.use(new)
        set_level(new.config.server.log_level)
        if also is not None:
            also(new)

    return Reloader(
        service.runtime,
        lambda: _load(data_dir, kinds, env),
        use,
        health,
        watch=lambda: watch_candidates(data_dir),
        notify=service.notify_tools_changed,
        audit=audit,
    )


def drop_unconfigured_memory(db: Database, config: Config) -> None:
    """Drop what tools keep of an instance that was removed or renamed (#118): only the memory of
    a configured kind and name is kept."""
    db.keep_memory({(i.kind, i.name) for i in config.instances})
    # The looks at the apps go the same way, and all of them when the setting is off (#537).
    db.snapshot_keep(
        {(i.kind, i.name) for i in config.instances},
        now=time.time(),
        enabled=config.server.keep_snapshots,
    )


async def serve_stdio(
    data_dir: Path,
    *,
    kinds: Mapping[str, ServiceKind],
    env: Mapping[str, str],
) -> None:
    before = fingerprint(data_dir / CONFIG_FILE)
    mask_early_records()
    runtime = _load(data_dir, kinds, env, first_start=True)
    # Its log removes held values from its first line (#134); the service keeps them current.
    hold_for_process(HeldSecrets(runtime.held_values()))
    db = Database(data_dir / DATABASE_FILE)
    log = configure_logging(
        db, process=f"stdio-{os.getpid()}", level=runtime.config.server.log_level, stdio=True
    )
    changes = masking_log(db, kinds)
    health = Health()
    runtime, logged = record_start(
        changes,
        runtime,
        before,
        lambda: _load(data_dir, kinds, env),
        data_dir / CONFIG_FILE,
        health,
    )
    # A process that only serves stdio has no hourly prune: it drops at its start what tools kept
    # of instances that are no longer configured.
    try:
        drop_unconfigured_memory(db, runtime.config)
    except (DatabaseError, sqlite3.Error):
        log.exception("tool memory not pruned")
    service = McpService(
        runtime=runtime,
        kinds=kinds,
        db=db,
        health=health,
        keep_numbers=False,
        writes_enabled=False,  # a stdio process has no action
    )
    reloader = process_reloader(service, data_dir, kinds, env, health, audit=logged_reload(changes))
    if not logged or reloader.missed(before):
        reloader.retry()
    log.info("mcparr %s serving MCP over stdio", __version__)
    async with anyio.create_task_group() as group:
        group.start_soon(reloader.run)
        async with stdio_server() as (read_stream, write_stream):
            # Requests read before the end of input are answered first (#493).
            await serve_until_answered(
                read_stream,
                write_stream,
                lambda read, write: service.server.run(
                    read, write, service.initialization_options()
                ),
            )
        group.cancel_scope.cancel()


def transport_health(
    runtime: Runtime, health: Health, watch: TokenWatch, now: float | None = None
) -> None:
    """Raise health messages about the HTTP transport's bearer tokens when it is on: that none can
    be used, that the token file cannot be used, and how many expire soon or have expired.
    ``stack_health`` hands these to the assistant, so they carry counts only, never a name (R7)."""
    server = runtime.config.server
    when = time.time() if now is None else now
    tokens, problem = watch.snapshot()
    if not server.http_transport.enabled:
        for key in (
            HTTP_HEALTH_KEY,
            HTTP_EXPIRING_KEY,
            HTTP_EXPIRED_KEY,
            HTTP_FILES_KEY,
            HTTP_TIER_KEY,
        ):
            health.clear(key)
        return
    if problem is not None:
        # The text names a file and the way out, never a value or a name of a token (R7).
        health.set(HTTP_FILES_KEY, Severity.ERROR, problem)
    else:
        health.clear(HTTP_FILES_KEY)
    faults = tokens.tier_faults()
    if faults:
        word = "bearer token has" if faults == 1 else "bearer tokens have"
        them = "it is" if faults == 1 else "they are"
        health.set(
            HTTP_TIER_KEY,
            Severity.ERROR,
            f"{faults} {word} a tier in {TOKENS_FILE} that is not taken, so {them} read-only: "
            "remove the tier or correct it in that file. The Access page and `mcparr token list` "
            "show which",
        )
    else:
        health.clear(HTTP_TIER_KEY)
    if tokens.usable(when) == 0:
        reason = (
            "has no bearer token"
            if not tokens.tokens
            else "has no bearer token that has not expired"
        )
        health.set(
            HTTP_HEALTH_KEY,
            Severity.ERROR,
            f"the HTTP transport is on but {reason}, so it refuses every client: "
            "run `mcparr token`",
        )
    else:
        health.clear(HTTP_HEALTH_KEY)
    expiring, expired = tokens.expiring(when), tokens.expired_count(when)
    if expiring:
        word = "bearer token expires" if expiring == 1 else "bearer tokens expire"
        health.set(
            HTTP_EXPIRING_KEY, Severity.WARNING, f"{expiring} {word} within {WARN_DAYS} days"
        )
    else:
        health.clear(HTTP_EXPIRING_KEY)
    if expired and tokens.usable(when) > 0:
        word = "bearer token has" if expired == 1 else "bearer tokens have"
        health.set(HTTP_EXPIRED_KEY, Severity.WARNING, f"{expired} {word} expired")
    else:
        health.clear(HTTP_EXPIRED_KEY)


def keep_token_health_true(
    watch: TokenWatch, runtime: Callable[[], Runtime], health: Health
) -> None:
    """Say the token messages again whenever the tokens or the fault in their files change, at
    once and not at the next hourly pass: a revoke that leaves no usable token is told as it
    happens."""
    watch.on_change = lambda: transport_health(runtime(), health, watch)


async def _token_health_forever(
    health: Health, runtime: Callable[[], Runtime], watch: TokenWatch
) -> None:
    """Keep the token messages true as time passes: an expiry comes with no change of any file."""
    while True:
        await anyio.sleep(TOKEN_HEALTH_SECONDS)
        transport_health(runtime(), health, watch)


def prune_old_credentials(data_dir: Path, days: int) -> None:
    """Drop old credential values past their time from the credential file (#148). It runs on the
    event loop, as the interface's writes to that file do, so neither loses the other's."""
    try:
        prune_retired(data_dir, now=time.time(), days=days)
    except CredentialError:
        _log.exception("old credential values not pruned")


def prune_token_use(db: Database, watch: TokenWatch) -> int:
    """Forget the last use of tokens no longer on the list. Not while the token file cannot be
    used: the list is then ``default`` alone, and the last use of every named token would go."""

    def listed() -> list[str] | None:
        tokens, problem = watch.snapshot()
        return None if problem is not None else [t.id for t in tokens.tokens]

    return db.prune_token_use(listed)


async def _prune_forever(
    db: Database,
    data_dir: Path,
    runtime: Callable[[], Runtime],
    watch: TokenWatch | None = None,
) -> None:
    watch = watch if watch is not None else TokenWatch(data_dir)
    while True:
        server = runtime().config.server
        try:
            await anyio.to_thread.run_sync(
                functools.partial(
                    db.prune,
                    activity_days=server.activity_retention_days,
                    log_days=server.log_retention_days,
                )
            )
            await anyio.to_thread.run_sync(auth.prune_sessions, db)
            await anyio.to_thread.run_sync(drop_unconfigured_memory, db, runtime().config)
            await anyio.to_thread.run_sync(prune_token_use, db, watch)
        except (DatabaseError, sqlite3.Error):
            _log.exception("database not pruned")
        prune_old_credentials(data_dir, server.changed_credentials_held_days)
        await anyio.sleep(PRUNE_INTERVAL_SECONDS)


def tend_journal(
    journal: Journal, days: int = changes_journal.RETENTION_DAYS, *, changes_on: bool = False
) -> None:
    """Check the journal and its head file, end as unknown the changes a stopped server left
    open, and remove the old rows. A data directory with no journal is left alone, unless changes
    are switched on or a message about them shows: the look then sees a disk that is low on
    space, and takes down a message that is over. It makes no journal."""
    try:
        told = any(m.key.startswith("writes:") for m in journal.health.messages())
        if not (changes_on or told or journal.exists()):
            return
        journal.check()
        journal.recover()
        journal.prune(days=days)
    except (Refused, DatabaseError, sqlite3.Error, OSError) as error:
        # The journal has told the owner; the next look tries again.
        _log.warning("the journal of changes was not tended: %s", error)
    except Exception:  # noqa: BLE001 - an edited database must not stop the server
        _log.exception("the journal of changes was not tended")


async def _retry_changes_forever(service: McpService) -> None:
    """Record a change of settings that could not be recorded, and then tell the clients."""
    changes = service.change_log
    assert changes is not None  # noqa: S101 - only the server, which records, runs this
    said = -math.inf
    while True:
        await anyio.sleep(CHANGE_RETRY_SECONDS)
        try:
            if changes.pending and await anyio.to_thread.run_sync(changes.retry):
                await tell_in_time(service.notify_tools_changed)
        except Exception:  # noqa: BLE001 - the server goes on, and tries again
            if anyio.current_time() - said >= PRUNE_INTERVAL_SECONDS:
                _log.exception("the change settings were not tried again")
                said = anyio.current_time()


async def _watch_journal_forever(service: McpService) -> None:
    """While something is switched on, ask whether the journal takes changes, and tell the
    clients when the answer changes: the tool list follows it."""
    changes = service.change_log
    assert changes is not None  # noqa: S101 - only the server, which records, runs this
    told, said = changes.open, -math.inf
    while True:
        try:
            if service.runtime.writes.wants_changes:
                await changes.look()
            else:
                changes.unwatched()
            if service.harness is not None:
                service.harness.tell_journal(changes.shut_for())
            if changes.open != told:
                told = changes.open
                await tell_in_time(service.notify_tools_changed)
        except Exception:  # noqa: BLE001 - the server goes on, and looks again
            if anyio.current_time() - said >= PRUNE_INTERVAL_SECONDS:
                _log.exception("the journal of changes was not watched")
                said = anyio.current_time()
        await anyio.sleep(JOURNAL_LOOK_SECONDS)


async def _watch_limit_forever(service: McpService, data_dir: Path) -> None:
    """When the main switch's time limit runs out, record it and tell the clients, whose list of
    tools it changes. Nothing rests on this for what is sent: the clock is asked where that is
    decided."""
    changes = service.change_log
    assert changes is not None  # noqa: S101 - only the server, which records, runs this
    told: float | None = None
    said = -math.inf
    while True:
        await anyio.sleep(LIMIT_LOOK_SECONDS)
        try:
            writes = service.runtime.writes
            if not writes.ended:
                continue
            config = data_dir / CONFIG_FILE
            seen = fingerprint(config)
            current = functools.partial(_still_as, config, seen)
            await anyio.to_thread.run_sync(changes.record_end, writes, current)
            if writes.until != told:
                told = writes.until
                await tell_in_time(service.notify_tools_changed)
        except Exception:  # noqa: BLE001 - the server goes on, and looks again
            if anyio.current_time() - said >= PRUNE_INTERVAL_SECONDS:
                _log.exception("the time limit of changes was not looked at")
                said = anyio.current_time()


def _still_as(path: Path, seen: Fingerprint) -> bool:
    return fingerprint(path) == seen


async def _tend_journal_forever(
    journal: Journal, runtime: Callable[[], Runtime] | None = None
) -> None:
    pause = JOURNAL_SECOND_LOOK_SECONDS
    while True:
        look = functools.partial(tend_journal, journal)
        if runtime is not None:
            writes = runtime().writes
            look = functools.partial(
                tend_journal,
                journal,
                writes.journal_retention_days,
                changes_on=writes.enabled,
            )
        await anyio.to_thread.run_sync(look)
        await anyio.sleep(pause)
        pause = PRUNE_INTERVAL_SECONDS


async def _check_install_forever(health: Health) -> None:
    """Keep the health message that says the MCParr installed on disk is not the one running, as
    after an upgrade in place, current (#319)."""
    while True:
        try:
            await check_install(health)
        except Exception:  # noqa: BLE001 - a failed check must not stop the server
            _log.exception("the installed MCParr version was not checked")
        await anyio.sleep(INSTALL_CHECK_SECONDS)


def admin_setup(db: Database, data_dir: Path, health: Health) -> bool:
    """At server start: with no administrator, write a new setup token and say where it is.
    Returns True if an administrator exists."""
    if db.admin() is not None:
        auth.remove_setup_token(data_dir)
        health.clear(ADMIN_HEALTH_KEY)
        return True
    auth.write_setup_token(data_dir)
    health.set(
        ADMIN_HEALTH_KEY,
        Severity.WARNING,
        f"no administrator yet: open the web interface and enter the setup token from the file "
        f"{auth.SETUP_TOKEN_FILE} in the data directory, or run `mcparr admin create`",
    )
    _log.warning(
        "no administrator yet: the setup token is in the file %s in the data directory",
        auth.SETUP_TOKEN_FILE,
    )
    return False


async def _wait_for_admin(db: Database, data_dir: Path, health: Health) -> None:
    """Once an administrator exists (from the interface or the CLI), drop the setup token."""
    while True:
        await anyio.sleep(ADMIN_POLL_SECONDS)
        try:
            exists = await anyio.to_thread.run_sync(db.admin) is not None
        except DatabaseError:
            _log.exception("administrator not checked")
            continue
        if exists:
            auth.remove_setup_token(data_dir)
            health.clear(ADMIN_HEALTH_KEY)
            return


def web_state(
    service: McpService,
    db: Database,
    data_dir: Path,
    health: Health,
    kinds: Mapping[str, ServiceKind],
    env: Mapping[str, str],
) -> WebState:
    """The interface's state, sharing the MCP service's login locks (R1), proxies and the values
    a Test sends, held after it (#281)."""
    return WebState(
        db=db,
        data_dir=data_dir,
        health=health,
        trusted_proxies=lambda: service.runtime.config.server.trusted_proxies,
        login_locks=service.login_locks,
        hold_tested=service.hold_tested,
        markers=lambda: service.markers,
        credentials=service.held_credentials,
        changes=service.change_log,
        actions=service.actions.actions,
        journal=service.journal,
        running=lambda: running_state(service),
        kinds=kinds,
        tools=tool_names(kinds),
        env=env,
        choices=service.choices_context,
        log_check=service.check_log,
        states=StateBoard(
            lambda: service.runtime.config.instances,
            kinds,
            service.state_context,
            masking=service.state_masking,
            tools=lambda: service.runtime.config.tools,
            held=lambda: service.runtime.held_by_instance,
        ),
    )


async def serve_http(
    data_dir: Path,
    *,
    kinds: Mapping[str, ServiceKind],
    env: Mapping[str, str],
    stop: anyio.Event | None = None,
    guard: StopGuard | None = None,
) -> None:
    """Run the server process until it is stopped by a signal or, in tests, by ``stop``. ``guard``
    limits the whole stop (#449): ``main`` gives the one that ends the process."""
    guard = guard or StopGuard()
    before = fingerprint(data_dir / CONFIG_FILE)
    mask_early_records()
    runtime = _load(data_dir, kinds, env, first_start=True)
    # The port is opened first, before anything is logged or started: a port in use ends the
    # start with one line (#12).
    sock = listen(runtime.bind.value, runtime.config.server.port)
    with sock:
        # Its log removes held values from its first line (#134); the service keeps them current.
        hold_for_process(HeldSecrets(runtime.held_values()))
        db = Database(data_dir / DATABASE_FILE)
        log = configure_logging(
            db, process="server", level=runtime.config.server.log_level, stdio=False
        )
        changes = masking_log(db, kinds)
        health = Health()
        runtime, logged = record_start(
            changes,
            runtime,
            before,
            lambda: _load(data_dir, kinds, env),
            data_dir / CONFIG_FILE,
            health,
        )
        service = McpService(
            runtime=runtime, kinds=kinds, db=db, health=health, writes_enabled=True
        )
        if service.change_log is not None:
            # Another server on the same data directory may have saved since the file was read.
            # What is skipped here is recorded by the reload that ``missed`` asks for below.
            service.change_log.record(
                runtime.writes, current=lambda: fingerprint(data_dir / CONFIG_FILE) == before
            )
        state = web_state(service, db, data_dir, health, kinds, env)
        web = build_api(state)
        watch = TokenWatch(data_dir)
        state.tokens = watch
        app = HttpApp(
            service.server, lambda: service.runtime, web, db, tokens=lambda: watch.current
        )
        transport_health(runtime, health, watch)
        keep_token_health_true(watch, lambda: service.runtime, health)
        has_admin = admin_setup(db, data_dir, health)

        reloader = process_reloader(
            service,
            data_dir,
            kinds,
            env,
            health,
            also=lambda new: transport_health(new, health, watch),
            audit=logged_reload(changes, service.change_log),
        )
        # A save on the Tools and Masking page applies when it returns, through this reloader
        # (#408).
        state.apply = reloader.reload
        if not logged or reloader.missed(before):
            reloader.retry()
        settings = runtime.config.server
        bind = runtime.bind.value
        warning = unreachable_warning(runtime)
        if warning is not None:
            log.warning(warning)
        server = Server(
            uvicorn.Config(
                app,
                host=bind,
                port=settings.port,
                lifespan="on",
                log_config=None,
                access_log=False,
                proxy_headers=False,
                server_header=False,
                timeout_graceful_shutdown=int(GRACE_SECONDS),
            ),
            guard,
        )

        async def stop_on(event: anyio.Event) -> None:
            await event.wait()
            guard.begin()
            server.should_exit = True

        async def end_calls_in_time() -> None:
            # A call in flight when the stop begins is ended at once, with an error result, and
            # the server is let go on only when those results are written: the MCP library's
            # event streams end at the signal too, and an answer after that has nowhere to go
            # (#491).
            server.calls_ended = False
            try:
                while not guard.begun:
                    await anyio.sleep(0.02)
                interrupted = service.interrupt_calls()
                guard.calls_cut(interrupted.names)
                # Let the server go when each answer is written, or when the time for it is up
                # (#552).
                with anyio.move_on_after(ANSWERS_SECONDS):
                    for answer in interrupted.answers:
                        await answer.wait()
                guard.answers_unwritten(sum(not answer.is_set() for answer in interrupted.answers))
            finally:
                server.calls_ended = True

        log.info(
            "mcparr %s serving on port %d (%s)",
            __version__,
            settings.port,
            bind_described(runtime.bind),
        )
        async with anyio.create_task_group() as group:
            group.start_soon(reloader.run)
            group.start_soon(end_calls_in_time)
            group.start_soon(_prune_forever, db, data_dir, lambda: service.runtime, watch)
            group.start_soon(_tend_journal_forever, service.journal, lambda: service.runtime)
            group.start_soon(_retry_changes_forever, service)
            group.start_soon(_watch_journal_forever, service)
            group.start_soon(_watch_limit_forever, service, data_dir)
            group.start_soon(_check_install_forever, health)
            group.start_soon(_token_health_forever, health, lambda: service.runtime, watch)
            group.start_soon(watch.run)
            group.start_soon(Exporter(db, lambda: service.runtime.config.log_export, health).run)
            service.run_action_tasks(group)
            if not has_admin:
                group.start_soon(_wait_for_admin, db, data_dir, health)
            if stop is not None:
                group.start_soon(stop_on, stop)
            unwatch = watch_uvicorn(guard)
            try:
                await server.serve(sockets=[sock])
            finally:
                unwatch()
            await service.close_actions()
            group.cancel_scope.cancel()
        guard.finish()


def create_admin_command(
    data_dir: Path,
    kinds: Mapping[str, ServiceKind],
    env: Mapping[str, str],
    username: str,
    prompt: Callable[[str], str],
) -> int:
    mask_early_records()
    # Load as the server does first, so the credential file exists before mcparr.db does.
    _load(data_dir, kinds, env, first_start=True)
    db = Database(data_dir / DATABASE_FILE)
    if db.admin() is not None:
        sys.stderr.write("mcparr: an administrator already exists\n")
        return EXIT_FAILED
    try:
        auth.check_username(username)
        password = prompt("Password for the administrator: ")
        auth.check_password(password)
        if prompt("Repeat the password: ") != password:
            sys.stderr.write("mcparr: the passwords do not match\n")
            return EXIT_FAILED
        auth.create_admin(db, data_dir, username, password)
    except auth.AuthError as error:
        sys.stderr.write(f"mcparr: {error}\n")
        return EXIT_FAILED
    except (EOFError, KeyboardInterrupt):
        sys.stderr.write("mcparr: no administrator created\n")
        return EXIT_FAILED
    sys.stdout.write(f"administrator {username} created\n")
    return 0


def strip_writes_command(data_dir: Path) -> int:
    """``mcparr config strip-writes``."""
    try:
        stripped = strip_writes(data_dir)
    except StripError as error:
        sys.stderr.write(f"mcparr: {error}; nothing was changed\n")
        return EXIT_FAILED
    if stripped is None:
        sys.stdout.write("config.yaml has no writes section; nothing was changed\n")
        return 0
    sys.stdout.write(
        f"removed from config.yaml:\n{stripped.removed}\nthe file as it was is kept in "
        f"{stripped.copy.name}\nToken levels stay in the token file: 0.6.3 ignores them, and drops "
        "them when it rewrites that file.\n"
    )
    return 0


def journal_verify_command(data_dir: Path) -> int:
    """``mcparr journal verify``. It reads, and creates nothing, the data directory included."""
    if not data_dir.is_dir():
        sys.stderr.write(f"mcparr: there is no data directory at {data_dir}\n")
        return EXIT_CONFIG
    try:
        report = changes_journal.verify(data_dir)
    except Refused:
        sys.stderr.write("mcparr: the journal is being written; try again\n")
        return EXIT_FAILED
    if report.problem is not None:
        row = "" if report.bad_row is None else f"row {report.bad_row}: "
        sys.stderr.write(f"mcparr: {row}{report.problem.value}\n")
        sys.stderr.write(f"mcparr: {report.advice()}\n")
        return EXIT_FAILED
    if report.empty:
        sys.stdout.write("there is no journal: no change has been recorded\n")
        return 0
    rows = f"{report.rows} row{'' if report.rows == 1 else 's'}"
    older = f"{report.removed} older row{'' if report.removed == 1 else 's'}"
    removed = f", {older} removed with age" if report.removed else ""
    sys.stdout.write(f"the journal checks out: {rows}{removed}\n")
    if report.behind:
        sys.stdout.write("journal.head is one row behind; the server repairs it when it starts\n")
    return 0


def _token_use_is_right(args: argparse.Namespace) -> bool:
    """Whether ``token`` has an action it knows and the names that action takes."""
    if args.action is None:
        return bool(not args.names and args.expires == "never")
    wanted = TOKEN_ACTIONS.get(args.action)
    if wanted is None or len(args.names) != wanted:
        return False
    return bool(args.action == "make" or args.expires == "never")


def main(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    kinds: Mapping[str, ServiceKind] = KINDS,
    prompt: Callable[[str], str] = getpass.getpass,
) -> int:
    args = _parser().parse_args(argv)
    if args.command == "admin" and (args.action != "create" or args.names):
        _parser().print_usage(sys.stderr)
        sys.stderr.write("mcparr: use `mcparr admin create`\n")
        return EXIT_CONFIG
    if args.command == "token" and not _token_use_is_right(args):
        _parser().print_usage(sys.stderr)
        sys.stderr.write(
            "mcparr: use `mcparr token`, `token make NAME`, `token list`, `token revoke NAME` "
            "or `token rename OLD NEW`; a name that begins with a dash follows `--`\n"
        )
        return EXIT_CONFIG
    if args.command == "journal" and (args.action != "verify" or args.names):
        _parser().print_usage(sys.stderr)
        sys.stderr.write("mcparr: use `mcparr journal verify`\n")
        return EXIT_CONFIG
    if args.command == "config" and (args.action != "strip-writes" or args.names):
        _parser().print_usage(sys.stderr)
        sys.stderr.write("mcparr: use `mcparr config strip-writes`\n")
        return EXIT_CONFIG
    if args.command not in ("admin", "token", "journal", "config") and (args.action or args.names):
        _parser().print_usage(sys.stderr)
        sys.stderr.write(f"mcparr: {args.command} takes no argument\n")
        return EXIT_CONFIG
    environment = dict(os.environ) if env is None else env
    data_dir: Path = args.data_dir or default_data_dir(environment)
    if args.command is not None and args.stdio:
        _parser().print_usage(sys.stderr)
        sys.stderr.write(f"mcparr: --stdio does not combine with {args.command}\n")
        return EXIT_CONFIG
    try:
        if args.command == "journal":
            return journal_verify_command(data_dir)
        if args.command == "config":
            # Before anything loads: it must work on a file that does not load.
            return strip_writes_command(data_dir)
        _prepare(data_dir)
        if args.command == "check":
            runtime = _load(data_dir, kinds, environment, first_start=True)
            try:
                load_tokens(data_dir, runtime.credentials.mcp_token_sha256)
            except TokenError as error:
                # The server starts with `default` alone, so the web interface can repair it;
                # `check` says it is an error all the same.
                sys.stderr.write(
                    f"mcparr: error: {TOKENS_FILE} cannot be used: {error}. {REPAIR_HINT}\n"
                )
                return EXIT_CONFIG
            instances = len(runtime.config.instances)
            sys.stdout.write(f"configuration is valid: {instances} instances\n")
            return 0
        if args.command == "token":
            return token_run(
                data_dir,
                args.action,
                args.names,
                args.expires,
                out=sys.stdout,
                err=sys.stderr,
                tty=sys.stdout.isatty(),
            )
        if args.command == "admin":
            return create_admin_command(data_dir, kinds, environment, args.username, prompt)
        if args.stdio:
            anyio.run(functools.partial(serve_stdio, data_dir, kinds=kinds, env=environment))
        else:
            # The guard ends the process if its stop takes longer than Docker waits (#449).
            guard = StopGuard(enforce=True)
            guard.arm()
            anyio.run(
                functools.partial(serve_http, data_dir, kinds=kinds, env=environment, guard=guard)
            )
    except (ConfigError, CredentialError, DatabaseError, ListenError) as error:
        sys.stderr.write(f"mcparr: {error}\n")
        return EXIT_CONFIG
    except OSError as error:
        sys.stderr.write(f"mcparr: data directory {data_dir}: {type(error).__name__}\n")
        return EXIT_CONFIG
    return 0

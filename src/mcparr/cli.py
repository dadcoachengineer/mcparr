"""The ``mcparr`` command.

- ``mcparr --stdio``: serve MCP over standard input and output, for a local client that starts
  MCParr itself. Its log goes to standard error and the shared database, never to standard output.
- ``mcparr check``: validate the configuration, the credential file and every reference, as startup
  does, and exit 0 if they load.

The data directory is ``--data-dir``, else ``$MCPARR_DATA_DIR``, else ``mcparr`` in the user's
config directory. It is created with mode ``0700`` if missing.
"""

from __future__ import annotations

import argparse
import functools
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Final

import anyio
from mcp.server.stdio import stdio_server

from mcparr import __version__
from mcparr.applog import configure_logging
from mcparr.config import ConfigError
from mcparr.credentials import CredentialError
from mcparr.db import Database, DatabaseError
from mcparr.health import Health
from mcparr.kinds import KINDS, ServiceKind
from mcparr.reload import Reloader
from mcparr.runtime import Runtime, is_new_data_dir, load_runtime, watch_candidates
from mcparr.service import McpService, build_registry
from mcparr.tools.stack import StackSources

ENV_DATA_DIR: Final = "MCPARR_DATA_DIR"
DATABASE_FILE: Final = "mcparr.db"
EXIT_CONFIG: Final = 2


def default_data_dir(env: Mapping[str, str]) -> Path:
    if env.get(ENV_DATA_DIR):
        return Path(env[ENV_DATA_DIR])
    base = Path(env["XDG_CONFIG_HOME"]) if env.get("XDG_CONFIG_HOME") else Path.home() / ".config"
    return base / "mcparr"


def tool_names(kinds: Mapping[str, ServiceKind]) -> frozenset[str]:
    """Every tool name, for validating the allowlist (R6). Sources are unused when only naming."""
    sources = StackSources(instances=tuple, kinds=kinds, messages=list)
    return build_registry(kinds, sources).names


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mcparr", description="A read-only MCP server for a self-hosted media stack."
    )
    parser.add_argument("--version", action="version", version=f"mcparr {__version__}")
    parser.add_argument("--data-dir", type=Path, help=f"data directory (default: ${ENV_DATA_DIR})")
    parser.add_argument("--stdio", action="store_true", help="serve MCP over stdin and stdout")
    parser.add_argument("command", nargs="?", choices=["check"], help="check: validate and exit")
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
    new data directory; every reload passes ``first_start=False``."""
    schemas = {name: kind.schema for name, kind in kinds.items()}
    create = first_start and is_new_data_dir(data_dir)
    return load_runtime(
        data_dir, kinds=schemas, tools=tool_names(kinds), env=env, create_credentials=create
    )


async def serve_stdio(
    data_dir: Path,
    *,
    kinds: Mapping[str, ServiceKind],
    env: Mapping[str, str],
) -> None:
    runtime = _load(data_dir, kinds, env, first_start=True)
    db = Database(data_dir / DATABASE_FILE)
    log = configure_logging(
        db, process=f"stdio-{os.getpid()}", level=runtime.config.server.log_level, stdio=True
    )
    health = Health()
    service = McpService(runtime=runtime, kinds=kinds, db=db, health=health)
    reloader = Reloader(
        runtime,
        lambda: _load(data_dir, kinds, env),
        service.use,
        health,
        watch=lambda: watch_candidates(data_dir),
        notify=service.notify_tools_changed,
    )
    log.info("mcparr %s serving MCP over stdio", __version__)
    async with anyio.create_task_group() as group:
        group.start_soon(reloader.run)
        async with stdio_server() as (read_stream, write_stream):
            await service.server.run(read_stream, write_stream, service.initialization_options())
        group.cancel_scope.cancel()


def main(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    kinds: Mapping[str, ServiceKind] = KINDS,
) -> int:
    args = _parser().parse_args(argv)
    environment = dict(os.environ) if env is None else env
    data_dir: Path = args.data_dir or default_data_dir(environment)
    if args.command is None and not args.stdio:
        _parser().print_usage(sys.stderr)
        sys.stderr.write("mcparr: give --stdio (the HTTP server is not available yet) or check\n")
        return EXIT_CONFIG
    try:
        _prepare(data_dir)
        if args.command == "check":
            runtime = _load(data_dir, kinds, environment, first_start=True)
            instances = len(runtime.config.instances)
            sys.stdout.write(f"configuration is valid: {instances} instances\n")
            return 0
        anyio.run(functools.partial(serve_stdio, data_dir, kinds=kinds, env=environment))
    except (ConfigError, CredentialError, DatabaseError) as error:
        sys.stderr.write(f"mcparr: {error}\n")
        return EXIT_CONFIG
    except OSError as error:
        sys.stderr.write(f"mcparr: data directory {data_dir}: {type(error).__name__}\n")
        return EXIT_CONFIG
    return 0

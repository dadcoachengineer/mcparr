"""The ``mcparr`` command: data directory, ``check``, and a real ``--stdio`` process."""

from __future__ import annotations

import contextlib
import logging
import os
import socket
import sqlite3
import stat
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import anyio
import pytest
from fake_kinds import FAKE_SERVICE_KINDS
from mcp import Client, StdioServerParameters

from mcparr import cli
from mcparr.applog import LOGGER_NAME
from mcparr.cli import default_data_dir, main, prune_old_credentials
from mcparr.config import Config, Instance
from mcparr.credentials import (
    CREDENTIAL_FILE,
    CredentialFile,
    open_credential_file,
    read_credential_file,
    save_credential_file,
)
from mcparr.db import Database
from mcparr.reload import Reloader
from mcparr.runtime import Runtime
from mcparr.tokens import TokenSet


def test_data_dir_comes_from_the_environment_then_xdg_then_home(tmp_path: Path) -> None:
    assert default_data_dir({"MCPARR_DATA_DIR": "/data"}) == Path("/data")
    assert default_data_dir({"XDG_CONFIG_HOME": "/xdg"}) == Path("/xdg/mcparr")
    assert default_data_dir({}) == Path.home() / ".config" / "mcparr"


def test_check_creates_a_private_data_dir_and_passes_on_defaults(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tmp_path / "data"
    assert main(["check", "--data-dir", str(data_dir)], env={}) == 0
    assert stat.S_IMODE(data_dir.stat().st_mode) == 0o700
    assert "configuration is valid: 0 instances" in capsys.readouterr().out
    assert (data_dir / "credentials.json").exists()


def test_check_uses_the_environment_data_dir(tmp_path: Path) -> None:
    assert main(["check"], env={"MCPARR_DATA_DIR": str(tmp_path)}) == 0


def test_check_fails_closed_on_a_bad_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "config.yaml").write_text("tools:\n  overrides:\n  nope_tool: enabled\n")
    assert main(["check", "--data-dir", str(tmp_path)], env={}) == 2
    assert capsys.readouterr().err.startswith("mcparr: config.yaml")


def test_check_fails_closed_on_an_unknown_tool(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "config.yaml").write_text("tools:\n  overrides:\n    fakearr_serch: enabled\n")
    assert main(["check", "--data-dir", str(tmp_path)], env={}, kinds=FAKE_SERVICE_KINDS) == 2
    assert "unknown tools" in capsys.readouterr().err


def test_check_fails_closed_on_an_unresolved_reference(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "config.yaml").write_text(
        "instances:\n  - kind: fakearr\n    name: main\n    url: http://192.0.2.10:8989\n"
        "    credential:\n      api_key: {env: ARR_KEY}\n"
    )
    assert main(["check", "--data-dir", str(tmp_path)], env={}, kinds=FAKE_SERVICE_KINDS) == 2
    assert "ARR_KEY is not set" in capsys.readouterr().err


def test_a_data_dir_that_is_a_file_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "file"
    path.write_text("x")
    assert main(["check", "--data-dir", str(path)], env={}) == 2
    assert "FileExistsError" in capsys.readouterr().err


def test_stdio_does_not_combine_with_a_command(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--stdio", "check"], env={}) == 2
    assert "does not combine" in capsys.readouterr().err


@pytest.mark.anyio
async def test_a_stdio_process_serves_mcp_and_keeps_stdout_for_it(tmp_path: Path) -> None:
    env = {k: v for k, v in os.environ.items() if k in {"PATH", "HOME", "SYSTEMROOT"}}
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "mcparr", "--stdio", "--data-dir", str(tmp_path)],
        env=env,
    )
    with anyio.fail_after(60):
        async with Client(params, mode="legacy") as client:
            tools = (await client.list_tools()).tools
            result = await client.call_tool("stack_health", {})
    assert [tool.name for tool in tools] == ["stack_health", "stack_find", "stack_timeline"]
    assert result.structured_content is not None
    assert result.structured_content["instances"] == []
    assert stat.S_IMODE((tmp_path / "mcparr.db").stat().st_mode) == 0o600
    # #324: a stdio call is recorded as such, with no client address.
    with sqlite3.connect(tmp_path / "mcparr.db") as conn:
        rows = conn.execute("SELECT tool, transport, address FROM activity").fetchall()
    assert rows == [("stack_health", "stdio", None)]


def test_a_lost_credential_file_stops_a_used_data_dir(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from mcparr.db import Database

    assert main(["check", "--data-dir", str(tmp_path)], env={}) == 0
    Database(tmp_path / "mcparr.db")
    (tmp_path / "credentials.json").unlink()
    assert main(["check", "--data-dir", str(tmp_path)], env={}) == 2
    assert "used before" in capsys.readouterr().err
    assert not (tmp_path / "credentials.json").exists()


def test_a_process_reload_applies_the_new_log_level(tmp_path: Path) -> None:
    import logging

    import yaml

    from mcparr.applog import LOGGER_NAME
    from mcparr.cli import _load, process_reloader
    from mcparr.db import Database
    from mcparr.health import Health
    from mcparr.service import McpService

    def write(level: str, bump: int) -> None:
        path = tmp_path / "config.yaml"
        path.write_text(yaml.safe_dump({"server": {"log_level": level}}))
        info = path.stat()
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns + bump * 1_000_000))

    write("info", 0)
    health = Health()
    service = McpService(
        runtime=_load(tmp_path, FAKE_SERVICE_KINDS, {}, first_start=True),
        kinds=FAKE_SERVICE_KINDS,
        db=Database(tmp_path / "mcparr.db"),
        health=health,
    )
    seen: list[str] = []
    reloader = process_reloader(
        service,
        tmp_path,
        FAKE_SERVICE_KINDS,
        {},
        health,
        also=lambda new: seen.append(new.config.server.log_level),
    )
    logger = logging.getLogger(LOGGER_NAME)
    previous = logger.level
    try:
        write("debug", 1)
        assert reloader.check() is True
        assert logger.level == logging.DEBUG
        assert service.runtime.config.server.log_level == "debug"
        write("error", 2)
        assert reloader.check() is True
        assert logger.level == logging.ERROR
        assert seen == ["debug", "error"]
    finally:
        logger.setLevel(previous)


@pytest.mark.anyio
async def test_a_stdio_process_applies_a_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import contextlib
    import logging
    from typing import Any

    import yaml

    from mcparr import cli
    from mcparr.applog import LOGGER_NAME

    kept = {
        "kind": "fakearr",
        "name": "main",
        "url": "http://192.0.2.10:8989",
        "credential": {"api_key": {"env": "ARR_KEY"}},
    }

    def write(level: str) -> None:
        config = {"server": {"log_level": level}, "instances": [kept]}
        (tmp_path / "config.yaml").write_text(yaml.safe_dump(config))

    inputs: list[Any] = []

    @contextlib.asynccontextmanager
    async def fake_stdio() -> AsyncIterator[tuple[Any, Any]]:
        send_in, read = anyio.create_memory_object_stream[Any](0)
        write_out, receive_out = anyio.create_memory_object_stream[Any](10)
        inputs.append(send_in)
        async with send_in, read, write_out, receive_out:
            yield read, write_out

    monkeypatch.setattr(cli, "stdio_server", fake_stdio)
    write("info")
    # A stdio process has no hourly prune: it drops at its start the memory of an instance that
    # is no longer configured (#118).
    open_credential_file(tmp_path, create=True)
    for kind, name in [("tdarr", "gone"), ("fakearr", "main")]:
        Database(tmp_path / "mcparr.db").memory_write(kind, name, {"k": "v"}, max_rows=10)
    logger = logging.getLogger(LOGGER_NAME)
    previous = logger.level
    try:
        async with anyio.create_task_group() as group:
            group.start_soon(
                lambda: cli.serve_stdio(
                    tmp_path, kinds=FAKE_SERVICE_KINDS, env={"ARR_KEY": "fake-api-key-0000"}
                )
            )
            with anyio.fail_after(30):
                while not inputs:
                    await anyio.sleep(0.05)
                assert logger.level == logging.INFO
                kept_db = Database(tmp_path / "mcparr.db")
                assert kept_db.memory_read("tdarr", "gone", "") == {}
                assert kept_db.memory_read("fakearr", "main", "") == {"k": "v"}
                write("debug")
                while logger.level != logging.DEBUG:
                    await anyio.sleep(0.05)
            await inputs[0].aclose()
    finally:
        logger.setLevel(previous)


def test_the_hourly_prune_takes_expired_old_credential_values_off_the_disk(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # #148: an old value is not kept on disk past its time.
    credentials = open_credential_file(tmp_path, create=True)
    save_credential_file(
        tmp_path,
        CredentialFile(credentials.install_secret, {}, None, {"main": {"fake-old-0008": 1}}),
    )
    prune_old_credentials(tmp_path, 30)
    assert read_credential_file(tmp_path / CREDENTIAL_FILE).retired == {}
    # A file it cannot read is logged, never raised: the loop goes on.
    (tmp_path / CREDENTIAL_FILE).write_text("not json")
    prune_old_credentials(tmp_path, 30)
    assert "old credential values not pruned" in caplog.text


@pytest.mark.anyio
async def test_the_prune_loop_takes_old_credential_values_off_the_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    credentials = open_credential_file(tmp_path, create=True)
    save_credential_file(
        tmp_path,
        CredentialFile(credentials.install_secret, {}, None, {"main": {"fake-old-0008": 1}}),
    )
    monkeypatch.setattr(cli, "PRUNE_INTERVAL_SECONDS", 3600)
    runtime = SimpleNamespace(
        config=Config(instances=(Instance(kind="tdarr", name="main"),)), tokens=TokenSet()
    )
    db = Database(tmp_path / "mcparr.db")
    # What tools keep of an instance that is no longer configured goes too (#118), and only that:
    # a configured instance keeps its own, and a name now of another kind does not.
    for kind, name in [("tdarr", "main"), ("tdarr", "gone"), ("sonarr", "main")]:
        db.memory_write(kind, name, {"k": "v"}, max_rows=10)
    with anyio.move_on_after(2):
        await cli._prune_forever(db, tmp_path, lambda: cast(Runtime, runtime))
    assert read_credential_file(tmp_path / CREDENTIAL_FILE).retired == {}
    assert db.memory_read("tdarr", "main", "") == {"k": "v"}
    assert db.memory_read("tdarr", "gone", "") == {}
    assert db.memory_read("sonarr", "main", "") == {}


@pytest.mark.anyio
async def test_a_stdio_start_goes_on_when_its_memory_cannot_be_pruned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(db: Database, config: object) -> None:
        raise sqlite3.OperationalError("database is locked")

    @contextlib.asynccontextmanager
    async def closed_stdio() -> AsyncIterator[tuple[Any, Any]]:
        send_in, read = anyio.create_memory_object_stream[Any](0)
        write_out, receive_out = anyio.create_memory_object_stream[Any](10)
        async with read, write_out, receive_out:
            await send_in.aclose()
            yield read, write_out

    monkeypatch.setattr(cli, "drop_unconfigured_memory", broken)
    monkeypatch.setattr(cli, "stdio_server", closed_stdio)
    with anyio.fail_after(30):
        await cli.serve_stdio(tmp_path, kinds=FAKE_SERVICE_KINDS, env={})
    logged = [r.message for r in Database(tmp_path / "mcparr.db").logs_after(0)]
    assert any("tool memory not pruned" in message for message in logged)
    assert any("serving MCP over stdio" in message for message in logged)


@pytest.mark.anyio
async def test_a_stdio_process_runs_no_install_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #319: stdio has no web interface, and its stack_health reads at each call.
    checks: list[object] = []

    async def check(health: object) -> None:
        checks.append(health)

    async def loop(health: object) -> None:
        checks.append(health)

    @contextlib.asynccontextmanager
    async def closed_stdio() -> AsyncIterator[tuple[Any, Any]]:
        send_in, read = anyio.create_memory_object_stream[Any](0)
        write_out, receive_out = anyio.create_memory_object_stream[Any](10)
        async with read, write_out, receive_out:
            await send_in.aclose()
            yield read, write_out

    monkeypatch.setattr(cli, "check_install", check)
    monkeypatch.setattr(cli, "_check_install_forever", loop)
    monkeypatch.setattr(cli, "stdio_server", closed_stdio)
    with anyio.fail_after(30):
        await cli.serve_stdio(tmp_path, kinds=FAKE_SERVICE_KINDS, env={})
    logged = [r.message for r in Database(tmp_path / "mcparr.db").logs_after(0)]
    assert any("serving MCP over stdio" in message for message in logged)
    assert checks == []


class _Opened(Exception):
    pass


@pytest.mark.anyio
@pytest.mark.parametrize("entry", ["serve_http", "serve_stdio", "admin"])
async def test_every_entry_point_creates_the_credential_file_before_the_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    # #7: a second process that finds mcparr.db must find credentials.json beside it.
    seen: list[bool] = []

    def opened(path: Path) -> Database:
        seen.append((tmp_path / CREDENTIAL_FILE).exists())
        raise _Opened

    monkeypatch.setattr(cli, "Database", opened)
    # Nothing is bound: serve_http gets an unbound socket in place of its port.
    monkeypatch.setattr(cli, "listen", lambda bind, port: socket.socket())

    async def start() -> None:
        if entry == "admin":
            cli.create_admin_command(tmp_path, FAKE_SERVICE_KINDS, {}, "alice", lambda _: "x")
        else:
            await getattr(cli, entry)(tmp_path, kinds=FAKE_SERVICE_KINDS, env={})

    with pytest.raises(_Opened):
        await start()
    assert seen == [True]


@pytest.mark.anyio
@pytest.mark.parametrize("entry", ["http", "stdio"])
async def test_a_config_finished_while_mcparr_started_is_read_at_the_first_poll(
    entry: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #445: an editor emptied the file, MCParr started on it, and the editor finished it before
    # the reloader first looked at it.
    with socket.create_server(("127.0.0.1", 0)) as free:
        port = free.getsockname()[1]
    config = tmp_path / "config.yaml"
    config.write_text(f"server: {{bind: 127.0.0.1, port: {port}}}\n")
    stop = anyio.Event()
    real = cli.process_reloader
    applied: list[bool] = []

    def finished_meanwhile(*args: Any, **kwargs: Any) -> Reloader:
        config.write_text(f"server: {{bind: 127.0.0.1, port: {port}, log_level: error}}\n")
        return real(*args, **kwargs)

    async def first_poll(self: Reloader) -> None:
        applied.append(self.check())
        assert self.runtime.config.server.log_level == "error"
        stop.set()

    @contextlib.asynccontextmanager
    async def closed_stdio() -> AsyncIterator[tuple[Any, Any]]:
        send_in, read = anyio.create_memory_object_stream[Any](0)
        write_out, receive_out = anyio.create_memory_object_stream[Any](10)
        async with read, write_out, receive_out:
            await stop.wait()
            await send_in.aclose()
            yield read, write_out

    monkeypatch.setattr(cli, "process_reloader", finished_meanwhile)
    monkeypatch.setattr(cli, "stdio_server", closed_stdio)
    monkeypatch.setattr(Reloader, "run", first_poll)
    logger = logging.getLogger(LOGGER_NAME)
    previous = logger.level
    try:
        with anyio.fail_after(30):
            if entry == "http":
                await cli.serve_http(tmp_path, kinds=FAKE_SERVICE_KINDS, env={}, stop=stop)
            else:
                await cli.serve_stdio(tmp_path, kinds=FAKE_SERVICE_KINDS, env={})
    finally:
        logger.setLevel(previous)
    assert applied == [True]

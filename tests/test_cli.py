"""The ``mcparr`` command: data directory, ``check``, and a real ``--stdio`` process."""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

import anyio
import pytest
from fake_kinds import FAKE_SERVICE_KINDS
from mcp import Client, StdioServerParameters

from mcparr.cli import default_data_dir, main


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
    assert [tool.name for tool in tools] == ["stack_health"]
    assert result.structured_content is not None
    assert result.structured_content["instances"] == []
    assert stat.S_IMODE((tmp_path / "mcparr.db").stat().st_mode) == 0o600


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


def test_a_reload_applies_the_new_log_level(tmp_path: Path) -> None:
    import logging

    import yaml

    from mcparr.applog import LOGGER_NAME
    from mcparr.cli import reloaded
    from mcparr.db import Database
    from mcparr.health import Health
    from mcparr.runtime import load_runtime
    from mcparr.service import McpService

    def runtime(level: str) -> object:
        (tmp_path / "config.yaml").write_text(yaml.safe_dump({"server": {"log_level": level}}))
        return load_runtime(
            tmp_path, kinds={}, tools=frozenset({"stack_health"}), env={}, create_credentials=True
        )

    first = runtime("info")
    service = McpService(
        runtime=first,  # type: ignore[arg-type]
        kinds={},
        db=Database(tmp_path / "mcparr.db"),
        health=Health(),
    )
    logger = logging.getLogger(LOGGER_NAME)
    previous = logger.level
    try:
        reloaded(service, runtime("debug"))  # type: ignore[arg-type]
        assert logger.level == logging.DEBUG
        reloaded(service, runtime("error"))  # type: ignore[arg-type]
        assert logger.level == logging.ERROR
    finally:
        logger.setLevel(previous)

"""Reload on change: a good change applies; a bad one keeps the running config (section 7)."""

import os
from collections.abc import Mapping
from pathlib import Path

import anyio
import pytest
import yaml

from mcparr.config import KindSchema
from mcparr.health import Health, Severity
from mcparr.reload import HEALTH_KEY, Reloader, fingerprint
from mcparr.runtime import Runtime, load_runtime


class Harness:
    def __init__(
        self, data_dir: Path, kinds: Mapping[str, KindSchema], tools: frozenset[str]
    ) -> None:
        self.data_dir = data_dir
        self.env: dict[str, str] = {"A_KEY": "fake-a"}
        self.kinds = kinds
        self.tools = tools
        self.applied: list[Runtime] = []
        self.health = Health()
        self.write({"server": {"log_level": "info"}})
        self.reloader = Reloader(self.load(), self.load, self.applied.append, self.health)

    def load(self) -> Runtime:
        return load_runtime(self.data_dir, kinds=self.kinds, tools=self.tools, env=self.env)

    def write(self, data: object, name: str = "config.yaml") -> None:
        path = self.data_dir / name
        path.write_text(yaml.safe_dump(data), encoding="utf-8")
        stat = path.stat()
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))


@pytest.fixture
def harness(tmp_path: Path, kinds: Mapping[str, KindSchema], tools: frozenset[str]) -> Harness:
    return Harness(tmp_path, kinds, tools)


def test_no_change_no_reload(harness: Harness) -> None:
    assert harness.reloader.check() is False
    assert harness.applied == []


def test_a_valid_change_is_applied(harness: Harness) -> None:
    harness.write({"server": {"log_level": "debug"}})
    assert harness.reloader.check() is True
    assert harness.applied[-1].config.server.log_level == "debug"
    assert harness.reloader.runtime is harness.applied[-1]


def test_an_invalid_change_keeps_the_running_config_until_fixed(harness: Harness) -> None:
    running = harness.reloader.runtime
    harness.write({"server": {"log_level": "loud"}})
    assert harness.reloader.check() is False
    assert harness.reloader.runtime is running
    [message] = harness.health.messages()
    assert message.key == HEALTH_KEY
    assert message.severity is Severity.ERROR
    assert "the running one is kept" in message.message
    assert harness.reloader.check() is False
    harness.write({"server": {"log_level": "warning"}})
    assert harness.reloader.check() is True
    assert harness.health.messages() == []


def test_a_referenced_file_change_triggers_a_reload(harness: Harness, tmp_path: Path) -> None:
    key_file = tmp_path / "key"
    key_file.write_text("fake-one", encoding="utf-8")
    harness.write(
        {
            "instances": [
                {
                    "kind": "fakearr",
                    "name": "a",
                    "url": "http://192.0.2.10",
                    "credential": {"api_key": {"file": str(key_file)}},
                }
            ]
        }
    )
    assert harness.reloader.check() is True
    key_file.write_text("fake-two", encoding="utf-8")
    assert harness.reloader.check() is True
    assert harness.applied[-1].resolved["a"]["api_key"].value == "fake-two"


def test_a_credential_that_stops_resolving_keeps_the_running_config(harness: Harness) -> None:
    harness.write(
        {
            "instances": [
                {
                    "kind": "fakearr",
                    "name": "a",
                    "url": "http://192.0.2.10",
                    "credential": {"api_key": {"env": "B_KEY"}},
                }
            ]
        }
    )
    assert harness.reloader.check() is False
    assert "B_KEY is not set" in harness.health.messages()[0].message


def test_fingerprint_of_a_missing_file_is_none(tmp_path: Path) -> None:
    assert fingerprint(tmp_path / "missing") is None


@pytest.mark.anyio
async def test_run_polls_and_applies_on_the_loop(harness: Harness) -> None:
    harness.write({"server": {"log_level": "error"}})
    with anyio.move_on_after(2):
        async with anyio.create_task_group() as group:
            group.start_soon(harness.reloader.run, 0.01)
            while not harness.applied:
                await anyio.sleep(0.01)
            group.cancel_scope.cancel()
    assert harness.applied[-1].config.server.log_level == "error"

"""Reload on change: a good change applies; a bad one keeps the running config (section 7)."""

import os
from collections.abc import Mapping
from pathlib import Path

import anyio
import pytest
import yaml

from mcparr.config import KindSchema
from mcparr.credentials import CredentialFile, save_credential_file
from mcparr.health import Health, Severity
from mcparr.reload import HEALTH_KEY, Reloader, fingerprint
from mcparr.runtime import Runtime, load_runtime, watch_candidates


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
        self.reloader = Reloader(
            self.load(create=True),
            self.load,
            self.applied.append,
            self.health,
            watch=lambda: watch_candidates(data_dir),
        )

    def load(self, *, create: bool = False) -> Runtime:
        return load_runtime(
            self.data_dir,
            kinds=self.kinds,
            tools=self.tools,
            env=self.env,
            create_credentials=create,
        )

    def write(self, data: object, name: str = "config.yaml") -> None:
        path = self.data_dir / name
        path.write_text(yaml.safe_dump(data), encoding="utf-8")
        stat = path.stat()
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))


@pytest.fixture
def outside(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A folder that is not the data directory, for the files a reference names."""
    return tmp_path_factory.mktemp("outside")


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


def test_a_referenced_file_change_triggers_a_reload(harness: Harness, outside: Path) -> None:
    key_file = outside / "key"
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


def test_a_changed_credential_is_still_held_after_a_reload(harness: Harness, outside: Path) -> None:
    # #148: an app's log can still hold the old value after it changes.
    key_file = outside / "key"
    key_file.write_text("fake-one", encoding="utf-8")
    instance = {
        "kind": "fakearr",
        "name": "a",
        "url": "http://192.0.2.10",
        "credential": {"api_key": {"file": str(key_file)}},
    }
    harness.write({"instances": [instance]})
    assert harness.reloader.check() is True
    key_file.write_text("fake-two", encoding="utf-8")
    assert harness.reloader.check() is True
    assert harness.applied[-1].resolved["a"]["api_key"].value == "fake-two"
    assert sorted(harness.applied[-1].held_values()) == ["fake-one", "fake-two"]
    # A reload that changes nothing else still keeps it.
    harness.write({"server": {"log_level": "debug"}, "instances": [instance]})
    assert harness.reloader.check() is True
    assert sorted(harness.applied[-1].held_values()) == ["fake-one", "fake-two"]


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


def test_a_referenced_file_that_appears_later_is_picked_up(harness: Harness, outside: Path) -> None:
    later = outside / "later.secret"
    harness.write(
        {
            "instances": [
                {
                    "kind": "fakearr",
                    "name": "a",
                    "url": "http://192.0.2.10",
                    "credential": {"api_key": {"file": str(later)}},
                }
            ]
        }
    )
    assert harness.reloader.check() is False
    assert harness.health.messages()
    later.write_text("fake-later", encoding="utf-8")
    assert harness.reloader.check() is True
    assert harness.health.messages() == []
    assert harness.applied[-1].resolved["a"]["api_key"].value == "fake-later"


def test_a_deleted_credential_file_is_not_recreated_on_reload(
    harness: Harness, tmp_path: Path
) -> None:
    running = harness.reloader.runtime
    (tmp_path / "credentials.json").unlink()
    assert harness.reloader.check() is False
    assert harness.reloader.runtime is running
    assert not (tmp_path / "credentials.json").exists()
    assert "used before" in harness.health.messages()[0].message


def test_a_swapped_install_secret_is_refused_on_reload(harness: Harness, tmp_path: Path) -> None:
    save_credential_file(tmp_path, CredentialFile(b"z" * 32))
    assert harness.reloader.check() is False
    assert "different install secret" in harness.health.messages()[0].message


def test_an_unexpected_failure_keeps_the_running_config(harness: Harness) -> None:
    def broken() -> Runtime:
        raise RuntimeError("boom")

    harness.reloader._load = broken
    harness.write({"server": {"log_level": "debug"}})
    assert harness.reloader.check() is False
    assert "unexpected RuntimeError" in harness.health.messages()[0].message


def test_a_failing_on_change_leaves_the_old_runtime_in_place(harness: Harness) -> None:
    running = harness.reloader.runtime

    def fail(runtime: Runtime) -> None:
        raise ValueError("registry rebuild failed")

    harness.reloader._on_change = fail
    harness.write({"server": {"log_level": "debug"}})
    assert harness.reloader.check() is False
    assert harness.reloader.runtime is running
    assert "while applying" in harness.health.messages()[0].message


def test_non_regular_files_are_fingerprinted_without_reading(tmp_path: Path) -> None:
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    result = fingerprint(fifo)
    assert result is not None
    assert result[2].startswith("mode:")


@pytest.mark.parametrize("text", ["? [a]\n: 1\n", "server:\n  port: " + "9" * 5000 + "\n"])
def test_configs_the_loader_cannot_build_keep_the_loop_alive(harness: Harness, text: str) -> None:
    path = harness.data_dir / "config.yaml"
    path.write_text(text, encoding="utf-8")
    stat_ = path.stat()
    os.utime(path, ns=(stat_.st_atime_ns, stat_.st_mtime_ns + 5_000_000))
    assert harness.reloader.check() is False
    assert harness.health.messages()
    harness.write({"server": {"log_level": "debug"}})
    assert harness.reloader.check() is True


def test_a_watch_hint_that_raises_does_not_kill_the_loop(harness: Harness) -> None:
    def broken() -> list[Path]:
        raise RuntimeError("boom")

    harness.reloader._watch = broken
    harness.write({"server": {"log_level": "loud"}})
    assert harness.reloader.check() is False
    assert harness.health.messages()


def test_fingerprint_of_an_impossible_path_is_none() -> None:
    assert fingerprint(Path("/a\x00b")) is None


@pytest.mark.anyio
async def test_the_run_loop_survives_a_bad_edit(harness: Harness) -> None:
    path = harness.data_dir / "config.yaml"
    path.write_text("? [a]\n: 1\n", encoding="utf-8")
    with anyio.move_on_after(1):
        async with anyio.create_task_group() as group:
            group.start_soon(harness.reloader.run, 0.01)
            while not harness.health.messages():
                await anyio.sleep(0.01)
            harness.write({"server": {"log_level": "error"}})
            while not harness.applied:
                await anyio.sleep(0.01)
            group.cancel_scope.cancel()
    assert harness.applied[-1].config.server.log_level == "error"


def test_a_config_swapped_for_a_fifo_is_refused_without_blocking(harness: Harness) -> None:
    path = harness.data_dir / "config.yaml"
    path.unlink()
    os.mkfifo(path)
    assert harness.reloader.check() is False
    assert "not a regular file" in harness.health.messages()[0].message


@pytest.mark.anyio
async def test_notify_follows_a_successful_apply_only(harness: Harness) -> None:
    calls: list[str] = []
    fail_apply = True

    def on_change(runtime: Runtime) -> None:
        if fail_apply:
            raise ValueError("not applied")
        harness.applied.append(runtime)

    async def notify() -> None:
        calls.append("notify")
        raise RuntimeError("client gone")

    harness.reloader._on_change = on_change
    harness.reloader._notify = notify
    with anyio.move_on_after(2):
        async with anyio.create_task_group() as group:
            group.start_soon(harness.reloader.run, 0.01)
            harness.write({"server": {"log_level": "error"}})
            while not harness.health.messages():
                await anyio.sleep(0.01)
            assert calls == []
            fail_apply = False
            harness.write({"server": {"log_level": "warning"}})
            while len(calls) < 1:
                await anyio.sleep(0.01)
            harness.write({"server": {"log_level": "debug"}})
            while len(calls) < 2:
                await anyio.sleep(0.01)
            group.cancel_scope.cancel()
    assert calls == ["notify", "notify"]

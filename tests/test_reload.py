"""Reload on change: a good change applies; a bad one keeps the running config (section 7)."""

import logging
import os
import time
from collections.abc import Mapping
from pathlib import Path

import anyio
import pytest
import yaml

from mcparr import reload as reload_module
from mcparr.config import KindSchema
from mcparr.credentials import CREDENTIAL_FILE, CredentialFile, save_credential_file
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


def test_a_changed_credential_is_still_held_after_a_reload(
    harness: Harness, tmp_path: Path
) -> None:
    # #148: an app's log can still hold the old value after it changes.
    key_file = tmp_path / "key"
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
    with anyio.fail_after(30):
        async with anyio.create_task_group() as group:
            group.start_soon(harness.reloader.run, 0.01)
            while not harness.applied:
                await anyio.sleep(0.01)
            group.cancel_scope.cancel()
    assert harness.applied[-1].config.server.log_level == "error"


def test_a_referenced_file_that_appears_later_is_picked_up(
    harness: Harness, tmp_path: Path
) -> None:
    later = tmp_path / "later.secret"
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
    with anyio.fail_after(30):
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
    with anyio.fail_after(30):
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


# --- reload(): a save applies when it returns (#408) --------------------------------------------


@pytest.mark.anyio
async def test_reload_applies_a_change_at_once_and_clients_are_told_once_after(
    harness: Harness,
) -> None:
    told: list[str] = []

    async def notify() -> None:
        told.append("tools")

    harness.reloader._notify = notify
    harness.write({"server": {"log_level": "error"}})
    assert await harness.reloader.reload() is True
    assert [r.config.server.log_level for r in harness.applied] == ["error"]
    assert harness.reloader.runtime is harness.applied[0]
    # asked again, with nothing new: nothing is applied and no one is told again
    assert await harness.reloader.reload() is True
    assert len(harness.applied) == 1
    assert told == []  # the answer to a save does not wait for clients
    await harness.reloader.tell_clients()
    await harness.reloader.tell_clients()
    assert told == ["tools"]


@pytest.mark.anyio
async def test_a_client_that_does_not_answer_does_not_hold_a_save(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = anyio.Event()

    async def silent() -> None:
        started.set()
        await anyio.sleep(60)

    harness.reloader._notify = silent
    harness.write({"server": {"log_level": "error"}})
    began = anyio.current_time()
    assert await harness.reloader.reload(timeout=5) is True
    assert anyio.current_time() - began < 2
    # the loop gives up on the client after the limit, and goes on polling
    monkeypatch.setattr(reload_module, "NOTIFY_SECONDS", 0.1)
    with anyio.fail_after(5):
        await harness.reloader.tell_clients()
    assert started.is_set()


@pytest.mark.anyio
async def test_a_load_that_fails_for_a_reason_other_than_the_file_is_tried_again(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    original = harness.reloader._load
    failures = 3

    def flaky() -> Runtime:
        nonlocal failures
        if failures:
            failures -= 1
            raise OSError("disk went away")
        return original()

    harness.reloader._load = flaky
    harness.write({"server": {"log_level": "error"}})
    with caplog.at_level(logging.WARNING, logger="mcparr.reload"):
        assert await harness.reloader.reload() is False
        assert await harness.reloader.reload() is False
        assert await harness.reloader.reload() is False
        assert await harness.reloader.reload() is True  # the file never changed in between
    assert [r.config.server.log_level for r in harness.applied] == ["error"]
    # the same reason is said once, not at every try
    assert sum("unexpected OSError" in r.getMessage() for r in caplog.records) == 1
    assert sum(r.getMessage() == "configuration not reloaded" for r in caplog.records) == 1
    assert harness.health.messages() == []


@pytest.mark.anyio
async def test_a_file_that_is_wrong_is_not_read_again_until_it_changes(harness: Harness) -> None:
    original = harness.reloader._load
    reads = 0

    def counted() -> Runtime:
        nonlocal reads
        reads += 1
        return original()

    harness.reloader._load = counted
    harness.write({"server": {"log_level": "nonsense"}})
    for _ in range(3):
        assert await harness.reloader.reload() is False
    assert reads == 1


@pytest.mark.anyio
async def test_reload_of_a_file_that_is_refused_says_so_and_keeps_the_running_config(
    harness: Harness,
) -> None:
    running = harness.reloader.runtime
    harness.write({"server": {"log_level": "nonsense"}})
    assert await harness.reloader.reload() is False
    assert harness.reloader.runtime is running
    assert harness.applied == []
    harness.write({"server": {"log_level": "error"}})
    assert await harness.reloader.reload() is True


@pytest.mark.anyio
async def test_reload_whose_apply_fails_says_so(harness: Harness) -> None:
    def broken(_: Runtime) -> None:
        raise ValueError("no")

    harness.reloader._on_change = broken
    harness.write({"server": {"log_level": "error"}})
    assert await harness.reloader.reload() is False
    assert harness.reloader.settled() is False


@pytest.mark.anyio
async def test_two_reloads_at_once_never_run_over_each_other(harness: Harness) -> None:
    inside = 0
    most = 0

    def slow_apply(runtime: Runtime) -> None:
        nonlocal inside, most
        inside += 1
        most = max(most, inside)
        harness.applied.append(runtime)
        inside -= 1

    original = harness.reloader.load_and_log
    loading = 0
    overlap = 0

    def watched() -> Runtime | None:
        nonlocal loading, overlap
        loading += 1
        overlap = max(overlap, loading)
        try:
            return original()
        finally:
            loading -= 1

    harness.reloader._on_change = slow_apply
    harness.reloader.load_and_log = watched  # type: ignore[method-assign]
    harness.write({"server": {"log_level": "error"}})
    results: list[bool] = []

    async def one() -> None:
        results.append(await harness.reloader.reload())

    async with anyio.create_task_group() as group:
        for _ in range(8):
            group.start_soon(one)
    assert results == [True] * 8
    assert len(harness.applied) == 1
    assert most == 1
    assert overlap == 1


@pytest.mark.anyio
async def test_a_reload_that_applied_says_so_while_the_next_one_is_at_work(
    harness: Harness,
) -> None:
    settled = harness.reloader.settled
    load = harness.reloader.load_and_log

    def late() -> bool:
        time.sleep(0.05)  # Long enough for the next reload to begin, if it may.
        return settled()

    def slow() -> Runtime | None:
        with harness.reloader._busy:
            time.sleep(0.1)
        return load()

    harness.reloader.settled = late  # type: ignore[method-assign]
    harness.reloader.load_and_log = slow  # type: ignore[method-assign]
    harness.write({"server": {"log_level": "error"}})
    results: list[bool] = []

    async def one() -> None:
        results.append(await harness.reloader.reload())

    async with anyio.create_task_group() as group:
        for _ in range(3):
            group.start_soon(one)
    assert results == [True] * 3


@pytest.mark.anyio
async def test_a_disk_that_is_slow_to_say_whether_it_applied_does_not_hold_a_save(
    harness: Harness,
) -> None:
    import threading

    settled, release = harness.reloader.settled, threading.Event()

    def stalled() -> bool:
        release.wait(10)
        return settled()

    harness.reloader.settled = stalled  # type: ignore[method-assign]
    harness.write({"server": {"log_level": "error"}})
    began = time.monotonic()
    assert await harness.reloader.reload(timeout=2) is False
    assert time.monotonic() - began < 8
    release.set()
    assert len(harness.applied) == 1


@pytest.mark.anyio
async def test_a_reload_that_takes_too_long_gives_up_and_the_next_serves_what_was_loaded(
    harness: Harness,
) -> None:
    import threading

    release = threading.Event()
    original = harness.reloader._load

    def slow() -> Runtime:
        release.wait(10)
        return original()

    harness.reloader._load = slow
    harness.write({"server": {"log_level": "error"}})
    started = anyio.current_time()
    with pytest.raises(TimeoutError):
        await harness.reloader.reload(timeout=0.2)
    assert anyio.current_time() - started < 3  # it did not wait for the worker thread
    assert harness.applied == []
    release.set()
    assert await harness.reloader.reload() is True
    assert [r.config.server.log_level for r in harness.applied] == ["error"]


@pytest.mark.anyio
async def test_a_reload_that_waits_for_the_poll_past_the_time_limit_gives_up(
    harness: Harness,
) -> None:
    import threading

    release = threading.Event()
    original = harness.reloader._load
    harness.reloader._load = lambda: (release.wait(10), original())[1]
    harness.write({"server": {"log_level": "error"}})
    async with anyio.create_task_group() as group:
        group.start_soon(harness.reloader.reload)
        await anyio.sleep(0.2)
        with pytest.raises(TimeoutError):
            await harness.reloader.reload(timeout=0.2)
        release.set()
    assert len(harness.applied) == 1


@pytest.mark.anyio
async def test_a_timeout_says_so_in_the_health_message_once_and_serving_clears_it(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    import threading

    release = threading.Event()
    original = harness.reloader._load
    harness.reloader._load = lambda: (release.wait(10), original())[1]
    load_and_log = harness.reloader.load_and_log
    ended = threading.Semaphore(0)

    def counted() -> Runtime | None:
        try:
            return load_and_log()
        finally:
            ended.release()

    harness.reloader.load_and_log = counted  # type: ignore[method-assign]
    harness.write({"server": {"log_level": "error"}})
    with caplog.at_level(logging.WARNING, logger="mcparr.reload"):
        for _ in range(2):
            with pytest.raises(TimeoutError):
                await harness.reloader.reload(timeout=0.1)
    [message] = harness.health.messages()
    assert "applied as soon as it can be" in message.message
    assert sum("applied as soon as it can be" in r.getMessage() for r in caplog.records) == 1
    release.set()
    # Both threads that were given up on are done: one still at work makes the answer no (#652).
    for _ in range(2):
        assert await anyio.to_thread.run_sync(ended.acquire, True, 10)
    assert await harness.reloader.reload() is True
    assert harness.health.messages() == []


def test_settled_is_false_while_a_loaded_runtime_is_not_served(harness: Harness) -> None:
    assert harness.reloader.settled() is True
    harness.reloader._ready = harness.reloader.runtime
    assert harness.reloader.settled() is False


@pytest.mark.anyio
async def test_settled_is_false_when_a_file_changed_after_the_reload(harness: Harness) -> None:
    harness.write({"server": {"log_level": "error"}})
    assert await harness.reloader.reload() is True
    harness.write({"server": {"log_level": "warning"}})
    assert harness.reloader.settled() is False


def test_settled_does_not_wait_for_a_worker_thread(harness: Harness) -> None:
    with harness.reloader._busy:
        assert harness.reloader.settled() is False


@pytest.mark.anyio
async def test_a_timeout_does_not_look_at_files_on_the_loop(harness: Harness) -> None:
    import threading

    release = threading.Event()
    original = harness.reloader._load
    harness.reloader._load = lambda: (release.wait(10), original())[1]
    looked: list[int] = []

    def watch() -> list[Path]:
        looked.append(threading.get_ident())
        return []

    harness.reloader._watch = watch
    harness.write({"server": {"log_level": "error"}})
    with pytest.raises(TimeoutError):
        await harness.reloader.reload(timeout=0.3)
    release.set()
    assert threading.get_ident() not in looked  # the loop's own thread, which a slow disk holds
    assert "applied as soon as it can be" in harness.health.messages()[0].message


# --- a file written while it is loaded (#445) --------------------------------------------------


def test_a_config_finished_while_it_was_read_is_read_again(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    (harness.data_dir / "config.yaml").write_text("")  # emptied, not written yet
    load = harness.reloader._load

    def finished_meanwhile() -> Runtime:
        runtime = load()
        monkeypatch.setattr(harness.reloader, "_load", load)
        harness.write({"server": {"log_level": "debug"}})
        return runtime

    monkeypatch.setattr(harness.reloader, "_load", finished_meanwhile)
    assert harness.reloader.check() is False
    assert harness.applied == []  # what was read halfway is not served
    assert harness.reloader.settled() is False
    assert harness.reloader.check() is True
    assert [r.config.server.log_level for r in harness.applied] == ["debug"]
    assert harness.reloader.settled() is True
    assert harness.reloader.check() is False


def test_a_credential_file_written_while_it_was_read_is_read_again(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness.write({"server": {"log_level": "warning"}})
    load, path = harness.reloader._load, harness.data_dir / CREDENTIAL_FILE

    def written_meanwhile() -> Runtime:
        runtime = load()
        monkeypatch.setattr(harness.reloader, "_load", load)
        path.write_text(path.read_text() + "\n")
        return runtime

    monkeypatch.setattr(harness.reloader, "_load", written_meanwhile)
    assert harness.reloader.check() is False
    assert harness.applied == []
    assert harness.reloader.check() is True
    assert [r.config.server.log_level for r in harness.applied] == ["warning"]


def test_a_config_that_was_whole_when_read_is_read_once(harness: Harness) -> None:
    loads: list[int] = []
    load = harness.reloader._load

    def counted() -> Runtime:
        loads.append(1)
        return load()

    harness.reloader._load = counted
    harness.write({"server": {"log_level": "debug"}})
    assert [harness.reloader.check() for _ in range(3)] == [True, False, False]
    assert len(loads) == 1

"""The MCParr installed on disk against the running one: ``stack_health`` says when they differ,
and an install it can't read never fails it or warns (#315). The server process says so in its
health messages too (#319)."""

from __future__ import annotations

import os
import threading
from collections.abc import Callable
from importlib.metadata import PackageNotFoundError
from pathlib import Path
from typing import cast

import anyio
import pytest

import mcparr
from mcparr import cli, files, installed
from mcparr.health import Health, HealthMessage, Severity
from mcparr.installed import INSTALL_FOLDER, installed_version
from mcparr.safety.redact import HeldSecrets, holding
from mcparr.tools import stack
from mcparr.tools.registry import ToolContext
from mcparr.tools.stack import (
    INSTALL_HEALTH_KEY,
    HealthInput,
    StackHealth,
    StackSources,
    check_install,
    stack_health_tool,
)

pytestmark = pytest.mark.anyio

RUNNING = mcparr.__version__
NEWER = "99.0.1"


def dist_info(folder: Path, version: str, metadata: str | None = None) -> Path:
    path = folder / f"mcparr-{version}.dist-info"
    path.mkdir()
    if metadata is None:
        # A Version line in the description, after the headers, is not the version.
        metadata = (
            f"Metadata-Version: 2.4\nName: mcparr\nVersion: {version}\nSummary: fake\n\n"
            "Version: 0.0.0\n"
        )
    (path / "METADATA").write_text(metadata, encoding="utf-8")
    return path


def test_reads_the_version_from_the_one_dist_info(tmp_path: Path) -> None:
    dist_info(tmp_path, NEWER)
    (tmp_path / "other_pkg-1.0.dist-info").mkdir()
    (tmp_path / "mcparr").mkdir()
    (tmp_path / "mcparr_extra-1.0.dist-info").mkdir()
    assert installed_version(tmp_path) == NEWER


def test_reads_again_on_each_call(tmp_path: Path) -> None:
    old = dist_info(tmp_path, "0.4.1")
    assert installed_version(tmp_path) == "0.4.1"
    (old / "METADATA").unlink()
    old.rmdir()
    dist_info(tmp_path, "0.4.2")
    assert installed_version(tmp_path) == "0.4.2"


@pytest.mark.parametrize(
    "metadata",
    [
        "Metadata-Version: 2.4\nName: mcparr\nversion: 1.2.3\n",
        "Metadata-Version: 2.4\nSummary: a\n Version: 9.9.9\n\tVersion: 9.9.8\nVersion: 1.2.3\n",
    ],
    ids=["lowercase", "after-continuations"],
)
def test_reads_the_version_header(tmp_path: Path, metadata: str) -> None:
    dist_info(tmp_path, "1.2.3", metadata)
    assert installed_version(tmp_path) == "1.2.3"


@pytest.mark.parametrize(
    "metadata",
    [
        "Metadata-Version: 2.4\nName: mcparr\n",
        "Metadata-Version: 2.4\nName: mcparr\n\nVersion: 1.2.3\n",
        "",
    ],
)
def test_no_version_header_reads_as_none(tmp_path: Path, metadata: str) -> None:
    dist_info(tmp_path, "1.2.3", metadata)
    assert installed_version(tmp_path) is None


def test_none_or_two_installs_read_as_none(tmp_path: Path) -> None:
    assert installed_version(tmp_path) is None
    dist_info(tmp_path, "0.4.1")
    dist_info(tmp_path, "0.4.2")
    assert installed_version(tmp_path) is None


def test_an_unreadable_install_reads_as_none(tmp_path: Path) -> None:
    (tmp_path / "mcparr-1.0.dist-info").mkdir()
    assert installed_version(tmp_path) is None
    (tmp_path / "mcparr-1.0.dist-info" / "METADATA").mkdir()
    assert installed_version(tmp_path) is None
    assert installed_version(tmp_path / "missing") is None


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes here")
def test_a_pipe_in_place_of_metadata_reads_as_none_without_blocking(tmp_path: Path) -> None:
    folder = tmp_path / "mcparr-1.0.dist-info"
    folder.mkdir()
    os.mkfifo(folder / "METADATA")
    results: list[str | None] = []
    reader = threading.Thread(target=lambda: results.append(installed_version(tmp_path)))
    reader.daemon = True  # a read that blocks must not hold the test run open
    reader.start()
    reader.join(5)
    assert results == [None]
    # A pipe that holds a version is refused all the same: only a regular file is read.
    held = os.open(folder / "METADATA", os.O_RDWR | os.O_NONBLOCK)
    try:
        os.write(held, b"Version: 9.9.9\n")
        assert installed_version(tmp_path) is None
    finally:
        os.close(held)


@pytest.mark.skipif(
    not hasattr(os, "mkfifo") or not Path("/dev/fd").is_dir(), reason="no named pipes or /dev/fd"
)
def test_a_refused_metadata_leaves_no_file_open(tmp_path: Path) -> None:
    folder = tmp_path / "mcparr-1.0.dist-info"
    folder.mkdir()
    os.mkfifo(folder / "METADATA")
    before = len(os.listdir("/dev/fd"))
    assert installed_version(tmp_path) is None
    (folder / "METADATA").unlink()
    (folder / "METADATA").mkdir()
    assert installed_version(tmp_path) is None
    assert len(os.listdir("/dev/fd")) == before


def test_no_install_folder_reads_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dist_info(tmp_path, NEWER)
    monkeypatch.chdir(tmp_path)
    assert installed_version(None) is None


def test_a_process_without_metadata_has_no_install_folder(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(name: str) -> None:
        raise PackageNotFoundError(name)

    monkeypatch.setattr(installed, "distribution", missing)
    assert installed._install_folder() is None


def test_this_install_reads_as_the_running_version() -> None:
    assert INSTALL_FOLDER is not None
    assert installed_version() == RUNNING


async def health(
    read: Callable[[], str | None], messages: Callable[[], list[HealthMessage]] = list
) -> StackHealth:
    sources = StackSources(instances=tuple, kinds={}, messages=messages, installed_version=read)
    spec = stack_health_tool(sources)
    result = await spec.run(cast(ToolContext, object()), HealthInput())
    assert isinstance(result, StackHealth)
    return result


async def test_a_newer_install_is_a_warning() -> None:
    result = await health(lambda: NEWER)
    assert result.mcparr_version == RUNNING
    assert result.installed_version == NEWER
    warning = (
        f"MCParr {RUNNING} is running, but {NEWER} is installed: restart MCParr, or reconnect the "
        "MCP client that started it"
    )
    assert [(m.severity, m.message) for m in result.messages] == [("warning", warning)]
    assert f"warning: {warning}" in result.text()


async def test_the_warning_comes_before_other_messages() -> None:
    other = HealthMessage("config", Severity.ERROR, "config.yaml could not be read")
    result = await health(lambda: NEWER, lambda: [other])
    assert [m.severity for m in result.messages] == ["warning", "error"]
    assert result.messages[0].message.startswith(f"MCParr {RUNNING} is running")


async def test_a_health_message_that_holds_a_credential_is_masked_as_any_text_is() -> None:
    held = HealthMessage("config", Severity.ERROR, "could not read ZetaPlex\nin config.yaml")
    with holding(HeldSecrets(["zetaplex"])):
        result = await health(lambda: RUNNING, lambda: [held])
    assert [m.message for m in result.messages] == ["could not read [REDACTED]\nin config.yaml"]


async def until_no_read_runs() -> None:
    with anyio.fail_after(5):
        while stack._install_read.locked():
            await anyio.sleep(0.01)


class InstallDeadline:
    """Gives the installed-version read a deadline that comes only when the test says so.

    ``stack._installed`` gives up through ``anyio.move_on_after``. A real short deadline can pass
    before a slow runner has started the worker thread, so the read never begins. Here that scope
    has no timer; ``expire_once`` runs it out after the hung read has signalled that it started.
    """

    SENTINEL = 7.123  # a delay no other deadline uses, so only the install read matches

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.scopes: list[anyio.CancelScope] = []
        real = anyio.move_on_after
        monkeypatch.setattr(stack, "INSTALL_READ_SECONDS", self.SENTINEL)

        def move_on_after(delay: float | None, shield: bool = False) -> anyio.CancelScope:
            if delay != self.SENTINEL or shield:
                return real(delay, shield=shield)
            scope = anyio.CancelScope(shield=shield)
            self.scopes.append(scope)
            return scope

        monkeypatch.setattr(anyio, "move_on_after", move_on_after)

    async def expire_once(self, before: int, started: Callable[[], bool]) -> None:
        """Run out the deadline of the read made after ``before`` scopes, once it has begun
        (bounded). Pass ``len(scopes)`` as taken before the read is awaited."""
        with anyio.fail_after(10):
            while len(self.scopes) == before or not started():
                await anyio.sleep(0.005)
        self.scopes[before].deadline = anyio.current_time()


@pytest.fixture
def deadline(monkeypatch: pytest.MonkeyPatch) -> InstallDeadline:
    return InstallDeadline(monkeypatch)


async def test_a_read_that_hangs_is_given_up(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(stack, "INSTALL_READ_SECONDS", 0.1)
    release = threading.Event()

    def hangs() -> str | None:
        release.wait(10)
        return NEWER

    try:
        with anyio.fail_after(5):
            result = await health(hangs)
    finally:
        release.set()
        await until_no_read_runs()
    assert result.installed_version is None
    assert result.messages == []


async def test_a_hung_read_holds_one_file_read_at_most(deadline: InstallDeadline) -> None:
    release = threading.Event()
    started: list[int] = []

    def hangs() -> str | None:
        started.append(1)
        release.wait(10)
        return NEWER

    free: list[bool] = []
    try:
        with anyio.fail_after(5):
            async with anyio.create_task_group() as group:
                group.start_soon(deadline.expire_once, len(deadline.scopes), lambda: started == [1])
                first = await health(hangs)
            second = await health(hangs)
        free = [files._reads.acquire(blocking=False) for _ in range(files.FILE_READS_AT_ONCE)]
    finally:
        for _ in range(sum(free)):
            files._reads.release()
        release.set()
        await until_no_read_runs()
    assert (first.installed_version, second.installed_version) == (None, None)
    assert started == [1]
    assert free.count(True) == files.FILE_READS_AT_ONCE - 1
    # Once the hung read ends, the next call reads again.
    assert (await health(lambda: NEWER)).installed_version == NEWER


async def test_a_read_that_never_starts_frees_the_flag() -> None:
    taken = [files._reads.acquire(blocking=False) for _ in range(files.FILE_READS_AT_ONCE)]
    try:
        assert all(taken)
        assert (await health(lambda: NEWER)).installed_version is None
    finally:
        for _ in range(sum(taken)):
            files._reads.release()
    assert (await health(lambda: NEWER)).installed_version == NEWER


async def test_a_read_that_fails_is_logged_without_a_traceback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def refused() -> str | None:
        raise PermissionError("denied")

    with caplog.at_level("WARNING", logger="mcparr.tools.stack"):
        result = await health(refused)
    assert result.installed_version is None
    [record] = caplog.records
    assert (record.levelname, record.exc_info) == ("WARNING", None)
    assert "PermissionError" in record.getMessage()
    assert (await health(lambda: NEWER)).installed_version == NEWER


async def test_the_same_version_gives_no_warning() -> None:
    result = await health(lambda: RUNNING)
    assert result.installed_version == RUNNING
    assert result.messages == []


def fails() -> str | None:
    raise RuntimeError("disk on fire")


@pytest.mark.parametrize(
    "read",
    [lambda: None, lambda: "<script>alert(1)</script>", lambda: "", lambda: "1" * 41, fails],
    ids=["unreadable", "markup", "empty", "too-long", "raises"],
)
async def test_an_unknown_install_gives_no_warning_and_never_fails(
    read: Callable[[], str | None], caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("WARNING", logger="mcparr.tools.stack"):
        result = await health(read)
    assert result.mcparr_version == RUNNING
    assert result.installed_version is None
    assert result.messages == []
    logged = [(r.levelname, r.getMessage(), r.exc_info is not None) for r in caplog.records]
    if read is fails:
        assert logged == [("ERROR", "reading the installed MCParr version failed", True)]
    else:
        assert logged == []


async def test_a_thread_that_starts_after_the_caller_gave_up_reads_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The worker thread starts only after the call has given up and freed the flag, and another
    # call holds it by then: the late thread must not read, nor free that other call's hold.
    monkeypatch.setattr(stack, "INSTALL_READ_SECONDS", 0.05)
    go = threading.Event()
    outcome: list[object] = []

    async def late(fn: Callable[[], str | None]) -> str | None:
        def body() -> None:
            go.wait(5)
            try:
                outcome.append(fn())
            except BaseException as error:  # noqa: BLE001 - recorded for the assertion below
                outcome.append(error)

        threading.Thread(target=body, daemon=True).start()
        await anyio.sleep_forever()
        raise AssertionError

    monkeypatch.setattr(stack, "read_in_thread", late)
    calls: list[int] = []

    def read() -> str | None:
        calls.append(1)
        return NEWER

    assert await stack._installed(read) is None
    assert not stack._install_read.locked()
    assert stack._install_read.acquire(blocking=False)
    try:
        go.set()
        with anyio.fail_after(5):
            while not outcome:
                await anyio.sleep(0.01)
        assert outcome == [None]
        assert calls == []
        assert stack._install_read.locked()
    finally:
        stack._install_read.release()


STALE = (
    f"MCParr {RUNNING} is running, but {NEWER} is installed: restart MCParr, or reconnect the MCP "
    "client that started it"
)


def install_messages(held: Health) -> list[tuple[str, str]]:
    return [(m.severity.value, m.message) for m in held.messages() if m.key == INSTALL_HEALTH_KEY]


async def test_a_newer_install_sets_the_health_message() -> None:
    held = Health()
    await check_install(held, lambda: NEWER)
    assert install_messages(held) == [("warning", STALE)]
    # Worded as stack_health words it.
    assert [m.message for m in (await health(lambda: NEWER)).messages] == [STALE]


async def test_a_matching_install_clears_the_health_message() -> None:
    held = Health()
    await check_install(held, lambda: NEWER)
    await check_install(held, lambda: RUNNING)
    assert held.messages() == []


@pytest.mark.parametrize(
    "read",
    [lambda: None, lambda: "<script>alert(1)</script>", lambda: "", lambda: "1" * 41, fails],
    ids=["unreadable", "markup", "empty", "too-long", "raises"],
)
async def test_an_unknown_install_clears_the_health_message_and_never_warns(
    read: Callable[[], str | None],
) -> None:
    held = Health()
    other = ("config", Severity.ERROR, "config.yaml could not be read")
    held.set(*other)
    await check_install(held, lambda: NEWER)
    await check_install(held, read)
    assert [(m.key, m.severity, m.message) for m in held.messages()] == [other]
    await check_install(held, read)
    assert install_messages(held) == []


async def test_a_hung_read_clears_the_message_without_holding_the_event_loop(
    deadline: InstallDeadline,
) -> None:
    held = Health()
    await check_install(held, lambda: NEWER)
    assert len(install_messages(held)) == 1
    release = threading.Event()
    readers: list[int] = []

    def hangs() -> str | None:
        readers.append(threading.get_ident())
        release.wait(10)
        return NEWER

    try:
        async with anyio.create_task_group() as group:
            group.start_soon(deadline.expire_once, len(deadline.scopes), lambda: bool(readers))
            await check_install(held, hangs)
            assert stack._install_read.locked()  # it came back while the read still hangs
    finally:
        release.set()
        await until_no_read_runs()
    assert threading.get_ident() not in readers  # the loop's own thread
    assert held.messages() == []


async def test_the_check_and_stack_health_never_read_at_once(deadline: InstallDeadline) -> None:
    held = Health()
    await check_install(held, lambda: NEWER)
    started: list[str] = []

    def hangs_for(name: str, release: threading.Event) -> Callable[[], str | None]:
        def read() -> str | None:
            started.append(name)
            release.wait(10)
            return RUNNING

        return read

    # stack_health's read hangs and is abandoned, still running: the check makes none meanwhile,
    # and the message it last set stands, shown once.
    first = threading.Event()
    free: list[bool] = []
    try:
        with anyio.fail_after(5):
            async with anyio.create_task_group() as group:
                group.start_soon(
                    deadline.expire_once, len(deadline.scopes), lambda: started == ["tool"]
                )
                await health(hangs_for("tool", first))
            await check_install(held, hangs_for("check", first))
            during = await health(hangs_for("tool", first), held.messages)
        free = [files._reads.acquire(blocking=False) for _ in range(files.FILE_READS_AT_ONCE)]
    finally:
        for _ in range(sum(free)):
            files._reads.release()
        first.set()
        await until_no_read_runs()
    assert started == ["tool"]
    assert free.count(True) == files.FILE_READS_AT_ONCE - 1
    assert install_messages(held) == [("warning", STALE)]
    assert during.installed_version is None
    assert [(m.severity, m.message) for m in during.messages] == [("warning", STALE)]

    # The check's read hangs, which is unknown and clears the message: stack_health makes none.
    second = threading.Event()
    try:
        with anyio.fail_after(5):
            async with anyio.create_task_group() as group:
                group.start_soon(
                    deadline.expire_once, len(deadline.scopes), lambda: started == ["tool", "check"]
                )
                await check_install(held, hangs_for("check", second))
            after = await health(hangs_for("tool", second), held.messages)
    finally:
        second.set()
        await until_no_read_runs()
    assert started == ["tool", "check"]
    assert (after.installed_version, after.messages) == (None, [])
    assert held.messages() == []


async def test_stack_health_says_what_its_own_read_finds() -> None:
    held = Health()
    held.set("config", Severity.ERROR, "config.yaml could not be read")
    await check_install(held, lambda: NEWER)
    stale = await health(lambda: NEWER, held.messages)
    assert [(m.severity, m.message) for m in stale.messages] == [
        ("warning", STALE),
        ("error", "config.yaml could not be read"),
    ]
    for read in (lambda: RUNNING, lambda: None):
        result = await health(read, held.messages)
        assert [m.message for m in result.messages] == ["config.yaml could not be read"]


async def test_the_server_checks_again_at_its_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "INSTALL_CHECK_SECONDS", 0.01)
    versions = iter([NEWER, RUNNING])
    seen: list[list[str]] = []
    held = Health()

    with anyio.fail_after(5), anyio.CancelScope() as scope:

        async def check(health: Health) -> None:
            await check_install(health, lambda: next(versions))
            seen.append([m.key for m in health.messages()])
            if len(seen) == 2:
                scope.cancel()

        monkeypatch.setattr(cli, "check_install", check)
        await cli._check_install_forever(held)
    assert seen == [[INSTALL_HEALTH_KEY], []]


async def test_a_check_that_fails_leaves_the_loop_running(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(cli, "INSTALL_CHECK_SECONDS", 0.01)
    calls: list[int] = []
    held = Health()

    with anyio.fail_after(5), anyio.CancelScope() as scope:

        async def check(health: Health) -> None:
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("disk on fire")
            await check_install(health, lambda: NEWER)
            scope.cancel()

        monkeypatch.setattr(cli, "check_install", check)
        with caplog.at_level("ERROR", logger="mcparr.cli"):
            await cli._check_install_forever(held)
    assert len(calls) == 2
    assert install_messages(held) == [("warning", STALE)]
    [record] = caplog.records
    assert record.getMessage() == "the installed MCParr version was not checked"
    assert record.exc_info is not None


async def test_information_is_left_to_the_web_interface() -> None:
    held = HealthMessage("writes:lease", Severity.INFO, "another server makes the changes")
    warned = HealthMessage("tool:x", Severity.WARNING, "a warning")
    result = await health(lambda: RUNNING, lambda: [held, warned])
    assert [m.message for m in result.messages] == ["a warning"]
    assert "another server" not in result.text()

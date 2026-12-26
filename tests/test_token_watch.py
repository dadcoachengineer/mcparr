"""The tokens in force are read apart from the configuration (#464): a revoke takes effect at once
and no fault in another file can keep a revoked token alive."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

import anyio
import pytest
from test_http import Harness
from test_http_tokens import DAY, T0, Setup, _until, setup

from mcparr import cli
from mcparr.credentials import CREDENTIAL_FILE
from mcparr.db import Database
from mcparr.health import Health, Severity
from mcparr.token_watch import TokenWatch
from mcparr.tokens import (
    UseClock,
    current_tokens,
    default_only,
    make_token,
    replace_default,
    revoke_token,
)

pytestmark = pytest.mark.anyio

# The fixture of test_http_tokens, used here by name.
_FIXTURES = (setup,)


def broken_tokens_file(data_dir: Path) -> None:
    path = data_dir / "tokens.json"
    path.write_text("not json")
    path.chmod(0o600)


# --- a revoke is in force at once, and no other file can hold it back -----------------------------


async def test_a_revoked_token_is_refused_at_once_with_no_reload_of_anything(setup: Setup) -> None:
    value = setup.make("laptop")
    assert (await setup.initialize(value)).status_code == 200
    revoke_token(setup.data_dir, "laptop")
    # The runtime of the configuration was not reloaded: only the files changed.
    assert (await setup.initialize(value)).status_code == 401


async def test_a_broken_config_yaml_does_not_keep_a_revoked_token_alive(setup: Setup) -> None:
    value = setup.make("laptop")
    assert (await setup.initialize(value)).status_code == 200
    (setup.data_dir / "config.yaml").write_text("server: [this is not valid")
    revoke_token(setup.data_dir, "laptop")
    assert (await setup.initialize(value)).status_code == 401


async def test_a_revoked_default_is_refused_at_once(setup: Setup) -> None:
    value = replace_default(setup.data_dir)
    assert (await setup.initialize(value)).status_code == 200
    revoke_token(setup.data_dir, "default")
    assert (await setup.initialize(value)).status_code == 401


async def test_a_replaced_default_is_refused_at_once_and_the_new_one_is_let_in(
    setup: Setup,
) -> None:
    old = replace_default(setup.data_dir)
    assert (await setup.initialize(old)).status_code == 200
    new = replace_default(setup.data_dir)
    assert (await setup.initialize(old)).status_code == 401
    assert (await setup.initialize(new)).status_code == 200


async def test_a_token_made_while_the_server_runs_is_let_in_at_once(setup: Setup) -> None:
    value = make_token(setup.data_dir, "laptop", now=T0)
    assert (await setup.initialize(value)).status_code == 200


async def test_the_polling_finds_a_change_that_the_metadata_did_not_show(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Same size, same modification time and same inode: only the content differs.
    from mcparr import token_watch

    Harness(tmp_path, {}, token=True)
    value = make_token(tmp_path, "laptop", now=T0)
    watch = TokenWatch(tmp_path)
    assert [t.name for t in watch.current.tokens] == ["default", "laptop"]
    path = tmp_path / "tokens.json"
    info = path.stat()
    path.write_bytes(path.read_bytes().replace(b"laptop", b"lapto2"))
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
    assert path.stat().st_ino == info.st_ino
    assert [t.name for t in watch.current.tokens] == ["default", "laptop"]
    monkeypatch.setattr(token_watch, "POLL_SECONDS", 0.02)
    async with anyio.create_task_group() as group:
        group.start_soon(watch.run)
        with anyio.fail_after(10):
            while [t.name for t in watch.current.tokens] != ["default", "lapto2"]:
                await anyio.sleep(0.02)
        group.cancel_scope.cancel()
    assert watch.current.match(value, T0).token is not None


# --- a tokens.json that cannot be used --------------------------------------------------------


async def test_a_token_file_that_breaks_later_refuses_named_tokens_and_keeps_default(
    setup: Setup,
) -> None:
    default = replace_default(setup.data_dir)
    named = setup.make("laptop")
    assert (await setup.initialize(named)).status_code == 200
    broken_tokens_file(setup.data_dir)
    assert (await setup.initialize(named)).status_code == 401
    assert (await setup.initialize(default)).status_code == 200
    # Repaired by taking the broken file away: the revoked and the made are as the file says.
    (setup.data_dir / "tokens.json").unlink()
    assert (await setup.initialize(named)).status_code == 401
    assert (await setup.initialize(default)).status_code == 200


async def test_the_server_starts_with_a_damaged_token_file_and_default_alone(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    harness = Harness(tmp_path, {"http_transport": {"enabled": True}}, token=True)
    broken_tokens_file(tmp_path)
    watch = TokenWatch(tmp_path)
    assert [t.name for t in watch.current.tokens] == ["default"]
    assert watch.problem is not None
    assert "tokens.json" in watch.problem
    assert "mcparr token make NAME" in watch.problem
    assert harness.token is not None
    assert harness.token not in watch.problem


def test_the_health_message_for_a_damaged_file_names_the_file_and_the_way_out_and_no_token(
    tmp_path: Path,
) -> None:
    from test_http import load

    harness = Harness(tmp_path, {"http_transport": {"enabled": True}}, token=True)
    make_token(tmp_path, "work-desktop")
    broken_tokens_file(tmp_path)
    health = Health()
    cli.transport_health(load(tmp_path), health, TokenWatch(tmp_path), T0)
    [message] = [m for m in health.messages() if m.key == cli.HTTP_FILES_KEY]
    assert message.severity == Severity.ERROR
    assert "tokens.json" in message.message
    assert "mcparr token make NAME" in message.message
    assert harness.token is not None
    for secret in (harness.token, "work-desktop"):
        assert secret not in message.message
    # Mended: the message goes.
    (tmp_path / "tokens.json").unlink()
    cli.transport_health(load(tmp_path), health, TokenWatch(tmp_path), T0)
    assert cli.HTTP_FILES_KEY not in {m.key for m in health.messages()}


def test_mcparr_check_says_a_damaged_token_file_is_an_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    Harness(tmp_path, {}, token=True)
    assert cli.main(["check", "--data-dir", str(tmp_path)], env={}) == 0
    broken_tokens_file(tmp_path)
    assert cli.main(["check", "--data-dir", str(tmp_path)], env={}) == 2
    err = capsys.readouterr().err
    assert "tokens.json cannot be used" in err
    assert "mcparr token make NAME" in err


def test_the_watch_reads_a_credential_file_it_cannot_and_keeps_the_default_last_read(
    tmp_path: Path,
) -> None:
    Harness(tmp_path, {"http_transport": {"enabled": True}}, token=True)
    watch = TokenWatch(tmp_path)
    assert [t.name for t in watch.current.tokens] == ["default"]
    (tmp_path / CREDENTIAL_FILE).write_text("{not json")
    watch.refresh()
    assert [t.name for t in watch.current.tokens] == ["default"]
    assert watch.problem is not None
    assert "credential file cannot be read" in watch.problem


def test_the_default_alone_is_what_a_damaged_file_leaves() -> None:
    assert default_only(None).tokens == ()
    assert [t.name for t in default_only("a" * 64).tokens] == ["default"]


# --- the prune keeps what is listed ---------------------------------------------------------------


def test_the_prune_keeps_the_use_of_each_listed_token_and_drops_the_rest(tmp_path: Path) -> None:
    Harness(tmp_path, {}, token=True)
    value = make_token(tmp_path, "laptop")
    assert value
    ids = {t.name: t.id for t in current_tokens(tmp_path).tokens}
    db = Database(tmp_path / "mcparr.db")
    db.touch_tokens({ids["default"]: 1.0, ids["laptop"]: 2.0, "gone0000": 3.0})
    assert cli.prune_token_use(db, TokenWatch(tmp_path)) == 1
    assert set(db.token_last_used()) == {ids["default"], ids["laptop"]}


def test_the_prune_forgets_nothing_while_the_token_file_cannot_be_used(tmp_path: Path) -> None:
    Harness(tmp_path, {}, token=True)
    make_token(tmp_path, "laptop")
    ids = {t.name: t.id for t in current_tokens(tmp_path).tokens}
    db = Database(tmp_path / "mcparr.db")
    db.touch_tokens({ids["laptop"]: 2.0})
    broken_tokens_file(tmp_path)
    assert cli.prune_token_use(db, TokenWatch(tmp_path)) == 0
    assert set(db.token_last_used()) == {ids["laptop"]}


# --- no token is usable ------------------------------------------------------------------------


def test_health_says_so_when_no_token_can_be_used(tmp_path: Path) -> None:
    from test_http import load

    Setup(tmp_path)
    health = Health()
    cli.transport_health(load(tmp_path), health, TokenWatch(tmp_path), T0)
    [none] = [m for m in health.messages() if m.key == cli.HTTP_HEALTH_KEY]
    assert none.severity == Severity.ERROR
    assert "has no bearer token," in none.message
    make_token(tmp_path, "old-phone", T0 + 10, now=T0)
    cli.transport_health(load(tmp_path), health, TokenWatch(tmp_path), T0 + DAY)
    [expired] = [m for m in health.messages() if m.key == cli.HTTP_HEALTH_KEY]
    assert "no bearer token that has not expired" in expired.message
    assert "old-phone" not in expired.message


# --- last use ----------------------------------------------------------------------------------


def test_a_clock_set_back_does_not_stop_the_writes_of_last_use() -> None:
    use = UseClock(60.0)
    assert use.due("a", 1000.0)
    assert not use.due("a", 1030.0)
    # The clock jumped back an hour: the time shown is earlier than the last write.
    assert use.due("a", 1030.0 - 3600.0)
    assert not use.due("a", 1030.0 - 3600.0 + 10)


async def test_one_write_of_last_use_waits_at_a_time_whatever_the_number_of_tokens(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    values = [setup.make(f"t{n}") for n in range(8)]
    gate = anyio.Event()
    calls: list[Mapping[str, float]] = []
    real = setup.db.touch_tokens
    running = 0
    most = 0

    def slow(uses: Mapping[str, float]) -> None:
        nonlocal running, most
        running += 1
        most = max(most, running)
        calls.append(dict(uses))
        while not gate.is_set():
            os.sched_yield()
        real(uses)
        running -= 1

    monkeypatch.setattr(setup.db, "touch_tokens", slow)
    for value in values:
        assert (await setup.initialize(value)).status_code == 200
    await _until(lambda: len(calls) == 1)
    assert running == 1
    gate.set()
    await _until(lambda: sum(len(c) for c in calls) == 8 and running == 0)
    assert most == 1
    assert len(calls) <= 2

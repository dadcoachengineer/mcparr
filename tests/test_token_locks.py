"""The one lock of every writer of the credential file and ``tokens.json``, and the watch that
brings a change in (#464). Each test stops one writer between its read and its write, or holds the
lock, and checks that the other writer's change is kept. A writer without the lock loses it."""

from __future__ import annotations

import dataclasses
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import anyio
import pytest
from test_http import load
from test_web_instances import SECRET, Site, arr, revision

from mcparr import cli
from mcparr.credentials import (
    CREDENTIAL_FILE,
    credential_lock,
    open_credential_file,
    prune_retired,
    read_credential_file,
    save_credential_file,
)
from mcparr.db import Database
from mcparr.health import Health
from mcparr.token_watch import TokenWatch
from mcparr.tokens import TOKENS_FILE, make_token, rename_token, replace_default, revoke_token
from mcparr.web import api

pytestmark = pytest.mark.anyio


def held_while(data_dir: Path, work: Callable[[], object]) -> tuple[bool, threading.Thread]:
    """Run ``work`` in another thread while this one is inside a writer, and say whether the
    thread is still waiting after 0.3 s: it is, if the writer holds the lock."""
    thread = threading.Thread(target=work)
    thread.start()
    thread.join(0.3)
    return thread.is_alive(), thread


def stored_elsewhere(data_dir: Path) -> None:
    with credential_lock(data_dir):
        current = open_credential_file(data_dir, create=False)
        save_credential_file(
            data_dir,
            dataclasses.replace(current, stored={"other": {"api_key": "fake-api-key-0000"}}),
        )


# --- the web interface's save --------------------------------------------------------------------


async def test_a_web_save_stopped_between_its_read_and_its_write_does_not_undo_a_revoke(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = Site(tmp_path)
    replace_default(site.data_dir)
    read = api._carrying_token
    waiting: list[bool] = []

    def stopped(state: api.WebState, credentials: Any) -> Any:
        carried = read(state, credentials)
        # Between the read of the hash and the write that carries it.
        alive, thread = held_while(site.data_dir, lambda: revoke_token(site.data_dir, "default"))
        waiting.append(alive)
        monkeypatch.setattr(api, "_carrying_token", read)
        threads.append(thread)
        return carried

    threads: list[threading.Thread] = []
    monkeypatch.setattr(api, "_carrying_token", stopped)
    async with site.client() as c:
        saved = await c.post(
            "/api/v1/instances", json={"revision": await revision(c), "instance": arr()}
        )
    assert saved.status_code == 201, saved.text
    for thread in threads:
        thread.join(5)
    assert waiting == [True]
    credentials = read_credential_file(site.data_dir / CREDENTIAL_FILE)
    assert credentials.stored == {"main": {"api_key": SECRET}}
    assert credentials.mcp_token_sha256 is None


async def test_a_web_revoke_of_default_keeps_a_change_made_while_it_was_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcparr import tokens as tokens_module

    site = Site(tmp_path)
    replace_default(site.data_dir)
    read = tokens_module._read_entries
    waiting: list[bool] = []
    threads: list[threading.Thread] = []

    def stopped(data_dir: Path) -> Any:
        entries = read(data_dir)
        monkeypatch.setattr(tokens_module, "_read_entries", read)  # only the first read
        # Between the revoke's read of the files and its write.
        alive, thread = held_while(data_dir, lambda: stored_elsewhere(data_dir))
        waiting.append(alive)
        threads.append(thread)
        return entries

    async with site.client() as c:
        current = (await c.get("/api/v1/settings/tokens")).json()["revision"]
        monkeypatch.setattr(tokens_module, "_read_entries", stopped)
        revoked = await c.request(
            "DELETE", "/api/v1/settings/tokens/default", json={"revision": current}
        )
    assert revoked.status_code == 200, revoked.text
    for thread in threads:
        thread.join(5)
    assert waiting == [True]
    credentials = read_credential_file(site.data_dir / CREDENTIAL_FILE)
    assert credentials.stored == {"other": {"api_key": "fake-api-key-0000"}}
    assert credentials.mcp_token_sha256 is None


# --- the command line, and the two functions that write the file ---------------------------------


def test_mcparr_token_waits_for_the_lock_and_keeps_a_change_made_before_it_reads(
    tmp_path: Path,
) -> None:
    open_credential_file(tmp_path, create=True)
    code: list[int] = []
    with credential_lock(tmp_path):
        alive, thread = held_while(tmp_path, lambda: code.append(cli_token(tmp_path)))
        # While this thread holds the lock, a change is written that `mcparr token` must not lose.
        current = open_credential_file(tmp_path, create=False)
        save_credential_file(
            tmp_path,
            dataclasses.replace(current, stored={"other": {"api_key": "fake-api-key-0000"}}),
        )
    thread.join(5)
    assert alive
    assert code == [0]
    credentials = read_credential_file(tmp_path / CREDENTIAL_FILE)
    assert credentials.stored == {"other": {"api_key": "fake-api-key-0000"}}
    assert credentials.mcp_token_sha256 is not None


def cli_token(data_dir: Path) -> int:
    return cli.main(["token", "--data-dir", str(data_dir)], env={})


def test_a_save_of_the_credential_file_waits_for_the_lock(tmp_path: Path) -> None:
    open_credential_file(tmp_path, create=True)
    current = read_credential_file(tmp_path / CREDENTIAL_FILE)
    done: list[str] = []

    def save() -> None:
        save_credential_file(
            tmp_path, dataclasses.replace(current, stored={"x": {"api_key": "fake-api-key-0000"}})
        )
        done.append("saved")

    with credential_lock(tmp_path):
        alive, thread = held_while(tmp_path, save)
        assert alive
        assert done == []
    thread.join(5)
    assert done == ["saved"]


def test_the_prune_of_old_values_waits_for_the_lock(tmp_path: Path) -> None:
    open_credential_file(tmp_path, create=True)
    current = read_credential_file(tmp_path / CREDENTIAL_FILE)
    save_credential_file(
        tmp_path,
        dataclasses.replace(current, retired={"x": {"fake-old-value-0000": 1_800_000_000}}),
    )
    result: list[bool] = []
    with credential_lock(tmp_path):
        alive, thread = held_while(
            tmp_path, lambda: result.append(prune_retired(tmp_path, now=1_900_000_000.0, days=1))
        )
        assert alive
        assert result == []
    thread.join(5)
    assert result == [True]
    assert read_credential_file(tmp_path / CREDENTIAL_FILE).retired == {}


# --- the watch ------------------------------------------------------------------------------------


def test_the_watch_tells_the_server_when_the_tokens_or_the_fault_change(tmp_path: Path) -> None:
    open_credential_file(tmp_path, create=True)
    told: list[str] = []
    watch = TokenWatch(tmp_path, on_change=lambda: told.append("changed"))
    watch.refresh()
    assert told == []  # nothing changed
    make_token(tmp_path, "laptop")
    watch.refresh()
    assert told == ["changed"]
    watch.refresh()
    assert told == ["changed"]
    (tmp_path / TOKENS_FILE).write_text("not json")
    (tmp_path / TOKENS_FILE).chmod(0o600)
    watch.refresh()
    assert told == ["changed", "changed"]


def test_the_server_says_the_token_messages_again_at_once_when_the_tokens_change(
    tmp_path: Path,
) -> None:
    Site(tmp_path)  # a data directory with the files of a started server
    from test_http import Harness

    Harness(tmp_path, {"http_transport": {"enabled": True}}, token=False)
    health = Health()
    watch = TokenWatch(tmp_path)
    cli.keep_token_health_true(watch, lambda: load(tmp_path), health)
    cli.transport_health(load(tmp_path), health, watch)
    assert cli.HTTP_HEALTH_KEY in {m.key for m in health.messages()}
    make_token(tmp_path, "laptop")
    watch.refresh()
    assert cli.HTTP_HEALTH_KEY not in {m.key for m in health.messages()}
    revoke_token(tmp_path, "laptop")
    watch.refresh()
    assert cli.HTTP_HEALTH_KEY in {m.key for m in health.messages()}


def _tokens_file(data_dir: Path) -> Path:
    return data_dir / TOKENS_FILE


def _names(watch: TokenWatch) -> list[str]:
    return [t.name for t in watch.current.tokens]


def test_a_rewrite_with_a_new_inode_but_the_same_size_and_time_is_seen_at_once(
    tmp_path: Path,
) -> None:
    open_credential_file(tmp_path, create=True)
    make_token(tmp_path, "laptop")
    watch = TokenWatch(tmp_path)
    path = _tokens_file(tmp_path)
    before = path.stat()
    fresh = tmp_path / "fresh"
    fresh.write_bytes(path.read_bytes().replace(b"laptop", b"phones"))
    fresh.chmod(0o600)
    os.utime(fresh, ns=(before.st_atime_ns, before.st_mtime_ns))
    os.replace(fresh, path)
    after = path.stat()
    assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)
    assert after.st_ino != before.st_ino
    assert _names(watch) == ["phones"]


def test_a_rewrite_in_place_with_a_new_size_but_the_same_inode_and_time_is_seen_at_once(
    tmp_path: Path,
) -> None:
    open_credential_file(tmp_path, create=True)
    make_token(tmp_path, "laptop")
    watch = TokenWatch(tmp_path)
    path = _tokens_file(tmp_path)
    before = path.stat()
    path.write_bytes(path.read_bytes().replace(b"laptop", b"laptop2"))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = path.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    assert after.st_size != before.st_size
    assert _names(watch) == ["laptop2"]


def test_a_rewrite_in_place_with_a_new_time_but_the_same_inode_and_size_is_seen_at_once(
    tmp_path: Path,
) -> None:
    open_credential_file(tmp_path, create=True)
    make_token(tmp_path, "laptop")
    watch = TokenWatch(tmp_path)
    path = _tokens_file(tmp_path)
    before = path.stat()
    path.write_bytes(path.read_bytes().replace(b"laptop", b"phones"))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 5_000_000_000))
    after = path.stat()
    assert (after.st_ino, after.st_size) == (before.st_ino, before.st_size)
    assert after.st_mtime_ns != before.st_mtime_ns
    assert _names(watch) == ["phones"]


async def test_a_rewrite_in_place_that_changes_none_of_the_three_is_found_by_the_poll(
    tmp_path: Path,
) -> None:
    open_credential_file(tmp_path, create=True)
    make_token(tmp_path, "laptop")
    watch = TokenWatch(tmp_path)
    path = _tokens_file(tmp_path)
    before = path.stat()
    path.write_bytes(path.read_bytes().replace(b"laptop", b"phones"))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = path.stat()
    assert (after.st_ino, after.st_size, after.st_mtime_ns) == (
        before.st_ino,
        before.st_size,
        before.st_mtime_ns,
    )
    # The request's two stat calls see nothing; the 2 second read does.
    assert _names(watch) == ["laptop"]
    async with anyio.create_task_group() as group:
        group.start_soon(watch.run)
        with anyio.fail_after(10):
            while _names(watch) != ["phones"]:
                await anyio.sleep(0.05)
        group.cancel_scope.cancel()


# --- the hourly pass ------------------------------------------------------------------------------


async def test_the_hourly_pass_forgets_the_last_use_of_a_token_that_is_gone(
    tmp_path: Path,
) -> None:
    from test_http import Harness

    Harness(tmp_path, {"http_transport": {"enabled": True}}, token=False)
    db = Database(tmp_path / "mcparr.db")
    make_token(tmp_path, "laptop")
    make_token(tmp_path, "phone")
    watch = TokenWatch(tmp_path)
    ids = {t.name: t.id for t in watch.current.tokens}
    db.touch_tokens({ids["laptop"]: 1.0, ids["phone"]: 2.0, "gone0000": 3.0})
    rename_token(tmp_path, "phone", "tablet")  # a rename keeps the id, so the use stays
    watch.refresh()
    async with anyio.create_task_group() as group:
        group.start_soon(cli._prune_forever, db, tmp_path, lambda: load(tmp_path), watch)
        with anyio.fail_after(20):
            while set(db.token_last_used()) != set(ids.values()):
                await anyio.sleep(0.05)
        group.cancel_scope.cancel()
    assert set(db.token_last_used()) == set(ids.values())


def test_a_prune_stopped_between_its_read_and_its_write_does_not_undo_another_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcparr import credentials

    open_credential_file(tmp_path, create=True)
    current = read_credential_file(tmp_path / CREDENTIAL_FILE)
    save_credential_file(
        tmp_path,
        dataclasses.replace(current, retired={"x": {"fake-old-value-0000": 1_800_000_000}}),
    )
    real = credentials.without_expired
    waiting: list[bool] = []
    threads: list[threading.Thread] = []

    def stopped(*args: Any, **kwargs: Any) -> Any:
        pruned = real(*args, **kwargs)
        alive, thread = held_while(tmp_path, lambda: stored_elsewhere(tmp_path))
        waiting.append(alive)
        threads.append(thread)
        return pruned

    monkeypatch.setattr(credentials, "without_expired", stopped)
    assert prune_retired(tmp_path, now=1_900_000_000.0, days=1) is True
    for thread in threads:
        thread.join(5)
    assert waiting == [True]
    after = read_credential_file(tmp_path / CREDENTIAL_FILE)
    assert after.retired == {}
    assert after.stored == {"other": {"api_key": "fake-api-key-0000"}}

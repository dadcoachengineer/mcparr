"""Passwords, the setup token, the CLI's admin command and rate limits (PRD section 7)."""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

import anyio
import pytest

from mcparr.cli import ADMIN_HEALTH_KEY, _wait_for_admin, admin_setup, main
from mcparr.db import Database
from mcparr.health import Health
from mcparr.web import auth

PASSWORD = "fake-password-0000"


@pytest.mark.parametrize("username", ["admin", "a", "Jo.e_1-2", "x" * 64])
def test_good_usernames(username: str) -> None:
    assert auth.check_username(username) == username


@pytest.mark.parametrize("username", ["", ".admin", "a b", "x" * 65, "ädmin", "a\n", "a/b"])
def test_bad_usernames(username: str) -> None:
    with pytest.raises(auth.AuthError):
        auth.check_username(username)


@pytest.mark.parametrize("password", ["short", "x" * 1025, "fake-pass\n0000", "fake-pass\x7f000"])
def test_bad_passwords(password: str) -> None:
    with pytest.raises(auth.AuthError):
        auth.hash_password(password)


def test_passwords_are_argon2id_and_verify() -> None:
    hashed = auth.hash_password(PASSWORD)
    assert hashed.startswith("$argon2id$")
    assert PASSWORD not in hashed
    assert auth.verify_password(hashed, PASSWORD)
    assert not auth.verify_password(hashed, PASSWORD + "x")
    assert not auth.verify_password(None, PASSWORD)
    assert not auth.verify_password("not a hash", PASSWORD)


def test_only_one_admin(tmp_path: Path) -> None:
    db = Database(tmp_path / "mcparr.db")
    auth.create_admin(db, tmp_path, "admin", PASSWORD)
    with pytest.raises(auth.AuthError, match="already exists"):
        auth.create_admin(db, tmp_path, "other", PASSWORD)
    admin = db.admin()
    assert admin is not None
    assert admin.username == "admin"
    assert PASSWORD not in repr(admin)
    assert auth.login_matches(db, "admin", PASSWORD)
    assert not auth.login_matches(db, "Admin", PASSWORD)


def test_a_new_setup_token_at_each_write(tmp_path: Path) -> None:
    auth.write_setup_token(tmp_path)
    first = (tmp_path / auth.SETUP_TOKEN_FILE).read_text().strip()
    auth.write_setup_token(tmp_path)
    second = (tmp_path / auth.SETUP_TOKEN_FILE).read_text().strip()
    assert first != second
    assert len(second) >= 32
    assert auth.setup_token_matches(tmp_path, second)
    assert auth.setup_token_matches(tmp_path, f"  {second}\n")
    assert not auth.setup_token_matches(tmp_path, first)
    assert not auth.setup_token_matches(tmp_path, "")
    assert [p.name for p in tmp_path.iterdir()] == [auth.SETUP_TOKEN_FILE]


def test_a_symlinked_or_empty_setup_token_matches_nothing(tmp_path: Path) -> None:
    target = tmp_path / "elsewhere"
    target.write_text("known-value\n")
    os.symlink(target, tmp_path / auth.SETUP_TOKEN_FILE)
    assert not auth.setup_token_matches(tmp_path, "known-value")
    (tmp_path / auth.SETUP_TOKEN_FILE).unlink()
    (tmp_path / auth.SETUP_TOKEN_FILE).write_text("\n")
    assert not auth.setup_token_matches(tmp_path, "")


def test_the_rate_limiter_window() -> None:
    limiter = auth.RateLimiter(per_client=2, overall=3, window_seconds=100)
    assert limiter.reserve("a", now=0) == 0
    assert limiter.reserve("a", now=10) == 0
    assert limiter.reserve("a", now=20) == 81  # a is out of attempts until its first expires
    assert limiter.reserve("b", now=20) == 0  # overall: 3 taken
    assert limiter.reserve("b", now=30) == 71  # b has failed, and the overall limit is reached
    assert limiter.reserve("c", now=30) == 0  # c has a clean record, so it gets its attempt
    assert limiter.reserve("a", now=111) == 0  # a's attempts have expired
    limiter.succeeded("c")
    assert limiter.reserve("c", now=112) == 0


def test_a_success_refunds_only_its_own_attempt() -> None:
    # #15: a client sharing an address with the administrator gets no fresh guesses each time the
    # administrator logs in.
    limiter = auth.RateLimiter(per_client=3, overall=30, window_seconds=100)
    assert limiter.reserve("a", now=0) == 0
    assert limiter.reserve("a", now=1) == 0
    assert limiter.reserve("a", now=2) == 0  # this one succeeds
    limiter.succeeded("a")
    assert limiter.reserve("a", now=3) == 0
    assert limiter.reserve("a", now=4) == 97  # the two failures still count
    limiter.succeeded("nobody")  # no attempt to refund: nothing changes
    assert limiter.reserve("b", now=5) == 0
    limiter.succeeded("b")
    limiter.succeeded("b")  # a second refund finds nothing
    for n in range(3):
        assert limiter.reserve("b", now=6 + n) == 0


def test_a_success_also_frees_its_place_in_the_overall_count() -> None:
    limiter = auth.RateLimiter(per_client=10, overall=2, window_seconds=100)
    assert limiter.reserve("admin", now=0) == 0
    limiter.succeeded("admin")
    assert limiter.reserve("b", now=1) == 0
    assert limiter.reserve("b", now=2) == 0  # the administrator's login took no place
    assert limiter.reserve("b", now=3) == 99  # now the overall count is full


# --- the CLI and the server's start -------------------------------------------------------------


def answers(*values: str) -> Callable[[str], str]:
    replies = iter(values)
    return lambda _prompt: next(replies)


def test_admin_create(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    auth.write_setup_token(tmp_path)
    argv = ["admin", "create", "--data-dir", str(tmp_path), "--username", "boss"]
    assert main(argv, env={}, prompt=answers(PASSWORD, PASSWORD)) == 0
    assert "administrator boss created" in capsys.readouterr().out
    assert not (tmp_path / auth.SETUP_TOKEN_FILE).exists()
    assert (tmp_path / "credentials.json").exists()
    db = Database(tmp_path / "mcparr.db")
    assert auth.login_matches(db, "boss", PASSWORD)
    assert main(argv, env={}, prompt=answers(PASSWORD, PASSWORD)) == 1
    assert "already exists" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("argv_extra", "replies", "message"),
    [
        ([], (PASSWORD, PASSWORD + "x"), "do not match"),
        ([], ("short",), "characters long"),
        (["--username", "bad name"], (), "a username is"),
    ],
)
def test_admin_create_refusals(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    argv_extra: list[str],
    replies: tuple[str, ...],
    message: str,
) -> None:
    argv = ["admin", "create", "--data-dir", str(tmp_path), *argv_extra]
    assert main(argv, env={}, prompt=answers(*replies)) == 1
    assert message in capsys.readouterr().err
    assert Database(tmp_path / "mcparr.db").admin() is None


def test_admin_create_interrupted(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    def interrupted(_prompt: str) -> str:
        raise EOFError

    assert main(["admin", "create", "--data-dir", str(tmp_path)], env={}, prompt=interrupted) == 1
    assert "no administrator created" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [["admin"], ["check", "create"], ["admin", "--stdio"]])
def test_admin_needs_create(tmp_path: Path, argv: list[str]) -> None:
    assert main([*argv, "--data-dir", str(tmp_path)], env={}) == 2


def test_the_server_start_writes_a_token_only_without_an_admin(tmp_path: Path) -> None:
    db = Database(tmp_path / "mcparr.db")
    health = Health()
    assert admin_setup(db, tmp_path, health) is False
    assert (tmp_path / auth.SETUP_TOKEN_FILE).exists()
    message = health.messages()[0]
    assert message.key == ADMIN_HEALTH_KEY
    token = (tmp_path / auth.SETUP_TOKEN_FILE).read_text().strip()
    assert token not in message.message
    auth.create_admin(db, tmp_path, "admin", PASSWORD)
    auth.write_setup_token(tmp_path)
    assert admin_setup(db, tmp_path, health) is True
    assert not (tmp_path / auth.SETUP_TOKEN_FILE).exists()
    assert health.messages() == []


@pytest.mark.anyio
async def test_the_server_drops_the_token_when_the_cli_makes_an_admin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("mcparr.cli.ADMIN_POLL_SECONDS", 0.01)
    db = Database(tmp_path / "mcparr.db")
    health = Health()
    admin_setup(db, tmp_path, health)
    with anyio.fail_after(5):
        async with anyio.create_task_group() as group:
            group.start_soon(_wait_for_admin, db, tmp_path, health)
            await anyio.sleep(0.05)
            assert health.messages()
            # Another process creates the administrator; the token file is left behind.
            db.create_admin("admin", auth.hash_password(PASSWORD))
    assert not (tmp_path / auth.SETUP_TOKEN_FILE).exists()
    assert health.messages() == []

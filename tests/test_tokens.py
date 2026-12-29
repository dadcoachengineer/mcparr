"""The bearer tokens (#464): where they are kept, what a crash between two files leaves, names, the
check's comparisons, and what going back to 0.6.1 sees."""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import hmac
import json
import os
import re
import stat
import threading
from pathlib import Path
from typing import Any

import pytest

from mcparr import tokens as tokens_module
from mcparr.credentials import (
    CREDENTIAL_FILE,
    CredentialError,
    credential_lock,
    is_own_file,
    new_mcp_token,
    open_credential_file,
    read_credential_file,
    save_credential_file,
)
from mcparr.db import Database
from mcparr.safety.masker import mask_for_log
from mcparr.tokens import (
    DEFAULT_NAME,
    MAX_TOKENS,
    TOKENS_FILE,
    Match,
    TokenError,
    TokenSet,
    UseClock,
    check_name,
    current_tokens,
    load_tokens,
    make_token,
    rename_token,
    replace_default,
    revoke_token,
)

NOW = 1_800_000_000.0


def start(tmp_path: Path) -> Path:
    open_credential_file(tmp_path, create=True)
    return tmp_path


def with_default(data_dir: Path) -> str:
    token, credentials = new_mcp_token(open_credential_file(data_dir, create=False))
    save_credential_file(data_dir, credentials)
    return token


def loaded(data_dir: Path) -> TokenSet:
    return load_tokens(data_dir, open_credential_file(data_dir, create=False).mcp_token_sha256)


def files(data_dir: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in sorted(data_dir.iterdir()) if p.is_file()}


# --- names -------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["laptop", "phone", "work-desktop", "a.b_c-1", "0", "x" * 24])
def test_a_plain_name_is_accepted(name: str) -> None:
    assert check_name(name) == name


@pytest.mark.parametrize(
    "name",
    [
        "",
        "Laptop",  # no case twins
        "\u0430lice",  # Cyrillic a
        "\uff4c\uff41\uff50\uff54\uff4f\uff50",  # full-width
        "lap\u200btop",  # zero width space
        "\u202elaptop",  # right-to-left override
        "lap top",
        "laptop\n",
        "-laptop",
        ".laptop",
        "x" * 25,
        "lap/top",
        "lap\x00top",
        "192.0.2.1",  # the masker would show it as a redaction
    ],
)
def test_a_look_alike_or_unsafe_name_is_refused(name: str) -> None:
    with pytest.raises(TokenError):
        check_name(name)


def test_a_name_is_safe_to_log_unchanged() -> None:
    for name in ["laptop", "work-desktop", "phone"]:
        assert mask_for_log(f"bearer token expired ({name})") == f"bearer token expired ({name})"


def test_a_name_is_never_held_as_a_credential(tmp_path: Path) -> None:
    from test_http import load

    start(tmp_path)
    make_token(tmp_path, "laptop")
    runtime = load(tmp_path)
    tokens = current_tokens(tmp_path).tokens
    assert [t.name for t in tokens] == ["laptop"]
    held = runtime.held_values()
    assert "laptop" not in held
    assert not set(held) & {t.sha256 for t in tokens}


# --- a data directory with no token, and the upgrade ------------------------------------------


def test_a_data_directory_with_no_token_has_none_and_the_load_writes_nothing(
    tmp_path: Path,
) -> None:
    start(tmp_path)
    before = files(tmp_path)
    assert loaded(tmp_path).tokens == ()
    assert files(tmp_path) == before
    assert TOKENS_FILE not in before


def test_the_one_token_of_0_6_1_keeps_working_as_default_and_the_upgrade_writes_nothing(
    tmp_path: Path,
) -> None:
    start(tmp_path)
    value = with_default(tmp_path)
    before = files(tmp_path)
    tokens = loaded(tmp_path)
    assert [t.name for t in tokens.tokens] == [DEFAULT_NAME]
    found = tokens.match(value, NOW)
    assert found.token is not None
    assert found.token.name == DEFAULT_NAME
    assert not found.expired
    assert tokens.match(value + "x", NOW).token is None
    assert files(tmp_path) == before


def test_default_has_no_expiry_and_a_file_that_gives_it_one_is_refused(tmp_path: Path) -> None:
    start(tmp_path)
    with_default(tmp_path)
    entry = {"id": "default", "name": "default", "expires": NOW + 5}
    write_tokens(tmp_path, [entry])
    with pytest.raises(TokenError):
        loaded(tmp_path)


def write_tokens(data_dir: Path, tokens: list[dict[str, Any]], version: int = 1) -> None:
    path = data_dir / TOKENS_FILE
    path.write_text(json.dumps({"version": version, "tokens": tokens}), encoding="utf-8")
    path.chmod(0o600)


# --- the file ----------------------------------------------------------------------------------


def test_the_token_file_is_private_and_holds_only_a_hash(tmp_path: Path) -> None:
    start(tmp_path)
    value = make_token(tmp_path, "laptop", NOW + 86_400, now=NOW)
    path = tmp_path / TOKENS_FILE
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    text = path.read_text(encoding="utf-8")
    assert value not in text
    assert hashlib.sha256(value.encode()).hexdigest() in text
    assert not list(tmp_path.glob(".credentials.*"))


def _file(*tokens: dict[str, Any], version: int = 1) -> bytes:
    return json.dumps({"version": version, "tokens": list(tokens)}).encode()


def _entry(**changes: Any) -> dict[str, Any]:
    return {"id": "abcd1234", "name": "ok", "sha256": "0" * 64} | changes


@pytest.mark.parametrize(
    "raw",
    [
        b"not json",
        b"[]",
        _file(version=2),
        json.dumps({"version": 1}).encode(),
        _file(_entry(name="Bad")),
        _file(_entry(sha256="xyz")),
        _file(_entry(id="../x")),
        _file(_entry(), _entry(id="abcd1235", sha256="1" * 64)),
        _file(_entry(name="default")),
        _file(_entry(made=True)),
    ],
)
def test_a_bad_token_file_is_refused_not_read_as_empty(tmp_path: Path, raw: bytes) -> None:
    start(tmp_path)
    (tmp_path / TOKENS_FILE).write_bytes(raw)
    (tmp_path / TOKENS_FILE).chmod(0o600)
    with pytest.raises(TokenError):
        loaded(tmp_path)


def test_a_token_file_open_to_others_is_refused(tmp_path: Path) -> None:
    start(tmp_path)
    make_token(tmp_path, "laptop")
    (tmp_path / TOKENS_FILE).chmod(0o644)
    with pytest.raises(TokenError, match="readable by others"):
        loaded(tmp_path)


def test_a_credential_reference_cannot_read_the_token_file_or_its_lock(tmp_path: Path) -> None:
    start(tmp_path)
    make_token(tmp_path, "laptop")
    assert is_own_file(tmp_path / TOKENS_FILE, tmp_path)
    assert is_own_file(tmp_path / "tokens.lock", tmp_path)


def test_a_token_error_is_a_credential_error() -> None:
    assert issubclass(TokenError, CredentialError)


# --- making, naming, revoking ------------------------------------------------------------------


def test_a_made_token_is_in_force_with_its_name_and_expiry(tmp_path: Path) -> None:
    start(tmp_path)
    value = make_token(tmp_path, "laptop", NOW + 100, now=NOW)
    tokens = loaded(tmp_path)
    found = tokens.match(value, NOW)
    assert found.token is not None
    assert (found.token.name, found.token.made, found.token.expires) == ("laptop", NOW, NOW + 100)
    assert not found.expired
    assert tokens.match(value, NOW + 100).expired  # at the boundary it is over
    assert re.fullmatch(r"mcp_[a-z0-9]{8}_[A-Za-z0-9_-]{43}", value)


def test_a_name_in_use_is_refused_and_nothing_is_replaced(tmp_path: Path) -> None:
    start(tmp_path)
    first = make_token(tmp_path, "laptop")
    before = files(tmp_path)
    with pytest.raises(TokenError, match="that name already"):
        make_token(tmp_path, "laptop")
    assert files(tmp_path) == before
    assert loaded(tmp_path).match(first, NOW).token is not None


def test_the_name_default_and_a_past_expiry_are_refused(tmp_path: Path) -> None:
    start(tmp_path)
    with pytest.raises(TokenError):
        make_token(tmp_path, "default")
    with pytest.raises(TokenError, match="past"):
        make_token(tmp_path, "laptop", NOW - 1, now=NOW)
    assert TOKENS_FILE not in files(tmp_path)


def test_the_most_tokens_is_32_with_default_among_them(tmp_path: Path) -> None:
    start(tmp_path)
    with_default(tmp_path)
    for n in range(MAX_TOKENS - 1):
        make_token(tmp_path, f"t{n}")
    assert len(loaded(tmp_path).tokens) == MAX_TOKENS
    with pytest.raises(TokenError, match="32 tokens"):
        make_token(tmp_path, "one-too-many")


def test_a_revoked_named_token_is_gone_and_the_others_stay(tmp_path: Path) -> None:
    start(tmp_path)
    a, b = make_token(tmp_path, "laptop"), make_token(tmp_path, "phone")
    revoke_token(tmp_path, "laptop")
    tokens = loaded(tmp_path)
    assert tokens.match(a, NOW).token is None
    assert tokens.match(b, NOW).token is not None
    with pytest.raises(TokenError):
        revoke_token(tmp_path, "laptop")


def test_a_renamed_token_keeps_its_value_and_id(tmp_path: Path) -> None:
    start(tmp_path)
    value = make_token(tmp_path, "laptop")
    before = loaded(tmp_path).tokens[0]
    rename_token(tmp_path, "laptop", "work-laptop")
    after = loaded(tmp_path).match(value, NOW).token
    assert after is not None
    assert (after.id, after.name) == (before.id, "work-laptop")
    make_token(tmp_path, "phone")
    with pytest.raises(TokenError):
        rename_token(tmp_path, "phone", "work-laptop")
    with pytest.raises(TokenError):
        rename_token(tmp_path, "phone", "default")


def test_a_new_value_is_masked_in_logs_as_a_token_always_was(tmp_path: Path) -> None:
    start(tmp_path)
    named = make_token(tmp_path, "laptop")
    default = replace_default(tmp_path)
    for value in (named, default):
        assert value not in mask_for_log(f"Authorization: Bearer {value}")
        assert value not in mask_for_log(f"the call failed for {value} twice")


# --- the value of default ----------------------------------------------------------------------


def test_both_makers_of_a_default_value_give_it_the_prefix(tmp_path: Path) -> None:
    start(tmp_path)
    first, _ = new_mcp_token(open_credential_file(tmp_path, create=False))
    second = replace_default(tmp_path)
    for value in (first, second):
        assert re.fullmatch(r"mcp_default_[A-Za-z0-9_-]{43}", value), "not the default form"


def test_a_new_default_value_is_never_read_as_a_named_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start(tmp_path)
    # A random part that looks like a named token's id and ``_``.
    monkeypatch.setattr(
        "mcparr.credentials.secrets.token_urlsafe", lambda nbytes: "abcd1234_" + "Z" * 34
    )
    old = replace_default(tmp_path)
    monkeypatch.undo()
    replace_default(tmp_path)
    make_token(tmp_path, "laptop")
    assert loaded(tmp_path).match(old, NOW) == Match()


def test_a_default_token_made_without_a_prefix_is_still_accepted(tmp_path: Path) -> None:
    start(tmp_path)
    value = "fake-value-" + "0" * 32
    held = dataclasses.replace(
        open_credential_file(tmp_path, create=False),
        mcp_token_sha256=hashlib.sha256(value.encode()).hexdigest(),
    )
    save_credential_file(tmp_path, held)
    match = loaded(tmp_path).match(value, NOW)
    assert match.token is not None
    assert match.token.name == DEFAULT_NAME


# --- the check ---------------------------------------------------------------------------------


def test_the_check_compares_every_hash_wherever_the_match_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start(tmp_path)
    values = [make_token(tmp_path, f"t{n}") for n in range(8)]
    tokens = loaded(tmp_path)
    calls: list[int] = []
    real = hmac.compare_digest

    def counting(a: str, b: str) -> bool:
        calls.append(1)
        return bool(real(a, b))

    monkeypatch.setattr("mcparr.tokens.hmac.compare_digest", counting)
    for presented in (values[0], values[3], values[-1], "wrong"):
        calls.clear()
        tokens.match(presented, NOW)
        assert len(calls) == 8


def test_a_value_naming_a_token_not_on_the_list_is_told_from_a_wrong_one(
    tmp_path: Path,
) -> None:
    start(tmp_path)
    value = make_token(tmp_path, "laptop")
    revoke_token(tmp_path, "laptop")
    make_token(tmp_path, "phone")
    tokens = loaded(tmp_path)
    assert tokens.match(value, NOW).unlisted
    assert not tokens.match("fake-wrong-0000", NOW).unlisted
    assert not tokens.match(value.replace("mcp_", "mcq_", 1), NOW).unlisted


def test_counts_for_health(tmp_path: Path) -> None:
    start(tmp_path)
    make_token(tmp_path, "soon", NOW + 3 * 86_400, now=NOW)
    make_token(tmp_path, "later", NOW + 90 * 86_400, now=NOW)
    make_token(tmp_path, "never", None, now=NOW)
    tokens = loaded(tmp_path)
    assert (tokens.usable(NOW), tokens.expiring(NOW), tokens.expired_count(NOW)) == (3, 1, 0)
    later = NOW + 4 * 86_400
    assert (tokens.usable(later), tokens.expiring(later), tokens.expired_count(later)) == (2, 0, 1)


# --- what a crash between the two files leaves -------------------------------------------------


class Crash(Exception):
    pass


def crash_on_tokens_write(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args: object, **kwargs: object) -> None:
        raise Crash

    monkeypatch.setattr(tokens_module, "_write_entries", boom)


def test_a_crash_while_revoking_default_leaves_it_revoked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The credential file's hash goes first: never a revoked token that works.
    start(tmp_path)
    value = replace_default(tmp_path)  # writes the hash and default's metadata
    crash_on_tokens_write(monkeypatch)
    with pytest.raises(Crash):
        revoke_token(tmp_path, "default")
    monkeypatch.undo()
    tokens = loaded(tmp_path)
    assert tokens.match(value, NOW).token is None
    assert tokens.tokens == ()
    # Its orphaned metadata is ignored, and a later write drops it.
    make_token(tmp_path, "laptop")
    assert [e["id"] for e in json.loads((tmp_path / TOKENS_FILE).read_text())["tokens"]] != [
        "default"
    ]


def test_a_crash_while_replacing_default_leaves_the_new_value_in_force_and_no_old_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start(tmp_path)
    old = replace_default(tmp_path, now=NOW)
    crash_on_tokens_write(monkeypatch)
    with pytest.raises(Crash):
        replace_default(tmp_path, now=NOW + 5)
    monkeypatch.undo()
    tokens = loaded(tmp_path)
    assert tokens.match(old, NOW).token is None  # the old one is out
    assert [t.name for t in tokens.tokens] == [DEFAULT_NAME]
    # The metadata is the old token's (its tag is not this hash's): made is dropped, not wrong.
    assert tokens.tokens[0].made is None
    # The owner was shown no value from the failed call, so no shown token fails.
    new = replace_default(tmp_path, now=NOW + 9)
    assert loaded(tmp_path).match(new, NOW).token is not None
    assert loaded(tmp_path).tokens[0].made == NOW + 9


def test_a_crash_while_making_a_named_token_leaves_the_list_as_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # One file changes, atomically: the owner is shown the value only after it returned.
    start(tmp_path)
    make_token(tmp_path, "laptop")
    before = files(tmp_path)

    def torn(*args: object, **kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("mcparr.tokens.replace_private_file", torn)
    with pytest.raises(OSError, match="disk full"):
        make_token(tmp_path, "phone")
    monkeypatch.undo()
    assert files(tmp_path) == before


def test_a_value_is_returned_only_when_every_write_succeeded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start(tmp_path)
    crash_on_tokens_write(monkeypatch)
    with pytest.raises(Crash):
        make_token(tmp_path, "laptop")
    monkeypatch.undo()
    assert loaded(tmp_path).tokens == ()


def test_two_writers_do_not_lose_each_others_token(tmp_path: Path) -> None:
    start(tmp_path)
    errors: list[BaseException] = []

    def make(name: str) -> None:
        try:
            for n in range(5):
                make_token(tmp_path, f"{name}{n}")
        except BaseException as error:  # noqa: BLE001 - reported to the test below
            errors.append(error)

    threads = [threading.Thread(target=make, args=(name,)) for name in ("a", "b", "c")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert len(loaded(tmp_path).tokens) == 15


# --- going back to 0.6.1 -----------------------------------------------------------------------


def old_parse(raw: bytes) -> str | None:
    """0.6.1's reading of the credential file: its known keys, its check of the version."""
    data = json.loads(raw)
    assert data["version"] == 1
    assert len(base64.b64decode(data["install_secret"], validate=True)) == 32
    token_hash = data.get("mcp_token_sha256")
    assert token_hash is None or re.fullmatch(r"[0-9a-f]{64}", token_hash)
    return token_hash  # type: ignore[no-any-return]


def old_accepts(data_dir: Path, value: str) -> bool:
    token_hash = old_parse((data_dir / CREDENTIAL_FILE).read_bytes())
    return token_hash == hashlib.sha256(value.encode()).hexdigest()


def test_0_6_1_reads_the_credential_file_of_this_release_and_honors_only_default(
    tmp_path: Path,
) -> None:
    start(tmp_path)
    default = replace_default(tmp_path)
    named = make_token(tmp_path, "laptop")
    assert old_accepts(tmp_path, default)
    assert not old_accepts(tmp_path, named)
    # Nothing of the new release is in the file 0.6.1 rewrites.
    assert set(json.loads((tmp_path / CREDENTIAL_FILE).read_text())) <= {
        "version",
        "install_secret",
        "stored",
        "mcp_token_sha256",
        "retired",
    }


def test_a_revoked_default_is_not_honored_by_0_6_1(tmp_path: Path) -> None:
    start(tmp_path)
    default = replace_default(tmp_path)
    revoke_token(tmp_path, "default")
    assert old_parse((tmp_path / CREDENTIAL_FILE).read_bytes()) is None
    assert not old_accepts(tmp_path, default)


def test_what_0_6_1_writes_leaves_the_named_tokens_for_the_next_upgrade(tmp_path: Path) -> None:
    start(tmp_path)
    named = make_token(tmp_path, "laptop")
    default = replace_default(tmp_path, now=NOW)
    # 0.6.1 replaces its token, as its `mcparr token` does: only the credential file is written.
    token, credentials = new_mcp_token(open_credential_file(tmp_path, create=False))
    save_credential_file(tmp_path, credentials)
    after = loaded(tmp_path)
    assert after.match(named, NOW).token is not None
    assert after.match(default, NOW).token is None
    found = after.match(token, NOW).token
    assert found is not None
    assert found.name == DEFAULT_NAME
    assert found.made is None  # the metadata was another token's


def test_the_credential_file_still_reads_after_this_release_wrote_it(tmp_path: Path) -> None:
    start(tmp_path)
    replace_default(tmp_path)
    credentials = read_credential_file(tmp_path / CREDENTIAL_FILE)
    assert credentials.mcp_token_sha256 is not None
    assert os.stat(tmp_path / CREDENTIAL_FILE).st_mode & 0o077 == 0


# --- last use ----------------------------------------------------------------------------------


def test_a_last_use_is_due_once_a_minute_for_each_token() -> None:
    clock = UseClock(60)
    due = [clock.due("a", t) for t in range(0, 130)]
    assert [t for t, d in enumerate(due) if d] == [0, 60, 120]
    assert clock.due("b", 5)
    clock.forget_except(["b"])
    assert clock.due("a", 6)  # forgotten: a gone token's id is no longer kept


def test_the_last_use_is_the_newest_write_and_never_shown_in_the_future(tmp_path: Path) -> None:
    db = Database(tmp_path / "mcparr.db")
    db.touch_token("abc12345", 200.0)
    db.touch_token("default", 150.0)
    # A clock set back: the next write replaces the time that has not come.
    db.touch_token("abc12345", 100.0)
    assert db.token_last_used() == {"abc12345": 100.0, "default": 150.0}
    db.touch_token("abc12345", 200.0)
    assert db.token_last_used(now=120.0) == {"abc12345": 120.0, "default": 120.0}
    db.touch_token("abc12345", 100.0)
    assert db.prune_token_use(["default"]) == 1
    assert db.token_last_used() == {"default": 150.0}


def test_an_older_database_gains_the_table_and_an_older_release_ignores_it(
    tmp_path: Path,
) -> None:
    import sqlite3

    Database(tmp_path / "mcparr.db")
    with sqlite3.connect(tmp_path / "mcparr.db") as conn:
        conn.execute("DROP TABLE token_use")
    db = Database(tmp_path / "mcparr.db")
    db.touch_token("x", 1.0)
    with sqlite3.connect(tmp_path / "mcparr.db") as conn:
        version = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    assert version == ("2",)


# --- a file that is not what the writer wrote ------------------------------------------------


def write_entries(data_dir: Path, raw: str) -> None:
    path = data_dir / TOKENS_FILE
    path.write_text(raw)
    path.chmod(0o600)


def entry(**fields: object) -> dict[str, object]:
    return {"id": "abcd1234", "name": "laptop", "sha256": "a" * 64, **fields}


@pytest.mark.parametrize(
    "expires",
    ["1" + "0" * 400, "NaN", "Infinity", "-Infinity", "true", '"soon"'],
)
def test_an_expiry_that_is_not_a_time_is_refused_and_never_a_traceback_or_no_expiry(
    tmp_path: Path, expires: str
) -> None:
    start(tmp_path)
    raw = json.dumps({"version": 1, "tokens": [entry()]}).replace(
        "}]", f', "expires": {expires}}}]'
    )
    write_entries(tmp_path, raw)
    with pytest.raises(TokenError, match="token file has an invalid time"):
        loaded(tmp_path)


def test_two_entries_with_one_hash_are_refused(tmp_path: Path) -> None:
    start(tmp_path)
    two = [entry(), entry(id="efgh5678", name="phone")]
    write_entries(tmp_path, json.dumps({"version": 1, "tokens": two}))
    with pytest.raises(TokenError, match="one token under two names"):
        loaded(tmp_path)


def test_a_named_token_with_the_hash_of_default_is_refused(tmp_path: Path) -> None:
    start(tmp_path)
    with_default(tmp_path)
    stored = open_credential_file(tmp_path, create=False).mcp_token_sha256
    write_entries(tmp_path, json.dumps({"version": 1, "tokens": [entry(sha256=stored)]}))
    with pytest.raises(TokenError, match="one token under two names"):
        loaded(tmp_path)


def test_a_symlinked_token_file_is_refused_and_never_written_through(tmp_path: Path) -> None:
    start(tmp_path)
    target = tmp_path / "elsewhere.json"
    target.write_text(json.dumps({"version": 1, "tokens": []}))
    target.chmod(0o600)
    (tmp_path / TOKENS_FILE).symlink_to(target)
    with pytest.raises(TokenError, match="not a regular file"):
        loaded(tmp_path)
    before = target.read_bytes()
    with pytest.raises(TokenError, match="not a regular file"):
        make_token(tmp_path, "laptop")
    assert target.read_bytes() == before
    assert (tmp_path / TOKENS_FILE).is_symlink()


def test_the_credential_lock_is_one_lock_for_all_writers_and_a_thread_may_take_it_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcparr import credentials as credentials_module

    start(tmp_path)
    with credential_lock(tmp_path), credential_lock(tmp_path):
        # Taken by a writer in this process, it is refused to another one, for a short wait.
        refused: list[Exception] = []

        def other() -> None:
            try:
                with credential_lock(tmp_path):
                    pass
            except CredentialError as error:
                refused.append(error)

        monkeypatch.setattr(credentials_module, "LOCK_SECONDS", 0.1)
        thread = threading.Thread(target=other)
        thread.start()
        thread.join()
    assert len(refused) == 1
    assert "being changed by another process" in str(refused[0])
    with credential_lock(tmp_path):
        pass


def test_a_save_of_the_credential_file_and_a_revoke_of_default_wait_for_each_other(
    tmp_path: Path,
) -> None:
    start(tmp_path)
    with_default(tmp_path)
    done: list[str] = []
    with credential_lock(tmp_path):

        def revoke() -> None:
            revoke_token(tmp_path, "default")
            done.append("x")

        thread = threading.Thread(target=revoke)
        thread.start()
        thread.join(0.2)
        assert done == []
    thread.join(5)
    assert done == ["x"]
    assert open_credential_file(tmp_path, create=False).mcp_token_sha256 is None


def test_a_new_default_waits_for_the_lock_and_keeps_a_credential_change_made_meanwhile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #25: the credential file is read again inside the lock, so a change another writer makes
    # at the same time is kept, and neither writer's change is lost.
    start(tmp_path)
    other_ran: list[str] = []

    def other() -> None:
        with credential_lock(tmp_path):
            current = open_credential_file(tmp_path, create=False)
            save_credential_file(
                tmp_path,
                dataclasses.replace(current, stored={"other": {"api_key": "fake-api-key-0000"}}),
            )
            other_ran.append("done")

    thread = threading.Thread(target=other)
    real = tokens_module._read_entries
    blocked: list[bool] = []

    def read_entries_meanwhile(data_dir: Path) -> Any:
        thread.start()
        thread.join(0.3)
        # The other writer is held outside while the token is being replaced.
        blocked.append(thread.is_alive() and other_ran == [])
        return real(data_dir)

    monkeypatch.setattr(tokens_module, "_read_entries", read_entries_meanwhile)
    value = replace_default(tmp_path)
    monkeypatch.undo()
    thread.join(5)
    assert blocked == [True]
    credentials = open_credential_file(tmp_path, create=False)
    assert credentials.stored == {"other": {"api_key": "fake-api-key-0000"}}
    assert credentials.mcp_token_matches(value)


def test_revoking_default_writes_the_credential_file_before_the_token_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The order is what makes a crash between the two safe: a revoked token never still works.
    start(tmp_path)
    replace_default(tmp_path)
    order: list[str] = []
    save, write = save_credential_file, tokens_module._write_entries

    def saving(*args: Any, **kwargs: Any) -> Any:
        order.append("credentials")
        return save(*args, **kwargs)

    def writing(*args: Any, **kwargs: Any) -> Any:
        order.append("tokens")
        return write(*args, **kwargs)

    monkeypatch.setattr(tokens_module, "save_credential_file", saving)
    monkeypatch.setattr(tokens_module, "_write_entries", writing)
    revoke_token(tmp_path, "default")
    assert order == ["credentials", "tokens"]


def test_a_made_token_does_not_start_an_install_when_the_credential_file_is_gone_or_broken(
    tmp_path: Path,
) -> None:
    # A new file would hold a new install secret, which resets every stored login rejection (R1).
    start(tmp_path)
    (tmp_path / "mcparr.db").write_bytes(b"")
    (tmp_path / CREDENTIAL_FILE).unlink()
    with pytest.raises(CredentialError):
        make_token(tmp_path, "laptop")
    assert not (tmp_path / CREDENTIAL_FILE).exists()
    assert not (tmp_path / TOKENS_FILE).exists()
    (tmp_path / CREDENTIAL_FILE).write_text("{not json")
    with pytest.raises(CredentialError):
        make_token(tmp_path, "laptop")
    assert (tmp_path / CREDENTIAL_FILE).read_text() == "{not json"
    assert not (tmp_path / TOKENS_FILE).exists()

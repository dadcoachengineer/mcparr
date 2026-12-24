"""The credential file (R1's per-install secret, R6) and credential references (section 8)."""

import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from mcparr import files
from mcparr.config import EnvReference, FileFormat, FileReference, StoredCredential
from mcparr.credentials import (
    CREDENTIAL_FILE,
    MAX_RETIRED_PER_INSTANCE,
    CredentialError,
    CredentialFile,
    OwnDataError,
    fits,
    is_own_file,
    open_credential_file,
    prune_retired,
    read_credential_file,
    resolve_reference,
    save_credential_file,
    source_identity,
    with_retired,
    without_expired,
    without_retired,
)

FAKE = "fake-secret-0000"


def test_first_start_creates_a_private_file_with_an_install_secret(tmp_path: Path) -> None:
    credentials = open_credential_file(tmp_path, create=True)
    path = tmp_path / CREDENTIAL_FILE
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert len(credentials.install_secret) == 32
    assert credentials.stored == {}
    assert [p.name for p in tmp_path.iterdir()] == [CREDENTIAL_FILE]


def test_the_secret_survives_a_restart(tmp_path: Path) -> None:
    first = open_credential_file(tmp_path, create=True)
    second = open_credential_file(tmp_path, create=True)
    assert first.install_secret == second.install_secret


def test_processes_racing_at_first_start_agree_on_one_secret(tmp_path: Path) -> None:
    code = (
        "import sys; from pathlib import Path; from mcparr.credentials import open_credential_file;"
        "print(open_credential_file(Path(sys.argv[1]), create=True).install_secret.hex())"
    )
    procs = [
        subprocess.Popen([sys.executable, "-c", code, str(tmp_path)], stdout=subprocess.PIPE)
        for _ in range(8)
    ]
    secrets = {proc.communicate(timeout=60)[0].strip() for proc in procs}
    assert all(proc.returncode == 0 for proc in procs)
    assert len(secrets) == 1
    assert secrets == {open_credential_file(tmp_path, create=True).install_secret.hex().encode()}
    assert [p.name for p in tmp_path.iterdir()] == [CREDENTIAL_FILE]


def test_a_file_readable_by_others_stops_startup(tmp_path: Path) -> None:
    open_credential_file(tmp_path, create=True)
    os.chmod(tmp_path / CREDENTIAL_FILE, 0o644)
    with pytest.raises(CredentialError, match="readable by others"):
        open_credential_file(tmp_path, create=True)


def test_an_unreadable_file_stops_startup(tmp_path: Path) -> None:
    (tmp_path / CREDENTIAL_FILE).mkdir()
    with pytest.raises(CredentialError, match="not a regular file"):
        open_credential_file(tmp_path, create=True)


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (b"not json", "not valid JSON"),
        (b"[]", "unknown format"),
        (b'{"version": 2}', "unknown format"),
        (b'{"version": 1}', "install secret"),
        (b'{"version": 1, "install_secret": "not base64!"}', "install secret"),
        (b'{"version": 1, "install_secret": "c2hvcnQ="}', "install secret"),
        (
            b'{"version": 1, "install_secret": "' + b"A" * 43 + b'=", "stored": {"a": {"b": 1}}}',
            "invalid stored",
        ),
        *(
            (
                b'{"version": 1, "install_secret": "'
                + b"A" * 43
                + b'=", "retired": '
                + retired
                + b"}",
                "invalid old credentials",
            )
            for retired in (
                b"[]",
                b'{"a": {}}',
                b'{"a": [1]}',
                b'{"a": [{"value": "", "until": 1}]}',
                b'{"a": [{"value": 1, "until": 1}]}',
                b'{"a": [{"value": "x"}]}',
                b'{"a": [{"value": "x", "until": "1"}]}',
                b'{"a": [{"value": "x", "until": true}]}',
                b'{"a": [{"value": "x", "until": 1.5}]}',
            )
        ),
    ],
)
def test_an_invalid_file_stops_startup(tmp_path: Path, content: bytes, message: str) -> None:
    path = tmp_path / CREDENTIAL_FILE
    path.write_bytes(content)
    os.chmod(path, 0o600)
    with pytest.raises(CredentialError, match=message):
        read_credential_file(path)


def test_save_keeps_the_secret_and_mode(tmp_path: Path) -> None:
    credentials = open_credential_file(tmp_path, create=True)
    save_credential_file(
        tmp_path, CredentialFile(credentials.install_secret, {"main": {"api_key": FAKE}})
    )
    reread = open_credential_file(tmp_path, create=True)
    assert reread.install_secret == credentials.install_secret
    assert reread.stored == {"main": {"api_key": FAKE}}
    assert stat.S_IMODE((tmp_path / CREDENTIAL_FILE).stat().st_mode) == 0o600
    assert json.loads((tmp_path / CREDENTIAL_FILE).read_text())["stored"]["main"]["api_key"] == FAKE


def test_fingerprint_is_keyed_by_the_install_secret() -> None:
    a = CredentialFile(b"a" * 32)
    b = CredentialFile(b"b" * 32)
    assert a.fingerprint(FAKE) == a.fingerprint(FAKE)
    assert a.fingerprint(FAKE) != a.fingerprint(FAKE + "x")
    assert a.fingerprint(FAKE) != b.fingerprint(FAKE)
    assert FAKE not in a.fingerprint(FAKE)


def resolve(
    source: object,
    env: dict[str, str] | None = None,
    stored: dict[str, dict[str, str]] | None = None,
    data_dir: Path = Path("/nonexistent/mcparr-data"),
) -> str:
    return resolve_reference(
        source,  # type: ignore[arg-type]
        instance="main",
        part="api_key",
        credentials=CredentialFile(b"s" * 32, stored or {}),
        env=env or {},
        data_dir=data_dir,
    )


def test_stored_credential() -> None:
    assert resolve(StoredCredential(stored=True), stored={"main": {"api_key": FAKE}}) == FAKE
    with pytest.raises(CredentialError, match="no stored value"):
        resolve(StoredCredential(stored=True))


def test_environment_reference() -> None:
    assert resolve(EnvReference(env="KEY"), env={"KEY": f"  {FAKE}\n"}) == FAKE
    with pytest.raises(CredentialError, match="KEY is not set"):
        resolve(EnvReference(env="KEY"))
    with pytest.raises(CredentialError, match="empty"):
        resolve(EnvReference(env="KEY"), env={"KEY": "  "})


def file_ref(path: Path, fmt: FileFormat, key: str | None = None) -> FileReference:
    return FileReference(file=path, format=fmt, key=key)


def test_raw_file_reference(tmp_path: Path) -> None:
    path = tmp_path / "key"
    path.write_text(f"{FAKE}\n", encoding="utf-8")
    assert resolve(file_ref(path, FileFormat.RAW)) == FAKE


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (f"KEY={FAKE}\n", FAKE),
        (f"export KEY={FAKE}\n", FAKE),
        (f'KEY="{FAKE}"\n', FAKE),
        (f"KEY='{FAKE} with space'\n", f"{FAKE} with space"),
        (f"KEY={FAKE} # a comment\n", FAKE),
        (f"# KEY=commented\nOTHER=x\nKEY={FAKE}\n", FAKE),
        (f"KEY=first\nKEY={FAKE}\n", FAKE),
        (f"  KEY = {FAKE}  \n", FAKE),
    ],
)
def test_dotenv_file_reference(tmp_path: Path, text: str, expected: str) -> None:
    path = tmp_path / "app.env"
    path.write_text(text, encoding="utf-8")
    assert resolve(file_ref(path, FileFormat.DOTENV, "KEY")) == expected


def test_dotenv_missing_key(tmp_path: Path) -> None:
    path = tmp_path / "app.env"
    path.write_text("OTHER=x\nKEYS=y\n", encoding="utf-8")
    with pytest.raises(CredentialError, match="key KEY is not in"):
        resolve(file_ref(path, FileFormat.DOTENV, "KEY"))


def test_yaml_file_reference(tmp_path: Path) -> None:
    path = tmp_path / "config.yml"
    path.write_text(f"qbt:\n  user: admin\n  pass: {FAKE}\n", encoding="utf-8")
    assert resolve(file_ref(path, FileFormat.YAML, "qbt.pass")) == FAKE
    with pytest.raises(CredentialError, match=r"key qbt\.host is not in"):
        resolve(file_ref(path, FileFormat.YAML, "qbt.host"))
    with pytest.raises(CredentialError, match=r"key qbt\.pass\.x is not in"):
        resolve(file_ref(path, FileFormat.YAML, "qbt.pass.x"))


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("qbt:\n  pass: !ENV QBT_PASS\n", "uses a tag"),
        ("qbt:\n  pass: [a, b]\n", "not a plain string"),
        ("qbt:\n  pass: 1234\n", "not a plain string"),
        ("qbt:\n  pass: yes\n", "not a plain string"),
        ("qbt:\n  pass: {a: b}\n", "not a plain string"),
        ("qbt:\n  pass: ''\n", "empty"),
        ("qbt: [unclosed\n", "not valid YAML"),
    ],
)
def test_yaml_values_that_are_not_plain_strings_are_refused(
    tmp_path: Path, text: str, message: str
) -> None:
    path = tmp_path / "config.yml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(CredentialError, match=message):
        resolve(file_ref(path, FileFormat.YAML, "qbt.pass"))


def test_unreadable_referenced_file(tmp_path: Path) -> None:
    with pytest.raises(CredentialError, match="cannot be read: FileNotFoundError"):
        resolve(file_ref(tmp_path / "missing", FileFormat.RAW))


def test_errors_never_hold_the_value(tmp_path: Path) -> None:
    path = tmp_path / "config.yml"
    path.write_text(f"qbt:\n  pass: [{FAKE}]\n", encoding="utf-8")
    with pytest.raises(CredentialError) as caught:
        resolve(file_ref(path, FileFormat.YAML, "qbt.pass"))
    assert FAKE not in str(caught.value)


def test_source_identity() -> None:
    assert (
        source_identity(StoredCredential(stored=True), instance="main", part="api_key")
        == "stored:main.api_key"
    )
    assert source_identity(EnvReference(env="K"), instance="main", part="api_key") == "env:K"
    ref = FileReference(file=Path("/run/k.env"), format=FileFormat.DOTENV, key="K")
    assert source_identity(ref, instance="main", part="api_key") == "file:/run/k.env#K"


def test_a_file_without_read_permission_stops_startup(tmp_path: Path) -> None:
    open_credential_file(tmp_path, create=True)
    os.chmod(tmp_path / CREDENTIAL_FILE, 0o000)
    try:
        with pytest.raises(CredentialError, match="cannot be read: PermissionError"):
            open_credential_file(tmp_path, create=True)
    finally:
        os.chmod(tmp_path / CREDENTIAL_FILE, 0o600)


def test_losing_the_creation_race_reads_the_winners_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    winner = CredentialFile(b"w" * 32)
    real_link = os.link

    def link_after_winner(src: Path, dst: Path) -> None:
        save_credential_file(tmp_path, winner)
        real_link(src, dst)

    monkeypatch.setattr(os, "link", link_after_winner)
    assert open_credential_file(tmp_path, create=True).install_secret == winner.install_secret
    assert [p.name for p in tmp_path.iterdir()] == [CREDENTIAL_FILE]


def test_a_failed_save_leaves_no_temporary_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = open_credential_file(tmp_path, create=True)

    def fail(src: Path, dst: Path) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(CredentialError, match="cannot be replaced: OSError"):
        save_credential_file(tmp_path, CredentialFile(b"n" * 32))
    assert [p.name for p in tmp_path.iterdir()] == [CREDENTIAL_FILE]
    assert open_credential_file(tmp_path, create=True).install_secret == original.install_secret


def test_a_missing_credential_file_is_not_recreated_after_first_start(tmp_path: Path) -> None:
    open_credential_file(tmp_path, create=True)
    (tmp_path / CREDENTIAL_FILE).unlink()
    with pytest.raises(CredentialError, match="used before: restore"):
        open_credential_file(tmp_path, create=False)
    assert not (tmp_path / CREDENTIAL_FILE).exists()


def test_a_short_write_never_reaches_the_final_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_fsync = os.fsync

    def truncate_then_sync(fd: int) -> None:
        os.ftruncate(fd, 10)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", truncate_then_sync)
    with pytest.raises(CredentialError, match="not written in full"):
        open_credential_file(tmp_path, create=True)
    assert list(tmp_path.iterdir()) == []


def test_a_failed_temp_write_leaves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(fd: int) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "fsync", fail)
    with pytest.raises(CredentialError, match="cannot be written: OSError"):
        open_credential_file(tmp_path, create=True)
    assert list(tmp_path.iterdir()) == []


def test_a_missing_data_directory_is_a_clear_error(tmp_path: Path) -> None:
    with pytest.raises(CredentialError, match="data directory cannot be written"):
        open_credential_file(tmp_path / "missing", create=True)


def test_a_filesystem_without_hard_links_falls_back_to_exclusive_create(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_links(src: Path, dst: Path) -> None:
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(os, "link", no_links)
    first = open_credential_file(tmp_path, create=True)
    assert stat.S_IMODE((tmp_path / CREDENTIAL_FILE).stat().st_mode) == 0o600
    assert [p.name for p in tmp_path.iterdir()] == [CREDENTIAL_FILE]
    assert open_credential_file(tmp_path, create=True).install_secret == first.install_secret


def test_the_exclusive_fallback_loser_waits_for_the_winner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    winner = CredentialFile(b"w" * 32)

    def no_links(src: Path, dst: Path) -> None:
        save_credential_file(tmp_path, winner)
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(os, "link", no_links)
    assert open_credential_file(tmp_path, create=True).install_secret == winner.install_secret


def test_a_symlinked_credential_file_is_refused(tmp_path: Path) -> None:
    target = tmp_path / "elsewhere.json"
    target.write_text("{}")
    os.chmod(target, 0o600)
    (tmp_path / CREDENTIAL_FILE).symlink_to(target)
    with pytest.raises(CredentialError, match="not a regular file"):
        open_credential_file(tmp_path, create=True)


@pytest.mark.parametrize("version", [b"true", b"1.0", b'"1"'])
def test_the_version_must_be_the_integer_one(tmp_path: Path, version: bytes) -> None:
    path = tmp_path / CREDENTIAL_FILE
    path.write_bytes(b'{"version": ' + version + b', "install_secret": "' + b"A" * 43 + b'="}')
    os.chmod(path, 0o600)
    with pytest.raises(CredentialError, match="unknown format"):
        read_credential_file(path)


@pytest.mark.parametrize("value", ["fake\nsecond", "fake\x00nul", "fake\x7f"])
def test_referenced_values_with_control_characters_are_refused(tmp_path: Path, value: str) -> None:
    path = tmp_path / "key"
    path.write_text(value, encoding="utf-8")
    with pytest.raises(CredentialError, match="control characters"):
        resolve(file_ref(path, FileFormat.RAW))


def test_a_referenced_fifo_is_refused_without_blocking(tmp_path: Path) -> None:
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    fd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    writer = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
    try:
        with pytest.raises(CredentialError, match="cannot be read: NotRegularFileError"):
            resolve(file_ref(fifo, FileFormat.RAW))
    finally:
        os.close(writer)
        os.close(fd)


def test_a_huge_referenced_file_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "key"
    path.write_text("x" * (64 * 1024 + 1), encoding="utf-8")
    with pytest.raises(CredentialError, match="cannot be read: FileTooLargeError"):
        resolve(file_ref(path, FileFormat.RAW))


@pytest.mark.parametrize(
    "text",
    ["qbt:\n  pass: a\n  pass: b\n", "x: &k fake\nqbt:\n  pass: *k\n"],
)
def test_referenced_yaml_with_duplicates_or_aliases_is_refused(tmp_path: Path, text: str) -> None:
    path = tmp_path / "config.yml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(CredentialError, match="alias or a duplicate key"):
        resolve(file_ref(path, FileFormat.YAML, "qbt.pass"))


def test_stale_temporary_files_are_removed_and_fresh_ones_kept(tmp_path: Path) -> None:
    open_credential_file(tmp_path, create=True)
    stale = tmp_path / ".credentials.ab12cd_9"
    fresh = tmp_path / ".credentials.zz99yy_0"
    kept = tmp_path / ".credentials.keep"
    kept.write_text("{}")
    os.utime(kept, (0, 0))
    for temp in (stale, fresh):
        temp.write_text("{}")
    os.utime(stale, (0, 0))
    open_credential_file(tmp_path, create=False)
    assert not stale.exists()
    assert fresh.exists()
    assert kept.exists()


@pytest.mark.parametrize(
    "text",
    ["? [a]\n: 1\nqbt:\n  pass: x\n", "qbt:\n  pass: " + "9" * 5000 + "\n", "[" * 100_000],
)
def test_odd_referenced_yaml_is_a_credential_error(tmp_path: Path, text: str) -> None:
    path = tmp_path / "config.yml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(CredentialError):
        resolve(file_ref(path, FileFormat.YAML, "qbt.pass"))


@pytest.mark.parametrize("text", ["qbt:\n  pass: !!bool x\n", 'qbt:\n  pass: "\\U00110000"\n'])
def test_any_parser_failure_in_a_reference_is_a_credential_error(tmp_path: Path, text: str) -> None:
    path = tmp_path / "config.yml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(CredentialError):
        resolve(file_ref(path, FileFormat.YAML, "qbt.pass"))


def test_a_lone_surrogate_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "config.yml"
    path.write_text('qbt:\n  pass: "fake\\ud800"\n', encoding="utf-8")
    with pytest.raises(CredentialError, match="not valid UTF-8"):
        resolve(file_ref(path, FileFormat.YAML, "qbt.pass"))


def test_a_credential_file_swapped_for_a_fifo_is_refused(tmp_path: Path) -> None:
    os.mkfifo(tmp_path / "credentials.json", 0o600)
    with pytest.raises(CredentialError, match="not a regular file"):
        read_credential_file(tmp_path / "credentials.json")


DAY = 86_400
NOW = 1_800_000_000.0


def test_old_stored_values_round_trip_and_are_held_until_their_time(tmp_path: Path) -> None:
    # #148: an old stored value is kept in the credential file, held until a time.
    credentials = open_credential_file(tmp_path, create=True)
    retired = {"main": {"fake-old-0001": int(NOW) + DAY, "fake-older-0002": int(NOW) - 1}}
    save_credential_file(tmp_path, CredentialFile(credentials.install_secret, {}, None, retired))
    reread = open_credential_file(tmp_path, create=True)
    assert reread.retired == retired
    assert reread.retired_until(NOW) == ["fake-old-0001"]
    assert reread.retired_until(NOW + DAY) == []
    assert "fake-old-0001" not in repr(reread)
    # A file with none writes no section, as before.
    save_credential_file(tmp_path, CredentialFile(credentials.install_secret, {}))
    assert "retired" not in json.loads((tmp_path / CREDENTIAL_FILE).read_text())


def test_a_value_named_twice_keeps_its_latest_time(tmp_path: Path) -> None:
    path = tmp_path / CREDENTIAL_FILE
    secret = '"' + "A" * 43 + '="'
    entries = '[{"value": "x", "until": 5}, {"value": "x", "until": 9}, {"value": "x", "until": 7}]'
    path.write_text(
        '{"version": 1, "install_secret": ' + secret + ', "retired": {"a": ' + entries + "}}"
    )
    os.chmod(path, 0o600)
    assert read_credential_file(path).retired == {"a": {"x": 9}}


def test_with_retired_holds_old_values_for_the_days_given() -> None:
    base = CredentialFile(b"s" * 32, {"main": {"api_key": "fake-new-0003"}})
    held = with_retired(base, "main", ["fake-old-0001"], now=NOW, days=30)
    assert held.retired == {"main": {"fake-old-0001": int(NOW) + 30 * DAY}}
    # A later change keeps the earlier old value and adds the new one; an expired one is dropped,
    # and so is one the instance has again.
    stale = CredentialFile(
        b"s" * 32,
        {"main": {"api_key": "fake-old-0001"}},
        None,
        {
            "main": {
                "fake-old-0001": int(NOW) + DAY,
                "fake-gone": int(NOW) - 1,
                "fake-kept": int(NOW) + 5,
            }
        },
    )
    again = with_retired(stale, "main", ["fake-new-0003"], now=NOW, days=30)
    assert again.retired == {
        "main": {"fake-new-0003": int(NOW) + 30 * DAY, "fake-kept": int(NOW) + 5}
    }
    # Holding a value again never shortens its time.
    later = CredentialFile(b"s" * 32, {}, None, {"main": {"fake-x": int(NOW) + 99 * DAY}})
    assert with_retired(later, "main", ["fake-x"], now=NOW, days=1).retired == {
        "main": {"fake-x": int(NOW) + 99 * DAY}
    }
    # Other instances are left as they are.
    other = CredentialFile(b"s" * 32, {}, None, {"other": {"fake-o": int(NOW) + DAY}})
    assert with_retired(other, "main", ["fake-m"], now=NOW, days=1).retired == {
        "other": {"fake-o": int(NOW) + DAY},
        "main": {"fake-m": int(NOW) + DAY},
    }


def test_with_retired_follows_a_rename_and_zero_days_keeps_nothing() -> None:
    before = CredentialFile(b"s" * 32, {}, None, {"old-name": {"fake-a": int(NOW) + DAY}})
    renamed = with_retired(before, "new-name", ["fake-b"], previous="old-name", now=NOW, days=2)
    assert renamed.retired == {"new-name": {"fake-a": int(NOW) + DAY, "fake-b": int(NOW) + 2 * DAY}}
    assert with_retired(before, "old-name", ["fake-b"], now=NOW, days=0).retired == {}
    assert with_retired(before, "old-name", [], now=NOW, days=3).retired == {
        "old-name": {"fake-a": int(NOW) + DAY}
    }


def test_an_old_user_name_is_written_as_one_and_an_entry_without_the_flag_is_a_credential(
    tmp_path: Path,
) -> None:
    # #333: an entry the instance held only as a user name carries "user_name": true. An entry
    # without it, as earlier versions wrote every entry, is a credential, and an earlier version
    # reads a flagged entry as it always read one: the flag is a key it does not look at.
    base = open_credential_file(tmp_path, create=True)
    held = with_retired(
        base, "main", ["admin", "fake-old-pass"], now=NOW, days=30, user_names={"admin"}
    )
    assert held.retired_user_names == {"main": frozenset({"admin"})}
    save_credential_file(tmp_path, held)
    entries = json.loads((tmp_path / CREDENTIAL_FILE).read_text())["retired"]["main"]
    assert {e["value"]: e.get("user_name") for e in entries} == {
        "admin": True,
        "fake-old-pass": None,
    }
    reread = open_credential_file(tmp_path, create=False)
    assert reread.retired_user_names == {"main": frozenset({"admin"})}
    for entry in entries:
        entry.pop("user_name", None)
    data = json.loads((tmp_path / CREDENTIAL_FILE).read_text())
    data["retired"]["main"] = entries
    (tmp_path / CREDENTIAL_FILE).write_text(json.dumps(data))
    assert open_credential_file(tmp_path, create=False).retired_user_names == {}
    data["retired"]["main"][0]["user_name"] = "yes"
    (tmp_path / CREDENTIAL_FILE).write_text(json.dumps(data))
    with pytest.raises(CredentialError, match="invalid old credentials"):
        open_credential_file(tmp_path, create=False)


def test_a_value_listed_twice_in_a_file_once_as_a_user_name_is_not_one(tmp_path: Path) -> None:
    # A file by hand, or from an earlier write, may list a value twice under one instance. One
    # entry without the flag makes it a credential, whatever order they come in.
    base = open_credential_file(tmp_path, create=True)
    save_credential_file(tmp_path, with_retired(base, "main", ["fake-x"], now=NOW, days=30))
    data = json.loads((tmp_path / CREDENTIAL_FILE).read_text())
    until = data["retired"]["main"][0]["until"]
    gone = {"value": "fake-gone-user", "until": until, "user_name": True}
    named = {"value": "admin", "until": until, "user_name": True}
    plain = {"value": "admin", "until": until}
    for entries in ([named, plain, gone], [plain, named, gone]):
        data["retired"]["main"] = entries
        (tmp_path / CREDENTIAL_FILE).write_text(json.dumps(data))
        reread = open_credential_file(tmp_path, create=False)
        assert reread.retired_user_names == {"main": frozenset({"fake-gone-user"})}


def test_an_old_value_listed_again_is_a_user_name_only_if_it_always_was() -> None:
    base = CredentialFile(b"s" * 32)
    names = {"admin"}
    as_name = with_retired(base, "main", ["admin"], now=NOW, days=30, user_names=names)
    as_secret = with_retired(base, "main", ["admin"], now=NOW, days=30)
    # A user name listed again as one stays one, with its time extended.
    again = with_retired(as_name, "main", ["admin"], now=NOW + 5, days=30, user_names=names)
    assert again.retired_user_names == {"main": frozenset({"admin"})}
    assert again.retired["main"]["admin"] == int(NOW) + 5 + 30 * DAY
    # A credential listed again as a user name stays a credential, and a user name listed again
    # as a credential becomes one.
    assert (
        with_retired(
            as_secret, "main", ["admin"], now=NOW + 5, days=30, user_names=names
        ).retired_user_names
        == {}
    )
    assert with_retired(as_name, "main", ["admin"], now=NOW + 5, days=30).retired_user_names == {}


def test_an_old_user_name_held_again_as_another_part_is_a_credential() -> None:
    base = CredentialFile(b"s" * 32)
    named = with_retired(base, "main", ["admin"], now=NOW, days=30, user_names={"admin"})
    # Held again as a password: a credential from then on.
    again = with_retired(named, "main", ["admin"], now=NOW + 1, days=30)
    assert again.retired_user_names == {}
    # A rename carries the flag; one name holding it as a user name and one as a password
    # makes it a credential.
    moved = with_retired(named, "new", [], previous="main", now=NOW, days=30)
    assert moved.retired_user_names == {"new": frozenset({"admin"})}
    other = with_retired(base, "new", ["admin"], now=NOW, days=30)
    mixed = with_retired(
        CredentialFile(
            b"s" * 32, {}, None, {**named.retired, **other.retired}, named.retired_user_names
        ),
        "new",
        [],
        previous="main",
        now=NOW,
        days=30,
    )
    assert mixed.retired_user_names == {}
    # An expired one's flag goes with it.
    assert with_retired(named, "main", [], now=NOW + 31 * DAY, days=30).retired_user_names == {}


def test_with_retired_keeps_at_most_the_latest_per_instance() -> None:
    many = {f"fake-{i:02d}": int(NOW) + i for i in range(1, 21)}
    base = CredentialFile(b"s" * 32, {}, None, {"main": many})
    kept = with_retired(base, "main", [], now=NOW, days=1).retired["main"]
    assert len(kept) == MAX_RETIRED_PER_INSTANCE
    assert set(kept) == {f"fake-{i:02d}" for i in range(21 - MAX_RETIRED_PER_INSTANCE, 21)}


def test_without_retired_drops_one_instance() -> None:
    base = CredentialFile(b"s" * 32, {}, None, {"a": {"x": 1}, "b": {"y": 2}})
    assert without_retired(base, "a").retired == {"b": {"y": 2}}


def test_expired_old_values_are_taken_off_the_disk(tmp_path: Path) -> None:
    # #148: an old value is not kept in the file past its time, nor at all with 0 days.
    credentials = open_credential_file(tmp_path, create=True)
    retired = {"a": {"fake-live": int(NOW) + DAY, "fake-dead": int(NOW) - 1}, "b": {"x": 1}}
    save_credential_file(
        tmp_path, CredentialFile(credentials.install_secret, {"a": {"k": "v"}}, None, retired)
    )
    assert (
        without_expired(read_credential_file(tmp_path / CREDENTIAL_FILE), now=NOW, days=0).retired
        == {}
    )
    assert prune_retired(tmp_path, now=NOW, days=30) is True
    reread = read_credential_file(tmp_path / CREDENTIAL_FILE)
    assert reread.retired == {"a": {"fake-live": int(NOW) + DAY}}
    assert reread.stored == {"a": {"k": "v"}}
    assert "fake-dead" not in (tmp_path / CREDENTIAL_FILE).read_text()
    # Nothing to drop: the file is not written again.
    before = (tmp_path / CREDENTIAL_FILE).stat().st_mtime_ns
    assert prune_retired(tmp_path, now=NOW, days=30) is False
    assert (tmp_path / CREDENTIAL_FILE).stat().st_mtime_ns == before
    assert prune_retired(tmp_path, now=NOW, days=0) is True
    assert read_credential_file(tmp_path / CREDENTIAL_FILE).retired == {}
    assert "fake-live" not in (tmp_path / CREDENTIAL_FILE).read_text()


def test_old_values_held_shortest_are_dropped_to_keep_the_file_readable(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    secret = open_credential_file(tmp_path, create=True).install_secret
    big = {
        name: {f"fake-{name}-{i:02d}-" + "x" * 4000: int(NOW) + i * DAY for i in range(16)}
        for name in ("a", "b")
    }
    credentials = CredentialFile(secret, {}, None, big)
    assert fits(credentials)
    save_credential_file(tmp_path, credentials)
    path = tmp_path / CREDENTIAL_FILE
    assert path.stat().st_size <= 64 * 1024
    kept = read_credential_file(path).retired
    times = sorted(u for values in kept.values() for u in values.values())
    dropped = sorted(u for values in big.values() for u in values.values())[: 32 - len(times)]
    assert max(dropped) <= min(times)
    assert "old credential values dropped to keep the credential file small" in caplog.text


def test_a_file_too_large_without_old_values_is_refused_and_the_old_one_kept(
    tmp_path: Path,
) -> None:
    credentials = open_credential_file(tmp_path, create=True)
    before = (tmp_path / CREDENTIAL_FILE).read_bytes()
    stored = {name: {"api_key": "é" * 4096} for name in ("a", "b", "c")}
    large = CredentialFile(credentials.install_secret, stored, None)
    assert not fits(large)
    with pytest.raises(CredentialError, match="would be too large"):
        save_credential_file(tmp_path, large)
    assert (tmp_path / CREDENTIAL_FILE).read_bytes() == before


def test_with_retired_drops_every_instance_s_expired_values_and_keeps_new_ones_first() -> None:
    held = {f"fake-long-{i:02d}": int(NOW) + 100 * DAY for i in range(MAX_RETIRED_PER_INSTANCE)}
    credentials = CredentialFile(
        b"x" * 32,
        {},
        None,
        {"a": held, "other": {"fake-gone": int(NOW) - 1, "fake-on": 9_000_000_000_000}},
    )
    after = with_retired(credentials, "a", ["fake-new"], now=NOW, days=1)
    assert after.retired["a"]["fake-new"] == int(NOW) + DAY
    assert len(after.retired["a"]) == MAX_RETIRED_PER_INSTANCE
    assert after.retired["other"] == {"fake-on": 9_000_000_000_000}
    assert with_retired(credentials, "a", ["fake-new"], now=NOW, days=0).retired == {}


def test_a_rename_keeps_the_later_time_of_a_value_held_under_both_names() -> None:
    credentials = CredentialFile(
        b"x" * 32,
        {},
        None,
        {"old": {"fake-v": int(NOW) + 5 * DAY}, "new": {"fake-v": int(NOW) + DAY}},
    )
    after = with_retired(credentials, "new", [], previous="old", now=NOW, days=30)
    assert after.retired == {"new": {"fake-v": int(NOW) + 5 * DAY}}


def test_a_deeply_nested_credential_file_is_refused_not_raised(tmp_path: Path) -> None:
    # #157: json.loads raises RecursionError on deep nesting; the prune loop catches only this.
    (tmp_path / CREDENTIAL_FILE).write_text("[" * 60_000, encoding="utf-8")
    (tmp_path / CREDENTIAL_FILE).chmod(0o600)
    with pytest.raises(CredentialError, match="not valid JSON"):
        read_credential_file(tmp_path / CREDENTIAL_FILE)
    with pytest.raises(CredentialError, match="not valid JSON"):
        prune_retired(tmp_path, now=NOW, days=30)


def test_of_values_held_as_long_the_one_just_replaced_is_dropped_last(tmp_path: Path) -> None:
    # #157: values replaced in the same second share their time; new ones are kept first.
    secret = open_credential_file(tmp_path, create=True).install_secret
    old = {f"fake-old-{i:02d}-" + "x" * 4500: int(NOW) + DAY for i in range(15)}
    credentials = CredentialFile(secret, {}, None, {"a": old})
    new = "fake-new-" + "y" * 4500
    replaced = with_retired(credentials, "a", [new], now=NOW, days=1)
    assert set(replaced.retired["a"].values()) == {int(NOW) + DAY}
    save_credential_file(tmp_path, replaced)
    kept = read_credential_file(tmp_path / CREDENTIAL_FILE).retired["a"]
    assert new in kept
    assert len(kept) < 16
    # The ones dropped are the last held: the order is kept through a save and a read.
    assert list(kept)[1:] == list(old)[: len(kept) - 1]
    again = with_retired(read_credential_file(tmp_path / CREDENTIAL_FILE), "a", [], now=NOW, days=1)
    save_credential_file(tmp_path, again)
    assert new in read_credential_file(tmp_path / CREDENTIAL_FILE).retired["a"]


def test_a_rename_keeps_the_later_time_held_under_the_new_name() -> None:
    credentials = CredentialFile(
        b"x" * 32,
        {},
        None,
        {"old": {"fake-v": int(NOW) + DAY}, "new": {"fake-v": int(NOW) + 5 * DAY}},
    )
    after = with_retired(credentials, "new", [], previous="old", now=NOW, days=30)
    assert after.retired == {"new": {"fake-v": int(NOW) + 5 * DAY}}


def test_a_value_is_held_until_its_second_and_no_longer() -> None:
    credentials = CredentialFile(
        b"x" * 32, {}, None, {"a": {"fake-ends": int(NOW), "fake-stays": int(NOW) + 1}}
    )
    assert without_expired(credentials, now=NOW, days=30).retired == {
        "a": {"fake-stays": int(NOW) + 1}
    }


def test_a_file_of_exactly_the_largest_size_keeps_every_value(tmp_path: Path) -> None:
    secret = open_credential_file(tmp_path, create=True).install_secret
    path = tmp_path / CREDENTIAL_FILE

    def held(size: int) -> CredentialFile:
        return CredentialFile(secret, {}, None, {"a": {"fake-" + "z" * size: int(NOW) + DAY}})

    save_credential_file(tmp_path, held(1000))
    exact = 1000 + 64 * 1024 - path.stat().st_size
    save_credential_file(tmp_path, held(exact))
    assert path.stat().st_size == 64 * 1024
    assert read_credential_file(path).retired != {}
    save_credential_file(tmp_path, held(exact + 1))
    assert read_credential_file(path).retired == {}


def _data_dir(tmp_path: Path) -> Path:
    data = tmp_path / "data"
    data.mkdir()
    for name in OWN:
        (data / name).write_text(FAKE, encoding="utf-8")
    return data


OWN = [
    "credentials.json",
    "mcparr.db",
    "mcparr.db-wal",
    "mcparr.db-shm",
    "mcparr.db-journal",
    "config.yaml",
    "config.yaml.bak",
    "setup-token",
    ".credentials.ab12cd_9",
    ".config.yaml.ab12cd_9",
    ".config.yaml.bak.ab12cd_9",
    ".setup-token.ab12cd_9",
]


@pytest.mark.parametrize("name", OWN)
def test_one_of_mcparrs_own_files_is_refused(tmp_path: Path, name: str) -> None:
    data = _data_dir(tmp_path)
    with pytest.raises(OwnDataError, match="MCParr's own files"):
        resolve(file_ref(data / name, FileFormat.RAW), data_dir=data)


def test_an_own_file_that_does_not_exist_yet_is_refused_too(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    with pytest.raises(OwnDataError):
        resolve(file_ref(data / "credentials.json", FileFormat.RAW), data_dir=data)


def test_an_own_file_by_a_dotted_path_is_refused(tmp_path: Path) -> None:
    data = _data_dir(tmp_path)
    (tmp_path / "other").mkdir()
    sneaky = tmp_path / "other" / ".." / "data" / "config.yaml"
    with pytest.raises(OwnDataError):
        resolve(file_ref(sneaky, FileFormat.YAML, "key"), data_dir=data)


def test_a_link_to_an_own_file_is_refused(tmp_path: Path) -> None:
    data = _data_dir(tmp_path)
    link = tmp_path / "link.json"
    link.symlink_to(data / "credentials.json")
    dir_link = tmp_path / "dirlink"
    dir_link.symlink_to(data, target_is_directory=True)
    with pytest.raises(OwnDataError):
        resolve(file_ref(link, FileFormat.RAW), data_dir=data)
    with pytest.raises(OwnDataError):
        resolve(file_ref(dir_link / "config.yaml", FileFormat.RAW), data_dir=data)
    # The data directory given by another spelling: the refusal does not depend on it.
    via_link = tmp_path / "datalink"
    via_link.symlink_to(data, target_is_directory=True)
    with pytest.raises(OwnDataError):
        resolve(file_ref(data / "config.yaml", FileFormat.RAW), data_dir=via_link)


def test_a_hard_link_to_an_own_file_is_refused(tmp_path: Path) -> None:
    data = _data_dir(tmp_path)
    outside = tmp_path / "hard"
    os.link(data / "credentials.json", outside)
    with pytest.raises(OwnDataError):
        resolve(file_ref(outside, FileFormat.RAW), data_dir=data)


@pytest.mark.parametrize("name", ["credentials.json", "config.yaml", "mcparr.db", "setup-token"])
def test_an_own_file_that_is_itself_a_link_is_refused_by_either_path(
    tmp_path: Path, name: str
) -> None:
    data = _data_dir(tmp_path)
    target = tmp_path / "mounted"
    target.write_text(FAKE, encoding="utf-8")
    (data / name).unlink()
    (data / name).symlink_to(target)
    for path in (data / name, target):
        assert is_own_file(path, data)
        with pytest.raises(OwnDataError):
            resolve(file_ref(path, FileFormat.RAW), data_dir=data)


def test_an_own_file_replaced_just_before_the_opening_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _data_dir(tmp_path)
    path = tmp_path / "key"
    path.write_text(FAKE, encoding="utf-8")
    real = files.read_regular

    def replaced(target: Path, limit: int, **kwargs: Any) -> bytes:
        # Between the first check and the opening: the file is made one of MCParr's own.
        (data / "credentials.json").unlink()
        os.link(path, data / "credentials.json")
        return real(target, limit, **kwargs)

    monkeypatch.setattr("mcparr.credentials.read_regular", replaced)
    with pytest.raises(OwnDataError):
        resolve(file_ref(path, FileFormat.RAW), data_dir=data)


def test_a_data_directory_that_cannot_be_listed_reads_no_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _data_dir(tmp_path)
    path = tmp_path / "key"
    path.write_text(FAKE, encoding="utf-8")

    def denied(_: object) -> None:
        raise PermissionError("no listing")

    monkeypatch.setattr("mcparr.credentials.os.scandir", denied)
    with pytest.raises(OwnDataError, match="cannot list its data directory"):
        resolve(file_ref(path, FileFormat.RAW), data_dir=data)
    assert is_own_file(path, data)


def test_a_reference_lists_the_data_directory_twice_before_and_after_the_opening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Before: a link to a file MCParr then replaces is still found. After: a file swapped in
    # between is found. Both are needed, and no third listing is.
    data = _data_dir(tmp_path)
    path = tmp_path / "key"
    path.write_text(FAKE, encoding="utf-8")
    listings: list[object] = []
    real = os.scandir

    def counted(target: Any) -> Any:
        listings.append(target)
        return real(target)

    monkeypatch.setattr("mcparr.credentials.os.scandir", counted)
    assert resolve(file_ref(path, FileFormat.RAW), data_dir=data) == FAKE
    assert len(listings) == 2


@pytest.mark.parametrize(
    "name", ["arr.key", "secrets.yaml", "config.yaml.old", ".credentials.x", "mcparr.dbx"]
)
def test_another_file_in_the_data_directory_is_read(tmp_path: Path, name: str) -> None:
    data = _data_dir(tmp_path)
    (data / "sub").mkdir()
    for path in (data / name, data / "sub" / name):
        path.write_text(FAKE, encoding="utf-8")
        assert resolve(file_ref(path, FileFormat.RAW), data_dir=data) == FAKE


def test_a_file_with_an_own_name_in_a_subfolder_is_read(tmp_path: Path) -> None:
    data = _data_dir(tmp_path)
    (data / "sub").mkdir()
    (data / "sub" / "credentials.json").write_text(FAKE, encoding="utf-8")
    assert (
        resolve(file_ref(data / "sub" / "credentials.json", FileFormat.RAW), data_dir=data) == FAKE
    )

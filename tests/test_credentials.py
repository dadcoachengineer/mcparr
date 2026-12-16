"""The credential file (R1's per-install secret, R6) and credential references (section 8)."""

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from mcparr.config import EnvReference, FileFormat, FileReference, StoredCredential
from mcparr.credentials import (
    CREDENTIAL_FILE,
    CredentialError,
    CredentialFile,
    open_credential_file,
    read_credential_file,
    resolve_reference,
    save_credential_file,
    source_identity,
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
) -> str:
    return resolve_reference(
        source,  # type: ignore[arg-type]
        instance="main",
        part="api_key",
        credentials=CredentialFile(b"s" * 32, stored or {}),
        env=env or {},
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

"""Tests for scripts/check_hygiene.py.

Flagged values are built from fragments, so this file does not trip the check it tests.
"""

import os
import subprocess
from pathlib import Path

import pytest

from check_hygiene import main, scan_text


def _dotted(*parts: int) -> str:
    return ".".join(str(part) for part in parts)


PRIVATE_V4 = [
    _dotted(10, 1, 2, 3),
    _dotted(172, 16, 0, 9),
    _dotted(192, 168, 1, 50),
    _dotted(100, 64, 0, 1),
    _dotted(169, 254, 10, 10),
    ".".join(["010", "001", "002", "003"]),
    "host." + _dotted(10, 0, 0, 7),
]
PRIVATE_V6 = ["fd12:" + "3456::1", "fe80:" + ":1"]
PERSONAL_EMAILS = ["someone" + "@" + "personal-mail.net", "First.Last+tag" + "@" + "corp.co.uk"]


@pytest.mark.parametrize("address", PRIVATE_V4)
def test_private_ipv4_is_flagged(address: str) -> None:
    findings = scan_text(f"host: {address}\n", "fixture.yaml")
    assert [str(f) for f in findings] == ["fixture.yaml:1: non-public IPv4 address"]


@pytest.mark.parametrize("address", PRIVATE_V6)
def test_non_public_ipv6_is_flagged(address: str) -> None:
    findings = scan_text(f"url = http://[{address}]:8080/\n")
    assert [f.kind for f in findings] == ["non-public IPv6 address"]


@pytest.mark.parametrize(
    "text",
    [
        "server at 192.0.2.10 and 198.51.100.7 and 203.0.113.250",
        "v6 at 2001:db8::1 and [2001:db8:0:1::5]:443",
        "bind 0.0.0.0, or 127.0.0.1, or ::1, or ::",
        "public resolver 8.8.8.8",
        "Sonarr 4.0.20.3014 and 10.0.0.1.5 and v1.2.3",
        "time 10:30:00 and ratio 1:2:3",
        "not an address 999.1.1.300",
    ],
)
def test_documentation_public_and_version_strings_pass(text: str) -> None:
    assert scan_text(text) == []


def test_version_like_but_private_four_part_is_flagged() -> None:
    # Four parts each within 0-255 cannot be told from an address; such a version is not written
    # in fixtures.
    assert len(scan_text("version " + _dotted(10, 0, 2, 1))) == 1


@pytest.mark.parametrize("email", PERSONAL_EMAILS)
def test_personal_email_is_flagged(email: str) -> None:
    findings = scan_text(f"contact: {email}")
    assert [f.kind for f in findings] == ["email address outside the example domains"]


@pytest.mark.parametrize(
    "email",
    [
        "user@example.com",
        "admin@mail.example.org",
        "bot@lab.test",
        "a@b.invalid",
        "noreply@anthropic.com",
        "git@github.com",
    ],
)
def test_reserved_and_known_emails_pass(email: str) -> None:
    assert scan_text(email) == []


def test_finding_reports_location_not_value() -> None:
    address = PRIVATE_V4[0]
    findings = scan_text(f"a\nb {address}\n", "docs/x.md")
    assert [str(f) for f in findings] == ["docs/x.md:2: non-public IPv4 address"]
    assert address not in str(findings[0])


@pytest.fixture(autouse=True)
def _git_without_the_machines_settings(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Git, here and in the script's own ``git ls-files``, reads no settings of the person or the
    machine: a global ignore file, say, would change what is listed."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path_factory.mktemp("xdg")))


def _git_repo(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)  # noqa: S607
    return tmp_path


def test_main_passes_on_clean_repository(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path)
    (repo / "README.md").write_text("see 192.0.2.1 and user@example.com\n", encoding="utf-8")
    assert main([str(repo)]) == 0


def test_main_fails_on_untracked_file_and_reports_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _git_repo(tmp_path)
    (repo / "fixture.json").write_text(f'{{"host": "{PRIVATE_V4[2]}"}}\n', encoding="utf-8")
    assert main([str(repo)]) == 1
    err = capsys.readouterr().err
    assert "fixture.json:1: non-public IPv4 address" in err
    assert PRIVATE_V4[2] not in err


def test_main_skips_generated_ignored_and_binary_files(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path)
    bad = PRIVATE_V4[0]
    (repo / "uv.lock").write_text(bad, encoding="utf-8")
    (repo / ".gitignore").write_text("local.env\n", encoding="utf-8")
    (repo / "local.env").write_text(bad, encoding="utf-8")
    (repo / "image.png").write_bytes(b"\x89PNG\xff\xfe" + bad.encode())
    assert main([str(repo)]) == 0


def test_main_ignores_tracked_file_deleted_from_working_tree(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path)
    gone = repo / "gone.md"
    gone.write_text(PRIVATE_V4[1], encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "gone.md"], check=True)  # noqa: S607
    gone.unlink()
    assert main([str(repo)]) == 0

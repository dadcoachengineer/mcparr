"""``mcparr config strip-writes``: what a release from before changes needs removed, and nothing
else. ``compat/config_0_6_3.py.txt`` is the config model of 0.6.3, as released."""

from __future__ import annotations

import os
import sys
import types
from pathlib import Path
from typing import Any

import pytest
import yaml

from mcparr import cli
from mcparr.writes import strip
from mcparr.writes.strip import COPY_FILE, StripError, strip_writes

SECTION = """writes:   # changes
  enabled: true
  instances:
    main:
      local: on

      actions: {fakearr_set_flag: on}
# a note inside
  tags:
    protected: ['keep']
  limits: {local: {per_hour: 1}}
"""
BEFORE = """# my settings
server:
  port: 9798   # not the default
  log_level: "info"
"""
AFTER = """
# export
log_export: []
tools:
    default: 'enabled'
"""


def old_config_model() -> Any:
    source = Path(__file__).parents[1] / "compat" / "config_0_6_3.py.txt"
    module = types.ModuleType("config_0_6_3")
    sys.modules[module.__name__] = module
    exec(compile(source.read_text("utf-8"), str(source), "exec"), module.__dict__)  # noqa: S102
    return module


def refused_by_0_6_3(text: str) -> str | None:
    old = old_config_model()
    try:
        old.parse_config(yaml.safe_load(text), kinds={}, tools=frozenset())
    except old.ConfigError as error:
        return str(error)
    return None


def config_file(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.yaml"
    path.write_bytes(text.encode())
    return path


def test_0_6_3_refuses_the_section_and_accepts_the_file_without_it(tmp_path: Path) -> None:
    text = BEFORE + SECTION + AFTER
    refusal = refused_by_0_6_3(text)
    assert refusal is not None
    assert "writes" in refusal
    path = config_file(tmp_path, text)
    stripped = strip_writes(tmp_path)
    assert stripped is not None
    assert refused_by_0_6_3(path.read_text()) is None


def test_only_the_section_is_cut_and_the_file_is_copied(tmp_path: Path) -> None:
    path = config_file(tmp_path, BEFORE + SECTION + AFTER)
    path.chmod(0o640)
    stripped = strip_writes(tmp_path)
    assert stripped is not None
    assert path.read_bytes() == (BEFORE + AFTER).encode()
    assert stripped.removed == SECTION
    assert stripped.copy == tmp_path / COPY_FILE
    assert stripped.copy.read_bytes() == (BEFORE + SECTION + AFTER).encode()
    assert path.stat().st_mode & 0o777 == 0o640
    assert stripped.copy.stat().st_mode & 0o777 == 0o640


@pytest.mark.parametrize(
    ("text", "left"),
    [
        ("writes:\nserver: {port: 1}\n", "server: {port: 1}\n"),
        ("server: {port: 1}\nwrites: {}\n", "server: {port: 1}\n"),
        ("server: {port: 1}\nwrites: null  # none\n", "server: {port: 1}\n"),
        ("writes: {enabled: true,\n  tags: {}\n}\n# after\n", "# after\n"),
        ("writes:\n  enabled: true\n# after\ntools: {}\n", "# after\ntools: {}\n"),
        ("writes:\n  tags:\n    allowed:\n    - a\n    - |\n      b\n\ntools: {}\n", "tools: {}\n"),
        ("'writes': {}\ntools: {}\n", "tools: {}\n"),
        (
            "tools: {}\r\nwrites:\r\n  enabled: true\r\nserver: {}\r\n",
            "tools: {}\r\nserver: {}\r\n",
        ),
        ("---\nwrites:\n  enabled: true\ntools: {}\n", "---\ntools: {}\n"),
        ("tools: {}\nwrites:\n  enabled: true", "tools: {}\n"),
        ("{\nwrites: {enabled: true},\ntools: {}\n}\n", "{\ntools: {}\n}\n"),
    ],
)
def test_every_way_of_writing_the_section(tmp_path: Path, text: str, left: str) -> None:
    path = config_file(tmp_path, text)
    assert strip_writes(tmp_path) is not None
    assert path.read_bytes() == left.encode()


@pytest.mark.parametrize(
    "text",
    [
        "{writes: {}, tools: {}}\n",
        "--- {writes: {}}\n",
        "{\nwrites: {}, tools: {}\n}\n",
        "writes: [\n",
        "writes: {}\nwrites: {}\n",
        "a: &a 1\nwrites: *a\n",
    ],
)
def test_what_cannot_be_cut_is_left_alone(tmp_path: Path, text: str) -> None:
    path = config_file(tmp_path, text)
    with pytest.raises(StripError):
        strip_writes(tmp_path)
    assert path.read_bytes() == text.encode()
    assert not (tmp_path / COPY_FILE).exists()


@pytest.mark.parametrize("text", ["", "tools: {}\n", "- writes\n"])
def test_a_file_with_no_section_is_not_touched(tmp_path: Path, text: str) -> None:
    config_file(tmp_path, text)
    assert strip_writes(tmp_path) is None
    assert os.listdir(tmp_path) == ["config.yaml"]


def test_no_file_is_an_error(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["config", "strip-writes", "--data-dir", str(tmp_path)]) == 1
    assert "there is no config.yaml" in capsys.readouterr().err
    assert os.listdir(tmp_path) == []


@pytest.mark.parametrize(
    ("text", "left"),
    [
        ("\ufeffwrites: {}\ntools: {}\n", "\ufefftools: {}\n"),
        ("\ufeffserver: {}\nwrites: {}\n", "\ufeffserver: {}\n"),
    ],
)
def test_the_byte_order_mark_stays(tmp_path: Path, text: str, left: str) -> None:
    path = config_file(tmp_path, text)
    assert strip_writes(tmp_path) is not None
    assert path.read_bytes() == left.encode()


def test_the_new_files_are_given_to_the_owner_of_the_old(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_file(tmp_path, "writes: {}\ntools: {}\n")
    given: list[tuple[int, int]] = []
    monkeypatch.setattr(strip, "_owner", lambda path: (12345, 23456))
    monkeypatch.setattr(os, "fchown", lambda fd, uid, gid: given.append((uid, gid)))
    assert strip_writes(tmp_path) is not None
    assert given == [(12345, 23456)] * 2  # the copy and the new config.yaml


@pytest.mark.parametrize("refused_at", [1, 2])
def test_where_the_owner_cannot_be_kept_nothing_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refused_at: int
) -> None:
    path = config_file(tmp_path, "writes: {}\ntools: {}\n")
    calls: list[int] = []

    def fchown(fd: int, uid: int, gid: int) -> None:
        calls.append(uid)
        if len(calls) == refused_at:
            raise PermissionError("fake")

    monkeypatch.setattr(strip, "_owner", lambda path: (12345, 23456))
    monkeypatch.setattr(os, "fchown", fchown)
    with pytest.raises(StripError, match="another user"):
        strip_writes(tmp_path)
    assert path.read_text() == "writes: {}\ntools: {}\n"
    assert os.listdir(tmp_path) == ["config.yaml"]


def test_a_file_changed_while_it_was_read_is_left_as_it_now_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = config_file(tmp_path, "writes: {}\ntools: {}\n")
    real = strip._keep_copy

    def edited(*args: Any) -> Path:
        copy = real(*args)
        path.write_text("writes: {}\nserver: {}\n")
        return copy

    monkeypatch.setattr(strip, "_keep_copy", edited)
    with pytest.raises(StripError, match="changed while"):
        strip_writes(tmp_path)
    assert path.read_text() == "writes: {}\nserver: {}\n"
    assert os.listdir(tmp_path) == ["config.yaml"]


def test_an_earlier_copy_is_kept(tmp_path: Path) -> None:
    config_file(tmp_path, "writes: {}\n")
    (tmp_path / COPY_FILE).write_text("earlier")
    stripped = strip_writes(tmp_path)
    assert stripped is not None
    assert stripped.copy.name == f"{COPY_FILE}.1"
    assert (tmp_path / COPY_FILE).read_text() == "earlier"


def test_a_linked_file_stays_a_link(tmp_path: Path) -> None:
    real = tmp_path / "real.yaml"
    real.write_text("writes: {}\ntools: {}\n")
    (tmp_path / "config.yaml").symlink_to(real)
    assert strip_writes(tmp_path) is not None
    assert (tmp_path / "config.yaml").is_symlink()
    assert real.read_text() == "tools: {}\n"


def test_a_result_that_differs_is_not_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = config_file(tmp_path, "writes:\n  enabled: true\ntools: {}\n")
    monkeypatch.setattr(strip, "_end", lambda node, found: len(path.read_text()))
    with pytest.raises(StripError, match="without changing"):
        strip_writes(tmp_path)
    assert "enabled" in path.read_text()


def test_the_command(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # The file does not load (an unknown kind): the command works all the same.
    path = config_file(tmp_path, "instances: [{kind: nope, name: a}]\nwrites: {enabled: true}\n")
    args = ["config", "strip-writes", "--data-dir", str(tmp_path)]
    assert cli.main(args) == 0
    out = capsys.readouterr().out
    assert "writes: {enabled: true}" in out
    assert COPY_FILE in out
    assert (
        "Token levels stay in the token file: 0.6.3 ignores them, and drops them when it "
        "rewrites that file." in out
    )
    assert path.read_text() == "instances: [{kind: nope, name: a}]\n"
    assert cli.main(args) == 0
    assert "nothing was changed" in capsys.readouterr().out
    path.write_text("{writes: {}}")
    assert cli.main(args) == 1
    assert "nothing was changed" in capsys.readouterr().err


@pytest.mark.parametrize("args", [["config"], ["config", "other"], ["config", "strip-writes", "x"]])
def test_the_command_takes_one_action(tmp_path: Path, args: list[str]) -> None:
    path = config_file(tmp_path, "writes: {}\n")
    assert cli.main([*args, "--data-dir", str(tmp_path)]) == 2
    assert path.read_text() == "writes: {}\n"

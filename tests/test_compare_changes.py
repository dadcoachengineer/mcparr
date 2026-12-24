"""Tests for scripts/compare_changes.py, on real small git repositories in tmp_path."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from compare_changes import compare, main

ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
}


class Repo:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.git("init", "-q", "-b", "main")

    def git(self, *args: str, check: bool = True) -> str:
        result = subprocess.run(
            ["git", *args],  # noqa: S607
            cwd=self.path,
            env={**os.environ, **ENV},
            capture_output=True,
            text=True,
            check=False,
        )
        if check and result.returncode:
            raise AssertionError(result.stderr)
        return result.stdout.strip()

    def commit(self, message: str, **files: str | bytes) -> str:
        for name, content in files.items():
            target = self.path / name.replace("__", "/")
            target.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, bytes):
                target.write_bytes(content)
            else:
                target.write_text(content)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Repo:
    monkeypatch.chdir(tmp_path)
    return Repo(tmp_path)


def _scenario(repo: Repo) -> tuple[str, str]:
    """main with a.txt and b.txt, and a branch that changes both. Returns (base, head)."""
    base = repo.commit("base", a_txt="one\ntwo\nthree\n", b_txt="x\ny\n")
    repo.git("checkout", "-q", "-b", "feature")
    head = repo.commit("feature", a_txt="one\nTWO\nthree\n", b_txt="x\ny\nz\n")
    return base, head


def test_the_same_change_on_a_newer_base_is_same(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    base, head = _scenario(repo)
    repo.git("checkout", "-q", "main")
    new_base = repo.commit("main moves", c_txt="other\n", a_txt="zero\none\ntwo\nthree\n")
    repo.git("checkout", "-q", "feature")
    repo.git("merge", "-q", "--no-edit", "main")
    new_head = repo.git("rev-parse", "HEAD")
    assert main([base, head, new_base, new_head]) == 0
    assert capsys.readouterr().out.startswith("SAME: 2 files, 3 changed lines")


def test_a_merge_that_resolved_a_line_another_way_shows_that_line(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    base, head = _scenario(repo)
    repo.git("checkout", "-q", "main")
    new_base = repo.commit("main edits the line too", a_txt="one\nDeux\nthree\n")
    repo.git("checkout", "-q", "feature")
    repo.git("merge", "--no-edit", "main", check=False)
    (repo.path / "a_txt").write_text("one\nTWO and more\nthree\n")
    repo.git("add", "-A")
    repo.git("commit", "-q", "--no-edit")
    new_head = repo.git("rev-parse", "HEAD")
    assert main([base, head, new_base, new_head]) == 1
    out = capsys.readouterr().out
    assert out.startswith("DIFFERENT")
    assert "before only: +TWO\n" in out
    assert "after only:  +TWO and more\n" in out
    assert "b_txt" not in out


def test_a_line_added_in_the_merge_commit_is_after_only(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    base, head = _scenario(repo)
    repo.git("checkout", "-q", "main")
    new_base = repo.commit("main moves", c_txt="other\n")
    repo.git("checkout", "-q", "feature")
    repo.git("merge", "-q", "--no-edit", "main")
    new_head = repo.commit("sneaks in", d_txt="new file\n")
    assert main([base, head, new_base, new_head]) == 1
    out = capsys.readouterr().out
    assert "d_txt" in out
    assert "after only:  +new file" in out
    assert "before only" not in out


def test_a_change_missing_after_the_merge_is_before_only(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    base, head = _scenario(repo)
    repo.git("checkout", "-q", "main")
    new_base = repo.commit("main moves", c_txt="other\n")
    repo.git("checkout", "-q", "feature")
    repo.git("merge", "-q", "--no-edit", "main")
    new_head = repo.commit("drops a line", b_txt="x\ny\n")
    assert main([base, head, new_base, new_head]) == 1
    out = capsys.readouterr().out
    assert "before only: +z" in out


def test_a_repeated_line_is_compared_by_how_often_it_appears() -> None:
    before = {"f": ["+dup", "+dup"]}
    assert compare(before, {"f": ["+dup"]}) == {"f": (["+dup"], [])}


def test_the_same_head_twice_is_same(repo: Repo) -> None:
    base, head = _scenario(repo)
    assert main([base, head, base, head]) == 0


def test_a_binary_file_counts_as_different_and_is_named(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    base = repo.commit("base", a_txt="x\n")
    repo.git("checkout", "-q", "-b", "feature")
    head = repo.commit("binary", blob=b"\x00\x01\x02")
    assert main([base, head, base, head]) == 1
    assert "blob" in capsys.readouterr().out


def test_an_unknown_revision_stops_with_git_s_message(repo: Repo) -> None:
    base, head = _scenario(repo)
    with pytest.raises(SystemExit, match="not-a-ref"):
        main([base, head, "not-a-ref", head])


def test_the_script_runs_from_the_command_line(repo: Repo) -> None:
    base, head = _scenario(repo)
    script = Path(__file__).resolve().parent.parent / "scripts" / "compare_changes.py"
    done = subprocess.run(
        [sys.executable, str(script), base, head, base, head],
        cwd=repo.path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0
    assert done.stdout.startswith("SAME")


def test_a_removed_line_that_the_merge_brought_back_is_shown(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    base, head = _scenario(repo)
    repo.git("checkout", "-q", "main")
    new_base = repo.commit("main moves", c_txt="other\n")
    repo.git("checkout", "-q", "feature")
    repo.git("merge", "-q", "--no-edit", "main")
    new_head = repo.commit("restores a line", a_txt="one\ntwo\nTWO\nthree\n")
    assert main([base, head, new_base, new_head]) == 1
    assert "before only: -two" in capsys.readouterr().out

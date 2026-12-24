"""Tests for scripts/compare_changes.py, on real small git repositories in tmp_path."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

import compare_changes
from compare_changes import CannotJudge, check_git_version, main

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
        return self.head()

    def head(self) -> str:
        return self.git("rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Repo:
    monkeypatch.chdir(tmp_path)
    return Repo(tmp_path)


def _branch_and_main(repo: Repo) -> str:
    """main has a.txt (many lines); feature changes one; main then moves on. Returns old head."""
    lines = "".join(f"line {n}\n" for n in range(1, 21))
    repo.commit("base", a_txt=lines, b_txt="x\n")
    repo.git("checkout", "-q", "-b", "feature")
    old = repo.commit("feature", a_txt=lines.replace("line 3\n", "THREE\n"))
    repo.git("checkout", "-q", "main")
    repo.commit("main moves", b_txt="x\ny\n", c_txt="new\n")
    repo.git("checkout", "-q", "feature")
    return old


def test_a_clean_merge_of_a_newer_base_is_same(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    old = _branch_and_main(repo)
    repo.git("merge", "-q", "--no-edit", "main")
    assert main([old, repo.head(), "main"]) == 0
    assert capsys.readouterr().out.startswith("SAME: 1 merge(s)")


def test_the_same_head_twice_is_same(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    old = _branch_and_main(repo)
    assert main([old, old, repo.git("merge-base", "main", old)]) == 0
    assert "SAME: 0 merge(s)" in capsys.readouterr().out


def test_a_conflict_settled_by_hand_is_shown(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    old = _branch_and_main(repo)
    repo.git("checkout", "-q", "main")
    numbered = "".join(f"line {n}\n" for n in range(1, 21))
    repo.commit("main edits the line", a_txt=numbered.replace("line 3\n", "Drei\n"))
    repo.git("checkout", "-q", "feature")
    repo.git("merge", "--no-edit", "main", check=False)
    (repo.path / "a_txt").write_text(numbered.replace("line 3\n", "THREE and Drei\n"))
    repo.git("add", "-A")
    repo.git("commit", "-q", "--no-edit")
    assert main([old, repo.head(), "main"]) == 1
    out = capsys.readouterr().out
    assert out.startswith("DIFFERENT")
    assert "merge with changes of its own" in out
    assert "THREE and Drei" in out


def test_a_line_added_inside_a_merge_is_shown(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    old = _branch_and_main(repo)
    repo.git("merge", "-q", "--no-edit", "--no-commit", "main")
    (repo.path / "d_txt").write_text("sneaked in\n")
    repo.git("add", "-A")
    repo.git("commit", "-q", "--no-edit")
    assert main([old, repo.head(), "main"]) == 1
    assert "sneaked in" in capsys.readouterr().out


def test_a_mode_change_inside_a_merge_is_shown(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    old = _branch_and_main(repo)
    repo.git("merge", "-q", "--no-edit", "--no-commit", "main")
    (repo.path / "c_txt").chmod(0o755)
    repo.git("add", "-A")
    repo.git("commit", "-q", "--no-edit")
    assert main([old, repo.head(), "main"]) == 1
    assert "mode" in capsys.readouterr().out


def test_bytes_that_are_not_utf8_changed_inside_a_merge_are_shown(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    old = _branch_and_main(repo)
    repo.git("merge", "-q", "--no-edit", "--no-commit", "main")
    (repo.path / "latin.txt").write_bytes(b"caf\xe9\n")
    repo.git("add", "-A")
    repo.git("commit", "-q", "--no-edit")
    assert main([old, repo.head(), "main"]) == 1
    assert "latin.txt" in capsys.readouterr().out


def test_a_lost_last_newline_inside_a_merge_is_shown(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    old = _branch_and_main(repo)
    repo.git("merge", "-q", "--no-edit", "--no-commit", "main")
    (repo.path / "c_txt").write_text("new")
    repo.git("add", "-A")
    repo.git("commit", "-q", "--no-edit")
    assert main([old, repo.head(), "main"]) == 1
    assert "No newline at end of file" in capsys.readouterr().out


def test_a_commit_that_is_not_a_merge_is_listed(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    old = _branch_and_main(repo)
    repo.git("merge", "-q", "--no-edit", "main")
    repo.commit("one more change", e_txt="e\n")
    assert main([old, repo.head(), "main"]) == 1
    out = capsys.readouterr().out
    assert "a commit that is not a merge" in out
    assert "one more change" in out


def test_a_rebase_cannot_be_judged(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    old = _branch_and_main(repo)
    repo.git("rebase", "-q", "main")
    assert main([old, repo.head(), "main"]) == 1
    assert capsys.readouterr().out.startswith("CANNOT JUDGE")


def test_a_merge_the_other_way_round_cannot_be_judged(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    old = _branch_and_main(repo)
    repo.git("checkout", "-q", "main")
    repo.git("merge", "-q", "--no-edit", "feature")
    assert main([old, repo.head(), "main"]) == 1
    assert capsys.readouterr().out.startswith("CANNOT JUDGE")


def test_an_unknown_revision_cannot_be_judged(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    old = _branch_and_main(repo)
    assert main([old, "not-a-ref", "main"]) == 1
    assert "CANNOT JUDGE" in capsys.readouterr().out


def test_an_old_git_cannot_be_judged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(compare_changes, "_git", lambda *args: b"git version 2.35.9\n")
    with pytest.raises(CannotJudge, match=r"2\.36"):
        check_git_version()


def test_the_script_runs_from_the_command_line(repo: Repo) -> None:
    old = _branch_and_main(repo)
    repo.git("merge", "-q", "--no-edit", "main")
    script = Path(__file__).resolve().parent.parent / "scripts" / "compare_changes.py"
    done = subprocess.run(
        [sys.executable, str(script), old, repo.head(), "main"],
        cwd=repo.path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0
    assert done.stdout.startswith("SAME")


def _merge_with_a_gitlink(repo: Repo) -> str:
    first = _branch_and_main(repo)
    modules = '[submodule "sub"]\n\tpath = sub\n\turl = https://example.com/sub.git\n'
    old = repo.commit("declare the submodule", **{".gitmodules": modules})
    repo.git("merge", "-q", "--no-edit", "--no-commit", "main")
    repo.git("update-index", "--add", "--cacheinfo", f"160000,{first},sub")
    repo.git("commit", "-q", "--no-edit")
    return old


def test_a_submodule_change_inside_a_merge_is_shown(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    old = _merge_with_a_gitlink(repo)
    assert main([old, repo.head(), "main"]) == 1
    assert "sub" in capsys.readouterr().out


def test_the_users_git_settings_cannot_hide_a_change(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    old = _merge_with_a_gitlink(repo)
    config = tmp_path / "user.gitconfig"
    config.write_text("[diff]\n\tignoreSubmodules = all\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    assert main([old, repo.head(), "main"]) == 1
    assert "sub" in capsys.readouterr().out


def test_the_repositorys_git_settings_cannot_hide_a_change(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    old = _merge_with_a_gitlink(repo)
    repo.git("config", "diff.ignoreSubmodules", "all")
    assert main([old, repo.head(), "main"]) == 1
    assert "sub" in capsys.readouterr().out


def test_a_side_branch_merged_cleanly_but_not_in_the_base_is_listed(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    old = _branch_and_main(repo)
    fork = repo.git("merge-base", "main", "feature")
    repo.git("checkout", "-q", "-b", "side", fork)
    repo.commit("nobody reviewed this", e_txt="e\n")
    repo.git("checkout", "-q", "feature")
    repo.git("merge", "-q", "--no-edit", "main")
    repo.git("merge", "-q", "--no-edit", "side")
    assert main([old, repo.head(), "main"]) == 1
    out = capsys.readouterr().out
    assert out.startswith("DIFFERENT")
    assert "nobody reviewed this" in out
    assert "not in NEW_BASE" in out


def test_a_base_that_the_new_head_does_not_hold_cannot_be_judged(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    old = _branch_and_main(repo)
    assert main([old, old, "main"]) == 1
    assert "NEW_BASE is not part of NEW_HEAD" in capsys.readouterr().out

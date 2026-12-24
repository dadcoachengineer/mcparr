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


def run_check(repo: Repo, old: str, *base: str, head: str | None = None) -> int:
    """The check with origin/main set to the local main, as it is on a clone."""
    repo.git("update-ref", "refs/remotes/origin/main", "main")
    return main([old, head or repo.head(), *base])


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
    assert run_check(repo, old) == 0
    assert capsys.readouterr().out.startswith("SAME: 1 merge(s)")


def test_the_same_head_twice_is_same(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    old = _branch_and_main(repo)
    assert run_check(repo, old, repo.git("merge-base", "main", old), head=old) == 0
    assert "SAME, measured against" in capsys.readouterr().out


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
    assert run_check(repo, old) == 1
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
    assert run_check(repo, old) == 1
    assert "sneaked in" in capsys.readouterr().out


def test_a_mode_change_inside_a_merge_is_shown(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    old = _branch_and_main(repo)
    repo.git("merge", "-q", "--no-edit", "--no-commit", "main")
    (repo.path / "c_txt").chmod(0o755)
    repo.git("add", "-A")
    repo.git("commit", "-q", "--no-edit")
    assert run_check(repo, old) == 1
    assert "mode" in capsys.readouterr().out


def test_bytes_that_are_not_utf8_changed_inside_a_merge_are_shown(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    old = _branch_and_main(repo)
    repo.git("merge", "-q", "--no-edit", "--no-commit", "main")
    (repo.path / "latin.txt").write_bytes(b"caf\xe9\n")
    repo.git("add", "-A")
    repo.git("commit", "-q", "--no-edit")
    assert run_check(repo, old) == 1
    assert "latin.txt" in capsys.readouterr().out


def test_a_lost_last_newline_inside_a_merge_is_shown(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    old = _branch_and_main(repo)
    repo.git("merge", "-q", "--no-edit", "--no-commit", "main")
    (repo.path / "c_txt").write_text("new")
    repo.git("add", "-A")
    repo.git("commit", "-q", "--no-edit")
    assert run_check(repo, old) == 1
    assert "No newline at end of file" in capsys.readouterr().out


def test_a_commit_that_is_not_a_merge_is_listed(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    old = _branch_and_main(repo)
    repo.git("merge", "-q", "--no-edit", "main")
    repo.commit("one more change", e_txt="e\n")
    assert run_check(repo, old) == 1
    out = capsys.readouterr().out
    assert "a commit that is not a merge" in out
    assert "one more change" in out


def test_a_rebase_cannot_be_judged(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    old = _branch_and_main(repo)
    repo.git("rebase", "-q", "main")
    assert run_check(repo, old) == 1
    assert capsys.readouterr().out.startswith("CANNOT JUDGE")


def test_a_merge_the_other_way_round_cannot_be_judged(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    old = _branch_and_main(repo)
    repo.git("checkout", "-q", "main")
    repo.git("merge", "-q", "--no-edit", "feature")
    assert run_check(repo, old) == 1
    assert capsys.readouterr().out.startswith("CANNOT JUDGE")


def test_an_unknown_revision_cannot_be_judged(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    old = _branch_and_main(repo)
    assert run_check(repo, old, head="not-a-ref") == 1
    assert "CANNOT JUDGE" in capsys.readouterr().out


def test_an_old_git_cannot_be_judged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(compare_changes, "_git", lambda *args: b"git version 2.35.9\n")
    with pytest.raises(CannotJudge, match=r"2\.36"):
        check_git_version()


def test_the_script_runs_from_the_command_line(repo: Repo) -> None:
    old = _branch_and_main(repo)
    repo.git("merge", "-q", "--no-edit", "main")
    repo.git("update-ref", "refs/remotes/origin/main", "main")
    script = Path(__file__).resolve().parent.parent / "scripts" / "compare_changes.py"
    done = subprocess.run(
        [sys.executable, str(script), old, repo.head()],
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
    assert run_check(repo, old) == 1
    assert "sub" in capsys.readouterr().out


def test_a_merge_driver_in_the_users_configuration_does_not_change_the_answer(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    numbered = "".join(f"line {n}\n" for n in range(1, 21))
    repo.commit("base", a_txt=numbered, **{".gitattributes": "a_txt merge=mine\n"})
    repo.git("checkout", "-q", "-b", "feature")
    old = repo.commit("feature", a_txt=numbered.replace("line 3\n", "THREE\n"))
    repo.git("checkout", "-q", "main")
    repo.commit("main", a_txt=numbered.replace("line 18\n", "EIGHTEEN\n"))
    repo.git("checkout", "-q", "feature")
    repo.git("merge", "-q", "--no-edit", "main")
    config = tmp_path / "user.gitconfig"
    config.write_text('[merge "mine"]\n\tdriver = true\n')
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    assert run_check(repo, old) == 0
    assert capsys.readouterr().out.startswith("SAME: 1 merge(s)")


def test_the_repositorys_git_settings_cannot_hide_a_change(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    old = _merge_with_a_gitlink(repo)
    repo.git("config", "diff.ignoreSubmodules", "all")
    assert run_check(repo, old) == 1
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
    assert run_check(repo, old) == 1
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


def test_a_submodule_hidden_by_gitmodules_is_still_shown(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    first = _branch_and_main(repo)
    modules = '[submodule "sub"]\n\tpath = sub\n\turl = https://example.com/s.git\n\tignore = all\n'
    old = repo.commit("declare the submodule", **{".gitmodules": modules})
    repo.git("merge", "-q", "--no-edit", "--no-commit", "main")
    repo.git("update-index", "--add", "--cacheinfo", f"160000,{first},sub")
    repo.git("commit", "-q", "--no-edit")
    assert run_check(repo, old) == 1
    assert "sub" in capsys.readouterr().out


def test_an_external_diff_program_does_not_touch_a_remerge_diff(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    old = _branch_and_main(repo)
    repo.git("merge", "-q", "--no-edit", "--no-commit", "main")
    (repo.path / "d_txt").write_text("sneaked in\n")
    repo.git("add", "-A")
    repo.git("commit", "-q", "--no-edit")
    repo.git("config", "diff.external", "true")
    assert run_check(repo, old) == 1
    assert "sneaked in" in capsys.readouterr().out


def test_a_text_conversion_cannot_hide_a_change(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    old = _branch_and_main(repo)
    repo.git("merge", "-q", "--no-edit", "--no-commit", "main")
    (repo.path / "d.dat").write_text("sneaked in\n")
    (repo.path / ".gitattributes").write_text("*.dat diff=hide\n")
    repo.git("add", "-A")
    repo.git("commit", "-q", "--no-edit")
    repo.git("config", "diff.hide.textconv", "echo nothing #")
    assert run_check(repo, old) == 1
    assert "sneaked in" in capsys.readouterr().out


def test_an_octopus_merge_that_brings_in_a_side_branch_is_listed(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    old = _branch_and_main(repo)
    repo.git("checkout", "-q", "-b", "side", old)
    repo.commit("nobody reviewed this", e_txt="e\n")
    repo.git("checkout", "-q", "feature")
    repo.commit("feature moves on", f_txt="f\n")
    repo.git("merge", "-q", "--no-edit", "main", "side")
    assert len(repo.git("rev-list", "--parents", "-n1", "HEAD").split()) == 4
    assert run_check(repo, old) == 1
    assert "nobody reviewed this" in capsys.readouterr().out


def test_without_origin_main_a_base_has_to_be_named(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    old = _branch_and_main(repo)
    repo.git("merge", "-q", "--no-edit", "main")
    assert main([old, repo.head()]) == 1
    assert "CANNOT JUDGE" in capsys.readouterr().out


def test_a_base_named_as_the_new_head_is_refused(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    old = _branch_and_main(repo)
    repo.git("checkout", "-q", "-b", "side", old)
    repo.commit("nobody reviewed this", e_txt="e\n")
    repo.git("checkout", "-q", "feature")
    repo.git("merge", "-q", "--no-edit", "main")
    repo.git("merge", "-q", "--no-edit", "side")
    assert run_check(repo, old, repo.head()) == 1
    assert "NEW_BASE is NEW_HEAD" in capsys.readouterr().out


def test_a_base_on_the_branch_since_the_old_head_is_refused(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    old = _branch_and_main(repo)
    repo.git("merge", "-q", "--no-edit", "main")
    merge = repo.head()
    repo.commit("more", e_txt="e\n")
    assert run_check(repo, old, merge) == 1
    assert "NEW_BASE is NEW_HEAD, or a commit of the branch" in capsys.readouterr().out


def test_the_tip_of_a_side_branch_is_refused_as_a_base(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    old = _branch_and_main(repo)
    repo.git("checkout", "-q", "-b", "side", old)
    tip = repo.commit("nobody reviewed this", e_txt="e\n")
    repo.git("checkout", "-q", "feature")
    repo.git("merge", "-q", "--no-edit", "main")
    repo.git("merge", "-q", "--no-edit", "side")
    assert run_check(repo, old, tip) == 1
    assert "holds OLD_HEAD" in capsys.readouterr().out

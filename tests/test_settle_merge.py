"""Tests for scripts/settle_merge.py, on real small git repositories in tmp_path."""

import os
import subprocess
from pathlib import Path

import pytest

from settle_merge import Hunk, Left, main, parse, settle_text

ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
}
Files = dict[str, str | None]


def _git(path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],  # noqa: S607
        cwd=path,
        env={**os.environ, **ENV},
        capture_output=True,
        text=True,
        check=False,
    )


def _commit(path: Path, files: Files, message: str) -> None:
    for name, content in files.items():
        target = path / name
        if content is None:
            target.unlink()
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    _git(path, "add", "-A")
    assert _git(path, "commit", "-q", "-m", message).returncode == 0


def conflict(
    tmp_path: Path, base: Files, ours: Files, theirs: Files, style: str | None = None
) -> Path:
    """A repository in the middle of a merge of ``theirs`` into ``ours``, with conflicts."""
    _git(tmp_path, "init", "-q", "-b", "main")
    if style:
        _git(tmp_path, "config", "merge.conflictStyle", style)
    _commit(tmp_path, base, "base")
    _git(tmp_path, "switch", "-q", "-c", "other")
    _commit(tmp_path, theirs, "theirs")
    _git(tmp_path, "switch", "-q", "main")
    _commit(tmp_path, ours, "ours")
    assert _git(tmp_path, "merge", "other", "--no-edit").returncode != 0
    return tmp_path


def run(path: Path, *args: str) -> int:
    old = Path.cwd()
    os.chdir(path)
    try:
        return main(list(args))
    finally:
        os.chdir(old)


def unmerged(path: Path) -> list[str]:
    done = _git(path, "diff", "--name-only", "--diff-filter=U")
    return done.stdout.split()


def text(path: Path, name: str) -> str:
    return (path / name).read_text()


BASE_LOG = (
    "# Changelog\n\nintro\n\n## Unreleased\n\n"
    "- alpha entry\n- beta entry\n- gamma entry\n- delta entry\n\n## 0.5.0\n\n- old entry\n"
)


def log(unreleased: str, released: str = "- old entry\n") -> str:
    return f"# Changelog\n\nintro\n\n## Unreleased\n\n{unreleased}\n## 0.5.0\n\n{released}"


def test_both_sides_added_entries_keeps_ours_then_theirs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = log("- alpha entry\n")
    repo = conflict(
        tmp_path,
        {"CHANGELOG.md": base},
        {"CHANGELOG.md": log("- alpha entry\n- ours entry\n")},
        {"CHANGELOG.md": log("- alpha entry\n- theirs entry\n")},
    )
    assert run(repo) == 0
    assert text(repo, "CHANGELOG.md") == log("- alpha entry\n- ours entry\n- theirs entry\n")
    assert "settled CHANGELOG.md: both added list items" in capsys.readouterr().out


def test_nothing_is_staged_or_committed(tmp_path: Path) -> None:
    repo = conflict(
        tmp_path,
        {"CHANGELOG.md": log("- a\n")},
        {"CHANGELOG.md": log("- a\n- ours\n")},
        {"CHANGELOG.md": log("- a\n- theirs\n")},
    )
    head = _git(repo, "rev-parse", "HEAD").stdout
    run(repo)
    assert unmerged(repo) == ["CHANGELOG.md"]
    assert _git(repo, "rev-parse", "HEAD").stdout == head
    assert _git(repo, "rev-parse", "-q", "--verify", "MERGE_HEAD").returncode == 0


def test_both_sides_added_the_same_entry_keeps_it_once(tmp_path: Path) -> None:
    repo = conflict(
        tmp_path,
        {"CHANGELOG.md": log("- a\n")},
        {"CHANGELOG.md": log("- a\n- same\n- ours\n")},
        {"CHANGELOG.md": log("- a\n- same\n- theirs\n")},
    )
    assert run(repo) == 0
    assert text(repo, "CHANGELOG.md").count("- same") == 1
    assert "- ours\n- theirs\n" in text(repo, "CHANGELOG.md")


def test_both_changed_the_same_entry_is_left_untouched(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = conflict(
        tmp_path,
        {"CHANGELOG.md": BASE_LOG},
        {"CHANGELOG.md": BASE_LOG.replace("beta entry", "beta by ours")},
        {"CHANGELOG.md": BASE_LOG.replace("beta entry", "beta by theirs")},
    )
    before = text(repo, "CHANGELOG.md")
    assert run(repo) == 1
    assert text(repo, "CHANGELOG.md") == before
    assert "left    CHANGELOG.md: the hunk at line" in capsys.readouterr().out


@pytest.mark.parametrize("ours_moves", [False, True])
def test_an_entry_reworded_on_one_side_and_moved_on_the_other(
    tmp_path: Path, ours_moves: bool
) -> None:
    moved = BASE_LOG.replace("- beta entry\n", "").replace(
        "- delta entry\n", "- delta entry\n- beta entry\n"
    )
    reworded = BASE_LOG.replace("beta entry", "beta entry, reworded")
    repo = conflict(
        tmp_path,
        {"CHANGELOG.md": BASE_LOG},
        {"CHANGELOG.md": moved if ours_moves else reworded},
        {"CHANGELOG.md": reworded if ours_moves else moved},
    )
    assert run(repo) == 0
    expected = BASE_LOG.replace("- beta entry\n", "").replace(
        "- delta entry\n", "- delta entry\n- beta entry, reworded\n"
    )
    assert text(repo, "CHANGELOG.md") == expected


def test_a_reworded_entry_whose_moved_copy_was_also_edited_is_left(tmp_path: Path) -> None:
    moved = BASE_LOG.replace("- beta entry\n", "").replace(
        "- delta entry\n", "- delta entry\n- beta entry (edited)\n"
    )
    repo = conflict(
        tmp_path,
        {"CHANGELOG.md": BASE_LOG},
        {"CHANGELOG.md": BASE_LOG.replace("beta entry", "beta entry, reworded")},
        {"CHANGELOG.md": moved},
    )
    before = text(repo, "CHANGELOG.md")
    assert run(repo) == 1
    assert text(repo, "CHANGELOG.md") == before


@pytest.mark.parametrize("style", ["merge", "diff3"])
def test_two_unreleased_headings_become_one(tmp_path: Path, style: str) -> None:
    released = "# Changelog\n\nintro\n\n## 0.5.0\n\n- old entry\n"
    section = "## Unreleased\n\n{}\n\n"
    repo = conflict(
        tmp_path,
        {"CHANGELOG.md": released},
        {"CHANGELOG.md": released.replace("## 0.5.0", section.format("- ours entry") + "## 0.5.0")},
        {
            "CHANGELOG.md": released.replace(
                "## 0.5.0", section.format("- theirs entry") + "## 0.5.0"
            )
        },
        style=style,
    )
    assert run(repo) == 0
    assert text(repo, "CHANGELOG.md") == log("- ours entry\n- theirs entry\n")
    assert text(repo, "CHANGELOG.md").count("## Unreleased") == 1


def test_two_headings_that_git_merged_without_a_conflict_become_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _git(tmp_path, "init", "-q", "-b", "main")
    two = "# Changelog\n\n## Unreleased\n\n- a\n\n## Unreleased\n\n- b\n\n## 0.5.0\n\n- old\n"
    _commit(tmp_path, {"CHANGELOG.md": two}, "two headings")
    assert run(tmp_path) == 0
    assert (
        text(tmp_path, "CHANGELOG.md")
        == "# Changelog\n\n## Unreleased\n\n- a\n- b\n\n## 0.5.0\n\n- old\n"
    )
    assert "one '## Unreleased' heading" in capsys.readouterr().out


def test_headings_with_another_section_between_are_left(tmp_path: Path) -> None:
    odd = "## Unreleased\n\n- a\n\n## 0.5.0\n\n- x\n\n## Unreleased\n\n- b\n"
    with pytest.raises(Left, match="not next to each other"):
        settle_text("CHANGELOG.md", odd + "")


def test_a_list_both_sides_extended(tmp_path: Path) -> None:
    base = "# Notes\n\n- one\n- two\n\nEnd.\n"
    repo = conflict(
        tmp_path,
        {"docs/list.md": base},
        {"docs/list.md": base.replace("- two\n", "- two\n- ours\n")},
        {"docs/list.md": base.replace("- two\n", "- two\n- theirs\n")},
    )
    assert run(repo) == 0
    assert text(repo, "docs/list.md") == "# Notes\n\n- one\n- two\n- ours\n- theirs\n\nEnd.\n"


def test_a_sorted_list_that_would_end_unsorted_is_left(tmp_path: Path) -> None:
    base = "- apple\n- cherry\n- mango\n"
    repo = conflict(
        tmp_path,
        {"fruit.md": base},
        {"fruit.md": base + "- zucchini\n"},
        {"fruit.md": base + "- banana\n"},
    )
    before = text(repo, "fruit.md")
    assert run(repo) == 1
    assert text(repo, "fruit.md") == before


TABLE = "| Name | Notes |\n|---|---|\n| a | one |\n| b | two |\n| c | three |\n"


def test_table_rows_each_side_changed_a_different_row(tmp_path: Path) -> None:
    repo = conflict(
        tmp_path,
        {"docs/t.md": TABLE},
        {"docs/t.md": TABLE.replace("one", "ONE")},
        {"docs/t.md": TABLE.replace("two", "TWO")},
    )
    assert run(repo) == 0
    assert text(repo, "docs/t.md") == TABLE.replace("one", "ONE").replace("two", "TWO")


def test_a_table_row_both_sides_changed_is_left(tmp_path: Path) -> None:
    repo = conflict(
        tmp_path,
        {"docs/t.md": TABLE},
        {"docs/t.md": TABLE.replace("two", "ours")},
        {"docs/t.md": TABLE.replace("two", "theirs")},
    )
    before = text(repo, "docs/t.md")
    assert run(repo) == 1
    assert text(repo, "docs/t.md") == before


def test_table_rows_both_sides_added(tmp_path: Path) -> None:
    repo = conflict(
        tmp_path,
        {"docs/t.md": TABLE},
        {"docs/t.md": TABLE + "| ours | x |\n"},
        {"docs/t.md": TABLE + "| theirs | y |\n"},
    )
    assert run(repo) == 0
    assert text(repo, "docs/t.md").endswith("| c | three |\n| ours | x |\n| theirs | y |\n")


def test_no_conflict_at_all_is_a_quiet_success(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _git(tmp_path, "init", "-q", "-b", "main")
    _commit(tmp_path, {"a.md": "x\n"}, "one")
    assert run(tmp_path) == 0
    assert capsys.readouterr().out == "no conflicted files\n"


def test_a_file_it_does_not_know_is_left_and_named(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = "a = 1\nb = 2\n"
    repo = conflict(
        tmp_path,
        {"code.py": base, "list.md": "- a\n"},
        {"code.py": "a = 1\nb = 3\n", "list.md": "- a\n- ours\n"},
        {"code.py": "a = 1\nb = 4\n", "list.md": "- a\n- theirs\n"},
    )
    before = text(repo, "code.py")
    assert run(repo) == 1
    assert text(repo, "code.py") == before
    out = capsys.readouterr().out
    assert "left    code.py: not a file type it knows" in out
    assert "settled list.md" in out


def test_a_deleted_file_has_no_markers_and_is_left(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = conflict(
        tmp_path,
        {"gone.md": "- a\n", "keep.md": "x\n"},
        {"gone.md": "- a\n- changed\n"},
        {"gone.md": None},
    )
    assert run(repo) == 1
    assert "left    gone.md: no conflict markers" in capsys.readouterr().out


def test_one_hunk_it_cannot_settle_leaves_the_whole_file_untouched(tmp_path: Path) -> None:
    base = "- a\n\ntext\n\n- b\n\nmore text\n\n- c\n"
    repo = conflict(
        tmp_path,
        {"mixed.md": base},
        {
            "mixed.md": base.replace("- a\n", "- a\n- ours\n").replace(
                "text\n\n- b", "ours text\n\n- b"
            )
        },
        {
            "mixed.md": base.replace("- a\n", "- a\n- theirs\n").replace(
                "text\n\n- b", "theirs text\n\n- b"
            )
        },
    )
    before = text(repo, "mixed.md")
    assert run(repo) == 1
    assert text(repo, "mixed.md") == before


def test_plain_markers_are_settled_with_the_base_from_the_index(tmp_path: Path) -> None:
    base = TABLE
    repo = conflict(
        tmp_path,
        {"docs/t.md": base},
        {"docs/t.md": base.replace("one", "ONE")},
        {"docs/t.md": base.replace("two", "TWO")},
        style="merge",
    )
    assert "|||||||" not in text(repo, "docs/t.md")
    assert run(repo) == 0
    assert text(repo, "docs/t.md") == base.replace("one", "ONE").replace("two", "TWO")


def test_plain_markers_edited_by_hand_are_left(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = conflict(
        tmp_path,
        {"docs/t.md": TABLE},
        {"docs/t.md": TABLE.replace("one", "ONE")},
        {"docs/t.md": TABLE.replace("two", "TWO")},
        style="merge",
    )
    (repo / "docs/t.md").write_text(text(repo, "docs/t.md").replace("| a |", "| edited |"))
    before = text(repo, "docs/t.md")
    assert run(repo) == 1
    assert text(repo, "docs/t.md") == before
    assert "differ from the conflict git rebuilds" in capsys.readouterr().out


def test_plain_markers_of_an_add_add_conflict_use_an_empty_base(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q", "-b", "main")
    _commit(tmp_path, {"keep.md": "x\n"}, "base")
    _git(tmp_path, "switch", "-q", "-c", "other")
    _commit(tmp_path, {"new.md": "- theirs\n"}, "theirs")
    _git(tmp_path, "switch", "-q", "main")
    _commit(tmp_path, {"new.md": "- ours\n"}, "ours")
    assert _git(tmp_path, "merge", "other", "--no-edit").returncode != 0
    assert run(tmp_path) == 0
    assert text(tmp_path, "new.md") == "- ours\n- theirs\n"


def test_counts_both_sides_changed_take_theirs_and_say_so(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    readme = "MCParr has 20 tools across these 5 apps.\n"
    repo = conflict(
        tmp_path,
        {"README.md": readme},
        {"README.md": "MCParr has 21 tools across these 6 apps.\n"},
        {"README.md": "MCParr has 22 tools across these 7 apps.\n"},
    )
    assert run(repo) == 0
    assert text(repo, "README.md") == "MCParr has 22 tools across these 7 apps.\n"
    assert "run sync_counts.py" in capsys.readouterr().out


def test_numbers_that_are_not_a_stated_count_are_left(tmp_path: Path) -> None:
    repo = conflict(
        tmp_path,
        {"README.md": "Version 1.2.3 is out.\n"},
        {"README.md": "Version 1.2.4 is out.\n"},
        {"README.md": "Version 1.3.0 is out.\n"},
    )
    assert run(repo) == 1


def test_dry_run_writes_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = conflict(
        tmp_path,
        {"list.md": "- a\n"},
        {"list.md": "- a\n- ours\n"},
        {"list.md": "- a\n- theirs\n"},
    )
    before = text(repo, "list.md")
    assert run(repo, "--dry-run") == 0
    assert text(repo, "list.md") == before
    assert "would settle list.md" in capsys.readouterr().out


def test_it_runs_from_a_folder_inside_the_repository(tmp_path: Path) -> None:
    repo = conflict(
        tmp_path,
        {"docs/list.md": "- a\n"},
        {"docs/list.md": "- a\n- ours\n"},
        {"docs/list.md": "- a\n- theirs\n"},
    )
    assert run(repo / "docs") == 0
    assert text(repo, "docs/list.md") == "- a\n- ours\n- theirs\n"


def test_a_named_file_is_settled_relative_to_the_current_folder(tmp_path: Path) -> None:
    repo = conflict(
        tmp_path,
        {"docs/list.md": "- a\n"},
        {"docs/list.md": "- a\n- ours\n"},
        {"docs/list.md": "- a\n- theirs\n"},
    )
    assert run(repo / "docs", "list.md") == 0


def test_outside_a_repository_it_stops(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    assert run(tmp_path) == 1
    assert "not inside a git repository" in capsys.readouterr().err


def test_a_hunk_with_a_stray_equals_line_is_not_parsed() -> None:
    assert parse("Title\n=======\ntext\n") is None
    assert parse("<<<<<<< a\nx\n") is None


def test_parse_reads_diff3_hunks() -> None:
    text_ = "a\n<<<<<<< ours\no\n||||||| base\nb\n=======\nt\n>>>>>>> theirs\nz\n"
    parts = parse(text_)
    assert parts is not None
    hunk = parts[1]
    assert isinstance(hunk, Hunk)
    assert (hunk.ours, hunk.base, hunk.theirs, hunk.line) == (["o\n"], ["b\n"], ["t\n"], 2)


def test_a_count_line_that_also_changed_a_word_is_left(tmp_path: Path) -> None:
    readme = "MCParr has 20 tools across these 5 apps.\n"
    repo = conflict(
        tmp_path,
        {"README.md": readme},
        {"README.md": "MCParr has 21 tools across these 6 apps, and more.\n"},
        {"README.md": "MCParr has 22 tools across these 7 apps.\n"},
    )
    assert run(repo) == 1


def test_a_count_line_where_ours_also_changed_another_number_is_left(tmp_path: Path) -> None:
    line = "Python {} and MCParr has {} tools across these {} apps.\n"
    repo = conflict(
        tmp_path,
        {"README.md": line.format("3.12", 20, 5)},
        {"README.md": line.format("3.13", 21, 6)},
        {"README.md": line.format("3.12", 22, 7)},
    )
    before = text(repo, "README.md")
    assert run(repo) == 1
    assert text(repo, "README.md") == before


def test_a_count_line_where_only_the_counts_differ_in_two_places_is_settled(
    tmp_path: Path,
) -> None:
    lines = "An MCP server for {} apps.\nMCParr has {} tools across these {} apps.\n"
    repo = conflict(
        tmp_path,
        {"README.md": lines.format(5, 20, 5)},
        {"README.md": lines.format(6, 21, 6)},
        {"README.md": lines.format(7, 22, 7)},
    )
    assert run(repo) == 0
    assert text(repo, "README.md") == lines.format(7, 22, 7)


RELEASED_COPY = "- beta entry\n"


@pytest.mark.parametrize("theirs_moves", [False, True])
def test_an_entry_that_an_old_release_also_holds_is_not_taken_for_the_moved_one(
    tmp_path: Path, theirs_moves: bool
) -> None:
    base = log("- alpha entry\n- beta entry\n- gamma entry\n- delta entry\n", RELEASED_COPY)
    gone = base.replace("- beta entry\n- gamma", "- gamma")
    if theirs_moves:
        gone = gone.replace("- delta entry\n", "- delta entry\n- beta entry\n")
    repo = conflict(
        tmp_path,
        {"CHANGELOG.md": base},
        {"CHANGELOG.md": base.replace("- beta entry\n- gamma", "- beta reworded\n- gamma")},
        {"CHANGELOG.md": gone},
    )
    before = text(repo, "CHANGELOG.md")
    assert run(repo) == 1
    assert text(repo, "CHANGELOG.md") == before
    assert RELEASED_COPY in before


def test_a_moved_entry_that_is_not_found_once_is_left_even_if_the_index_says_so() -> None:
    marked = (
        "## Unreleased\n\n- a\n<<<<<<< HEAD\n- b reworded\n||||||| base\n- b\n=======\n"
        ">>>>>>> other\n- c\n"
    )
    index = ("## Unreleased\n\n- a\n- b\n- c\n", "## Unreleased\n\n- a\n- b\n- c\n", "- a\n- b\n")
    with pytest.raises(Left, match="not found once"):
        settle_text("CHANGELOG.md", marked, index)


def test_a_moved_entry_with_no_index_versions_is_left() -> None:
    marked = (
        "## Unreleased\n\n- a\n<<<<<<< HEAD\n- b reworded\n||||||| base\n- b\n=======\n"
        ">>>>>>> other\n- c\n- b\n"
    )
    with pytest.raises(Left, match="can't be checked"):
        settle_text("CHANGELOG.md", marked, None)


def test_windows_line_ends_are_kept(tmp_path: Path) -> None:
    base = "# Notes\r\n\r\n- one\r\n\r\nEnd.\r\n"
    repo = conflict(
        tmp_path,
        {"docs/list.md": base},
        {"docs/list.md": base.replace("- one\r\n", "- one\r\n- ours\r\n")},
        {"docs/list.md": base.replace("- one\r\n", "- one\r\n- theirs\r\n")},
    )
    assert run(repo) == 0
    expected = base.replace("- one\r\n", "- one\r\n- ours\r\n- theirs\r\n")
    assert (repo / "docs/list.md").read_bytes() == expected.encode()


def test_two_headings_in_a_file_with_windows_line_ends_become_one_with_the_same_ends(
    tmp_path: Path,
) -> None:
    _git(tmp_path, "init", "-q", "-b", "main")
    two = "# C\r\n\r\n## Unreleased\r\n\r\n- a\r\n\r\n## Unreleased\r\n\r\n- b\r\n\r\n## 0.5.0\r\n"
    _commit(tmp_path, {"CHANGELOG.md": two}, "two")
    assert run(tmp_path) == 0
    one = "# C\r\n\r\n## Unreleased\r\n\r\n- a\r\n- b\r\n\r\n## 0.5.0\r\n"
    assert (tmp_path / "CHANGELOG.md").read_bytes() == one.encode()


def test_a_file_outside_the_repository_is_named_in_one_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    outside = tmp_path / "outside.md"
    outside.write_text("- a\n")
    assert run(repo, str(outside)) == 1
    assert capsys.readouterr().err == "a file is outside the repository\n"

"""Tests for scripts/sync_counts.py, on small copies of the documents in tmp_path."""

from pathlib import Path

import pytest

from sync_counts import (
    NAMED_ON_THE_SITE,
    PLACES,
    expected_counts,
    find_stated,
    main,
    problems,
    sync,
)

COUNTS = {"apps": 7, "tools": 31, "others": 3}

README = """# Example

An MCP server for 5 apps.

MCParr has 20 tools
across these 5 apps.
"""
SITE = """<meta content="Plex and 9 other self-hosted apps.">
<h2>5 services, 20 tools</h2>
<p>Plex and 9 other
self-hosted apps.</p>
"""


def _docs(tmp_path: Path, readme: str = README, site: str = SITE) -> Path:
    (tmp_path / "site").mkdir()
    (tmp_path / "README.md").write_text(readme, encoding="utf-8")
    (tmp_path / "site" / "index.html").write_text(site, encoding="utf-8")
    return tmp_path


def test_sync_sets_every_stated_count_even_across_a_line_break(tmp_path: Path) -> None:
    root = _docs(tmp_path)
    assert sync(root, COUNTS) == ["README.md", "site/index.html"]
    readme = (root / "README.md").read_text(encoding="utf-8")
    site = (root / "site" / "index.html").read_text(encoding="utf-8")
    assert "MCP server for 7 apps" in readme
    assert "MCParr has 31 tools\nacross these 7 apps." in readme
    assert "7 services, 31 tools" in site
    assert site.count("and 3 other") == 2  # both sentences, one of them wrapped
    assert problems(root, COUNTS) == []


def test_sync_changes_nothing_but_the_numbers(tmp_path: Path) -> None:
    root = _docs(tmp_path)
    sync(root, COUNTS)
    after = (root / "README.md").read_text(encoding="utf-8")
    assert after == README.replace("5 apps", "7 apps").replace("20 tools", "31 tools")


def test_sync_twice_changes_nothing_the_second_time(tmp_path: Path) -> None:
    root = _docs(tmp_path)
    sync(root, COUNTS)
    assert sync(root, COUNTS) == []


def test_a_document_that_is_right_is_not_rewritten(tmp_path: Path) -> None:
    right = README.replace("5 apps", "7 apps").replace("20 tools", "31 tools")
    root = _docs(tmp_path, readme=right)
    assert sync(root, COUNTS) == ["site/index.html"]


def test_check_lists_what_is_wrong_and_changes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _docs(tmp_path)
    assert main(["--check", "--root", str(root)]) == 1
    assert (root / "README.md").read_text(encoding="utf-8") == README
    assert "README.md: states 5 apps" in capsys.readouterr().err


def test_a_place_whose_sentence_was_reworded_fails_and_nothing_is_written(tmp_path: Path) -> None:
    root = _docs(tmp_path, readme="MCParr has 20 tools across these 5 apps.\nNo intro.\n")
    with pytest.raises(LookupError, match=r"README\.md: no longer states"):
        sync(root, COUNTS)
    assert (root / "site" / "index.html").read_text(encoding="utf-8") == SITE
    assert any("no longer states" in line for line in problems(root, COUNTS))


def test_main_exits_one_and_writes_nothing_when_a_place_is_missing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _docs(tmp_path, site="nothing here\n")
    assert main(["--root", str(root)]) == 1
    assert "nothing changed" in capsys.readouterr().err
    assert (root / "README.md").read_text(encoding="utf-8") == README


def test_the_repository_documents_state_the_counts_of_the_code(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["--check"]) == 0
    assert "counts are right" in capsys.readouterr().out


def test_main_without_check_writes_and_names_each_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _docs(tmp_path)
    assert main(["--root", str(root)]) == 0
    out = capsys.readouterr().out
    assert "updated README.md" in out
    assert "updated site/index.html" in out
    assert main(["--check", "--root", str(root)]) == 0


def test_the_site_counts_the_apps_it_does_not_name() -> None:
    counts = expected_counts()
    assert counts["others"] == counts["apps"] - NAMED_ON_THE_SITE


def test_every_place_finds_its_sentence_in_the_repository_documents() -> None:
    root = Path(__file__).resolve().parent.parent
    for place in PLACES:
        assert find_stated(root, place), place.pattern.pattern


def test_windows_line_ends_survive_a_sync(tmp_path: Path) -> None:
    root = _docs(tmp_path)
    (root / "README.md").write_bytes(README.replace("\n", "\r\n").encode())
    sync(root, COUNTS)
    after = (root / "README.md").read_bytes()
    assert (
        after
        == README.replace("5 apps", "7 apps")
        .replace("20 tools", "31 tools")
        .replace("\n", "\r\n")
        .encode()
    )

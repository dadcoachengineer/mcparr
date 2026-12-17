"""Bounded, non-blocking reads of files MCParr does not control."""

import contextlib
import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from mcparr.files import (
    FileTooLargeError,
    FoundFile,
    NotRegularFileError,
    TooManyEntriesError,
    file_names,
    read_head,
    read_regular,
    read_tail,
    walk_files,
)


def test_a_regular_file_up_to_the_cap(tmp_path: Path) -> None:
    path = tmp_path / "f"
    path.write_bytes(b"x" * 10)
    assert read_regular(path, 10) == b"x" * 10
    with pytest.raises(FileTooLargeError):
        read_regular(path, 9)
    os.symlink(path, tmp_path / "link")
    assert read_regular(tmp_path / "link", 10) == b"x" * 10


def test_a_fifo_is_refused_without_blocking(tmp_path: Path) -> None:
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    with pytest.raises(NotRegularFileError):
        read_regular(fifo, 10)


@pytest.mark.parametrize("target", ["/dev/zero", "/dev/null"])
def test_a_device_is_refused(tmp_path: Path, target: str) -> None:
    os.symlink(target, tmp_path / "dev")
    with pytest.raises(NotRegularFileError):
        read_regular(tmp_path / "dev", 10)


def test_a_directory_and_a_missing_file(tmp_path: Path) -> None:
    with pytest.raises(OSError):  # noqa: PT011 - the platform picks the subclass
        read_regular(tmp_path, 10)
    with pytest.raises(FileNotFoundError):
        read_regular(tmp_path / "missing", 10)


def test_a_small_file_is_read_whole_from_its_tail(tmp_path: Path) -> None:
    path = tmp_path / "log"
    path.write_bytes(b"abc")
    assert read_tail(path, 10) == (b"abc", False)
    assert read_tail(path, 3) == (b"abc", False)


def test_only_the_end_of_a_large_file_is_read(tmp_path: Path) -> None:
    path = tmp_path / "log"
    path.write_bytes(b"0123456789")
    assert read_tail(path, 4) == (b"6789", True)


def test_a_tail_is_read_only_from_a_regular_file(tmp_path: Path) -> None:
    with pytest.raises(NotRegularFileError):
        read_tail(tmp_path, 10)
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    with pytest.raises(NotRegularFileError):
        read_tail(fifo, 10)
    with pytest.raises(FileNotFoundError):
        read_tail(tmp_path / "missing", 10)


def test_a_small_file_is_read_whole_from_its_head(tmp_path: Path) -> None:
    path = tmp_path / "log"
    path.write_bytes(b"abc")
    assert read_head(path, 10) == (b"abc", False)
    assert read_head(path, 3) == (b"abc", False)


def test_only_the_start_of_a_large_file_is_read(tmp_path: Path) -> None:
    path = tmp_path / "log"
    path.write_bytes(b"0123456789")
    assert read_head(path, 4) == (b"0123", True)
    assert read_head(path, 9) == (b"012345678", True)


def test_a_head_is_read_only_from_a_regular_file(tmp_path: Path) -> None:
    with pytest.raises(NotRegularFileError):
        read_head(tmp_path, 10)
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    with pytest.raises(NotRegularFileError):
        read_head(fifo, 10)
    with pytest.raises(FileNotFoundError):
        read_head(tmp_path / "missing", 10)


def test_a_folder_lists_its_regular_files_only(tmp_path: Path) -> None:
    (tmp_path / "b.log").write_text("b")
    (tmp_path / "a.log").write_text("a")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "deep.log").write_text("d")
    (tmp_path / "link.log").symlink_to(tmp_path / "a.log")
    os.mkfifo(tmp_path / "fifo.log")
    assert sorted(file_names(tmp_path, 10)) == ["a.log", "b.log"]


def test_a_folder_is_listed_only_up_to_its_cap(tmp_path: Path) -> None:
    for i in range(3):
        (tmp_path / f"{i}.log").write_text("x")
    assert len(file_names(tmp_path, 3)) == 3
    (tmp_path / "sub").mkdir()  # every entry counts toward the cap, not only files
    with pytest.raises(TooManyEntriesError):
        file_names(tmp_path, 3)


def test_listing_a_missing_folder_or_a_file_fails(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        file_names(tmp_path / "missing", 10)
    (tmp_path / "file").write_text("x")
    with pytest.raises(NotADirectoryError):
        file_names(tmp_path / "file", 10)


def tree(root: Path) -> None:
    (root / "a" / "b").mkdir(parents=True)
    (root / "top.epub").write_bytes(b"12345")
    (root / "a" / "mid.pdf").write_bytes(b"1")
    (root / "a" / "b" / "deep.mobi").write_bytes(b"")
    os.utime(root / "top.epub", (1_000, 1_000))


def test_a_walk_finds_every_file_with_its_path_size_and_time(tmp_path: Path) -> None:
    tree(tmp_path)
    found, complete = walk_files(tmp_path, 8, 100)
    assert complete
    assert sorted(f.parts for f in found) == [
        ("a", "b", "deep.mobi"),
        ("a", "mid.pdf"),
        ("top.epub",),
    ]
    [top] = [f for f in found if f.parts == ("top.epub",)]
    assert top == FoundFile(("top.epub",), 5, 1_000.0)


def test_a_walk_follows_no_link(tmp_path: Path) -> None:
    tree(tmp_path)
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    (outside / "secret.epub").write_bytes(b"x")
    os.symlink(outside, tmp_path / "linked-folder")
    os.symlink(outside / "secret.epub", tmp_path / "linked.epub")
    os.symlink(tmp_path, tmp_path / "a" / "loop")
    found, complete = walk_files(tmp_path, 8, 100)
    assert complete
    assert {f.parts[-1] for f in found} == {"top.epub", "mid.pdf", "deep.mobi"}


def test_a_walk_stops_at_its_depth(tmp_path: Path) -> None:
    tree(tmp_path)
    found, complete = walk_files(tmp_path, 1, 100)
    assert not complete
    assert sorted(f.parts for f in found) == [("a", "mid.pdf"), ("top.epub",)]
    found, complete = walk_files(tmp_path, 2, 100)
    assert complete
    assert len(found) == 3
    found, complete = walk_files(tmp_path, 0, 100)
    assert (not complete, [f.parts for f in found]) == (True, [("top.epub",)])


def test_a_walk_stops_at_its_entry_cap(tmp_path: Path) -> None:
    tree(tmp_path)
    # Five entries: top.epub, a, a/mid.pdf, a/b, a/b/deep.mobi.
    assert walk_files(tmp_path, 8, 5)[1]
    found, complete = walk_files(tmp_path, 8, 4)
    assert not complete
    assert len(found) <= 2


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any folder")
def test_a_subfolder_that_cannot_be_read_is_left_out(tmp_path: Path) -> None:
    tree(tmp_path)
    (tmp_path / "a").chmod(0)
    try:
        found, complete = walk_files(tmp_path, 8, 100)
    finally:
        (tmp_path / "a").chmod(0o755)
    assert not complete
    assert [f.parts for f in found] == [("top.epub",)]


def test_a_walk_of_a_folder_that_is_not_there_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        walk_files(tmp_path / "gone", 8, 100)
    (tmp_path / "f").write_bytes(b"")
    with pytest.raises(NotADirectoryError):
        walk_files(tmp_path / "f", 8, 100)


class _Gone:
    """A directory entry for a file removed before it is looked at."""

    name = "gone.epub"
    path = "/nowhere/gone.epub"

    def is_dir(self, *, follow_symlinks: bool) -> bool:
        return False

    def is_file(self, *, follow_symlinks: bool) -> bool:
        return True

    def stat(self, *, follow_symlinks: bool) -> os.stat_result:
        raise FileNotFoundError(self.path)


def test_a_file_removed_during_a_walk_is_left_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "kept.epub").write_bytes(b"x")
    real = os.scandir

    @contextlib.contextmanager
    def scandir(path: str) -> Iterator[list[object]]:
        with real(path) as entries:
            yield [_Gone(), *entries]

    monkeypatch.setattr("mcparr.files.os.scandir", scandir)
    found, complete = walk_files(tmp_path, 8, 100)
    assert complete
    assert [f.parts for f in found] == [("kept.epub",)]

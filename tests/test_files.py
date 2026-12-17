"""Bounded, non-blocking reads of files MCParr does not control."""

import os
from pathlib import Path

import pytest

from mcparr.files import (
    FileTooLargeError,
    NotRegularFileError,
    TooManyEntriesError,
    file_names,
    read_head,
    read_regular,
    read_tail,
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

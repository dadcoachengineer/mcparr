"""Bounded, non-blocking reads of files MCParr does not control."""

import os
from pathlib import Path

import pytest

from mcparr.files import FileTooLargeError, NotRegularFileError, read_regular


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

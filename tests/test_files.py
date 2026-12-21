"""Bounded, non-blocking reads of files MCParr does not control."""

import contextlib
import os
import threading
from collections.abc import Callable, Iterator
from pathlib import Path

import anyio
import anyio.to_thread
import pytest

from mcparr import files
from mcparr.files import (
    FILE_READS_AT_ONCE,
    FileReadsStuckError,
    FileTooLargeError,
    FoundFile,
    NotRegularFileError,
    TooManyEntriesError,
    feed_regular,
    file_names,
    read_at,
    read_head,
    read_in_thread,
    read_regular,
    read_tail,
    regular_file,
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


def test_a_file_is_fed_in_pieces_up_to_the_cap(tmp_path: Path) -> None:
    path = tmp_path / "f"
    path.write_bytes(b"0123456789")
    pieces: list[bytes] = []
    feed_regular(path, 10, pieces.append, chunk_bytes=4)
    assert pieces == [b"0123", b"4567", b"89"]
    os.symlink(path, tmp_path / "link")
    pieces.clear()
    feed_regular(tmp_path / "link", 10, pieces.append, chunk_bytes=100)
    assert pieces == [b"0123456789"]


def test_a_file_over_the_cap_is_refused_before_any_of_it_is_fed(tmp_path: Path) -> None:
    path = tmp_path / "f"
    path.write_bytes(b"x" * 11)
    pieces: list[bytes] = []
    with pytest.raises(FileTooLargeError):
        feed_regular(path, 10, pieces.append, chunk_bytes=4)
    assert pieces == []


def test_a_file_that_grows_past_the_cap_while_fed_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "f"
    path.write_bytes(b"x" * 8)
    pieces: list[bytes] = []

    def grow(piece: bytes) -> None:
        pieces.append(piece)
        if len(pieces) == 1:
            with path.open("ab") as more:
                more.write(b"y" * 8)

    with pytest.raises(FileTooLargeError):
        feed_regular(path, 10, grow, chunk_bytes=4)
    # The piece that went past the cap was not fed.
    assert b"".join(pieces) == b"x" * 8


@pytest.mark.parametrize("target", ["fifo", "/dev/zero", "folder", "missing"])
def test_only_a_regular_file_is_fed(tmp_path: Path, target: str) -> None:
    if target == "fifo":
        os.mkfifo(tmp_path / "fifo")
        path = tmp_path / "fifo"
    elif target == "folder":
        path = tmp_path
    elif target == "missing":
        path = tmp_path / "missing"
    else:
        path = tmp_path / "dev"
        os.symlink(target, path)
    with pytest.raises(OSError):  # noqa: PT011 - the platform picks the subclass
        feed_regular(path, 10, lambda _: None, chunk_bytes=4)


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


def test_a_tail_is_read_whole_when_the_system_returns_it_in_parts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "log"
    path.write_bytes(b"0123456789")
    real = os.read
    monkeypatch.setattr(os, "read", lambda fd, n: real(fd, min(n, 3)))
    assert read_tail(path, 8) == (b"23456789", True)
    assert read_head(path, 8) == (b"01234567", True)


def test_a_tail_is_read_only_from_a_regular_file(tmp_path: Path) -> None:
    with pytest.raises(NotRegularFileError):
        read_tail(tmp_path, 10)
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    with pytest.raises(NotRegularFileError):
        read_tail(fifo, 10)
    with pytest.raises(FileNotFoundError):
        read_tail(tmp_path / "missing", 10)


def test_an_open_regular_file_is_read_at_given_places(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "log"
    path.write_bytes(b"0123456789")
    real = os.pread
    monkeypatch.setattr(os, "pread", lambda fd, n, at: real(fd, min(n, 3), at))
    with regular_file(path) as fd:
        assert read_at(fd, 2, 5) == b"23456"
        assert read_at(fd, 8, 5) == b"89"  # fewer at its end
        assert read_at(fd, 12, 5) == b""


def test_a_link_is_not_opened_for_reads_at_places(tmp_path: Path) -> None:
    path = tmp_path / "log"
    path.write_bytes(b"0123456789")
    os.symlink(path, tmp_path / "link")
    with pytest.raises(OSError), regular_file(tmp_path / "link"):  # noqa: PT011 - ELOOP
        pass
    with regular_file(path) as fd:
        assert read_at(fd, 0, 3) == b"012"


def test_only_a_regular_file_is_opened_for_reads_at_places(tmp_path: Path) -> None:
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    with pytest.raises(NotRegularFileError), regular_file(fifo):
        pass
    with pytest.raises(OSError), regular_file(tmp_path):  # noqa: PT011 - the platform picks it
        pass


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


class _Unstatable:
    """A regular file whose stat fails, as in a folder that can be read but not searched."""

    name = "odd.epub"
    path = "/nowhere/odd.epub"

    def __init__(self, error: type[OSError]) -> None:
        self.error = error

    def is_dir(self, *, follow_symlinks: bool) -> bool:
        return False

    def is_file(self, *, follow_symlinks: bool) -> bool:
        return True

    def stat(self, *, follow_symlinks: bool) -> os.stat_result:
        raise self.error(self.path)


@pytest.mark.parametrize(
    ("error", "complete"),
    [(PermissionError, False), (FileNotFoundError, True)],  # a file gone is no loss
)
def test_a_file_whose_size_cannot_be_told_makes_the_walk_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: type[OSError], complete: bool
) -> None:
    # R6: a file left out for an error is not reported as a complete listing.
    (tmp_path / "kept.epub").write_bytes(b"x")
    real = os.scandir

    @contextlib.contextmanager
    def scandir(path: str) -> Iterator[list[object]]:
        with real(path) as entries:
            yield [_Unstatable(error), *entries]

    monkeypatch.setattr("mcparr.files.os.scandir", scandir)
    found, seen_all = walk_files(tmp_path, 8, 100)
    assert seen_all is complete
    assert [f.parts for f in found] == [("kept.epub",)]


def test_a_subfolder_removed_after_it_is_listed_is_left_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # As a file that goes before it is looked at: nothing was there to list.
    (tmp_path / "sub").mkdir()
    (tmp_path / "kept.epub").write_bytes(b"x")
    real = os.scandir
    removed: list[bool] = []

    @contextlib.contextmanager
    def scandir(path: str) -> Iterator[list[os.DirEntry[str]]]:
        with real(path) as entries:
            yield list(entries)
        if not removed:
            removed.append(True)
            (tmp_path / "sub").rmdir()

    monkeypatch.setattr("mcparr.files.os.scandir", scandir)
    found, complete = walk_files(tmp_path, 8, 100)
    assert removed
    assert complete
    assert [f.parts for f in found] == [("kept.epub",)]


def test_a_subfolder_swapped_for_a_link_after_it_is_listed_is_not_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #72: the subfolder is listed as a folder, then replaced by a link before it is entered.
    root = tmp_path / "ingest"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "book.epub").write_bytes(b"x")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.epub").write_bytes(b"x")
    real = os.scandir
    swapped: list[bool] = []

    @contextlib.contextmanager
    def scandir(path: str) -> Iterator[list[os.DirEntry[str]]]:
        with real(path) as entries:
            yield list(entries)
        if not swapped:
            swapped.append(True)
            (root / "sub").rename(tmp_path / "moved")
            (root / "sub").symlink_to(outside, target_is_directory=True)

    monkeypatch.setattr("mcparr.files.os.scandir", scandir)
    found, complete = walk_files(root, 8, 100)
    assert swapped
    assert not complete
    assert found == []


class _Unknown:
    """A directory entry whose type cannot be told (``DT_UNKNOWN``, and the lstat fails)."""

    name = "odd.epub"
    path = "/nowhere/odd.epub"

    def __init__(self, error: type[OSError]) -> None:
        self.error = error

    def is_dir(self, *, follow_symlinks: bool) -> bool:
        raise self.error(self.path)

    def is_file(self, *, follow_symlinks: bool) -> bool:
        raise self.error(self.path)


@pytest.mark.parametrize(
    ("error", "complete"),
    [(PermissionError, False), (FileNotFoundError, True)],  # an entry gone is no loss
)
def test_an_entry_whose_type_cannot_be_told_is_left_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: type[OSError], complete: bool
) -> None:
    # #72: at the top of the folder, it once failed the whole listing.
    (tmp_path / "kept.epub").write_bytes(b"x")
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "deep.epub").write_bytes(b"x")
    real = os.scandir

    @contextlib.contextmanager
    def scandir(path: str) -> Iterator[list[object]]:
        with real(path) as entries:
            yield [_Unknown(error), *entries]

    monkeypatch.setattr("mcparr.files.os.scandir", scandir)
    found, seen_all = walk_files(tmp_path, 8, 100)
    assert seen_all is complete
    assert sorted(f.parts for f in found) == [("a", "deep.epub"), ("kept.epub",)]


def test_a_subfolder_that_fails_while_listed_is_left_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree(tmp_path)
    real = os.scandir
    calls: list[int] = []

    @contextlib.contextmanager
    def scandir(fd: int) -> Iterator[list[os.DirEntry[str]]]:
        calls.append(fd)
        if len(calls) > 1:
            raise OSError("the mount went away")
        with real(fd) as entries:
            yield list(entries)

    monkeypatch.setattr("mcparr.files.os.scandir", scandir)
    found, complete = walk_files(tmp_path, 8, 100)
    assert not complete
    assert [f.parts for f in found] == [("top.epub",)]


# --- reads in a worker thread (#186) -------------------------------------------------------------


@contextlib.contextmanager
def hung_reads(count: int) -> Iterator[list[threading.Event]]:
    """``count`` events, each a mount that answers once it is set; all are set on the way out."""
    events = [threading.Event() for _ in range(count)]
    try:
        yield events
    finally:
        for event in events:
            event.set()


def _wait(event: threading.Event) -> str:
    event.wait(10)
    return "read"


def _wait_signalling(event: threading.Event, started: threading.Event) -> str:
    started.set()
    return _wait(event)


async def _abandon_once_started(mount: threading.Event) -> None:
    """Start a hung read, then cancel it once its worker thread has claimed it.

    A cancel that came before the claim would free the read's place (correct, but not the case
    these tests are about), so the cancel waits for the thread to signal; the wait is bounded.
    """
    started = threading.Event()
    async with anyio.create_task_group() as group:
        group.start_soon(read_in_thread, _wait_signalling, mount, started)
        with anyio.fail_after(10):
            while not started.is_set():
                await anyio.sleep(0.005)
        group.cancel_scope.cancel()


def _free_places() -> int:
    """How many reads could start now; the places taken to count them are given back."""
    taken = 0
    while files._reads.acquire(blocking=False):
        taken += 1
    for _ in range(taken):
        files._reads.release()
    return taken


async def _until_free(count: int) -> None:
    with anyio.fail_after(5):
        while _free_places() != count:
            await anyio.sleep(0.01)


@pytest.mark.anyio
async def test_a_read_on_a_hung_mount_is_abandoned_at_its_deadline() -> None:
    with hung_reads(1) as [mount]:
        await _abandon_once_started(mount)  # the call returned, the read still waiting
        assert _free_places() == FILE_READS_AT_ONCE - 1
    await _until_free(FILE_READS_AT_ONCE)  # the read freed its place once the mount answered


@pytest.mark.anyio
async def test_past_the_cap_a_read_fails_at_once() -> None:
    with hung_reads(FILE_READS_AT_ONCE) as mounts:
        for mount in mounts:
            await _abandon_once_started(mount)
        with pytest.raises(FileReadsStuckError):
            await read_in_thread(_wait, threading.Event())
    await _until_free(FILE_READS_AT_ONCE)
    assert await read_in_thread(lambda: "read") == "read"


@pytest.mark.anyio
async def test_a_read_cancelled_before_its_thread_starts_frees_its_place() -> None:
    limiter = anyio.to_thread.current_default_thread_limiter()
    tokens = limiter.total_tokens
    limiter.total_tokens = 1
    try:
        with hung_reads(1) as [busy]:
            # The only worker thread is busy, so this read waits for it and is cancelled first.
            async with anyio.create_task_group() as group:
                group.start_soon(anyio.to_thread.run_sync, _wait, busy)
                await anyio.sleep(0.05)
                with anyio.move_on_after(0.1):
                    await read_in_thread(lambda: "never")
                assert _free_places() == FILE_READS_AT_ONCE
                busy.set()
    finally:
        limiter.total_tokens = tokens


@pytest.mark.anyio
async def test_a_read_that_fails_frees_its_place() -> None:
    def fails() -> None:
        raise PermissionError("denied")

    with pytest.raises(PermissionError):
        await read_in_thread(fails)
    assert _free_places() == FILE_READS_AT_ONCE


@pytest.mark.anyio
async def test_a_read_whose_thread_starts_after_its_cancel_does_not_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The cancel freed the read's place first; a thread that starts late must not read, nor
    # free the place a second time.
    queued: list[Callable[[], object]] = []

    async def cancelled_after_queueing(func: Callable[[], object], **_: object) -> object:
        queued.append(func)
        raise anyio.get_cancelled_exc_class()()

    monkeypatch.setattr(anyio.to_thread, "run_sync", cancelled_after_queueing)
    ran: list[str] = []
    with pytest.raises(anyio.get_cancelled_exc_class()):
        await read_in_thread(ran.append, "read")
    assert _free_places() == FILE_READS_AT_ONCE
    [late] = queued
    with pytest.raises(FileReadsStuckError):
        late()  # the thread, starting now
    assert ran == []
    assert _free_places() == FILE_READS_AT_ONCE

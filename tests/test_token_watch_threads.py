"""The watch of the bearer tokens when several threads read it (the server's pruning asks from a
worker thread): no one is given a list older than the files were when it asked, a reader that ends
late does not put its older list over a newer one, and each change is told once.

A reader is held in the middle of its read by an event, after it has read the files."""

from __future__ import annotations

import contextlib
import logging
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from test_http import load

from mcparr import cli
from mcparr.credentials import CREDENTIAL_FILE, open_credential_file
from mcparr.db import Database
from mcparr.health import Health
from mcparr.token_watch import TokenWatch
from mcparr.tokens import (
    TOKENS_FILE,
    TokenSet,
    current_tokens,
    load_tokens,
    make_token,
    replace_default,
    revoke_token,
    set_token_tier,
)
from mcparr.writes.classes import Tier

# Only a guard against a hang: nothing waits this long where the code is right.
GUARD = 20.0


class Reader(threading.Thread):
    """A thread that runs ``action`` and waits, once it has read the files, to be let go."""

    def __init__(self, action: Callable[[], Any], fail: bool = False, at: str = "tokens") -> None:
        super().__init__(daemon=True)
        self.action = action
        self.fail = fail
        # Held after the read of this file: "tokens" or "credential".
        self.at = at
        self.entered = threading.Event()
        self.release = threading.Event()
        self.result: Any = None
        self.error: BaseException | None = None

    def run(self) -> None:
        try:
            self.result = self.action()
        except BaseException as error:  # noqa: BLE001 - kept for the test to look at
            self.error = error

    def finish(self) -> Any:
        self.release.set()
        self.join(GUARD)
        assert not self.is_alive()
        return self.result


Hold = Callable[..., Reader]


@pytest.fixture
def hold(monkeypatch: pytest.MonkeyPatch) -> Iterator[Hold]:
    """Starts a reader and returns once it is held."""
    started: list[Reader] = []

    def held_after(at: str, real: Callable[..., Any]) -> Callable[..., Any]:
        def read(*args: Any, **keywords: Any) -> Any:
            me = threading.current_thread()
            if not isinstance(me, Reader) or me.at != at or me.entered.is_set():
                return real(*args, **keywords)
            try:
                return real(*args, **keywords)
            finally:
                me.entered.set()
                me.release.wait(GUARD)
                if me.fail:
                    raise RuntimeError("the read failed")

        return read

    monkeypatch.setattr("mcparr.token_watch.load_tokens", held_after("tokens", load_tokens))
    monkeypatch.setattr(
        "mcparr.token_watch.open_credential_file",
        held_after("credential", open_credential_file),
    )

    def start(action: Callable[[], Any], fail: bool = False, at: str = "tokens") -> Reader:
        reader = Reader(action, fail, at)
        started.append(reader)
        reader.start()
        assert reader.entered.wait(GUARD)
        return reader

    yield start
    for reader in started:
        reader.finish()


@pytest.fixture
def data(tmp_path: Path) -> Path:
    open_credential_file(tmp_path, create=True)
    make_token(tmp_path, "laptop")
    set_token_tier(tmp_path, "laptop", Tier.LOCAL)
    return tmp_path


def seen(tokens: TokenSet) -> dict[str, Tier]:
    return {t.name: t.tier for t in tokens.tokens}


BEFORE = {"laptop": Tier.LOCAL}
CHANGES: dict[str, tuple[Callable[[Path], object], dict[str, Tier]]] = {
    "made": (lambda d: make_token(d, "phone"), {**BEFORE, "phone": Tier.READ}),
    "revoked": (lambda d: revoke_token(d, "laptop"), {}),
    "lowered": (lambda d: set_token_tier(d, "laptop", Tier.READ), {"laptop": Tier.READ}),
}


# --- no caller gets an older list ----------------------------------------------------------------


@pytest.mark.parametrize("change", CHANGES)
def test_a_change_is_seen_while_another_thread_is_still_reading_it(
    data: Path, hold: Hold, change: str
) -> None:
    watch = TokenWatch(data)
    act, after = CHANGES[change]
    act(data)
    worker = hold(lambda: watch.current)
    assert seen(watch.current) == after
    assert worker.is_alive()  # no one waited for it
    assert seen(worker.finish()) == after


@pytest.mark.parametrize("change", CHANGES)
@pytest.mark.parametrize("first", ["the earlier", "the later"])
def test_the_reader_that_began_earlier_does_not_put_its_list_over_the_later_one(
    data: Path, hold: Hold, change: str, first: str
) -> None:
    watch = TokenWatch(data)
    earlier = hold(watch.refresh)
    act, after = CHANGES[change]
    act(data)
    later = hold(watch.refresh)
    order = [earlier, later] if first == "the earlier" else [later, earlier]
    for reader in order:
        reader.finish()
        assert seen(watch.current) == after
    assert seen(later.result) == after
    # Where it ends last, the earlier reader is given the newer list too.
    assert seen(earlier.result) == (BEFORE if first == "the earlier" else after)


@pytest.mark.parametrize("change", CHANGES)
def test_a_refresh_is_in_force_before_it_answers_and_stays(
    data: Path, hold: Hold, change: str
) -> None:
    watch = TokenWatch(data)
    worker = hold(watch.refresh)
    act, after = CHANGES[change]
    act(data)
    assert seen(watch.refresh()) == after
    assert worker.is_alive()
    worker.finish()
    assert seen(watch.current) == after


@pytest.mark.parametrize("change", CHANGES)
def test_a_change_made_during_a_read_is_seen_by_the_next_look(
    data: Path, hold: Hold, change: str
) -> None:
    watch = TokenWatch(data)
    worker = hold(watch.refresh)
    act, after = CHANGES[change]
    act(data)
    worker.finish()
    assert seen(watch.current) == after


# --- an error in one of two readers ---------------------------------------------------------------


def test_a_later_reader_that_finds_the_file_broken_is_not_undone_by_an_earlier_one(
    data: Path, hold: Hold
) -> None:
    watch = TokenWatch(data)
    earlier = hold(watch.refresh)
    (data / TOKENS_FILE).write_text("not json", encoding="utf-8")
    assert seen(watch.refresh()) == {}
    earlier.finish()
    assert seen(watch.current) == {}
    assert watch.problem is not None


def test_an_earlier_reader_that_found_the_file_broken_does_not_bring_the_fault_back(
    data: Path, hold: Hold
) -> None:
    held = (data / TOKENS_FILE).read_bytes()
    watch = TokenWatch(data)
    (data / TOKENS_FILE).write_text("not json", encoding="utf-8")
    earlier = hold(watch.refresh)
    (data / TOKENS_FILE).write_bytes(held)
    assert seen(watch.refresh()) == BEFORE
    earlier.finish()
    assert seen(watch.current) == BEFORE
    assert watch.problem is None


@pytest.mark.parametrize("change", CHANGES)
def test_a_read_that_fails_leaves_the_next_look_to_read(
    data: Path, hold: Hold, change: str
) -> None:
    watch = TokenWatch(data)
    act, after = CHANGES[change]
    act(data)
    worker = hold(lambda: watch.current, fail=True)
    worker.finish()
    assert isinstance(worker.error, RuntimeError)
    assert seen(watch.current) == after


def test_a_reader_that_cannot_open_the_credential_file_keeps_the_newest_hash_read(
    data: Path, hold: Hold
) -> None:
    replace_default(data)
    watch = TokenWatch(data)
    value = replace_default(data)
    earlier = hold(watch.refresh)  # has read the new hash, and has published nothing
    (data / CREDENTIAL_FILE).write_text("not json", encoding="utf-8")
    assert watch.refresh().match(value, 0.0).token is not None
    earlier.finish()
    assert watch.current.match(value, 0.0).token is not None


def test_a_reader_that_began_earlier_does_not_put_its_hash_over_the_newest_one(
    data: Path, hold: Hold
) -> None:
    old = replace_default(data)
    watch = TokenWatch(data)
    earlier = hold(watch.refresh, at="credential")  # has read the old hash, and kept nothing yet
    new = replace_default(data)
    watch.refresh()
    earlier.finish()
    (data / CREDENTIAL_FILE).write_text("not json", encoding="utf-8")
    watch.refresh()
    assert watch.current.match(new, 0.0).token is not None
    assert watch.current.match(old, 0.0).token is None


# --- what is told --------------------------------------------------------------------------------


def test_a_read_that_finds_no_change_tells_nothing(data: Path) -> None:
    told: list[str] = []
    watch = TokenWatch(data)
    watch.on_change = lambda: told.append("changed")
    watch.refresh()
    assert told == []


def test_two_readers_of_one_change_tell_it_once(data: Path, hold: Hold) -> None:
    told: list[dict[str, Tier]] = []
    watch = TokenWatch(data)
    watch.on_change = lambda: told.append(seen(watch.current))
    revoke_token(data, "laptop")
    worker = hold(watch.refresh)
    watch.refresh()
    worker.finish()
    assert told == [{}]


def test_two_readers_that_find_one_fault_log_it_once(
    data: Path, hold: Hold, caplog: pytest.LogCaptureFixture
) -> None:
    watch = TokenWatch(data)
    (data / TOKENS_FILE).write_text("not json", encoding="utf-8")
    caplog.set_level(logging.ERROR, logger="mcparr.tokens")
    worker = hold(watch.refresh)
    watch.refresh()
    worker.finish()
    assert len([r for r in caplog.records if r.name == "mcparr.tokens"]) == 1


def test_a_fault_that_stays_is_logged_once_however_often_the_tokens_change(
    data: Path, caplog: pytest.LogCaptureFixture
) -> None:
    watch = TokenWatch(data)
    caplog.set_level(logging.ERROR, logger="mcparr.tokens")
    (data / CREDENTIAL_FILE).write_text("not json", encoding="utf-8")
    watch.refresh()
    set_token_tier_in_the_file(data, "external")
    assert seen(watch.current) == {"laptop": Tier.EXTERNAL}
    assert len([r for r in caplog.records if r.name == "mcparr.tokens"]) == 1


def set_token_tier_in_the_file(data: Path, tier: str) -> None:
    """A hand edit: a change of the tokens that needs no credential file."""
    path = data / TOKENS_FILE
    path.write_text(path.read_text("utf-8").replace('"local"', f'"{tier}"'), encoding="utf-8")


def test_a_change_made_while_another_is_being_told_is_told_after_it_and_without_waiting(
    data: Path,
) -> None:
    telling, go_on = threading.Event(), threading.Event()
    told: list[dict[str, Tier]] = []
    inside = 0

    def tell() -> None:
        nonlocal inside
        inside += 1
        assert inside == 1, "two calls of on_change at once"
        told.append(seen(watch.current))
        telling.set()
        assert go_on.wait(GUARD)
        inside -= 1

    watch = TokenWatch(data)
    watch.on_change = tell
    make_token(data, "phone")
    worker = Reader(watch.refresh)
    worker.start()
    assert telling.wait(GUARD)
    revoke_token(data, "phone")
    # Returns while the other thread is still telling, with the change in force.
    assert seen(watch.refresh()) == BEFORE
    assert len(told) == 1
    go_on.set()
    worker.join(GUARD)
    assert worker.error is None
    assert told == [{**BEFORE, "phone": Tier.READ}, BEFORE]


def test_on_change_is_called_with_no_lock_held(data: Path) -> None:
    found: list[dict[str, Tier]] = []

    def tell() -> None:
        if found:
            return
        # Another thread reads and publishes while this one is in on_change.
        revoke_token(data, "laptop")
        other = threading.Thread(target=lambda: found.append(seen(watch.current)), daemon=True)
        other.start()
        other.join(GUARD)
        assert not other.is_alive()

    watch = TokenWatch(data)
    watch.on_change = tell
    make_token(data, "phone")
    watch.refresh()
    assert found == [{"phone": Tier.READ}]


def test_an_on_change_that_fails_is_logged_and_the_change_behind_it_is_told(
    data: Path, caplog: pytest.LogCaptureFixture
) -> None:
    calls: list[dict[str, Tier]] = []

    def tell() -> None:
        calls.append(seen(watch.current))
        if len(calls) == 1:
            make_token(data, "tablet")
            watch.refresh()  # queued behind the call that fails
            raise RuntimeError("no")

    watch = TokenWatch(data)
    watch.on_change = tell
    make_token(data, "phone")
    watch.refresh()
    assert [sorted(c) for c in calls] == [["laptop", "phone"], ["laptop", "phone", "tablet"]]
    assert [r.message for r in caplog.records if r.name == "mcparr.tokens"] == [
        "a change of the tokens was not passed on"
    ]
    revoke_token(data, "phone")
    watch.refresh()
    assert len(calls) == 3


def test_an_on_change_that_is_cut_short_does_not_end_the_telling(data: Path) -> None:
    calls: list[str] = []

    def tell() -> None:
        calls.append("told")
        if len(calls) == 1:
            raise KeyboardInterrupt

    watch = TokenWatch(data)
    watch.on_change = tell
    make_token(data, "phone")
    with pytest.raises(KeyboardInterrupt):
        watch.refresh()
    revoke_token(data, "phone")
    watch.refresh()
    assert len(calls) == 2


@pytest.mark.parametrize("look", ["refresh", "current"])
def test_a_caller_is_given_a_list_no_older_than_what_was_told_meanwhile(
    data: Path, look: str
) -> None:
    told: list[dict[str, Tier]] = []

    def tell() -> None:
        if not told:
            revoke_token(data, "laptop")
            watch.refresh()
        told.append(seen(watch.current))

    watch = TokenWatch(data)
    watch.on_change = tell
    make_token(data, "phone")
    found = watch.refresh() if look == "refresh" else watch.current
    assert seen(found) == {"phone": Tier.READ}


# --- the prune ------------------------------------------------------------------------------------


def ids(watch: TokenWatch) -> dict[str, str]:
    return {t.name: t.id for t in watch.current.tokens}


def used(data: Path, token_id: str) -> Database:
    db = Database(data / "mcparr.db")
    db.touch_tokens({token_id: 1.0})
    return db


def test_the_prune_keeps_the_use_of_a_token_made_while_another_thread_reads(
    data: Path, hold: Hold
) -> None:
    watch = TokenWatch(data)
    make_token(data, "phone")
    hold(lambda: watch.current)
    # From the file: what the watch itself lists is what is being tested.
    phone = next(t.id for t in current_tokens(data).tokens if t.name == "phone")
    db = used(data, phone)
    cli.prune_token_use(db, watch)
    assert set(db.token_last_used()) == {phone}


def test_the_prune_keeps_a_token_made_and_used_after_it_listed_the_tokens(
    data: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    watch = TokenWatch(data)
    db = used(data, "gone0000")
    db.note_token_names({"gone0000": "old"}, 1.0)
    real = watch.snapshot
    made: list[str] = []

    def listing() -> tuple[TokenSet, str | None]:
        found = real()
        if not made:
            made.append("")
            make_token(data, "phone")
            made[0] = next(t.id for t in real()[0].tokens if t.name == "phone")
            db.touch_tokens({made[0]: 2.0})
            db.note_token_names({made[0]: "phone"}, 2.0)
        return found

    monkeypatch.setattr(watch, "snapshot", listing)
    assert cli.prune_token_use(db, watch) == 1
    assert set(db.token_last_used()) == {made[0]}
    assert db.token_names() == {made[0]: "phone"}


def test_health_takes_the_list_and_its_fault_from_one_read(data: Path) -> None:
    (data / "config.yaml").write_text(
        "server: {http_transport: {enabled: true}}\n", encoding="utf-8"
    )

    class Disagreeing(TokenWatch):
        """What ``current`` and ``problem`` say, were they asked one after the other, is not
        what one look found."""

        def snapshot(self) -> tuple[TokenSet, str | None]:
            return TokenSet(), "the fault of this look"

        @property
        def current(self) -> TokenSet:
            return current_tokens(data)

        @property
        def problem(self) -> str | None:
            return None

    health = Health()
    cli.transport_health(load(data), health, Disagreeing(data))
    said = {m.key: m.message for m in health.messages()}
    assert said[cli.HTTP_FILES_KEY] == "the fault of this look"
    assert "has no bearer token" in said[cli.HTTP_HEALTH_KEY]


def test_the_prune_takes_the_list_and_its_fault_from_one_read(data: Path) -> None:
    watch = TokenWatch(data)
    laptop = ids(watch)["laptop"]
    db = used(data, laptop)
    # Broken after the last read: the prune's own read finds it.
    (data / TOKENS_FILE).write_text("not json", encoding="utf-8")
    assert cli.prune_token_use(db, watch) == 0
    assert set(db.token_last_used()) == {laptop}


@contextlib.contextmanager
def writing(db: Database) -> Iterator[None]:
    with db.transaction():
        yield


def test_the_database_is_not_locked_while_the_tokens_are_listed(data: Path) -> None:
    db = used(data, "gone0000")

    def listed() -> list[str]:
        with writing(db):  # fails if the prune holds the write lock
            return []

    assert db.prune_token_use(listed) == 1


def test_the_database_forgets_nothing_where_the_list_is_not_known(data: Path) -> None:
    db = used(data, "gone0000")
    assert db.prune_token_use(lambda: None) == 0
    assert set(db.token_last_used()) == {"gone0000"}

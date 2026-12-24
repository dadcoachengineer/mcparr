"""``qbittorrent_torrents``' limits on what one call declares (#352), each with a test that fails
without it, and the threads that declare and mask: one pool for each service, and a call that
stops when it is cancelled."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from typing import Any

import anyio
import anyio.to_thread
import pytest
from kind_harness import call
from test_kind_kuma import METRICS, labels, metrics

from mcparr.kinds import kuma as km
from mcparr.kinds import qbittorrent as qb
from mcparr.kinds import torrents as tq
from mcparr.kinds.common import check_cancelled, masking
from mcparr.kinds.kuma import KUMA
from mcparr.safety import masker
from mcparr.safety.masker import Category, Literal
from safety.test_masker_qbittorrent import _N, _torrent

pytestmark = pytest.mark.anyio
HIDDEN = f"{_N}[REDACTED]<</>>"


@pytest.fixture
def declaring(monkeypatch: pytest.MonkeyPatch) -> Any:
    """``declare(*values)``: what ``_declared`` makes of values a tracker URL declares."""

    def declare(*values: str, cap: int | None = None) -> Any:
        urls = {f"https://h.example.org/{i}": v for i, v in enumerate(values)}

        def literals(url: str, *args: Any, **kwargs: Any) -> Iterator[Literal]:
            yield Literal(urls[url], Category.CREDENTIAL)

        monkeypatch.setattr(tq, "url_literals", literals)
        listed = [_torrent(f"T{i}", tracker=url) for i, url in enumerate(urls)]
        return qb._declared(listed, tq.MAX_DECLARED if cap is None else cap)

    return declare


# --- each plain limit, alone ------------------------------------------------------------------


def test_the_number_of_values(declaring: Any) -> None:
    assert declaring("aaaa", "bbbb", "cccc", cap=3) is not None
    assert declaring("aaaa", "bbbb", "cccc", "dddd", cap=3) is None


def test_the_characters_in_all_the_values(declaring: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tq, "MAX_CHARS", 12)
    assert declaring("aaaa", "bbbb", "cccc") is not None
    assert declaring("aaaa", "bbbb", "cccc", "d") is None


def test_the_characters_in_one_value(declaring: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tq, "MAX_VALUE", 8)
    assert declaring("a" * 8) is not None
    assert declaring("a" * 9) is None


def test_the_punctuation_in_all_the_values(declaring: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tq, "MAX_ORDINARY", 4)
    # ``=`` ending a passkey, ``%`` of an escape, ``~``, ``/``: each counts one, a letter none.
    assert declaring("abc=", "abc%", "a~c/") is not None  # four
    assert declaring("abc=", "abc%", "a~c/", "abc+") is None
    assert declaring("ab==", "ab%%") is not None
    assert declaring("ab==", "ab%%", "abc=") is None


def test_the_characters_that_are_not_plain_in_all_the_values(
    declaring: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tq, "MAX_DEAR", 3)
    # A character past ASCII, a control and ``"'<>&`` count here and not as punctuation, and an
    # invisible one too: ``MAX_ORDINARY`` is left at 0 to show they are not counted twice.
    monkeypatch.setattr(tq, "MAX_ORDINARY", 0)
    assert declaring("abcé", "ab\u200b\x00") is not None
    assert declaring("abcé", "ab\u200b\x00", '"') is None
    assert declaring("a<>&", "a'\x7f") is None
    # A non-ASCII letter or digit is not a plain one.
    assert declaring("éèêë") is None


def test_a_plain_value_is_not_counted_as_anything_else(
    declaring: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tq, "MAX_ORDINARY", 0)
    monkeypatch.setattr(tq, "MAX_DEAR", 0)
    assert declaring("Aa0._-" * 20) is not None


# --- one pool for each service ----------------------------------------------------------------


def test_each_service_has_a_pool_of_two_of_its_own() -> None:
    assert qb.POOL is not km.POOL
    assert qb.POOL.total_tokens == km.POOL.total_tokens == 2


async def test_masking_runs_in_the_pool_given_and_not_in_anyio_s_default() -> None:
    default = anyio.to_thread.current_default_thread_limiter()
    inside: list[tuple[int, int, int]] = []

    def work() -> None:
        inside.append((qb.POOL.borrowed_tokens, km.POOL.borrowed_tokens, default.borrowed_tokens))

    await masking(qb.POOL, work)
    await masking(km.POOL, work)
    assert inside == [(1, 0, 0), (0, 1, 0)]


async def test_a_call_waits_for_a_slot_of_its_own_pool_and_can_be_cancelled() -> None:
    ran: list[int] = []
    holders = [object(), object()]
    for holder in holders:
        await qb.POOL.acquire_on_behalf_of(holder)
    try:
        with anyio.move_on_after(0.05) as scope:
            await masking(qb.POOL, lambda: ran.append(1))
        assert scope.cancelled_caught
        assert ran == []
        async with anyio.create_task_group() as group:
            group.start_soon(masking, qb.POOL, lambda: ran.append(2))
            await anyio.sleep(0.05)
            assert ran == []
            qb.POOL.release_on_behalf_of(holders.pop())
        assert ran == [2]
    finally:
        for holder in holders:
            qb.POOL.release_on_behalf_of(holder)
    assert qb.POOL.borrowed_tokens == 0


async def test_kuma_does_not_wait_behind_qbittorrent() -> None:
    holders = [object(), object()]
    for holder in holders:
        await qb.POOL.acquire_on_behalf_of(holder)
    try:
        named = labels("Site", "http", monitor_id=1)
        with anyio.fail_after(5):
            output, _ = await call(
                KUMA, "kuma_status", {METRICS: metrics(f"monitor_status{named} 1")}
            )
        assert (
            output.model_dump()["monitors"][0]["name"] == "<<untrusted:kuma.monitor.name>>Site<</>>"
        )
    finally:
        for holder in holders:
            qb.POOL.release_on_behalf_of(holder)


# --- a call that is cancelled stops, and frees its slot ---------------------------------------


@pytest.mark.timing
async def test_a_cancelled_call_ends_its_thread_at_the_next_check() -> None:
    started = threading.Event()
    checks: list[int] = []

    def long() -> None:
        started.set()
        for _ in range(2000):
            checks.append(1)
            check_cancelled()
            time.sleep(0.005)

    began = time.perf_counter()
    with anyio.move_on_after(0.1):
        await masking(qb.POOL, long)
    assert started.is_set()
    assert time.perf_counter() - began < 2
    assert len(checks) < 200
    assert qb.POOL.borrowed_tokens == 0


async def test_a_thread_that_raises_gives_its_slot_back() -> None:
    def boom() -> None:
        raise ValueError("unexpected")

    for _ in range(5):
        with pytest.raises(ValueError, match="unexpected"):
            await masking(qb.POOL, boom)
    assert qb.POOL.borrowed_tokens == 0
    assert await masking(qb.POOL, lambda: 7) == 7


def test_the_check_is_between_urls_and_between_names(monkeypatch: pytest.MonkeyPatch) -> None:
    class Stop(Exception):
        pass

    calls: list[int] = []

    def stop_after(count: int) -> Any:
        def check() -> None:
            calls.append(1)
            if len(calls) >= count:
                raise Stop

        return check

    listed = [_torrent(f"T{i}", tracker=f"https://h.example.org/u{i}") for i in range(10)]
    monkeypatch.setattr(tq, "check_cancelled", stop_after(4))
    with pytest.raises(Stop):  # in the middle of reading the tracker URLs
        qb._declared(listed, 100)
    assert len(calls) == 4
    calls.clear()
    monkeypatch.setattr(tq, "check_cancelled", stop_after(10**9))
    qb._project(listed, 10)
    assert len(calls) == 10 + 10 + 1  # 10 URLs, 10 names, and the end
    calls.clear()
    monkeypatch.setattr(tq, "check_cancelled", stop_after(14))
    with pytest.raises(Stop):  # after the URLs, in the middle of the names
        qb._project(listed, 10)


def test_kuma_checks_between_monitors_and_urls(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []
    monkeypatch.setattr(km, "check_cancelled", lambda: calls.append(1))
    named = [
        labels(f"S{i}", "http", monitor_id=i, url=f"https://h.example.org/{i}") for i in range(3)
    ]
    body = metrics(*(f"monitor_status{n} 1" for n in named))
    samples = km._samples(body)
    assert len(km._monitors(samples)) == 3
    assert len(calls) >= 6


# --- the clock ----------------------------------------------------------------------------------


class Clock:
    """What ``tq._now`` reads: ``now``, moved by the test, and by ``tick`` at each read."""

    def __init__(self, tick: float = 0.0) -> None:
        self.now = 0.0
        self.tick = tick

    def __call__(self) -> float:
        self.now += self.tick
        return self.now

    def late(self) -> None:
        self.now += tq.DEADLINE + 1


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    found = Clock()
    monkeypatch.setattr(tq, "_now", found)
    return found


def _library_of_urls(count: int) -> list[dict[str, Any]]:
    return [_torrent(f"T{i}", tracker=f"https://h.example.org/{i}") for i in range(count)]


def _all_hidden(projected: list[Any]) -> bool:
    return bool(projected) and all(
        t.name == HIDDEN and t.tracker is not None and "[REDACTED]" in t.tracker for t in projected
    )


def test_a_normal_answer_does_not_expire(clock: Clock) -> None:
    projected, note = qb._project(_library_of_urls(5), 5)
    assert note is None
    assert [t.name for t in projected] == [f"{_N}T{i}<</>>" for i in range(5)]


def test_time_up_while_reading_hides_everything_and_builds_nothing(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    def literals(url: str, *args: Any, **kwargs: Any) -> Iterator[Literal]:
        clock.late()  # the first URL's read takes the time
        yield Literal("secret-value-1", Category.CREDENTIAL)

    def built(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the masker was built")

    monkeypatch.setattr(tq, "url_literals", literals)
    monkeypatch.setattr(masker.Declared, "masker", built)
    projected, note = qb._project(_library_of_urls(4), 4)
    assert note is not None
    assert "10 seconds" in note
    assert _all_hidden(projected)


def test_time_up_in_the_build_hides_everything_and_masks_no_name(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = masker.Declared.masker

    def slow(self: masker.Declared, *args: Any) -> Any:
        clock.late()  # the build takes the time
        return real(self, *args)

    masked: list[bool] = []
    real_torrent = qb._torrent

    def torrent(item: Any, declared: Any) -> Any:
        masked.append(declared is not None)
        return real_torrent(item, declared)

    monkeypatch.setattr(masker.Declared, "masker", slow)
    monkeypatch.setattr(qb, "_torrent", torrent)
    projected, note = qb._project(_with_values(3), 3)
    assert note is not None
    assert not any(masked)
    assert _all_hidden(projected)


def test_time_up_between_names_hides_everything_including_the_names_masked(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    masked: list[bool] = []
    real_torrent = qb._torrent

    def torrent(item: Any, declared: Any) -> Any:
        masked.append(declared is not None)
        if len(masked) == 1:
            clock.late()  # the first name takes the time
        return real_torrent(item, declared)

    monkeypatch.setattr(qb, "_torrent", torrent)
    projected, note = qb._project(_with_values(4), 4)
    assert note is not None
    assert masked[:2] == [True, False]  # one masked, the rest not: and all hidden after
    assert _all_hidden(projected)


def test_time_up_after_the_last_name_hides_everything(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_torrent = qb._torrent
    seen = 0

    def torrent(item: Any, declared: Any) -> Any:
        nonlocal seen
        seen += 1
        if seen == 3:
            clock.late()
        return real_torrent(item, declared)

    monkeypatch.setattr(qb, "_torrent", torrent)
    projected, note = qb._project(_with_values(3), 3)
    assert note is not None
    assert _all_hidden(projected)


def _with_values(count: int) -> list[dict[str, Any]]:
    return [
        _torrent(f"T{i}", tracker="https://h.example.org/announce?passkey=" + "k1" * 12)
        for i in range(count)
    ]


def test_the_shape_of_nested_values_and_near_misses_hides_on_a_ticking_clock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Values ``a*n + "1"`` for many n, and names of near misses: at a small size and, with every
    read of the clock a few seconds, the time is up and nothing is masked."""
    values = [c * n + "1" for n in range(8, 40) for c in "abc"]
    urls = {f"https://h.example.org/{i}": v for i, v in enumerate(values)}
    monkeypatch.setattr(
        tq, "url_literals", lambda url, *a, **k: iter([Literal(urls[url], Category.CREDENTIAL)])
    )
    names = ["a" * 30 + "2" + "b" * 30 + "2"] * 20
    listed = [_torrent(n, tracker=u) for n, u in zip(names, urls, strict=False)]
    projected, note = qb._project(listed, 20)
    assert note is None  # the real clock: it fits, and the names are masked
    monkeypatch.setattr(tq, "_now", Clock(tick=tq.DEADLINE / 6))
    projected, note = qb._project(listed, 20)
    assert note is not None
    assert _all_hidden(projected)


def test_one_long_name_of_one_letter_hides_on_a_ticking_clock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    values = ["a" * n + "1" for n in range(8, 40)]
    urls = {f"https://h.example.org/{i}": v for i, v in enumerate(values)}
    monkeypatch.setattr(
        tq, "url_literals", lambda url, *a, **k: iter([Literal(urls[url], Category.CREDENTIAL)])
    )
    listed = [_torrent("a" * tq.MAX_NAME, tracker=next(iter(urls)))]
    assert qb._project(listed, 1)[1] is None
    monkeypatch.setattr(tq, "_now", Clock(tick=tq.DEADLINE / 2))
    projected, note = qb._project(listed, 1)
    assert note is not None
    assert _all_hidden(projected)


def test_a_host_longer_than_a_host_name_can_be_is_not_masked_or_shown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Masking a host of a megabyte took 34 seconds in one step, which no clock can stop (#352).
    masked: list[object] = []
    field = tq.field

    def recorded(
        kind: str, name: str, value: object, declared: masker.Declared | None
    ) -> str | None:
        if name == "torrent.tracker":
            masked.append(value)
        return field(kind, name, value, declared)

    monkeypatch.setattr(tq, "field", recorded)
    longest = "a." * 126 + "a"
    hosts = [longest, "b" + longest, "a." * 500_000 + "a"]
    assert [len(h) for h in hosts] == [253, 254, 1_000_001]
    shown, note = qb._project(
        [_torrent("Some.Show.S01E01", tracker=f"https://{h}/announce") for h in hosts], 500
    )
    assert note is None
    assert masked == [longest]
    assert [t.tracker is None for t in shown] == [False, True, True]
    assert all(t.name is not None and "Some.Show.S01E01" in t.name for t in shown)


def test_the_reader_stops_at_the_cost_a_single_read_may_take() -> None:
    """With no cost limit, a single URL takes minutes: it bounds the longest step of reading,
    which the clock can not interrupt."""
    assert tq.MAX_SCAN <= 3_000_000_000

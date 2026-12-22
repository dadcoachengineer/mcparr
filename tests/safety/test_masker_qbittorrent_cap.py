"""qBittorrent's masking off the event loop, under a cap that fails closed (#352), and the rows
for the mutations the review of #351 found surviving."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from typing import Any
from urllib.parse import quote

import anyio
import anyio.to_thread
import pytest
from kind_harness import call

from mcparr.kinds import kuma as km
from mcparr.kinds import qbittorrent as qb
from mcparr.kinds.common import MASKING, masking
from mcparr.kinds.kuma import KUMA
from mcparr.kinds.qbittorrent import QBITTORRENT, Torrents
from mcparr.safety.masker import Category, Literal
from mcparr.safety.redact import HeldSecrets, current_held, holding
from mcparr.safety.urls import MAX_URL
from safety.test_masker_qbittorrent import (
    _C,
    _N,
    COUNT,
    INFO,
    PASSKEY,
    PLACES,
    _torrent,
    _torrents,
)

pytestmark = pytest.mark.anyio
_T = "<<untrusted:qbittorrent.torrent.tracker>>"
_HIDDEN = "[REDACTED]<</>>"


# --- off the event loop ---------------------------------------------------------------------------


async def test_the_declaring_and_masking_run_in_a_worker_thread_with_the_call_s_held_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop_thread = threading.get_ident()
    seen: list[tuple[int, HeldSecrets | None]] = []
    real = qb._project
    default = anyio.to_thread.current_default_thread_limiter()

    def spy(listed: list[Any], limit: int) -> Any:
        seen.append((threading.get_ident(), current_held()))
        assert MASKING.borrowed_tokens >= 1
        assert default.borrowed_tokens == 0
        return real(listed, limit)

    monkeypatch.setattr(qb, "_project", spy)
    held = HeldSecrets(["fakesecret1"])
    with holding(held):
        await _torrents([_torrent("Show")])
    [(thread, in_thread)] = seen
    assert thread != loop_thread
    assert in_thread is held


async def test_a_user_name_noted_in_the_thread_reaches_the_held_set_the_warning_reads() -> None:
    # The service's health warning (#300) reads HeldSecrets.seen after the call.
    held = HeldSecrets(["fakeadmin"], watch=["fakeadmin"], user_names=["fakeadmin"])
    with holding(held):
        output = await _torrents([_torrent("Router fakeadmin page")])
    assert output.items[0].name == f"{_N}Router [REDACTED] page<</>>"
    assert held.seen == {"fakeadmin"}


async def test_uptime_kuma_s_masking_runs_in_a_worker_thread_with_the_held_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_kind_kuma import METRICS, labels, metrics

    loop_thread = threading.get_ident()
    seen: list[tuple[int, HeldSecrets | None]] = []
    real = km._monitors

    def spy(samples: list[km.Sample]) -> Any:
        seen.append((threading.get_ident(), current_held()))
        assert MASKING.borrowed_tokens >= 1
        return real(samples)

    monkeypatch.setattr(km, "_monitors", spy)
    held = HeldSecrets(["fakeadmin"], watch=["fakeadmin"], user_names=["fakeadmin"])
    named = labels("Router fakeadmin page", "http", monitor_id=1)
    body = metrics(f"monitor_status{named} 1")
    with holding(held):
        output, _ = await call(KUMA, "kuma_status", {METRICS: body})
    [(thread, in_thread)] = seen
    assert thread != loop_thread
    assert in_thread is held
    assert held.seen == {"fakeadmin"}
    assert "Router [REDACTED] page" in output.model_dump_json()


# --- the cap --------------------------------------------------------------------------------------


def _keyed(count: int) -> list[dict[str, Any]]:
    """Torrents whose trackers hold ``count`` distinct passkeys in all, one in each."""
    return [
        _torrent(
            f"Show {i} k{i:015d}x",
            category=f"cat-{i}",
            tracker=f"https://tracker.example.org/k{i:015d}x/announce",
            size=700 + i,
        )
        for i in range(count)
    ]


async def test_an_answer_at_the_cap_is_masked_and_one_past_it_is_hidden(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(qb, "MAX_DECLARED", 4)
    at = await _torrents(_keyed(4))
    assert at.note is None
    assert at.items[2].name == f"{_N}Show 2 [REDACTED]<</>>"
    past = await _torrents(_keyed(5))
    assert past.note is not None


async def test_past_the_cap_every_name_category_and_host_is_the_marker_and_the_rest_is_shown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(qb, "MAX_DECLARED", 3)
    listed = _keyed(6)
    listed[0]["name"] = "A name with no passkey in it"
    listed[1]["tracker"] = "not a url"
    output = await _torrents(listed, limit=4)
    assert output.returned == 4
    assert output.truncated
    for item in output.items:
        assert item.name == f"{_N}{_HIDDEN}"
        assert item.category == f"{_C}{_HIDDEN}"
    assert [i.tracker for i in output.items] == [
        f"{_T}{_HIDDEN}",
        None,
        f"{_T}{_HIDDEN}",
        f"{_T}{_HIDDEN}",
    ]
    assert [i.size for i in output.items] == [700, 701, 702, 703]
    assert [i.state for i in output.items] == ["stalledUP"] * 4
    assert all(i.added is not None for i in output.items)
    dump = json.dumps(output.model_dump(mode="json"))
    assert "k000000000000001x" not in dump
    assert "tracker.example.org" not in dump


async def test_the_note_is_in_the_structured_result_and_the_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(qb, "MAX_DECLARED", 2)
    answers = {INFO: _keyed(3), COUNT: b"3"}
    output, _ = await call(QBITTORRENT, "qbittorrent_torrents", answers)
    assert isinstance(output, Torrents)
    note = output.model_dump(mode="json")["note"]
    assert note is not None
    assert "more than MCParr can mask in one call (over 2 tracker values" in note
    assert "smaller limit or a category" in note
    assert note in output.text()
    assert output.text().splitlines()[1] == note


async def test_an_answer_under_the_cap_has_no_note() -> None:
    output = await _torrents(_keyed(3))
    assert output.model_dump(mode="json")["note"] is None
    assert "more tracker values" not in output.text()


def test_the_hidden_answer_does_not_depend_on_the_answer_s_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(qb, "MAX_DECLARED", 3)
    listed = _keyed(6)
    first = qb._project(listed, 6)
    second = qb._project(list(reversed(listed)), 6)
    assert first[1] == second[1] is not None
    assert [t.name for t in first[0]] == [t.name for t in second[0]]


def test_reading_stops_when_the_cap_is_passed(monkeypatch: pytest.MonkeyPatch) -> None:
    read: list[str] = []

    def endless(url: str, *args: Any, **kwargs: Any) -> Iterator[Literal]:
        read.append(url)
        for i in range(10**9):  # never ends, unless the reader stops
            yield Literal(f"value-{len(read)}-{i}", Category.CREDENTIAL)

    monkeypatch.setattr(qb, "url_literals", endless)
    listed = [_torrent(f"T{i}", tracker=f"https://t{i}.example.org/a") for i in range(1000)]
    assert qb._declared(listed, 50) is None
    assert len(read) == 1


def _urls(start: int, count: int) -> str:
    return "".join(
        "&tr=" + quote(f"https://t.example.org/key{i:013d}xyz/announce", safe="")
        for i in range(start, start + count)
    )


def test_a_far_larger_answer_than_the_cap_is_read_to_the_cap_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(qb, "MAX_DECLARED", 200)
    listed = [_torrent("Big", magnet_uri="magnet:?xt=urn:btih:8c21" + _urls(0, 20_000))]
    started = time.perf_counter()
    projected, note = qb._project(listed, 50)
    assert time.perf_counter() - started < 1.0
    assert note is not None
    assert projected[0].name == f"{_N}{_HIDDEN}"


def test_a_call_just_under_the_cap_is_masked_within_the_time_a_call_takes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(qb, "MAX_DECLARED", 300)
    listed = [
        _torrent(
            f"Show {i} key{i * 3:013d}xyz",
            magnet_uri="magnet:?xt=urn:btih:8c21" + _urls(i * 3, 3),
        )
        for i in range(100)
    ]
    started = time.perf_counter()
    projected, note = qb._project(listed, 50)
    assert time.perf_counter() - started < 1.0
    assert note is None
    assert projected[7].name == f"{_N}Show 7 [REDACTED]<</>>"


def test_a_large_real_library_is_under_every_cap() -> None:
    # 500 torrents with 20 tracker URLs each and 2 passkeys of 64 characters in each URL.
    listed = [
        _torrent(
            f"Show {t}",
            magnet_uri="magnet:?xt=urn:btih:8c21"
            + "".join(
                "&tr=" + quote(f"https://t{u}.example.org/{t:032d}{u:032d}/{u:031d}z{t:032d}/x", "")
                for u in range(20)
            ),
        )
        for t in range(500)
    ]
    declared = qb._declared(listed, qb.MAX_DECLARED)
    assert declared is not None
    assert len(declared.literals) == 20_000
    assert 2 * len(declared.literals) <= qb.MAX_DECLARED
    work = sum(qb._weight(lit.value) for lit in declared.literals)
    assert work == 1_280_000
    assert 1.5 * work <= qb.MAX_MASK_WORK


# --- the mutations the review of #351 found surviving ---------------------------------------------


async def test_a_raw_unencoded_tracker_in_a_magnet_link_is_read() -> None:
    url = PLACES["a path segment"](PASSKEY)
    magnet = f"magnet:?xt=urn:btih:8c21&dn=x&tr={url}"
    assert "%" not in magnet
    output = await _torrents([_torrent("Other", magnet_uri=magnet), _torrent(f"Show.{PASSKEY}")])
    assert output.items[1].name == f"{_N}Show.[REDACTED]<</>>"


async def test_a_semicolon_separates_a_magnet_link_s_parameters() -> None:
    url = quote(PLACES["a path segment"](PASSKEY), safe="")
    magnet = f"magnet:?xt=urn:btih:8c21;dn=x;tr={url}"
    assert "&" not in magnet
    output = await _torrents([_torrent("Other", magnet_uri=magnet), _torrent(f"Show.{PASSKEY}")])
    assert output.items[1].name == f"{_N}Show.[REDACTED]<</>>"


@pytest.mark.parametrize(
    "url",
    [
        "https://tracker.example.org/announce?abcdefghijklmnop=xy",
        "https://tracker.example.org/announce/abcdefghijklmnop=xy",
        "https://tracker.example.org/announce?abc12345=xy",
    ],
)
async def test_a_parameter_s_name_is_not_a_passkey_but_its_value_is(url: str) -> None:
    name = url.rsplit("=", 1)[0].rsplit("?", 1)[-1].rsplit("/", 1)[-1]
    output = await _torrents([_torrent(f"A {name} B", tracker=url)])
    assert output.items[0].name == f"{_N}A {name} B<</>>"
    valued = url.rsplit("=", 1)[0] + "=" + PASSKEY
    output = await _torrents([_torrent(f"A {PASSKEY} B", tracker=valued)])
    assert output.items[0].name == f"{_N}A [REDACTED] B<</>>"


@pytest.mark.parametrize(
    ("segment", "shown"),
    [
        ("abcdefg" + "%E2%80%8B" * 9, "abcdefg"),  # 16 characters, 7 of them visible
        ("abc1%E2%80%8B234", "abc1234"),  # 8 with a letter and a digit, 7 visible
        ("%C2%AD" * 8 + "abcdefgh", "abcdefgh"),  # 16, 8 visible, letters only
    ],
)
async def test_a_passkey_s_length_is_counted_without_invisible_characters(
    segment: str, shown: str
) -> None:
    url = f"https://tracker.example.org/{segment}/announce"
    output = await _torrents([_torrent(f"A {shown} B", tracker=url)])
    assert output.items[0].name == f"{_N}A {shown} B<</>>"
    # With enough visible characters, the same segment is a passkey.
    long = f"https://tracker.example.org/{PASSKEY[:8]}%E2%80%8B{PASSKEY[8:]}/announce"
    output = await _torrents([_torrent(f"A {PASSKEY} B", tracker=long)])
    assert output.items[0].name == f"{_N}A [REDACTED] B<</>>"


# --- the other limits, each with a test that fails without it ---------------------------------


def _named(length: int, count: int, **extra: Any) -> list[dict[str, Any]]:
    return [_torrent(f"{i:05d}" + "n" * (length - 5), **extra) for i in range(count)]


def test_the_text_of_the_names_is_counted_before_any_masking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def never(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("masking began")

    monkeypatch.setattr(qb, "MAX_TEXT", 1000)
    monkeypatch.setattr(qb, "_declared", never)
    over = _named(501, 2)  # 1,002 characters with the categories
    over = [{**t, "category": ""} for t in over]
    projected, note = qb._project(over, 50)
    assert note is not None
    assert [t.name for t in projected] == [f"{_N}{_HIDDEN}"] * 2
    # A name that is not shown is not counted, and a category is.
    monkeypatch.undo()
    monkeypatch.setattr(qb, "MAX_TEXT", 1000)
    under = [*_named(500, 2), *_named(100_000, 1)]
    under = [{**t, "category": ""} for t in under]
    assert qb._project(under, 2)[1] is None
    withcat = [{**t, "category": "c"} for t in under[:2]]
    assert qb._project(withcat, 2)[1] is not None


def test_the_names_of_a_large_answer_are_hidden_before_they_are_masked() -> None:
    # 500 names of 30,000 characters with the values of an answer to mask: the cost of masking each
    # grows with the values, so it is refused at the names.
    listed = [_torrent("x" * 30_000, tracker=f"https://h/?token={i:010d}") for i in range(500)]
    started = time.perf_counter()
    _, note = qb._project(listed, 500)
    assert note is not None
    assert time.perf_counter() - started < 1.0


def test_the_real_scan_budget_hides_the_names_of_a_crafted_url() -> None:
    # No time is asserted: with the budget raised past this URL's cost, it is read whole (about a
    # second) and no name is hidden.
    assert qb.MAX_SCAN == 3_000_000_000
    listed = [_torrent("Other", tracker=f"https://h.example.org/{'a/@' * 6000}"), _torrent("P")]
    projected, note = qb._project(listed, 50)
    assert note is not None
    assert [t.name for t in projected] == [f"{_N}{_HIDDEN}"] * 2


def test_a_tracker_parameter_over_the_longest_url_is_refused_before_it_is_decoded() -> None:
    raw = "%41" * (MAX_URL // 3 + 1)
    assert len(raw) > MAX_URL
    listed = [_torrent("Other", magnet_uri=f"magnet:?xt=a&tr={raw}")]
    projected, note = qb._project(listed, 50)
    assert note is not None
    assert projected[0].name == f"{_N}{_HIDDEN}"


def test_the_shared_trackers_of_a_large_library_are_declared_and_not_hidden() -> None:
    # 500 torrents, each with the same 400 tracker URLs, one 32-character passkey in each.
    trackers = [f"https://t{u}.example.org/{u:032d}/announce" for u in range(400)]
    magnet = "magnet:?xt=urn:btih:8c21" + "".join(f"&tr={quote(t, safe='')}" for t in trackers)
    listed = [
        _torrent(f"Show {t}", magnet_uri=magnet, tracker=trackers[t % 400]) for t in range(500)
    ]
    declared = qb._declared(listed, qb.MAX_DECLARED)
    assert declared is not None
    assert len(declared.literals) == 400


# --- the masking threads --------------------------------------------------------------------------


async def test_masking_runs_in_its_own_small_limiter_not_anyio_s_default() -> None:
    assert MASKING.total_tokens == 2
    default = anyio.to_thread.current_default_thread_limiter()
    assert MASKING is not default
    inside: list[tuple[int, int]] = []

    def work() -> None:
        inside.append((MASKING.borrowed_tokens, default.borrowed_tokens))

    await masking(work)
    assert inside == [(1, 0)]


async def test_a_call_past_the_limiter_waits_for_its_turn_and_can_be_cancelled() -> None:
    ran: list[int] = []
    holders = [object(), object()]
    for holder in holders:
        await MASKING.acquire_on_behalf_of(holder)
    try:
        with anyio.move_on_after(0.05) as scope:
            await masking(lambda: ran.append(1))
        assert scope.cancelled_caught
        assert ran == []
        async with anyio.create_task_group() as group:
            group.start_soon(masking, lambda: ran.append(2))
            await anyio.sleep(0.05)
            assert ran == []
            MASKING.release_on_behalf_of(holders.pop())
        assert ran == [2]
    finally:
        for holder in holders:
            MASKING.release_on_behalf_of(holder)
    assert MASKING.borrowed_tokens == 0

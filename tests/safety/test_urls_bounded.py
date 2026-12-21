"""The URL reader is bounded for any URL (#352), and declares what it declared before.

1. Equality: the reader declares the same values, in the same order, as the one at 285f88f
   (``reference_urls``), on exact rows and on seeded random URLs, with and without passkeys.
2. Bounds: a URL built to make the old reader take seconds or minutes is read in a fraction of a
   second, or, where it costs more than its budget, refused with :class:`OverBudget`, which
   ``qbittorrent_torrents`` answers as it answers a call past the cap: every name hidden, with the
   note. Each case is sized so that the old reader would take well over a second.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

import pytest

from mcparr.kinds import qbittorrent as qb
from mcparr.safety.urls import MAX_URL, Budget, OverBudget, url_literals
from safety.reference_urls import url_literals as reference
from safety.test_masker_qbittorrent import _N, _torrent

H = "https://h.example.org/"
HIDDEN = f"{_N}[REDACTED]<</>>"

# --- the reader declares what it declared -------------------------------------------------------

ATOMS = [
    "@", "/", "=", "?", "#", ";", "&", ":", "a", "b", "x", "tr", "k=v", "key=", "::", "@@", "//",
    "Pk7vQ2xLm9TzB4nR", "abc12345", "abcdefgh", "12345678", "1234567890123456", "token", "apikey",
    "passkey", "pass", "user", "h.example.org", "https://", "http://", "true", "health", "[::1]",
    "[", "]", " ", "\\", ":8080", "%41", "%C3%A9", "%E9", "%2F", "%40", "%3D", "%26", "%", "%ZZ",
    "+", "\u200b", "%E2%80%8B", "\u00e9",
]  # fmt: skip


def _random_url(rng: random.Random) -> str:
    parts: list[str] = []
    for _ in range(rng.randint(1, 25)):
        roll = rng.random()
        if roll < 0.07:
            parts.append("https://")
        elif roll < 0.12:
            inner = f"https://h/{rng.choice(ATOMS)}{rng.choice(ATOMS)}={rng.choice(ATOMS)}"
            parts.append(quote(inner, safe=""))
        else:
            parts.append(rng.choice(ATOMS))
    url = "".join(parts)
    roll = rng.random()
    if roll < 0.75:
        return "https://" + url
    return "https://h/?a=" + url if roll < 0.9 else url


@pytest.mark.parametrize("passkeys", [False, True])
def test_the_reader_declares_what_the_one_at_285f88f_declared(passkeys: bool) -> None:
    rng = random.Random(352)  # noqa: S311 - a seeded corpus, not a secret
    declared = 0
    for _ in range(1000):
        url = _random_url(rng)
        expected = list(reference(url, passkeys=passkeys))
        assert list(url_literals(url, passkeys=passkeys)) == expected, url
        assert list(url_literals(url, passkeys=passkeys, budget=Budget(10**12))) == expected, url
        declared += bool(expected)
    assert declared > 100  # the corpus reaches what it compares


ROWS = [
    "https://u:p@h/",
    "https://u:pw99@h/a?x=1",
    "https://u:a@b@c@h/p",
    "https://u:a/b@h/p",
    "https://u/x:pw99@h/p",
    "https://:pw99@h/",
    "https://u:@h/",
    "https://u:p@@h/",
    "https://u:p@h/a/@h2/b@h3/c",
    "https://u:p@[::1]:80/x",
    "https://u:p@h:80x/",
    "https://u:p@h\\x",
    "https://h/Pk7vQ2xLm9TzB4nR/announce",
    "https://h/a/Pk7vQ2xLm9TzB4nR=1",
    "https://h/announce?abcdefghijklmnop=xy",
    "https://h/?token=%C3%A9abcdefgh&k=a+b&k=a%20b",
    "https://h/?a=https%3A%2F%2Fx%2F%3Ftoken%3Dabcd1234",
    "https://h/a@b/c@d?x=Pk7vQ2xLm9TzB4nR@h/Zq9Wm2xLt4Bn7RPk",
    "https://h\\@h\\@h\\@Pk7vQ2xLm9TzB4nR",
    "https://h/ab+cd1234ef?x=ab+cd1234ef",
    "https://h/abc%E2%80%8B1234/x",
    "https://h/?token=%C2%ADhealth&secret=%C2%AD1234",
]


@pytest.mark.parametrize("url", ROWS)
@pytest.mark.parametrize("passkeys", [False, True])
def test_exact_rows_declare_what_the_old_reader_declared(url: str, passkeys: bool) -> None:
    assert list(url_literals(url, passkeys=passkeys)) == list(reference(url, passkeys=passkeys))


# --- the bounds ---------------------------------------------------------------------------------

LIMIT = 1.0  # the most a test may take; each takes about 0.3 s or less under coverage


def _timed(read: Callable[[], Any]) -> Any:
    started = time.perf_counter()
    result = read()
    assert time.perf_counter() - started < LIMIT
    return result


def test_many_at_signs_are_read_in_proportion_without_passkeys() -> None:
    # The reference takes about 0.55 s for 4,000 of these and grows with the square.
    url = H + "a/@" * 200_000
    assert _timed(lambda: list(url_literals(url))) == []
    # With a colon first, each ``@`` a host follows declares the text before it, as ever, so the
    # values are many; a budget refuses them.
    url = "https://u:p@h/" + "a/@" * 200_000
    with pytest.raises(OverBudget):
        _timed(lambda: list(url_literals(url, budget=Budget(10**9))))


@pytest.mark.parametrize(
    ("url", "units"),
    [
        (H + "a/@" * 20_000, 100_000_000),
        (H + "h\\@" * 20_000, 100_000_000),
        ("https://u:p@h/" + "a/@" * 20_000, 100_000_000),
        (H + "?a=" + "a/@" * 20_000, 100_000_000),
        ("https://h/?a=" * 3 + H + "a/@" * 20_000, 100_000_000),
        ("https://h/?a=" + quote(H + "a/@" * 20_000, safe=""), 100_000_000),
        (H + "?x=" + "&k=v" * 100_000, 10_000_000),
        (H + "%41" * 100_000, 1_000_000),
        (H + "%C3%A9" * 50_000, 1_000_000),
        (H + "\u200b" * 100_000 + "?x=" + "\u200b" * 100_000, 10_000_000),
        (H + "?token=" + "%C3%A9" * 50_000, 1_000_000),
    ],
    ids=[
        "a/@",
        "h\\@",
        "colon then a/@",
        "in a parameter",
        "nested",
        "percent-encoded",
        "many pairs",
        "percent escapes",
        "latin-1 escapes",
        "invisible",
        "a long token",
    ],
)
def test_a_crafted_url_costs_no_more_than_its_budget(url: str, units: int) -> None:
    def read() -> None:
        with pytest.raises(OverBudget):
            list(url_literals(url, passkeys=True, budget=Budget(units)))

    _timed(read)


def test_the_cost_of_many_at_signs_grows_with_the_square_of_the_url() -> None:
    def cost(n: int) -> int:
        budget = Budget(10**12)
        list(url_literals(H + "a/@" * n, passkeys=True, budget=budget))
        return 10**12 - budget.left

    assert cost(200) > 3 * cost(100)
    assert cost(400) > 3 * cost(200)


def test_a_url_past_the_longest_is_refused_with_a_budget() -> None:
    with pytest.raises(OverBudget):
        list(url_literals(H + "a" * MAX_URL, budget=Budget(10**12)))
    assert list(url_literals(H + "a" * (MAX_URL - len(H)), budget=Budget(10**12))) == []


def test_a_read_for_passkeys_always_has_a_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("mcparr.safety.urls.DEFAULT_BUDGET", 100_000_000)
    with pytest.raises(OverBudget):
        _timed(lambda: list(url_literals(H + "a/@" * 20_000, passkeys=True)))


# --- qbittorrent_torrents answers a read it can not afford as it answers a call past the cap ----


def _magnet_of(*trackers: str) -> str:
    return "magnet:?xt=urn:btih:8c21" + "".join(f"&tr={quote(t, safe='')}" for t in trackers)


CRAFTED = {
    "a/@": {"tracker": H + "a/@" * 20_000},
    "h\\@": {"tracker": H + "h\\@" * 20_000},
    "u:p@": {"tracker": "https://u:" + "p@h/" * 30_000},
    "magnet a/@": {"magnet_uri": _magnet_of(H + "a/@" * 20_000)},
    "many short tr": {"magnet_uri": "magnet:?xt=a" + "&tr=x" * 100_000},
    "many different tr": {
        "magnet_uri": "magnet:?xt=a" + "".join(f"&tr=https://h/{i:020d}" for i in range(20_000))
    },
    "a URL past the longest": {"tracker": H + "a" * MAX_URL},
    "a value past the longest": {"tracker": H + "?x=" + "ab12" * 2000},
}


@pytest.mark.parametrize("crafted", CRAFTED)
def test_a_crafted_tracker_hides_every_name_within_the_time_of_a_call(
    crafted: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(qb, "MAX_SCAN", 100_000_000)
    listed = [_torrent("Other", **CRAFTED[crafted]), _torrent("Plain")]
    projected, note = _timed(lambda: qb._project(listed, 50))
    assert note is not None
    assert [t.name for t in projected] == [HIDDEN, HIDDEN]


def test_many_separators_cost_nothing_to_read() -> None:
    listed = [_torrent("Show", magnet_uri="magnet:?xt=a" + "&;" * 2_000_000)]
    projected, note = _timed(lambda: qb._project(listed, 50))
    assert note is None
    assert projected[0].name == f"{_N}Show<</>>"


def test_a_declared_value_of_work_past_the_cap_hides_the_names() -> None:
    listed = [_torrent("Show", tracker=f"https://h/{'a' * 32}/x"), _torrent("Two")]
    declared = qb._declared(listed, 100, work=32)
    assert declared is not None
    assert qb._declared(listed, 100, work=31) is None
    # A character the masker handles dearly counts as many.
    assert qb._weight("a" * 32) == 32
    assert qb._weight("a%41\u200b") == 5 + 59 * 2


def test_a_value_longer_than_a_credential_hides_the_names() -> None:
    listed = [_torrent("Show", tracker=f"https://u:{'a' * (qb.MAX_VALUE + 1)}@h/")]
    assert qb._declared(listed, 100) is None
    listed = [_torrent("Show", tracker=f"https://u:{'a' * qb.MAX_VALUE}@h/")]
    assert qb._declared(listed, 100) is not None


@pytest.mark.anyio
async def test_uptime_kuma_reads_a_monitor_url_of_many_at_signs_in_proportion() -> None:
    from kind_harness import call
    from test_kind_kuma import METRICS, labels, metrics

    from mcparr.kinds.kuma import KUMA

    # The reference takes about 20 s for 20,000 of these.
    named = labels("Site", "http", monitor_id=1, url=H + "a/@" * 30_000)
    body = metrics(f"monitor_status{named} 1")
    started = time.perf_counter()
    output, _ = await call(KUMA, "kuma_status", {METRICS: body})
    assert time.perf_counter() - started < LIMIT
    assert output.model_dump()["monitors"][0]["name"] == "<<untrusted:kuma.monitor.name>>Site<</>>"

"""qBittorrent on the shared masker (#333, step 2), against the migration bar.

1. Realistic text is unchanged: ``qbittorrent_torrents`` and ``qbittorrent_categories`` return
   the corpus of ``masking_corpus.qbt_corpus`` as main (``5a2c2df``) returned it, with and without
   held values, under every hash seed, but for the differences below, each of which masks more.
2. No passkey leaks: a value a tracker URL declares, in each place the working definition on #333
   names, is masked in every torrent's name and category, in each encoding the owner pinned (made
   by the tests' own encoders), across the cut; the definition's edges are exact rows.
3. The declared values do not depend on the order of the answer.

Uptime Kuma, which reads URLs by the same reader, gets no passkey rule.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import quote

import masking_corpus
import pytest
from kind_harness import call

from mcparr.kinds import qbittorrent as qb
from mcparr.kinds import torrents as tq
from mcparr.kinds.common import text, unfenced
from mcparr.kinds.kuma import KUMA, Monitors
from mcparr.kinds.qbittorrent import QBITTORRENT, Categories, Torrents
from mcparr.safety.fence import TRUNCATION_MARKER
from mcparr.safety.masker import MARKERS, Category, Declared
from mcparr.safety.redact import HeldSecrets, holding, redact, shows_other
from mcparr.safety.urls import Budget, url_literals
from safety.test_masker import SEEDS, encoded

SNAPSHOT = json.loads(masking_corpus.QBT_SNAPSHOT.read_text(encoding="utf-8"))
INFO = "/api/v2/torrents/info"
COUNT = "/api/v2/torrents/count"
CATEGORIES = "/api/v2/torrents/categories"
_N = "<<untrusted:qbittorrent.torrent.name>>"
_C = "<<untrusted:qbittorrent.torrent.category>>"
_L = "<<untrusted:qbittorrent.category.name>>"
CUT = 300
pytestmark = pytest.mark.anyio


# --- bar 1: realistic text is unchanged ---------------------------------------------------------

_IP_AND_JWT = (
    "=[REDACTED-IP]eyJdpfWkgMKn0Je.hLhb4aSmUk63.Pu6Mgqa.b@mail.example.org"
    "920e23fc3103aadcca5da9e661c3a0f43c2x3u@example.com"
    "acBP0Eg4Mi8a2zz2aax2cb7ca775077f411f2001a95a31725e1b57"
)
_USERINFO = "the password of a tracker URL's userinfo, masked wherever it stands (bar 3)"
_PARAM = "the value of a tracker URL's credential-named parameter, masked wherever it stands"
_PASSKEY = "a passkey of a tracker's URL, masked wherever it stands (the definition on #333)"
_SHAPE = (
    "a path segment of a tracker's URL that is shaped as a passkey (8 characters with a letter "
    "and a digit): an accepted difference, the definition on #333 lists it"
)
_FORMS = "a passkey in a form main did not look for (bar 2): other case, percent-encoded, split"
_USER = (
    "the user name of a tracker URL, declared as a user_name and masked as a whole word in any "
    "case (step 4g)"
)
_PASSWORD = "a password with punctuation before an @ and a host, masked whole (#357)"
# Each corpus name ``qbittorrent_torrents`` now returns otherwise than main, with and without held
# values: what it returns, and why. Every one masks more.
DIFFERENCES: dict[str, tuple[str, str]] = {
    _IP_AND_JWT: (
        f"{_N}=[REDACTED-IP][REDACTED-EMAIL]@example.[REDACTED]<</>>",
        _PASSWORD,
    ),
    'apikey=Y1Z":65:62::9143a1:b:b9:a9d[REDACTED-EMAIL] =Pa55word': (
        f'{_N}apikey=[REDACTED]":65:62::9143a1:b:b9:[REDACTED-EMAIL] =Pa55word<</>>',
        _PASSWORD,
    ),
    "%%a.bx@3-1.com_.@db4.example.org:F2TUmv!byazcyy@4xe1y2b.y5d1xyc.example.org": (
        f"{_N}[REDACTED-EMAIL]_.@db4.example.org:[REDACTED-EMAIL]<</>>",
        _PASSWORD,
    ),
    "Backups fake-password-0000": (f"{_N}Backups [REDACTED]<</>>", _USERINFO),
    "Push fake-token-0000": (f"{_N}Push [REDACTED]<</>>", _PARAM),
    "Long " * 39 + "fake-password-0000 end": (f"{_N}{'Long ' * 39}[REDACTED] end<</>>", _USERINFO),
    "Watcher heartbeat": (f"{_N}[REDACTED] heartbeat<</>>", _USER),
    "WATCHER": (f"{_N}[REDACTED]<</>>", _USER),
    "watcher heartbeat": (f"{_N}[REDACTED] heartbeat<</>>", _USER),
    "Uploaded by trackuser": (f"{_N}Uploaded by [REDACTED]<</>>", _USER),
    "TrackUser uploads": (f"{_N}[REDACTED] uploads<</>>", _USER),
    "Show.Name.S01E01.1080p.fake-passkey-0000.mkv": (
        f"{_N}Show.Name.S01E01.1080p.[REDACTED].mkv<</>>",
        _PARAM,
    ),
    "Show.Name.S01E01.Zk93fLq0Pw71xYtB.mkv": (
        f"{_N}Show.Name.S01E01.[REDACTED].mkv<</>>",
        _PASSKEY,
    ),
    "Movie.Title.2022.x264-1080p.mkv": (f"{_N}Movie.Title.2022.[REDACTED].mkv<</>>", _SHAPE),
    "Movie.Title.2022.fake%2Dpasskey%2D0000.mkv": (
        f"{_N}Movie.Title.2022.[REDACTED].mkv<</>>",
        _FORMS,
    ),
    "Movie.Title.2022.FAKE-PASSKEY-0000.mkv": (
        f"{_N}Movie.Title.2022.[REDACTED].mkv<</>>",
        _FORMS,
    ),
    "Movie.Title.2022.fake-pass\u200bkey-0000.mkv": (
        f"{_N}Movie.Title.2022.[REDACTED].mkv<</>>",
        "main showed it: the fence drops the invisible character after the redactor looked",
    ),
}
# Only while MCParr holds the credentials of the corpus: a held credential in a case main did not
# match (it matches a user name in the case written, and a credential in any case).
DIFFERENCES_HELD: dict[str, tuple[str, str]] = {
    "Mediafake.Presents.Movie.Title.2022": (
        f"{_N}[REDACTED].Presents.Movie.Title.2022<</>>",
        "a held credential, in another case than it is held in (bar 2)",
    ),
}
CATEGORY_DIFFERENCES: dict[str, tuple[str, str]] = {
    "uploads fake-token-0000": (f"{_C}uploads [REDACTED]<</>>", _PARAM),
    "x264-1080p": (f"{_C}[REDACTED]<</>>", _SHAPE),
}


@pytest.fixture(scope="module")
def seeded() -> dict[str, Any]:
    """What a process gives under each hash seed, all run at once."""
    script = str(Path(masking_corpus.__file__))
    runs = {
        seed: subprocess.Popen(
            [sys.executable, script, "--qbittorrent"],
            env={**os.environ, "PYTHONHASHSEED": seed},
            stdout=subprocess.PIPE,
            text=True,
        )
        for seed in SEEDS
    }
    out: dict[str, Any] = {}
    for seed, run in runs.items():
        stdout, _ = run.communicate(timeout=600)
        assert run.returncode == 0, seed
        out[seed] = json.loads(stdout)
    return out


def test_the_snapshot_is_main_s() -> None:
    assert SNAPSHOT["commit"] == masking_corpus.QBT_COMMIT
    assert SNAPSHOT["held"] == list(masking_corpus.QBT_HELD)
    assert SNAPSHOT["trackers"] == list(masking_corpus.QBT_TRACKERS)
    assert SNAPSHOT["categories"] == list(masking_corpus.QBT_CATEGORIES)
    assert SNAPSHOT["names"] == masking_corpus.qbt_corpus()
    assert len(SNAPSHOT["names"]) > 300


def _expected(mode: str) -> dict[str, list[str | None]]:
    """Main's output for the corpus, with each difference applied."""
    main = SNAPSHOT["returned"][mode]
    differences = DIFFERENCES | (DIFFERENCES_HELD if mode == "held" else {})
    cats = [masking_corpus.QBT_CATEGORIES[i % len(masking_corpus.QBT_CATEGORIES)] for i in _rows()]
    return {
        "names": [
            differences.get(n, (out, ""))[0]
            for n, out in zip(SNAPSHOT["names"], main["names"], strict=True)
        ],
        "categories": [
            CATEGORY_DIFFERENCES.get(c, (out, ""))[0]
            for c, out in zip(cats, main["categories"], strict=True)
        ],
        "trackers": main["trackers"],
        # Masked with the torrent list's values, as a torrent's category is (#661).
        "category_list": [
            CATEGORY_DIFFERENCES[c][0].replace(_C, _L) if c in CATEGORY_DIFFERENCES else out
            for c, out in zip(
                sorted(masking_corpus.QBT_CATEGORIES), main["category_list"], strict=True
            )
        ],
    }


def _rows() -> range:
    return range(len(SNAPSHOT["names"]))


@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("mode", ["held", "plain"])
def test_the_corpus_is_returned_as_main_returned_it(
    seed: str, mode: str, seeded: dict[str, Any]
) -> None:
    assert seeded[seed][mode] == _expected(mode)


@pytest.mark.parametrize("mode", ["held", "plain"])
def test_the_tracker_hosts_and_category_names_are_returned_as_main_returned_them(
    mode: str,
) -> None:
    main = SNAPSHOT["returned"][mode]
    assert any(t and "tracker.example.org" in t for t in main["trackers"])
    assert any(t and "[REDACTED-IP]" in t for t in main["trackers"])
    assert main["category_list"]


def _differences() -> list[tuple[str, str, str, str]]:
    """Each difference as (mode, field, input, now) with main's output beside it, in the corpus."""
    found: list[tuple[str, str, str, str]] = []
    for mode in ("held", "plain"):
        main = SNAPSHOT["returned"][mode]
        differences = DIFFERENCES | (DIFFERENCES_HELD if mode == "held" else {})
        for name, out in zip(SNAPSHOT["names"], main["names"], strict=True):
            if name in differences:
                found.append((mode, "names", name, out))
        for i, out in zip(_rows(), main["categories"], strict=True):
            category = masking_corpus.QBT_CATEGORIES[i % len(masking_corpus.QBT_CATEGORIES)]
            if category in CATEGORY_DIFFERENCES:
                found.append((mode, "categories", category, out))
    return found


def test_each_difference_is_in_the_corpus_and_masks_more() -> None:
    found = _differences()
    # Each listed difference is met in the corpus (the held one only while held).
    assert {n for _, f, n, _ in found if f == "names"} == set(DIFFERENCES) | set(DIFFERENCES_HELD)
    assert {n for _, f, n, _ in found if f == "categories"} == set(CATEGORY_DIFFERENCES)
    for mode, field, value, main in found:
        table = CATEGORY_DIFFERENCES if field == "categories" else DIFFERENCES | DIFFERENCES_HELD
        now = table[value][0]
        assert now != main, (mode, value)
        assert not shows_other(unfenced(now), unfenced(main)), (mode, value)


# --- bar 2: no passkey leaks ---------------------------------------------------------------------

PASSKEY = "Pk7vQ2xLm9TzB4nR"


def _torrent(name: str, **extra: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "name": name,
        "category": "tv",
        "state": "stalledUP",
        "hash": "8c212779b4abde7c6bc608063a0d008b7e40ce32",
        "tracker": "https://tracker.example.org/announce",
        "magnet_uri": "magnet:?xt=urn:btih:8c21&dn=x",
        "added_on": 1765000000,
    }
    return base | extra


def _magnet(*urls: str) -> str:
    return "magnet:?xt=urn:btih:8c21&dn=x" + "".join(f"&tr={quote(u, safe='')}" for u in urls)


# Each place a passkey stands, in a tracker URL: the URL, for the passkey ``p``.
PLACES: dict[str, Callable[[str], str]] = {
    "a path segment": lambda p: f"https://tracker.example.org:443/{p}/announce",
    "a parameter's value, whatever its name": lambda p: (
        f"https://tracker.example.org/announce?x={p}"
    ),
    "a credential-named parameter": lambda p: f"https://tracker.example.org/announce?passkey={p}",
    "the password of the userinfo": lambda p: f"https://user:{p}@tracker.example.org/announce",
    "the fragment": lambda p: f"https://tracker.example.org/announce#id={p}",
    "a URL in a parameter": lambda p: (
        "https://tracker.example.org/redirect?to="
        + quote(f"https://other.example.net/{p}/a", safe="")
    ),
}
# Each way a torrent reports a tracker URL: its ``tracker`` field, or a ``tr=`` of its magnet link.
CARRIERS: dict[str, Callable[[str], dict[str, Any]]] = {
    "the tracker field": lambda url: {"tracker": url},
    "tr=": lambda url: {"magnet_uri": _magnet("udp://open.example.net:1337/announce", url)},
    "tr.1=": lambda url: {
        "magnet_uri": "magnet:?xt=urn:btih:8c21&tr.1=" + quote(url, safe="") + "&tr.2=udp%3A%2F%2Fx"
    },
}


async def _torrents(listed: list[dict[str, Any]], **arguments: Any) -> Torrents:
    answers = {INFO: listed, COUNT: str(len(listed)).encode()}
    output, _ = await call(QBITTORRENT, "qbittorrent_torrents", answers, arguments)
    assert isinstance(output, Torrents)
    return output


@pytest.mark.parametrize("carrier", CARRIERS)
@pytest.mark.parametrize("place", PLACES)
async def test_a_passkey_is_masked_in_every_torrent_s_name_and_category(
    place: str, carrier: str
) -> None:
    url = PLACES[place](PASSKEY)
    listed = [
        _torrent("Other.Show.S01E01", **CARRIERS[carrier](url)),
        _torrent(f"Show.{PASSKEY}.S01E01", category=f"cat-{PASSKEY}"),
        _torrent(f"Film.{PASSKEY.lower()}.2024", category=PASSKEY.upper()),
    ]
    output = await _torrents(listed)
    first, second, third = output.items
    assert first.name == f"{_N}Other.Show.S01E01<</>>"
    assert second.name == f"{_N}Show.[REDACTED].S01E01<</>>"
    assert second.category == f"{_C}[REDACTED]<</>>"
    assert third.name == f"{_N}Film.[REDACTED].2024<</>>"
    assert third.category == f"{_C}[REDACTED]<</>>"
    assert PASSKEY.lower() not in json.dumps(output.model_dump(mode="json")).lower()
    # The host is shown, as a tracker's name, wherever the tracker is told.
    if carrier == "the tracker field":
        assert first.tracker == "<<untrusted:qbittorrent.torrent.tracker>>tracker.example.org<</>>"


async def test_a_tracker_url_and_a_magnet_link_are_never_returned() -> None:
    url = PLACES["a path segment"](PASSKEY)
    output = await _torrents([_torrent("Show", tracker=url, magnet_uri=_magnet(url))])
    dump = json.dumps(output.model_dump(mode="json"))
    assert "magnet" not in dump
    assert "announce" not in dump
    assert PASSKEY not in dump
    assert (
        output.items[0].tracker
        == "<<untrusted:qbittorrent.torrent.tracker>>tracker.example.org<</>>"
    )


async def test_the_tracker_host_is_masked_like_any_text_of_the_call() -> None:
    # A host that holds a declared value (here the userinfo's password) shows no more than a name.
    tracker = "https://user:hostpass9@hostpass9.example.org/announce"
    output = await _torrents([_torrent("Show", tracker=tracker)])
    assert (
        output.items[0].tracker
        == "<<untrusted:qbittorrent.torrent.tracker>>[REDACTED].example.org<</>>"
    )


async def test_a_passkey_of_the_torrent_read_past_the_limit_is_masked_too() -> None:
    listed = [
        _torrent(f"Show.{PASSKEY}.S01E01"),
        _torrent("Second", tracker=PLACES["a path segment"](PASSKEY)),
    ]
    output = await _torrents(listed, limit=1)
    assert output.truncated
    assert [t.name for t in output.items] == [f"{_N}Show.[REDACTED].S01E01<</>>"]


async def test_a_passkey_of_one_torrent_is_masked_in_another_torrent_s_name() -> None:
    listed = [
        _torrent(
            "Film.2024",
            magnet_uri=_magnet(PLACES["a parameter's value, whatever its name"](PASSKEY)),
        ),
        _torrent(f"Film.{PASSKEY}.2025", tracker="https://tracker.example.net/announce"),
    ]
    output = await _torrents(listed)
    assert output.items[1].name == f"{_N}Film.[REDACTED].2025<</>>"


# The corpus' own passkeys (tests/masking_corpus.py, QBT_TRACKERS), each glued to what the corpus'
# other rows hold (an email, an address, a hash): rows the corpus can't hold, since its snapshot
# is main's at 5a2c2df, and a row there is one more name than the snapshot's (#353).
CORPUS_PASSKEY = "9f8e7d6c5b4a39281706f5e4d3c2b1a0"
CORPUS_SEGMENT = "Zk93fLq0Pw71xYtB"
GLUED = [
    (
        f"2001:db8::13%{CORPUS_PASSKEY}_0118b8{CORPUS_PASSKEY * 4}1CneY542693521181bb31e1873f8f0c9"
        f"Show.Name.2021.1080p.BluRay.x264-J1P{CORPUS_PASSKEY}",
        "[REDACTED].Name.2021.1080p.BluRay.[REDACTED]",
    ),
    (
        f"Movie.Title.2022.contact.ops@example.org-{CORPUS_PASSKEY * 4}"
        "V7EKgtdvuMD6_Xk9Qw8Rt2L.1080p",
        "[REDACTED-EMAIL][REDACTED].1080p",
    ),
    (f"Show.Name.S01E01.{CORPUS_SEGMENT * 4}9001:db8::1d9e.mkv", "[REDACTED]"),
    (
        f"192.0.2.31,{CORPUS_SEGMENT} {CORPUS_SEGMENT * 4}"
        "-81d20eab35dcf22aeff55490ef3fd362b219475a",
        "[REDACTED-IP],[REDACTED] [REDACTED][REDACTED]",
    ),
    (
        f"d74{CORPUS_PASSKEY * 4}db336657adea6b4649bfe57ae917e",
        "[REDACTED]",
    ),
]


@pytest.mark.parametrize(("name", "masked"), GLUED)
async def test_a_passkey_glued_to_other_text_masks_what_the_redactor_masks(
    name: str, masked: str
) -> None:
    listed = [
        _torrent(
            "Other.Show",
            tracker=PLACES["a path segment"](CORPUS_PASSKEY),
            magnet_uri=_magnet(PLACES["a path segment"](CORPUS_SEGMENT)),
        ),
        _torrent(name),
    ]
    output = await _torrents(listed)
    assert output.items[1].name == f"{_N}{masked}<</>>"
    assert not shows_other(unfenced(output.items[1].name), redact(name))


async def test_categories_of_an_empty_list_are_masked_for_what_is_held() -> None:
    with holding(HeldSecrets(("pw12", "ab"))):
        output, _ = await call(
            QBITTORRENT,
            "qbittorrent_categories",
            {
                CATEGORIES: {"tv": {}, "xpw12y": {}, "ab": {}, "xaby": {}},
                "/api/v2/torrents/info": [],
            },
        )
    assert isinstance(output, Categories)
    assert output.categories == [
        f"<<untrusted:qbittorrent.category.name>>{shown}<</>>"
        for shown in ("[REDACTED]", "tv", "xaby", "x[REDACTED]y")
    ]


def _edge(segment: str) -> str:
    return PLACES["a path segment"](segment)


# The definition's edges: a segment or a value is a passkey from 16 characters of any kind, or
# from 8 with a letter and a digit. Each is the same in a path, a parameter and a magnet link.
EDGES = [
    ("abc1234", False),  # 7: a letter and a digit
    ("abc12345", True),  # 8
    ("abcdefg1", True),
    ("abcdefghijklmn1", True),  # 15
    ("abcdefghijklmno", False),  # 15, letters only
    ("abcdefghijklmnop", True),  # 16, letters only
    ("123456789012345", False),  # 15, digits only
    ("1234567890123456", True),  # 16, digits only
    ("12345678", False),  # 8, digits only
    ("abcdefgh", False),  # 8, letters only
    ("announce", False),
    ("scrape", False),
    ("tracker.php", False),
    ("announce.php", False),
    ("x264-1080p", True),  # 10: a release's words, as the definition lists
]
WHERE: dict[str, Callable[[str], dict[str, Any]]] = {
    "path": lambda s: {"tracker": _edge(s)},
    "parameter": lambda s: {"tracker": f"https://tracker.example.org/announce?x={s}"},
    "magnet": lambda s: {"magnet_uri": _magnet(_edge(s))},
}


@pytest.mark.parametrize("where", WHERE)
@pytest.mark.parametrize(("segment", "masked"), EDGES)
async def test_the_definition_s_edges_are_exact_rows(
    where: str, segment: str, masked: bool
) -> None:
    listed = [_torrent("Other", **WHERE[where](segment)), _torrent(f"a {segment} b")]
    output = await _torrents(listed)
    shown = "[REDACTED]" if masked else segment
    assert output.items[1].name == f"{_N}a {shown} b<</>>"


@pytest.mark.parametrize(
    ("url", "declared"),
    [
        ("https://tracker.example.org:6969/announce", set()),
        ("https://[2001:db8::1]:6969/0123456789abcdefx/announce", {"0123456789abcdefx"}),
        ("https://user:pw99@tracker.example.org/Zz9Zz9Zz9/announce", {"pw99", "Zz9Zz9Zz9"}),
        (
            "https://tracker.example.org/a%20very%20long%20segment/announce",
            {"a very long segment", "a%20very%20long%20segment"},
        ),
        (
            "https://tracker.example.org/announce?a=b&c=%C3%A9abcdefgh1",
            {"%C3%A9abcdefgh1", "\u00e9abcdefgh1", "\u00c3\u00a9abcdefgh1"},
        ),
        ("not a url 0123456789abcdefghij", set()),
    ],
)
def test_a_tracker_url_declares_these_values(url: str, declared: set[str]) -> None:
    found = list(url_literals(url, passkeys=True))
    assert {lit.value for lit in found} == declared
    assert all(lit.category is Category.CREDENTIAL for lit in found)


def test_the_host_and_the_port_are_never_declared() -> None:
    url = "https://abcdefghijklmnopqrstuvwx1.example.org:123456789012345678/announce"
    assert {lit.value for lit in url_literals(url, passkeys=True)} == set()


async def test_each_distinct_tracker_url_is_read_once(monkeypatch: pytest.MonkeyPatch) -> None:
    read: list[str] = []
    real = url_literals

    def counting(url: str, *args: Any, **kwargs: Any) -> Any:
        read.append(url)
        return real(url, *args, **kwargs)

    monkeypatch.setattr(tq, "url_literals", counting)
    url = PLACES["a path segment"](PASSKEY)
    listed = [_torrent(f"T{i}", tracker=url, magnet_uri=_magnet(url, url)) for i in range(5)]
    await _torrents(listed)
    assert read == [url]


# A passkey, in the encodings the owner pinned, across the cut.
FILLER = " "
SWEPT = ("Pk7vQ2xLm9TzB4nR", "k3Zq9Wm2", "pk\u00e9Zq9Wm2xLt4Bn7R")


def _declared_of(listed: list[dict[str, Any]]) -> Declared:
    declared = qb._declared(listed, tq.MAX_DECLARED)
    assert declared is not None
    return declared


def _declared_for(passkey: str, *, magnet: bool) -> Declared:
    # In a path, as UTF-8 and as Latin-1 percent-encoded, as a tracker writes it.
    urls = [
        f"https://tracker.example.org/{quote(passkey)}/announce",
        f"https://tracker.example.org/{quote(passkey, encoding='latin-1')}/announce",
    ]
    if magnet:
        return _declared_of([_torrent("x", magnet_uri=_magnet(*urls))])
    return _declared_of([_torrent("x", tracker=url) for url in urls])


def _across_the_cut(form: str) -> Iterator[str]:
    for start in range(CUT - len(form) - 1, CUT + 2):
        yield FILLER * start + form + FILLER * 30


def _left(fenced: str | None) -> str:
    shown = unfenced(fenced).removesuffix(TRUNCATION_MARKER)
    for marker in MARKERS:
        shown = shown.replace(marker, "")
    return shown.replace(FILLER, "")


@pytest.mark.parametrize("magnet", [False, True])
@pytest.mark.parametrize("passkey", SWEPT)
def test_no_encoding_of_a_passkey_leaves_a_fragment_across_the_cut(
    passkey: str, magnet: bool
) -> None:
    declared = _declared_for(passkey, magnet=magnet)
    assert any(lit.value == passkey for lit in declared.literals)
    for field in ("torrent.name", "torrent.category"):
        for form in encoded(passkey):
            for written in _across_the_cut(form):
                shown = text(qb.KIND, field, written, declared=declared)
                assert _left(shown) == "", (field, form, written.index(form[0]))


# --- bar 3: the declared values do not depend on the order of the answer ------------------------


def _mixed() -> list[dict[str, Any]]:
    return [
        _torrent("A", tracker=PLACES["a path segment"]("Aa1Bb2Cc3Dd4Ee5Ff")),
        _torrent(
            "B",
            magnet_uri=_magnet(*(PLACES[p](f"Qq{i}Ww2Ee3Rr4Tt5Y") for i, p in enumerate(PLACES))),
        ),
        _torrent("C", tracker="https://u:s3cret!@t.example.org/announce?token=tok-123456"),
        _torrent("D", magnet_uri=_magnet("https://t.example.org/Zz9Xx8Cc7Vv6Bb5N/announce")),
    ]


def test_the_declared_order_does_not_depend_on_the_answer_s_order() -> None:
    listed = _mixed()
    expected = _declared_of(listed)
    assert len(expected.literals) > 10
    for ordered in (
        listed[::-1],
        listed[1:] + listed[:1],
        [listed[2], listed[0], *listed[:0], listed[3], listed[1]],
    ):
        assert _declared_of(ordered).literals == expected.literals
    flipped = [
        {**t, "magnet_uri": _magnet(*reversed(_trackers_of(t)))}
        if t["magnet_uri"] != _torrent("")["magnet_uri"]
        else t
        for t in listed
    ]
    assert _declared_of(flipped).literals == expected.literals
    assert list(expected.literals) == sorted(
        expected.literals, key=lambda lit: (lit.value, lit.category)
    )


def _trackers_of(torrent: dict[str, Any]) -> list[str]:
    return [u for u in qb._tracker_urls({"magnet_uri": torrent["magnet_uri"]}, Budget(10**12))]


async def test_the_output_does_not_depend_on_the_answer_s_order() -> None:
    names = ["Aa1Bb2Cc3Dd4Ee5Ff", "Qq0Ww2Ee3Rr4Tt5Y", "s3cret!", "tok-123456", "Zz9Xx8Cc7Vv6Bb5N"]
    listed = [*_mixed(), _torrent(f"x {' '.join(names)} y", category="-".join(names))]
    forward = await _torrents(listed)
    backward = await _torrents(listed[::-1])
    last = {t.name: t for t in forward.items}[
        f"{_N}x [REDACTED] [REDACTED] [REDACTED] [REDACTED] [REDACTED] y<</>>"
    ]
    # One of the names holds a "-", so each "-" of the output may be that one: the redactor's
    # one run is the part of it that the masker is not sure of, and all of it is hidden.
    assert last.category == f"{_C}[REDACTED]<</>>"
    assert sorted(forward.items, key=lambda t: t.name or "") == sorted(
        backward.items, key=lambda t: t.name or ""
    )


# --- Uptime Kuma, on the same reader, has no passkey rule ---------------------------------------


def test_the_reader_declares_a_passkey_only_where_asked() -> None:
    url = PLACES["a path segment"](PASSKEY)
    assert list(url_literals(url)) == []
    assert {lit.value for lit in url_literals(url, passkeys=True)} == {PASSKEY}


async def test_uptime_kuma_does_not_mask_a_passkey_shaped_path_segment() -> None:
    url = PLACES["a path segment"](PASSKEY)
    body = (
        "# TYPE monitor_status gauge\n"
        f'monitor_status{{monitor_id="1",monitor_name="Tracker {PASSKEY}",monitor_type="http",'
        f'monitor_url="{url}",monitor_hostname="null",monitor_port="null"}} 1\n'
    ).encode()
    output, _ = await call(KUMA, "kuma_status", {"/metrics": body})
    assert isinstance(output, Monitors)
    assert output.monitors[0].name == f"<<untrusted:kuma.monitor.name>>Tracker {PASSKEY}<</>>"

"""A tool's answer builds no more maskers for a long page than for a short one, and builds none on
the event loop's thread for a long one (#519).

A masker holds the searches for a call's declared values and its held ones, and building one takes
milliseconds when the held set is large. A tool that built one for each entry (a host a link names,
a network, a line) took seconds for a page of hundreds, and every other tool waited behind it. The
test counts the maskers built, which does not depend on the machine, for a short page and a long
one of the same tool.

Each case is a tool of a kind that reads text from an app, with the app's own fake. A kind not in
the table is not tested here: add it when it gets a fake that can give a page of any length.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

import pytest
from kind_harness import call

from mcparr.kinds.nzbget import NZBGET
from mcparr.kinds.nzbget import PATH as NZBGET_PATH
from mcparr.kinds.qbittorrent import QBITTORRENT
from mcparr.kinds.radarr import RADARR
from mcparr.kinds.sabnzbd import SABNZBD
from mcparr.kinds.sonarr import SONARR
from mcparr.safety import masker
from mcparr.safety.redact import HeldSecrets, holding

pytestmark = pytest.mark.anyio

SHORT, LONG = 20, 200
# A masker for the page's values and one for the held ones; never one for each entry.
SLACK = 3
LINK = "https://tracker.example.net/api?t=get&id=4471&apikey=k3y9aBcD1234"


def _sab_history(n: int) -> tuple[Any, str, dict[str, Any], dict[str, Any]]:
    from sabnzbd_fixtures import FakeSab, failed

    fake = FakeSab(history=[failed(i) for i in range(1, n + 1)])
    return SABNZBD, "sabnzbd_history", {"/api": fake}, {"limit": n}


def _sab_queue(n: int) -> tuple[Any, str, dict[str, Any], dict[str, Any]]:
    from sabnzbd_fixtures import FakeSab, slot

    fake = FakeSab(queue=[slot(i, filename=f"Show.S01E{i:03d} {LINK}") for i in range(1, n + 1)])
    return SABNZBD, "sabnzbd_queue", {"/api": fake}, {"limit": n}


def _qbittorrent(n: int) -> tuple[Any, str, dict[str, Any], dict[str, Any]]:
    rows = [
        {
            "name": f"Show.S01E{i:03d}.1080p",
            "hash": f"{i:040x}",
            "category": "tv",
            "state": "stalledUP",
            "progress": 1,
            "ratio": 1.5,
            "size": 1000,
            "added_on": 1765000000,
            "tracker": f"https://tracker{i}.example.org/announce",
        }
        for i in range(1, n + 1)
    ]
    answers = {"/api/v2/torrents/info": rows, "/api/v2/torrents/count": str(n).encode()}
    return QBITTORRENT, "qbittorrent_torrents", answers, {"limit": n}


def _arr(kind: Any, tool: str, path: str, row: Callable[[int], dict[str, Any]]) -> Any:
    def build(n: int) -> tuple[Any, str, dict[str, Any], dict[str, Any]]:
        rows = [row(i) for i in range(1, n + 1)]
        page = {"page": 1, "pageSize": 500, "totalRecords": n, "records": rows}
        return kind, tool, {path: page}, {"limit": n}

    return build


def _sonarr_row(i: int) -> dict[str, Any]:
    return {
        "title": f"Show.S01E{i:03d}.1080p",
        "seriesId": 7,
        "episodeId": i,
        "series": {"title": "Example Show", "id": 7},
        "episode": {"seasonNumber": 1, "episodeNumber": i, "title": "Ep", "id": i},
        "downloadId": f"{i:040X}",
        "status": "downloading",
        "errorMessage": f"Download failed: {LINK}",
    }


def _radarr_row(i: int) -> dict[str, Any]:
    return {
        "title": f"Movie.{i}.2024.1080p",
        "movieId": i,
        "downloadId": f"{i:040X}",
        "movie": {"title": f"Movie {i}"},
        "errorMessage": f"Download failed: {LINK}",
    }


def _nzbget_queue(n: int) -> tuple[Any, str, dict[str, Any], dict[str, Any]]:
    from test_kind_nzbget import RESULTS, group, server

    rows = [group(i, f"Show.S01E{i:03d}", "QUEUED") for i in range(1, n + 1)]
    return (
        NZBGET,
        "nzbget_queue",
        {NZBGET_PATH: server({**RESULTS, "listgroups": rows})},
        {"limit": n},
    )


CASES: dict[str, Callable[[int], tuple[Any, str, dict[str, Any], dict[str, Any]]]] = {
    "sabnzbd_history": _sab_history,
    "sabnzbd_queue": _sab_queue,
    "qbittorrent_torrents": _qbittorrent,
    "sonarr_queue": _arr(SONARR, "sonarr_queue", "/api/v3/queue", _sonarr_row),
    "radarr_queue": _arr(RADARR, "radarr_queue", "/api/v3/queue", _radarr_row),
    "nzbget_queue": _nzbget_queue,
}


# As many values as a stack with many instances holds: a masker's cost grows with them. One set,
# as the server holds one for all its calls: its masker is built on the first call that reads text.
HELD = HeldSecrets([f"held-credential-{i:04d}-aZ9" for i in range(150)])


async def _built(case: str, n: int, spy: list[tuple[str, bool]]) -> tuple[int, int]:
    """How many maskers a call of the tool builds for ``n`` entries, and how many of them on the
    thread that runs the event loop."""
    kind, tool, answers, arguments = CASES[case](n)
    spy.clear()
    with holding(HELD):
        await call(kind, tool, answers, arguments, credentials=_credentials(kind))
    on_loop = sum(1 for _, in_loop in spy if in_loop)
    return len(spy), on_loop


def _credentials(kind: Any) -> dict[str, str] | None:
    from test_kind_nzbget import CREDENTIALS

    return CREDENTIALS if kind is NZBGET else None


@pytest.fixture
def spy(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, bool]]:
    built: list[tuple[str, bool]] = []
    real = masker.Masker.__init__
    loop_thread = threading.current_thread()

    def counting(self: masker.Masker, *args: Any, **kwargs: Any) -> None:
        built.append(("masker", threading.current_thread() is loop_thread))
        real(self, *args, **kwargs)

    monkeypatch.setattr(masker.Masker, "__init__", counting)
    return built


@pytest.mark.parametrize("case", sorted(set(CASES) - {"autobrr_irc"}))
async def test_the_maskers_built_do_not_grow_with_the_entries_of_a_page(
    case: str, spy: list[tuple[str, bool]]
) -> None:
    await _built(case, SHORT, spy)  # warm: what is built once for the process
    short, _ = await _built(case, SHORT, spy)
    long, _ = await _built(case, LONG, spy)
    assert long <= short + SLACK, f"{case}: {short} maskers for {SHORT} entries, {long} for {LONG}"


@pytest.mark.parametrize("case", sorted(CASES))
async def test_no_masker_is_built_on_the_event_loop_for_a_long_page(
    case: str, spy: list[tuple[str, bool]]
) -> None:
    await _built(case, LONG, spy)
    _, on_loop = await _built(case, LONG, spy)
    assert on_loop == 0, f"{case}: {on_loop} maskers built on the event loop's thread"


def _autobrr(n: int) -> tuple[Any, str, dict[str, Any], dict[str, Any]]:
    from mcparr.kinds.autobrr import AUTOBRR

    networks = [
        {
            "id": i,
            "name": f"Net{i}",
            "server": f"irc{i}.example.net",
            "nick": f"bob{i}",
            "enabled": True,
            "connection_errors": [f"dial tcp irc{i}.example.net:6697: connect refused as bob{i}"],
            "channels": [],
        }
        for i in range(1, n + 1)
    ]
    return AUTOBRR, "autobrr_irc", {"/api/irc": networks}, {"limit": n}


CASES["autobrr_irc"] = _autobrr
# Each network has values of its own, found in its own errors only, so a masker is built for each:
# one for each network, and not one more for each of its errors. What each costs is small, since
# the searches for the held values are built once for the held set.


async def test_autobrr_builds_one_masker_for_each_network_and_none_on_the_event_loop(
    spy: list[tuple[str, bool]],
) -> None:
    await _built("autobrr_irc", SHORT, spy)
    built, on_loop = await _built("autobrr_irc", LONG, spy)
    assert built <= LONG + SLACK
    assert on_loop == 0


def test_two_maskers_of_one_held_set_share_its_searches_and_find_each_others_values() -> None:
    held = HeldSecrets(["held-credential-0001-aZ9", "bob"])
    first = masker.Declared((masker.Literal("alpha-value-1", masker.Category.ADDRESS),)).masker(
        frozenset(), held
    )
    second = masker.Declared((masker.Literal("beta-value-22", masker.Category.ADDRESS),)).masker(
        frozenset(), held
    )
    shared = [g for g in first._groups if g in second._groups]
    assert shared, "the searches for the held values are built once for the held set"
    text = "alpha-value-1 beta-value-22 held-credential-0001-aZ9 and bob"
    assert [(s.start, s.end) for s in first.spans(text)] == [(0, 13), (28, 52), (57, 60)]
    assert [(s.start, s.end) for s in second.spans(text)] == [(14, 27), (28, 52), (57, 60)]


@pytest.mark.parametrize("hidden_first", [True, False])
def test_the_searches_kept_for_a_held_set_follow_the_setting_that_shows_a_category(
    hidden_first: bool,
) -> None:
    held = HeldSecrets(["bobuser", "held-credential-0001-aZ9"], user_names=["bobuser"])
    text = "bobuser and held-credential-0001-aZ9"
    nothing = masker.Declared()
    order = [frozenset(), frozenset({masker.Category.USER_NAME})]
    results = {}
    for shown in order if hidden_first else reversed(order):
        results[shown] = [(s.start, s.end) for s in nothing.masker(shown, held).spans(text)]
        # asked again, another Declared: the kept searches answer by what is shown
        results[shown] = [
            (s.start, s.end) for s in masker.Declared().masker(shown, held).spans(text)
        ]
    assert results[frozenset()] == [(0, 7), (12, 36)]
    assert results[frozenset({masker.Category.USER_NAME})] == [(12, 36)]


# A kind with no case above is named here, with why. A new kind is in neither, and the test below
# fails until it is added to one: give it a case, or say why it has none.
NOT_COVERED: dict[str, str] = {
    **{
        name: "its fake in the tests gives no page of any length yet: add a case"
        for name in (
            "deluge",
            "docker",
            "kuma",
            "npm",
            "openaudible",
            "tdarr",
            "tracearr",
            "transmission",
        )
    },
    **{
        name: "reads text from the app only through the call's held-values masker, with no value "
        "declared for each entry (not read in this test: add a case if that changes)"
        for name in (
            "bazarr",
            "calibreweb",
            "emby",
            "flaresolverr",
            "jellyfin",
            "kometa",
            "lidarr",
            "maintainerr",
            "mousehole",
            "plex",
            "prowlarr",
            "qbitmanage",
            "readmeabook",
            "recyclarr",
            "seerr",
            "shelfmark",
            "tautulli",
            "threadfin",
        )
    },
}


def test_every_kind_has_a_case_or_a_reason_for_none() -> None:
    from mcparr.kinds import KINDS

    covered = {case.split("_", 1)[0] for case in CASES}
    assert covered.isdisjoint(NOT_COVERED), "a kind with a case is not also left out"
    assert set(KINDS) == covered | set(NOT_COVERED), (
        f"add a case or a reason in test_masker_growth.py for: "
        f"{sorted(set(KINDS) - covered - set(NOT_COVERED))}; "
        f"and drop: {sorted((covered | set(NOT_COVERED)) - set(KINDS))}"
    )

"""A ``download`` lookup and the category lists of qBittorrent and Transmission hide what the
client's plain torrent list hides: the values of the tracker addresses of the torrents they read,
also of torrents they do not show (#661)."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable
from typing import Any

import pytest
from deluge_server import Deluge
from deluge_server import torrent as deluge_torrent
from fake_transmission import FakeTransmission
from fake_transmission import torrent as transmission_torrent
from kind_harness import TEST_SECRET, call

from mcparr import download_code
from mcparr.kinds import deluge
from mcparr.kinds import qbittorrent as qb
from mcparr.kinds import torrents as tq
from mcparr.kinds import transmission as tr
from mcparr.kinds.deluge import DELUGE
from mcparr.kinds.qbittorrent import QBITTORRENT
from mcparr.kinds.transmission import TRANSMISSION
from mcparr.outbound import client as outbound
from mcparr.safety.redact import REDACTED
from mcparr.tools.registry import ToolError

pytestmark = pytest.mark.anyio

INFO = "/api/v2/torrents/info"
CATEGORIES = "/api/v2/torrents/categories"
COUNT = "/api/v2/torrents/count"
RPC = "/transmission/rpc"
WANTED = "1" * 40
OTHER = "2" * 40

# Made-up values of the other torrent's address: a passkey, one of its magnet link, a user name.
SECRETS = {"tracker": "0therK3yq8v2n5", "magnet": "m4gnetK3yw7x1c", "user": "madeupuser77"}
ENCODINGS: dict[str, Callable[[str], str]] = {
    "written": lambda s: s,
    "upper": str.upper,
    "percent": lambda s: "".join(f"%{ord(c):02X}" for c in s),
    "json": lambda s: "".join(f"\\u{ord(c):04x}" for c in s),
    "decimal": lambda s: "".join(f"&#{ord(c)};" for c in s),
    "hex": lambda s: "".join(f"&#x{ord(c):04x};" for c in s),
    "split": lambda s: s[:5] + "\u200b" + s[5:],
}


def address(secret: str) -> dict[str, str]:
    """The fields of a qBittorrent torrent whose address holds ``secret``."""
    value = SECRETS[secret]
    if secret == "tracker":
        return {"tracker": f"https://tracker.example.org/announce?passkey={value}"}
    if secret == "magnet":
        link = f"https%3A%2F%2Ftracker.example.org%2F{value}%2Fannounce"
        return {"magnet_uri": f"magnet:?xt=urn:btih:{OTHER}&tr={link}"}
    return {"tracker": f"udp://{value}@tracker.example.org:6969/announce"}


def row(hash_: str, name: str = "Made.Up.Show", **more: Any) -> dict[str, Any]:
    return {
        "hash": hash_,
        "name": name,
        "category": "tv",
        "state": "stalledUP",
        "progress": 1,
        "ratio": 2.0,
        "max_ratio": 1.0,
        "max_seeding_time": -1,
        "max_inactive_seeding_time": -1,
        "size": 1000,
        "completed": 1000,
        "tracker": "https://tracker.example.org/announce",
        **more,
    }


def code(hash_: str = WANTED) -> str:
    with download_code.deriving(TEST_SECRET):
        found = download_code.code(hash_)
    assert found is not None
    return found


def library(secret: str, name: str = "Made.Up.Show", category: str = "tv") -> list[dict[str, Any]]:
    return [
        row(WANTED, name, category=category),
        row(OTHER, "Other", **address(secret)),
    ]


async def torrents(rows: list[dict[str, Any]], **arguments: Any) -> tuple[Any, str]:
    answers = {INFO: rows, COUNT: str(len(rows)).encode()}
    output, _ = await call(QBITTORRENT, "qbittorrent_torrents", answers, arguments)
    return output, output.text() + json.dumps(output.model_dump(), ensure_ascii=False)


async def categories(rows: list[dict[str, Any]], names: list[str]) -> tuple[Any, str]:
    answers = {INFO: rows, CATEGORIES: {name: {"name": name} for name in names}}
    output, _ = await call(QBITTORRENT, "qbittorrent_categories", answers)
    return output, output.text() + json.dumps(output.model_dump(), ensure_ascii=False)


def holds(said: str, written: str) -> bool:
    return any(one in said for one in (written, json.dumps(written)[1:-1]))


@pytest.mark.parametrize("secret", SECRETS)
@pytest.mark.parametrize("encoding", ENCODINGS)
@pytest.mark.parametrize("more", [{}, {"past_goal": True}, {"filter": "completed"}, {"offset": 0}])
async def test_one_download_is_shown_as_the_list_shows_it(
    secret: str, encoding: str, more: dict[str, Any]
) -> None:
    written = ENCODINGS[encoding](SECRETS[secret])
    rows = library(secret, f"x {written}", f"y {written}")
    listed, said = await torrents(rows)
    assert not holds(said, written)
    (in_list,) = [t for t in listed.items if t.download == code()]
    one, said = await torrents(rows, download=code(), **more)
    assert not holds(said, written)
    assert one.items == [in_list]


@pytest.mark.parametrize("secret", SECRETS)
@pytest.mark.parametrize("encoding", ENCODINGS)
@pytest.mark.parametrize("held", ["listed", "by_category"])
async def test_the_categories_are_masked_as_the_list_masks_them(
    secret: str, encoding: str, held: str
) -> None:
    written = ENCODINGS[encoding](SECRETS[secret])
    name = f"y {written}"
    rows = library(secret, category=name)
    listed, said = await torrents(rows)
    assert not holds(said, written)
    category = next(t.category for t in listed.items if t.download == code())
    # The same text, under the fence of the category list.
    shown = category.replace("qbittorrent.torrent.category", "qbittorrent.category.name")
    # A category qBittorrent lists, or one that only a torrent holds.
    output, said = await categories(rows, ["tv", name] if held == "listed" else ["tv"])
    assert not holds(said, written)
    assert shown in [usage.name for usage in output.by_category]
    assert (shown in output.categories) is (held == "listed")
    assert output.note is None


async def test_a_download_past_its_goal_is_the_only_one_counted() -> None:
    rows = [row(WANTED, max_ratio=5.0), row(OTHER, "Other")]
    none, _ = await torrents(rows, download=code(), past_goal=True)
    assert (none.items, none.truncated) == ([], False)
    one, _ = await torrents(rows, download=code(OTHER), past_goal=True)
    assert [t.download for t in one.items] == [code(OTHER)]
    one, _ = await torrents(rows, download=code())
    assert (len(one.items), one.total, one.truncated) == (1, 1, False)


def all_hidden(output: Any) -> bool:
    names = [*output.categories, *(u.name for u in output.by_category if u.name)]
    return all(REDACTED in name and "tv" not in name for name in names)


@pytest.mark.parametrize("over", ["values", "name", "time"])
async def test_no_name_where_the_list_hides_every_name(
    monkeypatch: pytest.MonkeyPatch, over: str
) -> None:
    name = "tv"
    if over == "values":
        monkeypatch.setattr(tq, "MAX_DECLARED", 0)
    elif over == "time":
        monkeypatch.setattr(tq, "DEADLINE", -1.0)
    rows = library("tracker")
    names = ["tv", "movies"]
    if over == "name":
        name = "z" * (tq.MAX_NAME + 1)
        rows[0]["name"] = name
        names = ["tv", name]
    one, _ = await torrents(rows, download=code())
    assert one.note is not None
    assert REDACTED in one.items[0].name
    output, _ = await categories(rows, names)
    why = tq.NAME_TOO_LONG.format(chars="1,000") if over == "name" else tq.NAMES_HIDDEN
    assert output.note == why
    assert why in output.text()
    assert len(output.categories) == 2
    assert all_hidden(output)


async def test_no_name_where_the_time_is_up_between_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    masked: list[str] = []
    real = tq.field

    def field(kind: str, name: str, value: object, declared: Any) -> str | None:
        if declared is not None:
            masked.append(str(value))
        return real(kind, name, value, declared)

    monkeypatch.setattr(tq, "field", field)
    monkeypatch.setattr(tq, "_now", lambda: 1e12 if masked else 0.0)
    output, _ = await categories(library("tracker"), ["tv", "movies"])
    assert len(masked) == 1
    assert output.note == tq.NAMES_HIDDEN
    assert all_hidden(output)


async def test_no_name_where_the_list_is_more_than_is_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(outbound, "MAX_STREAMED_BYTES", 100)
    output, _ = await categories(library("tracker"), ["tv", "movies"])
    assert isinstance(output, qb.Categories)
    assert (output.sizes_note, output.note) == (tq.SIZES_NOT_READ, tq.NAMES_HIDDEN)
    # The whole answer: nothing in it says that names are given while another says they are hidden.
    assert output.text().splitlines() == [
        "qbittorrent main: 2 categories",
        tq.CAUTION,
        "The sizes were not read: the list of torrents is larger than MCParr reads.",
        tq.NAMES_HIDDEN,
    ]
    assert len(output.categories) == 2
    assert all_hidden(output)


async def test_no_note_about_names_where_there_is_no_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tq, "MAX_DECLARED", 0)
    uncategorized = [row(OTHER, "Other", category="", **address("tracker"))]
    within, _ = await categories(uncategorized, [])
    monkeypatch.setattr(outbound, "MAX_STREAMED_BYTES", 100)
    larger, _ = await categories(uncategorized, [])
    assert (within.categories, within.note) == ([], None)
    assert (larger.categories, larger.note) == ([], None)
    assert larger.sizes_note == tq.SIZES_NOT_READ
    unlabeled = [transmission_torrent(1, labels=[])]
    output, _ = await transmission("transmission_categories", unlabeled)
    assert (output.categories, output.note) == ([], None)


async def test_a_cancelled_call_stops_between_the_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Cancelled(BaseException):
        pass

    masked: list[str] = []
    real = tq.field

    def field(kind: str, name: str, value: object, declared: Any) -> str | None:
        masked.append(str(value))
        return real(kind, name, value, declared)

    def cancelled() -> None:
        if masked:
            raise Cancelled

    monkeypatch.setattr(tq, "field", field)
    monkeypatch.setattr(tq, "check_cancelled", cancelled)
    with pytest.raises(Cancelled):
        tq.mask_categories("qbittorrent", ["tv", "movies"], [], lambda item, budget: iter(()))
    assert masked == ["tv"]


async def test_a_lookups_note_gives_no_advice_to_ask_for_less(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tq, "MAX_DECLARED", 0)
    listed, _ = await torrents(library("tracker"))
    one, _ = await torrents(library("tracker"), download=code())
    assert listed.note is not None
    assert one.note is not None
    assert "smaller limit" in listed.note
    assert "smaller limit" not in one.note
    # qBittorrent reads only a category's torrents where one is given.
    assert one.note.endswith(" A category may avoid this.")
    within, _ = await torrents(library("tracker"), download=code(), category="tv")
    assert within.note is not None
    assert "may avoid" not in within.note
    assert one.note.startswith(within.note)
    # Transmission and Deluge read every torrent whatever they are asked, so where the list holds
    # too many tracker values nothing they could be asked for helps.
    rows = labeled("tracker", "movies")
    with download_code.deriving(TEST_SECRET):
        wanted = download_code.code(rows[0]["hashString"])
    assert wanted is not None
    for arguments in ({}, {"limit": 1}, {"category": "movies"}, {"download": wanted}):
        output, _ = await call(
            TRANSMISSION, "transmission_torrents", {RPC: FakeTransmission(rows)}, arguments
        )
        assert isinstance(output, tr.Torrents)
        assert output.note is not None
        assert "may avoid" not in output.note
    for arguments in ({}, {"limit": 1}, {"download": "dl-" + "a" * 9}):
        url = f"udp://{SECRETS['user']}@tracker.example.org:6969/announce"
        server = Deluge({WANTED: deluge_torrent("A", trackers=[{"url": url}])})
        output, _ = await call(DELUGE, "deluge_torrents", {"/json": server}, arguments)
        assert isinstance(output, deluge.Torrents)
        assert output.note is not None
        assert "may avoid" not in output.note


async def test_a_name_too_long_on_the_page_is_advised_a_smaller_limit_alone() -> None:
    """There a smaller page can leave the name out, whatever the client reads."""
    long = "n" * (tq.MAX_NAME + 1)
    output, _ = await call(
        TRANSMISSION,
        "transmission_torrents",
        {RPC: FakeTransmission([transmission_torrent(1, name=long)])},
    )
    assert isinstance(output, tr.Torrents)
    assert output.note is not None
    assert output.note.endswith(
        " reaches sooner), and a name masked with only some of them "
        "could show the rest. A smaller limit may avoid this."
    )
    server = Deluge({WANTED: deluge_torrent(long)})
    output, _ = await call(DELUGE, "deluge_torrents", {"/json": server})
    assert isinstance(output, deluge.Torrents)
    assert output.note is not None
    assert output.note.startswith("Every torrent name")
    assert output.note.endswith(" A smaller limit may avoid this.")


@pytest.mark.parametrize(
    ("arguments", "advice"),
    [
        ({}, " A smaller limit or a category may avoid this."),
        ({"category": "tv"}, " A smaller limit may avoid this."),
        # Past the first page every torrent is read, so a smaller limit reads no fewer.
        ({"offset": 1}, " A category may avoid this."),
        ({"past_goal": True}, " A category may avoid this."),
        ({"offset": 1, "category": "tv"}, ""),
    ],
)
async def test_qbittorrent_advises_what_would_make_its_answer_smaller(
    monkeypatch: pytest.MonkeyPatch, arguments: dict[str, Any], advice: str
) -> None:
    monkeypatch.setattr(tq, "MAX_DECLARED", 0)
    listed, _ = await torrents(library("tracker"), **arguments)
    assert listed.note is not None
    assert listed.note.endswith("could show the rest." + advice)


# --- Transmission ---------------------------------------------------------------------------------


def labeled(secret: str, label: str) -> list[dict[str, Any]]:
    value = SECRETS[secret]
    url = (
        f"udp://{value}@tracker.example.org:6969/announce"
        if secret == "user"
        else f"https://tracker.example.org/announce?passkey={value}"
    )
    return [
        transmission_torrent(1, labels=[label, "tv"], trackers=[]),
        transmission_torrent(
            2, labels=[], trackers=[{"announce": url, "scrape": ""}], hashString=OTHER
        ),
    ]


async def transmission(tool: str, rows: list[dict[str, Any]]) -> tuple[Any, str]:
    output, _ = await call(TRANSMISSION, tool, {RPC: FakeTransmission(rows)})
    return output, output.text() + json.dumps(output.model_dump(), ensure_ascii=False)


@pytest.mark.parametrize("secret", ["tracker", "user"])
@pytest.mark.parametrize("encoding", ENCODINGS)
async def test_transmissions_labels_are_masked_as_its_list_masks_them(
    secret: str, encoding: str
) -> None:
    written = ENCODINGS[encoding](SECRETS[secret])
    rows = labeled(secret, f"y {written}")
    _, said = await transmission("transmission_torrents", rows)
    assert not holds(said, written)
    output, said = await transmission("transmission_categories", rows)
    assert not holds(said, written)
    assert len(output.categories) == 2
    assert output.note is None


async def test_transmissions_labels_are_hidden_where_its_list_hides_every_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tq, "MAX_DECLARED", 0)
    output, _ = await transmission("transmission_categories", labeled("tracker", "movies"))
    assert output.note == tq.NAMES_HIDDEN
    # Before the list, so that a text that is cut keeps it.
    assert output.text().splitlines()[1] == tq.NAMES_HIDDEN
    assert len(output.text().splitlines()) == 2 + len(output.categories)
    assert all(REDACTED in name for name in output.categories)


async def test_labels_too_large_to_read_say_why_and_what_still_works() -> None:
    small = dataclasses.replace(TRANSMISSION, max_response_bytes=100)
    answers = {RPC: FakeTransmission(labeled("tracker", "movies"))}
    with pytest.raises(ToolError, match=r"labels and trackers.*transmission_transfer still works"):
        await call(small, "transmission_categories", answers)


async def test_a_name_as_long_as_may_be_masked_is_not_why_every_name_is_hidden(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tq, "MAX_DECLARED", 0)
    rows = labeled("tracker", "movies")
    rows[0]["name"] = "n" * tq.MAX_NAME
    output, _ = await call(TRANSMISSION, "transmission_torrents", {RPC: FakeTransmission(rows)})
    assert isinstance(output, tr.Torrents)
    assert output.note is not None
    assert "may avoid" not in output.note


async def test_a_time_that_runs_out_while_the_page_is_masked_is_advised_a_smaller_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    late = [False]
    real = tq.field

    def field(kind: str, name: str, value: object, declared: Any) -> str | None:
        late[0] = True
        return real(kind, name, value, declared)

    now = tq._now
    monkeypatch.setattr(tq, "field", field)
    monkeypatch.setattr(tq, "_now", lambda: now() + (tq.DEADLINE + 1 if late[0] else 0))
    rows = [transmission_torrent(1), transmission_torrent(2, hashString=OTHER)]
    output, _ = await call(TRANSMISSION, "transmission_torrents", {RPC: FakeTransmission(rows)})
    assert isinstance(output, tr.Torrents)
    assert output.note is not None
    assert output.note.endswith(" A smaller limit may avoid this.")

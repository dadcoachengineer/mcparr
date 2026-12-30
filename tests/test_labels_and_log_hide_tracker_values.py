"""Deluge's label list and qBittorrent's log hide what the client's plain torrent list hides: the
values of the tracker addresses of the torrents, also where another torrent's name or label, or a
log message, quotes them (#661)."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from deluge_server import Deluge
from deluge_server import torrent as deluge_torrent
from kind_harness import call
from test_reads_hide_tracker_values import (
    ENCODINGS,
    INFO,
    OTHER,
    SECRETS,
    WANTED,
    address,
    holds,
    row,
    torrents,
)

from mcparr import left_out
from mcparr.kinds import deluge
from mcparr.kinds import qbittorrent as qb
from mcparr.kinds import torrents as tq
from mcparr.kinds.common import unfenced
from mcparr.kinds.deluge import DELUGE
from mcparr.kinds.qbittorrent import QBITTORRENT
from mcparr.outbound import client as outbound
from mcparr.safety.redact import REDACTED

pytestmark = pytest.mark.anyio

LOG = "/api/v2/log/main"
WARNING = 4


def said_by(output: Any) -> str:
    return str(output.text()) + json.dumps(output.model_dump(), ensure_ascii=False)


# --- deluge_categories ----------------------------------------------------------------------------


def deluge_library(secret: str, label: str, name: str = "A") -> Deluge:
    """Two torrents: one with ``label``, and another whose tracker address holds ``secret``."""
    value = SECRETS[secret]
    url = (
        f"udp://{value}@tracker.example.org:6969/announce"
        if secret == "user"
        else f"https://tracker.example.org/announce?passkey={value}"
    )
    plain = [{"url": "https://tracker.example.org/announce"}]
    server = Deluge(
        {
            WANTED: deluge_torrent(name, label=label, trackers=plain),
            OTHER: deluge_torrent("Other", trackers=[{"url": url}], time_added=1),
        }
    )
    server.labels = ["tv", label]
    return server


async def deluge_tool(tool: str, server: Deluge) -> tuple[Any, str, list[str]]:
    output, context = await call(DELUGE, tool, {"/json": server})
    methods = [json.loads(r.content)["method"] for r in context.sent]
    return output, said_by(output), methods


async def labels(server: Deluge) -> tuple[deluge.Categories, str]:
    output, said, _ = await deluge_tool("deluge_categories", server)
    assert isinstance(output, deluge.Categories)
    return output, said


@pytest.mark.parametrize("secret", ["tracker", "user"])
@pytest.mark.parametrize("encoding", ENCODINGS)
async def test_the_labels_are_masked_as_the_torrent_list_masks_them(
    secret: str, encoding: str
) -> None:
    written = ENCODINGS[encoding](SECRETS[secret])
    label = f"y {written}"
    listed, said, _ = await deluge_tool("deluge_torrents", deluge_library(secret, label))
    assert not holds(said, written)
    (category,) = [t.category for t in listed.items if t.name and "A" in unfenced(t.name)]
    output, said = await labels(deluge_library(secret, label))
    assert not holds(said, written)
    assert category.replace("deluge.torrent.category", "deluge.category.name") in output.categories
    assert len(output.categories) == 2
    assert output.note is None


async def test_the_labels_read_the_torrents_with_the_lists_own_request() -> None:
    server = deluge_library("tracker", "tv2")
    _, _, methods = await deluge_tool("deluge_categories", server)
    assert methods == [
        "auth.login",
        "web.connected",
        "core.get_enabled_plugins",
        "label.get_labels",
        "core.get_torrents_status",
    ]
    listed = deluge_library("tracker", "tv2")
    await deluge_tool("deluge_torrents", listed)

    def asked(server: Deluge) -> list[Any]:
        return [r for r in server.requests if r["method"] == "core.get_torrents_status"]

    assert asked(server) == asked(listed)


async def test_no_torrent_is_read_where_there_is_no_label() -> None:
    server = deluge_library("tracker", "tv2")
    server.labels = []
    output, _, methods = await deluge_tool("deluge_categories", server)
    assert (output.categories, output.note) == ([], None)
    assert "core.get_torrents_status" not in methods


@pytest.mark.parametrize(
    "why", ["values", "label", "time", "too_large", "status", "error", "shape"]
)
async def test_no_label_where_the_torrents_values_cannot_be_used(
    monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    label = "y " + SECRETS["tracker"]
    server = deluge_library("tracker", label)
    expected = tq.NAMES_HIDDEN
    if why == "values":
        monkeypatch.setattr(tq, "MAX_DECLARED", 0)
    elif why == "label":
        server.labels = ["tv", "z" * (tq.MAX_NAME + 1)]
        expected = tq.NAME_TOO_LONG.format(chars="1,000")
    elif why == "time":
        monkeypatch.setattr(tq, "DEADLINE", -1.0)
    elif why == "too_large":

        async def refuse(client: Any, instance: str) -> Any:
            raise outbound.ResponseTooLarge("deluge", "main", "too large")

        monkeypatch.setattr(deluge, "_library", refuse)
    elif why == "status":
        server.status["core.get_torrents_status"] = 500
        expected = tq.NAMES_UNREAD
    elif why == "error":
        server.failing["core.get_torrents_status"] = {"code": 3, "message": "made up"}
        expected = tq.NAMES_UNREAD
    else:
        server.library = {WANTED: {"unknown": 1}}
        expected = tq.NAMES_UNREAD
    output, said = await labels(server)
    assert output.note == expected
    # Before the list, so that a text that is cut keeps it.
    assert output.text().split("\n")[1] == expected
    assert len(output.categories) == 2
    assert all(REDACTED in name and "tv" not in name for name in output.categories)
    assert SECRETS["tracker"] not in said


# --- qbittorrent_log ------------------------------------------------------------------------------


def message(text: str, n: int = 0) -> dict[str, Any]:
    return {"id": n, "timestamp": 1_765_000_000 + n, "type": WARNING, "message": text}


async def log(
    messages: list[str], rows: Any, **arguments: Any
) -> tuple[qb.Log, str, list[httpx.Request]]:
    answers = {LOG: [message(t, n) for n, t in enumerate(messages)], INFO: rows}
    output, context = await call(QBITTORRENT, "qbittorrent_log", answers, arguments)
    assert isinstance(output, qb.Log)
    return output, said_by(output), context.sent


def library(secret: str, name: str = "Made.Up.Show") -> list[dict[str, Any]]:
    return [row(WANTED, name), row(OTHER, "Other", **address(secret))]


@pytest.mark.parametrize("secret", SECRETS)
@pytest.mark.parametrize("encoding", ENCODINGS)
@pytest.mark.parametrize("more", [{}, {"contains": "torrent"}])
async def test_a_message_hides_what_the_torrent_list_hides(
    secret: str, encoding: str, more: dict[str, Any]
) -> None:
    written = ENCODINGS[encoding](SECRETS[secret])
    name = f"x {written} end"
    listed, said = await torrents(library(secret, name))
    assert not holds(said, written)
    (shown,) = [unfenced(t.name) for t in listed.items if "end" in unfenced(t.name)]
    output, said, _ = await log(
        [f'Torrent errored. Torrent: "{name}"'], library(secret, name), **more
    )
    assert not holds(said, written)
    (line,) = output.lines
    assert unfenced(line.text) == f'Torrent errored. Torrent: "{shown}"'
    assert output.note is None
    assert "note" not in output.model_dump()


@pytest.mark.parametrize("secret", SECRETS)
async def test_a_hidden_value_cannot_be_searched_for(secret: str) -> None:
    value = SECRETS[secret]
    messages = [f"Torrent errored: {value}", "Another message"]
    for searched in (value, value.upper(), value[:6]):
        output, _, _ = await log(messages, library(secret), contains=searched)
        assert (output.lines, output.searched, output.messages) == ([], 2, 2)
        assert output.next_offset is None
    output, said, _ = await log(messages, library(secret), contains=REDACTED)
    assert [m.id for m in output.lines] == [0]
    assert value not in said


async def test_the_log_reads_every_torrent_once_after_the_log() -> None:
    _, _, sent = await log(["x"], library("tracker"), contains="x", limit=1)
    assert [r.url.path for r in sent] == ["/api/v2/auth/login", LOG, INFO]
    assert dict(sent[-1].url.params) == {
        "sort": "added_on",
        "reverse": "true",
    }  # no filter or limit


@pytest.mark.parametrize(("messages", "arguments"), [([], {}), (["x"], {"offset": 1})])
async def test_no_torrent_is_read_where_there_is_no_message_to_show(
    messages: list[str], arguments: dict[str, Any]
) -> None:
    output, _, sent = await log(messages, library("tracker"), **arguments)
    assert (output.lines, output.note) == ([], None)
    assert INFO not in [r.url.path for r in sent]


@pytest.mark.parametrize("why", ["values", "time", "too_large", "status", "shape", "not_json"])
@pytest.mark.parametrize("more", [{}, {"contains": REDACTED}])
async def test_no_text_where_the_torrents_values_cannot_be_used(
    monkeypatch: pytest.MonkeyPatch, why: str, more: dict[str, Any]
) -> None:
    value = SECRETS["tracker"]
    rows: Any = library("tracker")
    expected = qb.LINES_HIDDEN
    if why == "values":
        monkeypatch.setattr(tq, "MAX_DECLARED", 0)
    elif why == "time":
        monkeypatch.setattr(tq, "DEADLINE", -1.0)
    elif why == "too_large":
        # The log itself is within the limit.
        rows = library("tracker", "n" * 2000)
        monkeypatch.setattr(outbound, "MAX_STREAMED_BYTES", 1000)
    else:
        expected = qb.LINES_UNREAD
        rows = {
            "status": lambda _: httpx.Response(500),
            "shape": [{"unknown": 1}],
            "not_json": b"<html>",
        }[why]
    texts = [f"first {value}", "second"]
    output, said, _ = await log(texts, rows, **more)
    assert output.note == expected
    assert output.model_dump()["note"] == expected
    assert expected in output.text()
    assert value not in said
    assert "second" not in said
    assert [unfenced(m.text) for m in output.lines] == [REDACTED, REDACTED]
    assert [m.id for m in output.lines] == [0, 1]
    output, _, _ = await log(texts, rows, contains="second")
    assert (output.lines, output.note) == ([], expected)


async def test_a_value_cut_in_two_by_the_logs_own_cut_is_hidden() -> None:
    passkey = "".join(f"k{n}x" for n in range(200))[:480]  # no part of it repeats
    rows = [row(WANTED), row(OTHER, tracker=f"https://tracker.example.org/{passkey}/announce")]
    # Seven whole values shrink to markers, so what is left of the eighth is within what is shown.
    text = " ".join(["Failed:"] + [passkey] * 9)
    assert text[: qb.MAX_MESSAGE_CHARS].count(passkey) < 9
    output, said, _ = await log([text], rows)
    assert passkey[:12] not in said
    assert output.note is None


@pytest.mark.parametrize("left", [2, 3])
async def test_two_characters_left_by_the_logs_cut_are_hidden(left: int) -> None:
    passkey = "".join(f"k{n}x" for n in range(200))[:480]
    rows = [row(WANTED), row(OTHER, tracker=f"https://tracker.example.org/{passkey}/announce")]
    start = "Failed: " + f"{passkey} " * 8
    start += "." * (qb.MAX_MESSAGE_CHARS - left - len(start) - 1) + " "
    output, _, _ = await log([start + passkey], rows)
    (line,) = output.lines
    assert f". {REDACTED}" in unfenced(line.text)
    assert f". {passkey[:2]}" not in unfenced(line.text)


@pytest.mark.parametrize("contains", [None, "message"])
async def test_the_first_message_is_masked_even_when_time_is_up(
    monkeypatch: pytest.MonkeyPatch, contains: str | None
) -> None:
    """Every call gets on, so a client that pages reaches the end."""
    real = tq.list_values

    def slow(*args: Any, **kwargs: Any) -> Any:
        found = real(*args, **kwargs)
        monkeypatch.setattr(tq, "_now", lambda: 1e12)  # out of time once the values are read
        return found

    monkeypatch.setattr(tq, "list_values", slow)
    more: dict[str, Any] = {} if contains is None else {"contains": contains}
    output, _, _ = await log(["message 0", "message 1"], library("tracker"), **more)
    assert [m.id for m in output.lines] == [1]
    assert (output.next_offset, output.search_stopped) == (1, "time")
    assert "Stopped after the newest message:" in output.text()


@pytest.mark.parametrize(("odd", "said"), [(1, "1 entry"), (2, "2 entries")])
async def test_unread_torrents_are_not_said_to_be_log_messages(odd: int, said: str) -> None:
    with left_out.counting() as counted:
        output, _, _ = await log(["x"], [*library("tracker"), *[{"unknown": 1}] * odd])
    assert counted.rows == 0
    assert output.note is not None
    assert output.note.startswith(f"Left out of the torrent list: {said} ")
    assert output.note in output.text()


@pytest.mark.parametrize("contains", [None, "message"])
async def test_masking_that_takes_too_long_stops_and_leads_on(
    monkeypatch: pytest.MonkeyPatch, contains: str | None
) -> None:
    done: list[int] = []
    real = qb._message

    def counted(item: Any, declared: Any) -> Any:
        done.append(item["id"])
        return real(item, declared)

    monkeypatch.setattr(qb, "_message", counted)
    # Out of time once two messages are masked.
    monkeypatch.setattr(tq, "_now", lambda: 1e12 if len(done) >= 2 else 0.0)
    texts = [f"message {n}" for n in range(5)]
    more: dict[str, Any] = {} if contains is None else {"contains": contains}
    output, _, _ = await log(texts, library("tracker"), **more)
    assert [m.id for m in output.lines] == [3, 4]
    assert (output.next_offset, output.search_stopped, output.note) == (2, "time", None)
    assert output.searched == (None if contains is None else 2)
    assert "Stopped after the newest 2 messages" in output.text()
    done.clear()
    rest, _, _ = await log(texts, library("tracker"), offset=2, **more)
    assert [m.id for m in rest.lines] == [1, 2]
    assert rest.next_offset == 4


def test_a_plain_page_gives_way_to_others_between_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slept: list[float] = []
    monkeypatch.setattr("time.sleep", slept.append)
    monkeypatch.setattr(qb, "SEARCH_WORK", 0.0)
    qb._window([message("m", n) for n in range(20)], 0, 5, None, [])
    assert slept == [qb.SEARCH_REST] * 5

"""One list of words for where a download stands and why a queue does not move, for every download
client (#531): the closed lists agree with their meanings, each client's table uses only them, and
each client's items and queues name them in the same description."""

from __future__ import annotations

import re
import typing
from typing import Any

import pytest

from mcparr.kinds import deluge, nzbget, qbittorrent, sabnzbd, standing, transmission
from mcparr.kinds import torrents as tq


def _words(alias: Any) -> set[str]:
    return set(typing.get_args(alias.__value__))


def test_every_word_has_a_meaning_and_every_meaning_a_word() -> None:
    assert _words(standing.Standing) == set(standing.STANDING_MEANS)
    assert _words(standing.Why) == set(standing.WHY_MEANS)


def test_each_clients_table_uses_only_the_shared_words() -> None:
    shared = _words(standing.Standing)
    for table in (
        sabnzbd.STANDING,
        nzbget.STANDING,
        qbittorrent.STANDING,
        deluge.STANDING,
    ):
        assert set(table.values()) <= shared
        assert all(key == key.casefold() for key in table)
    assert set(transmission._STANDING) <= shared


def test_the_clients_between_them_use_every_word_of_the_list() -> None:
    used = (
        set(sabnzbd.STANDING.values())
        | set(nzbget.STANDING.values())
        | set(qbittorrent.STANDING.values())
        | set(deluge.STANDING.values())
        | set(transmission._STANDING)
        | {"stalled", "failed"}
    )
    assert used == _words(standing.Standing)


@pytest.mark.parametrize(
    "model",
    [sabnzbd.QueueJob, nzbget.Job, tq.Torrent, deluge.Torrent, transmission.Torrent],
)
def test_every_download_names_its_standing_with_the_same_description(model: Any) -> None:
    assert model.model_fields["standing"].description == standing.STANDING_DESCRIPTION


@pytest.mark.parametrize("model", [sabnzbd.Queue, nzbget.Queue])
def test_every_queue_with_a_reason_names_it_with_the_same_description(model: Any) -> None:
    assert model.model_fields["not_moving_because"].description == standing.WHY_DESCRIPTION


def test_the_description_says_each_word_and_what_it_means() -> None:
    for word, meaning in standing.STANDING_MEANS.items():
        assert f"{word} ({meaning})" in standing.STANDING_DESCRIPTION
    for word, meaning in standing.WHY_MEANS.items():
        assert f"{word} ({meaning})" in standing.WHY_DESCRIPTION


def test_a_state_word_is_read_in_any_case_and_a_stranger_has_none() -> None:
    table: dict[str, standing.Standing] = {"queued": "queued"}
    assert standing.from_state(" QUEUED ", table) == "queued"
    assert standing.from_state("what", table) is None
    assert standing.from_state(None, table) is None
    assert standing.from_state(5, table) is None


def test_the_sentence_names_every_reason_and_is_none_for_none() -> None:
    assert standing.sentence([]) is None
    line = standing.sentence(["paused", "quota_used_up"])
    assert line is not None
    assert standing.WHY_MEANS["paused"] in line
    assert standing.WHY_MEANS["quota_used_up"] in line


_LIST_IN_DESCRIPTION = re.compile(r"the same words as the other download clients:([^)]*)\)")


def _named_in(kind: Any, tool: str) -> set[str]:
    """The shared words a tool's description lists after "the same words as the other
    download clients:"."""
    description = next(t.description for t in kind.tools if t.name == tool)
    found = _LIST_IN_DESCRIPTION.search(description)
    assert found is not None, tool
    shared = _words(standing.Standing)
    return {
        word
        for word in shared
        if re.search(rf"\b{word}\b", found.group(1))  # whole words only
    }


@pytest.mark.parametrize(
    ("kind", "tool", "can_give"),
    [
        (qbittorrent.QBITTORRENT, "qbittorrent_torrents", set(qbittorrent.STANDING.values())),
        (
            transmission.TRANSMISSION,
            "transmission_torrents",
            set(transmission._STANDING) | {"stalled", "failed"},
        ),
        (deluge.DELUGE, "deluge_torrents", set(deluge.STANDING.values()) | {"failed"}),
    ],
)
def test_a_description_names_only_words_the_tool_can_give(
    kind: Any, tool: str, can_give: set[str]
) -> None:
    assert _named_in(kind, tool) <= can_give


def test_deluge_never_promises_stalled_and_says_to_look_at_speed_and_peers() -> None:
    assert "stalled" not in _named_in(deluge.DELUGE, "deluge_torrents")
    description = next(t.description for t in deluge.DELUGE.tools if t.name == "deluge_torrents")
    assert "does not tell" in description
    assert "last_activity" in description
    assert "stalled" not in set(deluge.STANDING.values())


def test_downloading_does_not_promise_data_is_coming_in() -> None:
    assert "being received" not in standing.STANDING_MEANS["downloading"]
    assert "speed" in standing.STANDING_MEANS["downloading"]


def test_the_unchecked_line_reads_sentences_not_raw_words() -> None:
    line = standing.sentence([], ["no_news_server_on"])
    assert line is not None
    assert "no_news_server_on" not in line
    assert standing.WHY_MEANS["no_news_server_on"] in line


def test_blocked_servers_say_what_to_check() -> None:
    assert "account" in standing.WHY_MEANS["news_servers_blocked"]
    assert "login" in standing.WHY_MEANS["news_servers_blocked"]

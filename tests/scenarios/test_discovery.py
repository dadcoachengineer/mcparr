"""Nobody has to know which fields to look at: a changed answer shows up as a changed list.

``snapshots/shared_fields.txt`` lists the fields of different tools that hold an equal, telling
value in the made-up stack. ``snapshots/never_filled.txt`` lists the fields no made-up app fills.
When MCParr gives a tool a new field, or a made-up app starts to fill one, a line changes and
this test says which. Read the change, then:

* a new line in *shared* is a join. Add a ``Link`` for it in ``links.py`` (or say why not);
* a line that leaves *never filled* is a field the made-up app now sends, so it is measured;
* a new line in *never filled* is a field no made-up app sends. Make the app in ``apps_*.py``
  send it, or leave it listed and the gap stays visible.

Then rewrite the files: ``PYTHONPATH=tests uv run python -m scenarios.discover --write``.
"""

from __future__ import annotations

import difflib
from pathlib import Path

import pytest

from mcparr.kinds import KINDS
from scenarios.conftest import Survey
from scenarios.discover import (
    NOT_CALLED,
    SNAPSHOTS,
    closed_fields,
    describe,
    names_a_thing,
    shared_groups,
    survey,
    uncalled,
)


@pytest.fixture(scope="module")
def surveyed(surveyed_all: Survey) -> tuple[list[str], list[str]]:
    return survey(surveyed_all)


def _change(name: str, now: list[str]) -> str:
    kept = (SNAPSHOTS / name).read_text().splitlines()
    return "\n".join(difflib.unified_diff(kept, now, "kept", "now", lineterm="", n=0))


def test_the_shared_fields_are_the_kept_ones(surveyed: tuple[list[str], list[str]]) -> None:
    change = _change("shared_fields.txt", surveyed[0])
    assert not change, f"\nThe shared fields changed.\n{describe('shared_fields.txt', surveyed[0])}"


def test_the_fields_nobody_fills_are_the_kept_ones(surveyed: tuple[list[str], list[str]]) -> None:
    change = _change("never_filled.txt", surveyed[1])
    assert not change, (
        f"\nThe fields nobody fills changed.\n{describe('never_filled.txt', surveyed[1])}"
    )


def test_the_survey_sees_the_library_keys_of_a_play(surveyed: tuple[list[str], list[str]]) -> None:
    """The measurement finds the key of #501 by itself: Plex, Jellyfin, Tracearr and Seerr."""
    group = next(line for line in surveyed[0] if "tracearr_history.rating_key" in line)
    for field in ("plex_item.rating_key", "seerr_requests.rating_key", "jellyfin_item.item_id"):
        assert field in group, "the survey does not see this field hold the same key as the others"
    assert Path(SNAPSHOTS / "shared_fields.txt").is_file(), (
        "the kept list of shared fields is missing"
    )


def test_emby_gives_its_year_like_the_others(surveyed: tuple[list[str], list[str]]) -> None:
    """#499: Emby sends no year unless asked, and the made-up Emby does the same. The year of an
    Emby item is in the group of years, so MCParr asked for it."""
    years = next(line for line in surveyed[0] if "plex_item.year" in line)
    assert "emby_item.year" in years, (
        "Emby's year is not shared with the other servers: MCParr did not ask Emby for it"
    )
    assert "emby_recent.year" in years, (
        "Emby's recent list has no year: MCParr did not ask Emby for it"
    )


def test_no_tool_is_left_out_without_a_reason(surveyed_all: Survey) -> None:
    """Every tool the service offers gets an answer in the survey, as an assistant would ask it
    (its required arguments from earlier answers), unless NOT_CALLED says why it cannot."""
    left_out, offered = uncalled(surveyed_all)
    new = sorted(set(left_out) - set(NOT_CALLED))
    stale = sorted(set(NOT_CALLED) - set(left_out))
    assert not new, (
        f"The survey did not ask {new}. Most likely the made-up app has no route for what the tool "
        "reads, or the world holds no value for an argument the tool needs: make the made-up app "
        "(tests/scenarios/apps_*.py) serve its endpoint, or give the world the thing to ask for. "
        "Only if the world cannot have it, name the tool in NOT_CALLED in discover.py, with the "
        "reason."
    )
    assert not stale, (
        f"{stale} are in NOT_CALLED and were asked: take them out of NOT_CALLED in discover.py."
    )
    assert set(NOT_CALLED) <= set(offered), "NOT_CALLED names a tool the service does not offer"


def test_a_word_from_a_closed_list_is_not_a_join() -> None:
    """``standing`` holds the same words in every download client, and ``state`` is a client's
    own word that can equal one: two tools that both say "paused" are no link."""
    answers = {
        "deluge_torrents": [{"items": [{"standing": "paused", "state": "Paused"}]}],
        "nzbget_queue": [{"items": [{"standing": "paused", "state": "paused"}]}],
        "qbittorrent_torrents": [{"items": [{"standing": "queued", "state": "queued"}]}],
    }
    groups = shared_groups(answers)
    assert all("standing" not in line for line in groups), groups


def test_an_open_field_that_holds_an_equal_value_is_still_a_join() -> None:
    """The rule hides only closed lists: the states of two clients that say the same still show."""
    answers = {
        "deluge_torrents": [{"items": [{"state": "paused"}, {"state": "queued"}]}],
        "nzbget_queue": [{"items": [{"state": "paused"}, {"state": "queued"}]}],
    }
    assert shared_groups(answers) == ["deluge_torrents.state == nzbget_queue.state"]


def test_a_field_that_names_a_thing_is_never_closed() -> None:
    """A closed list tells a state: an id or a name is open. If one were closed, a real join would
    be hidden, so no tool may have one."""
    wrong = [
        f"{spec.name}.{name}"
        for kind in KINDS.values()
        for spec in kind.tools
        for name in closed_fields(spec.name)
        if names_a_thing(name)
    ]
    assert not wrong, f"fields that name a thing are closed lists: {wrong}"


def test_the_shared_words_of_the_download_clients_are_closed() -> None:
    for tool in ("qbittorrent_torrents", "transmission_torrents", "deluge_torrents"):
        assert "standing" in closed_fields(tool), tool
    for tool in ("sabnzbd_queue", "nzbget_queue"):
        assert {"standing", "not_moving_because", "not_moving_unchecked"} <= closed_fields(tool)
    assert "state" not in closed_fields("deluge_torrents"), "a client's own word is open"

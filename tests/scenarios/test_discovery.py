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

from scenarios.conftest import Survey
from scenarios.discover import NOT_CALLED, SNAPSHOTS, describe, survey, uncalled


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
    assert left_out == sorted(NOT_CALLED), "a tool is not asked, or is asked and needs no reason"
    assert set(NOT_CALLED) <= set(offered), "NOT_CALLED names a tool the service does not offer"

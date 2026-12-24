"""#520: every tool an assistant may use to tell what was played says, in the same words, that a
title missing from it may still have been played, so "nothing was watched" is never read off one
list."""

from __future__ import annotations

import pytest

from mcparr.kinds import KINDS
from mcparr.kinds.common import (
    NO_PLAY_DATA,
    NOT_SHOWN_AS_PLAYED,
    SCHEDULED_NOT_UNWATCHED,
)
from mcparr.tools.find import STACK_FIND

TOOLS = (
    ("jellyfin", "jellyfin_history"),
    ("emby", "emby_history"),
    ("tracearr", "tracearr_history"),
    ("tracearr", "tracearr_watched"),
    ("tautulli", "tautulli_history"),
)

# Tools with no play data of their own, which a person may look at to decide what to delete.
NO_DATA = (
    ("plex", "plex_item"),
    ("plex", "plex_recent"),
    ("jellyfin", "jellyfin_recent"),
    ("emby", "emby_recent"),
)


def test_the_sentence_is_one_sentence_with_the_three_reasons() -> None:
    assert NOT_SHOWN_AS_PLAYED.count(".") == 1
    for reason in ("reaches back only so far", "short play", "set by hand", "never call"):
        assert reason in NOT_SHOWN_AS_PLAYED


@pytest.mark.parametrize(("kind", "name"), TOOLS)
def test_the_tool_carries_the_sentence(kind: str, name: str) -> None:
    [spec] = [t for t in KINDS[kind].tools if t.name == name]
    assert NOT_SHOWN_AS_PLAYED in spec.description


def test_the_item_tools_of_the_two_servers_say_what_the_history_cannot() -> None:
    for kind in ("jellyfin", "emby"):
        [item] = [t for t in KINDS[kind].tools if t.name == f"{kind}_item"]
        assert "played_by_anyone" in item.description
        [history] = [t for t in KINDS[kind].tools if t.name == f"{kind}_history"]
        assert f"{kind}_item says whether any user has an item marked as played" in (
            history.description
        )


@pytest.mark.parametrize(("kind", "name"), NO_DATA)
def test_a_tool_with_no_play_data_says_so(kind: str, name: str) -> None:
    [spec] = [t for t in KINDS[kind].tools if t.name == name]
    assert NO_PLAY_DATA in spec.description
    assert NOT_SHOWN_AS_PLAYED not in spec.description


def test_stack_find_says_it_has_no_play_data() -> None:
    assert NO_PLAY_DATA in STACK_FIND.description


@pytest.mark.parametrize("name", ["maintainerr_pending", "maintainerr_collections"])
def test_maintainerr_says_what_its_lists_do_not_prove(name: str) -> None:
    [spec] = [t for t in KINDS["maintainerr"].tools if t.name == name]
    assert SCHEDULED_NOT_UNWATCHED in spec.description


@pytest.mark.parametrize(
    ("kind", "name"),
    [("radarr", "radarr_item"), ("sonarr", "sonarr_item"), ("lidarr", "lidarr_item")],
)
def test_the_arr_item_tools_say_they_know_nothing_about_plays(kind: str, name: str) -> None:
    [spec] = [t for t in KINDS[kind].tools if t.name == name]
    assert NO_PLAY_DATA in spec.description
    assert "tautulli_history" in spec.description

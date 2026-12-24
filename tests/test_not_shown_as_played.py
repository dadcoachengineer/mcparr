"""#520: every tool an assistant may use to tell what was played says, in the same words, that a
title missing from it may still have been played, so "nothing was watched" is never read off one
list."""

from __future__ import annotations

import pytest

from mcparr.kinds import KINDS
from mcparr.kinds.common import NOT_SHOWN_AS_PLAYED

TOOLS = (
    ("jellyfin", "jellyfin_history"),
    ("emby", "emby_history"),
    ("tracearr", "tracearr_history"),
    ("tracearr", "tracearr_watched"),
    ("tautulli", "tautulli_history"),
    ("plex", "plex_item"),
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

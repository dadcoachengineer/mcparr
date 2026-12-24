"""A value an app reports from a fixed list is text from outside (#333).

``word()`` and ``shown.fixed()`` mask a held credential in it, in any case, as ``text()`` does.
An id that a client passes back (``identifier=True``) is kept, and so is a value with nothing held.
"""

from __future__ import annotations

import pytest

from mcparr.kinds import openaudible, plex, tautulli
from mcparr.kinds.common import plain_word, word
from mcparr.safety.redact import HeldSecrets, holding
from mcparr.safety.shown import fixed


@pytest.mark.parametrize(
    ("value", "held", "expected"),
    [
        ("playing", "play", "[REDACTED]ing"),
        ("Playing", "PLAY", "[REDACTED]ing"),
        ("movie", "movie", "[REDACTED]"),
        ("1920x1080", "1920", "[REDACTED]x1080"),
        ("h264", "other", "h264"),
    ],
)
def test_word_masks_a_held_value_in_any_case(value: str, held: str, expected: str) -> None:
    with holding(HeldSecrets([held])):
        assert word(value) == expected


def test_word_with_nothing_held_is_as_it_was() -> None:
    assert word("playing") == "playing"
    assert word("a/b") is None


def test_an_identifier_is_kept_whatever_is_held() -> None:
    with holding(HeldSecrets(["tt123"])):
        assert word("tt1234567", identifier=True) == "tt1234567"
        assert word("tt1234567") == "[REDACTED]4567"


def test_fixed_masks_a_held_value_and_keeps_the_rest() -> None:
    with holding(HeldSecrets(["plex"])):
        assert fixed("tv.Plex.agents.movie") == "tv.[REDACTED].agents.movie"
        assert fixed(None) is None
    assert fixed("tv.plex.agents.movie") == "tv.plex.agents.movie"


@pytest.mark.parametrize(
    ("module", "field"),
    [
        ("maintainerr", "libraryId"),
        ("maintainerr", "mediaServerId"),
        ("radarr", "imdbId"),
        ("sonarr", "imdbId"),
    ],
)
def test_an_id_a_client_passes_back_is_read_as_an_identifier(module: str, field: str) -> None:
    from pathlib import Path

    import mcparr.kinds as kinds

    source = (Path(kinds.__path__[0]) / f"{module}.py").read_text(encoding="utf-8")
    reads = [line for line in source.splitlines() if f'"{field}"' in line and "word(" in line]
    assert reads
    assert all("identifier=True" in read for read in reads), reads


@pytest.mark.parametrize("held", ["episode", "season", "track", "album"])
def test_what_an_item_is_does_not_change_where_a_held_value_is_the_same_word(held: str) -> None:
    meta = {
        "type": held,
        "title": "Pilot",
        "parentTitle": "Example Parent",
        "grandparentTitle": "Example Show",
        "parentIndex": 1,
        "index": 2,
    }
    plain = plex._item(meta)
    assert plain.show is not None
    with holding(HeldSecrets([held])):
        item = plex._item(meta)
    assert item.type == "[REDACTED]"
    assert (item.show, item.season, item.episode) == (plain.show, plain.season, plain.episode)


@pytest.mark.parametrize("held", ["episode", "track"])
def test_what_tautulli_plays_does_not_change_where_a_held_value_is_the_same_word(held: str) -> None:
    item = {
        "media_type": held,
        "title": "Pilot",
        "grandparent_title": "Example Show",
        "parent_media_index": 1,
        "media_index": 2,
    }
    with holding(HeldSecrets([held])):
        session, play = tautulli._session(item), tautulli._play(item)
    assert (session.media_type, play.media_type) == ("[REDACTED]", "[REDACTED]")
    assert session.show is not None
    assert "Example Show" in session.show
    assert (play.season, play.episode) == (1, 2)


def test_a_state_that_is_a_held_value_is_hidden_and_not_left_out() -> None:
    assert openaudible._state("Valid") == "Valid"
    with holding(HeldSecrets(["valid"])):
        assert openaudible._state("Valid") == "[REDACTED]"
    assert openaudible._state("a1b2") is None


def test_the_word_to_compare_is_read_as_the_word_to_show() -> None:
    for value in ("playing", "a/b", "", "x" * 41, 7, None, "naïve"):
        assert plain_word(value) == word(value)
    with holding(HeldSecrets(["playing"])):
        assert plain_word("playing") == "playing"

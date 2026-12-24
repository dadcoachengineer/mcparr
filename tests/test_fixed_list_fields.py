"""A value an app reports from a fixed list is text from outside (#333).

``word()`` and ``shown.fixed()`` mask a held credential in it, in any case, as ``text()`` does.
An id that a client passes back (``identifier=True``) is kept, and so is a value with nothing held.
"""

from __future__ import annotations

import pytest

from mcparr.kinds.common import word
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

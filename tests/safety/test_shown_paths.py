"""A held word in a file path, under a setting that masks file paths (#333, step 4b).

The setting reads a path by its shape. A held word anywhere in a real path leaves nothing of the
path showing, as with nothing held: the path is read in the text as it is, and the answer is
masked over every path that has a held value in it. A held word outside a path does not stretch
one.
"""

from __future__ import annotations

import pytest

from mcparr.kinds.common import use_masker
from mcparr.masking_policy import MaskPolicy
from mcparr.masking_policy import ValueKind as V
from mcparr.safety import shown
from mcparr.safety.masker import mask_text
from mcparr.safety.redact import HeldSecrets, holding

use_masker("plex")
OFFERED = frozenset({V.ADDRESS, V.EMAIL, V.USER_NAME, V.IRC_NICK, V.FILE_PATH, V.TRACKER_NAME})
# Every kind but file paths is shown, so the setting masks them.
MASKS_PATHS = MaskPolicy({"plex": OFFERED - {V.FILE_PATH}}, {"plex": OFFERED})


HELD = ["plex", "movies"]


def _answer(text: str, held: list[str]) -> str:
    with holding(HeldSecrets(held)), shown.calling(MASKS_PATHS, "plex"):
        got = shown.seen("plex", text, None, lambda: mask_text(text))
    return "[REDACTED]" if got is None else got


# Each path has ``plex`` (or ``Plex``) in a folder name, a file name or its drive or protocol.
REAL_PATHS = (
    "/data/plex/Movies/Film (2021)/film.mkv",
    "/data/Plex Media/My Movies/film name.mkv",
    "/mnt/plexPrivate/Movies/film.mkv",
    "/mnt/media/Movies/plex-film.mkv",
    "file:///data/plex/Movies/film.mkv",
    "C:\\plex\\Movies\\film.mkv",
    "\\\\nas\\plex\\Movies\\film.mkv",
    "~/plex/Movies/film.mkv",
    '"/data/plex/My Movies/film name.mkv"',
    "'/data/plex/Movies/film.mkv'",
    "/data/%70lex/Movies/film.mkv",
    "/data/PLEX/Movies/film.mkv",
    "/data/Movies/PlexFilm.mkv",
    "/mnt/user/My Movies/Film Name (2021)/Film Name (2021).mkv",
    "/data/tv shows plex movies/x.mkv",
    "/data/Plex Movies/Anime/x.mkv",
)


@pytest.mark.parametrize("path", REAL_PATHS)
def test_a_held_word_in_a_real_path_leaves_nothing_of_the_path(path: str) -> None:
    text = f"error reading {path} now"
    plain = _answer(text, [])
    held = _answer(text, HELD)
    # With nothing held the path goes whole, and held words inside it change nothing of that.
    assert "Movies" not in plain
    assert held == plain, held
    assert not any(part in held for part in ("Movies", "Film", "mkv", "film", "plex", "Plex")), held


def test_a_held_word_glued_in_front_of_what_is_no_path_still_hides_the_path() -> None:
    # With nothing held ``/f8a2KBJ'345E7b3kB/`` reads as a path and is hidden. With ``plex`` held
    # the marker for ``Plex=pass:/f8a2KBJ`` takes the slash, and ``'345E7b3kB/`` alone is no path:
    # the path is read in the text as it is, so it goes whole there too.
    text = "x Plex=pass:/f8a2KBJ'345E7b3kB/@192.0.2.1 Plex"
    assert "345E7b3kB" not in _answer(text, [])
    assert "345E7b3kB" not in _answer(text, ["plex"])
    with holding(HeldSecrets([])):
        assert "345E7b3kB" in (mask_text(text) or "")


# The rule: where a held value lies inside what is a path with nothing held, the whole path goes,
# and a held word outside a path does not stretch a path over the text beside it.
_SITES = (
    "{h}",  # a part of its own
    "{h} Name",  # at the start of a part
    "My {h} Name",  # in the middle of a part
    "My {h}",  # at the end of a part
    "My-{h}-Name",
    "{h}.old",
    "x.{h}",
)
_SHAPES = (
    "/mnt/user/{p}/Film Name (2021)/Film Name (2021).mkv",
    "/mnt/{p}/Anime/Film Name.mkv",
    "/mnt/user/Film Name/{p}.mkv",
    "/mnt/user/Film Name/{p}/",
    "/data/{p}/{p}/Film Name.mkv",
    "/data/tv shows/{p}/x.mkv",
    "C:\\Media\\{p}\\Film Name (2021)\\Film Name.mkv",
    "\\\\nas\\share\\{p}\\Film Name.mkv",
    "~/{p}/Film Name.mkv",
    "file:///mnt/{p}/Film.mkv",
    '"/mnt/{p}/Film Name.mkv"',
    "'/mnt/{p}/Film Name.mkv'",
    "/mnt/{p}/Film Name.mkv.",
    "C:\\\\Media\\\\{p}\\\\Film Name.mkv",
    "/mnt/user/{p}/Film Name (2021)/Film Name (2021)/",
)
_WORDS = ("plex", "Movies", "PLEX")


def _cases() -> list[tuple[str, str]]:
    found = []
    for shape in _SHAPES:
        for site in _SITES:
            for word in _WORDS:
                part = site.format(h=word)
                found.append((shape.format(p=part), word))
    return found


@pytest.mark.parametrize(("path", "word"), _cases())
def test_a_held_word_anywhere_in_a_path_hides_the_whole_path(path: str, word: str) -> None:
    text = f"Error reading {path} today"
    plain = _answer(text, [])
    held = _answer(text, HELD)
    assert "Film" not in plain, plain
    assert held == plain, (plain, held)


def test_a_held_word_outside_a_path_does_not_stretch_it() -> None:
    held = _answer("see /data/x.mkv plex later on Monday", HELD)
    assert held == "see [REDACTED] [REDACTED] later on Monday", held
    held = _answer("movies at /mnt/Film Name.mkv, plex Later", HELD)
    assert held == "[REDACTED] at [REDACTED], [REDACTED] Later", held


def test_several_paths_with_held_words_each_go_whole() -> None:
    text = "a /mnt/My Movies/One (2020)/One.mkv and /mnt/Plex/Two (2021)/Two.mkv end"
    held = _answer(text, HELD)
    assert held == "a [REDACTED] and [REDACTED] end", held


def test_and_or_is_not_a_path() -> None:
    assert _answer("this and /or that", []) == "this and /or that"
    assert _answer("this and /or that", HELD) == "this and /or that"
    assert _answer("this and /orders/x.mkv", []) == "this and [REDACTED]"


@pytest.mark.parametrize(
    "path",
    [
        "/mnt/user/My Movies/Film Name (2021)/Film Name (2021).mkv",
        "/data/tv shows plex movies/x.mkv",
        "/data/Plex Movies/Anime/x.mkv",
    ],
)
def test_where_the_answer_cannot_be_laid_over_the_text_a_marker_is_a_word_of_the_path(
    path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shown, "_laid", lambda *_, **__: None)
    held = _answer(f"error reading {path} now", HELD)
    assert held == "error reading [REDACTED] now", held


@pytest.mark.parametrize("path", ["/mnt/user/Film Name/plex", "/mnt/user/Film Name/Movies"])
def test_a_path_that_ends_in_a_held_word_is_one_mask(path: str) -> None:
    held = _answer(f"Error reading {path} today", HELD)
    assert held == "Error reading [REDACTED] today", held

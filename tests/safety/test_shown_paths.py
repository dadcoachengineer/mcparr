"""A held word in a file path, under a setting that masks file paths (#333, step 4b).

The setting reads a path by its shape. A held word anywhere in a real path leaves nothing of the
path showing, as with nothing held. A held word glued to the front of something that is no path
only splits it, and what is left is not read as a path: a known limit, stated below.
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
)


@pytest.mark.parametrize("path", REAL_PATHS)
def test_a_held_word_in_a_real_path_leaves_nothing_of_the_path(path: str) -> None:
    text = f"error reading {path} now"
    plain = _answer(text, [])
    held = _answer(text, ["plex"])
    assert "Movies" not in plain
    assert "Movies" not in held, held


def test_a_held_word_glued_in_front_of_what_is_no_path_is_a_known_limit() -> None:
    # With nothing held ``/f8a2KBJ'345E7b3kB/`` reads as a path and is hidden. With ``plex`` held
    # the marker for ``Plex=pass:/f8a2KBJ`` takes the slash, and ``'345E7b3kB/`` is no path. The
    # default's answer, with no setting, shows all of it either way: nothing that it hides shows.
    text = "x Plex=pass:/f8a2KBJ'345E7b3kB/@192.0.2.1 Plex"
    assert "345E7b3kB" not in _answer(text, [])
    assert "345E7b3kB" in _answer(text, ["plex"])
    with holding(HeldSecrets([])):
        assert "345E7b3kB" in (mask_text(text) or "")

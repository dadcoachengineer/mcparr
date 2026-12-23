"""A setting that shows a kind moves no cut (#333, step 4b, with #379).

The default's answer is cut to the limit first, where it falls without the last step. What a
setting then writes back (an address, an email, a user name) takes more or less room than the
marker it replaces, and a path that is hidden takes more or less than the path. The text shown is
the default's text up to its cut with some runs written back, never more of the text, and never
more than the limit. For each kind shown, at each limit, with a run at every place around the cut.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager

import pytest

from mcparr.kinds.common import text
from mcparr.masking_policy import MaskPolicy
from mcparr.masking_policy import ValueKind as V
from mcparr.safety import shown
from mcparr.safety.masker import _MARKER
from mcparr.safety.redact import HeldSecrets, holding

OFFERED = frozenset({V.ADDRESS, V.EMAIL, V.USER_NAME, V.IRC_NICK, V.FILE_PATH, V.TRACKER_NAME})
HELD = HeldSecrets(["hunter2x", "jsmith", "bobbyjones"], user_names=["jsmith", "bobbyjones"])
TAIL = "TAILWORD"
LIMITS = (20, 33, 64, 100, 300)

# The kind shown, and the runs of that kind (a short one, a long one), each as written.
KINDS: dict[V, tuple[str, ...]] = {
    V.ADDRESS: ("192.0.2.7", "2001:db8:85a3::8a2e:370:7334"),
    V.EMAIL: ("bob@example.com", "a.long.name+tag@subdomain.example.org"),
    V.USER_NAME: ("jsmith", "bobbyjones"),
}


def _policy(shown_kinds: frozenset[V]) -> MaskPolicy:
    return MaskPolicy({"plex": shown_kinds}, {"plex": OFFERED})


@contextmanager
def _call(kinds: frozenset[V]) -> Iterator[None]:
    with shown.calling(_policy(kinds), "plex"), holding(HELD):
        yield


def _inner(fenced: str | None) -> str:
    assert fenced is not None
    body = re.sub(r"^<<untrusted:[^>]*>>|<</>>$", "", fenced)
    return body.removesuffix("…[truncated]")


def _texts(runs: tuple[str, ...], limit: int) -> Iterator[str]:
    """A run at each place from well before the limit to past it, then more text."""
    for run in runs:
        for offset in range(-len(run) - 18, 12):
            filler = "w" * max(0, limit + offset)
            yield f"{filler[: limit + offset]} {run} {run} {TAIL}"


def _derived(default: str) -> re.Pattern[str]:
    """What the shown text may be: the default's text with each marker kept or written back."""
    pieces = _MARKER.split(default)
    marks = _MARKER.findall(default)
    out = re.escape(pieces[0])
    for mark, piece in zip(marks, pieces[1:], strict=True):
        out += f"(?:{re.escape(mark)}|[^ ]{{1,60}}){re.escape(piece)}"
    return re.compile(out)


@pytest.mark.parametrize("kind", list(KINDS))
@pytest.mark.parametrize("limit", LIMITS)
def test_a_kind_shown_shows_the_default_cut_with_runs_written_back_and_no_more(
    kind: V, limit: int
) -> None:
    written = refused = 0
    for value in _texts(KINDS[kind], limit):
        with _call(frozenset()):
            default = _inner(text("plex", "f", value, max_length=limit))
        with _call(frozenset({kind})):
            now = _inner(text("plex", "f", value, max_length=limit))
        assert len(now) <= limit, (kind, limit, value, now)
        assert TAIL not in now or TAIL in default, (kind, limit, value, now)
        assert _derived(default).fullmatch(now), (kind, limit, value, default, now)
        written += now != default
        refused += any(m in now for m in _MARKER.findall(default)) and now != default
    assert written > 0, "a shown kind is written back where it fits"


@pytest.mark.parametrize("limit", LIMITS)
def test_a_run_that_does_not_fit_stays_hidden_and_moves_the_cut_nowhere(limit: int) -> None:
    long_run = "a.long.name+tag@subdomain.example.org"
    filler = "w" * (limit - len("[REDACTED-EMAIL]") - 1)
    value = f"{filler} {long_run} {TAIL}"
    with _call(frozenset()):
        default = _inner(text("plex", "f", value, max_length=limit))
    with _call(frozenset({V.EMAIL})):
        now = _inner(text("plex", "f", value, max_length=limit))
    assert now == default  # the email is longer than its marker, and the room is not there


@pytest.mark.parametrize("limit", LIMITS)
def test_a_path_that_is_hidden_moves_the_cut_nowhere(limit: int) -> None:
    kinds = frozenset({V.ADDRESS})  # a path is hidden where the service offers one, not shown
    for offset in range(-30, 12):
        value = f"{'w' * max(0, limit + offset)} /d/media/tv/show.mkv {TAIL}"
        with _call(frozenset()):
            default = _inner(text("plex", "f", value, max_length=limit))
        with _call(kinds):
            now = _inner(text("plex", "f", value, max_length=limit))
        assert len(now) <= limit, (limit, value, now)
        assert TAIL not in now or TAIL in default, (limit, value, now)
        assert "/media/" not in now

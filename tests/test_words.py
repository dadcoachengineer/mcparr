"""The count before a word: one is singular, any other number is plural."""

from __future__ import annotations

import pytest

from mcparr.words import counted, noun


@pytest.mark.parametrize(
    ("number", "expected"),
    [(0, "0 warnings"), (1, "1 warning"), (2, "2 warnings"), (11, "11 warnings")],
)
def test_counted(number: int, expected: str) -> None:
    assert counted(number, "warning") == expected


def test_an_irregular_plural_is_given() -> None:
    assert counted(1, "entry", "entries") == "1 entry"
    assert counted(3, "entry", "entries") == "3 entries"


def test_noun_has_no_number() -> None:
    assert (noun(1, "root folder"), noun(2, "root folder")) == ("root folder", "root folders")


def test_a_disabled_instance_is_told_apart_from_an_unknown_one() -> None:
    from mcparr.service import _no_enabled

    assert "disabled" in str(_no_enabled("radarr-example", True))
    assert "disabled" not in str(_no_enabled("radarr-example", False))
    assert "'radarr-example'" in str(_no_enabled("radarr-example", False))

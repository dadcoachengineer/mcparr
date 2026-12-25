"""Small helpers for the words MCParr writes to people."""

from __future__ import annotations


def counted(number: int, one: str, many: str | None = None) -> str:
    """``number`` with its noun in the right form: ``1 warning``, ``2 warnings``. ``many`` is the
    plural where it is not ``one`` and an ``s`` (``1 entry``, ``2 entries``)."""
    return f"{number} {one if number == 1 else many or one + 's'}"


def noun(number: int, one: str, many: str | None = None) -> str:
    """The noun of :func:`counted` alone, for a count that stands apart from it."""
    return one if number == 1 else many or one + "s"

"""A new app has to join the world, or say why it has not: this fails for a kind that does neither."""

from __future__ import annotations

from mcparr.kinds import KINDS
from scenarios.apps import ALL_APPS, NOT_IN_THE_WORLD


def test_every_kind_is_in_the_world_or_on_the_list_of_those_that_are_not() -> None:
    in_world = {app.kind for app in ALL_APPS.values()}
    unplaced = sorted(set(KINDS) - in_world - set(NOT_IN_THE_WORLD))
    assert not unplaced, (
        f"{unplaced} are neither in tests/scenarios/apps.py's ALL_APPS nor on its NOT_IN_THE_WORLD "
        "list. Add the app to the world (and its links and a question), or list it with a reason."
    )


def test_no_kind_is_both_in_the_world_and_on_the_list() -> None:
    in_world = {app.kind for app in ALL_APPS.values()}
    assert not in_world & set(NOT_IN_THE_WORLD)


def test_the_world_and_the_list_name_only_kinds_that_exist() -> None:
    assert {app.kind for app in ALL_APPS.values()} <= set(KINDS)
    assert set(NOT_IN_THE_WORLD) <= set(KINDS)


def test_each_reason_says_something() -> None:
    for kind, reason in NOT_IN_THE_WORLD.items():
        assert len(reason.split()) >= 5, f"{kind}: say why in a sentence"

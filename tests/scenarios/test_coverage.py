"""A new app joins the world or says why it has not: this fails for a kind that does neither."""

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
    assert not in_world & set(NOT_IN_THE_WORLD), (
        "a kind is both in the world and on the list of those that are not"
    )


def test_the_world_and_the_list_name_only_kinds_that_exist() -> None:
    assert {app.kind for app in ALL_APPS.values()} <= set(KINDS), (
        "an app of the world has a kind MCParr does not have"
    )
    assert set(NOT_IN_THE_WORLD) <= set(KINDS), (
        "a kind on the list of those not in the world is not a kind MCParr has"
    )


def test_each_reason_says_something() -> None:
    for kind, reason in NOT_IN_THE_WORLD.items():
        assert len(reason.split()) >= 5, f"{kind}: say why in a sentence"

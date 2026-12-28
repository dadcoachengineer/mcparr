"""Action classes, tiers and who confirms."""

from __future__ import annotations

import itertools

import pytest

from mcparr.writes.classes import (
    ActionClass,
    Confirmer,
    Tier,
    allows,
    default_confirmer,
)

TIERS = [Tier.READ, Tier.LOCAL, Tier.EXTERNAL, Tier.INDEXER, Tier.DESTRUCTIVE]
CLASSES = [
    ActionClass.LOCAL,
    ActionClass.EXTERNAL,
    ActionClass.INDEXER,
    ActionClass.DESTRUCTIVE,
]


def test_every_tier_and_class_is_covered() -> None:
    assert set(TIERS) == set(Tier)
    assert set(CLASSES) == set(ActionClass)


@pytest.mark.parametrize(("tier", "action_class"), list(itertools.product(TIERS, CLASSES)))
def test_a_tier_allows_its_class_and_the_ones_before_it(
    tier: Tier, action_class: ActionClass
) -> None:
    assert allows(tier, action_class) is (TIERS.index(tier) >= CLASSES.index(action_class) + 1)


@pytest.mark.parametrize(
    "unknown",
    [None, "", "destructive", "local", "admin", 99, True, ActionClass.DESTRUCTIVE, object()],
)
def test_an_unknown_tier_allows_nothing(unknown: object) -> None:
    assert not any(allows(unknown, action_class) for action_class in ActionClass)


@pytest.mark.parametrize(
    "unknown", [None, "", "local", "destructive", 0, -1, False, Tier.LOCAL, object()]
)
def test_an_unknown_class_is_allowed_to_no_tier(unknown: object) -> None:
    assert not any(allows(tier, unknown) for tier in Tier)


@pytest.mark.parametrize("enum", [Tier, ActionClass])
def test_the_values_have_no_order_and_do_not_equal_their_text(
    enum: type[Tier] | type[ActionClass],
) -> None:
    first, second, *_ = enum
    with pytest.raises(TypeError):
        _ = first < second  # type: ignore[operator]
    assert first != first.value


def test_a_person_confirms_a_destructive_or_unknown_class_by_default() -> None:
    assert [default_confirmer(c) for c in CLASSES] == [
        Confirmer.MODEL,
        Confirmer.MODEL,
        Confirmer.MODEL,
        Confirmer.PERSON,
    ]
    assert default_confirmer("local") is Confirmer.PERSON
    assert default_confirmer(None) is Confirmer.PERSON

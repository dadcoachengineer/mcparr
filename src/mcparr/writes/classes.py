"""What kind of change an action makes, who may ask for it, who confirms it and what its string
arguments are.

The enumerations are plain ones on purpose: they have no order of their own and do not equal their
text, so a value that is not one of them can never compare as allowed. :func:`allows` is the one
way to compare a tier with a class.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from enum import Enum
from types import MappingProxyType
from typing import Final

# The most items one argument's list, or one change, can name.
MAX_ITEMS: Final = 25


class ActionClass(Enum):
    """The class of an action."""

    LOCAL = "local"
    EXTERNAL = "external"
    INDEXER = "indexer"
    DESTRUCTIVE = "destructive"


class Tier(Enum):
    """How far a caller may go: ``read`` allows no action, and each tier after it includes the
    ones before it."""

    READ = "read"
    LOCAL = "local"
    EXTERNAL = "external"
    INDEXER = "indexer"
    DESTRUCTIVE = "destructive"


class Effect(Enum):
    """What an action can do beyond the fields it changes."""

    FILE_MOVE = "file_move"
    FILE_REWRITE = "file_rewrite"
    SEARCH = "search"
    NOTIFY = "notify"
    TRACKER = "tracker"
    PROVIDER = "provider"
    LOST_WORK = "lost_work"
    DATA_LOSS = "data_loss"


# Effects for which a person confirms, whatever the action or the settings say.
PERSON_EFFECTS: Final = frozenset(
    {
        Effect.FILE_MOVE,
        Effect.FILE_REWRITE,
        Effect.SEARCH,
        Effect.TRACKER,
        Effect.LOST_WORK,
        Effect.DATA_LOSS,
    }
)


class Audience(Enum):
    """Who is told by an action that has :attr:`Effect.NOTIFY`."""

    REQUESTER = "requester"
    """The person who asked for something."""
    ADMINS = "admins"
    """Whoever the app's administrators set it to tell, which MCParr cannot read."""
    APP_CHANNELS = "app_channels"
    """The app's own notification connections, set up by the owner."""
    OTHERS = "others"


class PersonReason(Enum):
    """Why a person has to confirm one change, though the action and the settings would let the
    assistant: what the plan read decides it. Each value is MCParr's own clause, read after
    "when" in a description and at the start of a sentence in a preview. No setting lifts it."""

    NEW_NAME = "the change makes a new name in the app, such as a tag"
    PRIVATE_TRACKER = "the torrent is on a private tracker"
    UNKNOWN_TRACKER = "MCParr can't tell whether the torrent's tracker is private"
    NOT_SAFE_TO_RESTART = "the owner has not marked this container as safe to restart"
    MANY = "the change takes more than one item"
    SHOW = "the request is for a show"


class Privacy(Enum):
    """Whether the tracker of a torrent is private, as the plan of an action on it read it."""

    PUBLIC = "public"
    PRIVATE = "private"
    UNKNOWN = "unknown"


def reason_sentences(reasons: Collection[PersonReason], *, past: bool = False) -> list[str]:
    """MCParr's sentence for each of ``reasons``, always in the same order. ``past`` words them
    for the answer about a change a person has already said yes to."""
    has = "had" if past else "has"
    return [
        f"{reason.value[0].upper()}{reason.value[1:]}, so a person {has} to confirm this change."
        for reason in PersonReason
        if reason in reasons
    ]


def may_ask_clauses(reasons: Collection[PersonReason]) -> str | None:
    """``when X, or when Y`` for an action whose plan can give ``reasons``; None where it gives
    none."""
    clauses = [reason.value for reason in PersonReason if reason in reasons]
    return f"when {', or when '.join(clauses)}" if clauses else None


def may_ask_words(reasons: Collection[PersonReason]) -> str | None:
    """For a description of an action whose plan can give ``reasons``; None where it gives none."""
    when = may_ask_clauses(reasons)
    return None if when is None else f"A person has to confirm a change {when}."


class ArgKind(Enum):
    """What a string argument of an action is. ``TEXT`` and ``ACTED`` are said in its annotation,
    ``Annotated[str, ArgKind.ACTED]``; the other two follow from its type."""

    ID = "id"
    """An identifier of a fixed shape: a string with a pattern."""
    CHOICE = "choice"
    """One of a closed list written in the type, a ``Literal``."""
    TEXT = "text"
    """Text that people see. It has a ``max_length`` and the free-text mark."""
    ACTED = "acted"
    """Text that an app acts on (a tag, a category, a label). It has a ``max_length`` and no
    mark."""


class Confirmer(Enum):
    MODEL = "model"
    PERSON = "person"


_TIER_RANK: Final[Mapping[Tier, int]] = MappingProxyType(
    {Tier.READ: 0, Tier.LOCAL: 1, Tier.EXTERNAL: 2, Tier.INDEXER: 3, Tier.DESTRUCTIVE: 4}
)
_CLASS_RANK: Final[Mapping[ActionClass, int]] = MappingProxyType(
    {
        ActionClass.LOCAL: 1,
        ActionClass.EXTERNAL: 2,
        ActionClass.INDEXER: 3,
        ActionClass.DESTRUCTIVE: 4,
    }
)
_MODEL_CLASSES: Final = (ActionClass.LOCAL, ActionClass.EXTERNAL, ActionClass.INDEXER)


def allows(tier: object, action_class: object) -> bool:
    """Whether a caller of ``tier`` may use an action of ``action_class``. False for anything
    that is not exactly a :class:`Tier` and an :class:`ActionClass`."""
    if not isinstance(tier, Tier) or not isinstance(action_class, ActionClass):
        return False
    return _TIER_RANK[tier] >= _CLASS_RANK[action_class]


def default_confirmer(action_class: object) -> Confirmer:
    """Who confirms an action of this class where its spec does not say: the model for the three
    classes that destroy nothing, and a person for anything else."""
    if action_class in _MODEL_CLASSES:
        return Confirmer.MODEL
    return Confirmer.PERSON

"""The names of the containers this process has listed, in memory only and never written anywhere:
what lets ``stack_timeline`` name a container that a later look no longer finds (#623). A snapshot
keeps keyed codes alone, so after a restart such a container is counted and not named.

A name is held as the app gave it, and is masked when it is shown, by the rules of that moment.
Names are dropped, and not taken up, for an instance that is gone or switched off, and for every
instance while snapshots are switched off (:func:`keep`)."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterable
from typing import Final

# Per instance, the names listed longest ago go first; so do the instances.
MAX_NAMES: Final = 1000
MAX_INSTANCES: Final = 16

_NAMES: Final[OrderedDict[str, OrderedDict[str, None]]] = OrderedDict()


# The instances names are held for; None until a configuration has said.
_KEPT: Final[list[frozenset[str] | None]] = [None]


def keep(instances: Iterable[str]) -> None:
    kept = frozenset(instances)
    _KEPT[0] = kept
    for gone in _NAMES.keys() - kept:
        del _NAMES[gone]


def remember(instance: str, names: Iterable[str]) -> None:
    if _KEPT[0] is not None and instance not in _KEPT[0]:
        return
    held = _NAMES.setdefault(instance, OrderedDict())
    _NAMES.move_to_end(instance)
    for name in names:
        held[name] = None
        held.move_to_end(name)
        if len(held) > MAX_NAMES:
            held.popitem(last=False)
    while len(_NAMES) > MAX_INSTANCES:
        _NAMES.popitem(last=False)


def names(instance: str) -> tuple[str, ...]:
    return tuple(_NAMES.get(instance, ()))


def clear() -> None:
    _NAMES.clear()
    _KEPT[0] = None

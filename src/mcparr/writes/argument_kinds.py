"""The kind of each string argument of an action (:class:`~mcparr.writes.classes.ArgKind`), read
from the input model's annotations.

The registry of actions and the guard on what a change may contain both ask :func:`kind_of`, so
an argument the registry takes is one the guard can judge.
"""

from __future__ import annotations

import types
from collections.abc import Iterator, Sequence
from enum import Enum
from typing import Annotated, Literal, Union, get_args, get_origin

from pydantic import BaseModel
from pydantic.fields import FieldInfo

from mcparr.writes.classes import ArgKind

# The kinds an annotation says. The others follow from the type: see ``_string``.
DECLARED_KINDS = (ArgKind.TEXT, ArgKind.ACTED)


def _flat(metadata: Sequence[object]) -> Iterator[object]:
    for item in metadata:
        if isinstance(item, FieldInfo):
            yield from _flat(item.metadata)
        else:
            yield item


def _string(metadata: Sequence[object], *, listed: bool) -> ArgKind | None:
    """The kind of one string type: ``listed`` if its values are written in the type."""
    items = tuple(_flat(metadata))
    said = [item for item in items if isinstance(item, ArgKind)]
    if not said:
        if listed:
            return ArgKind.CHOICE
        pattern = any(getattr(item, "pattern", None) is not None for item in items)
        return ArgKind.ID if pattern else None
    bounded = any(getattr(item, "max_length", None) is not None for item in items)
    if len(said) > 1 or listed or said[0] not in DECLARED_KINDS or not bounded:
        return None
    return said[0]


def _strings(annotation: object, metadata: Sequence[object]) -> Iterator[ArgKind | None]:
    """The kind of each string an annotation allows, every option and element judged on its own,
    with the metadata around it. Nothing for an option that cannot hold a string."""
    origin = get_origin(annotation)
    if origin is Annotated:
        around = [*metadata, *annotation.__metadata__]  # type: ignore[attr-defined]
        yield from _strings(get_args(annotation)[0], around)
    elif origin in (Union, types.UnionType):
        for option in get_args(annotation):
            yield from _strings(option, metadata)
    elif origin in (list, tuple):
        # A list's own constraints count its items: only its kind is said of each.
        said = [item for item in _flat(metadata) if isinstance(item, ArgKind)]
        for option in get_args(annotation):
            if option is not Ellipsis:
                yield from _strings(option, said)
    elif origin is Literal or (isinstance(annotation, type) and issubclass(annotation, Enum)):
        values: tuple[object, ...] = (
            get_args(annotation) if origin is Literal else tuple(annotation)  # type: ignore[arg-type]
        )
        if any(isinstance(v.value if isinstance(v, Enum) else v, str) for v in values):
            yield _string(metadata, listed=True)
    elif isinstance(annotation, type) and issubclass(annotation, BaseModel):
        # An object of a list: the strings of its own fields.
        for info in annotation.model_fields.values():
            yield from _strings(info.annotation, info.metadata)
    elif isinstance(annotation, type) and issubclass(annotation, str):
        yield _string(metadata, listed=False)
    elif not (isinstance(annotation, type) and issubclass(annotation, (int, float, type(None)))):
        yield None  # a type this cannot read may hold any string


def kind_of(model: type[BaseModel], name: str) -> ArgKind | None:
    """The kind of the strings of ``model``'s argument ``name``; None where it cannot be told,
    where its options differ, or where it takes no string at all."""
    info = model.model_fields[name]
    kinds = set(_strings(info.annotation, info.metadata))
    return next(iter(kinds)) if len(kinds) == 1 else None

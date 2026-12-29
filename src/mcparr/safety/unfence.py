"""Handing a name from one answer to the next tool (#505).

MCParr writes text from an app as ``<<untrusted:SERVICE.FIELD>>text<</>>`` with ``&``, ``<`` and
``>`` escaped (``fence.py``). An assistant that passes such a title or file name to the next tool
must find what it names, so a free-text argument has each whole fence removed and the three
escapes undone, once, as the reverse of what the fence writes. It is done where the arguments are
validated, for every tool. An argument with a fixed set of values, or a format, is validated as it
came. Where a whole fence was removed, the result is validated as if it had been typed, with the
same pattern and lengths. Where only escapes were undone, a pattern must take both the text as it
came and the result, so that never lets through what the pattern refused. Lengths are checked on the
result.

What the fence did that cannot be undone, and so is left as it came:

- line breaks and other whitespace controls became a space, and other control, format and
  invisible characters were removed: the original is not known;
- text cut to its length ends with the truncation marker, and what was cut is gone. The marker is
  left in: text that merely ends like it cannot be told from a cut one;
- a held credential, address or name inside the text is a ``[REDACTED...]`` word, which stays as
  it is: unmasking is never done.

A person who really types ``&amp;``, ``&lt;`` or ``&gt;`` gets ``&``, ``<`` or ``>``: a search for
that text in a log is broadened, not changed in kind, and a search only reads. To search for the
text ``&amp;`` as it stands in an app, type what MCParr shows for it, ``&amp;amp;``.
"""

from __future__ import annotations

import functools
import re
from typing import Any, Final

from pydantic import BaseModel

_LABEL: Final = r"[a-z][a-z0-9_]*"
# One whole fence: the opening mark, its text (escaped, so it holds no mark), the closing mark.
# The text holds no ``<``, so the match stops at the first one: an opening mark with no closing
# mark costs the text up to the next ``<``, never up to the end of the value.
_FENCE: Final = re.compile(rf"<<untrusted:{_LABEL}(?:\.{_LABEL})+>>([^<]*)<</>>")
# A name copied from an answer is far shorter than this (the fence cuts text to a few hundred
# characters, and escaping makes it at most five times as long), so a longer value is left as it
# came and never read.
MAX_UNFENCED: Final = 16384
_ESCAPES: Final = re.compile(r"&(amp|lt|gt);")
_UNESCAPED: Final = {"amp": "&", "lt": "<", "gt": ">"}
_FIXED: Final = frozenset({"enum", "const", "format"})


def unfence(value: str) -> str:
    """``value`` without whole fence marks, and with ``&amp;``, ``&lt;`` and ``&gt;`` undone once
    (``&amp;lt;`` is ``&lt;``, not ``<``)."""
    if len(value) > MAX_UNFENCED or ("&" not in value and "<<" not in value):
        return value
    inner = _FENCE.sub(lambda found: found.group(1), value)
    return _ESCAPES.sub(lambda found: _UNESCAPED[found.group(1)], inner)


def unfence_name(value: str) -> str:
    """:func:`unfence` for a name an action acts on: a fence is taken off only where ``value`` is
    exactly one whole fence. A value with a mark anywhere else stays as it was typed, since what
    it names cannot be told."""
    if len(value) > MAX_UNFENCED:
        return value
    whole = _FENCE.fullmatch(value)
    if whole is None and ("<<untrusted:" in value or "<</>>" in value):
        return value
    inner = value if whole is None else whole.group(1)
    return _ESCAPES.sub(lambda found: _UNESCAPED[found.group(1)], inner)


@functools.cache
def _schema(model: type[BaseModel]) -> dict[str, Any]:
    return model.model_json_schema()


def _resolve(schema: dict[str, Any], defs: dict[str, Any]) -> dict[str, Any]:
    ref = schema.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/$defs/"):
        found = defs.get(ref.removeprefix("#/$defs/"))
        return found if isinstance(found, dict) else {"enum": []}
    return schema


def _branches(schema: dict[str, Any], defs: dict[str, Any]) -> list[dict[str, Any]]:
    schema = _resolve(schema, defs)
    options = schema.get("anyOf") or schema.get("oneOf")
    if isinstance(options, list):
        return [
            b for option in options if isinstance(option, dict) for b in _branches(option, defs)
        ]
    return [schema]


def _patterns(schema: dict[str, Any], defs: dict[str, Any]) -> list[str] | None:
    """The patterns a string for ``schema`` must match, or None if it may not be unfenced: no
    branch takes a string, or one has a fixed set of values or a format. The registry requires
    every string argument to have a pattern or the free-text mark."""
    strings = [b for b in _branches(schema, defs) if b.get("type") == "string" or "enum" in b]
    if not strings or any(b.get("type") != "string" or _FIXED.intersection(b) for b in strings):
        return None
    return [b["pattern"] for b in strings if isinstance(b.get("pattern"), str)]


def _unfenced(value: str, schema: dict[str, Any], defs: dict[str, Any]) -> str:
    patterns = _patterns(schema, defs)
    if patterns is None:
        return value
    result = unfence(value)
    if result == value or not patterns:
        return result
    if _FENCE.search(value):
        # A whole fence was removed: the original, with its marks, could never match a name, and
        # the result is checked by the model just as if it had been typed.
        return result
    # A pattern must take the argument as it came and the result alike: what it refused is never
    # let through by unfencing, and what it took is not turned away.
    try:
        both = all(re.search(p, value) and re.search(p, result) for p in patterns)
    except re.error:
        return value
    return result if both else value


def _walk(value: Any, schema: dict[str, Any], defs: dict[str, Any]) -> Any:
    if isinstance(value, str):
        return _unfenced(value, schema, defs)
    if isinstance(value, list):
        for branch in _branches(schema, defs):
            items = branch.get("items")
            if branch.get("type") == "array" and isinstance(items, dict):
                return [_walk(item, items, defs) for item in value]
    return value


def unfence_arguments(model: type[BaseModel], arguments: dict[str, Any]) -> dict[str, Any]:
    """``arguments`` of a call to a tool whose input is ``model``, with each free-text string
    unfenced. Everything else, and a name the model does not have, is passed on as it is."""
    schema = _schema(model)
    properties = schema.get("properties", {})
    defs = schema.get("$defs", {})
    return {
        name: _walk(value, properties[name], defs)
        if isinstance(properties.get(name), dict)
        else value
        for name, value in arguments.items()
    }

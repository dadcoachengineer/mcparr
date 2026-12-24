"""Keeping an answer short enough for a client (#532).

A client takes an answer only up to a size: Claude Code writes a result of more than 50,000
characters to a file that the assistant cannot open, and one of more than 25,000 tokens too (see
``docs/PRD.md``). A tool's list is cut from its end until the answer fits, here, once for every
tool: a tool with a list names it in ``items_field`` and has nothing more to do.

What is cut is said, in the text and in the fields: ``returned`` and ``truncated`` are right, the
totals are the app's, and where the tool pages, the place to read on from is right too (the
``offset`` to ask with, or ``next_offset``). A cursor that an app gave for the whole page does not
lead on from a shorter one, so it is dropped and the text says to ask again with a smaller
``limit``: nothing is skipped in silence.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final

from pydantic import BaseModel

from mcparr.tools.registry import ToolOutput

# What an answer may take, in characters, of the text block and of the structured content alike.
# Claude Code saves a result of more than 50,000 characters of text to a file that the assistant
# cannot open (code.claude.com/docs/en/mcp, "MCP output limits and warnings"). This is under that,
# with room for the line a cut adds and a marker that is longer than its number.
MAX_RESULT_BYTES: Final = 40_000
# What a tool that keeps the lines of a log, a report or a feed in a field of one answer (not in a
# list the cut can shorten) may spend on them, in bytes of JSON: the rest of the answer takes the
# room that is left below :data:`MAX_RESULT_BYTES`.
LINES_BUDGET: Final = 24 * 1024

# Arguments that say how much, or where, and are not a way to narrow a list.
_PAGING: Final = frozenset({"instance", "limit", "offset", "cursor"})


@dataclass(frozen=True)
class Fitted:
    """A list result cut to fit: the result, its structured content, how many items it keeps, and
    the line of text that says what was left out."""

    output: ToolOutput
    structured: dict[str, Any]
    count: int
    note: str


def _list_field(output: ToolOutput) -> str | None:
    """The field to cut: a list result's items, else the list of objects that takes most of a
    result that names none, so that a tool that forgets to name its list is still kept short."""
    if output.items_field is not None:
        return output.items_field
    best: tuple[int, str] | None = None
    for name in type(output).model_fields:
        value = getattr(output, name)
        if not isinstance(value, list) or len(value) < 2:
            continue
        if not all(isinstance(item, BaseModel) for item in value):
            continue
        size = sum(len(item.model_dump_json()) for item in value)
        if best is None or size > best[0]:
            best = (size, name)
    return best[1] if best is not None else None


def _first(output: ToolOutput, field: str, count: int) -> ToolOutput:
    """``output`` with the first ``count`` of the list ``field``, marked as cut."""
    if output.items_field == field:
        return output.first(count)
    update: dict[str, Any] = {field: getattr(output, field)[:count]}
    fields = type(output).model_fields
    if "returned" in fields:
        update["returned"] = count
    if "truncated" in fields:
        update["truncated"] = True
    return output.model_copy(update=update)


def cut_note(original: ToolOutput, shorter: ToolOutput, arguments: BaseModel, field: str) -> str:
    """What was left out of ``original`` to make ``shorter`` and how to ask for it."""
    kept = len(getattr(shorter, field))
    left = len(getattr(original, field)) - kept
    if field == original.items_field:
        what = "item" if left == 1 else "items"
    else:
        what = f"of the {field.replace('_', ' ')}"
    said = f"{left} more {what} left out to keep the answer short enough for a client."
    asked = type(arguments).model_fields
    resume = getattr(shorter, "next_offset", None)
    if isinstance(resume, int):
        return f"{said} Ask with offset={resume} to read on."
    if "next_offset" in type(shorter).model_fields or "next_cursor" in type(shorter).model_fields:
        # The place the app gave was for the whole page, or the cut did not know one: a smaller
        # page leads on right.
        return f"{said} Ask again with the same arguments and limit={kept}: the page then leads on."
    start = getattr(shorter, "offset", None)
    if "offset" in asked and isinstance(start, int):
        return f"{said} Ask with offset={start + kept} to read on."
    narrow = [n for n in asked if n not in _PAGING]
    parts = []
    if "limit" in asked:
        parts.append(f"ask for fewer with limit (at most {kept} fit)")
    if narrow:
        parts.append("narrow it with " + ", ".join(f"`{n}`" for n in narrow))
    return f"{said} To see them, " + " or ".join(parts or ["ask a narrower question"]) + "."


def fit(
    output: ToolOutput,
    arguments: BaseModel,
    measure: Callable[[ToolOutput, dict[str, Any], str], int],
    limit: int,
) -> Fitted | None:
    """``output`` cut from the end of its list to the most items for which ``measure`` of the
    result, its structured content and its note is within ``limit``.

    None if ``output`` has no list to cut, or if not even its first item fits.
    """
    field = _list_field(output)
    if field is None:
        return None
    best: Fitted | None = None
    low, high = 1, len(getattr(output, field)) - 1
    while low <= high:
        count = (low + high) // 2
        shorter = _first(output, field, count)
        structured = shorter.model_dump(mode="json")
        note = cut_note(output, shorter, arguments, field)
        if measure(shorter, structured, note) <= limit:
            best, low = Fitted(shorter, structured, count, note), count + 1
        else:
            high = count - 1
    return best

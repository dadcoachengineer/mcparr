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

from mcparr.tools.registry import ToolInput, ToolOutput

# What an answer may take, in characters, of the text block and of the structured content alike.
# Claude Code saves a result of more than 50,000 characters of text to a file that the assistant
# cannot open (code.claude.com/docs/en/mcp, "MCP output limits and warnings"). This is under that,
# with room for the line a cut adds and a marker that is longer than its number.
MAX_RESULT_BYTES: Final = 40_000
# What a tool that keeps the lines of a log, a report or a feed in a field of one answer (not in a
# list the cut can shorten) may spend on them, in bytes of JSON: the rest of the answer takes the
# room that is left below :data:`MAX_RESULT_BYTES`.
LINES_BUDGET: Final = 24 * 1024


@dataclass(frozen=True)
class Fitted:
    """A list result cut to fit: the result, its structured content, how many items it keeps, and
    the line of text that says what is not shown."""

    output: ToolOutput
    structured: dict[str, Any]
    count: int
    note: str


def _list_field(output: ToolOutput) -> str | None:
    """The field to cut: a list result's items, the list a result names for it, else the list of
    objects that takes most of a result that names none, so that a tool that forgets to name its
    list is still kept short."""
    named = output.items_field or output.cut_field
    if named is not None:
        return named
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
    """``output`` with ``count`` of the list ``field`` left, marked as cut."""
    if field in (output.items_field, output.cut_field):
        return output.first(count)
    update: dict[str, Any] = {field: getattr(output, field)[:count]}
    fields = type(output).model_fields
    if "returned" in fields:
        update["returned"] = count
    if "truncated" in fields:
        update["truncated"] = True
    shorter = output.model_copy(update=update)
    shorter._uncut = output.whole()
    return shorter


def _noted(output: ToolOutput, said: str) -> ToolOutput:
    """``output`` with the sentence of a cut first in ``notes``, before its own."""
    return output.model_copy(update={"notes": [said, *output.own_notes()]})


def unused_narrows(arguments: ToolInput) -> tuple[str, ...]:
    """The arguments that narrow the tool's list and that the call has not used: one that is set
    (to anything but its default) is no advice."""
    fields = type(arguments).model_fields
    return tuple(
        name
        for name in type(arguments).narrows
        if getattr(arguments, name, fields[name].default) == fields[name].default
    )


def cut_note(original: ToolOutput, shorter: ToolOutput, arguments: ToolInput, field: str) -> str:
    """What is not shown of ``original`` to make ``shorter``, and what the tool really offers to
    get at it, said in one way for every tool:

    - where the tool reads on (``offset``, ``next_offset``, a cursor), how;
    - else the arguments the tool names as narrowing its list, and the call has not set already;
    - else that the rest cannot be shown here.
    """
    kept = len(getattr(shorter, field))
    left = len(getattr(original, field)) - kept
    if original.newest_last:
        what = f"older {field.replace('_', ' ')}"
    elif field == original.items_field:
        what = "item" if left == 1 else "items"
    else:
        what = f"of the {field.replace('_', ' ')}"
    said = f"{left} more {what} not shown to keep the answer short enough for a client."
    if original.newest_last:
        said = said.replace(f"{left} more older", f"{left} older")
    arguments_type = type(arguments)
    resume = getattr(shorter, "next_offset", None)
    if arguments_type.pages_by == "offset":
        if isinstance(resume, int):
            return f"{said} Ask with offset={resume} to read on."
        if "next_offset" in type(shorter).model_fields:
            # The cut did not know the place: a smaller page leads on right.
            again = f"Ask again with the same arguments and limit={kept}"
            return f"{said} {again}: the answer then says where to read on."
        start = getattr(arguments, "offset", 0)
        return f"{said} Ask with offset={start + kept} to read on."
    if arguments_type.pages_by == "cursor":
        # What the app gave was for the whole page: a shorter page has its own.
        again = f"Ask again with the same arguments and limit={kept}"
        return f"{said} {again}: the next_cursor then leads on."
    if unused := unused_narrows(arguments):
        names = ", ".join(f"`{name}`" for name in unused)
        return f"{said} To get at them, narrow the question with {names}."
    return f"{said} The rest cannot be shown here."


def read_on_note(output: ToolOutput, arguments: ToolInput) -> str | None:
    """How to get the next page of an answer that the caller's own ``limit`` ended, said once for
    every tool that reads on (#580): ``offset=N`` for the tools that page by offset, the
    ``next_cursor`` for those that page by cursor.

    None for a tool that does not read on, for the last page and a page past the end, for a tool
    whose own sentence (or text) names the same offset already, and where the tool cannot say what
    comes next (its ``next_offset`` is not a number). A page cut to fit a client has the sentence
    of :func:`cut_note` instead, which names the offset after what is really shown.
    """
    fields = type(output).model_fields
    if type(arguments).pages_by == "cursor":
        return (
            "Pass its next_cursor as cursor to read on."
            if getattr(output, "next_cursor", None)
            else None
        )
    if type(arguments).pages_by != "offset":
        return None
    if "next_offset" in fields:
        resume = getattr(output, "next_offset", None)
        if not isinstance(resume, int):
            return None
    elif getattr(output, "truncated", False) is True:
        shown = getattr(output, "returned", None)
        if not isinstance(shown, int):
            return None
        resume = getattr(arguments, "offset", 0) + shown
    else:
        return None
    named = f"offset={resume}"
    if any(named in said for said in (*output.own_notes(), output.text())):
        return None
    sentence = f"Ask with {named} to read on"
    return f"{sentence}; the next page may be empty." if output.read_on_unsure() else f"{sentence}."


def fit(
    output: ToolOutput,
    arguments: ToolInput,
    measure: Callable[[ToolOutput, dict[str, Any], str], int],
    limit: int,
) -> Fitted | None:
    """``output`` made to fit ``limit`` by ``measure`` of the result, its structured content and
    its note: first with less in each item (``squeeze``), then with its list cut from the end (the
    start, for a log) to the most items that fit.

    None if ``output`` has no list to cut, or if not even its first item fits.
    """
    field = _list_field(output)
    if field is None:
        return None
    step = 1
    base, base_note = output, ""
    while (squeezed := output.squeeze(step)) is not None:
        smaller, said = squeezed
        smaller = _noted(smaller, said)
        structured = smaller.model_dump(mode="json")
        if measure(smaller, structured, said) <= limit:
            return Fitted(smaller, structured, len(getattr(smaller, field)), said)
        base, base_note = smaller, said
        step += 1
    best: Fitted | None = None
    low, high = 1, len(getattr(base, field)) - 1
    while low <= high:
        count = (low + high) // 2
        shorter = _first(base, field, count)
        note = " ".join(
            part for part in (base_note, cut_note(base, shorter, arguments, field)) if part
        )
        shorter = _noted(shorter, note)
        structured = shorter.model_dump(mode="json")
        if measure(shorter, structured, note) <= limit:
            best, low = Fitted(shorter, structured, count, note), count + 1
        else:
            high = count - 1
    return best


def too_large(output: ToolOutput, arguments: ToolInput) -> str:
    """Why a result that :func:`fit` could not shorten is refused, in words that say what to do:
    one item alone over the limit, or nothing to cut."""
    if _list_field(output) is None:
        said = "the result is too large and has no list to cut"
    else:
        said = (
            "the result is too large: even its first item is over the "
            f"{MAX_RESULT_BYTES:,} characters a client takes"
        )
    if narrows := unused_narrows(arguments):
        return f"{said}; narrow the question with " + ", ".join(f"`{name}`" for name in narrows)
    return said

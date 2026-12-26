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

from mcparr.tools.registry import ToolInput, ToolOutput, offset_top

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


def hold_back(output: ToolOutput, arguments: ToolInput) -> tuple[ToolOutput, str | None]:
    """``output`` without a ``next_offset`` that the tool would refuse as an ``offset``, and the
    sentence that says so, for every tool that pages by offset, with the field or without it: the
    next page is never named as one to ask for, and the limit is said as a limit (the arrs and
    Tautulli a million, Docker's 2,000 lines, qBittorrent's 20,000 log messages)."""
    following = output.next_start(arguments)
    top = offset_top(arguments)
    if top is None or following is None or following <= top:
        return output, None
    said = (
        f"The next page would start at offset {following}, but offset takes {top} at most, "
        "so it cannot be read on from here."
    )
    if narrows := unused_narrows(arguments):
        said += " Narrow the question with " + ", ".join(f"`{name}`" for name in narrows) + "."
    held = (
        output.model_copy(update={"next_offset": None})
        if "next_offset" in type(output).model_fields
        else output
    )
    return held, said


def unused_narrows(arguments: ToolInput) -> tuple[str, ...]:
    """The arguments that narrow the tool's list and that the call has not used: one that is set
    (to anything but its default) is no advice."""
    fields = type(arguments).model_fields
    return tuple(
        name
        for name in type(arguments).narrows
        if getattr(arguments, name, fields[name].default) == fields[name].default
    )


def _following(original: ToolOutput, arguments: ToolInput, kept: int) -> tuple[int, bool] | None:
    """How many rows follow the last one a cut leaves, in all and not only on this page, and
    whether that is only what ``offset`` can reach; None unless the tool says that it counts the
    rows ``offset`` counts (:attr:`ToolOutput.counts_offset_rows`), and knows how many there are
    (:meth:`ToolOutput.offset_rows_total`)."""
    if not type(original).counts_offset_rows or type(arguments).pages_by != "offset":
        return None
    total = original.offset_rows_total()
    if total is None:
        return None
    start = getattr(arguments, "offset", 0)
    if not isinstance(start, int):
        return None
    reach = original.reach(arguments)
    capped = reach is not None and reach < total
    end = min(total, reach) if reach is not None else total
    return max(end - start - kept, 0), capped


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
    # What follows the page too, where the total says: the page's own rows are only the part of
    # it that the caller's ``limit`` asked for (#585).
    following = _following(original, arguments, kept)
    if following is not None and following[0] > left:
        more, capped = following
        said += (
            f" {more} more can be read with `offset`." if capped else f" {more} more follow in all."
        )
    arguments_type = type(arguments)
    if arguments_type.pages_by == "offset":
        resume = shorter.resume_offset(arguments)
        if resume is not None:
            return f"{said} Ask with offset={resume} to read on."
        unknown = "next_offset" in type(shorter).model_fields and shorter.next_offset is None  # type: ignore[attr-defined]
        if unknown:
            # The cut did not know the place: a smaller page leads on right.
            again = f"Ask again with the same arguments and limit={kept}"
            return f"{said} {again}: the answer then says where to read on."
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

    It words what :meth:`ToolOutput.resume_offset` says, so a page cut for size
    (:func:`cut_note`) and a page ended by ``limit`` cannot disagree, and it is None where that
    is: the last page, a page past the end, a rest that ``offset`` cannot reach. No sentence of a
    tool names an offset of its own, so none is said twice.
    """
    pages_by = type(arguments).pages_by
    if pages_by == "cursor":
        if not getattr(output, "next_cursor", None):
            return None
        sentence = "Pass its next_cursor as cursor to read on"
        full = getattr(output, "returned", 0) >= getattr(arguments, "limit", 1)
        return f"{sentence}; the next page may be empty." if full else f"{sentence}."
    if pages_by != "offset":
        return None
    resume = output.resume_offset(arguments)
    if resume is None:
        return None
    sentence = f"Ask with offset={resume} to read on"
    return f"{sentence}; {output.unsure_words()}." if output.read_on_unsure() else f"{sentence}."


def page_note(output: ToolOutput, arguments: ToolInput) -> str | None:
    """The one sentence a page may need beside its rows: how to read on, or that it is past the
    end of its list (#599). At most one of the two is true."""
    return read_on_note(output, arguments) or output.past_end_note(arguments)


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
        shorter, limit_said = hold_back(_first(base, field, count), arguments)
        note = " ".join(
            part
            for part in (base_note, cut_note(base, shorter, arguments, field), limit_said)
            if part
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

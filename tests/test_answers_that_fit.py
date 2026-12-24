"""Answers that fit a client (#532): every tool that has a list is cut from the end of it, in one
place, until the answer is within the size, and says what is left and how to ask for it."""

from __future__ import annotations

import types as pytypes
import typing
from enum import Enum
from typing import Any, get_args, get_origin

import pytest
from pydantic import BaseModel

from mcparr.kinds import KINDS
from mcparr.kinds.mediabrowser import History, Play
from mcparr.kinds.tracearr import CursorPage
from mcparr.service import MAX_RESULT_BYTES, _answer_size, build_registry
from mcparr.tools.fit import _first, cut_note, fit
from mcparr.tools.registry import ToolItem, ToolOutput
from mcparr.tools.stack import StackSources

STRING = "x" * 150


def sample(annotation: Any, items: int, name: str = "") -> Any:
    """A value of ``annotation`` that is as long as the kinds' fields are, built without the
    model's checks: every string is 150 characters, every list ``items`` long."""
    if isinstance(annotation, typing.TypeAliasType):
        return sample(annotation.__value__, items, name)
    origin = get_origin(annotation)
    if origin is typing.Annotated:
        return sample(get_args(annotation)[0], items, name)
    if origin in (typing.Union, pytypes.UnionType):
        options = [a for a in get_args(annotation) if a is not type(None)]
        return sample(options[0], items, name) if options else None
    if origin is typing.Literal:
        return get_args(annotation)[0]
    if origin is list:
        return [sample(get_args(annotation)[0], 2) for _ in range(items)]
    if origin is dict:
        return {}
    if origin is tuple:
        return tuple(sample(a, 2) for a in get_args(annotation))
    if isinstance(annotation, type):
        if issubclass(annotation, Enum):
            return next(iter(annotation))
        if issubclass(annotation, bool):
            return False
        if issubclass(annotation, int):
            return 1
        if issubclass(annotation, float):
            return 1.0
        if issubclass(annotation, str):
            return "2026-01-01T00:00:00+00:00" if "change" in name else STRING
        if issubclass(annotation, BaseModel):
            return annotation.model_construct(
                **{n: sample(f.annotation, 2, n) for n, f in annotation.model_fields.items()}
            )
    raise AssertionError(f"no sample for {annotation!r}")


def lists_of(model: type[ToolOutput]) -> list[str]:
    return [
        name
        for name, field in model.model_fields.items()
        if get_origin(field.annotation) is list
        and isinstance(get_args(field.annotation)[0], type)
        and issubclass(get_args(field.annotation)[0], ToolItem)
    ]


def specs() -> dict[str, Any]:
    sources = StackSources(instances=tuple, kinds=KINDS, messages=list)
    return dict(build_registry(KINDS, sources).tools)


def too_big(model: type[ToolOutput], field: str) -> ToolOutput:
    """An answer of ``model`` whose list ``field`` is long enough to be three times over the
    limit, though no one item is."""
    base = {n: sample(f.annotation, 2, n) for n, f in model.model_fields.items()}
    one = model.model_construct(**{**base, field: base[field][:1]})
    each = max(
        1,
        len(one.model_dump_json())
        - len(model.model_construct(**{**base, field: []}).model_dump_json()),
    )
    count = min(5000, 3 * MAX_RESULT_BYTES // each + 2)
    item = base[field][0]
    return model.model_construct(**{**base, field: [item] * count})


LISTED = sorted(name for name, spec in specs().items() if lists_of(spec.output_model))


def test_every_tool_with_a_list_is_covered() -> None:
    # A new kind with a list is tested without being added here.
    assert len(LISTED) > 90


@pytest.mark.parametrize("name", LISTED)
def test_the_largest_answer_of_a_tool_with_a_list_stays_under_the_size(name: str) -> None:
    spec = specs()[name]
    model = spec.output_model
    field = model.items_field or max(
        lists_of(model), key=lambda n: len(getattr(too_big(model, n), n))
    )
    output = too_big(model, field)
    arguments = spec.input_model.model_construct()
    structured = output.model_dump(mode="json")
    assert _answer_size(output, structured, None) > MAX_RESULT_BYTES
    fitted = fit(output, arguments, _answer_size, MAX_RESULT_BYTES)
    assert fitted is not None, f"{name}: not even one item fits"
    assert _answer_size(fitted.output, fitted.structured, fitted.note) <= MAX_RESULT_BYTES
    kept = getattr(fitted.output, field)
    full = getattr(output, field)
    assert 0 < len(kept) < len(full)
    left = len(full) - len(kept)
    assert f"{left} more " in fitted.note
    fields = model.model_fields
    if "returned" in fields:
        assert fitted.structured["returned"] == len(kept)
    if "truncated" in fields:
        assert fitted.structured["truncated"] is True
    if "total" in fields:
        assert fitted.structured["total"] == output.model_dump(mode="json")["total"]
    # The most that fit: one item more, with its own note, is over.
    bigger = _first(output, field, fitted.count + 1)
    note = cut_note(output, bigger, arguments, field)
    assert _answer_size(bigger, bigger.model_dump(mode="json"), note) > MAX_RESULT_BYTES


def test_a_result_with_no_list_to_cut_is_not_cut() -> None:
    class Plain(ToolOutput):
        text_: str = "x"

        def text(self) -> str:
            return "x"

    spec = specs()["sonarr_status"]
    assert fit(Plain(), spec.input_model.model_construct(), _answer_size, 10) is None


# --- where to read on ---------------------------------------------------------------------------


def with_(output: ToolOutput, **update: Any) -> Any:
    return output.model_copy(update=update)


def test_a_tool_that_pages_by_offset_says_which_offset_reads_on() -> None:
    spec = specs()["sonarr_history"]
    full = too_big(spec.output_model, "items")
    full = with_(full, offset=200)
    got = fit(full, spec.input_model.model_construct(), _answer_size, MAX_RESULT_BYTES)
    assert got is not None
    assert f"Ask with offset={200 + got.count} to read on." in got.note
    assert got.structured["offset"] == 200
    assert got.structured["returned"] == got.count


def test_a_tool_without_pages_says_how_to_narrow_it() -> None:
    spec = specs()["qbittorrent_torrents"]
    got = fit(
        too_big(spec.output_model, "items"),
        spec.input_model.model_construct(),
        _answer_size,
        MAX_RESULT_BYTES,
    )
    assert got is not None
    assert "ask for fewer with limit" in got.note
    assert "narrow it with" in got.note


def test_a_cursor_that_leads_past_what_was_cut_is_never_given() -> None:
    spec = specs()["tracearr_history"]
    full = with_(too_big(spec.output_model, "items"), next_cursor="abc", truncated=True)
    assert isinstance(full, CursorPage)
    got = fit(full, spec.input_model.model_construct(), _answer_size, MAX_RESULT_BYTES)
    assert got is not None
    assert got.structured["next_cursor"] is None
    assert got.structured["truncated"] is True
    # The page read again, shorter, has its own cursor that leads on from its end: no row is lost.
    assert f"limit={got.count}" in got.note
    assert "same arguments" in got.note


def play(index: int | None) -> Play:
    return Play(date=None, user=None, media_type=None, item=None, index=index)


def history(places: list[int | None], next_offset: int | None) -> History:
    return History.model_construct(
        instance="main",
        total=len(places),
        returned=len(places),
        truncated=False,
        scanned=1,
        oldest_entry=None,
        next_offset=next_offset,
        log_days=None,
        names_unread=0,
        items=[play(i) for i in places],
    )


def test_the_log_is_read_on_from_the_oldest_play_that_was_left_out() -> None:
    cut = history([30, 31, 40, 25], next_offset=50).first(2)
    assert cut.next_offset == 25  # the oldest of those cut (40 and 25), not 50
    assert history([30, 31, 40, 25], next_offset=20).first(2).next_offset == 20
    assert history([30, 31, 40, 25], next_offset=None).first(3).next_offset == 25


def test_a_play_that_does_not_know_its_place_gives_no_place_to_read_on_from() -> None:
    assert history([30, 31, None], next_offset=50).first(2).next_offset is None
    spec = specs()["jellyfin_history"]
    cut = history([30, 31, None], next_offset=50).first(2)
    note = cut_note(history([30, 31, None], 50), cut, spec.input_model.model_construct(), "items")
    assert "Ask again with the same arguments and limit=2" in note


def test_the_note_reads_on_from_the_place_given() -> None:
    spec = specs()["jellyfin_history"]
    full = history([30, 31, 40, 25], next_offset=50)
    cut = full.first(2)
    note = cut_note(full, cut, spec.input_model.model_construct(), "items")
    assert note.startswith("2 more items left out")
    assert "Ask with offset=25 to read on." in note

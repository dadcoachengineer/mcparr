"""Answers that fit a client (#532): every tool that has a list is cut from the end of it, in one
place, until the answer is within the size, and says what is left and how to ask for it."""

from __future__ import annotations

import collections.abc
import json
import re
import types as pytypes
import typing
from enum import Enum
from pathlib import Path
from typing import Any, cast, get_args, get_origin

import httpx
import mcp_types as types
import pytest
import yaml
from mcp import Client
from pydantic import BaseModel

from mcparr.cli import tool_names
from mcparr.db import Database
from mcparr.health import Health
from mcparr.kinds import KINDS
from mcparr.kinds.docker import LogLine, Logs
from mcparr.kinds.mediabrowser import History, Play
from mcparr.kinds.tracearr import CursorPage
from mcparr.runtime import load_runtime
from mcparr.service import (
    KINDS_LINE_ROOM,
    MAX_RESULT_BYTES,
    McpService,
    _answer_size,
    build_registry,
)
from mcparr.tools.fit import _first, _noted, cut_note, fit
from mcparr.tools.registry import ToolContext, ToolItem, ToolOutput, UnknownInstance, result_text
from mcparr.tools.stack import (
    HealthInput,
    Incomplete,
    InstanceHealth,
    Reported,
    ReportedItem,
    StackHealth,
    StackSources,
    stack_health_tool,
)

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


def _element(annotation: Any) -> Any:
    """What a list field holds, seen through ``Annotated``, ``X | None`` and a type alias."""
    if isinstance(annotation, typing.TypeAliasType):
        return _element(annotation.__value__)
    origin = get_origin(annotation)
    if origin is typing.Annotated:
        return _element(get_args(annotation)[0])
    if origin in (typing.Union, pytypes.UnionType):
        options = [a for a in get_args(annotation) if a is not type(None)]
        return _element(options[0]) if len(options) == 1 else None
    if origin in (list, tuple, collections.abc.Sequence):
        return get_args(annotation)[0] if get_args(annotation) else None
    return None


def nested_lists_of(model: type[BaseModel], seen: frozenset[type] = frozenset()) -> list[str]:
    """Where a list sits inside a sub-model of an answer, as a path (``last_sync.problems``): the
    lists that ``lists_of`` does not see because they are not a field of the answer itself."""
    found: list[str] = []
    for name, field in model.model_fields.items():
        inner = _element(field.annotation) or field.annotation
        for candidate in _models_in(inner):
            if candidate in seen:
                continue
            for path in lists_of(candidate) + nested_lists_of(candidate, seen | {candidate}):
                found.append(f"{name}.{path}")
    return found


def _models_in(annotation: Any) -> list[type[BaseModel]]:
    """The models an annotation names, through ``X | None`` and ``Annotated``."""
    if isinstance(annotation, type):
        return [annotation] if issubclass(annotation, BaseModel) else []
    if isinstance(annotation, typing.TypeAliasType):
        return _models_in(annotation.__value__)
    out: list[type[BaseModel]] = []
    for arg in get_args(annotation):
        out.extend(_models_in(arg))
    return out


def lists_of(model: type[ToolOutput]) -> list[str]:
    """Every field of an answer that holds a list, of whatever, however it is annotated: a list of
    a ``ToolItem``, of any other model (a result that is a row of its own), of text or of numbers,
    also under ``Annotated`` or ``X | None``. ``notes`` is what a cut writes, so it is no list of
    the answer's. Seven tools were missed (#586) because only a list of ``ToolItem`` counted."""
    found: list[str] = []
    for name, field in model.model_fields.items():
        if name == "notes":
            continue
        if _element(field.annotation) is not None:
            found.append(name)
    return found


def cut_list(model: type[ToolOutput]) -> str:
    """The field the server cuts: the one the result names, else the list of records (models)
    that takes most, as ``mcparr.tools.fit`` picks it, else any list. A tool whose only list is of
    text and names none is not cut at all, and fails the tests that follow."""
    named = model.items_field or model.cut_field
    if named is not None:
        return named
    every = lists_of(model)
    records = [
        n
        for n in every
        if isinstance(_element(model.model_fields[n].annotation), type)
        and issubclass(_element(model.model_fields[n].annotation), BaseModel)
    ]
    return max(records or every, key=lambda n: len(getattr(too_big(model, n), n)))


def specs() -> dict[str, Any]:
    sources = StackSources(instances=tuple, kinds=KINDS, messages=list)
    return dict(build_registry(KINDS, sources).tools)


def too_big(model: type[ToolOutput], field: str) -> ToolOutput:
    """An answer of ``model`` whose list ``field`` is long enough to be three times over the
    limit, though no one item is."""
    # ``notes`` is what a cut writes, never a field of an answer that fits.
    base = {n: sample(f.annotation, 2, n) for n, f in model.model_fields.items() if n != "notes"}
    # What a tool says it did not read stays true to the list: all of it was read.
    base.update({n: v for n, v in {"read_rows": None, "unread": 0}.items() if n in base})
    one = model.model_construct(**{**base, field: base[field][:1]})
    each = max(
        1,
        len(one.model_dump_json())
        - len(model.model_construct(**{**base, field: []}).model_dump_json()),
    )
    count = min(5000, 3 * MAX_RESULT_BYTES // each + 2)
    item = base[field][0]
    counted = {"total": count} if isinstance(base.get("total"), int) else {}
    return model.model_construct(**{**base, field: [item] * count, **counted})


LISTED = sorted(name for name, spec in specs().items() if lists_of(spec.output_model))


def test_every_tool_with_a_list_is_covered() -> None:
    # A new kind with a list is tested without being added here.
    assert len(LISTED) > 90


def test_no_tool_with_a_list_is_missed_whatever_its_list_holds() -> None:
    """#586: seven tools were not seen, as their lists held models that were no ``ToolItem`` or
    text. The yardstick is the plain look at each field's annotation, apart from ``lists_of``."""
    seen = {
        name
        for name, spec in specs().items()
        for field_name, field in spec.output_model.model_fields.items()
        if field_name != "notes" and "list[" in repr(field.annotation)
    }
    assert seen == set(LISTED), sorted(seen ^ set(LISTED))
    for name in (
        "seerr_requests",
        "maintainerr_collections",
        "maintainerr_pending",
        "deluge_categories",
        "nzbget_categories",
        "sabnzbd_categories",
        "transmission_categories",
    ):
        assert name in LISTED, name


def test_lists_of_sees_a_list_however_it_is_annotated() -> None:
    class Row(ToolOutput):
        x: int = 1

    class Wrapped(ToolOutput):
        a: typing.Annotated[list[Row], "x"]
        b: list[str] | None
        c: list[int]
        d: int

    class Plain(ToolOutput):
        d: int

    assert lists_of(Wrapped) == ["a", "b", "c"]
    assert lists_of(Plain) == []

    class Shaped(ToolOutput):
        a: tuple[Row, ...]
        b: collections.abc.Sequence[str]

    assert lists_of(Shaped) == ["a", "b"]

    class Inner(ToolOutput):
        rows: list[Row]

    class Holder(ToolOutput):
        run: Inner | None

    assert lists_of(Holder) == []
    assert nested_lists_of(Holder) == ["run.rows"]


@pytest.mark.parametrize("name", LISTED)
def test_the_largest_answer_of_a_tool_with_a_list_stays_under_the_size(name: str) -> None:
    spec = specs()[name]
    model = spec.output_model
    field = cut_list(model)
    output = too_big(model, field)
    arguments = spec.input_model.model_construct()
    structured = output.model_dump(mode="json")
    assert _answer_size(output, structured, None) > MAX_RESULT_BYTES
    fitted = fit(output, arguments, _answer_size, MAX_RESULT_BYTES)
    assert fitted is not None, f"{name}: not even one item fits"
    assert _answer_size(fitted.output, fitted.structured, fitted.note) <= MAX_RESULT_BYTES
    # The sentence of the note stands in the structured part too (#566), and was measured there.
    assert fitted.structured["notes"][0] == fitted.note, name
    assert "notes" not in structured, name
    assert len(json.dumps(fitted.structured)) <= MAX_RESULT_BYTES, name
    kept = getattr(fitted.output, field)
    full = getattr(output, field)
    if len(kept) == len(full):
        assert "shortened" in fitted.note  # shortened inside each item, none dropped
        assert fitted.structured["notes"][0] == fitted.note
        return
    assert 0 < len(kept) < len(full)
    left = len(full) - len(kept)
    assert re.search(rf"{left} (more|older) ", fitted.note), fitted.note
    fields = model.model_fields
    if "returned" in fields:
        assert fitted.structured["returned"] == len(kept)
    if "truncated" in fields:
        assert fitted.structured["truncated"] is True
    if "total" in fields:
        assert fitted.structured["total"] == output.model_dump(mode="json")["total"]
    follow_the_sentence(spec, fitted.note, len(kept))
    if model.squeeze is not ToolOutput.squeeze:
        return
    # The most that fit: one item more, with its own note, is over.
    bigger = _first(output, field, fitted.count + 1)
    note = cut_note(output, bigger, arguments, field)
    bigger = _noted(bigger, note)
    assert _answer_size(bigger, bigger.model_dump(mode="json"), note) > MAX_RESULT_BYTES


@pytest.mark.parametrize("name", LISTED)
def test_the_sentence_in_the_structured_part_holds_only_mcparrs_own_words(name: str) -> None:
    """Text from an app, or an argument's value, never gets into ``notes``: they are MCParr's own
    sentences, so nothing in them needs hiding, and a held value in an argument or in an item
    cannot be in them."""
    spec = specs()[name]
    model = spec.output_model
    field = cut_list(model)
    output = too_big(model, field)
    given = {
        n: "SECRETARGUMENTVALUE"
        for n, f in spec.input_model.model_fields.items()
        if f.annotation in (str, str | None)
    }
    arguments = spec.input_model.model_construct(**given)
    fitted = fit(output, arguments, _answer_size, MAX_RESULT_BYTES)
    assert fitted is not None
    said = fitted.structured["notes"][0]
    assert "xxxxxxxxxx" not in said  # the sample's text of every item
    assert "SECRETARGUMENTVALUE" not in said
    assert len(said) < 400, said


def follow_the_sentence(spec: Any, note: str, kept: int) -> None:
    """What the note promises is something the tool has: no more and no less."""
    inputs = spec.input_model
    asked = set(inputs.model_fields)
    if "Ask with offset=" in note:
        assert inputs.pages_by == "offset", spec.name
        assert "offset" in asked, spec.name
    elif "Ask again with the same arguments and limit=" in note:
        assert inputs.pages_by is not None, spec.name
        assert "limit" in asked, spec.name
        assert f"limit={kept}" in note
    elif "narrow the question with" in note:
        assert inputs.pages_by is None, spec.name
        assert inputs.narrows, spec.name
        for name in inputs.narrows:
            assert name in asked, (spec.name, name)
            assert f"`{name}`" in note, (spec.name, name)
    else:
        assert note.endswith("The rest cannot be shown here."), (spec.name, note)
        assert inputs.pages_by is None, spec.name
        assert not inputs.narrows, spec.name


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
    arguments = spec.input_model.model_construct(offset=200)
    got = fit(full, arguments, _answer_size, MAX_RESULT_BYTES)
    assert got is not None
    assert f"Ask with offset={200 + got.count} to read on." in got.note


def test_a_tool_that_pages_by_a_place_in_a_log_gives_that_place() -> None:
    spec = specs()["emby_history"]
    full = history([30, 31, 40, 25], next_offset=50)
    cut = full.first(2)
    note = cut_note(full, cut, spec.input_model.model_construct(offset=10), "items")
    assert note == (
        "2 more items not shown to keep the answer short enough for a client. "
        "Ask with offset=25 to read on."
    )


def test_a_tool_with_filters_names_them_and_one_without_says_it_cannot() -> None:
    spec = specs()["tdarr_failed"]
    got = fit(
        too_big(spec.output_model, "files"),
        spec.input_model.model_construct(),
        _answer_size,
        MAX_RESULT_BYTES,
    )
    assert got is not None
    assert got.note.endswith("To get at them, narrow the question with `check`.")
    # Never advice for what the call has set already: `check` is used, so nothing is left to say.
    used = spec.input_model.model_construct(check="stuck")
    again = fit(too_big(spec.output_model, "files"), used, _answer_size, MAX_RESULT_BYTES)
    assert again is not None
    assert again.note.endswith("The rest cannot be shown here.")
    assert "narrow" not in again.note
    # A list with no way on and no filter: sabnzbd_categories. If it ever reads on, use another.
    spec = specs()["sabnzbd_categories"]
    got = fit(
        too_big(spec.output_model, "categories"),
        spec.input_model.model_construct(),
        _answer_size,
        MAX_RESULT_BYTES,
    )
    assert got is not None
    assert got.note.endswith("The rest cannot be shown here.")
    assert "limit" not in got.note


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
    return Play(date=None, user=None, person=None, media_type=None, item=None, index=index)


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
    assert note.startswith("2 more items not shown")
    assert "Ask with offset=25 to read on." in note


# --- a log keeps its newest lines -------------------------------------------------------------


def log_line(n: int) -> LogLine:
    return LogLine.model_construct(
        time=f"2026-12-16T10:{n // 60:02d}:{n % 60:02d}Z",
        stream="stdout",
        text=f"{n:04d}" + "x" * 190,
    )


def test_a_log_is_cut_from_its_old_end_and_says_so() -> None:
    spec = specs()["docker_logs"]
    base = {n: sample(f.annotation, 2, n) for n, f in Logs.model_fields.items()}
    full = Logs.model_construct(
        **{**base, "lines": [log_line(n) for n in range(600)], "truncated": False, "offset": 0}
    )
    got = fit(full, spec.input_model.model_construct(), _answer_size, MAX_RESULT_BYTES)
    assert got is not None
    lines = got.structured["lines"]
    assert 0 < len(lines) < 600
    # The newest are kept, in order, to the very last one.
    assert [ln["text"][:4] for ln in lines] == [f"{n:04d}" for n in range(600 - len(lines), 600)]
    assert got.structured["truncated"] is True
    assert got.note.startswith(f"{600 - len(lines)} older lines not shown ")
    assert f"Ask with offset={len(lines)} to read on." in got.note
    assert got.structured["next_offset"] == len(lines)


# --- numbers describe the whole list, not what is left of it ------------------------------------


def instance(n: int, warnings: int, state: str = "ok") -> InstanceHealth:
    items = [
        ReportedItem(level="warning", source="check", message=f"{n}-{i} " + "w" * 180)
        for i in range(min(warnings, 5))
    ]
    reported = Reported(
        read=True, warnings=warnings, items=items, more=max(0, warnings - 5), see="sonarr_status"
    )
    return InstanceHealth(instance=f"s{n:02d}", kind="sonarr", state=state, reported=reported)  # type: ignore[arg-type]


def stack(instances: list[InstanceHealth]) -> StackHealth:
    return StackHealth(mcparr_version="1.0", instances=instances, messages=[])


def test_the_first_line_of_stack_health_counts_every_instance() -> None:
    health = stack([instance(n, 5) for n in range(30)] + [instance(30 + n, 0) for n in range(10)])
    got = fit(health, HealthInput(), _answer_size, 12_000)
    assert got is not None
    assert isinstance(got.output, StackHealth)
    assert (
        got.output.text()
        .splitlines()[0]
        .startswith("10 of 40 instances healthy; 30 ok but reporting")
    )


def test_stack_health_shortens_what_is_inside_before_it_leaves_an_instance_out() -> None:
    health = stack([instance(n, 5) for n in range(30)])
    full = _answer_size(health, health.model_dump(mode="json"), None)
    got = fit(health, HealthInput(), _answer_size, full - 5_000)
    assert got is not None
    assert isinstance(got.output, StackHealth)
    assert len(got.output.instances) == 30
    assert got.output.not_shown_with_problem == []
    assert got.output.not_shown_well == []
    assert "shortened to at most 3 each" in got.note
    shown = got.output.instances[0].reported
    assert shown is not None
    assert (len(shown.items), shown.more, shown.warnings) == (3, 2, 5)


def test_an_instance_with_a_problem_is_never_the_one_left_out() -> None:
    well = [instance(n, 0) for n in range(40)]
    sick = [instance(100 + n, 5, "error") for n in range(4)]
    health = stack([*well[:20], *sick[:2], *well[20:], *sick[2:]])
    got = fit(health, HealthInput(), _answer_size, 9_000)
    assert got is not None
    assert isinstance(got.output, StackHealth)
    shown = {i.instance for i in got.output.instances}
    assert {i.instance for i in sick} <= shown
    assert got.output.not_shown_with_problem == []
    assert set(got.output.not_shown_well) == {
        f"sonarr {i.instance}" for i in well if i.instance not in shown
    }
    assert got.output.not_shown_well
    assert "not shown, well: sonarr s" in got.output.text()
    assert got.output.text().splitlines()[0].startswith("40 of 44 instances healthy")


def test_more_instances_with_a_problem_than_fit_are_named_apart_and_lead_to_their_tools() -> None:
    down = [instance(n, 0, "unreachable") for n in range(200)]
    well = [instance(300 + n, 0) for n in range(5)]
    health = stack([*well, *down])
    got = fit(health, HealthInput(), _answer_size, 40_000)
    assert got is not None
    out = got.output
    assert isinstance(out, StackHealth)
    shown = {i.instance for i in out.instances}
    assert shown.isdisjoint({i.instance for i in well})  # the well ones went first
    assert sorted(out.not_shown_well) == sorted(f"sonarr {i.instance}" for i in well)
    assert len(out.not_shown_with_problem) == 200 - len(out.instances)
    assert out.not_shown_with_problem
    assert set(out.not_shown_with_problem) == {
        f"sonarr {i.instance}" for i in down if i.instance not in shown
    }
    text = out.text()
    assert "not shown, with a problem: sonarr s" in text
    assert text.index("not shown, with a problem") < text.index("not shown, well")
    assert "narrow the question with `instance`, `kind`" in got.note
    assert "cannot be shown here" not in got.note
    assert text.splitlines()[0].startswith("5 of 205 instances healthy")


def test_an_instance_that_is_not_set_up_is_kept_before_one_that_is_well() -> None:
    gap = instance(1, 0)
    gap = gap.model_copy(
        update={
            "incomplete": [Incomplete(tool="docker_logs", option="log_containers", message="m")]
        }
    )
    well = [instance(10 + n, 0) for n in range(60)]
    got = fit(stack([*well[:30], gap, *well[30:]]), HealthInput(), _answer_size, 7_000)
    assert got is not None
    assert isinstance(got.output, StackHealth)
    assert "s01" in {i.instance for i in got.output.instances}
    assert got.output.not_shown_well


def test_the_warnings_are_shortened_one_step_at_a_time_to_none() -> None:
    health = stack([instance(n, 5) for n in range(30)])
    sizes = {}
    for step in (1, 2, 3):
        smaller, said = health.squeeze(step)  # type: ignore[misc]
        smaller = smaller.model_copy(update={"notes": [said]})  # as fit writes it
        sizes[step] = _answer_size(smaller, smaller.model_dump(mode="json"), said)
        shown = smaller.instances[0].reported
        assert shown is not None
        assert (len(shown.items), shown.more) == (
            {1: 3, 2: 1, 3: 0}[step],
            5 - {1: 3, 2: 1, 3: 0}[step],
        )
    assert sizes[1] > sizes[2] > sizes[3]
    assert health.squeeze(4) is None
    # Just room for the last step: nothing is dropped, and each app's warnings are gone.
    got = fit(health, HealthInput(), _answer_size, sizes[3])
    assert got is not None
    assert isinstance(got.output, StackHealth)
    assert len(got.output.instances) == 30
    assert "shortened to none each" in got.note
    assert got.output.instances[0].reported is not None
    assert got.output.instances[0].reported.items == []
    assert got.output.instances[0].reported.warnings == 5


def test_the_counts_of_other_lists_are_of_the_whole_list() -> None:
    from mcparr.kinds.prowlarr import Indexer, Indexers

    def indexer(n: int) -> Indexer:
        failure = "2026-12-16T10:00:00Z" if n % 2 == 0 else None
        return Indexer(
            id=n,
            name=f"idx{n:03d}" + "x" * 150,
            protocol="torrent",
            privacy="public",
            enabled=True,
            priority=25,
            disabled_until=None,
            most_recent_failure=failure,
            initial_failure=failure,
        )

    full = Indexers(
        instance="main",
        total=400,
        returned=400,
        truncated=False,
        items=[indexer(n) for n in range(400)],
    )
    spec = specs()["prowlarr_indexers"]
    got = fit(full, spec.input_model.model_construct(), _answer_size, MAX_RESULT_BYTES)
    assert got is not None
    assert got.count < 400
    assert got.output.whole() is full
    assert got.output.text().splitlines()[0] == "prowlarr main: 400 indexers, 200 with failures"


# --- the three numbers that make the limit hold -------------------------------------------------

# Claude Code's limit for a text result (code.claude.com/docs/en/mcp), in characters.
CLAUDE_CODE_TEXT_LIMIT = 50_000


def test_the_limit_is_under_what_claude_code_takes_with_room_for_what_is_added() -> None:
    from mcparr.masking_policy import ValueKind
    from mcparr.service import KINDS_LINE_ROOM

    assert MAX_RESULT_BYTES <= 40_000
    longest_line = "Kinds shown: " + ", ".join(sorted(k.value for k in ValueKind)) + "\n"
    assert len(longest_line) <= KINDS_LINE_ROOM
    # The most that can be added to a measured answer is under what is left of the client's limit.
    assert MAX_RESULT_BYTES + KINDS_LINE_ROOM <= CLAUDE_CODE_TEXT_LIMIT


class Short(ToolItem):
    n: int = 1


class Wide(ToolOutput):
    """Items that are short as JSON and long as text: the text block takes the room."""

    items_field = "items"

    total: int
    returned: int
    truncated: bool
    items: list[Short]

    def text(self) -> str:
        return "\n".join("t" * 300 for _ in self.items)


def test_the_text_block_counts_as_much_as_the_content() -> None:
    items = [Short() for _ in range(2000)]
    output = Wide(total=2000, returned=2000, truncated=False, items=items)
    spec = specs()["sonarr_queue"]
    got = fit(output, spec.input_model.model_construct(), _answer_size, MAX_RESULT_BYTES)
    assert got is not None
    text = result_text(got.output, got.structured, got.note)
    # What the text holds is over the limit if only the content were counted (2,000 x 12 bytes).
    assert len(text) <= MAX_RESULT_BYTES
    assert len(text) > MAX_RESULT_BYTES - 1000
    assert got.count < 300


def test_the_content_counts_as_much_as_the_text_block_where_it_is_the_larger() -> None:
    # Each of these is one character in the text and six in the content (a JSON escape).
    class Snow(Short):
        s: str = "\u2603" * 20

    class Escaped(Wide):
        items: list[Snow]  # type: ignore[assignment]

        def text(self) -> str:
            return "x"

    output = Escaped(total=900, returned=900, truncated=False, items=[Snow() for _ in range(900)])
    spec = specs()["sonarr_queue"]
    got = fit(output, spec.input_model.model_construct(), _answer_size, MAX_RESULT_BYTES)
    assert got is not None
    assert len(json.dumps(got.structured)) <= MAX_RESULT_BYTES
    assert len(json.dumps(got.structured)) > MAX_RESULT_BYTES - 500


def test_a_line_that_names_the_kinds_fits_in_what_is_left() -> None:
    from mcparr.service import KINDS_LINE_ROOM

    output = Wide(total=2000, returned=2000, truncated=False, items=[Short() for _ in range(2000)])
    spec = specs()["sonarr_queue"]
    got = fit(output, spec.input_model.model_construct(), _answer_size, MAX_RESULT_BYTES)
    assert got is not None
    text = result_text(got.output, got.structured, got.note)
    assert len(text) + KINDS_LINE_ROOM <= CLAUDE_CODE_TEXT_LIMIT
    assert len(text) + KINDS_LINE_ROOM >= MAX_RESULT_BYTES - 400


# --- the sentence leads to the row that is not shown ----------------------------------------------

pytestmark = pytest.mark.anyio


def serve_history(tmp_path: Path, rows: int, unreadable: int = 0) -> McpService:
    """A Radarr whose history has ``rows`` long records, newest first, paged as Radarr pages."""
    from test_kind_radarr import HISTORY

    template = HISTORY["records"][0]

    def record(n: int) -> dict[str, Any]:
        return {**template, "sourceTitle": f"{n:03d}" + "y" * 380, "downloadId": f"fake-id-{n:04d}"}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/api/v3/history":
            return httpx.Response(404)
        page, size = int(request.url.params["page"]), int(request.url.params["pageSize"])
        records: list[Any] = [record(n) for n in range((page - 1) * size, min(page * size, rows))]
        if page == 1:
            records.extend(["not a record"] * unreadable)
        return httpx.Response(200, json={**HISTORY, "totalRecords": rows, "records": records})

    config = {
        "instances": [
            {
                "kind": "radarr",
                "name": "films",
                "url": "http://192.0.2.10:7878",
                "credential": {"api_key": {"env": "ARR_KEY"}},
            }
        ]
    }
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    runtime = load_runtime(
        tmp_path,
        kinds={k: v.schema for k, v in KINDS.items()},
        tools=tool_names(KINDS),
        env={"ARR_KEY": "fake-api-key-0000"},
        create_credentials=True,
    )
    db = Database(tmp_path / "mcparr.db")
    db.confirm_binding("env:ARR_KEY", "http://192.0.2.10:7878")
    return McpService(
        runtime=runtime,
        kinds=KINDS,
        db=db,
        health=Health(),
        transport=httpx.MockTransport(handler),
    )


async def ask(service: McpService, arguments: dict[str, Any]) -> types.CallToolResult:
    async with Client(
        service.server, mode="legacy", client_info=types.Implementation(name="t", version="1")
    ) as client:
        return await client.call_tool("radarr_history", arguments)


def numbers(result: types.CallToolResult) -> list[int]:
    assert result.structured_content is not None
    return [
        int(re.search(r">>(\d{3})y", json.dumps(item["release"])).group(1))  # type: ignore[union-attr]
        for item in result.structured_content["items"]
    ]


async def test_the_offset_the_note_names_reads_on_from_the_first_row_left_out(
    tmp_path: Path,
) -> None:
    service = serve_history(tmp_path, 250)
    first = await ask(service, {"limit": 100})
    assert not first.is_error
    got = numbers(first)
    assert got == list(range(len(got)))
    assert 0 < len(got) < 100
    text = first.content[0].text  # type: ignore[union-attr]
    assert f"Ask with offset={len(got)} to read on." in text
    assert first.structured_content is not None
    assert first.structured_content["total"] == 250
    # Following the sentence, again and again, reads every row once, in order.
    seen = list(got)
    while len(seen) < 250:
        page = await ask(service, {"limit": 100, "offset": len(seen)})
        assert not page.is_error
        more = numbers(page)
        assert more[0] == len(seen)  # no row lost, none twice
        seen.extend(more)
    assert seen == list(range(250))


async def test_rows_that_cannot_be_read_and_a_list_too_long_are_both_said_and_both_right(
    tmp_path: Path,
) -> None:
    service = serve_history(tmp_path, 250, unreadable=3)
    got = await ask(service, {"limit": 100})
    assert not got.is_error
    shown = numbers(got)
    assert 0 < len(shown) < 100  # the list was cut
    structured = got.structured_content
    assert structured is not None
    assert structured["left_out"] == 3  # the rows that could not be read, counted once
    assert structured["total"] == 250  # the app's own total is not contradicted
    assert structured["truncated"] is True
    text = got.content[0].text  # type: ignore[union-attr]
    assert text.startswith("Left out: 3 rows of the app's answer could not be read")
    assert f"{100 - len(shown)} more items not shown" in text  # what the cut hid is not a row
    assert f"Ask with offset={len(shown)} to read on." in text
    assert len(text) <= MAX_RESULT_BYTES + KINDS_LINE_ROOM


async def test_the_structured_part_alone_leads_to_every_row(tmp_path: Path) -> None:
    service = serve_history(tmp_path, 250)
    seen: list[int] = []
    asked = 0
    while len(seen) < 250:
        page = await ask(service, {"limit": 100, "offset": len(seen)})
        assert not page.is_error
        structured = page.structured_content
        assert structured is not None
        got = numbers(page)
        assert got[0] == len(seen)  # no row lost, none twice
        seen.extend(got)
        asked += 1
        assert len(json.dumps(structured)) <= MAX_RESULT_BYTES
        assert len(page.content[0].text) <= MAX_RESULT_BYTES + KINDS_LINE_ROOM  # type: ignore[union-attr]
        if len(seen) < 250:
            # Only the structured part is read: the sentence is there, and its offset is the next.
            match = re.search(r"Ask with offset=(\d+) to read on", structured["notes"][0])
            assert match is not None, structured.get("notes")
            assert int(match.group(1)) == len(seen)
        else:
            assert "notes" not in structured  # the last page was not cut
    assert asked > 2


async def test_an_answer_that_fits_has_no_sentence_about_what_is_not_shown(tmp_path: Path) -> None:
    got = await ask(serve_history(tmp_path, 5), {"limit": 5})
    assert got.structured_content is not None
    assert "notes" not in got.structured_content


async def test_asking_again_with_the_instance_shows_one_that_was_left_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcparr.config import Instance
    from mcparr.tools import stack as stack_module

    configured = [
        Instance(kind="sonarr", name=f"s{n:02d}", url="http://192.0.2.1") for n in range(200)
    ]

    async def probed(_: Any, found: Instance, __: Any) -> InstanceHealth:
        return instance(int(found.name[1:]), 0, "unreachable")

    monkeypatch.setattr(stack_module, "_probe", probed)
    sources = StackSources(
        instances=lambda: configured, kinds=KINDS, messages=list, installed_version=lambda: None
    )
    spec = stack_health_tool(sources)
    context = cast(ToolContext, object())
    full = await spec.run(context, HealthInput())
    got = fit(full, HealthInput(), _answer_size, 40_000)
    assert got is not None
    assert isinstance(got.output, StackHealth)
    assert "narrow the question with `instance`, `kind`" in got.note
    left = got.output.not_shown_with_problem
    assert left
    kind, name = left[-1].split(" ")  # the sentence names the instance, and the argument is it
    again = await spec.run(context, HealthInput(instance=name))
    assert isinstance(again, StackHealth)
    assert [(i.kind, i.instance) for i in again.instances] == [(kind, name)]
    by_kind = await spec.run(context, HealthInput(kind="sonarr"))
    assert isinstance(by_kind, StackHealth)
    assert len(by_kind.instances) == 200
    with pytest.raises(UnknownInstance, match="no enabled instance named"):
        await spec.run(context, HealthInput(instance="nope"))
    with pytest.raises(UnknownInstance, match="no enabled instance of the kind"):
        await spec.run(context, HealthInput(kind="radarr"))


async def test_a_narrowed_stack_health_says_what_it_covers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcparr.config import Instance
    from mcparr.tools import stack as stack_module

    configured = [
        *(Instance(kind="sonarr", name=f"s{n:02d}", url="http://192.0.2.1") for n in range(20)),
        *(Instance(kind="radarr", name=f"r{n:02d}", url="http://192.0.2.2") for n in range(4)),
    ]

    async def probed(_: Any, found: Instance, __: Any) -> InstanceHealth:
        made = instance(int(found.name[1:]), 0, "unreachable")
        return made.model_copy(update={"instance": found.name, "kind": found.kind})

    monkeypatch.setattr(stack_module, "_probe", probed)
    sources = StackSources(
        instances=lambda: configured, kinds=KINDS, messages=list, installed_version=lambda: None
    )
    spec = stack_health_tool(sources)
    context = cast(ToolContext, object())

    whole = await spec.run(context, HealthInput())
    assert isinstance(whole, StackHealth)
    assert (whole.only, whole.not_checked) == (None, 0)
    assert "asked for" not in whole.text()
    assert "weren't checked" not in whole.text()

    one = await spec.run(context, HealthInput(instance="s03"))
    assert isinstance(one, StackHealth)
    assert (one.only, one.not_checked) == ("instance s03", 23)
    assert one.text().splitlines()[0] == (
        "Only instance s03 was asked for: 0 of 1 instances healthy; 0 health messages. "
        "The other 23 weren't checked."
    )

    radarr = await spec.run(context, HealthInput(kind="radarr"))
    assert isinstance(radarr, StackHealth)
    assert (radarr.only, radarr.not_checked) == ("kind radarr", 20)
    assert radarr.text().splitlines()[0].startswith("Only kind radarr was asked for: 0 of 4 ")
    assert radarr.text().splitlines()[0].endswith("The other 20 weren't checked.")

    sonarr = await spec.run(context, HealthInput(kind="sonarr", instance="s05"))
    assert isinstance(sonarr, StackHealth)
    assert sonarr.only == "instance s05 (kind sonarr)"

    with pytest.raises(UnknownInstance, match="'s05' is not a radarr instance"):
        await spec.run(context, HealthInput(instance="s05", kind="radarr"))

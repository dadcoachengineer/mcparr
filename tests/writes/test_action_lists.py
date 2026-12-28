"""An action's argument can be a list: of bounded whole numbers, or of texts an app acts on, from
1 to at most 25 of them. Nothing else in a list is taken, an item given twice is refused before
anything is read, and the guard finds a held value split over the items."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Annotated, Any, Literal

import pytest
from pydantic import Field, ValidationError

from mcparr.outbound.rules import BodyKind
from mcparr.safety.redact import HeldSecrets
from mcparr.tools.registry import (
    FREE_TEXT,
    ActionRegistry,
    RegistryError,
    check_input_schema,
)
from mcparr.writes.actions.sonarr import SET_MONITORED, SetMonitoredInput
from mcparr.writes.classes import ArgKind
from mcparr.writes.guard import GuardRefused, check_arguments
from mcparr.writes.spec import ExpectedRequest
from mcparr.writes.wrules import Names, WriteRule
from writes.action_fixtures import FlagInput, action
from writes.preview_rig import ARGUMENTS, KEY, Rig, said

pytestmark = pytest.mark.anyio

RULES = {"fakearr": frozenset({"item"})}
Number = Annotated[int, Field(ge=1, le=999)]
Name = Annotated[str, ArgKind.ACTED, Field(max_length=40)]
BOUNDS = Field(min_length=1, max_length=25)


def made(annotation: Any, field: Any = BOUNDS) -> Any:
    namespace = {"__annotations__": {"values": annotation}}
    if field is not None:
        namespace["values"] = field
    return type("Made", (FlagInput,), namespace)


def build(annotation: Any, field: Any = BOUNDS) -> ActionRegistry:
    spec = action(input_model=made(annotation, field))
    return ActionRegistry.build([spec], RULES, frozenset())


@pytest.mark.parametrize(
    ("annotation", "item"),
    [
        (list[Number], {"type": "integer", "minimum": 1, "maximum": 999}),
        (list[Name], {"type": "string", "maxLength": 40}),
    ],
)
def test_a_bounded_list_is_taken_and_its_bounds_are_published(
    annotation: Any, item: dict[str, Any]
) -> None:
    spec = build(annotation).actions["fakearr_set_flag"]
    published = spec.input_schema["properties"]["values"]
    assert (published["type"], published["items"]) == ("array", item)
    assert (published["minItems"], published["maxItems"]) == (1, 25)


def test_a_list_can_be_left_out_where_it_keeps_its_bounds() -> None:
    spec = build(list[Number] | None, Field(default=None, min_length=1, max_length=5))
    options = spec.actions["fakearr_set_flag"].input_schema["properties"]["values"]["anyOf"]
    assert [o.get("maxItems") for o in options] == [5, None]
    build(Annotated[list[Number], BOUNDS] | None, None)


@pytest.mark.parametrize(
    ("annotation", "field"),
    [
        (list[Number], None),
        (list[Number], Field(max_length=25)),
        (list[Number], Field(min_length=1)),
        (list[Number], Field(min_length=0, max_length=25)),
        (list[Number], Field(min_length=1, max_length=26)),
        (list[Number] | None, Field(default=None)),
        (list[int], BOUNDS),
        (list[Annotated[int, Field(ge=1)]], BOUNDS),
        (list[str], BOUNDS),
        (list[Annotated[str, Field(max_length=8)]], BOUNDS),
        (list[Annotated[str, Field(max_length=8, pattern="^a")]], BOUNDS),
        (list[Annotated[str, ArgKind.ACTED]], BOUNDS),
        (list[Annotated[str, ArgKind.ACTED, Field(max_length=999)]], BOUNDS),
        (list[Annotated[str, ArgKind.TEXT, Field(max_length=8)]], BOUNDS),
        (list[Literal["a", "b"]], BOUNDS),
        (list[bool], BOUNDS),
        (list[float], BOUNDS),
        (list[Number | None], BOUNDS),
        (list[Number | Name], BOUNDS),
        (list[list[Number]], BOUNDS),
        (list, BOUNDS),
        (set[Number], BOUNDS),
        (tuple[Number, ...], BOUNDS),
        (dict[str, Number], BOUNDS),
        (Annotated[list[Name], ArgKind.ACTED], BOUNDS),
        (list[Number] | Number, BOUNDS),
        (list[Number], Field(default=[1], min_length=1, max_length=25)),
        # A constraint beside the two bounds, which could let pydantic convert what was sent.
        (list[Number], Field(min_length=1, max_length=25, strict=False)),
        (list[Number], Field(min_length=1, max_length=25, json_schema_extra={FREE_TEXT: True})),
    ],
)
def test_no_other_list_is_taken(annotation: Any, field: Any) -> None:
    with pytest.raises(RegistryError):
        build(annotation, field)


@pytest.mark.parametrize(
    "bounds",
    [
        {},
        {"minItems": 1},
        {"maxItems": 25},
        {"minItems": 0, "maxItems": 25},
        {"minItems": 1, "maxItems": 26},
    ],
)
def test_the_published_schema_itself_is_held_to_the_bounds(bounds: dict[str, int]) -> None:
    schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "values": {"type": "array", "items": {"type": "integer", "minimum": 1, "maximum": 9}}
        },
    }
    schema["properties"]["values"].update(bounds)  # type: ignore[index]
    with pytest.raises(RegistryError):
        check_input_schema("fakearr_set_flag", schema, allowed=frozenset(), lists=True)
    schema["properties"]["values"].update({"minItems": 1, "maxItems": 25})  # type: ignore[index]
    check_input_schema("fakearr_set_flag", schema, allowed=frozenset(), lists=True)


def test_a_read_tool_still_takes_no_list() -> None:
    schema = made(list[Number]).model_json_schema()
    with pytest.raises(RegistryError):
        check_input_schema("fakearr_status", schema, allowed=frozenset())


# --- what a call may hold -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "values",
    [[], list(range(1, 27)), [True], [1, "2"], [1.0], [0], [1000], None, 3, [[1]], [None]],
)
def test_a_list_of_numbers_refuses(values: Any) -> None:
    model = made(list[Number])
    with pytest.raises(ValidationError):
        model.model_validate({"values": values})


class Many(SetMonitoredInput):
    """The shipped action's arguments and two lists."""

    numbers: Annotated[list[Number], BOUNDS] | None = None
    names: Annotated[list[Name], BOUNDS] | None = None


@pytest.mark.parametrize(
    "extra",
    [
        {"numbers": [1, 2, 1]},
        {"names": ["one", "one"]},
        {"names": ["One", "one "]},
        {"names": ["a1", "\uff41\uff11"]},  # the full-width forms of the same characters
    ],
)
async def test_an_item_that_is_there_twice_is_refused_before_anything_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: dict[str, Any]
) -> None:
    rig = Rig(tmp_path, monkeypatch, action=replace(SET_MONITORED, input_model=Many))
    async with rig.running() as c:
        result = await c.call({**ARGUMENTS, **extra})
    assert result["isError"]
    assert "an item is there twice; send each one once" in said(result)
    assert rig.sonarr.log == []


async def test_a_list_without_repeats_is_previewed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch, action=replace(SET_MONITORED, input_model=Many))
    async with rig.running() as c:
        result = await c.call({**ARGUMENTS, "numbers": [1, 2], "names": ["one", "two"]})
    assert result["structuredContent"]["status"] == "preview"


@pytest.mark.parametrize("held", [[KEY], ["fake-api-", "key-0000"], ["x", "fake-api-key", "-0000"]])
async def test_a_held_value_split_over_the_items_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held: list[str]
) -> None:
    rig = Rig(tmp_path, monkeypatch, action=replace(SET_MONITORED, input_model=Many))
    async with rig.running() as c:
        result = await c.call({**ARGUMENTS, "names": held})
    assert result["isError"]
    assert "Not allowed in" in said(result)
    assert KEY not in said(result)
    assert rig.sonarr.log == []


async def test_the_guard_judges_each_item_as_it_judges_one_text() -> None:
    model = made(list[Name])
    with pytest.raises(GuardRefused):  # a character that does not show
        await check_arguments(
            model(values=["ok", "a\u200bb"]),
            held=HeldSecrets([]),
            authorization="Bearer fake-token-0000",
        )


# --- names that a form sends as one value ---------------------------------------------------------


TAG_FORM = WriteRule(
    name="sonarr_add_tags",
    method="POST",
    path="/api/v3/tag",
    body=BodyKind.FORM,
    free_body={"tags": Names(r"[^\x00]+")},
)


@pytest.mark.parametrize(
    ("names", "held"),
    [
        (["fake", "other"], True),
        # Split over two names, which only the list before it is joined shows.
        (["fake-api-", "key-0000"], True),
        (["some", "more"], False),
    ],
)
async def test_the_guard_reads_a_form_of_names_as_it_is_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, names: list[str], held: bool
) -> None:
    """A held value with a comma in it, made only by the comma the form puts between names that
    are no argument of the call."""
    spec = replace(
        SET_MONITORED,
        write_rules=(TAG_FORM,),
        expected=lambda plan: ExpectedRequest(rule=TAG_FORM.name, body={"tags": names}),
    )
    rig = Rig(tmp_path, monkeypatch, action=spec, other_key="fake,other")
    async with rig.running() as c:
        result = await c.call()
    assert ("Not allowed in the request body" in said(result)) is held
    assert rig.sonarr.writes == []

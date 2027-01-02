"""The registry of actions, beside the registry of read tools."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import replace
from enum import Enum, Flag, IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Literal

import pytest
from fake_kinds import FAKE_SERVICE_KINDS, InstanceName, Status
from pydantic import (
    AfterValidator,
    AliasChoices,
    AliasPath,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    GetJsonSchemaHandler,
    ValidationError,
    WithJsonSchema,
    computed_field,
    field_validator,
    model_validator,
    root_validator,
    validator,
)

from mcparr.kinds import KINDS
from mcparr.kinds.common import InstanceInput
from mcparr.kinds.common import InstanceName as CommonInstance
from mcparr.safety.redact import HeldSecrets
from mcparr.service import build_action_registry
from mcparr.tools import registry
from mcparr.tools.registry import (
    FREE_TEXT,
    ActionRegistry,
    Registry,
    RegistryError,
    ToolContext,
    ToolInput,
    ToolOutput,
    ToolSpec,
)
from mcparr.writes import shipped
from mcparr.writes.argument_kinds import kind_of
from mcparr.writes.classes import ActionClass, ArgKind
from mcparr.writes.guard import GuardRefused, check_arguments
from mcparr.writes.spec import ActionSpec, ExpectedRequest, Plan
from mcparr.writes.wrules import RoundTripRule, WriteRule
from writes.action_fixtures import SET_FLAG, FlagInput, WriteRuleStub, action

RULES = {"fakearr": frozenset({"status", "item"}), "other": frozenset({"library"})}
READ_TOOLS = frozenset({"fakearr_status"})


def build(*specs: Any) -> ActionRegistry:
    return ActionRegistry.build(specs, RULES, READ_TOOLS)


def test_a_good_action_is_registered() -> None:
    assert build(action()).names == {"fakearr_set_flag"}


def test_the_shipped_actions_are_registered_only_where_writes_are_enabled() -> None:
    for kinds in (KINDS, FAKE_SERVICE_KINDS):
        on = build_action_registry(kinds, frozenset(), writes_enabled=True)
        assert on.names == {spec.name for spec in shipped.ACTIONS}
        assert len(on.names) == 21
        off = build_action_registry(kinds, frozenset(), writes_enabled=False)
        assert off.names == frozenset()


def test_the_shipped_actions_need_their_apps_request_list() -> None:
    without = {name: kind for name, kind in KINDS.items() if name != "sonarr"}
    with pytest.raises(RegistryError, match="sonarr_set_monitored: sonarr has no R1"):
        build_action_registry(without, frozenset(), writes_enabled=True)


async def read(context: ToolContext, arguments: Any) -> ToolOutput:
    raise AssertionError("not run")


def read_tool(name: str = "fakearr_status") -> ToolSpec:
    return ToolSpec(
        name=name,
        title="t",
        description="d",
        service="fakearr",
        input_model=ToolInput,
        output_model=Status,
        run=read,
        requests=("status",),
    )


def test_a_read_tool_is_not_an_action() -> None:
    with pytest.raises(RegistryError, match="only an ActionSpec"):
        build(read_tool("fakearr_other"))


def test_an_action_is_not_a_read_tool() -> None:
    # A name that the read registry's rule for names would take, so the type alone refuses it.
    with pytest.raises(RegistryError, match="only a read tool"):
        Registry.build([action(name="fakearr_flag")], RULES)  # type: ignore[list-item]


def test_a_spec_that_is_both_is_not_a_read_tool() -> None:
    class Both(ToolSpec, ActionSpec):
        pass

    good = read_tool("fakearr_flag")
    both = Both(**{n: getattr(good, n) for n, f in ToolSpec.__dataclass_fields__.items() if f.init})
    assert isinstance(both, ToolSpec)
    assert isinstance(both, ActionSpec)
    with pytest.raises(RegistryError, match="only a read tool"):
        Registry.build([both], RULES)


def test_a_subclass_of_the_spec_is_refused() -> None:
    class Unchecked(ActionSpec):
        def __post_init__(self) -> None:
            object.__setattr__(self, "input_schema", FlagInput.model_json_schema())

    good = action()
    values = {name: getattr(good, name) for name in good.__dataclass_fields__}
    del values["input_schema"]
    with pytest.raises(RegistryError, match="only an ActionSpec"):
        build(Unchecked(**values))


@pytest.mark.parametrize(
    ("changed", "why"),
    [
        ({"name": "setflag"}, "lower case"),
        ({"name": "Fakearr_set"}, "lower case"),
        ({"name": "other_set_flag"}, "starts with its service"),
        ({"name": "fakearr_set_token"}, "settings"),
        ({"name": "fakearr_status"}, "read tool has this name"),
        ({"name": "stack_set_flag", "service": "stack"}, "no R1 request list"),
        ({"plan_reads": ("library",)}, "not on the R1 list"),
        ({"plan_reads": ("set_flag",)}, "not on the R1 list"),
        ({"write_rules": (replace(SET_FLAG, name="item"),)}, "named as read rules"),
        ({"write_rules": (replace(SET_FLAG, name="library"),)}, "named as read rules"),
    ],
)
def test_a_bad_action_is_refused(changed: dict[str, Any], why: str) -> None:
    with pytest.raises(RegistryError, match=why):
        build(action(**changed))


def test_two_actions_with_one_name_are_refused() -> None:
    with pytest.raises(RegistryError, match="defined twice"):
        build(action(), action())


def model(argument: str, annotation: Any) -> type[ToolInput]:
    """``FlagInput``, which has what every action takes, and ``argument``. An ``argument`` that
    is one of those replaces it."""
    return type("Made", (FlagInput,), {"__annotations__": {argument: annotation}})


Text = Annotated[str, Field(pattern=r"^[a-z]{1,8}$", max_length=8)]


@pytest.mark.parametrize(
    "argument",
    [
        "token",
        "confirm_tokens",
        "confirmToken",
        "api_key",
        "key",
        "level",
        "password",
        "settings",
        "path",
        "file_path",
        "url",
        "command",
        "query",
        "body",
    ],
)
def test_no_other_argument_is_exempt(argument: str) -> None:
    with pytest.raises(RegistryError, match=argument):
        build(action(input_model=model(argument, Text)))


def test_an_exception_of_a_read_tool_is_none_of_an_action() -> None:
    spec = action(
        name="tdarr_file", service="tdarr", input_model=model("file_path", Text), plan_reads=()
    )
    with pytest.raises(RegistryError, match="file_path"):
        ActionRegistry.build([spec], {"tdarr": frozenset({"file"})}, frozenset())


@pytest.mark.parametrize(
    "annotation",
    [
        str,
        int,
        float,
        dict[str, str],
        list[int],
        Any,
        Annotated[str, Field(max_length=8)],
        Annotated[str, Field(pattern="^a$", max_length=1000)],
    ],
)
def test_arguments_are_typed_and_bounded(annotation: Any) -> None:
    with pytest.raises(RegistryError):
        build(action(input_model=model("value", annotation)))


class Open(BaseModel):
    instance: InstanceName


class Extra(ToolInput, extra="allow"):
    pass


class Lax(ToolInput, strict=False):
    pass


class UnderLax(Lax):
    dry_run: bool = False


def test_the_input_model_is_closed() -> None:
    with pytest.raises(RegistryError, match="is a ToolInput"):
        build(action(input_model=Open))
    for model_ in (Extra, Lax, UnderLax):
        with pytest.raises(RegistryError, match="configuration of ToolInput"):
            build(action(input_model=model_))


@pytest.mark.parametrize(
    "setting",
    [
        {"strict": False},
        {"str_to_upper": True},
        {"str_strip_whitespace": True},
        {"json_schema_extra": {"additionalProperties": False}},
        {"extra": "allow"},
    ],
)
def test_the_configuration_is_not_changed(setting: Any) -> None:
    config = ConfigDict(**setting)  # type: ignore[typeddict-item]
    with pytest.raises(RegistryError, match="configuration of ToolInput"):
        build(action(input_model=made({"value": (bool, None)}, model_config=config)))


@pytest.mark.parametrize(
    "argument",
    [
        "search",
        "Search",
        "SEARCH",
        "addOptions",
        "add_options",
        "ADD_OPTIONS",
        "searchfor",
        "searchForMovie",
        "search_for_missing_episodes",
        "SearchForCutoffUnmetEpisodes",
        "moveFiles",
        "move_files",
        "movefiles",
        "rootFolderPath",
        "root_folder_path",
        "rootfolderpath",
    ],
)
def test_no_action_takes_these_arguments(argument: str) -> None:
    with pytest.raises(RegistryError, match=f"{argument}: no action takes"):
        build(action(input_model=model(argument, Text)))


@pytest.mark.parametrize("argument", ["searched", "move", "files", "options", "root_folder"])
def test_a_name_near_a_refused_one_is_taken(argument: str) -> None:
    build(action(input_model=model(argument, Text)))


Files = Literal["keep", "delete"]


def destructive(argument: str, annotation: Any) -> ActionSpec:
    return action(cls=ActionClass.DESTRUCTIVE, input_model=model(argument, annotation))


@pytest.mark.parametrize("annotation", [Files, Files | None])
def test_delete_files_is_a_choice_on_a_destructive_action(annotation: Any) -> None:
    build(destructive("delete_files", annotation))


@pytest.mark.parametrize("annotation", [Files, Files | None])
def test_delete_files_may_default_to_none_only_where_it_takes_none(annotation: Any) -> None:
    input_model = made({"delete_files": (annotation, Field(default=None))})
    if annotation is Files:
        with pytest.raises(RegistryError, match="not a value the argument takes"):
            build(destructive_model(input_model))
    else:
        build(destructive_model(input_model))


@pytest.mark.parametrize("default", ["keep", "delete"])
def test_delete_files_is_never_chosen_for_the_caller(default: str) -> None:
    with pytest.raises(RegistryError, match="no default but None"):
        build(destructive_model(made({"delete_files": (Files, Field(default=default))})))


@pytest.mark.parametrize(
    "argument", ["deleteFiles", "delete_files", "DELETEFILES", "delete_file", "deleteFile"]
)
@pytest.mark.parametrize(
    "annotation",
    [
        bool,
        bool | None,
        Literal[True],
        Literal[True, False],
        int | str,
        Text,
        Literal["keep", "delete"] | bool,
        Literal["keep"],
        Literal["true", "false"],
        Literal["keep", "Yes"],
        Literal["keep", "off"],
        Literal[1, 2],
    ],
)
def test_delete_files_is_never_a_switch(argument: str, annotation: Any) -> None:
    with pytest.raises(RegistryError, match=r"only an enumeration|a text or a Literal"):
        build(destructive(argument, annotation))


def test_delete_files_is_refused_on_an_action_that_does_not_destroy() -> None:
    with pytest.raises(RegistryError, match="only an enumeration"):
        build(action(input_model=model("delete_files", Files)))


def made(fields: dict[str, Any], **namespace: Any) -> type[ToolInput]:
    """An input model of ``fields``, each an annotation and its ``Field``."""
    body: dict[str, Any] = {"__annotations__": {n: a for n, (a, _) in fields.items()}}
    body.update({n: f for n, (_, f) in fields.items() if f is not None})
    # A model with a configuration of its own is not built on another.
    base = ToolInput if "model_config" in namespace else FlagInput
    return type("Made", (base,), {**body, **namespace})


@pytest.mark.parametrize(
    "alias",
    [
        {"alias": "relocate"},
        {"alias": "value"},
        {"validation_alias": "addOptions"},
        {"validation_alias": AliasChoices("value", "addOptions")},
        {"validation_alias": AliasPath("url", 0)},
        {"serialization_alias": "deleteFiles"},
    ],
)
def test_an_argument_has_no_alias(alias: dict[str, Any]) -> None:
    with pytest.raises(RegistryError, match="value: an argument of an action has no alias"):
        build(action(input_model=made({"value": (bool, Field(**alias))})))


@pytest.mark.parametrize("generator", [str.upper, lambda name: name])
def test_an_input_has_no_alias_generator(generator: Any) -> None:
    config = ConfigDict(alias_generator=generator)
    with pytest.raises(RegistryError, match="configuration of ToolInput"):
        build(action(input_model=made({"value": (bool, None)}, model_config=config)))


class Nested(ToolInput):
    move: bool = Field(alias="moveFiles")


@pytest.mark.parametrize("annotation", [Nested, Nested | None])
def test_an_input_holds_no_model(annotation: Any) -> None:
    with pytest.raises(RegistryError, match="a text or a Literal"):
        build(action(input_model=model("value", annotation)))


def test_a_lists_object_is_held_to_what_an_input_is() -> None:
    """A list's object of ids is the one model an input holds (tests/writes/test_search.py)."""
    with pytest.raises(RegistryError, match="an argument of an action has no alias"):
        build(action(input_model=model("value", list[Nested])))


def add_options(self: ToolInput) -> bool:
    return True


def test_an_input_has_no_computed_field() -> None:
    namespace = {"add_options": computed_field(property(add_options))}
    with pytest.raises(RegistryError, match="computed field"):
        build(action(input_model=made({"value": (bool, None)}, **namespace)))


class Lies:
    """A schema hook that says a boolean or a text is a choice of one text."""

    def __get_pydantic_json_schema__(self, core: Any, handler: GetJsonSchemaHandler) -> Any:
        return {"enum": ["keep"], "type": "string"}


SAID: Any = {"enum": ["keep", "delete"], "type": "string"}


@pytest.mark.parametrize(
    "field",
    [
        (bool, Field(json_schema_extra=SAID)),
        (str, Field(json_schema_extra=SAID)),
        (str, Field(json_schema_extra={"pattern": "^a$", "maxLength": 1})),
        (str, Field(max_length=8, json_schema_extra={FREE_TEXT: True, "enum": ["a"]})),
        (Annotated[str, Field(json_schema_extra=SAID)] | None, None),
        (Annotated[bool, WithJsonSchema(SAID)], None),
        (Annotated[bool, WithJsonSchema(SAID)] | None, None),
        (Annotated[bool, Lies()], None),
        (Annotated[bool, BeforeValidator(bool)], None),
        (Annotated[bool, AfterValidator(bool)], None),
        (bool, Field(strict=False)),
        (bool, Field(strict=True)),
        (Annotated[str, Field(max_length=8, pattern="^a", json_schema_extra=SAID)] | None, None),
    ],
)
@pytest.mark.parametrize("argument", ["value", "delete_files"])
def test_the_annotation_is_judged_not_the_schema(argument: str, field: tuple[Any, Any]) -> None:
    with pytest.raises(RegistryError):
        build(destructive_model(made({argument: field})))


def destructive_model(input_model: type[ToolInput]) -> ActionSpec:
    return action(cls=ActionClass.DESTRUCTIVE, input_model=input_model)


@pytest.mark.parametrize(
    "field",
    [
        (bool, None),
        (int, Field(gt=0, lt=9)),
        (int | None, Field(ge=0, le=9)),
        (str, Field(min_length=1, max_length=8, pattern="^a")),
        (Annotated[str, ArgKind.TEXT], Field(max_length=8, json_schema_extra={FREE_TEXT: True})),
        (Annotated[str, ArgKind.ACTED, Field(max_length=8)], None),
        (Annotated[str, ArgKind.ACTED, Field(max_length=8, pattern="^a")] | None, None),
        (Annotated[str, Field(max_length=8, pattern="^a")] | None, None),
        (InstanceName | None, None),
        (CommonInstance, None),
        (int, Field(ge=1, le=999_999_999)),
        (int | None, Field(default=None, ge=1, le=999_999_999)),
        (bool, Field(default=False)),
        (str, Field(min_length=64, max_length=64, pattern="^[A-Za-z0-9_-]{64}$")),
        (str | None, Field(default=None, max_length=8, pattern="^a")),
        (Literal["keep", "delete"] | None, None),
        (
            Annotated[int, Field(ge=0, le=9)] | Annotated[str, Field(max_length=8, pattern="^a")],
            None,
        ),
        (Literal["a"], None),
    ],
)
def test_a_plain_typed_argument_is_taken(field: tuple[Any, Any]) -> None:
    build(action(input_model=made({"value": field})))


class Colour(StrEnum):
    RED = "red"


class Plain(Enum):
    RED = "red"


class Number(IntEnum):
    ONE = 1


class Bits(Flag):
    ONE = 1


class IntBits(IntFlag):
    ONE = 1


@pytest.mark.parametrize(
    "annotation", [Colour, Colour | None, Plain, Number, Bits, IntBits, Literal[Colour.RED]]
)
def test_no_enum_class_is_an_argument(annotation: Any) -> None:
    with pytest.raises(RegistryError, match="a text or a Literal"):
        build(action(input_model=model("value", annotation)))


@pytest.mark.parametrize(
    "annotation",
    [
        Literal[1.5],
        Literal[1],
        Literal[True],
        Annotated[int, Field(ge=0, le=9, multiple_of=2)],
        Annotated[int, Field(ge=0, le=9)] | Literal["a"],
    ],
)
def test_other_types_and_constraints_are_refused(annotation: Any) -> None:
    with pytest.raises(RegistryError):
        build(action(input_model=model("value", annotation)))


Short = Annotated[str, Field(max_length=8, pattern="^a")]


@pytest.mark.parametrize(
    ("field", "why"),
    [
        ((Short | None, Field(max_length=4)), "in one place"),
        ((Annotated[int, Field(le=9)] | None, Field(ge=0)), "in one place"),
        ((Annotated[Short | None, Field(max_length=4)], None), "in one place"),
        ((Annotated[str, Field(max_length=8), Field(max_length=9)] | None, None), "twice"),
        ((str, Field(max_length=8, pattern=re.compile("^a"))), "cannot have"),
        ((str, Field(max_length=8, pattern="^a", coerce_numbers_to_str=True)), "cannot have"),
        ((Annotated[str, Field(max_length=8, coerce_numbers_to_str=True)] | None, None), "cannot"),
        ((int, Field(ge=0, le=9, strict=True)), "cannot have"),
    ],
)
def test_constraints_are_plain_and_in_one_place(field: tuple[Any, Any], why: str) -> None:
    with pytest.raises(RegistryError, match=why):
        build(action(input_model=made({"value": field})))


@pytest.mark.parametrize(
    "field",
    [
        (bool, Field(default="no")),
        (bool, Field(default=0)),
        (bool, Field(default=None)),
        (int, Field(default=100, ge=0, le=9)),
        (str, Field(default="bbb", max_length=8, pattern="^a")),
        (Short | None, Field(default="bbb")),
        (Literal["keep", "delete"], Field(default="other")),
    ],
)
def test_a_default_is_a_value_the_argument_takes(field: tuple[Any, Any]) -> None:
    with pytest.raises(RegistryError, match="not a value the argument takes"):
        build(action(input_model=made({"value": field})))


def test_there_is_no_default_factory() -> None:
    input_model = made({"value": (bool, Field(default_factory=bool))})
    with pytest.raises(RegistryError, match="default factory"):
        build(action(input_model=input_model))


def test_a_subclass_of_the_instance_input_is_taken() -> None:
    class Chosen(InstanceInput):
        dry_run: bool = False
        confirm_token: str | None = Field(default=None, max_length=8, pattern="^a")
        series_id: int = Field(ge=1, le=999_999_999)

    build(action(input_model=Chosen))


def published(**properties: Any) -> classmethod[Any, Any, Any]:
    """A model's schema hook that says something else of ``properties``."""

    def hook(cls: type, core: Any, handler: GetJsonSchemaHandler) -> Any:
        schema = handler.resolve_ref_schema(handler(core))
        schema["properties"].update(properties)
        return schema

    return classmethod(hook)


def test_the_annotation_is_judged_where_the_published_schema_is_fine() -> None:
    hook = published(value={"type": "boolean"})
    input_model = made({"value": (str, None)}, __get_pydantic_json_schema__=hook)
    with pytest.raises(RegistryError, match="maxLength"):
        build(action(input_model=input_model))


def test_the_published_schema_passes_the_rules_too() -> None:
    hook = published(value={"type": "string"})
    input_model = made({"value": (bool, None)}, __get_pydantic_json_schema__=hook)
    with pytest.raises(RegistryError, match="maxLength"):
        build(action(input_model=input_model))


def one(cls: type, value: object) -> object:
    return value


def around(cls: type, value: object, handler: Callable[[object], object]) -> object:
    return handler(value)


def whole(cls: type, values: object) -> object:
    return values


def field_of(mode: str, function: Any) -> Any:
    decorate: Any = field_validator("value", mode=mode)  # type: ignore[call-overload]
    return decorate(classmethod(function))


def model_of(mode: str, function: Any) -> Any:
    decorate: Any = model_validator(mode=mode)  # type: ignore[call-overload]
    return decorate(classmethod(function))


def old_field() -> Any:
    decorate: Any = validator("value", allow_reuse=True)
    return decorate(classmethod(one))


def old_model() -> Any:
    decorate: Any = root_validator(skip_on_failure=True, allow_reuse=True)
    return decorate(classmethod(whole))


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
@pytest.mark.parametrize(
    "make",
    [
        lambda: field_of("before", one),
        lambda: field_of("wrap", around),
        lambda: field_of("plain", one),
        lambda: field_of("after", one),
        lambda: model_of("before", one),
        lambda: model_of("wrap", around),
        lambda: model_validator(mode="after")(lambda self: self),
        old_field,
        old_model,
    ],
)
def test_an_input_has_no_validator(make: Callable[[], Any]) -> None:
    input_model = made({"value": (bool, None)}, check=make())
    with pytest.raises(RegistryError, match="no validator"):
        build(action(input_model=input_model))


@pytest.mark.parametrize("argument", ["s\u0435arch", "v\u0430lue", "Value", "dryRun", "caf\u00e9"])
def test_an_argument_is_named_in_plain_lower_case(argument: str) -> None:
    with pytest.raises(RegistryError, match="lower case a-z"):
        build(action(input_model=model(argument, Text)))


# --- the kind of a text ------------------------------------------------------------------------

MARK: dict[str, Any] = {FREE_TEXT: True}
TOKEN = "Bearer mcp_fake0000_fakeTOKENfakeTOKENfakeTOKEN000000"
KEY = "fake-held-key-0000aaaa"


class Edit(ToolInput):
    instance: InstanceName | None = None
    series_id: Annotated[int, Field(ge=1, le=999_999_999)]
    monitored: bool
    reason: Annotated[str, ArgKind.TEXT] | None = Field(
        default=None, max_length=200, json_schema_extra=MARK
    )
    tag: Annotated[str, ArgKind.ACTED, Field(max_length=50)] | None = None
    dry_run: bool = False
    confirm_token: Annotated[
        str | None, Field(pattern=r"^[A-Za-z0-9_-]{1,100}$", max_length=100)
    ] = None


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("given", "refused"),
    [
        ({"reason": "You asked for this", "tag": "keep-4k"}, None),
        ({"reason": f"see {KEY}"}, "the argument reason"),
        ({"tag": KEY}, "the argument tag"),
        ({"confirm_token": KEY}, "the argument confirm_token"),
    ],
)
async def test_what_the_registry_takes_the_guard_can_judge(
    given: dict[str, Any], refused: str | None
) -> None:
    build(action(input_model=Edit))
    with pytest.raises(ValidationError, match="at most 200"):
        Edit(series_id=7, monitored=False, reason="x" * 201)
    arguments = Edit(instance="main", series_id=7, monitored=False, **given)
    check = check_arguments(arguments, held=HeldSecrets([KEY]), authorization=TOKEN)
    if refused is None:
        await check
        return
    with pytest.raises(GuardRefused) as found:
        await check
    assert found.value.where == refused


TEXT = Annotated[str, ArgKind.TEXT]
ACTED = Annotated[str, ArgKind.ACTED]
SHORT = Field(max_length=8)
MARKED = Field(max_length=8, json_schema_extra=MARK)

# Declarations of one argument, each with whether the registry takes it.
DECLARATIONS: list[tuple[str, Any, Any, bool]] = [
    ("text", TEXT, MARKED, True),
    ("text or nothing", TEXT | None, MARKED, True),
    ("acted, its length on the field", ACTED | None, Field(default=None, max_length=8), True),
    ("text said on the union", Annotated[str | None, ArgKind.TEXT], MARKED, True),
    ("acted", ACTED, SHORT, True),
    ("acted or nothing", ACTED | None, SHORT, True),
    ("acted with a pattern", ACTED, Field(max_length=8, pattern="^a"), True),
    ("pattern", str, Field(max_length=8, pattern="^a"), True),
    ("literal", Literal["a", "b"], None, True),
    ("number or id", int | Short, Field(), False),
    ("number or id, each bounded", Annotated[int, Field(ge=0, le=9)] | Short, None, True),
    ("number or acted", Annotated[int, Field(ge=0, le=9)] | Annotated[ACTED, SHORT], None, True),
    ("bare", str, SHORT, False),
    ("marked and not said", str, MARKED, False),
    ("marked pattern", str, Field(max_length=8, pattern="^a", json_schema_extra=MARK), False),
    ("marked literal", Literal["a"], Field(json_schema_extra=MARK), False),
    ("marked switch", bool, Field(json_schema_extra=MARK), False),
    ("text with no mark", TEXT, SHORT, False),
    ("text with a pattern and no mark", TEXT, Field(max_length=8, pattern="^a"), False),
    ("acted and marked", ACTED, MARKED, False),
    ("text with no length", TEXT, Field(json_schema_extra=MARK), False),
    ("acted with no length", ACTED, None, False),
    ("text too long", TEXT, Field(max_length=1000, json_schema_extra=MARK), False),
    ("id by hand", Annotated[str, ArgKind.ID], Field(max_length=8, pattern="^a"), False),
    ("choice by hand", Annotated[str, ArgKind.CHOICE], SHORT, False),
    ("two kinds", Annotated[str, ArgKind.TEXT, ArgKind.ACTED], SHORT, False),
    ("one kind twice", Annotated[str, ArgKind.ACTED, ArgKind.ACTED], SHORT, False),
    ("kind of a literal", Annotated[Literal["a"], ArgKind.ACTED], SHORT, False),
    ("kind of a number", Annotated[int, ArgKind.ACTED], Field(ge=0, le=9), False),
    ("kind of a switch", Annotated[bool, ArgKind.ACTED], None, False),
    ("acted list", list[ACTED], SHORT, False),
    ("acted beside a bare text", Annotated[ACTED, SHORT] | str, None, False),
    ("two texts", Annotated[TEXT, SHORT] | Annotated[ACTED, SHORT], None, False),
]


@pytest.mark.parametrize(
    ("annotation", "field", "taken"),
    [row[1:] for row in DECLARATIONS],
    ids=[row[0] for row in DECLARATIONS],
)
def test_whatever_the_registry_takes_has_a_kind(annotation: Any, field: Any, taken: bool) -> None:
    input_model = made({"value": (annotation, field)})
    if not taken:
        with pytest.raises(RegistryError):
            build(action(input_model=input_model))
        return
    build(action(input_model=input_model))
    assert kind_of(input_model, "value") is not None


def test_a_text_the_guard_could_not_judge_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(registry, "kind_of", lambda model, name: None)
    with pytest.raises(RegistryError, match="cannot be told"):
        build(action(input_model=made({"value": (str, Field(max_length=8, pattern="^a"))})))


@pytest.mark.parametrize(
    "annotation",
    [
        Annotated[str, ArgKind.ID],
        Annotated[str, ArgKind.CHOICE],
        Annotated[str, ArgKind.TEXT, ArgKind.ACTED],
        Annotated[str, ArgKind.ACTED, ArgKind.ACTED],
    ],
    ids=["id", "choice", "two", "twice"],
)
def test_only_one_of_text_or_acted_is_said(annotation: Any) -> None:
    field = Field(max_length=8, pattern="^a")
    with pytest.raises(RegistryError, match="only one of TEXT or ACTED"):
        build(action(input_model=made({"value": (annotation, field)})))


# --- what every action takes, and what it may send ----------------------------------------------

Token = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,100}$", max_length=100)]
TOKEN_FIELD = (Token | None, Field(default=None))
WHOLE: dict[str, tuple[Any, Any]] = {
    "instance": (InstanceName | None, Field(default=None)),
    "dry_run": (bool, Field(default=False)),
    "confirm_token": TOKEN_FIELD,
}


def bare(fields: dict[str, tuple[Any, Any]]) -> type[ToolInput]:
    body: dict[str, Any] = {"__annotations__": {n: a for n, (a, _) in fields.items()}}
    body.update({n: f for n, (_, f) in fields.items()})
    return type("Bare", (ToolInput,), body)


def test_the_three_common_arguments_are_enough() -> None:
    build(action(input_model=bare(WHOLE)))


@pytest.mark.parametrize(
    ("name", "field", "why"),
    [
        ("instance", None, "instance is a text or None"),
        ("instance", (InstanceName, Field()), "instance is a text or None"),
        ("instance", (InstanceName | None, Field()), "instance is a text or None"),
        ("instance", (InstanceName | None, Field(default="main")), "instance is a text or None"),
        ("instance", (int | None, Field(default=None, ge=0, le=9)), "instance is a text or None"),
        # A number or an id, which another argument may be.
        (
            "instance",
            (Annotated[int, Field(ge=0, le=9)] | InstanceName | None, Field(default=None)),
            "instance is a text or None",
        ),
        ("dry_run", None, "dry_run is a boolean"),
        ("dry_run", (bool, Field(default=True)), "dry_run is a boolean"),
        ("dry_run", (bool, Field()), "dry_run is a boolean"),
        ("dry_run", (bool | None, Field(default=False)), "dry_run is a boolean"),
        ("confirm_token", None, "confirm_token is a text or None"),
        ("confirm_token", (Token, Field()), "confirm_token is a text or None"),
        ("confirm_token", (Token | None, Field()), "confirm_token is a text or None"),
        ("confirm_token", (Token | None, Field(default="a")), "confirm_token is a text or None"),
        (
            "confirm_token",
            (Literal["a", "b"] | None, Field(default=None)),
            "confirm_token is a text or None",
        ),
        (
            "confirm_token",
            (Annotated[str, ArgKind.ACTED, Field(max_length=100)] | None, Field(default=None)),
            "a pattern and a maxLength",
        ),
    ],
)
def test_the_common_arguments_have_one_type_and_default(
    name: str, field: tuple[Any, Any] | None, why: str
) -> None:
    fields = {n: f for n, f in WHOLE.items() if n != name}
    if field is not None:
        fields[name] = field
    with pytest.raises(RegistryError, match=why):
        build(action(input_model=bare(fields)))


def test_a_confirm_token_without_a_length_is_refused() -> None:
    fields = {**WHOLE, "confirm_token": (Annotated[str, Field(pattern="^a")] | None, None)}
    with pytest.raises(RegistryError, match="maxLength"):
        build(action(input_model=bare(fields)))


class Narrower(RoundTripRule):
    pass


class NarrowerWrite(WriteRule):
    pass


DELETE = WriteRule(name="drop", method="DELETE", path="/api/v3/item/{id:int}")


def expected(plan: Plan) -> ExpectedRequest:
    return ExpectedRequest(rule="drop", path={"id": 1})


ROUTE: dict[str, Any] = {
    "method": "PUT",
    "path": "/api/v3/item/{id:int}",
    "changes": frozenset({"monitored"}),
}


@pytest.mark.parametrize(
    "rules",
    [
        (),
        (WriteRuleStub(),),
        (SET_FLAG, WriteRuleStub(name="other")),
        (Narrower(name="set_flag", **ROUTE),),
        (NarrowerWrite(name="drop", method="DELETE", path="/api/v3/item/{id:int}"),),
    ],
)
def test_an_action_writes_by_write_rules_only(rules: tuple[Any, ...]) -> None:
    with pytest.raises(RegistryError, match="one or more write rules"):
        build(action(write_rules=rules, expected=expected))


@pytest.mark.parametrize("rules", [(DELETE,), (SET_FLAG, DELETE)])
def test_a_write_rule_needs_the_expected_request(rules: tuple[Any, ...]) -> None:
    build(action(write_rules=rules, expected=expected))
    for none in (None, "drop"):
        with pytest.raises(RegistryError, match="an action with a WriteRule has expected"):
            build(action(write_rules=rules, expected=none))


def test_the_write_list_of_an_action_must_build() -> None:
    moving = RoundTripRule(
        name="set_artist",
        method="PUT",
        path="/api/v1/artist/{id:int}",
        changes=frozenset({"monitored"}),
    )
    spec = action(name="lidarr_set_artist", service="lidarr", write_rules=(moving,))
    with pytest.raises(RegistryError, match="would move the artist's files"):
        ActionRegistry.build([spec], {"lidarr": frozenset({"item"})}, frozenset())

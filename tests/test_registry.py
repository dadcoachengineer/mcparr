"""The tool registry's rules: R2 (no write tool), R3 (typed arguments), R7 (no settings tool)."""

import dataclasses
from collections import Counter
from enum import StrEnum
from typing import Annotated, Any

import pytest
from fake_kinds import FAKE_SERVICE_KINDS, Status, status
from pydantic import Field

from mcparr.kinds import KINDS
from mcparr.service import _Context, allowed_for, build_registry
from mcparr.tools.registry import (
    FREE_TEXT,
    Registry,
    RegistryError,
    ToolInput,
    ToolItem,
    ToolOutput,
    ToolSpec,
    check_input_schema,
    check_name,
    check_output_model,
)
from mcparr.tools.stack import StackSources
from mcparr.writes import shipped

SOURCES = StackSources(instances=tuple, kinds={}, messages=list)
RULES = {"fakearr": frozenset({"status", "item"})}


def spec(name: str, model: type[ToolInput], requests: tuple[str, ...] = ("status",)) -> ToolSpec:
    return ToolSpec(
        name=name,
        title="t",
        description="d",
        service=name.split("_")[0],
        input_model=model,
        output_model=Status,
        run=status,
        requests=requests,
    )


class Empty(ToolInput):
    pass


def test_the_shipped_registry_passes_its_own_rules() -> None:
    registry = build_registry(KINDS, SOURCES)
    assert "stack_health" in registry.names


def test_the_fake_registry_passes_its_own_rules() -> None:
    registry = build_registry(FAKE_SERVICE_KINDS, SOURCES)
    assert registry.names == {"stack_health", "fakearr_status", "fakearr_queue"}


@pytest.mark.parametrize(
    "name",
    [
        "sonarr_delete_episode",
        "qbittorrent_pause",
        "radarr_refresh",
        "prowlarr_set_priority",
        "qbittorrent_reannounce",
        "sonarr_add",
        "docker_restart",
        "tdarr_requeue_retry",
    ],
)
def test_write_verbs_are_refused_as_tool_names(name: str) -> None:
    with pytest.raises(RegistryError, match="R2"):
        check_name(name)


@pytest.mark.parametrize(
    "name",
    ["stack_config", "stack_credentials", "stack_settings", "stack_log_level", "mcparr_token"],
)
def test_settings_tools_are_refused(name: str) -> None:
    with pytest.raises(RegistryError, match="R7"):
        check_name(name)


@pytest.mark.parametrize("name", ["stack", "Stack_health", "stack-health", "stack_"])
def test_malformed_names_are_refused(name: str) -> None:
    with pytest.raises(RegistryError, match="lower case"):
        check_name(name)


def test_the_tool_context_offers_only_instance_names_clients_files_options_and_memory() -> None:
    # A friendly name is the operator's own text beside an instance's name (#468), not a credential.
    public = {name for name in dir(_Context) if not name.startswith("_")}
    assert public == {"instances", "friendly_names", "client", "files", "options", "memory"}


class WithUrl(ToolInput):
    url: Annotated[str, Field(max_length=100, pattern="^x$")]


class WithPath(ToolInput):
    path: Annotated[str, Field(max_length=100, pattern="^x$")]


class Unbounded(ToolInput):
    title: str


class NoPattern(ToolInput):
    title: Annotated[str, Field(max_length=100)]


class TooLong(ToolInput):
    title: Annotated[str, Field(max_length=1000, pattern="^x$")]


class FreeText(ToolInput):
    title: Annotated[str, Field(max_length=200, json_schema_extra={FREE_TEXT: True})]


class UnboundedInt(ToolInput):
    limit: int


class Bounded(ToolInput):
    limit: Annotated[int, Field(ge=1, le=500)] = 50
    include: bool = False


class Color(StrEnum):
    RED = "red"
    BLUE = "blue"


class WithEnum(ToolInput):
    color: Color = Color.RED
    maybe: Annotated[int, Field(ge=1, le=5)] | None = None


class Nested(ToolInput):
    inner: Bounded


class WithList(ToolInput):
    ids: list[int]


class WithUnion(ToolInput):
    either: Annotated[int, Field(ge=1, le=2)] | bool


class WithFloat(ToolInput):
    ratio: float


class WithNumberOrText(ToolInput):
    key: Annotated[int, Field(ge=1, le=9)] | Annotated[str, Field(pattern=r"^[1-9]$", max_length=1)]


class WithUnboundedNumberOrText(ToolInput):
    key: Annotated[int, Field(ge=1, le=9)] | Annotated[str, Field(max_length=1)]


class WithTextOrBool(ToolInput):
    key: Annotated[str, Field(pattern=r"^[1-9]$", max_length=1)] | bool


def test_a_number_that_may_also_be_text_is_allowed_when_each_form_is_bounded() -> None:
    check_input_schema("x_y", WithNumberOrText.model_json_schema())


@pytest.mark.parametrize(
    ("model", "message"),
    [
        (WithUnboundedNumberOrText, "pattern or the free-text mark"),
        (WithTextOrBool, "one type"),
    ],
)
def test_a_number_or_text_is_the_only_pair_of_types_allowed(
    model: type[ToolInput], message: str
) -> None:
    with pytest.raises(RegistryError, match=message):
        check_input_schema("x_y", model.model_json_schema())


@pytest.mark.parametrize(
    ("model", "message"),
    [
        (WithUrl, "URL, path, query or command"),
        (WithPath, "URL, path, query or command"),
        (Unbounded, "maxLength"),
        (TooLong, "maxLength"),
        (NoPattern, "pattern or the free-text mark"),
        (UnboundedInt, "minimum and a maximum"),
        (Nested, "integers, booleans"),
        (WithList, "integers, booleans"),
        (WithUnion, "one type"),
        (WithFloat, "integers, booleans"),
    ],
)
def test_passthrough_shaped_arguments_are_refused(model: type[ToolInput], message: str) -> None:
    with pytest.raises(RegistryError, match=message):
        check_input_schema("x_y", model.model_json_schema())


@pytest.mark.parametrize("model", [Empty, FreeText, Bounded, WithEnum])
def test_typed_arguments_are_accepted(model: type[ToolInput]) -> None:
    check_input_schema("x_y", model.model_json_schema())


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "object", "properties": {}},
        {"type": "object", "additionalProperties": True},
        {"type": "array"},
    ],
)
def test_input_must_be_a_closed_object(schema: dict[str, Any]) -> None:
    with pytest.raises(RegistryError, match="no additional properties"):
        check_input_schema("x_y", schema)


def test_a_tool_may_send_only_requests_on_its_r1_list() -> None:
    with pytest.raises(RegistryError, match="not on the R1 list"):
        Registry.build([spec("fakearr_status", Empty, ("status", "command"))], RULES)


def test_duplicate_tools_are_refused() -> None:
    with pytest.raises(RegistryError, match="defined twice"):
        Registry.build([spec("fakearr_status", Empty), spec("fakearr_status", Empty)], RULES)


def test_a_tool_name_starts_with_its_service() -> None:
    bad = ToolSpec(
        name="other_status",
        title="t",
        description="d",
        service="fakearr",
        input_model=Empty,
        output_model=Status,
        run=status,
    )
    with pytest.raises(RegistryError, match="starts with its service"):
        Registry.build([bad], RULES)


def test_a_bad_tool_stops_the_registry() -> None:
    with pytest.raises(RegistryError):
        Registry.build([spec("fakearr_status", WithUrl)], RULES)


def test_a_service_tool_names_its_requests() -> None:
    with pytest.raises(RegistryError, match="names the R1 requests"):
        Registry.build([spec("fakearr_status", Empty, requests=())], RULES)
    # A kind that is also read from files may have a tool that sends nothing.
    built = Registry.build(
        [spec("fakearr_status", Empty, requests=())], RULES, frozenset({"fakearr"})
    )
    assert built.tools["fakearr_status"].requests == ()
    with pytest.raises(RegistryError, match="names the R1 requests"):
        Registry.build([spec("fakearr_status", Empty, requests=())], RULES, frozenset({"other"}))


@pytest.mark.parametrize(
    "name",
    [
        "fakearr_run_task",
        "fakearr_search",
        "fakearr_deletes",
        "fakearr_test_connection",
        "fakearr_scan_library",
        "fakearr_execute_command",
        "fakearr_toggle",
        "fakearr_cancel",
        "fakearr_login",
        "fakearr_searches",
    ],
)
def test_more_write_verbs_are_refused(name: str) -> None:
    with pytest.raises(RegistryError, match="write verbs"):
        check_name(name)


@pytest.mark.parametrize("name", ["fakearr_series", "fakearr_movies", "fakearr_status"])
def test_plural_nouns_are_not_verbs(name: str) -> None:
    check_name(name)


def test_a_last_run_is_a_noun() -> None:
    check_name("fakearr_last_run")


@pytest.mark.parametrize(
    "name",
    [
        "fakearr_run",
        "fakearr_run_last",
        "fakearr_last_runs",
        "fakearr_runs_last",
        "fakearr_first_run",
        "fakearr_last_run_run",
        "fakearr_last_run_delete",
    ],
)
def test_run_is_a_verb_everywhere_else(name: str) -> None:
    with pytest.raises(RegistryError, match="write verbs"):
        check_name(name)


class Exclusive(ToolInput):
    n: Annotated[int, Field(gt=0, lt=100)]


def test_exclusive_integer_bounds_count() -> None:
    Registry.build([spec("fakearr_status", Exclusive)], RULES)


class WideBound(ToolInput):
    n: Annotated[int, Field(ge=0, le=2**31)]


class WideLowerBound(ToolInput):
    n: Annotated[int, Field(gt=-(2**40), lt=10)]


@pytest.mark.parametrize("model", [WideBound, WideLowerBound])
def test_an_integer_bound_beyond_32_bits_is_refused(model: type[ToolInput]) -> None:
    with pytest.raises(RegistryError, match="integer bound"):
        Registry.build([spec("fakearr_status", model)], RULES)


@pytest.mark.parametrize(
    "bounds",
    [
        {"minimum": 0, "maximum": None},
        {"minimum": True, "maximum": 5},
        {"minimum": 0, "maximum": 5.0},
    ],
)
def test_a_null_bool_or_float_integer_bound_is_refused(bounds: dict[str, object]) -> None:
    with pytest.raises(RegistryError, match="integer bound"):
        check_input_schema(
            "x_y",
            {
                "type": "object",
                "additionalProperties": False,
                "properties": {"n": {"type": "integer", **bounds}},
            },
        )


# --- reading another kind's stored data ----------------------------------------------------------

READ_RULES = {**RULES, "otherarr": frozenset({"library", "command"})}


def reading(*reads: tuple[str, tuple[str, ...]]) -> ToolSpec:
    return dataclasses.replace(spec("fakearr_status", Empty), reads=reads)


def test_a_tool_may_read_another_kind_through_its_r1_rules() -> None:
    registry = Registry.build([reading(("otherarr", ("library",)))], READ_RULES)
    assert registry.tools["fakearr_status"].reads == (("otherarr", ("library",)),)


@pytest.mark.parametrize(
    ("reads", "message"),
    [
        (
            (("otherarr", ("library", "search")),),
            r"otherarr requests not on its R1 list: \['search'\]",
        ),
        ((("otherarr", ()),), "reads otherarr through no rule"),
        ((("nosucharr", ("library",)),), "reads nosucharr through no rule"),
        ((("fakearr", ("status",)),), "reads fakearr twice, or as its own service"),
        ((("otherarr", ("library",)), ("otherarr", ("command",))), "reads otherarr twice"),
    ],
)
def test_a_read_of_another_kind_off_its_list_stops_the_registry(
    reads: tuple[tuple[str, tuple[str, ...]], ...], message: str
) -> None:
    with pytest.raises(RegistryError, match=message):
        Registry.build([reading(*reads)], READ_RULES)


def test_a_tool_may_read_a_file_kind_through_its_files_alone() -> None:
    files_only = reading(("filearr", ()))
    registry = Registry.build([files_only], READ_RULES, frozenset({"filearr"}))
    assert registry.tools["fakearr_status"].reads == (("filearr", ()),)
    # Not a kind that is not read from files, and not a rule off a file kind's own list.
    with pytest.raises(RegistryError, match="reads filearr through no rule"):
        Registry.build([files_only], READ_RULES)
    with pytest.raises(RegistryError, match="reads filearr through no rule"):
        Registry.build([reading(("filearr", ("library",)))], READ_RULES, frozenset({"filearr"}))
    with pytest.raises(RegistryError, match="reads otherarr through no rule"):
        Registry.build([reading(("otherarr", ()))], READ_RULES, frozenset({"filearr"}))
    both = {**READ_RULES, "filearr": frozenset({"library"})}
    with pytest.raises(RegistryError, match=r"filearr requests not on its R1 list: \['log'\]"):
        Registry.build([reading(("filearr", ("log",)))], both, frozenset({"filearr"}))


def test_a_call_may_send_its_own_rules_and_those_it_reads() -> None:
    allowed = allowed_for(reading(("otherarr", ("library",))), FAKE_SERVICE_KINDS)
    assert allowed == {"fakearr": frozenset({"status"}), "otherarr": frozenset({"library"})}
    assert allowed_for(spec("fakearr_status", Empty), FAKE_SERVICE_KINDS) == {
        "fakearr": frozenset({"status"})
    }


class Entry(ToolItem):
    name: str


class Listed(ToolOutput):
    items_field = "entries"

    total: int
    returned: int
    truncated: bool
    entries: list[Entry]


class Unnamed(ToolOutput):
    returned: int
    truncated: bool
    entries: list[Entry]


class NotAList(ToolOutput):
    items_field = "total"

    total: int
    returned: int
    truncated: bool


class NoCounts(ToolOutput):
    items_field = "entries"

    entries: list[Entry]


def test_every_tool_with_a_list_result_names_its_items() -> None:
    for kind in KINDS.values():
        for tool in kind.tools:
            check_output_model(tool.name, tool.output_model)
    check_output_model("x_y", Listed)
    check_output_model("x_y", Status)


@pytest.mark.parametrize(
    ("model", "message"),
    [
        (Unnamed, "names its items"),
        (NotAList, "names a list"),
        (NoCounts, "names a list"),
    ],
)
def test_a_list_result_that_cannot_be_cut_is_refused(model: type[ToolOutput], message: str) -> None:
    with pytest.raises(RegistryError, match=message):
        check_output_model("x_y", model)


def test_first_keeps_the_first_items_and_marks_the_result_truncated() -> None:
    full = Listed(
        total=3, returned=3, truncated=False, entries=[Entry(name=n) for n in ("a", "b", "c")]
    )
    short = full.first(2)
    assert (short.returned, short.truncated, [e.name for e in short.entries]) == (
        2,
        True,
        ["a", "b"],
    )
    assert full.returned == 3
    with pytest.raises(TypeError):
        Status(instance="main", version=None, name="x").first(1)


@pytest.mark.parametrize(
    "name",
    [
        "base_url",
        "file_path",
        "filePath",
        "searchQuery",
        "run-command",
        "PATH",
        "url",
        "URLPath",
        "HTTPUrl",
        "SQLQuery",
        "fileURL",
        "path2",
        "search_query1",
        "paths",
        "queries",
        "baseURLs",
        "extra_headers",
    ],
)
def test_an_argument_with_a_passthrough_word_in_its_name_is_refused(name: str) -> None:
    # #164: each word of the name is checked, not only the whole name.
    schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {name: {"type": "string", "maxLength": 10, "pattern": "^[a-z]+$"}},
    }
    with pytest.raises(RegistryError, match="cannot carry a URL, path, query or command"):
        check_input_schema("x_y", schema)


@pytest.mark.parametrize("name", ["pathway", "urlish", "hosted", "methodical"])
def test_a_name_that_only_contains_a_passthrough_word_is_accepted(name: str) -> None:
    schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {name: {"type": "string", "maxLength": 10, "pattern": "^[a-z]+$"}},
    }
    check_input_schema("x_y", schema)


def test_only_the_named_exception_may_use_a_passthrough_word() -> None:
    schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {"file_path": {"type": "string", "maxLength": 10, "pattern": "^[a-z]+$"}},
    }
    check_input_schema("tdarr_file", schema)
    with pytest.raises(RegistryError, match="cannot carry"):
        check_input_schema("tdarr_job", schema)


def test_no_two_tools_share_a_title() -> None:
    """A program's tool list shows titles, so each must name one tool (#645)."""
    registry = build_registry(KINDS, SOURCES)
    titles = [spec.title for spec in registry.tools.values()]
    titles += [action.title for action in shipped.ACTIONS]
    assert {title: n for title, n in Counter(titles).items() if n > 1} == {}

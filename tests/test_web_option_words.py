"""No message about an option reaches the page in pydantic's own words (#613)."""

from __future__ import annotations

import re
from typing import Any

import pytest
from pydantic import ValidationError

from mcparr.config import (
    _ENV_NAME,
    _NAME,
    PATTERN_WORDS,
    Config,
    ConfigError,
    _option_problems,
)
from mcparr.kinds import KINDS
from mcparr.web.instances import form_problems

# Values of every shape: each option of each kind is given each, so that each type, length and
# pattern it has is broken at least once.
WRONG: list[Any] = [
    None,
    "",
    "x",
    "abc",
    "-5",
    "x" * 5000,
    "a/b/c/d/e",
    "\x01",
    0,
    -5,
    10**12,
    1.5,
    True,
    [],
    ["a"],
    [1],
    ["-bad name", "a" * 300],
    {},
    {"a": 1},
]
# What only the library says. A sentence for a person holds none of these.
LIBRARY = re.compile(
    r"Input should|String should|Field required|Value error|valid (string|integer|list|dict)|"
    r"validation error|\[type=|pydantic|should match pattern|should have at (least|most)",
    re.IGNORECASE,
)


def _cases() -> list[tuple[str, str, Any]]:
    return [
        (kind, option, value)
        for kind, service in KINDS.items()
        for option in service.schema.options.model_fields
        for value in WRONG
    ]


def test_there_are_options_with_a_pattern_a_length_and_a_type_to_break() -> None:
    found: set[str] = set()
    for kind, option, value in _cases():
        try:
            KINDS[kind].schema.options.model_validate({option: value})
        except ValidationError as error:
            found.update(item["type"] for item in error.errors())
    assert {
        "string_pattern_mismatch",
        "string_too_short",
        "string_too_long",
        "string_type",
    } <= found


@pytest.mark.parametrize("kind", sorted(KINDS))
def test_no_message_about_an_option_is_in_the_libraries_words(kind: str) -> None:
    schema = KINDS[kind].schema
    spoken: list[str] = []
    for option in schema.options.model_fields:
        for value in WRONG:
            try:
                schema.options.model_validate({option: value})
            except ValidationError as error:
                for text in _option_problems(error):
                    problem = ConfigError(f"instances[0] (x): invalid options: {text}")
                    spoken += [p.message for p in form_problems(problem, (), schema)]
    assert [m for m in spoken if LIBRARY.search(m)] == []


def _patterns(schema: Any) -> set[str]:
    if isinstance(schema, dict):
        own = {schema["pattern"]} if isinstance(schema.get("pattern"), str) else set()
        return own.union(*(_patterns(v) for v in schema.values()))
    if isinstance(schema, list):
        return set().union(*(_patterns(v) for v in schema))
    return set()


def test_every_pattern_of_config_yaml_and_of_every_option_has_words_of_its_own() -> None:
    found = _patterns(Config.model_json_schema())
    for service in KINDS.values():
        found |= _patterns(service.schema.options.model_json_schema())
    assert found, "no pattern was found: the walk is broken"
    # The two names are worded where the message is built.
    assert found - set(PATTERN_WORDS) - {_NAME, _ENV_NAME} == set()


@pytest.mark.parametrize("path", ["/a\n", "/a\x00b"])
def test_a_path_with_a_control_character_is_told_that_and_not_how_to_start(path: str) -> None:
    schema = KINDS["calibreweb"].schema
    with pytest.raises(ValidationError) as caught:
        schema.options.model_validate({"ingest_folder": path})
    assert _option_problems(caught.value) == [
        "ingest_folder: must not hold control characters, such as a line break"
    ]


def test_a_wrong_path_and_a_wrong_length_are_said_for_a_person() -> None:
    schema = KINDS["calibreweb"].schema

    def said(value: object) -> list[str]:
        try:
            schema.options.model_validate({"ingest_folder": value})
        except ValidationError as error:
            text = _option_problems(error)[0]
            error_ = ConfigError(f"instances[0] (x): invalid options: {text}")
            return [p.message for p in form_problems(error_, (), schema)]
        return []

    assert said("books") == ["Ingest folder: must be a path that starts with /"]
    assert said("/") == ["Ingest folder: must be at least 2 characters"]
    assert said("/" + "a" * 2000) == ["Ingest folder: must be at most 1024 characters"]
    assert said(5) == ["Ingest folder: must be text"]


def test_a_time_zone_and_a_list_are_said_for_a_person() -> None:
    zone = KINDS["tdarr"].schema
    with pytest.raises(ValidationError) as caught:
        zone.options.model_validate({"time_zone": "not a zone"})
    text = _option_problems(caught.value)[0]
    said = form_problems(ConfigError(f"instances[0] (x): invalid options: {text}"), (), zone)
    assert [p.message for p in said] == [
        "Time zone: must be a time zone name such as America/Chicago"
    ]
    docker = KINDS["docker"].schema
    with pytest.raises(ValidationError) as caught:
        docker.options.model_validate({"log_containers": "sonarr"})
    text = _option_problems(caught.value)[0]
    said = form_problems(ConfigError(f"instances[0] (x): invalid options: {text}"), (), docker)
    assert [p.message for p in said] == ["Log containers: must be a list"]

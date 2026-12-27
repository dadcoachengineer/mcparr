"""A refused instance form says what is wrong in a sentence for the field, with no place in
``config.yaml`` and no library wording (#463)."""

from __future__ import annotations

from typing import Any, cast

import pytest
from test_web_instances import SECRET, Site, arr, create, site

from mcparr.config import ConfigError, EnvReference, Instance, instance_problems
from mcparr.kinds.seerr import SEERR
from mcparr.safety import redact
from mcparr.web.instances import form_error, form_problems

pytestmark = pytest.mark.anyio

# The fixture of the Instances API tests, used here by name.
_FIXTURES = (site,)


async def _refused(site: Site, instance: dict[str, object]) -> dict[str, object]:
    async with site.client() as c:
        answer = await create(c, instance)
    assert answer.status_code == 400
    body: dict[str, object] = answer.json()
    assert not (site.data_dir / "config.yaml").exists() or not site.config().get("instances")
    return body


async def _refused_after(site: Site, instance: dict[str, object]) -> dict[str, object]:
    async with site.client() as c:
        answer = await create(c, instance)
    assert answer.status_code == 400
    body: dict[str, object] = answer.json()
    return body


@pytest.mark.parametrize("url", ["not a url", "ftp://192.0.2.9", "http://user@192.0.2.9"])
async def test_a_bad_address_is_a_sentence_at_the_url_field(site: Site, url: str) -> None:
    body = await _refused(site, arr(url=url))
    assert body["field"] == "url"
    assert str(body["error"]).startswith("The URL must start with http:// or https://")
    assert "instances[" not in str(body["error"])


async def test_a_missing_credential_is_named_without_a_place_or_a_list(site: Site) -> None:
    instance = arr()
    instance["credential"] = {}
    body = await _refused(site, instance)
    assert body["field"] == "credential"
    assert body["error"] == "Add the missing credential: api key."


async def test_a_bad_option_value_is_named_and_marked_as_an_option(site: Site) -> None:
    body = await _refused(site, arr(options={"page_size": "many"}))
    assert body["field"] == "options"
    assert body["error"] == "Page size: must be a whole number"


async def test_an_option_the_app_does_not_have_says_so(site: Site) -> None:
    body = await _refused(site, arr(options={"timeout": 5}))
    assert body["field"] == "options"
    assert body["error"] == "This app has no option called 'timeout'."


@pytest.mark.parametrize(
    "key",
    [
        "x" * 40,
        "has space",
        "sk-live-0123456789abcdefABCDEF0123456789",
        "192.0.2.77",
        "mail@example.com",
    ],
)
async def test_an_odd_or_secret_looking_option_key_is_not_repeated(site: Site, key: str) -> None:
    body = await _refused(site, arr(options={key: 1}))
    assert body["error"] == "This app has no such option."
    assert key not in str(body["error"])


async def test_a_secret_typed_in_the_form_as_an_option_key_is_not_repeated(site: Site) -> None:
    instance = arr(options={SECRET: 1})
    body = await _refused(site, instance)
    assert SECRET not in str(body["error"])
    assert body["error"] == "This app has no such option."


async def test_a_stored_secret_as_an_option_key_is_not_repeated(site: Site) -> None:
    # The running process holds the stored ones.
    redact.hold_for_process(redact.HeldSecrets([SECRET]))
    body = await _refused_after(site, arr("two", value="another-key-0002", options={SECRET: 1}))
    assert SECRET not in str(body["error"])
    assert body["error"] == "This app has no such option."


def test_a_refusal_with_no_rule_loses_its_place_and_keeps_its_words() -> None:
    error = ConfigError("instances[3] (radarr-4k): something the schema may add later")
    assert form_error(error) == ("Something the schema may add later", None)
    assert form_error(ConfigError("instances[0] (a): unknown kind 'x'")) == (
        "This kind of app is not known.",
        None,
    )
    assert form_error(ConfigError("instances[0] (a): unknown credential parts ['secretpart']")) == (
        "This app has no credential part of that name.",
        "credential",
    )


def test_a_text_that_has_no_place_is_not_given_one() -> None:
    assert form_error(ConfigError("config.yaml is not valid YAML (line 3)")) == (
        "config.yaml is not valid YAML (line 3)",
        None,
    )


# --- every wrong field at once, each with its key (#558) ----------------------------------------


def _problems(body: dict[str, object]) -> list[tuple[object, object, object]]:
    found = body["problems"]
    assert isinstance(found, list)
    return [(p["field"], p["key"], p["message"]) for p in found]


async def test_a_wrong_address_and_a_wrong_option_are_both_marked(site: Site) -> None:
    body = await _refused(site, arr(url="ftp://192.0.2.9", options={"page_size": "many"}))
    # What a page loaded before an upgrade reads stays the first problem.
    assert body["field"] == "url"
    assert str(body["error"]).startswith("The URL must start with http:// or https://")
    assert [(f, k) for f, k, _ in _problems(body)] == [("url", None), ("options", "page_size")]
    assert _problems(body)[1][2] == "Page size: must be a whole number"


async def test_an_address_a_missing_credential_and_an_option_are_all_marked(site: Site) -> None:
    instance = arr(url="not a url", options={"page_size": "many"})
    instance["credential"] = {}
    body = await _refused(site, instance)
    assert [(f, k) for f, k, _ in _problems(body)] == [
        ("url", None),
        ("credential", "api_key"),
        ("options", "page_size"),
    ]


async def test_one_wrong_field_has_one_problem_with_its_key(site: Site) -> None:
    instance = arr()
    instance["credential"] = {}
    body = await _refused(site, instance)
    assert _problems(body) == [("credential", "api_key", "Add the missing credential: api key.")]
    body = await _refused(site, arr(options={"timeout": 5}))
    assert _problems(body) == [("options", None, "This app has no option called 'timeout'.")]


async def test_a_refusal_with_no_field_has_no_problems(site: Site) -> None:
    body = await _refused(site, {**arr(), "kind": "nokind"})
    assert body.get("field") is None
    assert "problems" not in body


async def test_the_name_and_the_friendly_name_are_problems_too(site: Site) -> None:
    body = await _refused(site, arr(name="Not A Name"))
    assert body["field"] == "name"
    assert [(f, k) for f, k, _ in _problems(body)] == [("name", None)]


async def test_what_was_typed_in_a_credential_field_is_in_no_problem(site: Site) -> None:
    # The value typed as a credential is also, by a slip, an option's name and the address.
    body = await _refused(site, arr(url="ftp://192.0.2.9", options={SECRET: 1}))
    assert SECRET not in str(body)
    assert [(f, k) for f, k, _ in _problems(body)] == [("url", None), ("options", None)]


async def test_an_option_path_that_holds_the_typed_value_is_not_repeated(site: Site) -> None:
    body = await _refused(site, arr(options={"page_size": {SECRET: 1}}))
    assert SECRET not in str(body)
    assert body["field"] == "options"


def test_each_fault_of_an_instance_is_read_on_its_own() -> None:
    error = ConfigError(
        "instances[0] (a): url is required for fakearr",
        ("instances[0] (a): missing credential parts ['api_key', 'user']",),
    )
    assert [(p.field, p.key) for p in form_problems(error)] == [
        ("url", None),
        ("credential", "api_key"),
        ("credential", "user"),
    ]
    assert form_error(error) == ("A URL is required for this app.", "url")


async def test_an_address_the_server_refuses_is_sent_nowhere(site: Site) -> None:
    instance = arr(url="ftp://192.0.2.9", options={"page_size": "many"})
    async with site.client() as c:
        answer = await c.post("/api/v1/instances/test", json={"instance": instance})
        saved = await create(c, instance)
    assert answer.status_code == 400
    assert saved.status_code == 400
    assert site.net.requests == []


def test_an_option_path_that_is_what_was_typed_in_a_credential_field_is_not_repeated() -> None:
    typed = "typed_credential_value_0000"
    error = ConfigError(
        f"instances[0] (a): invalid options: {typed}: Input should be a valid integer"
    )
    sentence, field = form_error(error, [typed])
    assert (sentence, field) == ("An option is not valid.", "options")
    assert [(p.field, p.key, p.message) for p in form_problems(error, [typed])] == [
        ("options", None, "An option is not valid.")
    ]
    # A plain option name is kept, with its key.
    plain = ConfigError(
        "instances[0] (a): invalid options: page_size: Input should be a valid integer"
    )
    assert [(p.key, p.message) for p in form_problems(plain, [typed])] == [
        ("page_size", "Page size: must be a whole number")
    ]


async def test_an_unknown_part_and_a_missing_one_are_both_marked(site: Site) -> None:
    instance = arr()
    instance["credential"] = {"typed_secret_name": {"source": "stored", "value": "x-0000"}}
    body = await _refused(site, instance)
    assert [(f, k) for f, k, _ in _problems(body)] == [
        ("credential", None),
        ("credential", "api_key"),
    ]
    assert "typed_secret_name" not in str(body["problems"])


async def test_two_wrong_options_are_both_marked_and_only_a_known_one_has_a_key(
    site: Site,
) -> None:
    body = await _refused(site, arr(options={"page_size": "many", "bogus_option": 1}))
    assert [(f, k) for f, k, _ in _problems(body)] == [("options", "page_size"), ("options", None)]


async def test_a_name_that_is_not_the_apps_is_never_a_key(site: Site) -> None:
    body = await _refused(site, arr(options={"bogus_option": 1}))
    assert _problems(body) == [("options", None, "This app has no option called 'bogus_option'.")]


def test_a_key_is_given_by_the_schema_when_it_is_known_and_by_the_look_of_the_name_when_not() -> (
    None
):
    from fake_kinds import FAKE_KINDS

    schema = FAKE_KINDS["fakearr"]
    where = "instances[0] (a): "
    wrong = ConfigError(where + "invalid options: page_size: Input should be a valid integer")
    other = ConfigError(where + "invalid options: not_in_schema: Input should be a valid integer")
    # With the schema, a name it has is the key and one it has not is never one.
    assert [p.key for p in form_problems(wrong, (), schema)] == ["page_size"]
    assert [p.key for p in form_problems(other, (), schema)] == [None]
    # Without it, a plain name is the key; a name that looks like a secret is not.
    assert [p.key for p in form_problems(other)] == ["not_in_schema"]
    secret = ConfigError(where + "invalid options: Zq3Xw9Lm2Vb7Nc4Kj8Hd5Fg6Ts1: Input")
    assert [p.key for p in form_problems(secret)] == [None]
    parts = ConfigError(where + "missing credential parts ['api_key', 'other']")
    assert [p.key for p in form_problems(parts, (), schema)] == ["api_key", None]


def test_two_faults_in_one_option_are_one_problem() -> None:
    from mcparr.config import parse_config
    from mcparr.kinds import KINDS
    from mcparr.web.instances import kind_schemas

    document = {
        "instances": [
            {
                "kind": "docker",
                "name": "box",
                "url": "http://192.0.2.20:2375",
                "options": {"log_containers": ["-first", "-second"]},
            }
        ]
    }
    with pytest.raises(ConfigError) as caught:
        parse_config(document, kinds=kind_schemas(KINDS), tools=frozenset())
    assert caught.value.more == ()
    problems = form_problems(caught.value, (), kind_schemas(KINDS)["docker"])
    assert [(p.field, p.key) for p in problems] == [("options", "log_containers")]


async def test_a_wrong_name_does_not_hide_the_other_wrong_fields(site: Site) -> None:
    body = await _refused(
        site, arr(name="Bad Name!", url="ftp://192.0.2.9", options={"page_size": "many"})
    )
    assert body["field"] == "name"
    problems = body["problems"]
    assert isinstance(problems, list)
    assert [(p["field"], p["key"]) for p in problems] == [
        ("name", None),
        ("url", None),
        ("options", "page_size"),
    ]


async def test_a_wrong_name_and_a_wrong_friendly_name_are_both_marked(site: Site) -> None:
    body = await _refused(site, arr(name="Bad Name!", friendly_name="<b>x</b>", url="nope"))
    problems = body["problems"]
    assert isinstance(problems, list)
    assert [p["field"] for p in problems] == ["name", "friendly_name", "url"]


async def test_a_wrong_name_alone_is_still_one_problem_and_writes_nothing(site: Site) -> None:
    body = await _refused(site, arr(name="Bad Name!"))
    problems = body["problems"]
    assert isinstance(problems, list)
    assert [p["field"] for p in problems] == ["name"]
    assert body["suggestion"] == "bad-name"


async def test_a_wrong_name_on_a_test_names_the_rest_too(site: Site) -> None:
    async with site.client() as c:
        from test_web_instances import revision  # noqa: F401

        answer = await c.post(
            "/api/v1/instances/test",
            json={"instance": arr(name="Bad Name!", url="ftp://192.0.2.9")},
        )
    assert answer.status_code == 400
    assert [p["field"] for p in answer.json()["problems"]] == ["name", "url"]


async def test_an_empty_key_and_a_wrong_address_are_both_marked(site: Site) -> None:
    body = await _refused(site, arr(url="nope", value=""))
    assert [(p["field"], p["key"]) for p in cast(list[dict[str, Any]], body["problems"])] == [
        ("credential", "api_key"),
        ("url", None),
    ] or [(p["field"], p["key"]) for p in cast(list[dict[str, Any]], body["problems"])] == [
        ("url", None),
        ("credential", "api_key"),
    ]


async def test_a_stored_key_never_given_is_marked_with_the_address(site: Site) -> None:
    body = await _refused(site, arr(url="http://192.0.2.9:8989", value=None))
    assert [
        (p["field"], p["key"], p["message"]) for p in cast(list[dict[str, Any]], body["problems"])
    ] == [("credential", "api_key", "Enter a value for api key.")]


async def test_a_wrong_name_with_an_empty_key_marks_both(site: Site) -> None:
    body = await _refused(site, arr(name="Bad Name!", value=""))
    assert [p["field"] for p in cast(list[dict[str, Any]], body["problems"])] == [
        "name",
        "credential",
    ]


@pytest.mark.parametrize(("field", "value"), [("friendly_name", "x" * 300), ("name", "a" * 100)])
async def test_a_name_that_is_far_too_long_hides_no_other_fault(
    site: Site, field: str, value: str
) -> None:
    body = await _refused(site, arr(url="nope", **{field: value}))
    assert [p["field"] for p in cast(list[dict[str, Any]], body["problems"])] == [field, "url"]


def _seerr_refusal(rows: list[dict[str, object]]) -> ConfigError:
    instance = Instance(
        kind="seerr",
        name="requests",
        url="http://192.0.2.10:5055",
        credential={"api_key": EnvReference(env="SEERR_KEY")},
        options={"local_accounts": rows},
    )
    first, *more = instance_problems(instance, SEERR.schema, "instances[0] (requests)")
    return ConfigError(first, tuple(more))


def test_every_wrong_box_of_the_local_accounts_is_named_by_its_row_and_column() -> None:
    refused = _seerr_refusal(
        [{"seerr_user_id": 12, "person": "Ann"}, {"person": "pn-k3m9x2pq7"}, {"seerr_user_id": "x"}]
    )
    found = [(p.key, p.message) for p in form_problems(refused, (), SEERR.schema)]
    assert found == [
        (
            "local_accounts.0.person",
            "Local accounts, row 1, Person code: not a person code. Give pn- and 9 letters or "
            "digits, as tautulli_history shows it",
        ),
        ("local_accounts.1.seerr_user_id", "Local accounts, row 2, Seerr user ID: is required"),
        (
            "local_accounts.2.seerr_user_id",
            "Local accounts, row 3, Seerr user ID: give the whole number at the end of the "
            "user's page in Seerr",
        ),
        ("local_accounts.2.person", "Local accounts, row 3, Person code: is required"),
    ]


def test_a_local_account_listed_twice_is_said_at_the_second_rows_id() -> None:
    row = {"seerr_user_id": 12, "person": "pn-k3m9x2pq7"}
    refused = _seerr_refusal([row, {**row, "seerr_user_id": 15}, row])
    [problem] = form_problems(refused, (), SEERR.schema)
    assert (problem.field, problem.key) == ("options", "local_accounts.2.seerr_user_id")
    assert problem.message == (
        "Local accounts, row 3, Seerr user ID: the same Seerr user ID is there twice"
    )


def test_an_unknown_key_of_a_row_names_the_row_and_not_the_key() -> None:
    row = {"seerr_user_id": 12, "person": "pn-k3m9x2pq7"}
    refused = _seerr_refusal([row, {**row, "seerr_user_id": 15, "nickname": "x", "colour": "y"}])
    [problem] = form_problems(refused, (), SEERR.schema)
    assert (problem.field, problem.key) == ("options", "local_accounts")
    assert problem.message == "Local accounts, row 2: has a field this app does not know."
    assert form_error(refused)[0] == problem.message

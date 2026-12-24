"""A friendly name for an instance, beside its id (#468): the rules, the pages, and the answers an
assistant reads."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from kind_harness import BASE_URL, FakeContext
from pydantic import ValidationError
from test_web_instances import SECRET, Site, arr, create, revision, site

from mcparr.config import (
    FRIENDLY_NAME_RULE,
    ConfigError,
    Instance,
    clean_friendly_name,
    parse_config,
)
from mcparr.kinds import KINDS
from mcparr.kinds.common import choose_instance
from mcparr.safety import redact
from mcparr.tools.registry import BadArguments

pytestmark = pytest.mark.anyio

# The fixture of the Instances API tests, used here by name.
_FIXTURES = (site,)


# --- the rule ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Radarr UHD",
        "Película 4K",
        "電影 (UHD)",
        "Mom & Dad's \u2014 films",
        "x",
        "a" * 60,
        "  padded  ",
    ],
)
def test_a_friendly_name_may_hold_letters_of_any_language_spaces_and_common_signs(
    text: str,
) -> None:
    assert clean_friendly_name(text) == text.strip(" ")


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "a" * 61,
        "two\nlines",
        "tab\there",
        "bell\x07",
        "zero\u200bwidth",
        "line\u2028sep",
    ],
)
def test_a_friendly_name_is_one_line_of_text_of_1_to_60_characters(text: str) -> None:
    assert clean_friendly_name(text) is None
    with pytest.raises(ValidationError, match="1 to 60 characters"):
        Instance(kind="sonarr", name="tv", url=BASE_URL, friendly_name=text)


@pytest.mark.parametrize(
    "text",
    [
        "Family \U0001f468\u200d\U0001f469\u200d\U0001f467 movies",
        "\U0001f468\U0001f3fb\u200d\U0001f4bb dev",
        "\u2764\ufe0f\u200d\U0001f525 hot",
    ],
)
def test_a_joined_emoji_such_as_a_family_is_text(text: str) -> None:
    assert clean_friendly_name(text) == text


@pytest.mark.parametrize(
    "text",
    [
        "a\u200db",  # a joiner between letters
        "\u200dstart",
        "end\u200d",
        "\U0001f468\u200d",
        "x\u200e",  # a direction mark
        "x\u2066y",  # an isolate
        "x\ufeffy",  # a byte order mark
        "x\u00adx",  # a soft hyphen
        "x\u2060x",  # a word joiner
    ],
)
def test_any_other_invisible_character_is_refused(text: str) -> None:
    assert clean_friendly_name(text) is None


def test_names_that_look_alike_count_as_equal() -> None:
    # Full width letters, a different case, and doubled or odd spaces are the same name.
    for first, second in [
        ("Radarr UHD", "\uff32adarr uhd"),
        ("Living Room", "living   room"),
        ("TV", "\uff34\uff36"),
        ("Cafe", "CAF\u00c9".replace("\u00c9", "E")),
    ]:
        with pytest.raises(ConfigError, match="friendly name used twice"):
            _parse(_document(("one", first), ("two", second)))
    with pytest.raises(ConfigError, match="another instance's name"):
        _parse(_document(("tv", "\uff32adarr"), ("radarr", None)))


def _document(*pairs: tuple[str, str | None]) -> dict[str, Any]:
    entries = []
    for name, friendly in pairs:
        entry: dict[str, Any] = {
            "kind": "sonarr",
            "name": name,
            "url": BASE_URL,
            "credential": {"api_key": {"env": "K"}},
        }
        if friendly is not None:
            entry["friendly_name"] = friendly
        entries.append(entry)
    return {"instances": entries}


def _parse(document: dict[str, Any]) -> Any:
    return parse_config(
        document,
        kinds={name: kind.schema for name, kind in KINDS.items()},
        tools=frozenset(),
    )


def test_two_instances_cannot_share_a_friendly_name_whatever_its_case() -> None:
    with pytest.raises(ConfigError, match="friendly name used twice"):
        _parse(_document(("tv", "Living Room"), ("tv2", "living room")))


def test_a_friendly_name_cannot_be_another_instances_id_but_may_be_its_own() -> None:
    with pytest.raises(ConfigError, match="another instance's name"):
        _parse(_document(("tv", "Radarr"), ("radarr", None)))
    config = _parse(_document(("tv", "TV"), ("radarr", "radarr")))
    assert [i.friendly_name for i in config.instances] == ["TV", "radarr"]


def test_a_config_without_friendly_names_reads_as_before_and_writes_none() -> None:
    from mcparr.web.instances import config_document

    config = _parse(_document(("tv", None)))
    assert config.instances[0].friendly_name is None
    assert "friendly_name" not in config_document(config)["instances"][0]


def test_the_rule_is_said_in_words() -> None:
    assert "1 to 60 characters" in FRIENDLY_NAME_RULE


# --- the web interface ----------------------------------------------------------------------------


async def test_a_friendly_name_is_saved_listed_and_changes_nothing_else(site: Site) -> None:
    async with site.client() as c:
        await create(c, arr(friendly_name="Main Sonarr"))
        before = (await c.get("/api/v1/instances")).json()["instances"][0]
        stored = site.stored()
        bound = site.db.is_bound("stored:main.api_key", "http://192.0.2.10:8989")
        edited = await c.put(
            "/api/v1/instances/main",
            json={
                "revision": await revision(c),
                "instance": arr(value=None, friendly_name="Primary Sonarr"),
            },
        )
        after = (await c.get("/api/v1/instances")).json()["instances"][0]
    assert edited.status_code == 200
    assert (before["friendly_name"], after["friendly_name"]) == ("Main Sonarr", "Primary Sonarr")
    assert after["label"] == "Primary Sonarr"
    for key in ("name", "url", "enabled", "credential", "options", "confirmed"):
        assert after[key] == before[key], key
    assert site.stored() == stored
    assert site.db.is_bound("stored:main.api_key", "http://192.0.2.10:8989") is bound
    assert site.config()["instances"][0]["friendly_name"] == "Primary Sonarr"


async def test_an_empty_friendly_name_is_left_out(site: Site) -> None:
    async with site.client() as c:
        saved = await create(c, arr(friendly_name="   "))
    assert saved.status_code == 201
    assert "friendly_name" not in site.config()["instances"][0]
    assert saved.json()["instance"]["friendly_name"] is None
    assert saved.json()["instance"]["label"] is None


@pytest.mark.parametrize("text", ["two\nlines", "x" * 61])
async def test_a_bad_friendly_name_is_refused_in_words_at_its_field(site: Site, text: str) -> None:
    async with site.client() as c:
        refused = await create(c, arr(friendly_name=text))
    assert refused.status_code == 400
    assert refused.json()["error"] == FRIENDLY_NAME_RULE
    assert refused.json()["field"] == "friendly_name"
    assert not (site.data_dir / "config.yaml").exists() or not site.config().get("instances")


async def test_a_taken_friendly_name_or_an_instance_id_is_refused_at_its_field(site: Site) -> None:
    async with site.client() as c:
        await create(c, arr("one", friendly_name="Living Room"))
        twice = await create(c, arr("two", friendly_name="living room"))
        an_id = await create(c, arr("three", friendly_name="one"))
    assert twice.status_code == an_id.status_code == 400
    assert twice.json()["field"] == an_id.json()["field"] == "friendly_name"
    assert "Another instance has this friendly name" in twice.json()["error"]
    assert "name of another instance" in an_id.json()["error"]


async def test_a_friendly_name_with_a_stored_password_or_key_is_refused_without_repeating_it(
    site: Site,
) -> None:
    async with site.client() as c:
        # The value typed in the same save, before it is held.
        typed = await create(c, arr(friendly_name=f"Sonarr {SECRET}"))
        assert typed.status_code == 400
        assert typed.json()["field"] == "friendly_name"
        assert "contains a stored password or key" in typed.json()["error"]
        assert SECRET not in typed.text
        # A value held already (the running process holds the stored ones).
        redact.hold_for_process(redact.HeldSecrets([SECRET]))
        held = await create(c, arr("other", value=None, friendly_name=f"Key {SECRET}"))
        assert held.status_code == 400
        assert SECRET not in held.text
        assert held.json()["field"] == "friendly_name"
        # A name that holds only a user name is fine: it is not secret.
        redact.hold_for_process(redact.HeldSecrets([SECRET, "anna"], user_names=["anna"]))
        fine = await create(c, arr("third", value=SECRET, friendly_name="Anna"))
    assert fine.status_code == 201
    assert fine.json()["instance"]["friendly_name"] == "Anna"


WORD = "sonarr"  # a password that is an ordinary word


@pytest.mark.parametrize(
    "name",
    [
        "Sonarr 4K",
        "SONARR",
        "my sonarr",
        "Son&#97;rr 4K",
        "Son&#x61;rr",
        "\\u0073onarr",
        "%73onarr",
        "son%61rr",
    ],
)
async def test_a_name_the_pages_would_hide_is_refused_in_any_form_and_case(
    site: Site, name: str
) -> None:
    async with site.client() as c:
        redact.hold_for_process(redact.HeldSecrets([WORD]))
        refused = await create(c, arr(value=None, friendly_name=name))
    assert refused.status_code == 400
    assert refused.json()["field"] == "friendly_name"
    assert refused.json()["error"] == (
        "This name contains a stored password or key, so it would be hidden everywhere. "
        "Choose another name."
    )
    assert WORD not in refused.text.casefold().replace("stored password", "")
    assert not (site.data_dir / "config.yaml").exists() or not site.config().get("instances")


async def test_a_stored_user_name_or_an_address_in_a_name_is_still_saved(site: Site) -> None:
    async with site.client() as c:
        redact.hold_for_process(redact.HeldSecrets(["jason", WORD], user_names=["jason"]))
        saved = await create(c, arr(friendly_name="Jason's Plex"))
        address = await create(c, arr("two", friendly_name="Box at 192.0.2.10"))
    assert saved.status_code == 201
    assert address.status_code == 201


async def test_a_hand_written_name_with_a_password_leaves_the_form_empty_with_a_note(
    site: Site,
) -> None:
    async with site.client() as c:
        await create(c, arr())
        document = site.config()
        document["instances"][0]["friendly_name"] = "Sonarr 4K"
        (site.data_dir / "config.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")
        redact.hold_for_process(redact.HeldSecrets([WORD]))
        listed = (await c.get("/api/v1/instances")).json()["instances"][0]
    assert listed["friendly_name"] is None
    assert listed["friendly_name_hidden"] is True
    assert "sonarr" not in listed["label"].casefold()
    assert "REDACTED" in listed["label"]


async def test_a_held_credential_in_a_hand_written_friendly_name_is_hidden_on_every_page(
    site: Site,
) -> None:
    async with site.client() as c:
        await create(c, arr())
        document = site.config()
        document["instances"][0]["friendly_name"] = f"Sonarr {SECRET}"
        (site.data_dir / "config.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")
        redact.hold_for_process(redact.HeldSecrets([SECRET]))
        listed = (await c.get("/api/v1/instances")).json()["instances"][0]
        home = (await c.get("/api/v1/home")).json()
        activity = (await c.get("/api/v1/activity")).json()
    assert listed["friendly_name"] is None
    assert SECRET not in listed["label"]
    assert SECRET not in str(home["labels"])
    assert SECRET not in str(activity["labels"])
    assert listed["label"] in home["labels"].values()


async def test_the_activity_page_and_home_name_both(site: Site) -> None:
    async with site.client() as c:
        await create(c, arr(friendly_name="Main Sonarr"))
        await create(c, arr("plain"))
        activity = (await c.get("/api/v1/activity")).json()
        home = (await c.get("/api/v1/home")).json()
    assert activity["labels"] == home["labels"] == {"main": "Main Sonarr"}


# --- what an assistant learns ---------------------------------------------------------------------


def test_the_answer_that_asks_which_instance_lists_both_and_a_tool_takes_the_id_only() -> None:
    kind = KINDS["sonarr"]
    context = FakeContext(kind, kind.tools[0], {}, instances=["radarr-uhd", "radarr-hd"])
    context.friendly = {"radarr-uhd": "Radarr UHD"}
    with pytest.raises(BadArguments) as asked:
        choose_instance(context, "sonarr", None)
    assert str(asked.value) == (
        'name the sonarr instance to read: one of radarr-uhd ("Radarr UHD"), radarr-hd'
    )
    assert choose_instance(context, "sonarr", "radarr-uhd") == "radarr-uhd"
    with pytest.raises(Exception, match="no enabled sonarr instance named 'Radarr UHD'"):
        choose_instance(context, "sonarr", "Radarr UHD")


async def test_stack_health_gives_both_and_hides_a_held_credential_in_the_name(
    tmp_path: Path,
) -> None:
    from test_service_login import ENV, INSTANCE, Net, Stack, text

    password = ENV["QBT_PASS"]
    named = {**INSTANCE, "friendly_name": f"Torrents {password}"}
    stack = Stack(tmp_path, Net(), instance=named)
    result = await stack.call("stack_health")
    assert not result.is_error
    shown = text(result)
    assert password not in shown
    assert password not in json.dumps(result.structured_content)
    assert "Torrents" in shown
    assert str(INSTANCE["name"]) in shown
    [item] = (result.structured_content or {})["instances"]
    assert item["instance"] == INSTANCE["name"]
    assert item["friendly_name"].startswith("Torrents ")

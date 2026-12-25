"""One list of the apps' proper names (#463): every page that names an app takes it from the
server's kind labels."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_web_instances import Site, arr

from mcparr.cli import tool_names
from mcparr.config import NAME_RULE, ConfigError, parse_config
from mcparr.kinds import KINDS
from mcparr.web import instances as inst
from mcparr.web import masking as masking_page
from mcparr.web import tools as tools_page


def test_a_kind_is_named_by_its_label_and_an_unlabelled_one_by_its_word() -> None:
    assert inst.app_name("calibreweb") == "Calibre-Web"
    assert inst.app_name("kuma") == "Uptime Kuma"
    assert inst.app_name("not-a-kind") == "not-a-kind"


def test_every_page_that_names_an_app_uses_the_same_name() -> None:
    schemas = inst.kind_schemas(KINDS)
    config = parse_config({}, kinds=schemas, tools=tool_names(KINDS))
    for view in inst.kind_views(KINDS):
        assert view["title"] == inst.app_name(view["name"])
    for tool in tools_page.tool_views(KINDS, config):
        expected = "MCParr" if tool["service"] == "stack" else inst.app_name(tool["service"])
        assert tool["service_title"] == expected
    assert masking_page._title("bazarr") == "Bazarr"
    assert tools_page.tool_views(KINDS, config)[0]["service_title"]


def test_the_nearest_allowed_name_is_offered_and_an_allowed_one_is_not() -> None:
    from mcparr.config import is_name, suggest_name

    assert suggest_name("Radarr 4K") == "radarr-4k"
    assert suggest_name("  My_Plex!! ") == "my-plex"
    assert suggest_name("Café") == "cafe"
    assert suggest_name("x" * 40) == "x" * 32
    assert suggest_name("!!!") is None
    assert suggest_name("radarr-4k") is None
    assert is_name("radarr-4k")
    assert not is_name("Radarr 4K")
    assert not is_name("-a")


@pytest.mark.anyio
async def test_a_name_the_server_refuses_comes_back_with_words_and_a_suggestion(
    tmp_path: Path,
) -> None:
    site = Site(tmp_path)
    async with site.client() as c:
        kinds = (await c.get("/api/v1/kinds")).json()
        assert kinds["name_rule"] == NAME_RULE
        revision = (await c.get("/api/v1/instances")).json()["revision"]
        draft = arr(name="Radarr 4K")
        for path, body in (
            ("/api/v1/instances", {"revision": revision, "instance": draft}),
            ("/api/v1/instances/test", {"instance": draft}),
        ):
            response = await c.post(path, json=body)
            assert response.status_code == 400
            assert response.json() == {
                "error": NAME_RULE,
                "field": "name",
                "suggestion": "radarr-4k",
                "problems": [{"field": "name", "key": None, "message": NAME_RULE}],
            }
        taken = await c.post(
            "/api/v1/instances", json={"revision": revision, "instance": arr(name="radarr-4k")}
        )
        assert taken.status_code == 201


def test_a_log_destination_name_is_refused_in_words_and_not_as_a_pattern() -> None:
    schemas = inst.kind_schemas(KINDS)
    document = {"log_export": [{"name": "My Syslog", "host": "logs.example.com"}]}
    with pytest.raises(ConfigError) as caught:
        parse_config(document, kinds=schemas, tools=tool_names(KINDS))
    assert NAME_RULE in str(caught.value)
    assert "pattern" not in str(caught.value)


def test_a_settings_error_is_a_sentence_and_not_a_path_or_a_library_message() -> None:
    cases = {
        "config.yaml: server.port: Input should be less than or equal to 65535": (
            "Port: must be at most 65535"
        ),
        "config.yaml: server.bind: Value error, bind must be an IP address": (
            "bind must be an IP address"
        ),
        "config.yaml: log_export.2.max_bytes: Input should be greater than or equal to 480": (
            "Destination 3, max bytes: must be at least 480"
        ),
        "config.yaml: server.log_retention_days: Input should be a valid integer, no": (
            "Log retention days: must be a whole number"
        ),
    }
    for raw, sentence in cases.items():
        assert inst.plain(ConfigError(raw)) == sentence
    assert inst.plain(ConfigError("config.yaml is not valid YAML (line 3)")) == (
        "config.yaml is not valid YAML (line 3)"
    )


def test_every_kind_has_a_label_a_group_and_a_neutral_icon() -> None:
    """A new app gets its name, group and icon in the one list, or this fails."""
    from mcparr.kinds import KINDS

    missing = sorted(kind for kind in KINDS if kind not in inst.KIND_LABELS)
    assert missing == [], f"no entry in KIND_LABELS: {missing}"
    plain = sorted(k for k, label in inst.KIND_LABELS.items() if label.icon == "box")
    assert plain == [], f"no icon of their own: {plain}"
    assert {label.group for label in inst.KIND_LABELS.values()} <= set(inst.KIND_GROUPS)
    assert set(inst.KIND_LABELS) <= set(KINDS)

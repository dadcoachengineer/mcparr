"""One list of the apps' proper names (#463): every page that names an app takes it from the
server's kind labels."""

from __future__ import annotations

from mcparr.cli import tool_names
from mcparr.config import parse_config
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

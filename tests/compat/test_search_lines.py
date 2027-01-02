"""What 0.9.0 does with the lines about searches and approvals that this release writes to
``config.yaml``: ``docs/install.md``, "Upgrading to 0.10.0, and going back"."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from compat.folders import unpack
from compat.releases import Release, Server, Sonarr, this_release

OLD = "0.9.0"
SEARCH = "sonarr_search_episode"
APPROVE = "seerr_approve_request"
OTHER = "sonarr_set_monitored"


def confirmers(folder: Path) -> dict[str, Any]:
    config = yaml.safe_load((folder / "config.yaml").read_text())
    found: dict[str, Any] = config["writes"]["confirmers"]
    return found


def choose(server: Server, action: str, who: str) -> None:
    revision = server.web("GET", "/settings/writes")["revision"]
    changes = {"confirmers": {action: who}}
    server.web("PUT", "/settings/writes", revision=revision, changes=changes)


@pytest.mark.parametrize("line", [SEARCH, APPROVE])
@pytest.mark.parametrize("who", ["model", "person"])
def test_0_9_0_asks_for_everything_while_a_line_for_a_search_is_there(
    tmp_path: Path, sonarr: Sonarr, older: Callable[[str], Release], who: str, line: str
) -> None:
    folder = unpack(OLD, tmp_path / "data", sonarr.port)
    config = yaml.safe_load((folder.path / "config.yaml").read_text())
    config["writes"] = {"confirmers": {line: "model", OTHER: "model"}}
    (folder.path / "config.yaml").write_text(yaml.safe_dump(config))
    if who == "person":
        # Me, chosen on this release's page: the line stays.
        with this_release().serve(folder.path) as server:
            server.login(folder.password)
            choose(server, line, "person")
    assert confirmers(folder.path)[line] == who

    with older(OLD).serve(folder.path) as server:
        server.login(folder.password)
        view = server.web("GET", "/settings/writes")
        assert view["all_person"] is True
        assert {one["confirmer"] for one in view["confirmers"]} == {"person"}
        assert any(line in problem for problem in view["problems"])
        choose(server, OTHER, "person")
        assert confirmers(folder.path)[line] == who

    config = yaml.safe_load((folder.path / "config.yaml").read_text())
    del config["writes"]["confirmers"][line]
    (folder.path / "config.yaml").write_text(yaml.safe_dump(config))
    with older(OLD).serve(folder.path) as server:
        server.login(folder.password)
        view = server.web("GET", "/settings/writes")
        assert view["all_person"] is False
        assert view["problems"] == []


def test_0_9_0_says_one_line_about_a_search_that_is_switched_on(
    tmp_path: Path, sonarr: Sonarr, older: Callable[[str], Release]
) -> None:
    folder = unpack(OLD, tmp_path / "data", sonarr.port)
    config = yaml.safe_load((folder.path / "config.yaml").read_text())
    entry = {"local": True, "indexer": True, "actions": {SEARCH: True, OTHER: True}}
    config["writes"] = {"enabled": True, "instances": {"sonarr-main": entry}}
    (folder.path / "config.yaml").write_text(yaml.safe_dump(config))
    with older(OLD).serve(folder.path) as server:
        server.login(folder.password)
        view = server.web("GET", "/settings/writes")
    assert view["problems"] == [
        f"writes.instances.sonarr-main.actions.{SEARCH}: no action of this app has this name"
    ]
    assert view["all_person"] is False
    offered = [a["name"] for i in view["instances"] for a in i["actions"] if a["in_force"]]
    assert offered == [OTHER]

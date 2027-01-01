"""The upgrade from 0.7.1 and the way back to it, with changes switched on and a Journal that
both releases write. 0.7.1 runs for real from its tag (releases.py).

The Sonarr here takes the changes, so that each release records real ones of its own.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from compat.folders import Folder
from compat.releases import Release, Server, Sonarr, _Answer, message, this_release
from compat.steps import ACTION, await_offered, lost, make_token, rows, set_level
from compat.test_back import fresh

OLD = "0.7.1"
# An action that is new since 0.7.1, and the lists that 0.7.1 reads but has no page for.
NEW_ACTION = "sonarr_change_tags"
# As the page sends them: the containers' lists become ``writes.docker``.
LISTS: dict[str, Any] = {
    "tags": {"allowed": ["reviewed"], "protected": ["keep"]},
    "containers": {
        "docker-main": {
            "restartable": ["player"],
            "safe_to_bounce": ["player"],
            "essential": ["database"],
        }
    },
}


class TakingSonarr(Sonarr):
    """A made-up Sonarr with one series, which takes a change of it."""

    def __init__(self) -> None:
        super().__init__()
        self.RequestHandlerClass = _Taking
        self.series: dict[str, Any] = {
            "id": 7,
            "tvdbId": 900001,
            "title": "The Made-Up Lighthouse",
            "year": 2019,
            "monitored": True,
            "tags": [],
            "qualityProfileId": 1,
            "path": "/tv/The Made-Up Lighthouse",
        }


class _Taking(_Answer):
    server: TakingSonarr

    def do_GET(self) -> None:
        path = self.path.split("?")[0]
        body = {
            "/api/v3/series/7": self.server.series,
            "/api/v3/tag": [{"id": 1, "label": "reviewed"}],
            "/api/v3/qualityprofile": [{"id": 1, "name": "Any"}],
        }.get(path)
        if body is None:
            super().do_GET()
        else:
            self.answer(200, body)

    def do_PUT(self) -> None:
        self.server.writes.append(f"{self.command} {self.path}")
        sent = json.loads(self.rfile.read(int(self.headers["content-length"])))
        if "monitored" in sent:
            self.server.series["monitored"] = sent["monitored"]
        if sent.get("applyTags") == "add":
            self.server.series["tags"] = sent["tags"]
        self.answer(202, [self.server.series])

    def answer(self, status: int, body: object) -> None:
        sent = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(sent)))
        self.end_headers()
        self.wfile.write(sent)


@pytest.fixture
def taking() -> Iterator[TakingSonarr]:
    server = TakingSonarr()
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def put_writes(server: Server, changes: dict[str, Any]) -> None:
    revision = server.web("GET", "/settings/writes")["revision"]
    server.web("PUT", "/settings/writes", revision=revision, changes=changes)


def switched_on(server: Server, *actions: str, **more: Any) -> None:
    instance = {"classes": {"local": True}, "actions": dict.fromkeys(actions, True)}
    put_writes(server, {"enabled": True, "instances": {"sonarr-main": instance}, **more})


def with_changes(release: Release, data: Path, app_port: int) -> Folder:
    """A folder of ``release`` with monitoring switched on, given to the assistant, and a token
    that may use it."""
    folder = fresh(data, app_port, release)
    with release.serve(data) as server:
        server.login(folder.password)
        switched_on(server, ACTION, confirmers={ACTION: "model"})
        folder.tokens["changer"] = make_token(server, "changer")
        set_level(server, "changer", "local")
    return folder


def change(server: Server, token: str, tool: str, **arguments: Any) -> None:
    """One change, previewed and then made, as the assistant does both."""
    wanted = {"series_id": 7, "tvdb_id": 900001, **arguments}
    preview = server.call(token, tool, **wanted)
    assert not preview.get("isError"), preview
    code = preview["structuredContent"]["confirm_token"]
    done = server.call(token, tool, **wanted, confirm_token=code)
    assert not done.get("isError"), done
    assert done["structuredContent"]["status"] == "applied", done


def as_set(view: dict[str, Any]) -> dict[str, Any]:
    """What the Changes page says of Sonarr's monitoring: its switches and who confirms."""
    instance = next(i for i in view["instances"] if i["name"] == "sonarr-main")
    action = next(a for a in instance["actions"] if a["name"] == ACTION)
    return {
        "enabled": view["enabled"],
        "classes": instance["classes"],
        "action": {k: action[k] for k in ("on", "in_force", "asks_a_person")},
        "confirmer": next(c["confirmer"] for c in view["confirmers"] if c["name"] == ACTION),
    }


def listed(server: Server, token: str) -> Any:
    return message(server.wire(token, "modern")[1])["result"]["tools"]


def names(server: Server, token: str) -> set[str]:
    return {tool["name"] for tool in listed(server, token)}


def test_the_upgrade_from_0_7_1_keeps_the_changes_as_set_and_the_new_ones_off(
    tmp_path: Path, taking: TakingSonarr, older: Callable[[str], Release]
) -> None:
    old, new = older(OLD), this_release()
    data = tmp_path / "data"
    folder = with_changes(old, data, taking.port)
    token = folder.tokens["changer"]
    with old.serve(data) as server:
        server.login(folder.password)
        await_offered(server, token)
        change(server, token, ACTION, monitored=False)
        before_view = as_set(server.web("GET", "/settings/writes"))
        offered = {value: names(server, value) for value in folder.tokens.values()}
    assert taking.writes == ["PUT /api/v3/series/editor"]
    before = rows(data)
    assert {"sending", "settled", "config"} <= {row["event"] for row in before["journal"]}
    config, credentials = (data / "config.yaml").read_bytes(), (data / "credentials.json")
    kept = credentials.read_bytes()

    with new.serve(data) as server:
        server.login(folder.password)
        await_offered(server, token)
        for value, tools in offered.items():
            assert names(server, value) == tools
        view = server.web("GET", "/settings/writes")
        now = as_set(view)
        # The searches' class of changes is new here, and off.
        assert now["classes"].pop("indexer") is False
        assert now == before_view
        assert before_view["confirmer"] == "model"
        assert view["journal_locked"] is False
        assert view["problems"] == []
        instance = next(i for i in view["instances"] if i["name"] == "sonarr-main")
        assert [a["name"] for a in instance["actions"] if a["on"]] == [ACTION]
        assert len(instance["actions"]) > 1
        refused = server.call(
            token, NEW_ACTION, series_id=7, tvdb_id=900001, change="add", tags=["reviewed"]
        )
        assert refused["isError"], refused
        assert "no tool named" in refused["content"][0]["text"]
        assert not server.call(folder.tokens["default"], "sonarr_status").get("isError")
        # The wait after 0.7.1's change still counts: its Journal rows are read.
        early = server.call(token, ACTION, series_id=7, tvdb_id=900001, monitored=True)
        assert "a pause for this target" in early["content"][0]["text"], early
    assert taking.writes == ["PUT /api/v3/series/editor"]
    assert lost(before, data) == []
    assert (data / "config.yaml").read_bytes() == config
    assert credentials.read_bytes() == kept
    checked = new.run(data, "journal", "verify")
    assert checked.returncode == 0, checked.stderr


def test_0_7_1_opens_what_this_version_wrote(
    tmp_path: Path, taking: TakingSonarr, older: Callable[[str], Release]
) -> None:
    """The lists, an action 0.7.1 does not have, and Journal rows of both. 0.7.1 starts, keeps
    all of it through a save of its page, and reads the Journal. An action it does not know under
    ``confirmers`` makes it ask a person for every action, and say so."""
    old, new = older(OLD), this_release()
    data = tmp_path / "data"
    folder = with_changes(old, data, taking.port)
    token = folder.tokens["changer"]
    with new.serve(data) as server:
        server.login(folder.password)
        revision = server.web("GET", "/instances")["revision"]
        docker = {
            "kind": "docker",
            "name": "docker-main",
            "url": f"http://127.0.0.1:{taking.port}",
            "credential": {},
            "options": {},
        }
        server.web("POST", "/instances", revision=revision, instance=docker)
        switched_on(server, ACTION, NEW_ACTION, confirmers={NEW_ACTION: "model"}, **LISTS)
        await_offered(server, token)
        change(server, token, NEW_ACTION, change="add", tags=["reviewed"])
    assert taking.writes == ["PUT /api/v3/series/editor"]
    journal = rows(data)["journal"]
    assert NEW_ACTION in {row["tool"] for row in journal}

    checked = old.run(data, "check")
    assert checked.returncode == 0, checked.stderr
    checked = old.run(data, "journal", "verify")
    assert checked.returncode == 0, checked.stderr
    with old.serve(data) as server:
        server.login(folder.password)
        await_offered(server, token)
        assert NEW_ACTION not in names(server, token)
        view = server.web("GET", "/settings/writes")
        assert view["journal_locked"] is False
        said = "\n".join(view["problems"])
        assert f"no action is named '{NEW_ACTION}', so a person confirms every action" in said
        assert {c["confirmer"] for c in view["confirmers"]} == {"person"}
        entries = server.web("GET", "/journal?limit=100")["entries"]
        assert NEW_ACTION in {step["tool"] for entry in entries for step in entry["steps"]}
        put_writes(server, {"enabled": False})
        put_writes(server, {"enabled": True})
    assert lost({"journal": journal}, data) == []

    with new.serve(data) as server:
        server.login(folder.password)
        await_offered(server, token)
        assert NEW_ACTION in names(server, token)
        view = server.web("GET", "/settings/writes")
        assert view["problems"] == []
        said_now = {c["name"]: c["confirmer"] for c in view["confirmers"]}
        assert (said_now[ACTION], said_now[NEW_ACTION]) == ("model", "model")
        assert view["journal_locked"] is False
        for key, names_kept in LISTS["tags"].items():
            assert view["tags"][key] == names_kept, key
        containers = view["containers"][0]
        for key, names_kept in LISTS["containers"]["docker-main"].items():
            assert containers[key] == names_kept, key
    checked = new.run(data, "journal", "verify")
    assert checked.returncode == 0, checked.stderr

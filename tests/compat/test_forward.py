"""The upgrade: this version on a data folder that 0.5.0 made, and on one that 0.6.3 made.

Needs no git tag: the folders and 0.6.3's answers are the fixtures (folders.py). This version
ships an action, so "nothing is offered" is not true only because there is nothing to offer. The
tests of answers and of stdio run 0.6.3 beside it, and need its tag (releases.py).

The greeting and the list of tools are held to 0.6.3's bytes. A release that changes a tool or the
instructions on purpose has to change what this file expects, and say so: ``steps.as_now``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from compat.folders import Folder, answers, unpack
from compat.releases import OLDER, Release, Server, Sonarr, stdio, this_release
from compat.steps import (
    ACTION,
    as_now,
    await_offered,
    copy_of,
    lost,
    make_token,
    offered,
    rows,
    set_level,
    switch_changes,
)
from mcparr.tokens import current_tokens
from mcparr.writes.classes import Tier

KEPT_FILES = ("config.yaml", "credentials.json", "tokens.json")


def files(data: Path) -> dict[str, tuple[int, bytes]]:
    """Each file of the owner's settings that is there, with what tells a rewrite apart."""
    return {
        name: ((data / name).stat().st_ino, (data / name).read_bytes())
        for name in KEPT_FILES
        if (data / name).exists()
    }


def expected(version: str) -> dict[str, list[str]]:
    """0.6.3's answers, with this version in ``serverInfo`` and the changes made since."""
    return {
        era: [as_now(text.replace('"version":"0.6.3"', f'"version":"{version}"')) for text in sent]
        for era, sent in answers().items()
    }


@pytest.mark.parametrize("version", OLDER)
def test_the_upgrade_keeps_everything_and_every_token_only_reads(
    tmp_path: Path, sonarr: Sonarr, version: str
) -> None:
    folder = unpack(version, tmp_path / "data", sonarr.port)
    before, written = rows(folder.path), files(folder.path)
    # The fixture holds what the promise is about.
    for table in (
        "admin",
        "activity",
        "app_log",
        "sessions",
        "bindings",
        "masking_changes",
        "login_rejections",
        "tool_memory",
        "export_cursor",
    ):
        assert before[table], table
    assert version == "0.5.0" or all(
        before[table] for table in ("app_snapshot", "token_use", "token_name")
    )
    new = this_release()

    with new.serve(folder.path) as server:
        # Before any token is used, which would write a lost row of token_use again.
        assert lost(before, folder.path) == []
        for era, sent in expected(new.version).items():
            for name, token in folder.tokens.items():
                assert list(server.wire(token, era)) == sent, (name, era)
    assert lost(before, folder.path) == []
    assert files(folder.path) == written
    assert not list(folder.path.glob("journal.*"))

    with new.serve(folder.path) as server:
        # The session of before the upgrade still holds, and so does the password.
        kept = server.http.get("/api/v1/session", headers={"cookie": folder.cookie})
        assert kept.status_code == 200, kept.text
        server.login(folder.password)

        for name, token in folder.tokens.items():
            answer = server.call(token, "sonarr_status")
            assert not answer.get("isError"), (name, answer)
            assert ACTION not in server.tools(token), name
            refused = server.call(token, ACTION, series_id=1, tvdb_id=1, monitored=False)
            assert refused["isError"], name
        tokens = current_tokens(folder.path).tokens
        assert {t.name for t in tokens} == set(folder.tokens)
        assert {t.tier for t in tokens} == {Tier.READ}

        assert offered(server) == []
        view = server.web("GET", "/settings/writes")
        assert view["enabled"] is False
        assert view["has_actions"] is True

        history: list[Any] = server.web("GET", "/activity?limit=500")["entries"]
        assert {row["id"] for row in before["activity"]} <= {row["id"] for row in history}
        logs = server.web("GET", "/system/logs?limit=500")["records"]
        assert {row["message"] for row in before["app_log"]} <= {row["message"] for row in logs}
        general = server.web("GET", "/settings/general")["server"]
        assert general["activity_retention_days"] == 60
        masking = server.web("GET", "/settings/masking")["services"]
        shown = {v["kind"]: v["current"] for v in masking[0]["values"]}
        assert shown["file_path"] == "mask"
        switches = {t["name"]: t["enabled"] for t in server.web("GET", "/tools")["tools"]}
        assert switches["sonarr_calendar"] is False
    assert lost(before, folder.path) == []
    assert files(folder.path) == written

    every_token_of_before_stays_at_read(new, folder)


def every_token_of_before_stays_at_read(new: Release, folder: Folder) -> None:
    """With changes switched on, ``default`` included. A token made now and given the level is
    offered the action, so the others are not refused because nothing is."""
    with new.serve(folder.path) as server:
        server.login(folder.password)
        switch_changes(server, True)
        given = make_token(server, "changer")
        set_level(server, "changer", "local")

    with new.serve(folder.path) as server:
        await_offered(server, given)
        arguments = {"series_id": 1, "tvdb_id": 1, "monitored": False}
        assert "no tool named" not in said(server.call(given, ACTION, **arguments))
        for name, token in folder.tokens.items():
            for era, sent in expected(new.version).items():
                assert list(server.wire(token, era)) == sent, (name, era)
            assert ACTION not in server.tools(token), name
            refused = server.call(token, ACTION, **arguments)
            assert refused["isError"], name
            assert "no tool named" in said(refused), name


# What a token without a level asks, the action's own name among it.
CALLS: list[tuple[str, dict[str, Any]]] = [
    ("sonarr_status", {}),
    ("stack_health", {}),
    (ACTION, {"series_id": 1, "tvdb_id": 1, "monitored": False}),
    ("sonarr_no_such_tool", {}),
]
# What differs between two runs of one release: how long a call took.
TIMING = re.compile(r'(\\?"(?:latency_ms|ms)\\?":\s*)\d+')


# MCParr's own version, in serverInfo and in what stack_health says, escaped or not.
OWN_VERSION = re.compile(
    r'(\\?"(?:version|mcparr_version|installed_version)\\?":\s*\\?")0\.6\.3(?=\\?")'
)


def steady(text: str) -> str:
    """``text`` without the times it took."""
    return TIMING.sub(r"\g<1>0", text)


# Where changes are on, stack_health says why a caller without them has no change tool (#680).
WITHHELD = {
    "default_token": "Changes are switched on, but this token always stays read-only, so no tool "
    "for making changes is offered. To make changes, connect with another token and set its "
    "Level under Settings, Access in MCParr.",
    "stdio": "Changes are switched on, but MCParr makes none over stdio, so no tool for making "
    "them is offered. To make changes, connect over HTTP with a token and set its Level under "
    "Settings, Access in MCParr.",
}


def without_the_note(answer: str, why: str) -> str:
    """A ``stack_health`` answer without what it says of changes, which has to be there: as a line
    of the text, and in ``notes`` and ``changes_withheld`` of the structured result, both as sent
    and as copied into the text."""
    said = re.escape(json.dumps(WITHHELD[why])[1:-1])
    quote = r'\\?"'
    for pattern, times in (
        (rf"{quote}changes_withheld{quote}: ?{quote}{why}{quote}, ?", 2),
        (rf", ?{quote}{said}{quote}", 2),
        (rf"\\n{said}", 1),
    ):
        answer, found = re.subn(pattern, "", answer)
        assert found == times, pattern
    return answer


def as_version(text: str, version: str) -> str:
    """``text`` of 0.6.3 with ``version`` for its own. Only for the older release's answers, so
    that a wrong version in this one's shows."""
    return OWN_VERSION.sub(rf"\g<1>{version}", text)


@pytest.mark.parametrize("era", ["handshake", "modern"])
def test_stdio_answers_as_0_6_3_and_never_has_the_action(
    tmp_path: Path, sonarr: Sonarr, older: Callable[[str], Release], era: str
) -> None:
    old = older("0.6.3")
    new = this_release()
    folder = unpack("0.6.3", tmp_path / "data", sonarr.port)
    before = [
        as_now(as_version(steady(line), new.version))
        for line in stdio(old, copy_of(folder.path, "old"), era, *CALLS)
    ]
    assert len(before) == 2 + len(CALLS)
    upgraded = [steady(line) for line in stdio(new, folder.path, era, *CALLS)]
    assert upgraded == before

    # Then with everything an owner can switch on: stdio has no token and no level.
    with new.serve(folder.path) as server:
        server.login(folder.password)
        switch_changes(server, True)
        given = make_token(server, "changer")
        set_level(server, "changer", "local")
    with new.serve(folder.path) as server:
        await_offered(server, given)
    switched = [steady(line) for line in stdio(new, folder.path, era, *CALLS)]
    health = 2 + [name for name, _ in CALLS].index("stack_health")
    switched[health] = without_the_note(switched[health], "stdio")
    assert switched == before


@pytest.mark.parametrize("switched_on", [False, True], ids=["changes-off", "changes-on"])
def test_a_token_without_a_level_is_answered_as_by_0_6_3(
    tmp_path: Path, sonarr: Sonarr, older: Callable[[str], Release], switched_on: bool
) -> None:
    old = older("0.6.3")
    new = this_release()
    folder = unpack("0.6.3", tmp_path / "data", sonarr.port)
    token = folder.tokens["default"]

    def answers_of(release: Release, data: Path) -> list[str]:
        with release.serve(data) as server:
            server.await_token(token)
            return [
                steady(json.dumps(server.call(token, name, **arguments)))
                for name, arguments in CALLS
            ]

    before = [as_version(a, new.version) for a in answers_of(old, copy_of(folder.path, "old"))]
    if switched_on:
        with new.serve(folder.path) as server:
            server.login(folder.password)
            switch_changes(server, True)
    answered = answers_of(new, folder.path)
    if switched_on:
        health = [name for name, _ in CALLS].index("stack_health")
        answered[health] = without_the_note(answered[health], "default_token")
    assert answered == before


@pytest.mark.parametrize("missing", ["main", "class", "action", "level"])
def test_the_action_needs_the_main_switch_its_class_its_switch_and_the_level(
    tmp_path: Path, sonarr: Sonarr, missing: str
) -> None:
    new = this_release()
    folder = unpack("0.6.3", tmp_path / "data", sonarr.port)

    def switch(server: Server, without: str) -> None:
        revision = server.web("GET", "/settings/writes")["revision"]
        instance = {
            "classes": {"local": without != "class"},
            "actions": {ACTION: without != "action"},
        }
        changes = {"enabled": without != "main", "instances": {"sonarr-main": instance}}
        server.web("PUT", "/settings/writes", revision=revision, changes=changes)

    with new.serve(folder.path) as server:
        server.login(folder.password)
        switch(server, missing)
        token = make_token(server, "changer")
        if missing != "level":
            set_level(server, "changer", "local")

    with new.serve(folder.path) as server:
        server.await_token(token)
        for era, sent in expected(new.version).items():
            assert list(server.wire(token, era)) == sent, era
        refused = server.call(token, ACTION, series_id=1, tvdb_id=1, monitored=False)
        assert "no tool named" in said(refused)

        # The one part that was missing, and nothing else: now it is there.
        server.login(folder.password)
        if missing == "level":
            set_level(server, "changer", "local")
        else:
            switch(server, "")
        await_offered(server, token)
        assert server.tools(token) - server.tools(folder.tokens["default"]) == {ACTION}


def said(result: dict[str, Any]) -> str:
    text: str = result["content"][0]["text"]
    return text

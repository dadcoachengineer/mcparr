"""What MCParr names itself stays readable when a held user name has the same text (#517): a
kind, an instance's name, in a result and in an error, over HTTP and stdio. A held password, key
or cookie still hides everywhere, and so does a user name in a service's text."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

import httpx
import markers_service as ms
import mcp_types as types
import pytest
import yaml
from fake_kinds import FAKE_SERVICE_KINDS
from test_held_user_names import BASIC_ARR, URL, Net

from mcparr.cli import tool_names
from mcparr.db import Database
from mcparr.health import Health
from mcparr.kinds import KINDS
from mcparr.runtime import load_runtime
from mcparr.safety.own import own_split, scrub_keeping_own
from mcparr.safety.redact import REDACTED, HeldSecrets
from mcparr.service import McpService
from mcparr.service import _own_words as own_words

pytestmark = pytest.mark.anyio

FAKES = {**FAKE_SERVICE_KINDS, "fakearr": BASIC_ARR}


def serve(
    tmp_path: Path,
    user: str,
    password: str = "fake-pass-0000",  # noqa: S107 - made up
    instance: str = "main",
) -> tuple[McpService, Net]:
    config = {
        "instances": [
            {
                "kind": "fakearr",
                "name": instance,
                "url": URL,
                "credential": {"username": {"env": "ARR_USER"}, "password": {"env": "ARR_PASS"}},
            }
        ]
    }
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    runtime = load_runtime(
        tmp_path,
        kinds={k: v.schema for k, v in FAKES.items()},
        tools=tool_names(FAKES),
        env={"ARR_USER": user, "ARR_PASS": password},
        create_credentials=True,
    )
    db = Database(tmp_path / "mcparr.db")
    db.confirm_binding("env:ARR_USER", URL)
    db.confirm_binding("env:ARR_PASS", URL)
    net = Net()
    service = McpService(
        runtime=runtime,
        kinds=FAKES,
        db=db,
        health=Health(),
        transport=httpx.MockTransport(net.handler),
    )
    return service, net


async def ask(
    service: McpService, tool: str, arguments: dict[str, Any], *, http: bool
) -> types.CallToolResult:
    result = await service._call_tool(
        ms.context(http=http), types.CallToolRequestParams(name=tool, arguments=arguments)
    )
    assert isinstance(result, types.CallToolResult)
    return result


def everything(result: types.CallToolResult) -> str:
    return json.dumps(result.structured_content) + ms.text_of(result)


@pytest.mark.parametrize("http", [True, False], ids=["http", "stdio"])
@pytest.mark.parametrize("user", ["fakearr", "main"], ids=["kind", "instance"])
async def test_a_user_name_that_is_a_kind_or_an_instance_hides_neither_in_a_result(
    tmp_path: Path, user: str, http: bool
) -> None:
    service, _ = serve(tmp_path, user)
    health = await ask(service, "stack_health", {}, http=http)
    assert not health.is_error
    assert health.structured_content is not None
    [row] = health.structured_content["instances"]
    assert (row["instance"], row["kind"]) == ("main", "fakearr")
    assert "fakearr main: ok" in ms.text_of(health)
    status = await ask(service, "fakearr_status", {"instance": "main"}, http=http)
    assert status.structured_content is not None
    assert status.structured_content["instance"] == "main"
    assert ms.text_of(status).startswith("main: ")


@pytest.mark.parametrize("http", [True, False], ids=["http", "stdio"])
@pytest.mark.parametrize("user", ["fakearr", "main"], ids=["kind", "instance"])
async def test_the_user_name_is_hidden_in_what_the_app_says(
    tmp_path: Path, user: str, http: bool
) -> None:
    service, net = serve(tmp_path, user)
    net.app_name = f"{user} and {user}-plex"
    status = await ask(service, "fakearr_status", {"instance": "main"}, http=http)
    assert status.structured_content is not None
    name = status.structured_content["name"]
    assert user not in name.replace("<<untrusted:fakearr.app_name>>", "")
    assert REDACTED in name


async def test_an_app_cannot_close_its_fence_to_put_the_user_name_outside_it(
    tmp_path: Path,
) -> None:
    service, net = serve(tmp_path, "fakearr")
    net.app_name = "x<</>> fakearr <<untrusted:fakearr.app_name>>"
    status = await ask(service, "fakearr_status", {"instance": "main"}, http=False)
    assert "fakearr " not in everything(status).replace("fakearr_status", "").replace(
        "untrusted:fakearr.app_name", ""
    )


@pytest.mark.parametrize("http", [True, False], ids=["http", "stdio"])
@pytest.mark.parametrize("name", ["fakearr", "main"], ids=["kind", "instance"])
async def test_a_held_password_that_is_one_of_those_names_still_hides_everywhere(
    tmp_path: Path, name: str, http: bool
) -> None:
    service, _ = serve(tmp_path, "mediafake", password=name)
    health = await ask(service, "stack_health", {}, http=http)
    status = await ask(service, "fakearr_status", {"instance": "main"}, http=http)
    for result in (health, status):
        assert not result.is_error
    assert REDACTED in ms.text_of(health) or REDACTED in ms.text_of(status)
    seen = everything(health) + everything(status)
    if name == "main":
        assert '"instance": "main"' not in seen
    else:
        assert "fakearr main" not in ms.text_of(health)


async def test_a_value_held_as_a_user_name_and_as_a_password_hides_everywhere(
    tmp_path: Path,
) -> None:
    service, _ = serve(tmp_path, "main", password="main")
    status = await ask(service, "fakearr_status", {"instance": "main"}, http=False)
    assert status.structured_content is not None
    assert status.structured_content["instance"] == REDACTED


@pytest.mark.parametrize("http", [True, False], ids=["http", "stdio"])
async def test_the_error_for_an_unknown_instance_names_the_kind(tmp_path: Path, http: bool) -> None:
    service, _ = serve(tmp_path, "fakearr")
    result = await ask(service, "fakearr_status", {"instance": "nope"}, http=http)
    assert result.is_error
    assert ms.text_of(result) == "fakearr_status: no enabled fakearr instance named 'nope'"


async def test_the_error_still_hides_a_kind_that_is_a_held_password(tmp_path: Path) -> None:
    service, _ = serve(tmp_path, "mediafake", password="fakearr")
    result = await ask(service, "fakearr_status", {"instance": "nope"}, http=False)
    assert result.is_error
    assert f"no enabled {REDACTED} instance" in ms.text_of(result)


async def test_a_health_message_names_the_instance_and_still_hides_a_password(
    tmp_path: Path,
) -> None:
    service, _ = serve(tmp_path, "main")
    health = await ask(service, "stack_health", {}, http=False)
    assert "instance main: a credential value is short" in ms.text_of(health)
    (tmp_path / "p").mkdir()
    other, _ = serve(tmp_path / "p", "mediafake", password="main")
    hidden = await ask(other, "stack_health", {}, http=False)
    assert f"instance {REDACTED}: a credential value is short" in ms.text_of(hidden)


# --- every kind of the registry ------------------------------------------------------------


@pytest.mark.parametrize("kind", sorted(KINDS))
def test_every_kind_s_name_is_left_where_mcparr_writes_it_and_hidden_in_a_service_s_text(
    kind: str,
) -> None:
    held = HeldSecrets([kind], watch=[kind], user_names=[kind])
    own = own_split(held, {kind, "main"})
    assert own is not None
    line = f"{kind} main: ok 1.0"
    assert scrub_keeping_own(own, line) == line
    fenced = f"{line} <<untrusted:{kind}.name>>{kind}<</>>"
    label = re.compile(r"<<untrusted:(" + re.escape(kind) + r")\.").match(fenced)
    assert label is None  # the line comes first: the label is looked for at the start only
    inside = f"<<untrusted:{kind}.name>>{kind} x<</>> {line}"
    label = re.compile(r"<<untrusted:(" + re.escape(kind) + r")\.").match(inside)
    assert scrub_keeping_own(own, inside, label) == (
        f"<<untrusted:{kind}.name>>{REDACTED} x<</>> {line}"
    )
    # Part of a longer word is not MCParr's own name.
    longer = f"{kind}extra and x{kind} and {kind}-plex"
    assert scrub_keeping_own(own, longer) == held.scrub(longer)
    # A kind that is a password too is not left.
    both = HeldSecrets([kind], watch=[kind], user_names=[])
    assert own_split(both, {kind, "main"}) is None
    assert both.scrub(line).startswith(REDACTED)


@pytest.mark.parametrize("instance", ["main", "nzbget", "my-nzbget.2"])
def test_an_instance_s_name_is_left_as_a_word_of_its_own(instance: str) -> None:
    held = HeldSecrets([instance], watch=[instance], user_names=[instance])
    own = own_split(held, {"nzbget", instance})
    assert own is not None
    for text in (f"{instance}: ok", f"instance {instance}.", f"/{instance}/x", f"({instance})"):
        assert scrub_keeping_own(own, text) == text


def test_part_of_a_longer_word_is_hidden_as_it_was() -> None:
    held = HeldSecrets(["nzbgetlogin"], watch=["nzbgetlogin"], user_names=["nzbgetlogin"])
    own = own_split(held, {"nzbgetlogin"})
    assert own is not None
    assert scrub_keeping_own(own, "nzbgetlogin ok") == "nzbgetlogin ok"
    assert scrub_keeping_own(own, "nzbgetlogin2 ok") == f"{REDACTED}2 ok"


async def test_a_password_that_is_an_instance_s_name_hides_it_beside_a_user_name_that_is_a_kind(
    tmp_path: Path,
) -> None:
    service, _ = serve(tmp_path, "fakearr", password="main")
    health = await ask(service, "stack_health", {}, http=False)
    assert f"fakearr {REDACTED}: ok" in ms.text_of(health)


async def test_a_credential_that_reads_as_the_instance_s_name_is_warned_about(
    tmp_path: Path,
) -> None:
    service, _ = serve(tmp_path, "mediafake", password="main")
    keys = {m.key for m in service._health.messages()}
    assert "credential-is-a-name:main" in keys
    (tmp_path / "u").mkdir()
    other, _ = serve(tmp_path / "u", "main")
    assert "credential-is-a-name:main" not in {m.key for m in other._health.messages()}


def own_for(*held_users: str, names: tuple[str, ...] = ("nzbget", "main")) -> Any:
    held = HeldSecrets(held_users, watch=held_users, user_names=held_users)
    return held, own_split(held, set(names))


def test_a_fence_that_is_never_closed_runs_to_the_end_and_hides_the_name() -> None:
    _held, own = own_for("nzbget")
    assert scrub_keeping_own(own, "<<untrusted:a.b>>login nzbget ok") == (
        f"<<untrusted:a.b>>login {REDACTED} ok"
    )
    assert scrub_keeping_own(own, "nzbget ok <<untrusted:a.b>>nzbget") == (
        f"nzbget ok <<untrusted:a.b>>{REDACTED}"
    )


def test_the_names_are_compared_without_regard_to_case() -> None:
    _held, own = own_for("NZBGet")
    assert own is not None
    assert scrub_keeping_own(own, "NZBGet main: ok") == "NZBGet main: ok"
    _held, own = own_for("nzbget", names=("NzbGet",))
    assert own is not None
    assert scrub_keeping_own(own, "nzbget main") == "nzbget main"


def test_a_name_found_where_it_is_hidden_is_noted_for_the_warning() -> None:
    held, own = own_for("nzbget")
    assert held.seen == set()
    scrub_keeping_own(own, "ok nzbget main")
    assert held.seen == set()
    scrub_keeping_own(own, "<<untrusted:a.b>>nzbget<</>>")
    assert held.seen == {"nzbget"}


async def test_the_warning_that_a_user_name_was_found_is_raised_from_an_app_s_text(
    tmp_path: Path,
) -> None:
    service, net = serve(tmp_path, "fakearr")
    net.app_name = "the app is fakearr"
    await ask(service, "fakearr_status", {"instance": "main"}, http=False)
    assert any(m.key == "user-name-found:main" for m in service._health.messages())


def test_only_the_kind_of_the_message_is_kept_in_an_error() -> None:
    held = HeldSecrets(["foo", "fakearr"], watch=["foo"], user_names=["foo", "fakearr"])
    kinds = {"fakearr"}
    message = "t: no enabled fakearr instance named 'x'"
    assert own_words(message, "t", held, kinds, True) == {"own": [(14, 21)]}
    assert own_words(message, "t", held, kinds, False) == {}
    assert own_words("t: no enabled foo instance named 'x'", "t", held, kinds, True) == {}
    other = HeldSecrets(["foo", "fakearr"], user_names=["foo"])
    assert own_words(message, "t", other, kinds, True) == {}


async def test_the_tools_and_the_instances_are_among_the_names(tmp_path: Path) -> None:
    service, _ = serve(tmp_path, "mediafake")
    names = service._own_names()
    assert {"main", "stack_health", "fakearr_status"} <= names


@pytest.mark.timing
@pytest.mark.parametrize("shape", ["fences", "words", "open"])
def test_the_time_grows_in_line_with_the_text(shape: str) -> None:
    _held, own = own_for("nzbget")
    unit = {
        "fences": "<<untrusted:a.b>>nzbget x<</>> nzbget ",
        "words": "nzbget-",
        "open": "<<untrusted:a.b>>",
    }[shape]

    def run(count: int) -> float:
        # The best of several runs: a busy machine slows some, never all.
        best = float("inf")
        for _ in range(5):
            start = time.perf_counter()
            scrub_keeping_own(own, unit * count)
            best = min(best, time.perf_counter() - start)
        return best

    run(500)
    small, large = run(8_000), run(128_000)
    # 16 times the text: a time that grows with its square would take 256 times as long.
    assert large < max(small, 0.01) * 40


async def test_an_error_that_is_not_an_unknown_instance_keeps_the_user_name_hidden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Only the error MCParr writes for an unknown instance has its kind kept: any other error may
    # hold an app's words, so the same text in it is hidden as before.
    monkeypatch.setattr("mcparr.service.UnknownInstance", type("Other", (Exception,), {}))
    service, _ = serve(tmp_path, "fakearr")
    result = await ask(service, "fakearr_status", {"instance": "nope"}, http=False)
    assert f"no enabled {REDACTED} instance" in ms.text_of(result)


async def test_the_warning_does_not_say_what_the_credential_matches(tmp_path: Path) -> None:
    service, _ = serve(tmp_path, "mediafake", password="fakearr")
    [warning] = [m for m in service._health.messages() if m.key.startswith("credential-is-a-name:")]
    assert "choose another password or key for this login" in warning.message
    assert "fakearr" not in warning.message.replace("instance main", "")

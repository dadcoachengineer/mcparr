"""An app that works but has a tool it cannot serve yet (#479): ``setup_gaps`` says which, and
``stack_health`` returns it beside a state and warnings that stay what they were."""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx
import pytest
from kind_harness import BASE_URL, FAKE_PASSWORD, FAKE_USER, call
from pydantic import BaseModel

from mcparr.config import Instance, ToolDefault, Tools
from mcparr.kinds import KINDS
from mcparr.kinds.base import ServiceKind, ToolNeed
from mcparr.kinds.calibreweb import CALIBREWEB
from mcparr.kinds.docker import DOCKER
from mcparr.outbound.client import ServiceClient
from mcparr.service import allowed_for
from mcparr.setup_gaps import SetupGap, setup_gaps
from mcparr.tools.registry import BadArguments, ToolContext, ToolError, ToolMemory, Unreadable
from mcparr.tools.stack import StackHealth, StackSources, stack_health_tool

pytestmark = pytest.mark.anyio

NONE_OFF = Tools()


def calibre(name: str = "books", **options: Any) -> Instance:
    return Instance(kind="calibreweb", name=name, url=BASE_URL, options=options)


def docker(name: str = "socket", **options: Any) -> Instance:
    return Instance(kind="docker", name=name, url=BASE_URL, options=options)


def test_calibre_web_without_an_ingest_folder_is_a_gap() -> None:
    assert setup_gaps([calibre()], KINDS, NONE_OFF) == [
        SetupGap("books", "calibreweb", "calibreweb_ingest", "ingest_folder")
    ]


def test_an_ingest_folder_closes_the_gap() -> None:
    assert setup_gaps([calibre(ingest_folder="/ingest")], KINDS, NONE_OFF) == []


def test_docker_without_a_container_to_read_logs_of_is_a_gap_and_a_listed_one_is_not() -> None:
    assert [g.tool for g in setup_gaps([docker()], KINDS, NONE_OFF)] == ["docker_logs"]
    assert setup_gaps([docker(log_containers=[])], KINDS, NONE_OFF)[0].option == "log_containers"
    assert setup_gaps([docker(log_containers=["web"])], KINDS, NONE_OFF) == []


def test_a_tool_that_is_switched_off_needs_no_note() -> None:
    off = Tools(overrides={"calibreweb_ingest": ToolDefault.DISABLED})
    assert setup_gaps([calibre(), docker()], KINDS, off) == [
        SetupGap("socket", "docker", "docker_logs", "log_containers")
    ]
    everything_off = Tools(default=ToolDefault.DISABLED)
    assert setup_gaps([calibre(), docker()], KINDS, everything_off) == []
    # A switched-on override beats a default of off.
    back_on = Tools(
        default=ToolDefault.DISABLED, overrides={"calibreweb_ingest": ToolDefault.ENABLED}
    )
    assert [g.tool for g in setup_gaps([calibre()], KINDS, back_on)] == ["calibreweb_ingest"]


def test_an_instance_that_is_switched_off_has_no_gap() -> None:
    assert setup_gaps([calibre().model_copy(update={"enabled": False})], KINDS, NONE_OFF) == []


def test_options_that_do_not_validate_are_no_gap_and_no_error() -> None:
    assert setup_gaps([calibre(ingest_folder="relative"), calibre(bogus=1)], KINDS, NONE_OFF) == []


def test_a_kind_that_needs_nothing_and_an_unknown_kind_have_none() -> None:
    sonarr = Instance(kind="sonarr", name="tv", url=BASE_URL)
    other = Instance(kind="nothing-like-it", name="x", url=BASE_URL)
    assert setup_gaps([sonarr, other], KINDS, NONE_OFF) == []


def test_each_instance_has_its_own_gap_in_order() -> None:
    found = setup_gaps(
        [calibre("a"), calibre("b", ingest_folder="/x"), docker("c")], KINDS, NONE_OFF
    )
    assert [(g.instance, g.tool) for g in found] == [
        ("a", "calibreweb_ingest"),
        ("c", "docker_logs"),
    ]


def test_the_message_names_the_tool_and_the_option_and_says_the_app_is_fine() -> None:
    [gap] = setup_gaps([calibre()], KINDS, NONE_OFF)
    assert "calibreweb_ingest" in gap.message
    assert "ingest_folder" in gap.message
    assert "instance itself is not affected" in gap.message


def test_it_reads_the_configuration_and_nothing_else() -> None:
    # No client, no context and no file is passed: a web route can call it as it is.
    assert setup_gaps.__code__.co_varnames[: setup_gaps.__code__.co_argcount] == (
        "instances",
        "kinds",
        "tools",
    )


def test_a_kind_cannot_name_a_tool_or_an_option_it_does_not_have() -> None:
    def given(_: BaseModel) -> bool:
        return True

    with pytest.raises(ValueError, match="not one of its tools"):
        dataclasses.replace(
            CALIBREWEB, needs=(ToolNeed("calibreweb_nothing", "ingest_folder", given),)
        )
    with pytest.raises(ValueError, match="not one of its options"):
        dataclasses.replace(CALIBREWEB, needs=(ToolNeed("calibreweb_ingest", "nothing", given),))


def test_every_need_of_every_kind_is_a_tool_and_an_option_of_it() -> None:
    needing = {name: kind for name, kind in KINDS.items() if kind.needs}
    assert set(needing) == {"calibreweb", "docker"}
    for kind in needing.values():
        for need in kind.needs:
            assert need.tool in {tool.name for tool in kind.tools}
            assert need.option in kind.schema.options.model_fields


# --- the tools' own errors keep their class (#454)


async def test_the_tools_that_fail_for_it_fail_with_a_class_of_their_own() -> None:
    with pytest.raises(Unreadable, match="no ingest folder set") as raised:
        await call(CALIBREWEB, "calibreweb_ingest", {})
    assert raised.value.code == "unreadable"
    with pytest.raises(BadArguments, match="may not be read") as bad:
        await call(DOCKER, "docker_logs", {}, {"container": "web"}, options={})
    assert bad.value.code == "bad arguments"


# --- stack_health


class Context(ToolContext):
    def __init__(self, answers: Mapping[str, Any]) -> None:
        self._answers = answers
        self.sent: list[str] = []

    def client(self, instance: str) -> ServiceClient:
        kind = KINDS[next(i.kind for i in INSTANCES if i.name == instance)]
        allowed = allowed_for(stack_health_tool(StackSources(lambda: [], KINDS, list)), KINDS)
        creds = {"username": FAKE_USER, "password": FAKE_PASSWORD}
        return ServiceClient(
            instance,
            BASE_URL,
            kind.narrowed(allowed[kind.name]),
            headers=kind.headers(creds),
            transport=httpx.MockTransport(self._handle),
        )

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(request.url.path)
        return httpx.Response(200, json=self._answers[request.url.path])

    def instances(self, kind: str) -> list[str]:
        return []

    def friendly_names(self, kind: str) -> dict[str, str]:
        return {}

    def files(self, instance: str) -> list[Path]:
        raise ToolError("no files")

    def options(self, instance: str) -> BaseModel:
        raise ToolError("no options")

    def memory(self, instance: str) -> ToolMemory:
        raise ToolError("no memory")


INSTANCES: list[Instance] = []
ANSWERS = {"/opds/stats": {"books": 1}, "/version": {"Version": "27.3.1"}}


async def health(
    instances: list[Instance], tools: Tools = NONE_OFF, kinds: Mapping[str, ServiceKind] = KINDS
) -> tuple[StackHealth, Context]:
    INSTANCES[:] = instances
    sources = StackSources(lambda: instances, kinds, list, lambda: None, lambda: tools)
    spec = stack_health_tool(sources)
    context = Context(ANSWERS)
    output = await spec.run(context, spec.input_model())
    assert isinstance(output, StackHealth)
    return output, context


async def test_an_app_that_works_stays_ok_and_says_what_its_tool_lacks() -> None:
    output, context = await health([calibre()])
    [item] = output.instances
    assert item.state == "ok"
    assert item.detail is None
    assert item.reported is None
    assert [(i.tool, i.option) for i in item.incomplete] == [("calibreweb_ingest", "ingest_folder")]
    assert "instance itself is not affected" in item.incomplete[0].message
    # Only the probe was sent: no request for the sake of the note.
    assert context.sent == ["/opds/stats"]


async def test_the_note_is_no_warning_of_the_app_and_no_message() -> None:
    output, _ = await health([calibre()])
    text = output.text()
    # The first line is the one of an app with nothing missing: a note is no reason to worry.
    assert text.splitlines()[0] == "1 of 1 instances healthy; 0 health messages"
    assert "reporting warnings" not in text
    assert "not fully checked" not in text
    assert output.messages == []
    assert "calibreweb books: ok" in text
    assert "  not set up: calibreweb_ingest cannot be used until" in text
    assert "switch the tool off" in text


async def test_an_instance_with_nothing_missing_has_an_empty_list_and_no_line() -> None:
    output, _ = await health([calibre(ingest_folder="/ingest")])
    assert output.instances[0].incomplete == []
    assert "not set up" not in output.text()
    assert "needs an option set" not in output.text()


async def test_a_tool_switched_off_is_left_out_of_stack_health() -> None:
    off = Tools(overrides={"calibreweb_ingest": ToolDefault.DISABLED})
    output, _ = await health([calibre()], off)
    assert output.instances[0].incomplete == []
    assert "not set up" not in output.text()


async def test_the_note_stays_when_the_app_does_not_answer() -> None:
    # The gap is in the instance's options: it holds whatever the app does.
    instances = [calibre()]
    INSTANCES[:] = instances
    sources = StackSources(lambda: instances, KINDS, list, lambda: None, lambda: NONE_OFF)
    spec = stack_health_tool(sources)
    context = Context({})
    context._handle = lambda request: httpx.Response(503)  # type: ignore[method-assign]
    output = await spec.run(context, spec.input_model())
    assert isinstance(output, StackHealth)
    assert output.instances[0].state == "error"
    assert [i.tool for i in output.instances[0].incomplete] == ["calibreweb_ingest"]


async def test_two_instances_each_have_their_own_note() -> None:
    output, _ = await health([calibre("a"), docker("b"), calibre("c", ingest_folder="/x")])
    by_name = {i.instance: [n.tool for n in i.incomplete] for i in output.instances}
    assert by_name == {"a": ["calibreweb_ingest"], "b": ["docker_logs"], "c": []}
    assert output.text().splitlines()[0] == "3 of 3 instances healthy; 0 health messages"


async def test_the_note_is_in_the_structured_result_and_the_description_says_so() -> None:
    output, _ = await health([calibre()])
    dumped = output.model_dump(mode="json")
    assert dumped["instances"][0]["incomplete"][0]["tool"] == "calibreweb_ingest"
    spec = stack_health_tool(StackSources(lambda: [], KINDS, list))
    assert "incomplete" in spec.description
    assert "not affected" in spec.description


async def test_without_a_tool_list_every_tool_counts_as_on() -> None:
    sources = StackSources(lambda: [calibre()], KINDS, list, lambda: None)
    assert [g.tool for g in setup_gaps(sources.instances(), KINDS, sources.tools())] == [
        "calibreweb_ingest"
    ]

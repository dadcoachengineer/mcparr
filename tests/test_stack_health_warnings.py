"""``stack_health`` says what an app reports about itself (#450): counts, a few shortened texts,
the tool that shows more, and only stored results, in the same deadline as the probe."""

from __future__ import annotations

import inspect
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
from kind_harness import BASE_URL, FAKE_KEY
from pydantic import BaseModel

from mcparr.config import EnvReference, Instance
from mcparr.kinds import KINDS
from mcparr.kinds.base import ServiceKind
from mcparr.masking_policy import MaskPolicy
from mcparr.masking_policy import ValueKind as V
from mcparr.outbound.client import ServiceClient
from mcparr.safety import shown
from mcparr.service import allowed_for
from mcparr.tools import stack
from mcparr.tools.registry import ToolContext, ToolError, ToolMemory
from mcparr.tools.stack import (
    MAX_REPORTED,
    REPORTED_LENGTH,
    StackHealth,
    StackSources,
    run_probe,
    stack_health_tool,
)

pytestmark = pytest.mark.anyio

STATUS = {"version": "4.0.20.3014"}


def check(kind: str, message: str, source: str = "SomeCheck") -> dict[str, str]:
    return {"source": source, "type": kind, "message": message}


class Context(ToolContext):
    """The context ``stack_health`` gets: one client per instance, holding what the server gives
    it: the kind's probe and warning requests."""

    def __init__(
        self, kinds: Mapping[str, ServiceKind], answers: Mapping[str, Callable[..., Any]]
    ) -> None:
        self.kinds = kinds
        self.answers = answers
        self.paths: list[str] = []

    def client(self, instance: str) -> ServiceClient:
        kind = self.kinds[instance]
        allowed = allowed_for(stack_health_tool(self._sources()), KINDS)[kind.name]
        return ServiceClient(
            instance,
            BASE_URL,
            kind.narrowed(allowed),
            headers=kind.headers({"api_key": FAKE_KEY}),
            transport=httpx.MockTransport(lambda request: self._handle(instance, request)),
        )

    async def _handle(self, instance: str, request: httpx.Request) -> httpx.Response:
        self.paths.append(request.url.path)
        answer = self.answers[instance](request)
        if inspect.isawaitable(answer):
            answer = await answer
        assert isinstance(answer, httpx.Response)
        return answer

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

    def _sources(self) -> StackSources:
        return StackSources(lambda: [], KINDS, lambda: [], lambda: None)


async def health_of(
    apps: Mapping[str, tuple[str, Callable[..., Any]]], *, policy: MaskPolicy | None = None
) -> tuple[StackHealth, Context]:
    """``stack_health`` over apps given as ``{instance: (kind, answers)}``, in one call."""
    context = Context(
        {name: KINDS[kind] for name, (kind, _) in apps.items()},
        {name: answers for name, (_, answers) in apps.items()},
    )
    instances = [
        Instance(kind=kind, name=name, url=BASE_URL, credential={"api_key": EnvReference(env="K")})
        for name, (kind, _) in apps.items()
    ]
    spec = stack_health_tool(StackSources(lambda: instances, KINDS, lambda: [], lambda: None))
    if policy is None:
        output = await spec.run(context, spec.input_model())
    else:
        with shown.calling(policy, "stack"):
            output = await spec.run(context, spec.input_model())
            assert shown.kinds_line() is None
    assert isinstance(output, StackHealth)
    return output, context


async def health(
    kind_name: str, answers: Callable[..., Any], *, policy: MaskPolicy | None = None
) -> tuple[StackHealth, Context]:
    return await health_of({"main": (kind_name, answers)}, policy=policy)


def sonarr(health_answer: Any) -> Callable[..., Any]:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/system/status"):
            return httpx.Response(200, json=STATUS)
        if request.url.path.endswith("/health"):
            if isinstance(health_answer, int):
                return httpx.Response(health_answer)
            return httpx.Response(200, json=health_answer)
        return httpx.Response(404)

    return answer


async def test_an_app_that_reports_warnings_stays_ok_but_the_first_line_says_so() -> None:
    items = [
        check("ok", "fine"),
        check("notice", "Update available"),
        check("error", "Indexers unavailable: http://192.0.2.50/api?apikey=fake-api-key-1111"),
    ]
    output, context = await health("sonarr", sonarr(items))
    [one] = output.instances
    assert one.state == "ok"
    assert one.reported is not None
    assert (one.reported.warnings, one.reported.errors) == (1, 1)
    assert one.reported.see == "sonarr_status"
    assert [i.level for i in one.reported.items] == ["error", "warning"]
    first = output.text().splitlines()[0]
    assert first.startswith("0 of 1 instances healthy")
    assert "reporting warnings or errors" in first
    # Fenced as untrusted, and the key in the text is gone.
    message = one.reported.items[0].message or ""
    assert message.startswith("<<untrusted:sonarr.health.message>>")
    assert "fake-api-key-1111" not in output.text()
    # One request more than the probe, and no other.
    assert sorted(context.paths) == ["/api/v3/health", "/api/v3/system/status"]


async def test_one_warning_and_one_error_are_said_in_the_singular() -> None:
    items = [check("warning", "Slow"), check("error", "Broken")]
    output, _ = await health("sonarr", sonarr(items))
    [one] = output.instances
    assert one.reported is not None
    assert "reports 1 warning and 1 error" in output.text()
    assert "1 warnings" not in output.text()
    assert "1 errors" not in output.text()


@pytest.mark.parametrize(
    ("count", "words"),
    [(0, "0 health messages"), (1, "1 health message"), (2, "2 health messages")],
)
async def test_the_health_messages_are_counted_in_the_singular_for_one(
    count: int, words: str
) -> None:
    from mcparr.health import HealthMessage, Severity

    context = Context({"main": KINDS["sonarr"]}, {"main": sonarr([])})
    instances = [
        Instance(
            kind="sonarr", name="main", url=BASE_URL, credential={"api_key": EnvReference(env="K")}
        )
    ]
    held = [HealthMessage(f"k{n}", Severity.WARNING, f"message {n}") for n in range(count)]
    spec = stack_health_tool(StackSources(lambda: instances, KINDS, lambda: held, lambda: None))
    output = await spec.run(context, spec.input_model())
    assert isinstance(output, StackHealth)
    first = output.text().splitlines()[0]
    assert words in first
    assert "1 health messages" not in first


async def test_the_hint_does_not_name_a_tool_that_is_switched_off() -> None:
    from mcparr.config import ToolDefault, Tools

    context = Context({"main": KINDS["sonarr"]}, {"main": sonarr([check("warning", "Slow")])})
    instances = [
        Instance(
            kind="sonarr", name="main", url=BASE_URL, credential={"api_key": EnvReference(env="K")}
        )
    ]
    off = Tools(overrides={"sonarr_status": ToolDefault.DISABLED})
    spec = stack_health_tool(
        StackSources(lambda: instances, KINDS, lambda: [], lambda: None, lambda: off)
    )
    output = await spec.run(context, spec.input_model())
    assert isinstance(output, StackHealth)
    [one] = output.instances
    assert one.reported is not None
    assert "sonarr_status is switched off" in one.reported.see
    assert "sonarr_status shows them" not in output.text()


async def test_lidarr_reports_its_warnings_through_its_v1_health_route() -> None:
    items = [check("error", "Root folder missing: /music"), check("ok", "fine")]
    output, context = await health("lidarr", sonarr(items))
    [one] = output.instances
    assert one.state == "ok"
    assert one.reported is not None
    assert (one.reported.warnings, one.reported.errors, one.reported.see) == (0, 1, "lidarr_status")
    assert (one.reported.items[0].message or "").startswith("<<untrusted:lidarr.health.message>>")
    assert sorted(context.paths) == ["/api/v1/health", "/api/v1/system/status"]


async def test_an_app_with_no_warnings_is_healthy_and_says_none() -> None:
    output, _ = await health("sonarr", sonarr([check("ok", "fine")]))
    assert output.text().splitlines()[0].startswith("1 of 1 instances healthy; 0 health")
    assert output.instances[0].reported is not None
    assert output.instances[0].reported.warnings == 0


async def test_the_list_is_capped_and_each_text_is_cut() -> None:
    items = [check("warning", "x" * 900, f"Check{i}") for i in range(MAX_REPORTED + 3)]
    output, _ = await health("radarr", sonarr(items))
    reported = output.instances[0].reported
    assert reported is not None
    assert reported.warnings == MAX_REPORTED + 3
    assert len(reported.items) == MAX_REPORTED
    assert reported.more == 3
    assert all(len(i.message or "") < REPORTED_LENGTH + 120 for i in reported.items)
    assert "and 3 more" in output.text()


@pytest.mark.parametrize("answer", [500, {"not": "a list"}])
async def test_a_list_that_cannot_be_read_keeps_the_state_and_says_so(answer: Any) -> None:
    output, _ = await health("prowlarr", sonarr(answer))
    [one] = output.instances
    assert one.state == "ok"
    assert one.version == "4.0.20.3014"
    assert one.reported is not None
    assert not one.reported.read
    assert one.reported.see == "prowlarr_status"
    first = output.text().splitlines()[0]
    assert first.startswith("0 of 1 instances healthy")
    assert "1 not fully checked" in first


async def test_a_list_that_hangs_costs_the_state_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    # The status has to be read inside the limit too, so it leaves it time on a slow machine.
    monkeypatch.setattr(stack, "PROBE_DEADLINE_SECONDS", 2.0)

    async def slow(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/health"):
            await anyio.sleep(30)
        return httpx.Response(200, json=STATUS)

    output, _ = await health("sonarr", slow)
    [one] = output.instances
    assert one.state == "ok"
    assert one.reported is not None
    assert not one.reported.read


async def test_an_app_that_is_down_says_so_first_and_is_not_said_to_report() -> None:
    def down(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/health"):
            return httpx.Response(200, json=[check("warning", "an old list")])
        return httpx.Response(500)

    output, _ = await health("sonarr", down)
    [one] = output.instances
    assert one.state == "error"
    assert one.reported is None
    first = output.text().splitlines()[0]
    assert first.startswith("0 of 1 instances healthy")
    assert "reporting" not in first
    assert "old list" not in output.text()


async def test_bazarr_issues_are_warnings() -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"object": "/tv", "issue": "Missing folder"}]})

    output, context = await health("bazarr", answer)
    reported = output.instances[0].reported
    assert reported is not None
    assert reported.warnings == 1
    assert reported.see == "bazarr_status"
    assert context.paths == ["/api/system/health"] * 2


async def test_a_kind_without_such_a_list_has_none() -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"version": "1.0"})

    output, _ = await health("tautulli", answer)
    assert output.instances[0].reported is None


TEXT = "Missing folder /tv/Shows, indexer at http://192.0.2.50:8989/api"


async def test_an_app_that_shows_more_is_still_masked_as_the_defaults() -> None:
    shows = MaskPolicy(
        {"sonarr": frozenset({V.FILE_PATH, V.ADDRESS})},
        {"sonarr": frozenset({V.FILE_PATH, V.ADDRESS})},
    )
    output, _ = await health("sonarr", sonarr([check("warning", TEXT)]), policy=shows)
    assert "192.0.2.50" not in output.text()
    assert "[REDACTED" in output.text()
    assert "/tv/Shows" in output.text()  # a path is shown by default
    assert "Kinds shown" not in output.text()


async def test_an_app_that_hides_more_is_masked_by_its_own_setting() -> None:
    hides = MaskPolicy({"sonarr": frozenset()}, {"sonarr": frozenset({V.FILE_PATH})})
    output, _ = await health("sonarr", sonarr([check("warning", TEXT)]), policy=hides)
    assert "/tv/Shows" not in output.text()
    assert "192.0.2.50" not in output.text()


async def test_each_app_in_one_call_follows_its_own_setting() -> None:
    policy = MaskPolicy(
        {"sonarr": frozenset({V.FILE_PATH, V.ADDRESS}), "radarr": frozenset()},
        {"sonarr": frozenset({V.FILE_PATH, V.ADDRESS}), "radarr": frozenset({V.FILE_PATH})},
    )
    output, _ = await health_of(
        {
            "tv": ("sonarr", sonarr([check("warning", TEXT)])),
            "films": ("radarr", sonarr([check("warning", TEXT)])),
        },
        policy=policy,
    )
    tv, films = output.instances
    assert tv.reported is not None
    assert films.reported is not None
    assert "/tv/Shows" in (tv.reported.items[0].message or "")
    assert "/tv/Shows" not in (films.reported.items[0].message or "")
    assert "192.0.2.50" not in output.text()


async def test_an_app_whose_setting_cannot_be_read_has_its_paths_hidden(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(*_: object) -> None:
        raise RuntimeError("the policy cannot be read")

    monkeypatch.setattr(shown, "setting_for", broken)
    shows = MaskPolicy({"sonarr": frozenset({V.FILE_PATH, V.ADDRESS})}, {})
    output, _ = await health("sonarr", sonarr([check("warning", TEXT)]), policy=shows)
    reported = output.instances[0].reported
    assert reported is not None
    assert reported.items[0].message
    assert "/tv/Shows" not in output.text()
    assert "192.0.2.50" not in output.text()


def test_only_the_stack_tool_may_send_the_warning_request() -> None:
    spec = stack_health_tool(StackSources(lambda: [], KINDS, lambda: [], lambda: None))
    allowed = allowed_for(spec, KINDS)
    for name in ("sonarr", "radarr", "lidarr", "prowlarr"):
        # The root folders (a snapshot's free space, #537) are read of the first three only.
        places = {"rootfolder"} if name != "prowlarr" else set()
        assert allowed[name] == {"status", "health", *places}
        assert KINDS[name].probe_requests == ("status",)
    assert allowed["tautulli"] == frozenset(KINDS["tautulli"].probe_requests)


async def test_the_test_button_sends_no_more_than_the_probe() -> None:
    paths: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(200, json=STATUS)

    kind = KINDS["sonarr"]
    client = ServiceClient(
        "main",
        BASE_URL,
        kind.narrowed(kind.probe_requests),
        headers=kind.headers({"api_key": FAKE_KEY}),
        transport=httpx.MockTransport(answer),
    )
    result = await run_probe(kind, client, "main")
    assert result.state == "ok"
    assert result.warnings is None
    assert paths == ["/api/v3/system/status"]


def test_a_kind_declares_its_warnings_whole_or_not_at_all() -> None:
    import dataclasses

    with pytest.raises(ValueError, match="come together"):
        dataclasses.replace(KINDS["sonarr"], warnings_tool=None)
    with pytest.raises(ValueError, match="not on the request list"):
        dataclasses.replace(KINDS["sonarr"], warning_requests=("nope",))
    with pytest.raises(ValueError, match="not one of its tools"):
        dataclasses.replace(KINDS["sonarr"], warnings_tool="sonarr_nothing")


async def test_a_list_that_hangs_waits_only_its_own_limit_after_the_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(stack, "WARNINGS_SECONDS", 0.2)

    async def slow(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/health"):
            await anyio.sleep(30)
        return httpx.Response(200, json=STATUS)

    started = anyio.current_time()
    output, _ = await health("sonarr", slow)
    assert anyio.current_time() - started < 5
    assert output.instances[0].state == "ok"
    assert output.instances[0].reported is not None
    assert not output.instances[0].reported.read


async def test_a_failure_in_showing_the_list_does_not_fail_the_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(kind: ServiceKind, found: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr(stack, "_reported", broken)
    output, _ = await health("sonarr", sonarr([check("warning", "x")]))
    [one] = output.instances
    assert one.state == "ok"
    assert one.reported is not None
    assert not one.reported.read


async def test_an_instance_set_up_with_another_apps_address_and_key_is_an_error() -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"version": "4.0.20.3014", "appName": "Sonarr"})

    output, _ = await health("radarr", answer)
    [one] = output.instances
    assert one.state == "error"
    assert one.detail == "this is Sonarr, not Radarr: check the address and the key"
    assert one.version is None
    assert "this is Sonarr, not Radarr" in output.text()

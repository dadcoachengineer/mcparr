"""``stack_health``'s first line leaves a disabled instance out of the total (#696)."""

from __future__ import annotations

from typing import Any, cast

import pytest

from mcparr.config import Instance
from mcparr.kinds import KINDS
from mcparr.tools import stack
from mcparr.tools.registry import ToolContext

pytestmark = pytest.mark.anyio


class Context:
    def client(self, name: str) -> None:
        return None


def made(kind: str, name: str, *, enabled: bool = True) -> Instance:
    return Instance(kind=kind, name=name, url="http://192.0.2.1", enabled=enabled)


async def asked(
    monkeypatch: pytest.MonkeyPatch, configured: list[Instance], **arguments: str
) -> stack.StackHealth:
    async def probe(*_: Any, **__: Any) -> stack.ProbeResult:
        return stack.ProbeResult("ok", warnings=())

    monkeypatch.setattr(stack, "run_probe", probe)
    sources = stack.StackSources(
        instances=lambda: configured, kinds=KINDS, messages=list, installed_version=lambda: None
    )
    spec = stack.stack_health_tool(sources)
    output = await spec.run(cast(ToolContext, Context()), stack.HealthInput(**arguments))
    assert isinstance(output, stack.StackHealth)
    return output


MIXED = [
    made("sonarr", "sonarr-example"),
    made("radarr", "radarr-example"),
    made("docker", "docker-example", enabled=False),
]
ALL_OFF = [
    made("sonarr", "sonarr-example", enabled=False),
    made("docker", "docker-example", enabled=False),
]


@pytest.mark.parametrize(
    ("configured", "arguments", "first"),
    [
        (MIXED, {}, "2 of 2 instances healthy, 1 disabled; 0 health messages"),
        (MIXED[:2], {}, "2 of 2 instances healthy; 0 health messages"),
        (ALL_OFF, {}, "No instances checked, 2 disabled; 0 health messages"),
        (
            [*MIXED, made("sonarr", "sonarr-spare", enabled=False)],
            {"kind": "sonarr"},
            "Only kind sonarr was asked for: 1 of 1 instances healthy, 1 disabled; "
            "0 health messages. The other 2 weren't checked.",
        ),
        (
            MIXED,
            {"instance": "docker-example"},
            "Only instance docker-example was asked for: no instances checked, 1 disabled; "
            "0 health messages. The other 2 weren't checked.",
        ),
    ],
    ids=["some", "none", "all", "one kind", "the disabled one"],
)
async def test_the_first_line_names_disabled_instances_beside_the_total(
    monkeypatch: pytest.MonkeyPatch,
    configured: list[Instance],
    arguments: dict[str, str],
    first: str,
) -> None:
    output = await asked(monkeypatch, configured, **arguments)
    assert output.text().splitlines()[0] == first


async def test_a_disabled_instance_still_has_its_own_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = await asked(monkeypatch, MIXED)
    assert "docker docker-example: disabled" in output.text().splitlines()


async def test_a_cut_answer_counts_and_names_a_disabled_instance_as_no_problem(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    whole = await asked(monkeypatch, MIXED)
    cut = whole.first(2)
    assert cut.not_shown_with_problem == []
    assert cut.not_shown_well == ["docker docker-example"]
    lines = cut.text().splitlines()
    assert lines[0] == "2 of 2 instances healthy, 1 disabled; 0 health messages"
    assert "not shown, well or disabled: docker docker-example" in lines


@pytest.mark.parametrize(
    ("configured", "count"),
    [(MIXED[:2], 1), ([MIXED[2], *MIXED[:2]], 2)],
    ids=["none is disabled", "the disabled one is shown"],
)
async def test_a_cut_answer_says_disabled_only_of_an_instance_left_out(
    monkeypatch: pytest.MonkeyPatch, configured: list[Instance], count: int
) -> None:
    cut = (await asked(monkeypatch, configured)).first(count)
    assert "not shown, well: radarr radarr-example" in cut.text().splitlines()

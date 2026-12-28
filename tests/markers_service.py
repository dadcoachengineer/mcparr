"""A service with one fake kind whose tool returns the texts a test sets, masked as a kind on the
shared masker masks them (``text()`` with declared values, on two worker threads), for the tests
of numbered markers (#333). Called over HTTP as a client's call is, or as stdio's is."""

from __future__ import annotations

import json
import random
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import mcp_types as types
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from pydantic import BaseModel, ConfigDict
from starlette.requests import Request

from mcparr import left_out
from mcparr import service as service_module
from mcparr.cli import tool_names
from mcparr.config import KindSchema
from mcparr.db import Database
from mcparr.health import Health
from mcparr.kinds import common
from mcparr.kinds.base import ServiceKind
from mcparr.kinds.common import Paged, PagedInput, masking, text
from mcparr.masking_policy import ValueKind
from mcparr.runtime import Runtime, load_runtime
from mcparr.safety import markers
from mcparr.safety.masker import Category, Declared, Literal
from mcparr.safety.shown import declare, declared_names
from mcparr.service import McpService
from mcparr.tools.registry import ToolContext, ToolError, ToolSpec

KIND = "fakenum"
NAME_KINDS = {
    Category.TRACKER_NAME: ValueKind.TRACKER_NAME,
    Category.DISPLAY_NAME: ValueKind.DISPLAY_NAME,
    Category.DEVICE_NAME: ValueKind.DEVICE_NAME,
}


class NoOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Items(Paged):
    items_field = "items"

    items: list[str | None]
    note: str | None = None

    def text(self) -> str:
        return "\n".join(
            [f"{self.instance}: {self.returned} of {self.total}", *map(str, self.items)]
        )


@dataclass
class Case:
    """What the next call of the tool returns."""

    texts: Sequence[str] = ()
    declared: Sequence[Literal] = ()
    # The text of a ToolError the tool raises, after it has read its texts.
    error: str | None = None
    # A text kept apart from the list, masked first (the short form's and the structured's).
    note: str | None = None
    # A text put in the result as it is, which no masker has seen.
    raw_note: str | None = None
    max_length: int = 300
    # Seconds the tool waits after the call began, before it masks its texts.
    sleep: float = 0.0
    # The instance's name as the tool reports it (the configured one).
    instance: str = "main"
    delays: Sequence[float] = ()
    # Rows of the app's answer the tool leaves out as unreadable (#540).
    left_out: int = 0
    order: list[int] = field(default_factory=list)


CASE = Case()
POOL = anyio.CapacityLimiter(2)


def _mask(index: int, value: str, declared: Declared, max_length: int, case: Case) -> str | None:
    if case.delays:
        time.sleep(case.delays[index % len(case.delays)])
    case.order.append(index)  # the order the threads finished in: not the result's
    return text(KIND, "item", value, max_length=max_length, declared=declared)


async def read(context: ToolContext, arguments: PagedInput) -> Items:
    case = CASE
    # A tracker or a person's name is declared as a kind does, so a setting that shows it applies.
    for lit in case.declared:
        if lit.category in NAME_KINDS:
            declare(NAME_KINDS[lit.category], [lit.value])
    names = declared_names()
    declared = Declared(
        (
            *(lit for lit in case.declared if lit.category not in NAME_KINDS),
            *(names.literals if names is not None else ()),
        )
    )
    results: list[str | None] = [None] * len(case.texts)
    left_out.note(case.left_out)
    if case.sleep:
        await anyio.sleep(case.sleep)

    async def one(index: int, value: str) -> None:
        results[index] = await masking(POOL, _mask, index, value, declared, case.max_length, case)

    async with anyio.create_task_group() as group:
        for index, value in enumerate(case.texts):
            group.start_soon(one, index, value)
    note = case.raw_note or (
        text(KIND, "note", case.note, declared=declared) if case.note else None
    )
    if case.error is not None:
        raise ToolError(case.error)
    return Items(
        instance=case.instance,
        total=len(results),
        returned=len(results),
        truncated=False,
        items=results,
        note=note,
    )


FAKENUM = ServiceKind(
    schema=KindSchema(
        name=KIND,
        credential_parts=frozenset({"api_key"}),
        required_parts=frozenset(),
        options=NoOptions,
        url_required=False,
    ),
    request_list=None,
    probe=None,
    values=frozenset(
        {
            ValueKind.ADDRESS,
            ValueKind.EMAIL,
            ValueKind.USER_NAME,
            ValueKind.TRACKER_NAME,
            ValueKind.DISPLAY_NAME,
            ValueKind.DEVICE_NAME,
        }
    ),
    tools=(
        ToolSpec(
            name="fakenum_read",
            title="Fake texts",
            description="The texts a test sets.",
            service=KIND,
            input_model=PagedInput,
            output_model=Items,
            run=read,
            requests=(),
        ),
    ),
)
KINDS = {KIND: FAKENUM}


def load(
    data_dir: Path, key: str | None = None, name: str = "main", *, off: Sequence[str] = ()
) -> Runtime:
    config: dict[str, Any] = {"kind": KIND, "name": name}
    if key is not None:
        config["credential"] = {"api_key": {"env": "NUM_KEY"}}
    (data_dir / "config.yaml").write_text(
        json.dumps({"instances": [config], "tools": {"overrides": dict.fromkeys(off, "disabled")}}),
        encoding="utf-8",
    )
    return load_runtime(
        data_dir,
        kinds={k: v.schema for k, v in KINDS.items()},
        tools=tool_names(KINDS),
        env={"NUM_KEY": key} if key is not None else {},
        create_credentials=True,
    )


def make(
    data_dir: Path, key: str | None = None, name: str = "main", *, off: Sequence[str] = ()
) -> McpService:
    return McpService(
        runtime=load(data_dir, key, name, off=off),
        kinds=KINDS,
        db=Database(data_dir / "mcparr.db"),
        health=Health(),
    )


def context(*, http: bool) -> Any:
    """A request's context: over HTTP it holds the HTTP request, over stdio none."""
    return SimpleNamespace(
        protocol_version=next(iter(MODERN_PROTOCOL_VERSIONS)),
        session=SimpleNamespace(client_params=None),
        request=Request({"type": "http", "headers": [], "client": ("203.0.113.9", 50000)})
        if http
        else None,
    )


async def call(
    service: McpService,
    case: Case,
    *,
    http: bool = True,
    name: str = "fakenum_read",
    arguments: dict[str, Any] | None = None,
) -> types.CallToolResult:
    global CASE
    CASE = case
    result = await service._call_tool(
        context(http=http), types.CallToolRequestParams(name=name, arguments=arguments or {})
    )
    assert isinstance(result, types.CallToolResult)
    return result


def text_of(result: types.CallToolResult) -> str:
    [block] = result.content
    assert isinstance(block, types.TextContent)
    return block.text


# --- the order test, run again in a process of its own under each hash seed ---------------------


def distinct_results(service: McpService, runs: int, *, seed: int, one_stage: bool = False) -> int:
    """How many different results ``runs`` calls of 6 texts on 2 threads give, each call with
    delays that put the threads' work in another order. With ``one_stage``, the control: each
    text takes its numbers as it is masked, as the one-stage form would, and not at the end."""
    rng = random.Random(seed)  # noqa: S311 - test data
    texts = [f"{name} 192.0.2.{n} then 198.51.100.{n} " for n, name in enumerate("abcdef", 1)]
    seen: set[str] = set()
    names = vars(common)
    original = names["mark_runs_within"]
    finish = vars(service_module)["_numbered"]
    if one_stage:

        def early(*args: Any, **kwargs: Any) -> tuple[str, int]:
            out, at = original(*args, **kwargs)
            running = markers.active()
            if running is None:
                return out, at
            done: str = markers.Finisher(running).rewrite(out[:at])
            return done, len(done)

        names["mark_runs_within"] = early
        vars(service_module)["_numbered"] = lambda call, result, size: (result, size)

    async def go() -> None:
        for _ in range(runs):
            delays = [rng.random() * 0.003 for _ in texts]
            service.markers = markers.Table()
            result = await call(service, Case(texts=texts, delays=delays))
            seen.add(json.dumps(result.structured_content) + text_of(result))

    try:
        anyio.run(go)
    finally:
        names["mark_runs_within"] = original
        vars(service_module)["_numbered"] = finish
    return len(seen)


if __name__ == "__main__":
    import sys
    import tempfile

    with tempfile.TemporaryDirectory() as folder:
        found = distinct_results(
            make(Path(folder)),
            int(sys.argv[1]),
            seed=int(sys.argv[2]),
            one_stage=sys.argv[3] == "control",
        )
        sys.stdout.write(f"{found}\n")

"""A fake service kind for the server tests: a request list, a probe, headers and two tools."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field
from shipped_kinds import SHIPPED_KINDS

from mcparr.config import KindSchema
from mcparr.kinds.base import Folder, Probe, ServiceKind
from mcparr.outbound.client import ServiceClient
from mcparr.outbound.rules import RequestList, RequestRule
from mcparr.safety.fence import fence
from mcparr.tools.registry import (
    ToolContext,
    ToolInput,
    ToolOutput,
    ToolSpec,
    UnknownInstance,
)


class FakeArrOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    page_size: int = 50


class NoOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")


class FakeFileOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    folder: str = ""


FAKE_KINDS: Mapping[str, KindSchema] = {
    "fakearr": KindSchema(
        name="fakearr",
        credential_parts=frozenset({"api_key"}),
        required_parts=frozenset({"api_key"}),
        options=FakeArrOptions,
    ),
    "fakelogin": KindSchema(
        name="fakelogin",
        credential_parts=frozenset({"username", "password"}),
        required_parts=frozenset({"username", "password"}),
        options=NoOptions,
    ),
    "fakefile": KindSchema(
        name="fakefile",
        credential_parts=frozenset(),
        required_parts=frozenset(),
        options=FakeFileOptions,
        url_required=False,
    ),
}
FAKE_TOOLS: frozenset[str] = frozenset({"fakearr_status", "fakearr_queue", "stack_health"})


InstanceName = Annotated[str, Field(pattern=r"^[a-z0-9-]{1,32}$", max_length=32)]

FAKEARR_REQUESTS = RequestList(
    kind="fakearr",
    rules=(
        RequestRule("status", "GET", "/api/v3/system/status"),
        RequestRule("item", "GET", "/api/v3/item/{id}"),
    ),
)


async def probe(client: ServiceClient) -> Probe:
    response = await client.send("status")
    data = json.loads(response.content)
    return Probe(version=data.get("version") if isinstance(data, dict) else None)


def headers(credentials: Mapping[str, str]) -> Mapping[str, str]:
    return {"X-Api-Key": credentials["api_key"]}


class StatusInput(ToolInput):
    instance: InstanceName


class Status(ToolOutput):
    instance: str
    version: str | None
    name: str

    def text(self) -> str:
        return f"{self.instance}: {self.name} {self.version or ''}".strip()


async def status(context: ToolContext, arguments: StatusInput) -> Status:
    if arguments.instance not in context.instances("fakearr"):
        raise UnknownInstance(f"no enabled fakearr instance named {arguments.instance!r}")
    client = context.client(arguments.instance)
    try:
        response = await client.send("status")
    finally:
        await client.aclose()
    data = json.loads(response.content)
    return Status(
        instance=arguments.instance,
        version=data.get("version"),
        name=fence("fakearr", "app_name", str(data.get("appName", ""))),
    )


class ItemInput(ToolInput):
    instance: InstanceName
    id: Annotated[int, Field(ge=1, le=1_000_000)]


async def item_breaks(context: ToolContext, arguments: ItemInput) -> Status:
    raise RuntimeError("boom at http://192.0.2.10:8989/api/v3/item?apikey=fake-secret-0000")


FAKEARR = ServiceKind(
    schema=FAKE_KINDS["fakearr"],
    request_list=FAKEARR_REQUESTS,
    probe=probe,
    probe_requests=("status",),
    headers=headers,
    tools=(
        ToolSpec(
            name="fakearr_status",
            title="Fake status",
            description="The fake app's status.",
            service="fakearr",
            input_model=StatusInput,
            output_model=Status,
            run=status,
            requests=("status",),
        ),
        ToolSpec(
            name="fakearr_queue",
            title="Fake item",
            description="Always fails, to test the tool boundary.",
            service="fakearr",
            input_model=ItemInput,
            output_model=Status,
            run=item_breaks,
            requests=("item",),
        ),
    ),
)


def fakefile_paths(options: BaseModel) -> list[Path]:
    folder = getattr(options, "folder", "")
    return [Folder(folder)] if folder else []


FAKEFILE = ServiceKind(
    schema=FAKE_KINDS["fakefile"], request_list=None, probe=None, paths=fakefile_paths
)

FAKE_SERVICE_KINDS: Mapping[str, ServiceKind] = {
    "fakearr": FAKEARR,
    "fakefile": FAKEFILE,
    **SHIPPED_KINDS,
}
FAKE_SCHEMAS: Mapping[str, KindSchema] = {k: v.schema for k, v in FAKE_SERVICE_KINDS.items()}

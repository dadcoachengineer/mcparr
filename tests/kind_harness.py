"""Run a service kind's tools against hand-built responses, through the real guarded client.

:class:`FakeContext` gives a tool the same client the server would: one whose request list holds
only the rules the tool names, behind :class:`~mcparr.outbound.client.GuardedTransport`. So a tool
that tried any other request would fail here as it would against a real app (PRD rule R1).
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel

from mcparr.kinds.base import ServiceKind
from mcparr.outbound.client import ServiceClient
from mcparr.tools.registry import ToolContext, ToolError, ToolOutput, ToolSpec

BASE_URL = "http://192.0.2.10:8989"
FAKE_KEY = "fake-api-key-0000"

type Answer = object | Callable[[httpx.Request], httpx.Response]


class FakeContext(ToolContext):
    def __init__(
        self,
        kind: ServiceKind,
        tool: ToolSpec,
        answers: Mapping[str, Answer],
        instances: Sequence[str] = ("main",),
        files: Sequence[Path] = (),
    ) -> None:
        self._kind = kind
        self._files = list(files)
        self._tool = tool
        self._answers = answers
        self._instances = list(instances)
        self.sent: list[httpx.Request] = []

    def instances(self, kind: str) -> list[str]:
        return list(self._instances) if kind == self._kind.name else []

    def files(self, instance: str) -> list[Path]:
        if instance not in self._instances:
            raise ToolError(f"no enabled instance named {instance!r}")
        if self._kind.paths is None:
            raise ToolError(f"{self._kind.name} instance {instance!r} is not read from files")
        return list(self._files)

    def client(self, instance: str) -> ServiceClient:
        if instance not in self._instances:
            raise ToolError(f"no enabled instance named {instance!r}")
        assert self._kind.request_list is not None
        narrowed = dataclasses.replace(
            self._kind.request_list,
            rules=tuple(r for r in self._kind.request_list.rules if r.name in self._tool.requests),
        )
        return ServiceClient(
            instance,
            BASE_URL,
            narrowed,
            headers=self._kind.headers({"api_key": FAKE_KEY}),
            transport=httpx.MockTransport(self._handle),
        )

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(request)
        answer = self._answers.get(request.url.path)
        if answer is None:
            return httpx.Response(404)
        if callable(answer):
            response: httpx.Response = answer(request)
            return response
        if isinstance(answer, bytes):
            return httpx.Response(200, content=answer)
        return httpx.Response(200, json=answer)


def tool(kind: ServiceKind, name: str) -> ToolSpec:
    return next(t for t in kind.tools if t.name == name)


async def call(
    kind: ServiceKind,
    name: str,
    answers: Mapping[str, Answer],
    arguments: Mapping[str, Any] | None = None,
    instances: Sequence[str] = ("main",),
    files: Sequence[Path] = (),
) -> tuple[ToolOutput, FakeContext]:
    spec = tool(kind, name)
    context = FakeContext(kind, spec, answers, instances, files)
    # As the server does: arguments arrive as JSON and are validated as JSON.
    model: BaseModel = spec.input_model.model_validate_json(json.dumps(dict(arguments or {})))
    output = await spec.run(context, model)
    assert isinstance(output, spec.output_model)
    # The text form is built without failing, and the result is JSON as the server sends it.
    assert isinstance(output.text(), str)
    json.dumps(output.model_dump(mode="json"))
    return output, context


def dumped(output: ToolOutput) -> str:
    return json.dumps(output.model_dump(mode="json"))

"""Run a service kind's tools against hand-built responses, through the real guarded client.

:class:`FakeContext` gives a tool the same client the server would: one whose request list holds
only the rules the tool names, behind :class:`~mcparr.outbound.client.GuardedTransport`. So a tool
that tried any other request would fail here as it would against a real app (PRD rule R1).

A kind with a login logs in through a real :class:`~mcparr.outbound.login.LoginGate`, whose stored
rejections are :attr:`FakeContext.rejected`; the login is answered by ``answers`` like any request,
and by :data:`LOGIN_OK` if they leave it out.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel

from mcparr.kinds.base import ServiceKind
from mcparr.outbound.client import ServiceClient
from mcparr.outbound.login import LoginGate
from mcparr.tools.registry import ToolContext, ToolError, ToolOutput, ToolSpec

BASE_URL = "http://192.0.2.10:8989"
FAKE_KEY = "fake-api-key-0000"
FAKE_USER = "fake-user"
FAKE_PASSWORD = "fake-password-0000"
FAKE_SESSION = "fake-session-0000"


def LOGIN_OK(_: httpx.Request) -> httpx.Response:
    return httpx.Response(200, text="Ok.", headers={"set-cookie": f"SID={FAKE_SESSION}; HttpOnly"})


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
        self.rejected = False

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
        login: LoginGate | None = None
        credentials = {part: FAKE_KEY for part in self._kind.schema.credential_parts}
        if self._kind.login is not None:
            credentials = {"username": FAKE_USER, "password": FAKE_PASSWORD}
            login = LoginGate(
                form=self._kind.login,
                credentials=credentials,
                is_rejected=lambda: self.rejected,
                record_rejection=self._reject,
            )
        return ServiceClient(
            instance,
            BASE_URL,
            self._kind.narrowed(self._tool.requests),
            headers=self._kind.headers(credentials),
            transport=httpx.MockTransport(self._handle),
            login=login,
        )

    def _reject(self) -> None:
        self.rejected = True

    def _login_path(self) -> str | None:
        if self._kind.login is None or self._kind.request_list is None:
            return None
        rule = next(r for r in self._kind.request_list.rules if r.name == self._kind.login.rule)
        return rule.path

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(request)
        answer = self._answers.get(request.url.path)
        if answer is None and request.url.path == self._login_path():
            answer = LOGIN_OK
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

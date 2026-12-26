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
from collections.abc import Callable, Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel

from mcparr import download_code, person_code
from mcparr.kinds.base import ServiceKind
from mcparr.outbound.client import ServiceClient
from mcparr.outbound.login import LoginGate, SessionCache
from mcparr.tools.registry import (
    MAX_MEMORY_KEY,
    MAX_MEMORY_VALUE,
    STRUCTURED_HEADING,
    ToolContext,
    ToolError,
    ToolMemory,
    ToolOutput,
    ToolSpec,
    result_text,
)

# The installation secret a call derives download codes from (mcparr.download_code).
TEST_SECRET = bytes(range(32))
BASE_URL = "http://192.0.2.10:8989"
FAKE_KEY = "fake-api-key-0000"
FAKE_USER = "fake-user"
FAKE_PASSWORD = "fake-password-0000"
FAKE_SESSION = "fake-session-0000"


def LOGIN_OK(_: httpx.Request) -> httpx.Response:
    return httpx.Response(200, text="Ok.", headers={"set-cookie": f"SID={FAKE_SESSION}; HttpOnly"})


type Answer = object | Callable[[httpx.Request], httpx.Response]
# An instance of another kind a tool reads: its kind, and its answers by path.
type Other = tuple[ServiceKind, Mapping[str, Answer]]


class DictMemory(ToolMemory):
    """A tool memory in a dict, its values kept as JSON text, as the database keeps them."""

    def __init__(self) -> None:
        self.kept: dict[str, str] = {}
        self.writes = 0
        self.full = False

    async def read(self, prefix: str) -> dict[str, object]:
        return {k: json.loads(v) for k, v in self.kept.items() if k.startswith(prefix)}

    async def write(self, items: Mapping[str, object]) -> None:
        self.writes += 1
        if self.full:
            raise ToolError("main: MCParr keeps no more for this instance")
        for key, value in items.items():
            # The limits MCParr's own memory enforces, so a value it would refuse fails here too.
            if not 0 < len(key) <= MAX_MEMORY_KEY:
                raise ToolError("a value to keep is too large")
            if len(json.dumps(value, separators=(",", ":")).encode()) > MAX_MEMORY_VALUE:
                raise ToolError("a value to keep is too large")
            self.kept[key] = json.dumps(value, allow_nan=False)

    async def forget(self, keys: Collection[str]) -> None:
        for key in keys:
            self.kept.pop(key, None)


class FakeContext(ToolContext):
    def __init__(
        self,
        kind: ServiceKind,
        tool: ToolSpec,
        answers: Mapping[str, Answer],
        instances: Sequence[str] = ("main",),
        files: Sequence[Path] = (),
        others: Mapping[str, Other] | None = None,
        options: Mapping[str, Any] | None = None,
        credentials: Mapping[str, str] | None = None,
        memory: ToolMemory | None = None,
        other_options: Mapping[str, Mapping[str, Any]] | None = None,
        sessions: SessionCache | None = None,
    ) -> None:
        """``other_options`` holds the options of instances in ``others``, by instance;
        ``sessions`` is the cache a kind whose login gives a token with an end time keeps it in,
        shared by every client the context makes, as the server's is."""
        self.sessions = sessions if sessions is not None else SessionCache()
        self._kind = kind
        self._other_options = dict(other_options or {})
        self._memory = memory if memory is not None else DictMemory()
        self._credentials = dict(credentials) if credentials is not None else None
        self._options = dict(options or {})
        self._others = dict(others or {})
        self.read_from: list[tuple[str, httpx.Request]] = []
        self._files = list(files)
        self._tool = tool
        self._answers = answers
        self._instances = list(instances)
        self.sent: list[httpx.Request] = []
        self.rejected = False
        # Friendly names by instance name, for tests of the answers that name both (#468).
        self.friendly: dict[str, str] = {}

    def friendly_names(self, kind: str) -> dict[str, str]:
        return dict(self.friendly) if kind == self._kind.name else {}

    def instances(self, kind: str) -> list[str]:
        if kind == self._kind.name:
            return list(self._instances)
        return [name for name, (other, _) in self._others.items() if other.name == kind]

    def files(self, instance: str) -> list[Path]:
        if instance not in self._instances:
            raise ToolError(f"no enabled instance named {instance!r}")
        if self._kind.paths is None:
            raise ToolError(f"{self._kind.name} instance {instance!r} is not read from files")
        return list(self._files)

    def options(self, instance: str) -> BaseModel:
        if instance in self._others:
            # As the server does: another kind's options only for a tool that reads that kind.
            kind, _ = self._others[instance]
            if kind.name not in dict(self._tool.reads):
                raise ToolError(f"this tool does not read {kind.name} instances")
            return kind.schema.options.model_validate(self._other_options.get(instance, {}))
        if instance not in self._instances:
            raise ToolError(f"no enabled instance named {instance!r}")
        return self._kind.schema.options.model_validate(self._options)

    def memory(self, instance: str) -> ToolMemory:
        if instance not in self._instances:
            raise ToolError(f"no enabled instance named {instance!r}")
        return self._memory

    def client(self, instance: str) -> ServiceClient:
        if instance in self._others:
            return self._other_client(instance)
        if instance not in self._instances:
            raise ToolError(f"no enabled instance named {instance!r}")
        login: LoginGate | None = None
        credentials = {part: FAKE_KEY for part in self._kind.schema.credential_parts}
        if self._kind.login is not None:
            credentials = {"username": FAKE_USER, "password": FAKE_PASSWORD}
        if self._credentials is not None:
            credentials = self._credentials
        if self._kind.login is not None and self._kind.login.applies_to(credentials):
            login = LoginGate(
                form=self._kind.login,
                credentials=credentials,
                is_rejected=lambda: self.rejected,
                record_rejection=self._reject,
                sessions=self.sessions,
                session_key="fake-credential",
            )
        return ServiceClient(
            instance,
            BASE_URL,
            self._kind.narrowed(self._tool.requests),
            headers=self._kind.headers(credentials),
            body_credentials=self._kind.body_credentials(credentials),
            max_response_bytes=self._kind.max_response_bytes,
            transport=httpx.MockTransport(self._handle),
            login=login,
            handshake=self._kind.handshake,
        )

    def _other_client(self, instance: str) -> ServiceClient:
        """As the server does: another kind's instance, holding only the rules the tool reads."""
        kind, answers = self._others[instance]
        names = dict(self._tool.reads).get(kind.name)
        if not names:
            raise ToolError(f"this tool does not read {kind.name} instances")

        def handle(request: httpx.Request) -> httpx.Response:
            self.read_from.append((instance, request))
            return respond(answers.get(request.url.path), request)

        credentials = {part: FAKE_KEY for part in kind.schema.credential_parts}
        return ServiceClient(
            instance,
            BASE_URL,
            kind.narrowed(names),
            headers=kind.headers(credentials),
            body_credentials=kind.body_credentials(credentials),
            max_response_bytes=kind.max_response_bytes,
            transport=httpx.MockTransport(handle),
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
        return respond(answer, request)


def respond(answer: Answer | None, request: httpx.Request | None = None) -> httpx.Response:
    if answer is None:
        return httpx.Response(404)
    if callable(answer):
        assert request is not None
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
    others: Mapping[str, Other] | None = None,
    options: Mapping[str, Any] | None = None,
    credentials: Mapping[str, str] | None = None,
    memory: ToolMemory | None = None,
) -> tuple[ToolOutput, FakeContext]:
    spec = tool(kind, name)
    context = FakeContext(
        kind, spec, answers, instances, files, others, options, credentials, memory
    )
    # As the server does: arguments arrive as JSON and are validated as JSON.
    model: BaseModel = spec.input_model.model_validate_json(json.dumps(dict(arguments or {})))
    with download_code.deriving(TEST_SECRET), person_code.deriving(TEST_SECRET):
        output = await spec.run(context, model)
    assert isinstance(output, spec.output_model)
    # The text form is built without failing, and the result is JSON as the server sends it. The
    # text block holds the text form, then every field of the structured result (#104).
    structured = output.model_dump(mode="json")
    short, heading, serialized = result_text(output, structured).partition(
        f"\n\n{STRUCTURED_HEADING}\n"
    )
    assert heading
    assert short == output.text()
    assert json.loads(serialized) == structured
    return output, context


def dumped(output: ToolOutput) -> str:
    return json.dumps(output.model_dump(mode="json"))


EMBY_ON_REQUEST = ("ProductionYear", "DateCreated", "ProviderIds", "MediaSources")
EMBY_NEVER = ("ChildCount",)


def like_emby(handler: Callable[[httpx.Request], httpx.Response]) -> Callable[..., httpx.Response]:
    """Answer as Emby 4.10.3.0 did on a development server through ``/Items`` with an API key: the
    fields in :data:`EMBY_ON_REQUEST` are in an item only when the request's ``Fields`` names
    them, and :data:`EMBY_NEVER` are never in one, named or not (#496). Of an episode's
    ``IndexNumber``, ``ParentIndexNumber`` and ``SeriesName`` it left nothing out."""

    def answer(request: httpx.Request) -> httpx.Response:
        response = handler(request)
        asked = set(request.url.params.get("Fields", "").split(","))
        body = json.loads(response.content) if response.status_code == 200 else None
        if not isinstance(body, dict) or not isinstance(body.get("Items"), list):
            return response
        rows = [
            {
                k: v
                for k, v in row.items()
                if k not in EMBY_NEVER and (k not in EMBY_ON_REQUEST or k in asked)
            }
            if isinstance(row, dict)
            else row
            for row in body["Items"]
        ]
        return httpx.Response(200, json={**body, "Items": rows})

    return answer

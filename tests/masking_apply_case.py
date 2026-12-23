"""One real tool call per service, for the table of ``tests/test_masking_apply.py`` (#333, 4b)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from kind_harness import Answer

from mcparr.kinds.base import ServiceKind


@dataclass(frozen=True)
class Case:
    """A tool of ``kind`` called with ``arguments``, over fake HTTP ``answers(text)`` whose free
    text, in a field the tool returns through ``text()`` or ``message()``, is ``text``.

    ``service`` is the name of the service called (``kind.name``); ``others`` and ``files`` are
    given to :func:`kind_harness.call` as they are."""

    kind: ServiceKind
    tool: str
    arguments: Mapping[str, Any]
    answers: Callable[[str], Mapping[str, Answer]]
    options: Mapping[str, Any] | None = None
    others: Mapping[str, Any] | None = None
    files: tuple[Any, ...] = ()
    extra: Mapping[str, Any] = field(default_factory=dict)

    @property
    def service(self) -> str:
        return self.kind.name

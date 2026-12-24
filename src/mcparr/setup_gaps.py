"""Where an instance works but one of its tools cannot yet, for want of an option (#479).

``stack_health`` says it, and so can any other reader (the web interface's Home page): both call
:func:`setup_gaps`, which reads only the configuration and sends no request. A kind names what its
tools need in :attr:`ServiceKind.needs`.

A gap is not a state of the instance and not a warning of the app: the instance may be perfectly
well. A tool that is switched off is not a gap, and neither is an instance that is switched off,
since neither can be called. An instance whose options do not validate has none either: that is a
configuration error, which is reported where the configuration is read.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from pydantic import ValidationError

from mcparr.config import Instance, Tools
from mcparr.kinds.base import ServiceKind


@dataclass(frozen=True)
class SetupGap:
    """One tool of one instance that cannot be used until ``option`` is filled in."""

    instance: str
    kind: str
    tool: str
    option: str

    @property
    def message(self) -> str:
        return (
            f"{self.tool} cannot be used until the {self.option} option of this instance is "
            "filled in (or switch the tool off to end this note); the instance itself is not "
            "affected"
        )


def setup_gaps(
    instances: Iterable[Instance], kinds: Mapping[str, ServiceKind], tools: Tools
) -> list[SetupGap]:
    """The tools that are switched on and cannot work for want of an option, in instance order."""
    found: list[SetupGap] = []
    for instance in instances:
        kind = kinds.get(instance.kind)
        if not instance.enabled or kind is None or not kind.needs:
            continue
        try:
            options = kind.schema.options.model_validate(dict(instance.options))
        except ValidationError:
            continue
        found.extend(
            SetupGap(instance.name, instance.kind, need.tool, need.option)
            for need in kind.needs
            if tools.is_enabled(need.tool) and not need.given(options)
        )
    return found

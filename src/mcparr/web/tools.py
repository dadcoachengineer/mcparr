"""The Tools page's data (PRD section 7): every tool, the requests it may send, and its switch.

The switches are the ``tools`` section of ``config.yaml``; a change is written through the same
checked, atomic writer as the Instances page (:mod:`mcparr.web.instances`). The request list shown
is the one each tool's client holds (R1), read from the kinds, so the page cannot disagree with
what MCParr enforces.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from mcparr.config import Config, ConfigError, ToolDefault, parse_config
from mcparr.kinds.base import ServiceKind
from mcparr.outbound.rules import RequestRule
from mcparr.service import build_registry
from mcparr.tools.registry import ToolSpec
from mcparr.tools.stack import StackSources
from mcparr.web.instances import InstanceError, Workspace, config_document, kind_schemas

MAX_OVERRIDES: Final = 1000


def all_specs(kinds: Mapping[str, ServiceKind]) -> list[ToolSpec]:
    """Every tool MCParr has, sorted by name. Sources are unused when only describing."""
    sources = StackSources(instances=tuple, kinds=kinds, messages=list)
    return sorted(build_registry(kinds, sources).tools.values(), key=lambda s: s.name)


def rule_view(kind: str, rule: RequestRule) -> dict[str, Any]:
    return {
        "kind": kind,
        "name": rule.name,
        "method": rule.method,
        "path": rule.path,
        "fixed_query": dict(rule.fixed_query),
        "free_query": sorted(rule.free_query),
        "fixed_body": dict(rule.fixed_body),
        "free_body": sorted(rule.free_body),
    }


def _rules(kind: ServiceKind, names: tuple[str, ...]) -> list[dict[str, Any]]:
    if kind.request_list is None:
        return []
    by_name = {rule.name: rule for rule in kind.request_list.rules}
    return [rule_view(kind.schema.name, by_name[name]) for name in names]


def requests_of(spec: ToolSpec, kinds: Mapping[str, ServiceKind]) -> list[dict[str, Any]]:
    """The requests a tool may send: its own rules and those it reads of other kinds, or for
    ``stack_health`` each kind's probe."""
    if spec.service == "stack":
        return [r for k in kinds.values() for r in _rules(k, k.probe_requests)]
    own = _rules(kinds[spec.service], spec.requests)
    return own + [r for kind, names in spec.reads for r in _rules(kinds[kind], names)]


def tool_views(kinds: Mapping[str, ServiceKind], config: Config) -> list[dict[str, Any]]:
    served = {i.kind for i in config.instances if i.enabled} | {"stack"}
    return [
        {
            "name": spec.name,
            "title": spec.title,
            "description": spec.description,
            "service": spec.service,
            "enabled": config.tools.is_enabled(spec.name),
            "override": config.tools.overrides.get(spec.name),
            "has_instance": spec.service in served,
            "requests": requests_of(spec, kinds),
        }
        for spec in all_specs(kinds)
    ]


def _setting(value: object, what: str) -> str:
    for choice in ToolDefault:
        if value == choice.value:
            return choice.value
    raise InstanceError(400, f"{what} must be enabled or disabled")


def plan_tools(ws: Workspace, data: object) -> Config:
    """The config with ``data`` (``{"default": ..., "overrides": {tool: ...}}``) as its switches."""
    if not isinstance(data, dict) or set(data) - {"default", "overrides"}:
        raise InstanceError(400, "tools is an object with default and overrides")
    overrides = data.get("overrides", {})
    if not isinstance(overrides, dict):
        raise InstanceError(400, "overrides must be an object")
    if len(overrides) > MAX_OVERRIDES:
        raise InstanceError(400, f"at most {MAX_OVERRIDES} overrides")
    section = {
        "default": _setting(data.get("default", ToolDefault.ENABLED.value), "default"),
        "overrides": {str(k): _setting(v, f"overrides.{k}") for k, v in overrides.items()},
    }
    document = config_document(ws.config)
    document["tools"] = section
    try:
        return parse_config(document, kinds=kind_schemas(ws.kinds), tools=ws.tools)
    except ConfigError as error:
        raise InstanceError(400, str(error)) from None

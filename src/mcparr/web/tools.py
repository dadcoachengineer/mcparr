"""The tools half of the Tools and Masking page's data (PRD section 7): every tool, the requests it
may send, and its switch.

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
from mcparr.outbound.rules import RequestRule, render_pin
from mcparr.service import allowed_for, build_registry
from mcparr.tools.registry import ToolSpec
from mcparr.tools.stack import StackSources
from mcparr.web.instances import (
    InstanceError,
    Workspace,
    app_name,
    config_document,
    kind_schemas,
    load_document,
)

MAX_OVERRIDES: Final = 1000


def all_specs(kinds: Mapping[str, ServiceKind]) -> list[ToolSpec]:
    """Every tool MCParr has, sorted by name. Sources are unused when only describing."""
    sources = StackSources(instances=tuple, kinds=kinds, messages=list)
    return sorted(build_registry(kinds, sources).tools.values(), key=lambda s: s.name)


def rule_view(
    kind: str,
    rule: RequestRule,
    auth_query: frozenset[str],
    auth_body: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Every part of a rule the client checks, and the credential parameters its list lets any
    request carry (#23): the page shows no less than MCParr allows."""
    return {
        "kind": kind,
        "name": rule.name,
        "method": rule.method,
        "path": rule.path,
        "fixed_query": dict(rule.fixed_query),
        "free_query": sorted(rule.free_query),
        "auth_query": sorted(auth_query),
        "body": rule.body.value,
        "fixed_body": dict(rule.fixed_body),
        "free_body": sorted(rule.free_body),
        "empty_arrays": sorted(rule.empty_arrays),
        "fixed_arrays": {
            key: [dict(item) for item in items] for key, items in rule.fixed_arrays.items()
        },
        "json_body": None if rule.json_body is None else render_pin(rule.json_body),
        "auth_body": sorted(auth_body) if rule.auth_body else [],
    }


def requests_of(spec: ToolSpec, kinds: Mapping[str, ServiceKind]) -> list[dict[str, Any]]:
    """The requests a tool may send, exactly as the server allows them (``allowed_for``): by kind,
    each kind's rules in its request list's order."""
    views: list[dict[str, Any]] = []
    for name, rules in allowed_for(spec, kinds).items():
        kind = kinds[name]
        if kind.request_list is None:
            continue
        auth = kind.request_list.auth_query
        auth_body = kind.request_list.auth_body
        views.extend(
            rule_view(name, rule, auth, auth_body)
            for rule in kind.request_list.rules
            if rule.name in rules
        )
    return views


def tool_views(kinds: Mapping[str, ServiceKind], config: Config) -> list[dict[str, Any]]:
    served = {i.kind for i in config.instances if i.enabled} | {"stack"}
    return [
        {
            "name": spec.name,
            "title": spec.title,
            "description": spec.description,
            "service": spec.service,
            "service_title": "MCParr" if spec.service == "stack" else app_name(spec.service),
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
    """The config with ``data`` (``{"default": ..., "overrides": {tool: ...}}``) as its switches.

    Both fields are required: a missing one is refused, not filled in, since filling in ``enabled``
    or no overrides would switch tools on that the administrator had off (R6, #23).
    """
    if not isinstance(data, dict) or set(data) != {"default", "overrides"}:
        raise InstanceError(400, "tools is an object with default and overrides, both required")
    overrides = data["overrides"]
    if not isinstance(overrides, dict):
        raise InstanceError(400, "overrides must be an object")
    if len(overrides) > MAX_OVERRIDES:
        raise InstanceError(400, f"at most {MAX_OVERRIDES} overrides")
    section = {
        "default": _setting(data["default"], "default"),
        "overrides": {str(k): _setting(v, f"overrides.{k}") for k, v in overrides.items()},
    }
    document = config_document(ws.config)
    document["tools"] = section
    try:
        return parse_config(document, kinds=kind_schemas(ws.kinds), tools=ws.tools)
    except ConfigError as error:
        raise InstanceError(400, str(error)) from None


def unknown_overrides(
    raw: bytes, kinds: Mapping[str, ServiceKind], tools: frozenset[str]
) -> tuple[list[str], Config] | None:
    """When ``config.yaml`` (``raw``) fails only because ``tools.overrides`` names tools this
    MCParr does not have (one renamed or removed by an upgrade, say), those names and the config
    without them; otherwise None (#23). Dropping them switches nothing on, since no such tool is
    served."""
    try:
        data = load_document(raw)
    except ConfigError:
        return None
    if not isinstance(data, dict) or not isinstance(section := data.get("tools"), dict):
        return None
    overrides = section.get("overrides")
    if not isinstance(overrides, dict) or not all(isinstance(name, str) for name in overrides):
        return None
    unknown = sorted(name for name in overrides if name not in tools)
    if not unknown:
        return None
    kept = {name: value for name, value in overrides.items() if name in tools}
    document = {**data, "tools": {**section, "overrides": kept}}
    try:
        return unknown, parse_config(document, kinds=kind_schemas(kinds), tools=tools)
    except ConfigError:
        return None

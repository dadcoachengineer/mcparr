"""The Settings, General page's data (PRD section 7): the ``server`` section, the HTTP transport's
bearer token and the administrator's login.

Only a change of the administrator's username or password asks for the password again. These
settings decide who may reach MCParr at all (the Host and Origin allowlists, the trusted proxies,
the HTTP transport), and are guarded by the session and the CSRF check. ``server`` is written
through the same checked, atomic writer as the Instances page. A change that would refuse the
very page making it (its Host or Origin left off the new allowlists) is refused, since the page
could not undo it.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, Final

from pydantic import ValidationError

from mcparr.config import (
    Config,
    ConfigError,
    Server,
    effective_allowlists,
    effective_bind,
    host_without_port,
    in_words,
    normalized_origin,
    parse_config,
)
from mcparr.web.instances import (
    _BOUNDS,
    InstanceError,
    Problem,
    Workspace,
    config_document,
    kind_schemas,
    plain,
)

# These are read once, when the server starts listening.
RESTART_FIELDS: Final = ("bind", "port", "url_base")


def general_view(ws: Workspace, env: Mapping[str, str], username: str | None) -> dict[str, Any]:
    server = ws.config.server
    try:
        hosts, origins = effective_allowlists(ws.config, env)
        bind = effective_bind(ws.config, env)
        effective: dict[str, Any] = {
            "allowed_hosts": {"values": list(hosts.values), "source": hosts.source},
            "allowed_origins": {"values": list(origins.values), "source": origins.source},
            "bind": {"value": bind.value, "source": bind.source},
        }
    except ConfigError as error:
        effective = {"error": str(error)}
    return {
        "revision": ws.revision,
        "server": server.model_dump(mode="json"),
        "effective": effective,
        "restart_fields": list(RESTART_FIELDS),
        "token_set": ws.credentials.mcp_token_sha256 is not None,
        "username": username,
    }


# What the General page calls each field. The page writes its own labels before the sentence of a
# problem, which names no field; these are for ``error``, the one sentence a page loaded before an
# upgrade shows.
_LABELS: Final = {
    "bind": "Bind address",
    "port": "Port",
    "url_base": "URL base",
    "allowed_hosts": "Allowed hosts",
    "allowed_origins": "Allowed origins",
    "trusted_proxies": "Trusted proxies",
    "http_transport": "Serve MCP over HTTP",
    "log_level": "Log level",
    "activity_retention_days": "Keep activity (days)",
    "log_retention_days": "Keep log records (days)",
    "changed_credentials_held_days": "Hide changed credentials (days)",
    "keep_snapshots": "Snapshots of the apps",
}
# The sentences of the section's own validators, as words that can follow a field's name.
_FOLLOWING: Final = (
    (re.compile(r"^holds IP addresses or networks$"), "must hold only IP addresses or networks"),
    (
        re.compile(r"^not a host name or address \(no port, no scheme\): (.*)$", re.DOTALL),
        r"must hold only host names or addresses, with no port and no scheme: \1 is not one",
    ),
    (
        re.compile(r"^not an origin \(scheme://host\[:port\]\): (.*)$", re.DOTALL),
        r"must hold only origins such as https://host:8443: \1 is not one",
    ),
    (re.compile(r"^port out of range in origin: (.*)$", re.DOTALL), r"has a port out of range: \1"),
    (re.compile(r"^every entry must be a string$"), "must hold only text"),
)


def _refusal(*problems: Problem) -> InstanceError:
    """A refusal of the section's fields: each problem's message goes after the field's name."""
    first = problems[0]
    key = first.key or ""
    return InstanceError(400, f"{_LABELS.get(key, 'Server')} {first.message}", problems=problems)


def _server_problems(data: Mapping[str, Any]) -> tuple[Problem, ...]:
    """Every field of the ``server`` section that is wrong, in the order of the section, each
    with what is wrong in words that go after the field's name (#613). The page names the field
    as it is labelled there. A key is given only for a field the section has."""
    try:
        Server.model_validate(data)
    except ValidationError as error:
        seen: set[str] = set()
        found: list[Problem] = []
        for item in error.errors():
            place = str(item["loc"][0]) if item["loc"] else ""
            if place in seen or place not in Server.model_fields:
                continue
            seen.add(place)
            # A validator of the section starts with the field's name, which the label replaces.
            words = in_words(item).removeprefix("Value error, ").removeprefix(f"{place} ")
            for pattern, replacement in (*_BOUNDS, *_FOLLOWING):
                words = pattern.sub(replacement, words)
            found.append(Problem("server", place, words))
        order = list(Server.model_fields)
        return tuple(sorted(found, key=lambda p: order.index(p.key or "")))
    return ()


def plan_general(ws: Workspace, data: object) -> Config:
    """The config with ``data`` as its whole ``server`` section, validated as a start would."""
    if not isinstance(data, dict):
        raise InstanceError(400, "server must be an object")
    problems = _server_problems(data)
    if problems:
        raise _refusal(*problems)
    document = config_document(ws.config)
    document["server"] = data
    try:
        return parse_config(document, kinds=kind_schemas(ws.kinds), tools=ws.tools)
    except ConfigError as error:
        raise InstanceError(400, plain(error)) from None


def check_general(
    ws: Workspace, data: object, env: Mapping[str, str], host: str | None, origin: str | None
) -> Config:
    """:func:`plan_general` and :func:`check_reachable`, with every wrong field of both in one
    refusal (#619)."""
    try:
        config = plan_general(ws, data)
    except InstanceError as error:
        if not isinstance(data, dict) or not error.problems:
            raise
        more = _unreachable_beside(ws, data, error.problems, env, host, origin)
        order = list(Server.model_fields)
        found = sorted((*error.problems, *more), key=lambda p: order.index(p.key or ""))
        raise _refusal(*found) from None
    check_reachable(config, env, host, origin)
    return config


def _unreachable_beside(
    ws: Workspace,
    data: Mapping[str, Any],
    wrong: tuple[Problem, ...],
    env: Mapping[str, str],
    host: str | None,
    origin: str | None,
) -> tuple[Problem, ...]:
    """What :func:`check_reachable` says of the allowlists that are not wrong already, with the
    wrong fields left at their defaults. The config made here is only looked at, never written.

    The default origins are made from the port, so with a wrong port they cannot be judged."""
    keys = {problem.key for problem in wrong}
    rest = {k: v for k, v in data.items() if k in Server.model_fields and k not in keys}
    try:
        config = plan_general(ws, rest)
        if "port" in keys and effective_allowlists(config, env)[1].source == "default":
            keys.add("allowed_origins")
        check_reachable(config, env, host, origin)
    except ConfigError:
        return ()
    except InstanceError as error:
        return tuple(p for p in error.problems if p.key not in keys)
    return ()


def check_reachable(
    config: Config, env: Mapping[str, str], host: str | None, origin: str | None
) -> None:
    """Refuse a change after which the page making it would be refused (section 8's gate)."""
    try:
        hosts, origins = effective_allowlists(config, env)
    except ConfigError as error:
        raise InstanceError(400, plain(error)) from None
    wrong: list[Problem] = []
    bare = host_without_port(host) if host is not None else None
    if bare is None or bare not in hosts.values:
        words = f"must include {bare or 'the host'}, which you are using now"
        wrong.append(Problem("server", "allowed_hosts", words))
    if origin is not None:
        normalized = normalized_origin(origin)
        if normalized is None or normalized not in origins.values:
            words = f"must include {normalized or origin}, this page's origin"
            wrong.append(Problem("server", "allowed_origins", words))
    if wrong:
        raise _refusal(*wrong)

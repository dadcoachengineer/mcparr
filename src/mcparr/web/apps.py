"""The Tools and Masking page's data (#461): for each app, its tools with their switches and the
kinds of value it may show the assistant, in one view and one save.

Both halves are sections of ``config.yaml`` (``tools`` and ``masking``) and keep their own checks:
:func:`~mcparr.web.tools.plan_tools` and :func:`~mcparr.web.masking.plan_masking`. A save that
changes both plans the second on top of the first, so the one file written holds both and passed
both checks. The two older routes stay and use the same planners.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from typing import Any, Final

from mcparr.config import Config
from mcparr.kinds.base import ServiceKind
from mcparr.masking_policy import KindMasking, Resolved
from mcparr.web import masking as masking_page
from mcparr.web import tools as tools_page
from mcparr.web.instances import InstanceError, Workspace

# The tools that read several apps at once belong to no app: they have their own place.
SHARED: Final = "stack"


def app_title(kind: str) -> str:
    """The app's proper name. One place, so a single list can replace the labels later."""
    return masking_page.title_of(kind)


def apps_view(
    ws: Workspace, kinds: Mapping[str, ServiceKind], caps: Mapping[str, KindMasking]
) -> dict[str, Any]:
    """Every app with its tools and kinds of value, the tools that belong to no app, the default
    for new tools, and what in the file's masking section the page tells about."""
    masking = masking_page.masking_view(ws, caps)
    by_app: dict[str, list[dict[str, Any]]] = {}
    shared: list[dict[str, Any]] = []
    for tool in tools_page.tool_views(kinds, ws.config):
        service = str(tool["service"])
        kind = kinds.get(service)
        # A tool with no request to send reads files, as the apps read from files do.
        tool["reads_file"] = not tool["requests"] and kind is not None and kind.paths is not None
        (shared if service == SHARED else by_app.setdefault(service, [])).append(tool)
    apps = []
    for service in masking["services"]:
        name = service["kind"]
        apps.append({**service, "tools": by_app.pop(name, [])})
    # A service with tools and no masking entry (none today) still gets its place.
    for name, tools in sorted(by_app.items()):
        apps.append(
            {
                "kind": name,
                "title": app_title(name),
                "instances": 0,
                "has_values": False,
                "values": [],
                "tools": tools,
            }
        )
    # By the app's shown name, without regard to case.
    apps.sort(key=lambda app: str(app["title"]).casefold())
    return {
        "revision": ws.revision,
        "default": ws.config.tools.default.value,
        "apps": apps,
        "shared": shared,
        "problems": masking["problems"],
    }


def plan_apps(
    ws: Workspace, caps: Mapping[str, KindMasking], body: Mapping[str, Any]
) -> tuple[Config, Resolved | None]:
    """The config with the tool switches and the masking settings that ``body`` names, each as its
    own page checks them. The resolved masking policy is None when no masking part was sent."""
    if not ({"tools", "services"} & set(body)):
        raise InstanceError(400, "send tools, services or both, with the revision")
    config = ws.config
    if "tools" in body:
        config = tools_page.plan_tools(ws, body["tools"])
    if "services" not in body:
        return config, None
    return masking_page.plan_masking(dataclasses.replace(ws, config=config), caps, body["services"])

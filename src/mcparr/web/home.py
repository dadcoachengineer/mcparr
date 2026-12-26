"""Home's data (#460): what MCParr itself knows, with no request to any app.

The states of the apps come from :mod:`mcparr.web.states`, which the page asks for apart, so this
answer is quick and the page is there at once. Nothing here holds a credential, and the clients and
failures are the Activity page's own fields, which are already redacted.
"""

from __future__ import annotations

import time
from typing import Any, Final

from mcparr.db import ActivityRecord, Database
from mcparr.masking_policy import KindMasking
from mcparr.tokens import TokenError, load_tokens
from mcparr.web.assistant import RECOMMENDED_INSTRUCTIONS
from mcparr.web.instances import Workspace, instance_labels
from mcparr.web.masking import masking_view
from mcparr.web.tools import all_specs

DAY_SECONDS: Final = 24 * 3600


def _token_counts(ws: Workspace, now: float) -> dict[str, Any] | None:
    """How many tokens there are, and how many are near their end or past it: counts only, no
    name. None, which is not zero, when the token file cannot be read."""
    try:
        listed = load_tokens(ws.data_dir, ws.credentials.mcp_token_sha256)
    except TokenError:
        return None
    return {
        "count": len(listed.tokens),
        "expiring": listed.expiring(now),
        "expired": listed.expired_count(now),
    }


def _failure(record: ActivityRecord) -> dict[str, Any]:
    entry = record.entry
    return {
        "id": record.id,
        "time": entry.time,
        "client": entry.client,
        "tool": entry.tool,
        "instance": entry.instance,
        "outcome": entry.outcome,
        "reason": entry.reason,
    }


def activity_view(db: Database, now: float) -> dict[str, Any]:
    summary = db.activity_summary(now - DAY_SECONDS)
    return {
        "calls_24h": summary.calls,
        "failed_24h": summary.failed,
        "clients": [{"client": client, "last": last} for client, last in summary.clients],
        "failures": [_failure(record) for record in summary.failures],
    }


def home_view(
    ws: Workspace, db: Database, caps: dict[str, KindMasking], *, now: float | None = None
) -> dict[str, Any]:
    moment = time.time() if now is None else now
    config = ws.config
    served = {i.kind for i in config.instances if i.enabled} | {"stack"}
    specs = all_specs(ws.kinds)
    on = sum(1 for s in specs if config.tools.is_enabled(s.name) and s.service in served)
    more = [
        {
            "kind": service["kind"],
            "title": service["title"],
            "shown": [
                v["title"]
                for v in service["values"]
                if v["current"] == "show" and v["default"] == "mask"
            ],
        }
        for service in masking_view(ws, caps)["services"]
        if service["instances"] > 0
    ]
    return {
        "mcp": {
            "path": f"{config.server.url_base}/mcp",
            "enabled": config.server.http_transport.enabled,
            "token_set": ws.credentials.mcp_token_sha256 is not None,
            "tokens": _token_counts(ws, moment),
            # The first characters of the token's hash: enough for a page to tell that another
            # session made a newer token, nothing a token could be found from.
            "token_tag": (ws.credentials.mcp_token_sha256 or "")[:8] or None,
        },
        "activity": activity_view(db, moment),
        "labels": instance_labels(config),
        "tools": {"on": on, "total": len(specs)},
        "masking": [m for m in more if m["shown"]],
        "instructions": RECOMMENDED_INSTRUCTIONS,
        "log_export": {
            "destinations": len(config.log_export),
            "enabled": sum(1 for d in config.log_export if d.enabled),
        },
    }

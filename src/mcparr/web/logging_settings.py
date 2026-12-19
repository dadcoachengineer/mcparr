"""The Settings, Logging page's data (PRD sections 7 and 8): the log export destinations.

A destination is a place MCParr sends its application and activity logs, so a stolen session must
not be able to add one. A change that sends logs somewhere new (an enabled destination that is not
exactly one already enabled) needs the administrator's password again, and so does a Test of a
destination that is not exactly one already saved and enabled. Switching a destination off or
removing it needs no password. Destinations are written through the same checked, atomic writer
as the other pages.
"""

from __future__ import annotations

import hashlib
import ssl
from collections.abc import Sequence
from typing import Any

from pydantic import ValidationError

from mcparr.config import Config, ConfigError, LogDestination, SyslogTransport, parse_config
from mcparr.health import Health
from mcparr.logexport.exporter import health_keys
from mcparr.logexport.transport import EXPORT_ERRORS, tls_context
from mcparr.web.instances import InstanceError, Workspace, config_document, kind_schemas


def logging_view(ws: Workspace, health: Health) -> dict[str, Any]:
    owner = {key: d.name for d in ws.config.log_export for key in health_keys(d.name)}
    return {
        "revision": ws.revision,
        "destinations": [d.model_dump(mode="json") for d in ws.config.log_export],
        # The export's own health messages, by destination (the exporter runs in this process).
        "health": [
            {"destination": owner[m.key], "severity": m.severity.value, "message": m.message}
            for m in health.messages()
            if m.key in owner
        ],
    }


def plan_logging(ws: Workspace, data: object) -> Config:
    """The config with ``data`` as its whole ``log_export`` list, validated as a start would."""
    if not isinstance(data, list):
        raise InstanceError(400, "destinations must be a list")
    document = config_document(ws.config)
    document["log_export"] = data
    try:
        return parse_config(document, kinds=kind_schemas(ws.kinds), tools=ws.tools)
    except ConfigError as error:
        raise InstanceError(400, str(error)) from None


def new_destinations(
    before: Sequence[LogDestination], after: Sequence[LogDestination]
) -> list[LogDestination]:
    """The destinations ``after`` sends to that ``before`` did not, as written: each needs the
    administrator's password, or a Test of it that the password confirmed (#38)."""
    enabled = [d for d in before if d.enabled]
    return [d for d in after if d.enabled and d not in enabled]


def destination_digest(destination: LogDestination) -> str:
    """The same digest means the same destination, every field as written."""
    return hashlib.sha256(
        destination.model_dump_json().encode("utf-8", "surrogatepass")
    ).hexdigest()


CA_FILE_UNUSABLE = "the CA certificate file cannot be used"


def ca_file_problem(destination: LogDestination) -> str | None:
    """Why a TLS destination's CA file cannot be used, in one broad kind (#38): missing,
    unreadable, too large and not a certificate all read alike."""
    if destination.transport is not SyslogTransport.TLS or destination.tls_ca_file is None:
        return None
    try:
        tls_context(destination)
    except EXPORT_ERRORS:
        return CA_FILE_UNUSABLE
    return None


def probe_failure(error: BaseException) -> str:
    """Why a Test record was not sent, in two broad kinds (#38): not the error the system gave,
    so a Test does not tell a closed port from a filtered one, or one failure from another."""
    if isinstance(error, ssl.SSLError):
        return "the TLS connection failed"
    return "the collector could not be reached"


def parse_destination(data: object) -> LogDestination:
    try:
        return LogDestination.model_validate(data)
    except ValidationError as error:
        first = error.errors()[0]
        location = ".".join(str(part) for part in first["loc"]) or "(root)"
        raise InstanceError(400, f"destination: {location}: {first['msg']}") from None

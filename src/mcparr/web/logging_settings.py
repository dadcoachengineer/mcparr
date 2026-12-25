"""The Settings, Logging page's data (PRD sections 7 and 8): the log export destinations.

A destination is a place MCParr sends its application and activity logs. Adding one, changing where
one sends, and a Test of one need no password: the session and the CSRF check are the guard, and
the page names the place before the Test is sent. Destinations are written through the same
checked, atomic writer as the other pages.
"""

from __future__ import annotations

import ssl
from typing import Any

from pydantic import ValidationError

from mcparr.config import Config, ConfigError, LogDestination, SyslogTransport, parse_config
from mcparr.health import Health
from mcparr.logexport.exporter import health_keys
from mcparr.logexport.transport import EXPORT_ERRORS, tls_context
from mcparr.web.instances import InstanceError, Workspace, config_document, kind_schemas, plain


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
        raise InstanceError(400, plain(error)) from None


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

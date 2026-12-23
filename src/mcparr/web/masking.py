"""The Settings, Masking page's data (#333, step 4): which kinds of value each service shows the
assistant, and the log of changes to that.

The page reads and writes the ``masking`` section of ``config.yaml`` through the same checked,
atomic writer as the other pages. A change applies when it is saved, with no password: the session
and the CSRF check are the guard, and the page warns beside a setting that shows more than its
default before it is saved.

What the page writes and what it keeps:

* Only a deviation from a kind's default is written, so a setting back at its default leaves no
  line.
* An entry the page does not manage is kept as written: a service or kind of value this release
  does not know, a service that is not on the shared masker yet, a kind of value the service does
  not have. The page lists each, and says that it does nothing.
* An entry the page does manage but could not read (neither ``show`` nor ``mask``, or one for the
  credential) is replaced with what the page showed. The page lists each of them first, so
  nothing is overwritten unseen. A section that cannot be read at all is shown as masking
  everything, and the page says that saving replaces it.
* One revision check covers the page: it is the hash of ``config.yaml`` as the page read it, so a
  hand edit made since is refused with a 409 rather than overwritten.
"""

from __future__ import annotations

import difflib
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from mcparr.config import Config, ConfigError, parse_config
from mcparr.db import Database, MaskingChange
from mcparr.masking_audit import NOTE_MEANINGS
from mcparr.masking_policy import (
    DEFAULT_SHOWN,
    LOCKED,
    MAX_KINDS,
    MAX_SERVICES,
    KindMasking,
    Problem,
    Resolved,
    ValueKind,
    resolve,
)
from mcparr.web.instances import (
    KIND_LABELS,
    InstanceError,
    Workspace,
    config_document,
    kind_schemas,
)

SHOW: Final = "show"
MASK: Final = "mask"
MAX_CHANGES: Final = 200
DEFAULT_CHANGES: Final = 10


@dataclass(frozen=True)
class ValueInfo:
    """How the page names a kind of value."""

    title: str
    covers: str
    # The words after "the assistant sees", in the warning beside a setting that shows more than
    # its default.
    what: str
    note: str | None = None


# In the order the page lists them. The credential has no entry: it is never a setting.
VALUES: Final[Mapping[ValueKind, ValueInfo]] = {
    ValueKind.ADDRESS: ValueInfo(
        "Addresses", "IP addresses and host names", "IP addresses and host names"
    ),
    ValueKind.EMAIL: ValueInfo(
        "Email addresses",
        "The email addresses of the app's users and contacts",
        "email addresses",
    ),
    ValueKind.USER_NAME: ValueInfo("User names", "Login names MCParr holds", "login names"),
    ValueKind.IRC_NICK: ValueInfo(
        "IRC nicks",
        "Nicks and accounts at outside services",
        "nicks and accounts at outside services",
    ),
    ValueKind.FILE_PATH: ValueInfo(
        "File paths",
        "Folders and file names on disk",
        "file paths",
        "Paths in free text are found by their shape, as a best effort, so one in an unusual "
        "form may be missed.",
    ),
    ValueKind.TRACKER_NAME: ValueInfo(
        "Tracker names",
        "A tracker's name or host",
        "tracker names",
        "A tracker's host counts as a tracker name here, not as an address.",
    ),
    ValueKind.DISPLAY_NAME: ValueInfo(
        "Display names",
        "The names a media server shows for its users, who say who is watching",
        "display names",
    ),
}

# What a note means is said once, by the log.
NOTES: Final[Mapping[str, str]] = NOTE_MEANINGS


def default_state(kind: ValueKind) -> str:
    return SHOW if kind in DEFAULT_SHOWN else MASK


def _title(service: str) -> str:
    label = KIND_LABELS.get(service)
    return label.title if label is not None else service


_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,31}")
_SETTINGS = ("show", "mask")


def _name(key: object) -> str:
    """A key of the file as the page repeats it: only a plain word of the length a service or
    kind of value has. Anything else could be text that was never meant as a name."""
    if isinstance(key, str) and _NAME.fullmatch(key):
        return f'"{key}"'
    return "a name that is not a plain word"


def _setting(value: object) -> str:
    """What the file has where ``show`` or ``mask`` belongs, in words for "config.yaml has ...".
    A word is repeated only if it is a slip of show or mask (``sho``, ``maks``): anything else,
    a password typed by mistake included, is not echoed."""
    if isinstance(value, str) and difflib.get_close_matches(value.lower(), _SETTINGS, cutoff=0.6):
        return f'"{value}"'
    if isinstance(value, bool):
        return "a yes or no (YAML reads yes and true as true, not as show)"
    return "a value"


def _problem(
    code: str, text: str, fate: str, service: str | None = None, kind: str | None = None
) -> dict[str, Any]:
    """One thing in the file the page tells about. ``fate`` is what Save does with it: ``kept``,
    ``replaced`` (with what the page shows) or ``removed``."""
    return {"code": code, "service": service, "kind": kind, "text": text, "fate": fate}


def _section_problems(raw: object, caps: Mapping[str, KindMasking]) -> list[dict[str, Any]]:
    """What in the ``masking`` section the page lists. The policy comes from
    :func:`~mcparr.masking_policy.resolve`; this only explains it, so a disagreement could only
    make the explanation wrong, never the policy."""
    if raw is None:
        return []
    reports = resolve(raw, caps).reports
    if any(r.problem in (Problem.STRUCTURE, Problem.UNREADABLE) for r in reports):
        return [
            _problem(
                "section",
                "The masking section of config.yaml could not be read: it is not a mapping of "
                "services, it is too large, or MCParr failed on it. Every service is treated as "
                "masking everything. Saving replaces the section with what this page shows.",
                "replaced",
            )
        ]
    if not isinstance(raw, Mapping):  # resolve called it a structure problem above
        return []
    found: list[dict[str, Any]] = []
    for key in raw:
        if key != "services":
            found.append(
                _problem(
                    "unknown",
                    f"The masking section has a key, {_name(key)}, which MCParr does not know. "
                    "It does nothing and is kept.",
                    "kept",
                )
            )
    services = raw.get("services", {})
    if not isinstance(services, Mapping):
        return found
    for name, entries in services.items():
        offered = caps.get(name) if isinstance(name, str) else None
        if offered is None:
            found.append(
                _problem(
                    "unknown",
                    f"config.yaml has settings for {_name(name)}, which MCParr does not know. "
                    "They do nothing and are kept.",
                    "kept",
                )
            )
            continue
        title = _title(name)
        if not offered.on_masker:
            found.append(
                _problem(
                    "not_moved",
                    f"{title}: config.yaml has settings for it. They do nothing until it follows "
                    "these settings, and are kept.",
                    "kept",
                    name,
                )
            )
            continue
        if not isinstance(entries, Mapping) or len(entries) > MAX_KINDS:
            found.append(
                _problem(
                    "entry_unreadable",
                    f"{title}: its entry in config.yaml could not be read, so it counts as "
                    "masking everything. Saving replaces it with what this page shows.",
                    "replaced",
                    name,
                )
            )
            continue
        for key, setting in entries.items():
            found.extend(_entry_problems(name, title, key, setting, offered))
    return found


def _entry_problems(
    service: str, title: str, key: object, setting: object, offered: KindMasking
) -> list[dict[str, Any]]:
    try:
        value = ValueKind(key) if isinstance(key, str) else None
    except ValueError:
        value = None
    if value is None:
        return [
            _problem(
                "unknown",
                f"{title}: config.yaml names a kind of value, {_name(key)}, which MCParr does "
                "not know. It does nothing and is kept.",
                "kept",
                service,
            )
        ]
    if value in LOCKED:
        return [
            _problem(
                "credential",
                f"{title}: config.yaml has a setting for credentials. A credential is always "
                "masked, so it does nothing. Saving removes it.",
                "removed",
                service,
                value.value,
            )
        ]
    info = VALUES[value]
    if value not in offered.values:
        return [
            _problem(
                "not_had",
                f"{title}: config.yaml has a setting for {info.title.lower()}, which its "
                "results do not hold. It does nothing and is kept.",
                "kept",
                service,
                value.value,
            )
        ]
    if isinstance(setting, str) and setting in (SHOW, MASK):
        return []
    return [
        _problem(
            "entry_unreadable",
            f"{title}, {info.title.lower()}: config.yaml has {_setting(setting)}, which is neither "
            "show nor mask. It counts as masked. Saving replaces it with what this page shows.",
            "replaced",
            service,
            value.value,
        )
    ]


def masking_view(ws: Workspace, caps: Mapping[str, KindMasking]) -> dict[str, Any]:
    """The page's data: each service with the kinds of value it offers, their defaults and what
    the file gives now, and what in the file the page tells about."""
    raw = ws.config.masking
    resolved = resolve(raw, caps)
    problems = _section_problems(raw, caps)
    counts: dict[str, int] = {}
    for instance in ws.config.instances:
        counts[instance.kind] = counts.get(instance.kind, 0) + 1
    services: list[dict[str, Any]] = []
    for name, offered in caps.items():
        shown = resolved.policy.shown_for(name)
        values = []
        if offered.on_masker:
            for kind, info in VALUES.items():
                if kind in offered.values:
                    values.append(
                        {
                            "kind": kind.value,
                            "title": info.title,
                            "covers": info.covers,
                            "what": info.what,
                            "note": info.note,
                            "default": default_state(kind),
                            "current": SHOW if kind in shown else MASK,
                        }
                    )
        services.append(
            {
                "kind": name,
                "title": _title(name),
                "instances": counts.get(name, 0),
                "on_masker": offered.on_masker,
                "has_values": bool(offered.values),
                "values": values,
            }
        )
    services.sort(key=lambda s: (s["instances"] == 0, str(s["title"]).lower()))
    return {"revision": ws.revision, "services": services, "problems": problems}


def _desired(data: object, caps: Mapping[str, KindMasking]) -> dict[str, dict[ValueKind, str]]:
    """Check ``data`` (service to kind to ``show`` or ``mask``) and return it as a mapping of
    service to the set of kinds it shows."""
    if not isinstance(data, dict):
        raise InstanceError(400, "services must be an object")
    if len(data) > MAX_SERVICES:
        raise InstanceError(400, f"at most {MAX_SERVICES} services")
    wanted: dict[str, dict[ValueKind, str]] = {}
    for service, kinds in data.items():
        offered = caps.get(service)
        if offered is None:
            raise InstanceError(400, f"{_name(service)}: MCParr has no such service")
        title = _title(service)
        if not offered.on_masker:
            raise InstanceError(
                400, f"{title} does not follow these settings yet, so it has none to change"
            )
        if not isinstance(kinds, dict):
            raise InstanceError(400, f"{title}: its settings must be an object")
        chosen: dict[ValueKind, str] = {}
        for key, state in kinds.items():
            try:
                kind = ValueKind(key)
            except ValueError:
                raise InstanceError(400, f"{title}: {_name(key)} is not a kind of value") from None
            if kind in LOCKED:
                raise InstanceError(400, "a credential can never be shown, so it has no setting")
            if kind not in offered.values:
                raise InstanceError(
                    400, f"{title}: its results hold no {VALUES[kind].title.lower()}"
                )
            if state not in (SHOW, MASK):
                raise InstanceError(400, f"{title}, {VALUES[kind].title.lower()}: use show or mask")
            chosen[kind] = state
        wanted[service] = chosen
    return wanted


def plan_masking(
    ws: Workspace, caps: Mapping[str, KindMasking], data: object
) -> tuple[Config, Resolved]:
    """The config with ``data`` applied to its ``masking`` section, validated as a start would,
    and the policy it gives. ``data`` maps a service to the states it wants for its kinds of
    value; a kind it leaves out keeps what the file gives now."""
    wanted = _desired(data, caps)
    now = resolve(ws.config.masking, caps)
    raw = ws.config.masking
    section: dict[Any, Any] = {}
    services: dict[Any, Any] = {}
    if isinstance(raw, Mapping):
        section = {k: v for k, v in raw.items() if k != "services"}
        existing = raw.get("services", {})
        if isinstance(existing, Mapping) and len(existing) <= MAX_SERVICES:
            services = dict(existing)
    for service, chosen in wanted.items():
        offered = caps[service]
        kept: dict[Any, Any] = {}
        entries = services.get(service)
        if isinstance(entries, Mapping) and len(entries) <= MAX_KINDS:
            for key, setting in entries.items():
                managed = isinstance(key, str) and (
                    key in {k.value for k in offered.values} or key in {k.value for k in LOCKED}
                )
                if not managed:
                    kept[key] = setting
        unmanaged = len(kept)
        shown_now = now.policy.shown_for(service)
        for kind in VALUES:
            if kind not in offered.values:
                continue
            state = chosen.get(kind, SHOW if kind in shown_now else MASK)
            if state != default_state(kind):
                kept[kind.value] = state
        if len(kept) > MAX_KINDS:
            raise InstanceError(
                400,
                f"{_title(service)}: config.yaml has {unmanaged} entries for this service that "
                f"this page does not know, and MCParr reads at most {MAX_KINDS} per service, so "
                "this setting cannot be saved. Take them out of config.yaml (the list under "
                '"In config.yaml" names them), then save again.',
            )
        if kept:
            services[service] = kept
        else:
            services.pop(service, None)
    strangers = sum(1 for name in services if name not in caps)
    if len(services) > MAX_SERVICES:
        raise InstanceError(
            400,
            f"config.yaml has {strangers} services under masking that MCParr does not know, and "
            f"MCParr reads at most {MAX_SERVICES} services, so this setting cannot be saved. "
            'Take them out of config.yaml (the list under "In config.yaml" names them), then '
            "save again.",
        )
    if services:
        section["services"] = services
    document = config_document(ws.config)
    if section:
        document["masking"] = section
    else:
        document.pop("masking", None)
    try:
        config = parse_config(document, kinds=kind_schemas(ws.kinds), tools=ws.tools)
    except ConfigError as error:
        raise InstanceError(400, str(error)) from None
    resolved = resolve(config.masking, caps)
    # A safety net: the checks above name the known causes, and this catches any other. What the
    # file will say must be what was asked for: an entry that cannot be read, or a
    # section that grew too large, would otherwise be saved as something else.
    for service, chosen in wanted.items():
        expected = {
            k
            for k in VALUES
            if k in caps[service].values
            and chosen.get(k, SHOW if k in now.policy.shown_for(service) else MASK) == SHOW
        }
        if resolved.policy.shown_for(service) != expected:
            raise InstanceError(
                400, f"{_title(service)}: its settings could not be written as asked"
            )
    return config, resolved


def _by(change: MaskingChange) -> str:
    if change.source == "web":
        return f"{change.actor or 'an administrator'}, in the web interface"
    return "someone editing config.yaml (MCParr cannot tell who)"


def changes_view(db: Database, limit: int, before: int | None = None) -> dict[str, Any]:
    """The log of changes, newest first, each in plain words. ``next_before`` is the id to pass
    as ``before`` for the next older page, or None when this one reached the oldest row."""
    rows = db.masking_changes(limit, before)
    known = {kind.value: kind for kind in ValueKind}

    def kind_title(name: str) -> str:
        kind = known.get(name)
        return VALUES[kind].title if kind is not None and kind in VALUES else name

    return {
        "total": db.masking_change_count(),
        "next_before": rows[-1].id if len(rows) == limit else None,
        "changes": [
            {
                "time": row.time,
                "service": row.service,
                "service_title": _title(row.service),
                "kind": row.kind,
                "kind_title": kind_title(row.kind),
                "from": "shown" if row.from_state == SHOW else "masked",
                "to": "shown" if row.to_state == SHOW else "masked",
                "by": _by(row),
                "source": row.source,
                "notes": list(
                    dict.fromkeys(
                        NOTES.get(code, "A note from a newer release of MCParr.")
                        for code in (row.note.split(",") if row.note else [])
                    )
                ),
            }
            for row in rows
        ],
    }

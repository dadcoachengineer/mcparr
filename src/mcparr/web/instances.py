"""The Instances page's backend (PRD section 7): the kinds' forms, saving, deleting and Test.

The interface edits ``config.yaml`` and the credential file, and nothing else does it for it:

- Every change is the whole configuration, validated as a start would validate it, then written
  atomically (the previous file is kept as ``config.yaml.bak``). Comments are not kept.
- A change names the revision it was made from (a hash of ``config.yaml``); if the file changed
  since, by hand or from another tab, the change is refused, so nothing is overwritten unseen.
- A stored credential goes to the credential file and never comes back: the form is told only
  whether one is set.
- A credential is sent to a service only at an origin the administrator has confirmed for it. A
  Save confirms the address it writes (a new instance, a changed URL, a renamed instance, a
  reference named in another instance), with no password: the page names that address beside the
  button first. An address changed by hand in ``config.yaml`` is confirmed only by
  :func:`plan_confirm`, never by a Save that changes something else. Test sends the credential
  too, and never records a binding.
"""

from __future__ import annotations

import contextlib
import copy
import dataclasses
import hashlib
import json
import logging
import os
import re
import stat
import tempfile
import threading
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

import anyio
import httpx
import yaml
from pydantic import BaseModel

from mcparr import reasons, yamlstrict
from mcparr.config import (
    CONFIG_FILE,
    FRIENDLY_NAME_RULE,
    MAX_CONFIG_BYTES,
    NAME_RULE,
    Config,
    ConfigError,
    CredentialSource,
    EnvReference,
    FileReference,
    Instance,
    KindSchema,
    StoredCredential,
    clean_friendly_name,
    is_name,
    parse_config,
    part_is_secret,
    part_label,
    part_order,
    reference_error,
    same_friendly,
    suggest_name,
)
from mcparr.credentials import (
    OWN_DATA_REFUSAL,
    CredentialError,
    CredentialFile,
    fits,
    is_own_file,
    resolve_reference,
    source_identity,
    with_retired,
    without_retired,
)
from mcparr.db import Database
from mcparr.files import FileReadsStuckError, FileTooLargeError, read_in_thread, read_regular
from mcparr.kinds.base import Choice, Folder, ServiceKind
from mcparr.kinds.common import get_json
from mcparr.kinds.emby import URL_NOTE as EMBY_URL_NOTE
from mcparr.kinds.threadfin import URL_NOTE as THREADFIN_URL_NOTE
from mcparr.logins import LoginLocks, is_login_withheld, login_gate
from mcparr.outbound.client import ServiceClient
from mcparr.runtime import USER_NAME_PARTS, origin_string
from mcparr.safety import markers
from mcparr.safety.masker import mask_for_log, mask_text, mask_text_found
from mcparr.safety.redact import HeldSecrets, holding, process_held
from mcparr.tools.registry import ToolContext
from mcparr.tools.stack import ProbeResult, run_probe
from mcparr.writes.settings import drop_instance

BACKUP_FILE: Final = "config.yaml.bak"
MAX_VALUE_LENGTH: Final = 4096
MAX_PARTS: Final = 16
MAX_PATH_LENGTH: Final = 1024
# How long Test waits for a file kind's paths: a hung mount ends the check, not the request.
PATH_CHECK_SECONDS: Final = 15.0
_FILE_FORMATS: Final = ("raw", "dotenv", "yaml")


@dataclass(frozen=True)
class Problem:
    """One field of the form that a refusal is about (#558): ``field`` is ``name``,
    ``friendly_name``, ``url``, ``credential`` or ``options``; ``key`` is the credential part or the
    option, where the server knows it and it is a plain word that holds nothing typed into a
    credential field; ``message`` is the sentence for the field."""

    field: str
    key: str | None
    message: str


class InstanceError(Exception):
    """A change or a Test the interface refuses. The message never holds a credential value."""

    def __init__(
        self,
        status: int,
        message: str,
        *,
        field: str | None = None,
        suggestion: str | None = None,
        problems: tuple[Problem, ...] = (),
    ) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        # The form field the message is about, and a value to offer in its place (#463).
        self.field = field
        self.suggestion = suggestion
        # Every field a refusal is about, each with its own sentence (#558). ``message`` and
        # ``field`` stay the first one, as they were, for a page that was loaded before an upgrade.
        self.problems = problems or ((Problem(field, None, message),) if field is not None else ())


_LOCATED = re.compile(r"config\.yaml: ([A-Za-z0-9_.]+): (.*)", re.DOTALL)
_BOUNDS = (
    (re.compile(r"Input should be less than or equal to (\S+)"), r"must be at most \1"),
    (re.compile(r"Input should be greater than or equal to (\S+)"), r"must be at least \1"),
    (re.compile(r"Input should be a valid integer.*"), "must be a whole number"),
)


def plain(error: ConfigError) -> str:
    """A validation error of ``config.yaml`` as a sentence for the page: the field in words and
    not as a path, and no library wording (``Value error,``, ``Input should be``). The rule itself
    is the server's, here as in ``config.yaml``; the page repeats none of it (#463)."""
    found = _LOCATED.fullmatch(str(error))
    if found is None:
        return str(error)
    path, message = found.groups()
    parts = path.split(".")
    message = message.removeprefix("Value error, ")
    for pattern, words in _BOUNDS:
        message = pattern.sub(words, message)
    last = parts[-1]
    if message.startswith(last):
        return message
    label = last.replace("_", " ")
    if parts[0] == "log_export" and len(parts) > 2 and parts[1].isdigit():
        return f"Destination {int(parts[1]) + 1}, {label}: {message}"
    return f"{label[0].upper() + label[1:]}: {message}"


_PLACE = re.compile(r"instances\[\d+\] \([^)]*\): (.*)", re.DOTALL)
_FORM_WORDS = (
    (
        re.compile(r"url must be http.*"),
        "The URL must start with http:// or https:// and name a host, with an optional port and "
        "base path. It cannot hold a user name, a query or a backslash.",
        "url",
    ),
    (re.compile(r"url is required for .*"), "A URL is required for this app.", "url"),
    (re.compile(r".* is read from files and takes no url"), "This app takes no URL.", "url"),
    (
        re.compile(r"missing credential parts \[(.*)\]"),
        None,
        "credential",
    ),
    (re.compile(r"invalid options: (.+): Extra inputs are not permitted"), None, "options"),
    (
        re.compile(r"unknown credential parts \[.*\]"),
        "This app has no credential part of that name.",
        "credential",
    ),
    (re.compile(r"unknown kind .*"), "This kind of app is not known.", None),
)

# A typed key is named in the sentence only if it is short and plain, and the masker finds nothing
# in it to hide: it may be a value the person typed into the wrong box.
_PLAIN_KEY = re.compile(r"[A-Za-z0-9_.-]{1,32}")


def _typed_key(key: str, typed: Iterable[str] = ()) -> str | None:
    """``key`` in quotes, as it was typed, or None if it is long, odd or looks like a secret."""
    if _PLAIN_KEY.fullmatch(key) is None or holds_a_credential(key, typed) or mask_text(key) != key:
        return None
    return f"'{key}'"


def _safe(sentence: str, typed: Iterable[str]) -> bool:
    """False if the sentence holds a value MCParr holds or one just typed into a credential field,
    or something the masker would hide."""
    return not holds_a_credential(sentence, typed) and mask_text(sentence) == sentence


def _option_label(path: str) -> str:
    """An option's path in words: ``log_containers.1`` is "Log containers, entry 2"."""
    words, *places = path.split(".")
    label = words.replace("_", " ").capitalize()
    for place in places:
        label += f", entry {int(place) + 1}" if place.isdigit() else ""
    return label


def _columns(schema: KindSchema | None, option: str) -> dict[str, str]:
    """The fields of an option that is a list of records, each with its title; empty for any
    other option, or where the app is not known."""
    if schema is None:
        return {}
    root = schema.options.model_json_schema()
    items = root.get("properties", {}).get(option, {}).get("items", {})
    record = root.get("$defs", {}).get(str(items.get("$ref", "")).removeprefix("#/$defs/"), {})
    return {
        name: str(value.get("title", name)) for name, value in record.get("properties", {}).items()
    }


def _parts_sentence(rest: str) -> str | None:
    """The refusal of a set of credential parts, with each part by its label (#682)."""
    one = re.fullmatch(r"give exactly one credential: ([a-z0-9_, ]+)", rest)
    if one is not None:
        named = re.sub(r"\b(?!(?:and|or)\b)[a-z][a-z0-9_]*", lambda m: part_label(m[0]), one[1])
        return f"Give one credential: {named}."
    together = re.fullmatch(r"give all of \[(.+)\] or none of them", rest)
    if together is not None:
        names = sorted(re.findall(r"'([a-z0-9_]+)'", together[1]), key=part_order)
        return f"Give {' and '.join(map(part_label, names))} together, or neither."
    return None


def _read_message(
    text: str, typed: Iterable[str] = (), schema: KindSchema | None = None
) -> tuple[str, str | None, tuple[Problem, ...]]:
    """One message of a refusal: the sentence, the field it is about, and the problems it names.
    A ``key`` is given only for a name that the app's schema has (``schema``, where known): never
    a piece of what was typed."""
    parts = None if schema is None else schema.credential_parts
    options = None if schema is None else frozenset(schema.options.model_fields)

    def known(name: str, names: frozenset[str] | None) -> str | None:
        if names is not None:
            return name if name in names else None
        return name if _typed_key(name, typed) is not None else None

    found = _PLACE.fullmatch(text)
    if found is None:
        return plain(ConfigError(text)), None, ()
    rest = found.group(1)
    # Which parts go together is a fault of the credential as a whole, so it names no one part.
    sentence = _parts_sentence(rest)
    if sentence is not None:
        return sentence, "credential", (Problem("credential", None, sentence),)
    for pattern, words, about in _FORM_WORDS:
        match = pattern.fullmatch(rest)
        if match is None:
            continue
        if about == "credential" and words is None:
            names = re.findall(r"'([A-Za-z0-9_]+)'", match.group(1))
            label = match.group(1).replace("'", "").replace("_", " ")
            return (
                f"Add the missing credential: {label}.",
                about,
                tuple(
                    Problem(
                        about,
                        known(name, parts),
                        f"Add the missing credential: {name.replace('_', ' ')}.",
                    )
                    for name in names
                ),
            )
        if words is not None:
            if about is None:
                return words, None, ()
            return words, about, (Problem(about, None, words),)
        inside = re.fullmatch(r"([a-z][a-z_]*)\.(\d+)\..+", match.group(1), re.DOTALL)
        if inside is not None and (option := known(inside.group(1), options)) is not None:
            # A key of a row that is not one of its boxes: the row is named, never the key.
            number = int(inside.group(2)) + 1
            sentence = f"{_option_label(option)}, row {number}: has a field this app does not know."
            return sentence, about, (Problem("options", option, sentence),)
        named = _typed_key(match.group(1), typed)
        sentence = (
            "This app has no such option."
            if named is None
            else f"This app has no option called {named}."
        )
        return sentence, about, (Problem("options", None, sentence),)
    invalid = re.fullmatch(r"invalid options: ([\w.]+): (.*)", rest, re.DOTALL)
    if invalid is not None:
        path = invalid.group(1)
        label = _option_label(path)
        message = invalid.group(2).removeprefix("Value error, ")
        for pattern, words in _BOUNDS:
            message = pattern.sub(words, message)
        sentence = f"{label}: {message}"
        key = known(path.split(".")[0], options)
        record = re.fullmatch(r"(\w+)\.(\d+)\.(\w+)", path)
        if record is not None:
            option, row, column = record.groups()
            title = _columns(schema, option).get(column)
            if title is not None:
                # The key names the box.
                sentence = f"{_option_label(option)}, row {int(row) + 1}, {title}: {message}"
                key = path
        if not _safe(sentence, typed) or _typed_key(path.split(".")[0], typed) is None:
            # A name from the typed text, or one that looks like a secret: not repeated.
            sentence = "An option is not valid."
            return sentence, "options", (Problem("options", None, sentence),)
        return sentence, "options", (Problem("options", key, sentence),)
    return rest[0].upper() + rest[1:], None, ()


def form_error(error: ConfigError, typed: Iterable[str] = ()) -> tuple[str, str | None]:
    """A refusal of an instance form as a sentence for the field, and the field it is about.
    No place in ``config.yaml`` and no library wording (#463): the rules are the schema's, and
    the page repeats none of them."""
    sentence, about, _ = _read_message(str(error), typed)
    return sentence, about


def form_problems(
    error: ConfigError, typed: Iterable[str] = (), schema: KindSchema | None = None
) -> tuple[Problem, ...]:
    """Every field a refusal is about, the first fault's first (#558): the faults of the address,
    the credential and the options, each read on its own."""
    found: list[Problem] = []
    for text in (str(error), *error.more):
        for problem in _read_message(text, typed, schema)[2]:
            if problem not in found:
                found.append(problem)
    return tuple(found)


# --- reading and writing config.yaml --------------------------------------------------------------


def revision_of(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def read_config_bytes(data_dir: Path) -> bytes:
    """The bytes of ``config.yaml``; an empty document if there is none."""
    try:
        return read_regular(data_dir / CONFIG_FILE, MAX_CONFIG_BYTES)
    except FileNotFoundError:
        return b""
    except (OSError, FileTooLargeError) as error:
        raise InstanceError(409, f"config.yaml cannot be read: {type(error).__name__}") from None


def parse_bytes(raw: bytes, kinds: Mapping[str, ServiceKind], tools: frozenset[str]) -> Config:
    """Parse ``config.yaml``'s bytes as a start would; an empty file is the default config."""
    return parse_config(load_document(raw), kinds=kind_schemas(kinds), tools=tools)


def load_document(raw: bytes) -> object:
    """``config.yaml``'s bytes as plain data, as a start reads them; an empty file is ``{}``."""
    try:
        return yamlstrict.load(raw.decode("utf-8")) if raw.strip() else {}
    except yaml.YAMLError as error:
        mark = getattr(error, "problem_mark", None)
        where = f" (line {mark.line + 1})" if mark is not None else ""
        raise ConfigError(f"config.yaml is not valid YAML{where}") from None
    except (UnicodeDecodeError, yamlstrict.StrictYamlError) as error:
        raise ConfigError(f"config.yaml cannot be read: {error}") from None


def kind_schemas(kinds: Mapping[str, ServiceKind]) -> dict[str, Any]:
    return {name: kind.schema for name, kind in kinds.items()}


def config_document(config: Config) -> dict[str, Any]:
    """``config`` as the plain data ``config.yaml`` holds, defaults left out."""
    data = config.model_dump(mode="json", exclude_defaults=True, exclude={"masking", "writes"})
    # A JSON round trip gives every value its own object, so YAML writes no anchors, which the
    # strict loader refuses.
    document: dict[str, Any] = json.loads(json.dumps(data))
    if config.masking is not None:
        # Written back as loaded. A JSON dump would change what the section means: bytes
        # (`!!binary`, masked) become a string, so `address: !!binary c2hvdw==` would read as
        # `show`, a float that is not a number becomes null, a set becomes a list. A copy has no
        # shared objects, so YAML writes no anchors here either.
        document["masking"] = copy.deepcopy(config.masking)
    # As loaded too: a value that switches nothing on must not become one that does.
    if config.writes is not None:
        document["writes"] = copy.deepcopy(config.writes)
    return document


def _dump(config: Config) -> bytes:
    text = yaml.safe_dump(
        config_document(config), sort_keys=False, allow_unicode=True, default_flow_style=False
    )
    header = "# Written by MCParr's interface. Comments are not kept.\n"
    return (header + text).encode("utf-8")


# For a page that checks what a save would write before it writes it.
dump_config = _dump


CHANGED_SINCE_LOADED: Final = "config.yaml changed since this page loaded; reload it"


def ensure_unchanged(data_dir: Path, previous: bytes) -> None:
    """Refuse a change planned against ``previous`` if ``config.yaml`` no longer holds it: a hand
    edit since the page, or the change, read it would otherwise be lost (#23)."""
    if read_config_bytes(data_dir) != previous:
        raise InstanceError(409, CHANGED_SINCE_LOADED)


_CONFIG_WRITE = threading.Lock()


def write_config(data_dir: Path, config: Config, previous: bytes) -> bytes:
    """Write ``config`` atomically, keeping ``previous`` as the backup. Returns the new bytes.

    The file is read again just before it is replaced, and the write refused if it no longer
    holds ``previous`` (#23), so the backup is the file as it was on disk."""
    raw = _dump(config)
    # One writer at a time in this process: the save of the change settings runs in a worker
    # thread, so the check and the replacement must not be split by another save.
    with _CONFIG_WRITE:
        ensure_unchanged(data_dir, previous)
        path = data_dir / CONFIG_FILE
        if path.is_symlink():
            # Write the file the link names, so the link (a mounted config, say) stays in place.
            path = path.resolve(strict=True)
        try:
            mode = stat.S_IMODE(path.stat().st_mode)
        except FileNotFoundError:
            mode = 0o600
        if previous:
            write_atomic(data_dir / BACKUP_FILE, previous, mode)
        write_atomic(path, raw, mode)
    return raw


_log = logging.getLogger("mcparr.web")


def restore_config(data_dir: Path, previous: bytes, written: bytes) -> None:
    """Put ``previous`` back after a write of ``written`` that has to be undone. A file that no
    longer holds ``written`` was edited since, and is left as it is."""
    try:
        if read_config_bytes(data_dir) != written:
            return
        path = data_dir / CONFIG_FILE
        if path.is_symlink():
            path = path.resolve(strict=True)
        mode = stat.S_IMODE(path.stat().st_mode)
        write_atomic(path, previous, mode)
    except (OSError, InstanceError) as error:
        _log.error("config.yaml could not be put back: %s", type(error).__name__)


def write_atomic(path: Path, content: bytes, mode: int) -> None:
    fd, temp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), mode)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise


# --- what the browser sees ------------------------------------------------------------------------


@dataclass(frozen=True)
class KindLabel:
    """How the kind picker shows a kind: its app's name, its group, and other names it covers."""

    title: str
    group: str
    also: tuple[str, ...] = ()
    # A line of advice the form shows under the URL.
    url_note: str | None = None
    # Names of the app's container images, where they differ from the app's name (#503).
    images: tuple[str, ...] = ()
    # A neutral Lucide icon that says what the app does, by its kebab-case name; never a brand's
    # logo. The interface knows a fixed set and draws a plain box for any other (#460).
    icon: str = "box"


# The picker's groups, in the order it shows them; a kind with no label goes in "Other", last.
KIND_GROUPS: Final = ("Arr apps", "Downloads", "Media", "Books", "System", "Other")
KIND_LABELS: Final[Mapping[str, KindLabel]] = {
    "sonarr": KindLabel("Sonarr", "Arr apps", icon="tv"),
    "radarr": KindLabel("Radarr", "Arr apps", icon="film"),
    "lidarr": KindLabel("Lidarr", "Arr apps", icon="music"),
    "bazarr": KindLabel("Bazarr", "Arr apps", icon="captions"),
    "prowlarr": KindLabel("Prowlarr", "Arr apps", icon="rss"),
    "recyclarr": KindLabel("Recyclarr", "Arr apps", icon="recycle"),
    "qbittorrent": KindLabel(
        "qBittorrent", "Downloads", images=("qbittorrent-nox",), icon="arrow-down-to-line"
    ),
    "sabnzbd": KindLabel("SABnzbd", "Downloads", icon="newspaper"),
    "nzbget": KindLabel("NZBGet", "Downloads", icon="newspaper"),
    "transmission": KindLabel("Transmission", "Downloads", icon="arrow-down-to-line"),
    "deluge": KindLabel("Deluge", "Downloads", icon="arrow-down-to-line"),
    "qbitmanage": KindLabel("qbit_manage", "Downloads", icon="list-checks"),
    "autobrr": KindLabel("autobrr", "Downloads", icon="zap"),
    "flaresolverr": KindLabel("FlareSolverr", "Downloads", icon="shield-check"),
    "mousehole": KindLabel("MouseHole", "Downloads", icon="waypoints"),
    "threadfin": KindLabel("Threadfin", "Media", url_note=THREADFIN_URL_NOTE, icon="radio-tower"),
    "plex": KindLabel(
        "Plex", "Media", images=("pms-docker", "plex-media-server"), icon="circle-play"
    ),
    "jellyfin": KindLabel("Jellyfin", "Media", icon="clapperboard"),
    "emby": KindLabel(
        "Emby", "Media", images=("embyserver",), url_note=EMBY_URL_NOTE, icon="monitor-play"
    ),
    "tautulli": KindLabel("Tautulli", "Media", icon="chart-no-axes-combined"),
    "tracearr": KindLabel("Tracearr", "Media", icon="radar"),
    "seerr": KindLabel("Seerr", "Media", ("Overseerr", "Jellyseerr"), icon="ticket"),
    "maintainerr": KindLabel("Maintainerr", "Media", icon="brush-cleaning"),
    "kometa": KindLabel("Kometa", "Media", icon="layout-grid"),
    "tdarr": KindLabel("Tdarr", "Media", images=("tdarr_node",), icon="repeat"),
    "calibreweb": KindLabel("Calibre-Web", "Books", ("Calibre-Web Automated",), icon="book-open"),
    "readmeabook": KindLabel("ReadMeABook", "Books", icon="library"),
    "shelfmark": KindLabel("Shelfmark", "Books", icon="bookmark"),
    "openaudible": KindLabel("OpenAudible", "Books", icon="headphones"),
    "docker": KindLabel("Docker", "System", icon="container"),
    "kuma": KindLabel("Uptime Kuma", "System", icon="activity"),
    "npm": KindLabel("Nginx Proxy Manager", "System", ("NPM",), icon="network"),
}


def app_name(kind: str) -> str:
    """The app's proper name ("Calibre-Web", "Uptime Kuma") for a kind, or the kind's own word where
    MCParr has no label for it. Every page that names an app takes it from here (#463)."""
    label = KIND_LABELS.get(kind)
    return label.title if label is not None else kind


def kind_views(kinds: Mapping[str, ServiceKind]) -> list[dict[str, Any]]:
    """Each kind's form: the instance form is generated from this, so a new kind needs no UI."""
    views = []
    for name, kind in sorted(kinds.items()):
        schema = kind.schema
        label = KIND_LABELS.get(name, KindLabel(name, "Other"))
        views.append(
            {
                "name": name,
                "title": app_name(name),
                "icon": label.icon,
                "group": label.group,
                "group_rank": KIND_GROUPS.index(label.group),
                "also": list(label.also),
                "url_note": label.url_note,
                "url_required": schema.url_required,
                "credential_parts": [
                    {
                        "name": part,
                        "label": part_label(part),
                        "required": part in schema.required_parts,
                        "secret": part_is_secret(part),
                    }
                    for part in sorted(schema.credential_parts, key=part_order)
                ],
                "alternatives": [sorted(alt, key=part_order) for alt in schema.alternative_parts],
                "options": schema.options.model_json_schema(),
                # The options that are lists of names the app can list: the page shows them as
                # checkboxes, from the route that reads the names (#503).
                "choices": sorted(kind.choices),
                "testable": kind.probe is not None or kind.paths is not None,
            }
        )
    return views


def _source_view(source: CredentialSource, stored: Mapping[str, str], part: str) -> dict[str, Any]:
    if isinstance(source, StoredCredential):
        return {"source": "stored", "set": part in stored}
    if isinstance(source, EnvReference):
        return {"source": "env", "env": source.env}
    return {
        "source": "file",
        "file": str(source.file),
        "format": source.format.value,
        "key": source.key,
    }


def is_confirmed(instance: Instance, db: Database) -> bool:
    """True if every credential part of ``instance`` is bound to its URL's origin."""
    if not instance.credential:
        return True
    if instance.url is None:
        return False
    origin = origin_string(instance.url)
    return all(
        db.is_bound(source_identity(source, instance=instance.name, part=part), origin)
        for part, source in instance.credential.items()
    )


def holds_a_credential(text: str, typed: Iterable[str] = ()) -> bool:
    """Whether the masker finds a stored password or key in ``text``, in any form it reads (case,
    HTML references, a JSON escape, percent encoding), or a value ``typed`` in the form it came
    with. It is the masker the pages use, asked with the credentials only: a held user name or an
    address is hidden by the pages as before, but is no reason to refuse a name (#468)."""
    held = process_held()
    values = [*(markers.credentials_of(held) if held is not None else ()), *typed]
    if not values:
        return False
    with holding(HeldSecrets(values)):
        return mask_text_found(text)[1]


NAME_HOLDS_VALUE: Final = (
    "This name contains a stored password or key, so it would be hidden everywhere. "
    "Choose another name."
)
NAME_HIDDEN_NOTE: Final = (
    "The saved friendly name contains a stored password or key, so pages show it hidden. "
    "Type another name, or leave this empty to have none."
)


def refuse_secret_name(draft: Draft) -> None:
    """Refuse a friendly name that holds a stored password or key, at its field, without the
    value in the message and without saying whose it is (#468): a name is shown on every page and
    sent in answers, and what can be saved is what can be shown."""
    name = draft.entry.get("friendly_name")
    typed = [v for v in draft.new_values.values() if v]
    if isinstance(name, str) and holds_a_credential(name, typed):
        raise InstanceError(400, NAME_HOLDS_VALUE, field="friendly_name")


def shown_name(instance: Instance) -> str | None:
    """The friendly name as a page shows it: masked like any text MCParr shows, so a held
    credential typed into it is hidden. None where the instance has none."""
    if instance.friendly_name is None:
        return None
    return mask_for_log(instance.friendly_name)


def instance_labels(config: Config) -> dict[str, str]:
    """The friendly name, as a page shows it, of each instance that has one, by instance name."""
    return {i.name: label for i in config.instances if (label := shown_name(i)) is not None}


def instance_view(instance: Instance, credentials: CredentialFile, db: Database) -> dict[str, Any]:
    stored = credentials.stored.get(instance.name, {})
    hidden = instance.friendly_name is not None and holds_a_credential(instance.friendly_name)
    return {
        "kind": instance.kind,
        "app": app_name(instance.kind),
        "name": instance.name,
        # The operator's text as written (for the form) and as the pages show it: masked like
        # any text, so a held credential in it is hidden (#468).
        # A name that holds a stored password (written by hand) is not given back to the form,
        # which would save its hidden text: the field is empty and says why.
        "friendly_name": (
            None if instance.friendly_name is None or hidden else instance.friendly_name
        ),
        "friendly_name_hidden": hidden,
        "label": shown_name(instance),
        "url": instance.url,
        "enabled": instance.enabled,
        "credential": {
            part: _source_view(source, stored, part) for part, source in instance.credential.items()
        },
        "options": dict(instance.options),
        "confirmed": is_confirmed(instance, db),
    }


# --- a draft from the browser ---------------------------------------------------------------------


@dataclass(frozen=True)
class Draft:
    """An instance as the form sent it: the config entry, and any newly entered stored values."""

    entry: dict[str, Any]
    new_values: Mapping[str, str] = field(repr=False)


def _text(value: object, what: str, *, limit: int = MAX_VALUE_LENGTH) -> str:
    if not isinstance(value, str) or len(value) > limit:
        raise InstanceError(400, f"{what} must be text of at most {limit} characters")
    return value


# A credential part's name as a schema writes one: only such a name is repeated.
_PART_NAME: Final = re.compile(r"[a-z][a-z0-9_]{0,31}")


def _enter_a_value(part: str) -> InstanceError:
    """A stored credential part with no value, marked at its field. The part's name is repeated
    only if it is a plain name, as a schema's are: never a piece of what was typed."""
    words = part.replace("_", " ")
    plain_name = _PART_NAME.fullmatch(part) is not None
    sentence = f"Enter a value for {words}." if plain_name else "Enter a value."
    return InstanceError(
        400,
        sentence,
        field="credential",
        problems=(Problem("credential", part if plain_name else None, sentence),),
    )


def _enter_values(parts: list[str]) -> InstanceError:
    """:func:`_enter_a_value` for each of ``parts``, as one refusal."""
    errors = [_enter_a_value(part) for part in parts]
    return InstanceError(
        400,
        errors[0].message,
        field="credential",
        problems=tuple(error.problems[0] for error in errors),
    )


def _secret(value: object, part: str) -> str:
    text = _text(value, f"credential {part!r}").strip()
    if not text:
        raise _enter_a_value(part)
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in text):
        raise InstanceError(400, f"credential {part!r}: the value holds control characters")
    return text


def parse_draft(data: object) -> Draft:
    """Turn the form's JSON into a config entry. Validation of the entry is parse_config's job."""
    if not isinstance(data, dict):
        raise InstanceError(400, "instance must be an object")
    allowed = {"kind", "name", "friendly_name", "url", "enabled", "credential", "options"}
    if not set(data) <= allowed:
        raise InstanceError(400, f"instance has unknown fields: {sorted(set(data) - allowed)}")
    app = _text(data.get("kind"), "kind", limit=64)
    name = data.get("name")
    # A name that is only too long is refused at its field like any other wrong name, so that it
    # hides no other fault (#613).
    if isinstance(name, str) and len(name) > 64:
        raise InstanceError(400, NAME_RULE, field="name", suggestion=suggest_name(name[:64]))
    entry: dict[str, Any] = {"kind": app, "name": _text(name, "name", limit=64)}
    if not is_name(entry["name"]):
        raise InstanceError(400, NAME_RULE, field="name", suggestion=suggest_name(entry["name"]))
    friendly = data.get("friendly_name")
    if isinstance(friendly, str) and len(friendly) > 200:
        raise InstanceError(400, FRIENDLY_NAME_RULE, field="friendly_name")
    if friendly is not None and not (isinstance(friendly, str) and friendly.strip(" ") == ""):
        cleaned = clean_friendly_name(_text(friendly, "friendly name", limit=200))
        if cleaned is None:
            raise InstanceError(400, FRIENDLY_NAME_RULE, field="friendly_name")
        entry["friendly_name"] = cleaned
    url = data.get("url")
    if url is not None and url != "":
        if isinstance(url, str) and len(url) > 2048:
            raise InstanceError(400, "url must be text of at most 2048 characters", field="url")
        entry["url"] = _text(url, "url", limit=2048).strip()
    enabled = data.get("enabled", True)
    if not isinstance(enabled, bool):
        raise InstanceError(400, "enabled must be true or false")
    entry["enabled"] = enabled
    options = data.get("options", {})
    if not isinstance(options, dict):
        raise InstanceError(400, "options must be an object")
    entry["options"] = options
    credential = data.get("credential", {})
    if not isinstance(credential, dict) or len(credential) > MAX_PARTS:
        raise InstanceError(400, f"credential must be an object of at most {MAX_PARTS} parts")
    sources: dict[str, Any] = {}
    new_values: dict[str, str] = {}
    for part, source in credential.items():
        part = _text(part, "a credential part", limit=64)
        try:
            sources[part], value = _source(part, source)
        except InstanceError as error:
            # Every refusal of a part is a refusal of its field (#619).
            if error.problems:
                raise
            key = part if _PART_NAME.fullmatch(part) else None
            raise InstanceError(
                error.status,
                error.message,
                field="credential",
                problems=(Problem("credential", key, error.message),),
            ) from None
        if value is not None:
            new_values[part] = value
    entry["credential"] = sources
    return Draft(entry, new_values)


def _source(part: str, source: object) -> tuple[dict[str, Any], str | None]:
    """One credential part of the form: its entry for the config, and a newly typed value."""
    if not isinstance(source, dict):
        raise InstanceError(400, f"credential {part!r} must be an object")
    kind = source.get("source")
    if kind == "stored":
        if not set(source) <= {"source", "value"}:
            raise InstanceError(400, f"credential {part!r}: unknown fields")
        value = source.get("value")
        return {"stored": True}, None if value is None else _secret(value, part)
    reference: dict[str, Any]
    if kind == "env":
        if not set(source) <= {"source", "env"}:
            raise InstanceError(400, f"credential {part!r}: unknown fields")
        reference = {"env": _text(source.get("env"), f"credential {part!r}", limit=128)}
    elif kind == "file":
        if not set(source) <= {"source", "file", "format", "key"}:
            raise InstanceError(400, f"credential {part!r}: unknown fields")
        reference = {"file": _text(source.get("file"), f"credential {part!r}")}
        fmt = source.get("format", "raw")
        if fmt not in _FILE_FORMATS:
            raise InstanceError(400, f"credential {part!r}: format is raw, dotenv or yaml")
        reference["format"] = fmt
        if source.get("key") is not None:
            reference["key"] = _text(source["key"], f"credential {part!r}", limit=256)
    else:
        raise InstanceError(400, f"credential {part!r}: source is stored, env or file")
    # A reference written wrong is said at its own field, and hides no other fault (#619).
    refused = reference_error(part, reference)
    if refused is not None:
        raise InstanceError(400, plain(refused))
    return reference, None


# --- a change -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Change:
    """A validated change, ready to write.

    ``interim`` holds every stored value the old and the new config need, so the reloader accepts
    whatever it reads between the writes; ``credentials`` is the final file.
    """

    config: Config
    interim: CredentialFile = field(repr=False)
    credentials: CredentialFile = field(repr=False)
    instance: Instance | None
    unbound: tuple[tuple[str, str], ...]
    removed_identities: tuple[str, ...]
    stored: Mapping[str, str] = field(repr=False, default_factory=dict)


@dataclass(frozen=True)
class Workspace:
    """What a change is made against: the file as read, and the context to validate it."""

    raw: bytes
    config: Config
    credentials: CredentialFile = field(repr=False)
    kinds: Mapping[str, ServiceKind]
    tools: frozenset[str]
    env: Mapping[str, str] = field(repr=False)
    db: Database
    data_dir: Path

    @property
    def revision(self) -> str:
        return revision_of(self.raw)


def _documents(config: Config) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = config_document(config).get("instances", [])
    return entries


def _find(config: Config, name: str) -> int:
    for index, instance in enumerate(config.instances):
        if instance.name == name:
            return index
    raise InstanceError(404, f"no instance named {name!r}")


# A name that is only a stand-in while the rest of a draft is read, so that a wrong name does not
# hide the other wrong fields (#613).
_STAND_IN = "name-being-fixed"


def _stand_in(rest: dict[str, Any], error: InstanceError, done: set[str]) -> bool:
    """Puts a stand-in for what ``error`` is about, so that the rest of the draft can be read.
    False where there is none to put, so the reading ends there."""
    if error.field == "credential":
        credential = rest.get("credential")
        part = error.problems[0].key
        if part is None or f"credential:{part}" in done or not isinstance(credential, dict):
            return False
        if part not in credential:
            return False
        done.add(f"credential:{part}")
        rest["credential"] = {**credential, part: {"source": "stored", "value": _STAND_IN}}
        return True
    if error.field == "name" and "name" not in done:
        done.add("name")
        rest["name"] = _STAND_IN
    elif error.field == "url" and "url" not in done:
        done.add("url")
        rest.pop("url", None)
    elif error.field == "friendly_name" and "friendly_name" not in done:
        done.add("friendly_name")
        rest.pop("friendly_name", None)
    else:
        return False
    return True


def _refuse_taken(ws: Workspace, entry: Mapping[str, Any], previous: str | None) -> None:
    """Refuse an id or a friendly name that clashes with another instance's, at its field. Loading
    a config says this of whichever entry comes later, so an edit of an earlier one would be
    refused for its own faults first and hide it (#619). A friendly name that is another's id is
    said of the draft's own entry, so loading it is enough."""
    others = [i for i in ws.config.instances if i.name != previous]
    name: str = entry["name"]
    if any(i.name == name for i in others):
        raise InstanceError(400, "Instance name used twice", field="name")
    if any(same_friendly(i.friendly_name or "") == same_friendly(name) for i in others):
        raise InstanceError(400, "This is the name of another instance.", field="name")
    friendly: str | None = entry.get("friendly_name")
    if friendly is None:
        return
    key = same_friendly(friendly)
    if any(same_friendly(i.friendly_name or "") == key for i in others):
        raise InstanceError(400, "Another instance has this friendly name.", field="friendly_name")


def _missing_values(ws: Workspace, draft: Draft, previous: str | None) -> InstanceError | None:
    """The stored parts of the app's that have no value, where the draft cannot be read as a
    whole and :func:`_stored_values` so never runs (#619)."""
    kind = ws.kinds.get(draft.entry["kind"])
    if kind is None:
        return None
    old = ws.credentials.stored.get(previous, {}) if previous is not None else {}
    missing = [
        part
        for part, source in draft.entry["credential"].items()
        if part in kind.schema.credential_parts
        and source == {"stored": True}
        and part not in draft.new_values
        and part not in old
    ]
    return _enter_values(missing) if missing else None


def read_draft(ws: Workspace, data: object, previous: str | None, *, saving: bool = False) -> Draft:
    """:func:`parse_draft`, and every wrong field at once: where a field is refused, the rest of
    the draft is read with a stand-in for it, and the faults of the others are added to the
    refusal (#613, #619). A draft with any fault is refused, so a stand-in is never saved.
    ``saving`` also refuses a friendly name that holds a stored value (:func:`refuse_secret_name`),
    as a Save always has; a Test saves no name."""
    if previous is not None:
        # Nothing of a draft is read for an instance that is not there.
        _find(ws.config, previous)
    rest = dict(data) if isinstance(data, dict) else data
    first: InstanceError | None = None
    problems: list[Problem] = []
    done: set[str] = set()

    def add(error: InstanceError) -> None:
        nonlocal first
        first = first or error
        for problem in error.problems:
            # A field read with a stand-in keeps its first sentence, about what was typed in it.
            part = f":{problem.key}" if problem.field == "credential" else ""
            if problem.field + part not in done and problem not in problems:
                problems.append(problem)

    draft: Draft | None = None
    for _ in range(2 * MAX_PARTS + 4):
        parsed: Draft | None = None
        try:
            parsed = draft = parse_draft(rest)
            if saving:
                refuse_secret_name(parsed)
            _refuse_taken(ws, parsed.entry, previous)
            entries = _documents(ws.config)
            if previous is None:
                entries.append(parsed.entry)
            else:
                entries[_find(ws.config, previous)] = parsed.entry
            config = _with_instances(ws, entries, parsed.new_values.values())
            instance = next(i for i in config.instances if i.name == parsed.entry["name"])
            _stored_values(instance, parsed, previous, ws)
            break
        except InstanceError as again:
            if not again.problems:
                if first is None:
                    raise
                break
            add(again)
            if isinstance(rest, dict) and _stand_in(rest, again, done):
                continue
            missing = None if parsed is None else _missing_values(ws, parsed, previous)
            if missing is not None:
                add(missing)
            break
    if first is None and draft is not None:
        return draft
    if first is None:
        raise InstanceError(400, "the instance could not be read")
    raise InstanceError(
        first.status,
        first.message,
        field=first.field,
        suggestion=first.suggestion,
        problems=tuple(problems),
    )


def _with_instances(
    ws: Workspace,
    entries: list[dict[str, Any]],
    typed: Iterable[str] = (),
    *,
    dropped: Iterable[str] = (),
    renamed: Mapping[str, str] | None = None,
) -> Config:
    """The config with ``entries`` as its instances. ``dropped`` names lose what the settings of
    changes hold for them. ``renamed`` maps an old name to the new one, which a tie of a
    container to its media server is carried to."""
    document = config_document(ws.config)
    for name in dropped:
        if "writes" in document:
            left = drop_instance(document["writes"], name, renamed_to=(renamed or {}).get(name))
            if left is None:
                del document["writes"]
            else:
                document["writes"] = left
    document["instances"] = entries
    try:
        return parse_config(document, kinds=kind_schemas(ws.kinds), tools=ws.tools)
    except ConfigError as error:
        text = str(error)
        if "friendly name used twice" in text:
            raise InstanceError(
                400, "Another instance has this friendly name.", field="friendly_name"
            ) from None
        if "friendly name is another instance's name" in text:
            raise InstanceError(
                400, "This is the name of another instance.", field="friendly_name"
            ) from None
        sentence, field = form_error(error, typed)
        at = re.match(r"instances\[(\d+)\]", str(error))
        kind = (
            entries[int(at.group(1))].get("kind")
            if at and int(at.group(1)) < len(entries)
            else None
        )
        schemas = kind_schemas(ws.kinds)
        raise InstanceError(
            400,
            sentence,
            field=field,
            problems=form_problems(
                error, typed, schemas.get(kind) if isinstance(kind, str) else None
            ),
        ) from None


def _pairs(instance: Instance) -> list[tuple[str, str]]:
    """The (credential identity, origin) bindings ``instance`` needs to send its credential."""
    if instance.url is None:
        return []
    origin = origin_string(instance.url)
    return [
        (source_identity(source, instance=instance.name, part=part), origin)
        for part, source in instance.credential.items()
    ]


def _resolve(
    instance: Instance, stored: Mapping[str, str], ws: Workspace
) -> tuple[dict[str, str], list[tuple[str, str]]]:
    """The draft's credential values and the bindings they need."""
    values: dict[str, str] = {}
    view = with_stored(ws.credentials, instance.name, stored)
    for part, source in instance.credential.items():
        try:
            values[part] = resolve_reference(
                source,
                instance=instance.name,
                part=part,
                credentials=view,
                env=ws.env,
                data_dir=ws.data_dir,
            )
        except CredentialError as error:
            raise InstanceError(400, str(error)) from None
    return values, _pairs(instance)


def with_stored(
    credentials: CredentialFile, name: str, stored: Mapping[str, str]
) -> CredentialFile:
    """``credentials`` with ``name``'s stored parts replaced by ``stored`` (removed if empty)."""
    merged = {k: dict(v) for k, v in credentials.stored.items()}
    if stored:
        merged[name] = dict(stored)
    else:
        merged.pop(name, None)
    return dataclasses.replace(credentials, stored=merged)


def _stored_values(
    instance: Instance, draft: Draft, previous: str | None, ws: Workspace
) -> dict[str, str]:
    """The stored parts the instance will have: newly entered, else kept from before."""
    old = ws.credentials.stored.get(previous, {}) if previous is not None else {}
    values: dict[str, str] = {}
    for part, source in instance.credential.items():
        if not isinstance(source, StoredCredential):
            continue
        if part in draft.new_values:
            values[part] = draft.new_values[part]
        elif part in old:
            values[part] = old[part]
        else:
            raise _enter_a_value(part)
    return values


def _stored_identity(name: str, part: str) -> str:
    return source_identity(StoredCredential(stored=True), instance=name, part=part)


def _carried(before: Instance | None, instance: Instance, part: str) -> bool:
    """True if ``part`` is a stored value the instance already had, under the same name, for the
    same origin. Only such a value may rely on an existing binding: a stored binding is keyed by
    the instance's name, so after a create, a rename or a source change an old binding (left by a
    hand-deleted instance, say) must not count."""
    return (
        before is not None
        and before.name == instance.name
        and isinstance(before.credential.get(part), StoredCredential)
        and before.url is not None
        and instance.url is not None
        and origin_string(before.url) == origin_string(instance.url)
    )


def _unbound(
    ws: Workspace, instance: Instance, before: Instance | None
) -> tuple[tuple[str, str], ...]:
    """The bindings a Save of ``instance`` confirms: the ones this change makes new or moves.

    A part the form left as the saved instance has it (same name, same address, same source) and
    that is not confirmed was changed by hand in ``config.yaml``. A Save that changes something
    else does not confirm it: only :func:`plan_confirm` does."""
    if instance.url is None:
        return ()
    origin = origin_string(instance.url)
    unbound = []
    for part, source in instance.credential.items():
        identity = source_identity(source, instance=instance.name, part=part)
        fresh = isinstance(source, StoredCredential) and not _carried(before, instance, part)
        if not fresh and (
            ws.db.is_bound(identity, origin) or _left_as_saved(before, instance, part)
        ):
            continue
        unbound.append((identity, origin))
    return tuple(unbound)


def _left_as_saved(before: Instance | None, instance: Instance, part: str) -> bool:
    """True if ``part`` has the same source, name and address as in ``before``."""
    if before is None or before.name != instance.name or before.url is None or instance.url is None:
        return False
    old = before.credential.get(part)
    return (
        old is not None
        and origin_string(before.url) == origin_string(instance.url)
        and source_identity(old, instance=before.name, part=part)
        == source_identity(instance.credential[part], instance=instance.name, part=part)
    )


def plan_confirm(ws: Workspace, name: str) -> tuple[Instance, tuple[tuple[str, str], ...]]:
    """The saved instance ``name`` and the bindings its confirmation writes: every credential part
    not yet bound to its address, as ``config.yaml`` has it now."""
    instance = ws.config.instances[_find(ws.config, name)]
    if instance.url is None:
        return instance, ()
    origin = origin_string(instance.url)
    return instance, tuple(
        (identity, origin)
        for part, source in instance.credential.items()
        if not ws.db.is_bound(
            identity := source_identity(source, instance=instance.name, part=part), origin
        )
    )


def _all_stored_identities(ws: Workspace, instance: Instance) -> set[str]:
    """Every stored identity the instance's kind could have had, whatever its sources are now."""
    kind = ws.kinds.get(instance.kind)
    parts = set(instance.credential) | (set(kind.schema.credential_parts) if kind else set())
    return {_stored_identity(instance.name, part) for part in parts}


def _user_names_only(parts: Mapping[str, str]) -> set[str]:
    """The values of ``parts`` held only as a user name, never as another part (#333)."""
    names = {value for part, value in parts.items() if part in USER_NAME_PARTS}
    return names - {value for part, value in parts.items() if part not in USER_NAME_PARTS}


def _merged(credentials: CredentialFile, name: str, stored: Mapping[str, str]) -> CredentialFile:
    """``credentials`` with ``stored`` added under ``name``, removing nothing."""
    merged = {k: dict(v) for k, v in credentials.stored.items()}
    merged.setdefault(name, {}).update(stored)
    if not merged[name]:
        del merged[name]
    return dataclasses.replace(credentials, stored=merged)


def plan_save(
    ws: Workspace, draft: Draft, previous: str | None, *, now: float | None = None
) -> Change:
    """Validate saving ``draft`` (new, or replacing the instance named ``previous``).

    A stored value the instance no longer has is kept in the credential file, held, for the
    configured days from ``now`` (#148). Credential references are resolved later, by
    :func:`check_references`, after the plan, so a plan's refusals come first."""
    entries = _documents(ws.config)
    before: Instance | None = None
    if previous is None:
        entries.append(draft.entry)
    else:
        index = _find(ws.config, previous)
        before = ws.config.instances[index]
        entries[index] = draft.entry
    # A name that is left, or taken by a new or renamed instance, carries no opt-in.
    name = str(draft.entry["name"])
    # The new name first, so that a tie that named it already is not given to the renamed one.
    dropped = () if previous == name else tuple(n for n in (name, previous) if n is not None)
    renamed = {} if previous is None else {previous: name}
    config = _with_instances(
        ws, entries, draft.new_values.values(), dropped=dropped, renamed=renamed
    )
    instance = next(i for i in config.instances if i.name == draft.entry["name"])
    stored = _stored_values(instance, draft, previous, ws)
    moment = time.time() if now is None else now
    days = config.server.changed_credentials_held_days
    final = ws.credentials
    if previous is not None and previous != instance.name:
        final = with_stored(final, previous, {})
    final = with_stored(final, instance.name, stored)
    had = ws.credentials.stored.get(previous if previous is not None else instance.name, {})
    final = with_retired(
        final,
        instance.name,
        [value for value in had.values() if value not in stored.values()],
        previous=previous,
        now=moment,
        days=days,
        user_names=_user_names_only(had),
    )
    # The interim file already holds each value it replaces, so the old value is still removed
    # from answers whatever step fails after it is written (R4).
    current = ws.credentials.stored.get(instance.name, {})
    interim = with_retired(
        _merged(ws.credentials, instance.name, stored),
        instance.name,
        [value for part, value in current.items() if stored.get(part, value) != value],
        now=moment,
        days=days,
        user_names=_user_names_only(current),
    )
    if not (fits(interim) and fits(final)):
        raise InstanceError(422, "the credential file would be too large: store shorter values")
    old_identities = _all_stored_identities(ws, before) if before is not None else set()
    new_identities = _all_stored_identities(ws, instance)
    kept = {
        _stored_identity(instance.name, p)
        for p, s in instance.credential.items()
        if isinstance(s, StoredCredential)
    }
    unbound = _unbound(ws, instance, before)
    removed = (old_identities | new_identities) - kept
    return Change(config, interim, final, instance, unbound, tuple(sorted(removed)), stored)


def check_references(ws: Workspace, change: Change) -> None:
    """Resolve an enabled instance's references, or the next reload would fail. A disabled
    instance's need not resolve, but none may name one of MCParr's own files."""
    if change.instance is None:
        return
    if change.instance.enabled:
        _resolve(change.instance, change.stored, ws)
        return
    for source in change.instance.credential.values():
        if isinstance(source, FileReference) and is_own_file(source.file, ws.data_dir):
            raise InstanceError(400, OWN_DATA_REFUSAL)


def plan_delete(ws: Workspace, name: str) -> Change:
    index = _find(ws.config, name)
    old = ws.config.instances[index]
    entries = _documents(ws.config)
    del entries[index]
    config = _with_instances(ws, entries, dropped=(name,))
    credentials = without_retired(with_stored(ws.credentials, name, {}), name)
    removed = tuple(sorted(_all_stored_identities(ws, old)))
    return Change(config, ws.credentials, credentials, None, (), removed)


# --- Test -----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class TestPlan:
    """What Test will send, or check: validated; values come from :func:`test_values`."""

    instance: Instance
    kind: ServiceKind
    stored: Mapping[str, str] = field(repr=False)


def plan_test(ws: Workspace, draft: Draft, previous: str | None) -> TestPlan:
    entries = _documents(ws.config)
    if previous is not None:
        entries[_find(ws.config, previous)] = draft.entry
    else:
        entries.append(draft.entry)
    config = _with_instances(ws, entries, draft.new_values.values())
    instance = next(i for i in config.instances if i.name == draft.entry["name"])
    kind = ws.kinds[instance.kind]
    stored = _stored_values(instance, draft, previous, ws)
    return TestPlan(instance, kind, stored)


async def read_choices(
    context: ToolContext, kind: ServiceKind, instance: str, option: str
) -> list[Choice]:
    """The names an option that is a list of names can be chosen from (#503), read from the app
    with the one request its tool already sends: no new permission on the app. Raises what a tool
    call raises (an instance not enabled, an address not confirmed, an app that does not answer)."""
    listing = kind.choices[option]
    client = context.client(instance)
    try:
        listed = await get_json(client, listing.request)
    finally:
        await client.aclose()
    return listing.names(listed)


def test_values(ws: Workspace, plan: TestPlan) -> dict[str, str]:
    """The credential values Test sends. Test records no binding and asks for none."""
    values, _ = _resolve(plan.instance, plan.stored, ws)
    return values


def login_withheld(ws: Workspace, plan: TestPlan, values: Mapping[str, str]) -> bool:
    """True if Test's credential is one whose login was rejected (R1), so the interface can offer
    to try it once more."""
    return is_login_withheld(plan.kind, values, ws.db, ws.credentials)


async def run_test(
    plan: TestPlan,
    values: Mapping[str, str],
    transport: httpx.AsyncBaseTransport | None,
    db: Database,
    credential_file: CredentialFile,
    login_locks: LoginLocks,
    *,
    retry_login: int | None = None,
) -> ProbeResult:
    """Send the kind's status request (never the app's own connection test), or check files.

    ``retry_login`` is the rejection mark taken when the administrator asked for a retry: the
    credential's rejections up to it are claimed for one login, and cleared only if that login
    succeeds (#46)."""
    kind, instance = plan.kind, plan.instance
    if kind.request_list is not None and kind.probe is not None and instance.url is not None:
        client = ServiceClient(
            instance.name,
            instance.url,
            kind.narrowed(kind.probe_requests),
            headers=kind.headers(values),
            body_credentials=kind.body_credentials(values),
            handshake=kind.handshake,
            sessions=login_locks.sessions,
            max_response_bytes=kind.max_response_bytes,
            transport=transport,
            # The same stored rejections as every tool call (R1): a credential whose login was
            # rejected is not tried again by Test either, until it changes or a retry is asked for.
            login=login_gate(
                kind,
                instance.name,
                values,
                db,
                credential_file,
                login_locks,
                retry=retry_login,
                testing=True,
            ),
        )
        probed = await run_probe(kind, client, instance.name)
        if probed.state != "ok" or kind.paths is None:
            return probed
        # A kind read both ways (Calibre-Web and its ingest folder): its paths must be readable too.
        checked = await _checked_in_time(kind, instance)
        return probed if checked.state == "ok" else checked
    return await _checked_in_time(kind, instance)


async def _checked_in_time(kind: ServiceKind, instance: Instance) -> ProbeResult:
    """:func:`check_paths` through the capped file reads, ending at ``PATH_CHECK_SECONDS`` (#190).

    A hung mount leaves the check behind, as it does a tool's read, rather than hold the request
    and one of the worker threads the rest of MCParr shares.
    """
    with anyio.move_on_after(PATH_CHECK_SECONDS):
        try:
            return await read_in_thread(check_paths, kind, instance)
        except FileReadsStuckError:
            return ProbeResult(
                "error",
                detail="too many file reads are under way; try again later",
                reason=reasons.UNREADABLE,
            )
    return ProbeResult(
        "error",
        detail=f"the paths did not answer within {PATH_CHECK_SECONDS:g} seconds",
        reason=reasons.TIMED_OUT,
    )


def check_paths(kind: ServiceKind, instance: Instance) -> ProbeResult:
    """Check that each path a file-read kind needs is there and readable."""
    if kind.paths is None:
        return ProbeResult("error", detail="this kind has nothing to test", reason=reasons.INTERNAL)
    options: BaseModel = kind.schema.options.model_validate(dict(instance.options))
    for path in kind.paths(options):
        shown = str(path)[:200]
        if len(str(path)) > MAX_PATH_LENGTH:
            return ProbeResult(
                "error", detail=f"{shown}...: the path is too long", reason=reasons.BAD_ARGUMENTS
            )
        try:
            if not path.exists():
                return ProbeResult(
                    "error", detail=f"{shown} is not there", reason=reasons.NOT_FOUND
                )
            if isinstance(path, Folder) and not path.is_dir():
                return ProbeResult(
                    "error", detail=f"{shown} is not a folder", reason=reasons.UNREADABLE
                )
            if not os.access(path, os.R_OK | (os.X_OK if path.is_dir() else 0)):
                return ProbeResult(
                    "error", detail=f"{shown} cannot be read", reason=reasons.UNREADABLE
                )
        except (OSError, ValueError) as error:
            return ProbeResult(
                "error",
                detail=f"{shown} cannot be checked: {type(error).__name__}",
                reason=reasons.UNREADABLE,
            )
    return ProbeResult("ok")

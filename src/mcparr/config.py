"""MCParr's configuration file, ``config.yaml`` in the data directory (PRD sections 7 and 8).

Loading is strict (PRD rule R6): an unknown key, an unknown instance kind, an unknown tool name in
the allowlist, or an invalid value stops startup with a message naming the problem. The instance
kinds and tool names are passed in by the caller, so this module does not depend on any service
module.

``MCPARR_ALLOWED_HOSTS`` and ``MCPARR_ALLOWED_ORIGINS`` (comma-separated) win over the file, so a
locked-out interface can be fixed without it; :func:`effective_allowlists` says where each list's
value comes from. ``MCPARR_BIND`` wins over ``server.bind``, so a container image can listen on
every IPv4 address before any ``config.yaml`` exists; :func:`effective_bind` says where it comes
from.
"""

from __future__ import annotations

import ipaddress
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, Final, Literal

import httpx
import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Discriminator,
    Field,
    Tag,
    ValidationError,
    field_validator,
    model_validator,
)

from mcparr import yamlstrict
from mcparr.files import FileTooLargeError, NotRegularFileError, read_regular
from mcparr.outbound.client import origin_of

CONFIG_FILE: Final = "config.yaml"
MAX_CONFIG_BYTES: Final = 1024 * 1024
# Chosen to differ from every Servarr app's default port (Sonarr 8989, Radarr 7878, Lidarr 8686,
# Readarr 8787, Prowlarr 9696, Whisparr 6969; each app's ConfigFileProvider.cs, read 2026-12-16).
DEFAULT_PORT: Final = 9797
ENV_ALLOWED_HOSTS: Final = "MCPARR_ALLOWED_HOSTS"
ENV_ALLOWED_ORIGINS: Final = "MCPARR_ALLOWED_ORIGINS"
ENV_BIND: Final = "MCPARR_BIND"

_NAME = r"^[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?$"
# What the interface says about a name, and offers in its place. The pattern above is the one rule:
# the words and the suggestion come from here, so no page repeats it.
NAME_RULE: Final = (
    "An instance's id (its name) has 1 to 32 characters: lowercase letters, digits and hyphens, "
    "starting and ending with a letter or a digit."
)
_NAME_RE = re.compile(_NAME)


def is_name(value: str) -> bool:
    return _NAME_RE.fullmatch(value) is not None


def suggest_name(value: str) -> str | None:
    """The allowed name nearest to ``value`` (``Radarr 4K`` gives ``radarr-4k``), or None where
    nothing of it is left or it is allowed already."""
    folded = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")
    words = re.sub(r"[^a-z0-9]+", "-", folded.lower()).strip("-")[:32].strip("-")
    return words if words and words != value and is_name(words) else None


_HOSTNAME = re.compile(
    r"(?=.{1,253}\Z)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*"
)
_ENV_NAME = r"^[A-Za-z_][A-Za-z0-9_]*$"


class ConfigError(Exception):
    """The configuration is invalid; the message says where and why, never a credential value.

    ``more`` holds the messages of the other faults of one instance's address, credential and
    options, which are checked independently, so that the interface can mark each field (#558).
    The first one is the message; a reader that knows only the message reads what it always did."""

    def __init__(self, message: str, more: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.more = more


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class LogLevel(StrEnum):
    DEBUG = "debug"
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


class HttpTransport(_Strict):
    """The MCP Streamable HTTP transport at ``/mcp``. Its bearer token is kept as a hash
    elsewhere."""

    enabled: bool = False


def _normalize_host(value: str) -> str:
    host = value.strip().lower()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        pass
    if not _HOSTNAME.fullmatch(host):
        raise ValueError(f"not a host name or address (no port, no scheme): {value!r}")
    return host


def _normalize_origin(value: str) -> str:
    match = re.fullmatch(
        r"(https?)://(\[[^\]]+\]|[^/:\[\]@]+)(?::([0-9]{1,5}))?/?", value.strip(), re.I
    )
    if not match:
        raise ValueError(f"not an origin (scheme://host[:port]): {value!r}")
    scheme = match.group(1).lower()
    host = _normalize_host(match.group(2))
    port = int(match.group(3)) if match.group(3) else (443 if scheme == "https" else 80)
    if not 0 < port < 65536:
        raise ValueError(f"port out of range in origin: {value!r}")
    shown_host = f"[{host}]" if ":" in host else host
    return f"{scheme}://{shown_host}:{port}"


_HOST_HEADER: Final = re.compile(r"(\[[0-9A-Fa-f:.]{2,45}\]|[^:\[\]]{1,253})(?::(\d{1,5}))?")
_MAX_PORT: Final = 65535


def host_without_port(value: str) -> str | None:
    """The host part of a ``Host`` header, normalized; None if it is not a host (or its port is
    not one: 0, or above 65535). Only the spaces and tabs HTTP allows around a value are removed
    (#12)."""
    match = _HOST_HEADER.fullmatch(value.strip(" \t"))
    if match is None or (match.group(2) is not None and not 0 < int(match.group(2)) <= _MAX_PORT):
        return None
    if match.group(1) != match.group(1).strip():
        return None  # other space around the host (a no-break space), which a config value may have
    try:
        return normalize_hosts([match.group(1)])[0]
    except ValueError:
        return None


def normalized_origin(value: str) -> str | None:
    """An ``Origin`` header, normalized; None if it is not one. Only the spaces and tabs HTTP
    allows around a value are removed (#12)."""
    value = value.strip(" \t")
    if any(c.isspace() for c in value):
        return None  # other space, around the value or inside it (a no-break space)
    try:
        return normalize_origins([value])[0]
    except ValueError:
        return None


def _strings(values: list[object]) -> list[str]:
    if not all(isinstance(v, str) for v in values):
        raise ValueError("every entry must be a string")
    return [v for v in values if isinstance(v, str)]


def normalize_hosts(values: list[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(_normalize_host(v) for v in values))


def normalize_origins(values: list[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(_normalize_origin(v) for v in values))


class Server(_Strict):
    bind: str = "127.0.0.1"
    port: Annotated[int, Field(ge=1, le=65535)] = DEFAULT_PORT
    url_base: str = ""
    allowed_hosts: tuple[str, ...] | None = None
    allowed_origins: tuple[str, ...] | None = None
    trusted_proxies: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = ()
    http_transport: HttpTransport = HttpTransport()
    log_level: LogLevel = LogLevel.INFO
    activity_retention_days: Annotated[int, Field(ge=1, le=3650)] = 30
    log_retention_days: Annotated[int, Field(ge=1, le=3650)] = 14
    changed_credentials_held_days: Annotated[int, Field(ge=0, le=3650)] = 30
    # Keep small snapshots of each app (a version, counts, keyed hashes), so stack_timeline can
    # say what changed since a time (#537). False stops keeping them and deletes those kept.
    keep_snapshots: bool = True

    @field_validator("bind")
    @classmethod
    def _bind(cls, value: str) -> str:
        try:
            return str(ipaddress.ip_address(value))
        except ValueError as error:
            raise ValueError("bind must be an IP address, such as 127.0.0.1 or 0.0.0.0") from error

    @field_validator("url_base")
    @classmethod
    def _url_base(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        if value and not re.fullmatch(r"(?:/[A-Za-z0-9._~-]+)+", value):
            raise ValueError("url_base must be empty or a path such as /mcparr")
        return value

    @field_validator("allowed_hosts", mode="before")
    @classmethod
    def _hosts(cls, value: object) -> object:
        return normalize_hosts(_strings(value)) if isinstance(value, list) else value

    @field_validator("trusted_proxies", mode="before")
    @classmethod
    def _proxies(cls, value: object) -> object:
        if not isinstance(value, list):
            return value
        try:
            return tuple(
                dict.fromkeys(ipaddress.ip_network(v, strict=False) for v in _strings(value))
            )
        except ValueError as error:
            raise ValueError("trusted_proxies holds IP addresses or networks") from error

    @field_validator("allowed_origins", mode="before")
    @classmethod
    def _origins(cls, value: object) -> object:
        return normalize_origins(_strings(value)) if isinstance(value, list) else value


class ToolDefault(StrEnum):
    ENABLED = "enabled"
    DISABLED = "disabled"


class Tools(_Strict):
    """The tool allowlist: ``default`` applies to every tool not named in ``overrides``."""

    default: ToolDefault = ToolDefault.ENABLED
    overrides: Mapping[str, ToolDefault] = Field(default_factory=dict)

    def is_enabled(self, tool: str) -> bool:
        return self.overrides.get(tool, self.default) is ToolDefault.ENABLED


class EnvReference(_Strict):
    env: Annotated[str, Field(pattern=_ENV_NAME)]

    @property
    def identity(self) -> str:
        return f"env:{self.env}"


class FileFormat(StrEnum):
    RAW = "raw"
    DOTENV = "dotenv"
    YAML = "yaml"


class FileReference(_Strict):
    file: Path
    format: FileFormat = FileFormat.RAW
    key: str | None = None

    @model_validator(mode="after")
    def _key_matches_format(self) -> FileReference:
        if any(ord(c) < 0x20 or ord(c) == 0x7F for c in str(self.file)):
            raise ValueError("a credential file path cannot hold control characters")
        if not self.file.is_absolute():
            raise ValueError("a credential file reference needs an absolute path")
        if self.format is FileFormat.RAW and self.key is not None:
            raise ValueError("a raw credential file takes no key")
        if self.format is not FileFormat.RAW and not self.key:
            raise ValueError(f"a {self.format.value} credential file needs a key")
        if self.format is FileFormat.DOTENV and not re.fullmatch(
            r"[A-Za-z_][A-Za-z0-9_]*", self.key or ""
        ):
            raise ValueError("a dotenv key is a variable name")
        if self.format is FileFormat.YAML and not re.fullmatch(
            r"[^.\s]+(?:\.[^.\s]+)*", self.key or ""
        ):
            raise ValueError("a yaml key is a dotted path such as qbt.pass")
        return self

    @property
    def identity(self) -> str:
        suffix = f"#{self.key}" if self.key else ""
        return f"file:{self.file}{suffix}"


class StoredCredential(_Strict):
    """A credential part kept in the credential file, entered through the web interface."""

    stored: Literal[True]


def _source_kind(value: object) -> str | None:
    """Pick the credential source model from the one key that names it, so an error names it."""
    if isinstance(value, Mapping):
        for key in ("env", "file", "stored"):
            if key in value:
                return key
        return None
    for key, model in (
        ("env", EnvReference),
        ("file", FileReference),
        ("stored", StoredCredential),
    ):
        if isinstance(value, model):
            return key
    return None


type CredentialSource = Annotated[
    Annotated[EnvReference, Tag("env")]
    | Annotated[FileReference, Tag("file")]
    | Annotated[StoredCredential, Tag("stored")],
    Discriminator(
        _source_kind,
        custom_error_type="credential_source",
        custom_error_message="a credential source is one of env:, file: or stored: true",
    ),
]


FRIENDLY_NAME_RULE: Final = (
    "A friendly name has 1 to 60 characters on one line: letters of any language, digits, spaces "
    "and common signs, no control characters and no < or >."
)
MAX_FRIENDLY_NAME: Final = 60


def same_friendly(value: str) -> str:
    """``value`` as names are compared (#468): in compatibility form, in one letter case, with
    spaces collapsed, so names that look alike count as equal (full width letters, extra spaces)."""
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


_JOINER = "\u200d"
_VARIATION_16 = "\ufe0f"


def _joins_emoji(text: str, at: int) -> bool:
    """Whether the zero width joiner at ``text[at]`` sits inside an emoji sequence (a family or a
    profession): a symbol or skin tone, or the emoji form mark, before it, and a symbol after."""
    if at == 0 or at + 1 >= len(text):
        return False
    before, after = text[at - 1], text[at + 1]
    return (before == _VARIATION_16 or unicodedata.category(before) in {"So", "Sk"}) and (
        unicodedata.category(after) in {"So", "Sk"}
    )


def clean_friendly_name(value: str) -> str | None:
    """``value`` as a friendly name (spaces at the ends dropped), or
    None where it is empty, too long, has a < or > (a fence's marks, #468), or has a character
    that is not text on one line (a control, format, line or paragraph separator, private or
    unassigned character). The joiner inside an emoji sequence (a family) is text; any other
    invisible character is not."""
    text = value.strip(" ")
    if not text or len(text) > MAX_FRIENDLY_NAME:
        return None
    for at, char in enumerate(text):
        if char == _JOINER and _joins_emoji(text, at):
            continue
        if char in "<>" or (char != " " and unicodedata.category(char)[0] in {"C", "Z"}):
            return None
    return text


class Instance(_Strict):
    kind: str
    name: Annotated[str, Field(pattern=_NAME)]
    # What a person calls it (``Radarr UHD``), beside the id an assistant passes to a tool (#468).
    # The operator's own text: shown as text, never as markup, and masked like any text.
    friendly_name: str | None = None

    @field_validator("friendly_name")
    @classmethod
    def _friendly(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = clean_friendly_name(value)
        if cleaned is None:
            raise ValueError(FRIENDLY_NAME_RULE)
        return cleaned

    url: str | None = None
    enabled: bool = True
    credential: Mapping[str, CredentialSource] = Field(default_factory=dict)
    options: Mapping[str, Any] = Field(default_factory=dict)


# How a credential part is shown: a user name first and in clear text, then the password, then
# any other part by name.
_LEADING_PARTS: Final = ("username", "password")
_PART_LABELS: Final = {
    "username": "User name",
    "password": "Password",
    "api_key": "API key",
    "token": "Token",
}


def part_order(part: str) -> tuple[int, str]:
    """A sort key for credential parts, in the order a form shows them."""
    leading = _LEADING_PARTS.index(part) if part in _LEADING_PARTS else len(_LEADING_PARTS)
    return leading, part


def part_label(part: str) -> str:
    """A credential part's name for a person: ``API key`` for ``api_key``."""
    return _PART_LABELS.get(part) or part.replace("_", " ").capitalize()


def part_is_secret(part: str) -> bool:
    """False for a user name, which a form shows as typed; every other part is masked."""
    return part != "username"


@dataclass(frozen=True)
class KindSchema:
    """What a service kind accepts in an instance: its credential parts and its options model.

    ``url_required`` is false for a kind read only from mounted files. ``alternative_parts`` are
    the ways a kind can be given its credential (qBittorrent's username and password, or its API
    key): an instance gives exactly one of them, whole, and no part of another.
    """

    name: str
    credential_parts: frozenset[str]
    required_parts: frozenset[str]
    options: type[BaseModel]
    url_required: bool = True
    alternative_parts: tuple[frozenset[str], ...] = ()
    # Optional parts an instance gives all of or none of (Threadfin's user name and password).
    together_parts: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        alternatives = self.alternative_parts
        if len(alternatives) == 1 or any(not alt for alt in alternatives):
            raise ValueError(f"{self.name}: alternatives are two or more non-empty sets of parts")
        if sum(len(alt) for alt in alternatives) != len(frozenset().union(*alternatives)):
            raise ValueError(f"{self.name}: alternative credential parts overlap")
        if not frozenset().union(*alternatives) <= self.credential_parts - self.required_parts:
            raise ValueError(f"{self.name}: an alternative names a required or unknown part")

    def alternatives_text(self) -> str:
        """The alternatives, for a person: ``username and password, or api_key``."""
        return ", or ".join(
            " and ".join(sorted(alt, key=part_order)) for alt in self.alternative_parts
        )


# --- log export (PRD section 8): syslog destinations the server process sends its logs to.


class SyslogFormat(StrEnum):
    RFC5424 = "rfc5424"
    RFC3164 = "rfc3164"


class SyslogTransport(StrEnum):
    UDP = "udp"
    TCP = "tcp"
    TLS = "tls"


class Framing(StrEnum):
    """RFC 6587 framing for TCP; TLS always uses octet counting (RFC 5425), UDP needs none."""

    NEWLINE = "newline"
    OCTET_COUNTING = "octet-counting"


class MessageFormat(StrEnum):
    JSON = "json"
    TEXT = "text"


# RFC 5424 section 6.2.1, table 1.
FACILITIES: Final[Mapping[str, int]] = {
    "kern": 0,
    "user": 1,
    "mail": 2,
    "daemon": 3,
    "auth": 4,
    "syslog": 5,
    "lpr": 6,
    "news": 7,
    "uucp": 8,
    "cron": 9,
    "authpriv": 10,
    "ftp": 11,
    "ntp": 12,
    "security": 13,
    "console": 14,
    "solaris-cron": 15,
    **{f"local{n}": 16 + n for n in range(8)},
}
Facility = Literal[
    "kern",
    "user",
    "mail",
    "daemon",
    "auth",
    "syslog",
    "lpr",
    "news",
    "uucp",
    "cron",
    "authpriv",
    "ftp",
    "ntp",
    "security",
    "console",
    "solaris-cron",
    "local0",
    "local1",
    "local2",
    "local3",
    "local4",
    "local5",
    "local6",
    "local7",
]
DEFAULT_SYSLOG_PORT: Final = 514
DEFAULT_SYSLOG_TLS_PORT: Final = 6514
# RFC 5424 section 6.1: a receiver must accept records of 480 octets; 65507 is the largest UDP
# payload over IPv4.
MIN_RECORD_BYTES: Final = 480
MAX_RECORD_BYTES: Final = 65507
# RFC 5426 section 3.2: a UDP receiver should accept 2048 octets; larger datagrams are fragmented
# or refused (EMSGSIZE), and a record that never fits would stop the destination.
MAX_UDP_RECORD_BYTES: Final = 2048


class LogDestination(_Strict):
    name: Annotated[str, Field(pattern=_NAME)]
    enabled: bool = True
    host: str
    port: Annotated[int, Field(ge=1, le=65535)] | None = None
    transport: SyslogTransport = SyslogTransport.UDP
    framing: Framing = Framing.NEWLINE
    format: SyslogFormat = SyslogFormat.RFC5424
    message: MessageFormat = MessageFormat.JSON
    facility: Facility = "user"
    hostname: str | None = None
    app_log: bool = True
    activity: bool = True
    max_bytes: Annotated[int, Field(ge=MIN_RECORD_BYTES, le=MAX_RECORD_BYTES)] = 8192
    tls_verify: bool = True
    tls_ca_file: str | None = None

    @field_validator("host")
    @classmethod
    def _host(cls, value: str) -> str:
        return _normalize_host(value)

    @field_validator("hostname")
    @classmethod
    def _hostname(cls, value: str | None) -> str | None:
        # RFC 5424 section 6.2.4: printable US-ASCII, no space, at most 255 characters.
        if value is not None and not re.fullmatch(r"[\x21-\x7e]{1,255}", value):
            raise ValueError("hostname must be 1 to 255 printable ASCII characters, no spaces")
        return value

    @field_validator("tls_ca_file")
    @classmethod
    def _ca_file(cls, value: str | None) -> str | None:
        if value is not None and (value == "" or re.search(r"[\x00-\x1f\x7f]", value)):
            raise ValueError("tls_ca_file must be a path, with no control characters")
        return value

    @property
    def effective_port(self) -> int:
        if self.port is not None:
            return self.port
        return (
            DEFAULT_SYSLOG_TLS_PORT
            if self.transport is SyslogTransport.TLS
            else DEFAULT_SYSLOG_PORT
        )

    @property
    def effective_max_bytes(self) -> int:
        if self.transport is SyslogTransport.UDP:
            return min(self.max_bytes, MAX_UDP_RECORD_BYTES)
        return self.max_bytes

    @property
    def effective_framing(self) -> Framing:
        return Framing.OCTET_COUNTING if self.transport is SyslogTransport.TLS else self.framing


class Config(_Strict):
    server: Server = Server()
    tools: Tools = Tools()
    instances: tuple[Instance, ...] = ()
    log_export: tuple[LogDestination, ...] = ()
    # Which kinds of value each service shows (#333). Kept as loaded, and written back as loaded
    # (``config_document``). Whatever is written here is read by
    # :func:`mcparr.masking_policy.resolve`, which fails to the strict side instead of refusing the
    # file, so a wrong entry (a typo, a value that is not ``show`` or ``mask``) never stops a start
    # or a reload. The file as a whole is still read by the strict loader: a duplicate key, an
    # alias, nesting over 32 levels or a key that is not a plain value makes ``config.yaml``
    # unreadable, here as anywhere else in it. Then a start fails with a message, and a reload
    # keeps the policy that is running.
    masking: Any = None
    # What the owner switches on for changes. Absent by default, and then nothing is on. Kept as
    # loaded, like ``masking``, and read by :func:`mcparr.writes.settings.resolve`, which fails to
    # the strict side.
    writes: Any = None


def proxy_hosts(url: str | None) -> frozenset[str]:
    """The names a container of an instance's own proxy goes by: the host of its address, and
    that host's first label."""
    if url is None:
        return frozenset()
    try:
        host = httpx.URL(url).host.casefold()
    except (ValueError, httpx.InvalidURL):
        return frozenset()
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return frozenset({host, host.split(".")[0]}) - {""}
    return frozenset({host})


@dataclass(frozen=True)
class Allowlist:
    values: tuple[str, ...]
    source: Literal["default", "config", "environment"]


@dataclass(frozen=True)
class Bind:
    value: str
    source: Literal["default", "config", "environment"]


def _validate_instances(config: Config, kinds: Mapping[str, KindSchema]) -> None:
    seen: set[str] = set()
    friendly_seen: set[str] = set()
    ids = {same_friendly(i.name) for i in config.instances}
    for index, instance in enumerate(config.instances):
        where = f"instances[{index}] ({instance.name})"
        own = instance.friendly_name
        if (
            own is not None
            and same_friendly(own) in ids
            and same_friendly(own) != same_friendly(instance.name)
        ):
            raise ConfigError(f"{where}: the friendly name is another instance's name")
        if instance.name in seen:
            raise ConfigError(f"{where}: instance name used twice")
        seen.add(instance.name)
        friendly = instance.friendly_name
        if friendly is not None:
            key = same_friendly(friendly)
            if key in friendly_seen:
                raise ConfigError(f"{where}: friendly name used twice")
            friendly_seen.add(key)
        schema = kinds.get(instance.kind)
        if schema is None:
            raise ConfigError(f"{where}: unknown kind {instance.kind!r}")
        problems = instance_problems(instance, schema, where)
        if problems:
            raise ConfigError(problems[0], tuple(problems[1:]))


def instance_problems(instance: Instance, schema: KindSchema, where: str) -> list[str]:
    """What is wrong with an instance's address, credential and options, each checked on its own
    and in this order: at most one message each. The first is what a refusal says; the page marks
    every field (#558)."""
    found: list[str] = []
    if schema.url_required:
        if instance.url is None:
            found.append(f"{where}: url is required for {instance.kind}")
        elif not _valid_url(instance.url):
            found.append(
                f"{where}: url must be http(s)://host[:port][/base], with a valid host and "
                "port and no user, query or backslash"
            )
    elif instance.url is not None:
        found.append(f"{where}: {instance.kind} is read from files and takes no url")
    found.extend(f"{where}: {text}" for text in _credential_problems(instance, schema))
    try:
        schema.options.model_validate(dict(instance.options))
    except ValidationError as error:
        found.extend(f"{where}: invalid options: {text}" for text in _option_problems(error))
    return found


def _credential_problems(instance: Instance, schema: KindSchema) -> list[str]:
    """The faults of an instance's credential parts, as sentences without their place: an unknown
    part and a missing one are both named, and where neither is, the first other fault."""
    found: list[str] = []
    unknown = set(instance.credential) - schema.credential_parts
    if unknown:
        found.append(f"unknown credential parts {sorted(unknown)}")
    missing = schema.required_parts - set(instance.credential)
    if missing:
        found.append(f"missing credential parts {sorted(missing)}")
    if found:
        return found
    if schema.alternative_parts:
        given = set(instance.credential) & frozenset().union(*schema.alternative_parts)
        if given not in schema.alternative_parts:
            return [f"give exactly one credential: {schema.alternatives_text()}"]
    if schema.together_parts:
        given_together = set(instance.credential) & schema.together_parts
        if given_together and given_together != schema.together_parts:
            return [f"give all of {sorted(schema.together_parts)} or none of them"]
    return []


def _option_problems(error: ValidationError) -> list[str]:
    """The first fault of each option that is wrong, in the order pydantic found them; in a list
    of records, of each field of each row, so that a form can mark them all."""
    seen: set[str] = set()
    found: list[str] = []
    for item in error.errors():
        # A fault that a list finds between its rows says which box it belongs to.
        context = item.get("ctx", {})
        if "row" in context and "column" in context:
            item["loc"] = (*item["loc"], context["row"], context["column"])
        place = str(item["loc"][0]) if item["loc"] else ""
        if len(item["loc"]) == 3 and isinstance(item["loc"][1], int):
            place = ".".join(str(part) for part in item["loc"])
        if place not in seen:
            seen.add(place)
            found.append(_error_text(item))
    return found


def _valid_url(url: str) -> bool:
    """A URL the guarded client can use: checked here so a bad one stops startup (R6)."""
    if not re.fullmatch(r"https?://[^/\s?#@\\]+(?:/[^\s?#\\]*)?", url, re.I):
        return False
    try:
        origin_of(httpx.URL(url))
    except (ValueError, httpx.InvalidURL):
        return False
    return True


def reference_error(part: str, reference: Mapping[str, object]) -> ConfigError | None:
    """What is wrong with how one credential part's source is written, as :func:`parse_config`
    says it of an instance, or None. The source is not read."""
    try:
        Instance.model_validate({"kind": "any", "name": "any", "credential": {part: reference}})
    except ValidationError as error:
        return ConfigError(f"config.yaml: {_first_error(error)}")
    return None


def _first_error(error: ValidationError) -> str:
    return _error_text(error.errors()[0])


def _error_text(first: Any) -> str:
    location = ".".join(str(part) for part in first["loc"]) or "(root)"
    if first["type"] == "string_pattern_mismatch":
        pattern = first.get("ctx", {}).get("pattern")
        if pattern == _NAME:
            return f"{location}: {NAME_RULE}"
        if pattern == _ENV_NAME:
            return (
                f"{location}: An environment variable's name has letters, digits and underscores "
                "and does not start with a digit."
            )
    return f"{location}: {in_words(first)}"


# What a pattern of a setting or an option allows, for a person. A pattern with no entry here (and
# that is not one of the two names above) is said as "has a form that is not allowed", which tells
# nobody what to type: tests/test_web_option_words.py fails for any such pattern of config.yaml or
# of a kind's options, so a new one is given words when it is first used.
_PATH_PATTERN: Final = r"^/[^\x00-\x1f\x7f]*$"
PATTERN_WORDS: Final = {
    _PATH_PATTERN: "must be a path that starts with /",
    r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$": (
        "must be a container's name: at most 128 letters, digits, underscores, dots and hyphens, "
        "starting with a letter or a digit"
    ),
    r"^[A-Za-z0-9_+-]{1,32}(?:/[A-Za-z0-9_+-]{1,32}){0,2}$": (
        "must be a time zone name such as America/Chicago"
    ),
}
# Types whose message the page rewrites itself (a bound, a whole number) or reads as a form word
# (an unknown option): left as pydantic words them here.
_LEFT_AS_WORDED: Final = frozenset(
    {
        "int_parsing",
        "int_from_float",
        "less_than_equal",
        "greater_than_equal",
        "extra_forbidden",
        "value_error",
        "assertion_error",
    }
)


_OWN_TYPES: Final = frozenset({"credential_source", "listed_twice"})


def _characters(count: object) -> str:
    return f"{count} character" + ("" if count == 1 else "s")


def in_words(item: Any) -> str:
    """The message of one validation error for a person: no library wording of the form
    ``String should ...`` or ``Input should ...``."""
    kind = item["type"]
    if kind in _LEFT_AS_WORDED:
        return str(item["msg"])
    ctx = item.get("ctx") or {}
    words: dict[str, str] = {
        "string_type": "must be text",
        "string_too_short": f"must be at least {_characters(ctx.get('min_length'))}",
        "string_too_long": f"must be at most {_characters(ctx.get('max_length'))}",
        "list_type": "must be a list",
        "set_type": "must be a list",
        "tuple_type": "must be a list",
        "dict_type": "must be a set of named values",
        "model_type": "must be a set of named values",
        "bool_type": "must be true or false",
        "bool_parsing": "must be true or false",
        "int_type": "must be a whole number",
        "float_type": "must be a number",
        "float_parsing": "must be a number",
        "missing": "is required",
        "none_required": "must be left empty",
        "too_short": f"must hold at least {ctx.get('min_length')} entries",
        "too_long": f"must hold at most {ctx.get('max_length')} entries",
        "greater_than": f"must be more than {ctx.get('gt')}",
        "less_than": f"must be less than {ctx.get('lt')}",
        "multiple_of": f"must be a multiple of {ctx.get('multiple_of')}",
        "finite_number": "must be a finite number",
    }
    if kind == "string_pattern_mismatch":
        pattern = str(ctx.get("pattern"))
        # A path that starts as it should fails on what it holds further on.
        if pattern == _PATH_PATTERN and str(item.get("input", "")).startswith("/"):
            return "must not hold control characters, such as a line break"
        return PATTERN_WORDS.get(pattern, "has a form that is not allowed")
    if kind in ("literal_error", "enum"):
        expected = str(ctx.get("expected", "")).replace("'", "")
        return f"must be one of {expected}" if expected else "is not one of the allowed values"
    if kind in words:
        return words[kind]
    # A type of the project's own (``PydanticCustomError``) has its own sentence; a type of the
    # library that is not worded above is said plainly.
    return str(item["msg"]) if kind in _OWN_TYPES else "is not valid"


def parse_config(data: object, *, kinds: Mapping[str, KindSchema], tools: frozenset[str]) -> Config:
    """Validate parsed YAML against the schema, the known kinds and the known tool names."""
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ConfigError("config.yaml must hold a mapping")
    try:
        config = Config.model_validate(data)
    except ValidationError as error:
        raise ConfigError(f"config.yaml: {_first_error(error)}") from None
    unknown_tools = set(config.tools.overrides) - tools
    if unknown_tools:
        raise ConfigError(
            f"config.yaml: tools.overrides names unknown tools {sorted(unknown_tools)}"
        )
    _validate_instances(config, kinds)
    names = [destination.name for destination in config.log_export]
    if len(set(names)) != len(names):
        raise ConfigError("config.yaml: log_export: a destination name is used twice")
    return config


def load_config(path: Path, *, kinds: Mapping[str, KindSchema], tools: frozenset[str]) -> Config:
    """Read and validate ``config.yaml``. A missing file means the defaults."""
    try:
        text = read_regular(path, MAX_CONFIG_BYTES).decode("utf-8")
    except FileNotFoundError:
        return parse_config({}, kinds=kinds, tools=tools)
    except FileTooLargeError:
        raise ConfigError(f"config.yaml is larger than {MAX_CONFIG_BYTES} bytes") from None
    except NotRegularFileError:
        raise ConfigError("config.yaml is not a regular file") from None
    except (OSError, UnicodeDecodeError) as error:
        raise ConfigError(f"config.yaml cannot be read: {type(error).__name__}") from None
    try:
        data = yamlstrict.load(text)
    except yamlstrict.StrictYamlError as error:
        raise ConfigError(f"config.yaml: {error}") from None
    except yaml.YAMLError as error:
        mark = getattr(error, "problem_mark", None)
        where = f" at line {mark.line + 1}" if mark is not None else ""
        raise ConfigError(f"config.yaml is not valid YAML{where}") from None
    return parse_config(data, kinds=kinds, tools=tools)


def _from_env(env: Mapping[str, str], name: str) -> list[str] | None:
    """The list an environment variable sets; None if it is unset or holds no entry.

    An empty value counts as unset, so a compose file that passes through an unset variable
    (``MCPARR_ALLOWED_HOSTS=${X}``) does not lock every client out.
    """
    raw = env.get(name)
    if raw is None:
        return None
    parts = [part for part in (p.strip() for p in raw.split(",")) if part]
    return parts or None


def effective_allowlists(config: Config, env: Mapping[str, str]) -> tuple[Allowlist, Allowlist]:
    """The Host and Origin allowlists in force, and where each comes from.

    Defaults: the Host list holds only ``localhost``; the Origin list only the server's own origins
    at ``localhost``. The environment wins over the file. Raises :class:`ConfigError` on a bad
    value.
    """
    try:
        env_hosts = _from_env(env, ENV_ALLOWED_HOSTS)
        env_origins = _from_env(env, ENV_ALLOWED_ORIGINS)
        hosts = (
            Allowlist(normalize_hosts(env_hosts), "environment")
            if env_hosts is not None
            else Allowlist(config.server.allowed_hosts, "config")
            if config.server.allowed_hosts is not None
            else Allowlist(("localhost",), "default")
        )
        port = config.server.port
        origins = (
            Allowlist(normalize_origins(env_origins), "environment")
            if env_origins is not None
            else Allowlist(config.server.allowed_origins, "config")
            if config.server.allowed_origins is not None
            else Allowlist(
                normalize_origins([f"http://localhost:{port}", f"https://localhost:{port}"]),
                "default",
            )
        )
    except ValueError as error:
        raise ConfigError(f"allowlist: {error}") from None
    return hosts, origins


def effective_bind(config: Config, env: Mapping[str, str]) -> Bind:
    """The address the server listens on, and where it comes from.

    ``MCPARR_BIND`` wins over ``server.bind``; an empty value counts as unset, as for the
    allowlists. Raises :class:`ConfigError` on a value that is not an IP address.
    """
    raw = (env.get(ENV_BIND) or "").strip()
    if raw:
        try:
            return Bind(str(ipaddress.ip_address(raw)), "environment")
        except ValueError:
            raise ConfigError(f"{ENV_BIND} must be an IP address, such as 0.0.0.0") from None
    source: Literal["config", "default"] = (
        "config" if "bind" in config.server.model_fields_set else "default"
    )
    return Bind(config.server.bind, source)

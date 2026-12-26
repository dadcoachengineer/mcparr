"""The tool registry (PRD section 5 and rules R2, R3 and R7).

A tool is a :class:`ToolSpec`: a name, a typed input model, an output model, the names of the R1
request rules it may send, and an async function. The registry checks every tool when it is built,
so a tool that breaks a rule stops startup (R6) instead of reaching a client:

- R2: every tool is read-only. Its MCP annotations are fixed here and cannot be set per tool, and a
  name made of a write verb (``add``, ``delete``, ``pause``, ...) is refused.
- R3: arguments are typed. The input schema is a flat object with no extra properties; each
  property is a bounded integer, a boolean, a closed enumeration, or a bounded string with a
  pattern, and no word of a property's name (split at ``_``, ``-``, digits and case, a plural read
  as its singular) names a URL, a path, a query or a command, but for the named exceptions in
  ``_PASSTHROUGH_ALLOWED`` (#164). The name check catches a careless name, not every spelling
  (``filepath`` is one word): what keeps a value from being passed through is each argument's
  type and pattern. A free-text string (a title to find in stored data) must be marked as such.
- R7: no tool is named for the configuration, a credential, the allowlist or the log settings, and a
  tool's function receives only a :class:`ToolContext`, which offers instance names, guarded
  service clients, the paths of a file-read instance (set by its administrator), and a memory of
  what the tool read from an instance (#118), and nothing that changes MCParr's configuration.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar, Final, Literal, Protocol, Self, cast, get_origin

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr

from mcparr import reasons
from mcparr.config import Tools
from mcparr.outbound.client import ServiceClient

STRUCTURED_HEADING: Final = "The structured result, as JSON:"
"""The line in a result's text block between the short text form and the serialized result."""

FREE_TEXT: Final = "x-mcparr-free-text"
"""JSON-schema marker for a string argument matched only against stored data (R3)."""

MAX_STRING_LENGTH: Final = 200
MAX_INTEGER_BOUND: Final = 2**31 - 1

_NAME = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)+")

_WRITE_WORDS: Final = frozenset(
    {
        "add", "apply", "approve", "blocklist", "cancel", "change", "clear", "create", "decline",
        "delete", "disable", "download", "edit", "enable", "exec", "execute", "force", "grab",
        "import", "install", "kill", "login", "logout", "mark", "monitor", "move", "notify",
        "pause", "post", "prune", "purge", "put", "reannounce", "reboot", "recheck", "refresh",
        "remove", "rename", "rescan", "reset", "restart", "resume", "retry", "run", "save", "scan",
        "search", "send", "set", "start", "stop", "sync", "test", "toggle", "trigger", "uninstall",
        "unmonitor", "update", "upload", "wipe", "write",
    }
)  # fmt: skip
_SETTINGS_WORDS: Final = frozenset(
    {
        "admin", "allowlist", "apikey", "binding", "config", "configuration", "credential",
        "credentials", "export", "key", "level", "password", "secret", "setting", "settings",
        "token",
    }
)  # fmt: skip
_PASSTHROUGH_ARGUMENTS: Final = frozenset(
    {
        "body", "cmd", "command", "endpoint", "header", "headers", "host", "method", "params",
        "path", "query", "sql", "uri", "url",
    }
)  # fmt: skip
# Arguments allowed a word from the list above, each on purpose (#164). tdarr_file's file_path is
# a file's path sent only as Tdarr's pinned data.docID: a value, not an API path (PRD R3, #162).
_PASSTHROUGH_ALLOWED: Final = frozenset({("tdarr_file", "file_path")})
# A name's words: runs of capitals with a plural s (URL in URLPath, URLs) and capitalised or
# lower-case words. Anything else (_, -, digits) separates them, so path2 is path.
_NAME_WORDS: Final = re.compile(r"[A-Z]+s?(?![a-z])|[A-Z]?[a-z]+")


def _singular(word: str) -> str:
    """A plural's singular, near enough for the passthrough words (queries, paths, URLs)."""
    if word.endswith("ies"):
        return word[:-3] + "y"
    return word.removesuffix("s")


class ToolInput(BaseModel):
    """Base for tool arguments: strict, frozen, no extra keys."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    narrows: ClassVar[tuple[str, ...]] = ()
    """The arguments that make the list of the result shorter, so that an item an answer had to
    leave out can be asked for (#532). Named by the tool: an argument that only says where to
    start or how much (``limit``, ``since`` of a log) is not one."""

    pages_by: ClassVar[Literal["offset", "cursor"] | None] = None
    """How the tool reads on through its list, if it does: ``offset`` is the number of items of
    the list already read, ``cursor`` is the ``next_cursor`` of an answer."""


class ToolItem(BaseModel):
    """Base for the parts of a tool result."""

    model_config = ConfigDict(extra="forbid", frozen=True)


def offset_top(arguments: ToolInput) -> int | None:
    """The largest ``offset`` the tool takes, or None where its ``offset`` has no limit (or it has
    none)."""
    offset_field = type(arguments).model_fields.get("offset")
    for rule in offset_field.metadata if offset_field is not None else ():
        top = getattr(rule, "le", None)
        if isinstance(top, int):
            return top
    return None


class ToolOutput(BaseModel):
    """Base for tool results. ``text`` is the short text form: a count line, one line per item.

    A client gets the text form only as the start of the text block :func:`result_text` builds.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    left_out: int | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Rows of the app's answer that MCParr could not read and left out, when it "
        "left any out; absent otherwise. A total or returned count in this result counts only "
        "the rows that could be read, so this result is not the whole answer.",
    )

    notes: list[str] | None = Field(
        default=None,
        exclude_if=lambda value: not value,
        description="Sentences of MCParr's own that say how to read this result, as the lines of "
        "its text do, for a client that gives the assistant only the structured part: first, "
        "when the answer was shortened to fit a client, what is not shown and the one way to get "
        "at it (ask again with offset=N or a smaller limit, or narrow the question with an "
        "argument); then what the figures are and are not, or what a list does not hold. Absent "
        "when there is none.",
    )

    def reach(self, arguments: ToolInput) -> int | None:
        """How many rows of its list ``offset`` can get at, counted from the first, where that is
        fewer than the list holds (rows the tool does not read, a cap of the app); None where the
        whole list can be reached by it."""
        return None

    def next_start(self, arguments: ToolInput) -> int | None:
        """The ``offset`` that holds the next row that offset can get at, after this page, with
        no regard to the largest ``offset`` the tool takes; None where there is none: the last
        page, a page past the end, a page that returned nothing, a list whose rest is out of
        reach (:meth:`reach`). Never the offset the call was made with."""
        fields = type(self).model_fields
        start = getattr(arguments, "offset", 0)
        start = start if isinstance(start, int) else 0
        following: int | None
        if "next_offset" in fields:
            found = getattr(self, "next_offset", None)
            following = found if isinstance(found, int) else None
        else:
            shown = getattr(self, "returned", None)
            if getattr(self, "truncated", False) is not True:
                return None
            if not isinstance(shown, int) or shown <= 0:
                return None
            following = start + shown
            reach = self.reach(arguments)
            if reach is not None and following >= reach:
                return None
        if following is None or following <= start:
            return None
        return following

    def resume_offset(self, arguments: ToolInput) -> int | None:
        """The ``offset`` that holds the next row that offset can get at, after this page, or None
        where there is none (:meth:`next_start`) or it is past the largest ``offset`` the tool
        takes. The one answer that a page ended by ``limit`` and a page cut for size both give."""
        following = self.next_start(arguments)
        top = offset_top(arguments)
        if following is None or (top is not None and following > top):
            return None
        return following

    def read_on_unsure(self) -> bool:
        """True where the tool cannot tell, from its page, that more follows it: its ``total`` is
        null, or the page holds no row of the list although the reading goes on (a scan of a log
        that found nothing to show, #585). The sentence that says how to read on then adds
        :meth:`unsure_words`."""
        if getattr(self, "total", 0) is None and getattr(self, "truncated", False) is True:
            return True
        return getattr(self, "returned", None) == 0 and "next_offset" in type(self).model_fields

    def past_end_note(self, arguments: ToolInput) -> str | None:
        """What a page asked for past the end of its list says, one sentence for every tool that
        pages by offset (#599): an empty page with an ``offset`` that no row reaches, where no
        row follows. How many there are is said only where the tool says its ``total`` counts the
        rows ``offset`` counts (:attr:`counts_offset_rows`). None for a tool that has not said that
        an empty page is the end (:attr:`empty_page_is_the_end`), since where its rows are matches
        among the rows ``offset`` counts, an empty page may only be a page with no match. None for
        any other page, and for one
        past what ``offset`` reaches of a longer list (:meth:`reach`): the tool says that."""
        if type(arguments).pages_by != "offset":
            return None
        start = getattr(arguments, "offset", 0)
        if not isinstance(start, int) or start <= 0 or getattr(self, "returned", None) != 0:
            return None
        total = getattr(self, "total", None)
        counted = total if isinstance(total, int) and not isinstance(total, bool) else None
        if not (type(self).counts_offset_rows or type(self).empty_page_is_the_end):
            if type(self).total_bounds_rows and counted is not None and start >= counted:
                # An offset that is not below the most rows there can be is past the end.
                return f"No row is at offset={start} or after: the app counts {counted}."
            return None
        if self.resume_offset(arguments) is not None:
            return None
        reach = self.reach(arguments)
        if reach is not None and start >= reach and (counted is None or reach < counted):
            # The rows are there and ``offset`` cannot get at them: what the tool says of its
            # reach is true, and this would not be.
            return None
        said = f"No row is at offset={start} or after"
        if type(self).counts_offset_rows and isinstance(total, int) and not isinstance(total, bool):
            return f"{said}: the list has {total}."
        return f"{said}."

    def unsure_words(self) -> str:
        """What the sentence that says how to read on adds where :meth:`read_on_unsure`."""
        return "the next page may be empty"

    empty_page_is_the_end: ClassVar[bool] = False
    """True where a page with no row, and nothing to read on from, is surely the end of the list,
    though the tool's ``total`` does not count what ``offset`` counts (#599). False where rows are
    matches among the rows ``offset`` counts (a search, a filter applied after paging): an empty
    page may then hold plays that did not match. The tools that say neither say nothing."""

    total_bounds_rows: ClassVar[bool] = False
    """True where ``total`` is at least the rows ``offset`` counts but may be more (a count made
    without a join its rows have): an empty page need not be the end, but an ``offset`` that is not
    below the total surely is (#599)."""

    counts_offset_rows: ClassVar[bool] = False
    """True where this result's ``total`` counts the same rows as ``offset`` does, for the whole
    list with the filter that is set. Only then may a cut say how many rows follow in all
    (#585). A tool that has not been checked says nothing: a log's ``total`` counts the stops
    found in one call, and its ``offset`` counts log entries."""

    hidden_fields: ClassVar[tuple[str, ...]] = ()
    """Fields that a result keeps for MCParr's own use while it is read and cut, and that the
    answer leaves out: the server removes them last, from the text and the structured part."""

    def offset_rows_total(self) -> int | None:
        """How many rows ``offset`` counts in all, where this result knows: its ``total``, unless
        a result names them another way. Read only where :attr:`counts_offset_rows`."""
        total = getattr(self, "total", None)
        return total if isinstance(total, int) and not isinstance(total, bool) else None

    def own_notes(self) -> list[str]:
        """The sentences of MCParr's own that this result's text writes beside its list, and its
        ``notes`` holds too (#566): the text shows them from here, so they are said once. Only
        MCParr's words and numbers, never a value from an app."""
        return []

    items_field: ClassVar[str | None] = None
    """For a list result, the field that holds its items, in order of interest. Beside it, the
    result has ``returned`` and ``truncated``, so the server can cut it to fit its size limit."""

    cut_field: ClassVar[str | None] = None
    """For a result that is no list result but has a list that the server may cut (a log's lines,
    the instances of a health report), its name. The same as ``items_field`` otherwise."""

    newest_last: ClassVar[bool] = False
    """True where the list is in time order with the newest, which matters most, at its end (a
    log): a cut then leaves out the oldest, not the last."""

    _uncut: ToolOutput | None = PrivateAttr(default=None)

    def whole(self) -> Self:
        """The result before it was cut to fit, or itself: for a number that describes the whole
        list (a count of the healthy ones), which a cut must not change."""
        return cast(Self, self._uncut) if self._uncut is not None else self

    def squeeze(self, step: int) -> tuple[Self, str] | None:
        """A smaller form of this result that keeps every item, for ``step`` 1, 2, ...: the same
        items with less in each, and a sentence that says what was shortened. None when there is
        no smaller form. Tried before any item is dropped."""
        return None

    def text(self) -> str:
        raise NotImplementedError

    def first(self, count: int) -> Self:
        """This list result with only its first ``count`` items, marked truncated."""
        field = self.items_field or self.cut_field
        if field is None:
            raise TypeError(f"{type(self).__name__} is not a list result")
        listed = getattr(self, field)
        items = listed[-count:] if self.newest_last else listed[:count]
        update: dict[str, Any] = {field: items}
        fields = type(self).model_fields
        if "returned" in fields:
            update["returned"] = len(items)
        if "truncated" in fields:
            update["truncated"] = True
        shorter = self.model_copy(update=update)
        shorter._uncut = self.whole()
        return shorter


def result_text(output: ToolOutput, structured: Mapping[str, Any], note: str | None = None) -> str:
    """The text block of a tool's result: the short text form, then ``structured`` as JSON.

    ``structured`` is ``output`` as the server sends it as structured content. ``note`` is a line
    after the short form: what is not shown, to keep the answer short, and how to ask for it.

    MCP (2025-06-18 and later) says a tool that returns structured content should also return it
    serialized in a text block, for clients that give the model only the text: with the short form
    alone, such a client loses every field the form leaves out. Every value in it is already
    projected, redacted and fenced, so the text block shows nothing the structured content does
    not.
    """
    serialized = json.dumps(structured, ensure_ascii=False, separators=(",", ":"))
    shown = output.text() if note is None else f"{output.text()}\n{note}"
    return f"{shown}\n\n{STRUCTURED_HEADING}\n{serialized}"


class ToolError(Exception):
    """A failure the client sees. Its message never holds a URL, a credential or argument values.

    ``code`` is the word Activity records for it (one of :data:`mcparr.reasons.REASONS`): a
    constant of the error's class, never read from the message. A plain ``ToolError`` is
    ``internal`` (#421)."""

    code: ClassVar[str] = reasons.INTERNAL


class Internal(ToolError):
    """A failure that fits no other word, chosen on purpose (a fault in MCParr's own store)."""

    code: ClassVar[str] = reasons.INTERNAL


class UnknownInstance(ToolError):
    code: ClassVar[str] = reasons.UNKNOWN_INSTANCE


class NotConfirmed(ToolError):
    code: ClassVar[str] = reasons.NOT_CONFIRMED


class BadArguments(ToolError):
    code: ClassVar[str] = reasons.BAD_ARGUMENTS


class NameAnInstance(BadArguments):
    """The answer that asks which instance to read. ``spans`` are the places in the message of
    MCParr's own names (the kind, each instance's name, each friendly name), so a held user name
    that is exactly one of them can stay readable there (#517, #468)."""

    code: ClassVar[str] = reasons.BAD_ARGUMENTS

    def __init__(self, message: str, spans: tuple[tuple[int, int], ...]) -> None:
        super().__init__(message)
        self.spans = spans


class NotFound(ToolError):
    code: ClassVar[str] = reasons.NOT_FOUND


class TooLarge(ToolError):
    code: ClassVar[str] = reasons.TOO_LARGE


class UnexpectedAnswer(ToolError):
    code: ClassVar[str] = reasons.UNEXPECTED_ANSWER


class Unreadable(ToolError):
    code: ClassVar[str] = reasons.UNREADABLE


class Refused(ToolError):
    code: ClassVar[str] = reasons.REFUSED


class AppError(ToolError):
    code: ClassVar[str] = reasons.APP_ERROR


class ToolMemory(Protocol):
    """What a tool keeps of what it read from one instance, so a later call need not read it
    again: JSON values under short keys, in MCParr's own database, never in its configuration.
    A key is at most :data:`MAX_MEMORY_KEY` characters and a value at most
    :data:`MAX_MEMORY_VALUE` bytes of JSON; an instance keeps at most :data:`MAX_MEMORY_ROWS`.
    A failure, or a write past those, raises :class:`ToolError`."""

    async def read(self, prefix: str) -> dict[str, object]:
        """Every value kept under a key that starts with ``prefix``."""
        ...

    async def write(self, items: Mapping[str, object]) -> None:
        """Keep ``items``, each replacing any value under its key."""
        ...

    async def forget(self, keys: Collection[str]) -> None:
        """Keep nothing more under ``keys``."""
        ...


MAX_MEMORY_KEY: Final = 128
MAX_MEMORY_VALUE: Final = 4096
MAX_MEMORY_ROWS: Final = 100_000


class ToolContext(Protocol):
    """What a tool's function can reach: instance names, guarded clients, an instance's files and
    options, and its memory (see :class:`ToolMemory`); nothing else (R7)."""

    def instances(self, kind: str) -> list[str]:
        """Names of the enabled instances of ``kind``, in config order."""
        ...

    def friendly_names(self, kind: str) -> dict[str, str]:
        """The friendly name of each enabled instance of ``kind`` that has one, by name (#468): for
        telling a person's wording from the id, which a tool alone takes."""
        ...

    def client(self, instance: str) -> ServiceClient:
        """A guarded client for ``instance``; raises :class:`ToolError` if it cannot be used."""
        ...

    def files(self, instance: str) -> list[Path]:
        """The files of a file-read ``instance``, from the options its administrator set (never
        from a tool's arguments, R3); raises :class:`ToolError` if it cannot be used."""
        ...

    def options(self, instance: str) -> BaseModel:
        """The options its administrator set for ``instance``, validated: a copy to read, never
        from a tool's arguments (R3) and never written back (R7)."""
        ...

    def memory(self, instance: str) -> ToolMemory:
        """What tools keep of what they read from ``instance``; raises :class:`ToolError` if it
        cannot be used. It is dropped when the instance is removed or renamed."""
        ...


type ToolFunction = Callable[[ToolContext, Any], Awaitable[ToolOutput]]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    title: str
    description: str
    service: str
    input_model: type[ToolInput]
    output_model: type[ToolOutput]
    run: ToolFunction
    # The R1 rules this tool may send. Its client holds only these, so it can send nothing else.
    requests: tuple[str, ...] = ()
    # Rules of other kinds this tool may also send, to read their stored data (a title for an
    # id, say): pairs of a kind and its rule names. A client for such an instance holds only these.
    reads: tuple[tuple[str, tuple[str, ...]], ...] = ()
    input_schema: Mapping[str, Any] = field(init=False, repr=False)
    output_schema: Mapping[str, Any] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "input_schema", self.input_model.model_json_schema())
        object.__setattr__(self, "output_schema", self.output_model.model_json_schema())


class RegistryError(ValueError):
    """A tool breaks one of the registry's rules."""


def check_reads(
    spec: ToolSpec,
    request_rules: Mapping[str, frozenset[str]],
    file_kinds: frozenset[str] = frozenset(),
) -> None:
    """A tool reads another kind only through named rules on that kind's own R1 list, or, for a
    kind in ``file_kinds`` named with no rules, through that kind's files alone: its client then
    holds no rule at all."""
    seen: set[str] = set()
    for kind, names in spec.reads:
        if kind == spec.service or kind in seen:
            raise RegistryError(f"{spec.name}: reads {kind} twice, or as its own service")
        seen.add(kind)
        if not names and kind in file_kinds:
            continue
        rules = request_rules.get(kind, frozenset())
        if not names or not rules:
            raise RegistryError(f"{spec.name}: reads {kind} through no rule on an R1 list")
        unknown = set(names) - rules
        if unknown:
            raise RegistryError(
                f"{spec.name}: {kind} requests not on its R1 list: {sorted(unknown)}"
            )


def check_name(name: str) -> None:
    if not _NAME.fullmatch(name):
        raise RegistryError(f"{name}: a tool name is <service>_<thing> in lower case")
    parts = name.split("_")
    # "last_run" (qbit_manage's last run, PRD section 4) names a past run: there, and only there,
    # "run" is a noun. Any other "run", "runs" or "run_last" is still a verb.
    words = {
        w for i, w in enumerate(parts) if not (w == "run" and i > 0 and parts[i - 1] == "last")
    }
    # A verb's plain, -s and -es forms all count: sonarr_deletes is as much a write as delete.
    stems = (
        words
        | {w[:-1] for w in words if w.endswith("s")}
        | {w[:-2] for w in words if w.endswith("es")}
    )
    if stems & _WRITE_WORDS:
        raise RegistryError(f"{name}: tool names cannot be write verbs (R2)")
    if set(parts) & _SETTINGS_WORDS:
        raise RegistryError(f"{name}: no tool reads or changes MCParr's settings (R7)")


def _check_property(tool: str, name: str, schema: Mapping[str, Any]) -> None:
    where = f"{tool}.{name}"
    lowered = [word.lower() for word in _NAME_WORDS.findall(name)]
    words = {*lowered, *map(_singular, lowered)}
    if words & _PASSTHROUGH_ARGUMENTS and (tool, name) not in _PASSTHROUGH_ALLOWED:
        raise RegistryError(f"{where}: an argument cannot carry a URL, path, query or command (R3)")
    if "enum" in schema or "const" in schema:
        return
    kind = schema.get("type")
    if kind == "boolean":
        return
    if kind == "integer":
        if not ({"minimum", "exclusiveMinimum"} & set(schema)) or not (
            {"maximum", "exclusiveMaximum"} & set(schema)
        ):
            raise RegistryError(f"{where}: an integer argument needs a minimum and a maximum")
        for bound in ("minimum", "exclusiveMinimum", "maximum", "exclusiveMaximum"):
            if bound not in schema:
                continue
            value = schema[bound]
            if (
                not isinstance(value, int)
                or isinstance(value, bool)
                or abs(value) > MAX_INTEGER_BOUND
            ):
                raise RegistryError(
                    f"{where}: an integer bound must stay within +/-{MAX_INTEGER_BOUND}"
                )
        return
    if kind == "string":
        max_length = schema.get("maxLength")
        if not isinstance(max_length, int) or max_length > MAX_STRING_LENGTH:
            raise RegistryError(
                f"{where}: a string argument needs maxLength <= {MAX_STRING_LENGTH}"
            )
        if "pattern" not in schema and schema.get(FREE_TEXT) is not True:
            raise RegistryError(f"{where}: a string argument needs a pattern or the free-text mark")
        return
    raise RegistryError(f"{where}: arguments are integers, booleans, enumerations or strings")


def _resolve(schema: Mapping[str, Any], root: Mapping[str, Any]) -> Mapping[str, Any]:
    """Follow one local ``$ref`` (pydantic puts enumerations in ``$defs``)."""
    ref = schema.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/$defs/"):
        target = root.get("$defs", {}).get(ref.removeprefix("#/$defs/"))
        if isinstance(target, Mapping):
            return {**target, **{k: v for k, v in schema.items() if k != "$ref"}}
    return schema


def check_input_schema(tool: str, schema: Mapping[str, Any]) -> None:
    """Refuse an input schema that could carry passthrough (R3)."""
    if schema.get("type") != "object" or schema.get("additionalProperties") is not False:
        raise RegistryError(f"{tool}: input is an object with no additional properties")
    properties = schema.get("properties", {})
    for name, prop in properties.items():
        resolved = _resolve(prop, schema)
        if "anyOf" in resolved:
            options = [_resolve(o, schema) for o in resolved["anyOf"]]
            non_null = [o for o in options if o.get("type") != "null"]
            if sorted(str(o.get("type")) for o in non_null) == ["integer", "string"]:
                # A whole number that one app writes as text and another as a number (a Plex
                # rating key): each form must pass the rules of its own type.
                for option in non_null:
                    _check_property(tool, name, option)
                continue
            if len(non_null) != 1:
                raise RegistryError(f"{tool}.{name}: an argument has one type")
            resolved = {**non_null[0], **{k: v for k, v in resolved.items() if k != "anyOf"}}
        _check_property(tool, name, resolved)


def check_output_model(tool: str, model: type[ToolOutput]) -> None:
    """A list result names its items field, so the server can cut it to fit (#106)."""
    fields = model.model_fields
    listed = {"returned", "truncated"} <= set(fields)
    if model.items_field is None:
        if listed:
            raise RegistryError(f"{tool}: a result with returned and truncated names its items")
        return
    items = fields.get(model.items_field)
    if not listed or items is None or get_origin(items.annotation) is not list:
        raise RegistryError(
            f"{tool}: items_field names a list beside returned and truncated in a list result"
        )


@dataclass(frozen=True)
class Registry:
    """Every tool MCParr has, checked. Which are offered depends on the config's allowlist."""

    tools: Mapping[str, ToolSpec]

    @classmethod
    def build(
        cls,
        specs: Iterable[ToolSpec],
        request_rules: Mapping[str, frozenset[str]],
        file_kinds: frozenset[str] = frozenset(),
    ) -> Registry:
        """Check and index ``specs``. ``request_rules`` maps a service to its R1 rule names;
        ``file_kinds`` names the services that are also read from files."""
        tools: dict[str, ToolSpec] = {}
        for spec in specs:
            if spec.name in tools:
                raise RegistryError(f"{spec.name}: defined twice")
            check_name(spec.name)
            if not spec.name.startswith(f"{spec.service}_"):
                raise RegistryError(f"{spec.name}: a tool name starts with its service")
            check_input_schema(spec.name, spec.input_schema)
            check_output_model(spec.name, spec.output_model)
            rules = request_rules.get(spec.service, frozenset())
            # A tool of a kind that is also read from files may send nothing: its client then
            # holds no rule at all, so it can only read the instance's files.
            if rules and not spec.requests and spec.service not in file_kinds:
                raise RegistryError(f"{spec.name}: a tool names the R1 requests it sends")
            unknown = set(spec.requests) - rules
            if unknown:
                raise RegistryError(f"{spec.name}: requests not on the R1 list: {sorted(unknown)}")
            check_reads(spec, request_rules, file_kinds)
            tools[spec.name] = spec
        return cls(tools)

    @property
    def names(self) -> frozenset[str]:
        return frozenset(self.tools)

    def offered(self, allowlist: Tools, has_instance: Callable[[str], bool]) -> list[ToolSpec]:
        """Tools switched on whose service has an enabled instance (``stack`` always has one)."""
        return [
            spec
            for spec in self.tools.values()
            if allowlist.is_enabled(spec.name)
            and (spec.service == "stack" or has_instance(spec.service))
        ]

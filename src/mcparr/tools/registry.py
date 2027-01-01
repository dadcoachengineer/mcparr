"""The tool registry (PRD section 5 and rules R2, R3 and R7).

A tool is a :class:`ToolSpec`: a name, a typed input model, an output model, the names of the R1
request rules it may send, and an async function. The registry checks every tool when it is built,
so a tool that breaks a rule stops startup (R6) instead of reaching a client:

- R2: every tool a :class:`Registry` holds is read-only. A read tool's MCP annotations cannot be
  set per tool, and a name made of a write verb (``add``, ``delete``, ``pause``, ...) is refused.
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

An action (:class:`~mcparr.writes.spec.ActionSpec`: a thing that would change an app) is not a
tool of that registry, and neither registry takes the other's spec. :class:`ActionRegistry` checks
actions by the rules above but for R2: an action may be named by a write verb. None ships, no
client is offered one, and a call by an action's name is answered as a call of an unknown name.

A string argument of an action has a kind (:func:`~mcparr.writes.argument_kinds.kind_of`), and
may be two things a read tool's may not: ``ArgKind.TEXT``, which carries the free-text mark, and
``ArgKind.ACTED``, a text the app acts on, with a length limit and neither pattern nor mark.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import NoneType, UnionType
from typing import (
    Annotated,
    Any,
    ClassVar,
    Final,
    Literal,
    Protocol,
    Self,
    Union,
    cast,
    get_args,
    get_origin,
)

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, TypeAdapter, ValidationError
from pydantic.fields import FieldInfo

from mcparr import reasons
from mcparr.config import Tools
from mcparr.outbound.client import ServiceClient
from mcparr.writes.argument_kinds import DECLARED_KINDS, kind_of
from mcparr.writes.classes import MAX_ITEMS, ActionClass, ArgKind
from mcparr.writes.spec import ActionSpec
from mcparr.writes.wrules import RoundTripRule, WriteList, WriteRule

STRUCTURED_HEADING: Final = "The structured result, as JSON:"
"""The line in a result's text block between the short text form and the serialized result."""

FREE_TEXT: Final = "x-mcparr-free-text"
"""JSON-schema marker for a free-text string argument. A read tool matches such a string only
against stored data (R3). An action's text that people see carries the marker too, and an action
sends its text to the app."""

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
# The two arguments of an action that may hold a word of MCParr's settings: the token that confirms
# a preview, and the switch that asks for a preview alone.
_ACTION_ARGUMENTS: Final = frozenset({"confirm_token", "dry_run"})
# Arguments of an app's API that start a search, move files or name a folder, which no action
# takes. Compared in lower case with everything but letters and digits left out.
_ACTION_REFUSED: Final = frozenset({"search", "addoptions", "movefiles", "rootfolderpath"})
_ACTION_REFUSED_START: Final = "searchfor"
_ACTION_ARGUMENT_NAME: Final = re.compile(r"[a-z][a-z0-9_]*")
# What pydantic reads as true or false.
_BOOLEAN_WORDS: Final = frozenset(
    {"0", "1", "f", "false", "n", "no", "off", "on", "t", "true", "y", "yes"}
)
# The constraints an action's argument may have, by what pydantic keeps each as.
_BOUNDS: Final = {
    type(Field(ge=0).metadata[0]): ("ge", "minimum"),
    type(Field(gt=0).metadata[0]): ("gt", "exclusiveMinimum"),
    type(Field(le=0).metadata[0]): ("le", "maximum"),
    type(Field(lt=0).metadata[0]): ("lt", "exclusiveMaximum"),
}
_MIN_LENGTH: Final = type(Field(min_length=1).metadata[0])
_MAX_LENGTH: Final = type(Field(max_length=1).metadata[0])
_PATTERN: Final = type(Field(pattern="a").metadata[0])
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


def _check_name_form(name: str) -> None:
    if not _NAME.fullmatch(name):
        raise RegistryError(f"{name}: a tool name is <service>_<thing> in lower case")


def _check_name_settings(name: str) -> None:
    if set(name.split("_")) & _SETTINGS_WORDS:
        raise RegistryError(f"{name}: no tool reads or changes MCParr's settings (R7)")


def check_name(name: str) -> None:
    """The name of a read tool."""
    _check_name_form(name)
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
    _check_name_settings(name)


def _words(name: str) -> set[str]:
    lowered = [word.lower() for word in _NAME_WORDS.findall(name)]
    return {*lowered, *map(_singular, lowered)}


def _check_property(
    tool: str,
    name: str,
    schema: Mapping[str, Any],
    allowed: frozenset[tuple[str, str]],
    acted: bool = False,
) -> None:
    where = f"{tool}.{name}"
    if _words(name) & _PASSTHROUGH_ARGUMENTS and (tool, name) not in allowed:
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
        if "pattern" not in schema and schema.get(FREE_TEXT) is not True and not acted:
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


def check_input_schema(
    tool: str,
    schema: Mapping[str, Any],
    allowed: frozenset[tuple[str, str]] = _PASSTHROUGH_ALLOWED,
    acted: frozenset[str] = frozenset(),
    lists: bool = False,
) -> None:
    """Refuse an input schema that could carry passthrough (R3). ``allowed`` holds the named
    exceptions, as pairs of a tool and an argument; ``acted`` an action's arguments of
    ``ArgKind.ACTED``, which need no pattern. With ``lists``, for an action alone, an argument
    can be a list of 1 to at most :data:`MAX_ITEMS` items."""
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
                    _check_property(tool, name, option, allowed, name in acted)
                continue
            if len(non_null) != 1:
                raise RegistryError(f"{tool}.{name}: an argument has one type")
            resolved = {**non_null[0], **{k: v for k, v in resolved.items() if k != "anyOf"}}
        if lists and resolved.get("type") == "array":
            least, most = resolved.get("minItems"), resolved.get("maxItems")
            if type(least) is not int or type(most) is not int or not 1 <= least <= most:
                raise RegistryError(f"{tool}.{name}: a list has minItems and maxItems")
            if most > MAX_ITEMS:
                raise RegistryError(f"{tool}.{name}: a list takes at most {MAX_ITEMS} items")
            resolved = _resolve(resolved.get("items", {}), schema)
            if resolved.get("type") == "object":
                if resolved.get("additionalProperties") is not False:
                    raise RegistryError(f"{tool}.{name}: an object has no additional properties")
                for inner, field_schema in resolved.get("properties", {}).items():
                    one = _resolve(field_schema, schema)
                    _check_property(tool, inner, one, allowed, False)
                continue
        _check_property(tool, name, resolved, allowed, name in acted)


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
            # Exactly this class: one that is an ActionSpec too is not a read tool.
            if type(spec) is not ToolSpec:
                raise RegistryError(f"{spec.name}: only a read tool is registered as a tool (R2)")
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


@dataclass(frozen=True)
class ActionRegistry:
    """Every action, checked. The service may list one, preview its change and send it once.

    The checks are about mistakes in MCParr's own code. They do not hold against an input model
    written to get round them (one that overrides how it is built or validated)."""

    actions: Mapping[str, ActionSpec]

    @classmethod
    def build(
        cls,
        specs: Iterable[ActionSpec],
        request_rules: Mapping[str, frozenset[str]],
        read_tools: Collection[str],
    ) -> ActionRegistry:
        """Check and index ``specs``. ``request_rules`` maps a service to its R1 rule names, the
        rules for reading; ``read_tools`` holds the names of the read tools."""
        actions: dict[str, ActionSpec] = {}
        for spec in specs:
            # Exactly this class: a subclass could leave out the checks a spec makes of itself.
            if type(spec) is not ActionSpec:
                raise RegistryError(f"{spec.name}: only an ActionSpec is registered as an action")
            if spec.name in actions:
                raise RegistryError(f"{spec.name}: defined twice")
            if spec.name in read_tools:
                raise RegistryError(f"{spec.name}: a read tool has this name")
            _check_action(spec, request_rules)
            actions[spec.name] = spec
        return cls(actions)

    @property
    def names(self) -> frozenset[str]:
        return frozenset(self.actions)


def _check_action_model(tool: str, model: type[ToolInput]) -> None:
    """An action's input is a plain :class:`ToolInput`: its configuration, no alias, no computed
    field and no validator. What an action wants to check, it checks in its plan."""
    # Equal as a whole: a lax or rewriting setting changes what is taken, a parent's too.
    if model.model_config != ToolInput.model_config:
        raise RegistryError(f"{tool}: an action's input has the configuration of ToolInput")
    for name, info in model.model_fields.items():
        if (info.alias, info.validation_alias, info.serialization_alias) != (None, None, None):
            raise RegistryError(f"{tool}.{name}: an argument of an action has no alias")
    if model.model_computed_fields:
        raise RegistryError(f"{tool}: an action's input has no computed field")
    found = model.__pydantic_decorators__
    if (
        found.validators
        or found.field_validators
        or found.root_validators
        or found.model_validators
    ):
        raise RegistryError(f"{tool}: an action's input has no validator")


def _option(
    where: str, annotation: Any, constraints: Iterable[object], marked: bool
) -> dict[str, Any]:
    """The schema of one type an argument takes, built from the type and its constraints, since a
    model can say anything in the schema it publishes."""
    constraints = tuple(constraints)
    said = [item for item in constraints if type(item) is ArgKind]
    if said and (annotation is not str or len(said) > 1 or said[0] not in DECLARED_KINDS):
        raise RegistryError(f"{where}: only one of TEXT or ACTED is said, and only of a text")
    if (said == [ArgKind.TEXT]) != marked:
        raise RegistryError(f"{where}: ArgKind.TEXT and the free-text mark go together")
    option: dict[str, Any]
    if annotation is bool:
        option = {"type": "boolean"}
    elif annotation is int:
        option = {"type": "integer"}
    elif annotation is str:
        option = {"type": "string", FREE_TEXT: marked}
    elif get_origin(annotation) is Literal and all(type(v) is str for v in get_args(annotation)):
        option = {"enum": list(get_args(annotation))}
    else:
        raise RegistryError(f"{where}: an argument is an integer, a boolean, a text or a Literal")
    for item in constraints:
        kind = type(item)
        if kind is ArgKind:
            continue
        if annotation is int and kind in _BOUNDS:
            attribute, key = _BOUNDS[kind]
            value = getattr(item, attribute)
        elif annotation is str and kind is _MIN_LENGTH:
            continue
        elif annotation is str and kind is _MAX_LENGTH:
            key, value = "maxLength", getattr(item, "max_length", None)
        elif (
            annotation is str
            and kind is _PATTERN
            and set(vars(item)) == {"pattern"}
            and type(vars(item)["pattern"]) is str
        ):
            key, value = "pattern", vars(item)["pattern"]
        else:
            raise RegistryError(f"{where}: a constraint an action's argument cannot have")
        if key in option:
            raise RegistryError(f"{where}: a constraint is given twice")
        option[key] = value
    return option


def _unpacked(where: str, member: Any, outer: list[object]) -> tuple[Any, list[object]]:
    """The type inside ``member`` and its constraints: ``outer`` ones, and those of its
    ``Annotated``."""
    if get_origin(member) is not Annotated:
        return member, outer
    constraints = outer
    member, *inner = get_args(member)
    if any(type(item) is not ArgKind for item in constraints) and any(
        type(item) is not ArgKind for item in inner
    ):
        raise RegistryError(f"{where}: constraints are in one place")
    for item in inner:
        if not isinstance(item, FieldInfo):
            constraints = [*constraints, item]
        elif item.json_schema_extra is None:
            constraints = [*constraints, *item.metadata]
        else:
            raise RegistryError(f"{where}: nothing is added to a schema inside a type")
    return member, constraints


def _list_option(
    where: str, annotation: Any, constraints: list[object], marked: bool
) -> dict[str, Any]:
    """The schema of a list an action takes: from 1 to at most :data:`MAX_ITEMS` whole numbers,
    texts an app acts on, or small objects of ids (:func:`_object_option`). Nothing else is
    taken in a list."""
    if len(get_args(annotation)) != 1:
        raise RegistryError(f"{where}: a list says what it holds")
    (item,) = get_args(annotation)
    base, inner = _unpacked(where, item, [])
    if isinstance(base, type) and issubclass(base, ToolInput) and not inner:
        option = _object_option(where, base)
    else:
        option = _option(where, base, inner, False)
        said = [one for one in inner if type(one) is ArgKind]
        if not (base is int or (base is str and said == [ArgKind.ACTED])):
            raise RegistryError(f"{where}: a list holds whole numbers or ArgKind.ACTED texts")
    found: dict[type, Any] = {type(one): one for one in constraints}
    if marked or len(found) != len(constraints) or set(found) != {_MIN_LENGTH, _MAX_LENGTH}:
        raise RegistryError(f"{where}: a list has a min_length and a max_length, and no more")
    # The bounds themselves are judged in the published schema, by check_input_schema.
    least, most = found[_MIN_LENGTH].min_length, found[_MAX_LENGTH].max_length
    return {"type": "array", "items": option, "minItems": least, "maxItems": most}


def _object_option(where: str, model: type[ToolInput]) -> dict[str, Any]:
    """The schema of one object of a list: ids alone. Each field is required, and is a whole
    number or a string with a pattern."""
    _check_action_model(where, model)
    properties: dict[str, Any] = {}
    for name, info in model.model_fields.items():
        if not info.is_required() or info.json_schema_extra is not None:
            raise RegistryError(f"{where}.{name}: a field of a list's object is a required id")
        if not _ACTION_ARGUMENT_NAME.fullmatch(name):
            raise RegistryError(f"{where}.{name}: an argument of an action is named in lower case")
        base, constraints = _unpacked(f"{where}.{name}", info.annotation, info.metadata)
        option = _option(f"{where}.{name}", base, constraints, False)
        if not (base is int or (base is str and "pattern" in option)):
            raise RegistryError(f"{where}.{name}: a field of a list's object is an id")
        properties[name] = option
    if not properties:
        raise RegistryError(f"{where}: a list's object has fields")
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": properties,
        "required": list(properties),
    }


def _argument_options(where: str, info: FieldInfo) -> list[dict[str, Any]]:
    """What an argument takes, but for nothing, one schema for each type. Its constraints are in
    one place: on the field, or inside its ``Annotated`` member of a union. An ``ArgKind`` is no
    constraint and may stand in the other place."""
    if info.json_schema_extra not in (None, {FREE_TEXT: True}):
        raise RegistryError(f"{where}: only the free-text mark is added to an argument's schema")
    annotation = info.annotation
    union = get_origin(annotation) in (Union, UnionType)
    options = []
    for member in get_args(annotation) if union else (annotation,):
        if member is NoneType:
            continue
        member, constraints = _unpacked(where, member, info.metadata)
        marked = info.json_schema_extra is not None
        build = _list_option if get_origin(member) is list else _option
        options.append(build(where, member, constraints, marked))
    return options


def _is_text_choice(options: list[dict[str, Any]]) -> bool:
    """Whether an argument is a choice between two or more texts, none a word for true or
    false."""
    values = options[0].get("enum", []) if len(options) == 1 else []
    return len(values) >= 2 and not any(v.strip().lower() in _BOOLEAN_WORDS for v in values)


def _check_default(where: str, info: FieldInfo) -> None:
    """A default is a value the argument would take: pydantic does not check one."""
    if info.default_factory is not None:
        raise RegistryError(f"{where}: an argument of an action has no default factory")
    if info.is_required():
        return
    typed: Any = info.annotation
    if info.metadata:
        typed = Annotated[(typed, *info.metadata)]
    try:
        TypeAdapter(typed).validate_python(info.default, strict=True)
    except ValidationError:
        raise RegistryError(f"{where}: the default is not a value the argument takes") from None


def _check_action_argument(spec: ActionSpec, name: str, info: FieldInfo) -> None:
    where = f"{spec.name}.{name}"
    options = _argument_options(where, info)
    plain = "".join(c for c in name.lower() if c.isalnum())
    if plain in _ACTION_REFUSED or plain.startswith(_ACTION_REFUSED_START):
        raise RegistryError(f"{where}: no action takes this argument")
    # Deleting files is a named choice of an action that destroys, never a switch, and it is
    # never chosen for the caller.
    if plain in ("deletefile", "deletefiles"):
        if not (spec.cls is ActionClass.DESTRUCTIVE and _is_text_choice(options)):
            raise RegistryError(f"{where}: only an enumeration, on a destructive action")
        if not info.is_required() and info.default is not None:
            raise RegistryError(f"{where}: deleting files has no default but None")
    if not _ACTION_ARGUMENT_NAME.fullmatch(name):
        raise RegistryError(f"{where}: an argument of an action is named in lower case a-z")
    types = sorted(str(option.get("type")) for option in options)
    if len(options) != 1 and types != ["integer", "string"]:
        raise RegistryError(f"{where}: an argument has one type")
    said = kind_of(spec.input_model, name)
    for option in options:
        # A list is judged by its items; its own bounds were judged when the schema was built.
        listed = option.get("type") == "array"
        if listed and not info.is_required() and info.default is not None:
            raise RegistryError(f"{where}: a list has no default but None")
        one = option["items"] if listed else option
        if one.get("type") == "object":
            for inner, prop in one["properties"].items():
                _check_property(spec.name, inner, prop, frozenset(), False)
            continue
        _check_property(spec.name, name, one, frozenset(), said is ArgKind.ACTED)
    # What the guard cannot judge when it is called is not registered.
    if said is None and any(o.get("type") == "string" or "enum" in o for o in options):
        raise RegistryError(f"{where}: the kind of this text cannot be told")
    _check_default(where, info)
    if name not in _ACTION_ARGUMENTS and _words(name) & _SETTINGS_WORDS:
        raise RegistryError(f"{where}: no argument names MCParr's settings (R7)")


def _check_common_arguments(spec: ActionSpec) -> None:
    """Every action takes ``instance``, ``dry_run`` and ``confirm_token``, each of one type and
    with one default, so that one path can preview and confirm any of them."""
    fields = spec.input_model.model_fields
    where = spec.name
    for name in ("instance", "confirm_token"):
        info = fields.get(name)
        if info is None or not _is_optional_text(info) or info.default is not None:
            raise RegistryError(f"{where}: {name} is a text or None, and None by default")
    dry_run = fields.get("dry_run")
    if dry_run is None or dry_run.annotation is not bool or dry_run.default is not False:
        raise RegistryError(f"{where}: dry_run is a boolean, and False by default")
    token = _argument_options(f"{where}.confirm_token", fields["confirm_token"])[0]
    if not {"pattern", "maxLength"} <= set(token):
        raise RegistryError(f"{where}: confirm_token has a pattern and a maxLength")


def _is_optional_text(info: FieldInfo) -> bool:
    if get_origin(info.annotation) not in (Union, UnionType):
        return False
    members = [
        get_args(m)[0] if get_origin(m) is Annotated else m for m in get_args(info.annotation)
    ]
    return set(members) == {str, NoneType}


def _check_write_list(spec: ActionSpec) -> None:
    """An action has write rules, and what it sends by them can be held to what was previewed: a
    round trip sends back the object that was read, and a :class:`WriteRule` sends only the
    request ``expected`` names from the plan, so an action that has one has ``expected``."""
    rules = tuple(
        rule for rule in spec.write_rules if type(rule) is RoundTripRule or type(rule) is WriteRule
    )
    if not rules or len(rules) != len(spec.write_rules):
        raise RegistryError(f"{spec.name}: write_rules holds one or more write rules, only")
    if any(type(rule) is WriteRule for rule in rules) and not callable(spec.expected):
        raise RegistryError(f"{spec.name}: an action with a WriteRule has expected")
    if not callable(spec.meaning):
        raise RegistryError(f"{spec.name}: an action says what its change means")
    try:
        WriteList(spec.service, rules)
    except ValueError as error:
        raise RegistryError(f"{spec.name}: {error}") from None


def _check_action(spec: ActionSpec, request_rules: Mapping[str, frozenset[str]]) -> None:
    _check_name_form(spec.name)
    _check_name_settings(spec.name)
    if not spec.name.startswith(f"{spec.service}_"):
        raise RegistryError(f"{spec.name}: a tool name starts with its service")
    if not (isinstance(spec.input_model, type) and issubclass(spec.input_model, ToolInput)):
        raise RegistryError(f"{spec.name}: the input model is a ToolInput")
    _check_action_model(spec.name, spec.input_model)
    for name, info in spec.input_model.model_fields.items():
        _check_action_argument(spec, name, info)
    # What a client is shown passes the same rules as a read tool's.
    fields = spec.input_model.model_fields
    acted = frozenset(n for n in fields if kind_of(spec.input_model, n) is ArgKind.ACTED)
    check_input_schema(spec.name, spec.input_schema, allowed=frozenset(), acted=acted, lists=True)
    rules = request_rules.get(spec.service, frozenset())
    if not rules:
        raise RegistryError(f"{spec.name}: {spec.service} has no R1 request list")
    unknown = set(spec.plan_reads) - rules
    if unknown:
        raise RegistryError(f"{spec.name}: reads not on the R1 list: {sorted(unknown)}")
    for kind, names in (*spec.media_reads.items(), *spec.other_reads.items()):
        # A build without the kind has no instance of it to read.
        if not names or (kind in request_rules and set(names) - request_rules[kind]):
            raise RegistryError(f"{spec.name}: reads {kind} through no rule on an R1 list")
    every_read = frozenset().union(*request_rules.values())
    shared = {rule.name for rule in spec.write_rules} & every_read
    if shared:
        raise RegistryError(f"{spec.name}: write rules named as read rules: {sorted(shared)}")
    _check_common_arguments(spec)
    _check_write_list(spec)

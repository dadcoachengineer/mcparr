"""NZBGet (PRD sections 4 and 5): the queue, the history, the transfer state, the log and the
categories in use, read through its JSON-RPC API with HTTP Basic authentication.

Grounded in NZBGet ``v26.3`` (``nzbgetcom/nzbget``, GPL-2.0: read for facts only, no code taken:
``docs/api/*.md`` and ``daemon/remote/XmlRpc.cpp``, ``WebServer.cpp``, ``queue/DownloadInfo.cpp``,
read 2026-12-24). Every request is ``POST /jsonrpc`` with the whole body pinned, method and
parameters (:class:`~mcparr.outbound.rules.RequestRule` ``json_body``), no free place at all:

- ``version`` ``[]``: the version, for the status check;
- ``listgroups`` ``[0]``: the download queue (``nzbget_queue``, ``nzbget_categories``);
- ``history`` ``[false]``: the history, hidden duplicates left out (``nzbget_history``,
  ``nzbget_categories``);
- ``status`` ``[]`` and ``servervolumes`` ``[]``: the transfer state (``nzbget_transfer``);
- ``log`` ``[0, 1000]``: the last 1000 entries of NZBGet's screen log, of which the warnings and
  errors are shown (``nzbget_messages``).

Never on the list: ``config``, ``loadconfig`` and ``saveconfig`` (``config`` shows the news
servers' passwords in clear to the control login), ``editqueue``, ``append``, ``appendurl``,
``shutdown``, ``reload``, ``scan``, ``pause*``, ``resume*``, ``rate``, ``scheduleresume``,
``testserver``, ``testserverspeed``, ``testnetworkspeed``, ``testdiskspeed``, ``readurl``,
``viewfeed``, ``fetchfeed``, ``checkupdates``, ``startupdate``, the extension methods, and
``systemhealth`` (experimental). NZBGet also answers ``GET /jsonrpc/<method>``, ``/xmlrpc``,
``/jsonprpc`` and a login in the path (``/user:password/jsonrpc``): the only path on the list is
``/jsonrpc``, the only method POST, and the credential is a header.

A history is not paged by NZBGet: it answers every entry in one body, which is read as it arrives
(:meth:`~mcparr.outbound.client.ServiceClient.send_each`, ``within="result"``), and only the page
asked for is kept. So is the queue.

Sizes come as two unsigned 32-bit halves (``Lo``, ``Hi``) and as MiB (:func:`_bytes`). Times are
Unix seconds. A job's ``URL``, ``DestDir``, ``FinalDir``, ``NZBFilename`` and ``Parameters`` are
never returned, and what they hold is declared (:func:`_declared`), so that a name or a message
that repeats it is masked.
"""

from __future__ import annotations

import base64
import heapq
import ipaddress
import math
import re
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Final

import anyio
from pydantic import Field

from mcparr import download_code
from mcparr.config import KindSchema
from mcparr.kinds import standing as words
from mcparr.kinds import torrents as tq
from mcparr.kinds.base import Probe, ServiceKind, clean_version
from mcparr.kinds.common import (
    MESSAGE_LENGTH,
    DownloadInput,
    InstanceInput,
    as_app_dict,
    as_dict,
    as_list,
    check_cancelled,
    choose_instance,
    flag,
    get_json,
    masking,
    read,
    read_each,
    redacted,
    text,
    unexpected,
    whole,
    word,
)
from mcparr.kinds.servarr import NoOptions, OffsetInput, shown_range
from mcparr.masking_policy import ValueKind
from mcparr.outbound.client import ServiceClient, ServiceError
from mcparr.outbound.rules import BodyKind, RequestList, RequestRule
from mcparr.safety import masker
from mcparr.safety.links import KEY_LENGTH, is_plain
from mcparr.safety.masker import mask_held
from mcparr.safety.redact import REDACTED
from mcparr.safety.urls import host_literals
from mcparr.tools.registry import (
    AppError,
    Refused,
    ToolContext,
    ToolError,
    ToolInput,
    ToolItem,
    ToolOutput,
    ToolSpec,
)

KIND: Final = "nzbget"
PATH: Final = "/jsonrpc"
# The log entries asked for: NZBGet's own default buffer (``LogBufferSize``) holds 1000.
LOG_WINDOW: Final = 1000
# NZBGet answers each list whole and MCParr slices it: as far as a list goes.
MAX_OFFSET: Final = 1_000_000
# The most distinct URLs read for their secrets in one answer, the page's or not: reading one costs
# time in proportion to its length (:class:`mcparr.safety.urls.Budget`).
MAX_URLS: Final = 1000
MAX_CATEGORIES: Final = 200
MAX_SERVERS: Final = 64
# 2000-01-01 to 2100-01-01: a Unix time outside these is not a real time (NZBGet sends 0 for never).
_EARLIEST: Final = 946684800
_LATEST: Final = 4102444800
_MAX_SAFE: Final = 2**53

SCHEMA: Final = KindSchema(
    name=KIND,
    credential_parts=frozenset({"username", "password"}),
    required_parts=frozenset({"username", "password"}),
    options=NoOptions,
)


def _call(name: str, method: str, params: list[Any]) -> RequestRule:
    return RequestRule(
        name,
        "POST",
        PATH,
        body=BodyKind.JSON,
        json_body={"method": method, "params": params},
    )


REQUESTS: Final = RequestList(
    kind=KIND,
    rules=(
        _call("version", "version", []),
        _call("queue", "listgroups", [0]),
        _call("history", "history", [False]),
        _call("status", "status", []),
        _call("volumes", "servervolumes", []),
        _call("log", "log", [0, LOG_WINDOW]),
    ),
)


def headers(credentials: Mapping[str, str]) -> Mapping[str, str]:
    pair = f"{credentials['username']}:{credentials['password']}".encode()
    return {"Authorization": f"Basic {base64.b64encode(pair).decode('ascii')}"}


# --- the answer ---------------------------------------------------------------------------------


def _result(data: object, instance: str) -> Any:
    """What a JSON-RPC answer carries: its ``result``. An ``error`` is NZBGet's refusal of the
    method (its code only: the message is its own text)."""
    answer = as_dict(data, KIND, instance)
    if "error" in answer:
        error = answer["error"]
        code = whole(error.get("code")) if isinstance(error, dict) else None
        suffix = f" (code {code})" if code is not None else ""
        message = f"{KIND} instance {instance!r}: NZBGet answered with an error{suffix}"
        raise Refused(message) if code == 401 else AppError(message)
    if "result" not in answer:
        raise unexpected(KIND, instance)
    return answer["result"]


async def _rpc(context: ToolContext, instance: str, rule: str) -> Any:
    return _result(await read(context, instance, rule), instance)


async def probe(client: ServiceClient) -> Probe:
    answer = as_app_dict(await get_json(client, "version"), KIND, client.instance, "result")
    version = clean_version(answer.get("result"))
    note = None
    if version is not None and (found := re.match(r"[0-9]+", version)) and int(found[0]) < 21:
        note = "MCParr reads NZBGet 21 and later; this older version may lack fields"
    return Probe(version=version, note=note)


# --- single values --------------------------------------------------------------------------------


def _half(value: object) -> int | None:
    """One 32-bit half of a 64-bit number, as the unsigned value it stands for: NZBGet writes it
    unsigned, and a reader that wrote it signed gives a negative number for the same bits."""
    found = whole(value)
    if found is None or not -(2**31) <= found < 2**32:
        return None
    return found & 0xFFFFFFFF


def _bytes(data: Mapping[str, Any], name: str) -> int | None:
    """``<name>Lo`` and ``<name>Hi`` as one number; with neither, ``<name>MB`` in bytes (the
    older answers carry no halves). One half alone, a half that is no 32-bit number, or a size
    past what JSON keeps exactly, is None."""
    low, high = data.get(f"{name}Lo"), data.get(f"{name}Hi")
    if low is None and high is None:
        megabytes = whole(data.get(f"{name}MB"))
        return megabytes * 1048576 if megabytes is not None and megabytes >= 0 else None
    lo, hi = _half(low), _half(high)
    if lo is None or hi is None or hi >= 2**31:
        return None
    size = (hi << 32) | lo
    return size if size <= _MAX_SAFE else None


def _time(value: object) -> str | None:
    """A Unix time NZBGet reports, as ISO 8601 in UTC; 0 means never."""
    seconds = whole(value)
    if seconds is None or not _EARLIEST <= seconds <= _LATEST:
        return None
    return datetime.fromtimestamp(seconds, tz=UTC).isoformat().replace("+00:00", "Z")


def _count(value: object) -> int | None:
    found = whole(value)
    return found if found is not None and found >= 0 else None


_STATE: Final = re.compile(r"[A-Z][A-Z_]{1,30}(?:/[A-Z_]{1,30})?")


def _state(value: object) -> str | None:
    """A status word as NZBGet writes it (``PP_QUEUED``, ``FAILURE/FETCH``): capital letters,
    ``_`` and one ``/``. Masked as any word from outside is, for a held value."""
    if not isinstance(value, str) or not _STATE.fullmatch(value):
        return None
    return mask_held(value)


# What each status means, from NZBGet's documentation (docs/api/LISTGROUPS.md, HISTORY.md).
QUEUE_MEANINGS: Final = {
    "QUEUED": "Waiting its turn to be downloaded.",
    "PAUSED": "Paused: it is not downloaded until it is resumed.",
    "DOWNLOADING": "Being downloaded.",
    "FETCHING": "The NZB file is being fetched from its URL.",
    "PP_QUEUED": "Downloaded, and waiting for post-processing.",
    "LOADING_PARS": "Post-processing: loading the par files for a check.",
    "VERIFYING_SOURCES": "Post-processing: par check, verifying the source files.",
    "REPAIRING": "Post-processing: par check, repairing damaged files.",
    "VERIFYING_REPAIRED": "Post-processing: par check, verifying the repaired files.",
    "RENAMING": "Post-processing: the par renamer is restoring file names.",
    "UNPACKING": "Post-processing: being unpacked.",
    "MOVING": "Post-processing: files are being moved to the destination folder.",
    "POST_UNPACK_RENAMING": "Post-processing: renaming obfuscated files after unpacking.",
    "EXECUTING_SCRIPT": "Post-processing: a script is running.",
    "PP_FINISHED": "Post-processing is finished: it moves to the history next.",
}
# NZBGet's own word for a queued job and the shared word for where it stands
# (:mod:`mcparr.kinds.standing`); a word not here has none (a script is running, or it is finished).
STANDING: Final[dict[str, words.Standing]] = {
    "queued": "queued",
    "paused": "paused",
    "downloading": "downloading",
    "fetching": "waiting",
    "pp_queued": "queued",
    "loading_pars": "checking",
    "verifying_sources": "checking",
    "verifying_repaired": "checking",
    "renaming": "checking",
    "repairing": "repairing",
    "unpacking": "unpacking",
    "post_unpack_renaming": "unpacking",
    "moving": "moving",
}
HISTORY_MEANINGS: Final = {
    "SUCCESS/ALL": "Downloaded, checked and unpacked, and every script succeeded.",
    "SUCCESS/UNPACK": "Downloaded and unpacked; no post-processing script ran.",
    "SUCCESS/PAR": "Downloaded and par-checked; nothing to unpack, and no script ran.",
    "SUCCESS/HEALTH": "Downloaded with full health; there were no par files or archives.",
    "SUCCESS/GOOD": "Marked as good by a person.",
    "SUCCESS/MARK": "Marked as a success by a person.",
    "SUCCESS/HIDDEN": "A hidden entry, kept to catch duplicates: it was a success.",
    "WARNING/SCRIPT": "Downloaded, but a post-processing script failed.",
    "WARNING/SPACE": "Downloaded, but unpacking failed: not enough disk space.",
    "WARNING/PASSWORD": "Downloaded, but unpacking failed: the password was missing or wrong.",
    "WARNING/DAMAGED": "Downloaded damaged; the par check is set to manual and was not run.",
    "WARNING/REPAIRABLE": "Damaged, repairable; the repair is switched off.",
    "WARNING/HEALTH": "Downloaded with health below 100%; there were no par files to repair it.",
    "WARNING/SKIPPED": "The URL was fetched, but the file was not an NZB and was skipped.",
    "DELETED/MANUAL": "Deleted by a person.",
    "DELETED/DUPE": "Deleted by the duplicate check.",
    "DELETED/COPY": "Deleted: the same NZB is already in the queue or the history.",
    "DELETED/GOOD": "Deleted: a duplicate in the history is already good.",
    "FAILURE/PAR": "The par check failed.",
    "FAILURE/UNPACK": "Unpacking failed, and there were no par files to repair it.",
    "FAILURE/MOVE": "Moving the files to the destination folder failed.",
    "FAILURE/SCAN": "The NZB file could not be parsed, or the URL gave a page and not an NZB.",
    "FAILURE/BAD": "Marked as bad by a person or a script.",
    "FAILURE/HEALTH": "Health fell below the critical level: too many articles were missing.",
    "FAILURE/FETCH": "Fetching the NZB from its URL failed.",
    "FAILURE/HIDDEN": "A hidden entry, kept to catch duplicates: it was a failure.",
}
_PRIORITIES: Final = {
    -100: "very low",
    -50: "low",
    0: "normal",
    50: "high",
    100: "very high",
    900: "force",
}


def _priority(value: object) -> str | None:
    """NZBGet's priority number as its name (docs/api/APPEND.md), or the number itself."""
    found = whole(value)
    if found is None:
        return None
    if found in _PRIORITIES:
        return _PRIORITIES[found]
    return "force" if found >= 900 else str(found)


# --- what a job holds that is not returned -------------------------------------------------------

_BRACES: Final = re.compile(r"\{\{([^{}]{1,200})\}\}")
_SECRET_PARAM: Final = re.compile(r"pass|secret|token|key|auth|cred|pw", re.IGNORECASE)
_USER_PARAM: Final = re.compile(r"user|login|account", re.IGNORECASE)
# A refused sign-in is one line of daemon/remote/WebServer.cpp (``CheckCredentials``, which the
# web interface, the form login, JSON-RPC, XML-RPC and a login in the path all reach): "Request
# received on port N from ADDRESS, but username (NAME) or password invalid", NAME as typed. A
# password is often typed there by mistake, so what stands between the parentheses is always
# hidden, whatever it holds.
_ATTEMPT_OPENS: Final = "username ("
_ATTEMPT_CLOSES: Final = ") or password invalid"
# Daemon start: "nzbget runs on HOST:PORT" (daemon/main/nzbget.cpp).
_RUNS_ON: Final = re.compile(r"(nzbget runs on )([^\s:]{1,255})(:\d{1,5})")
# NZBGet writes a news server as its name and its host in parentheses ("Blocking Server1
# (news.example.com) for 10 sec", daemon/nntp/ServerPool.cpp): the host is declared as an address.
_HOST_IN_PARENS: Final = re.compile(r"\(([A-Za-z0-9][A-Za-z0-9.-]{1,200}\.[A-Za-z]{2,24})\)")
# And as a bare host in the connection errors of daemon/connect/Connection.cpp ("Could not resolve
# hostname H", "Connection to H failed", "Socket creation failed for H", "Could not receive data on
# socket from H"). A news server's own name (the label in its settings) is not a host: it is not
# declared, since no answer MCParr may read gives the label, and it shows.
_HOST_AFTER_WORDS: Final = re.compile(
    r"(?:hostname|[Cc]onnection to|(?:creation|initialization) failed for|"
    r"[Bb]inding socket failed for|socket from|accept connection for) "
    r"([A-Za-z0-9][A-Za-z0-9.-]{1,200}\.[A-Za-z]{2,24})\b"
)
_JOB_PATHS: Final = ("DestDir", "FinalDir", "NZBFilename")


def _literal(value: object, category: masker.Category) -> masker.Literal | None:
    if not isinstance(value, str) or len(value.strip()) < 3:
        return None
    return masker.Literal(value, category)


def _sensitive(item: Mapping[str, Any]) -> Iterator[masker.Literal]:
    """What one job holds and the tools do not return, declared: its folders and file name (paths),
    the value of a post-processing parameter named like a secret (a credential) or a login (a user
    name), and a password written in a name as ``{{password}}``."""
    for name in _JOB_PATHS:
        if found := _literal(item.get(name), masker.Category.FILE_PATH):
            yield found
    parameters = item.get("Parameters")
    for parameter in parameters if isinstance(parameters, list) else ():
        if not isinstance(parameter, dict) or not isinstance(parameter.get("Name"), str):
            continue
        if _SECRET_PARAM.search(parameter["Name"]):
            found = _literal(parameter.get("Value"), masker.Category.CREDENTIAL)
        elif _USER_PARAM.search(parameter["Name"]):
            found = _literal(parameter.get("Value"), masker.Category.USER_NAME)
        else:
            continue
        if found:
            yield found
    for name in ("NZBName", "Name", "NZBNicename"):
        value = item.get(name)
        for inside in _BRACES.findall(value) if isinstance(value, str) else ():
            if found := _literal(inside, masker.Category.CREDENTIAL):
                yield found


POOL: Final = anyio.CapacityLimiter(2)  # the threads that declare and mask (#352)
DEADLINE: Final = tq.DEADLINE


class _Late(Exception):
    """The call's time (:data:`DEADLINE`) is up."""


def _check(deadline: float) -> None:
    check_cancelled()
    if time.monotonic() > deadline:
        raise _Late


def _declared(
    urls: Iterable[str], sensitive: Iterable[masker.Literal], deadline: float
) -> masker.Declared | None:
    """The sensitive values of the call: every URL read (its password, user name, passkeys and the
    host as a tracker name, as a torrent's tracker URL is read), and ``sensitive``. None past the
    limits the torrent clients keep (:mod:`mcparr.kinds.torrents`): every name is then hidden."""
    try:
        found = tq.declare(
            [{"url": url} for url in urls],
            tq.MAX_DECLARED,
            lambda item, _budget: iter([item["url"]]),
            deadline=deadline,
        )
        if found is None:
            return None
        literals = set(found.literals)
        chars = tq.MAX_CHARS - sum(len(lit.value) for lit in literals)
        for lit in sensitive:
            _check(deadline)
            if len(lit.value) > tq.MAX_VALUE:
                return None
            literals.add(lit)
            chars -= len(lit.value)
            if len(literals) > tq.MAX_DECLARED or chars < 0:
                return None
    except _Late:
        return None
    return masker.Declared(tuple(sorted(literals, key=lambda lit: (lit.value, lit.category))))


def _field(name: str, value: object, declared: masker.Declared | None) -> str | None:
    """A text of a job as text from outside, masked with what the call declared; with none
    declared, the redaction marker alone."""
    if declared is None:
        return redacted(KIND, name, value)
    return text(KIND, name, value, declared=declared)


_OVER: Final = (
    "Every name and category is hidden: the answer holds more than MCParr can mask in one call "
    "(over {cap} sensitive values, or values or URLs too long or too costly to read, or more "
    "than {seconds} seconds of work, which a busy machine reaches sooner). A smaller page may "
    "avoid this."
)


def _note(declared: masker.Declared | None) -> str | None:
    if declared is not None:
        return None
    return _OVER.format(cap=f"{tq.MAX_DECLARED:,}", seconds=f"{DEADLINE:g}")


# --- reading a queue or a history as it arrives --------------------------------------------------

# The fields a page needs of a job, and what it declares and drops: only these are kept, so a
# history of any length costs the page and the URLs, not the answer.
_KEEP: Final = (
    "NZBID",
    "ID",
    "NZBName",
    "Name",
    "Kind",
    "Category",
    "Status",
    "MaxPriority",
    "FileSizeLo",
    "FileSizeHi",
    "FileSizeMB",
    "RemainingSizeLo",
    "RemainingSizeHi",
    "RemainingSizeMB",
    "Health",
    "FailedArticles",
    "TotalArticles",
    "HistoryTime",
    "DownloadTimeSec",
    "PostTotalTimeSec",
    "PostInfoText",
    "ParStatus",
    "UnpackStatus",
    "MoveStatus",
    "ScriptStatus",
    "DeleteStatus",
    "UrlStatus",
    "MarkStatus",
    *_JOB_PATHS,
    "Parameters",
    "URL",
)


# The post-processing parameter an arr sets on the job it adds, a GUID it keeps as the job's
# ``downloadId`` (Sonarr's source: ``drone`` if there is one, else the NZB id). Only this one name
# is read. A job with no ``drone`` (no arr added it, and none lists it) gets no code, and never
# one made of its NZB id, a small number the same in every NZBGet (``download_code.MIN_ID``).
DRONE: Final = "drone"


def _drone(item: Mapping[str, Any]) -> str | None:
    parameters = item.get("Parameters")
    for parameter in parameters if isinstance(parameters, list) else ():
        if isinstance(parameter, dict) and parameter.get("Name") == DRONE:
            value = parameter.get("Value")
            return value if isinstance(value, str) else None
    return None


def _download(item: Mapping[str, Any]) -> str | None:
    return download_code.code(_drone(item))


def _slim(item: Mapping[str, Any]) -> dict[str, Any]:
    return {key: item[key] for key in _KEEP if key in item}


class _Read:
    """What a streamed list leaves: every job counted, the URLs of the first :data:`MAX_URLS`
    distinct ones, and the jobs of one page kept in full (:func:`_slim`). ``take`` is called for
    each job in turn."""

    def __init__(
        self,
        take: int,
        offset: int,
        *,
        newest_first: bool,
        outcome: str | None,
        download: str | None = None,
    ) -> None:
        self.total = 0
        self._download = download
        self.urls: dict[str, None] = {}
        self._take, self._offset = take, offset
        self._newest_first, self._outcome = newest_first, outcome
        self._kept: list[tuple[int, int, dict[str, Any]]] = []
        self._seen = 0

    def add(self, item: object) -> None:
        if not isinstance(item, dict):
            return
        if self._outcome is not None:
            status = item.get("Status")
            if not isinstance(status, str) or not status.startswith(self._outcome):
                return
        if self._download is not None and not download_code.is_for(self._download, _drone(item)):
            return
        self.total += 1
        url = item.get("URL")
        if isinstance(url, str) and url and len(self.urls) < MAX_URLS:
            self.urls[url] = None
        self._seen += 1
        wanted = self._offset + self._take
        if self._newest_first:
            when = whole(item.get("HistoryTime"))
            entry = (when if when is not None else 0, -self._seen, _slim(item))
            if len(self._kept) < wanted:
                heapq.heappush(self._kept, entry)
            elif entry[:2] > self._kept[0][:2]:
                heapq.heapreplace(self._kept, entry)
        elif self._seen <= wanted:
            self._kept.append((0, self._seen, _slim(item)))

    def page(self) -> list[dict[str, Any]]:
        """The jobs asked for: in the queue's own order, or the newest first."""
        if self._newest_first:
            ordered = sorted(self._kept, key=lambda e: (-e[0], -e[1]))
        else:
            ordered = self._kept
        return [slim for _, _, slim in ordered[self._offset : self._offset + self._take]]


async def _stream(
    context: ToolContext,
    instance: str,
    rule: str,
    *,
    take: int,
    offset: int,
    newest_first: bool,
    outcome: str | None = None,
    download: str | None = None,
) -> _Read:
    state = _Read(take, offset, newest_first=newest_first, outcome=outcome, download=download)
    client = context.client(instance)
    try:
        await _each(client, instance, rule, state.add)
    finally:
        await client.aclose()
    return state


async def _each(
    client: ServiceClient, instance: str, rule: str, on_element: Callable[[Any], None]
) -> None:
    """Read the array of ``result`` as it arrives. An answer with an ``error`` in place of it is
    NZBGet's refusal, with the class of one (``AppError``, or ``Refused`` for code 401), not an
    unexpected answer: the ``error`` member is small and is read though the rest is not kept."""
    kept: dict[str, Any] = {}
    failure: ServiceError | None = None
    try:
        await client.send_each(rule, on_element, within="result", keep=("error",), kept=kept)
    except ServiceError as error:
        failure = error
    if failure is not None:
        if "error" in kept:
            _result({"error": kept["error"]}, instance)
        raise failure


def _declared_for(state: _Read, page: Sequence[Mapping[str, Any]]) -> masker.Declared | None:
    """Declared from the URL of every job of the page, first and whatever the count, then from
    every other URL the stream saw (up to :data:`MAX_URLS`), and every sensitive field of the jobs
    of the page. A job's name that NZBGet made from its link holds the link's key, and only a job of
    the page has its name shown, so no name shown holds a key that was not declared. Runs in a
    worker thread."""
    deadline = time.monotonic() + DEADLINE
    sensitive = [lit for item in page for lit in _sensitive(item)]
    own = dict.fromkeys(url for item in page if isinstance(url := item.get("URL"), str) and url)
    return _declared({**own, **state.urls}, sensitive, deadline)


def _names_too_long(page: Sequence[Mapping[str, Any]]) -> bool:
    return any(
        isinstance(value, str) and len(value) > tq.MAX_NAME
        for item in page
        for value in (item.get("NZBName"), item.get("Name"), item.get("Category"))
    )


# --- nzbget_queue ---------------------------------------------------------------------------------


class QueueInput(DownloadInput):
    pages_by = "offset"
    offset: int = Field(default=0, ge=0, le=MAX_OFFSET, description="Jobs to skip")


class Job(ToolItem):
    id: int | None = Field(description="NZBGet's id of the job (NZBID)")
    download: str | None = Field(description=download_code.DESCRIPTION)
    name: str | None
    kind: str | None = Field(description="NZB, or URL for a job still being fetched")
    category: str | None
    state: str | None = Field(description="NZBGet's own word for the job's status")
    state_meaning: str | None = Field(description="That word in a plain sentence, where known")
    standing: words.Standing | None = Field(description=words.STANDING_DESCRIPTION)
    priority: str | None = Field(description="very low, low, normal, high, very high or force")
    size_bytes: int | None
    left_bytes: int | None = Field(description="Still to download")
    progress_percent: float | None = Field(description="Of the job's size, downloaded")
    health_percent: float | None = Field(description="100 is every article there; it only falls")
    failed_articles: int | None
    activity: str | None = Field(description="What post-processing is doing now, if it is")


class Queue(ToolOutput):
    """NZBGet's download queue in its own order. NZBGet answers every job at once; MCParr reads
    the answer as it arrives and keeps the page. ``total`` is exact. ``note`` says why every name
    is hidden, when the answer holds more than one call can mask."""

    counts_offset_rows = True
    items_field = "items"

    instance: str
    total: int
    returned: int
    truncated: bool
    items: list[Job]
    not_moving_because: list[words.Why] = Field(description=words.WHY_DESCRIPTION)
    not_moving_unchecked: list[words.Why] = Field(description=words.UNCHECKED_DESCRIPTION)
    resume_at: str | None = Field(description="When a scheduled resume will start downloading")
    note: str | None = None

    def text(self) -> str:
        lines = [f"{KIND} {self.instance}: {self.returned} of {self.total} queued"]
        if (why := words.sentence(self.not_moving_because, self.not_moving_unchecked)) is not None:
            lines.append(why)
        if self.note is not None:
            lines.append(self.note)
        for job in self.items:
            progress = f"{job.progress_percent:.0f}%" if job.progress_percent is not None else "?"
            lines.append(f"{job.state or '?'} {progress}: {job.name}")
        return "\n".join(lines)


def _activity(value: object, declared: masker.Declared | None) -> str | None:
    """What post-processing is doing; NZBGet writes ``NONE`` for a job it is not working on."""
    return None if value == "NONE" else _field("job.activity", value, declared)


def _job(item: Mapping[str, Any], declared: masker.Declared | None) -> Job:
    size, left = _bytes(item, "FileSize"), _bytes(item, "RemainingSize")
    progress = None
    if size and left is not None and 0 <= left <= size:
        progress = round(100 * (size - left) / size, 1)
    health = whole(item.get("Health"))
    status = _state(item.get("Status"))
    return Job(
        id=whole(item.get("NZBID")),
        download=_download(item),
        name=_field("job.name", item.get("NZBName"), declared),
        kind=word(item.get("Kind")),
        category=_field("job.category", item.get("Category"), declared),
        state=status,
        state_meaning=QUEUE_MEANINGS.get(status) if status is not None else None,
        standing=words.from_state(status, STANDING),
        priority=_priority(item.get("MaxPriority")),
        size_bytes=size,
        left_bytes=left,
        progress_percent=progress,
        health_percent=round(health / 10, 1)
        if health is not None and 0 <= health <= 1000
        else None,
        failed_articles=_count(item.get("FailedArticles")),
        activity=_activity(item.get("PostInfoText"), declared),
    )


def _project_queue(state: _Read) -> tuple[list[Job], str | None]:
    page = state.page()
    declared = None if _names_too_long(page) else _declared_for(state, page)
    return [_job(item, declared) for item in page], _note(declared)


# Every reason NZBGet can give comes from ``status``; ``news_servers_blocked`` is never said.
_NEEDS_STATUS: Final[tuple[words.Why, ...]] = (
    "paused",
    "paused_for_a_time",
    "quota_used_up",
    "no_space_left",
    "speed_limit_near_zero",
    "no_news_server_on",
)


def _not_moving(status: Mapping[str, Any]) -> tuple[list[words.Why], str | None]:
    """Why the whole queue does not move, from ``status``, each a fact NZBGet states, and when a
    scheduled resume will start it. The news servers are those NZBGet lists with ``Active``
    (switched on in its settings): none on is said, but whether a server accepts a connection
    is not in ``status``, so ``news_servers_blocked`` is never said here. Called only for a queue
    with a job in it. A disk of size 0 is one NZBGet could not read, and has no free space to
    speak of (see :func:`_disk`)."""
    reasons: list[words.Why] = []
    resume = _time(status.get("ResumeTime"))
    if flag(status.get("DownloadPaused")):
        reasons.append("paused_for_a_time" if resume is not None else "paused")
    if flag(status.get("QuotaReached")):
        reasons.append("quota_used_up")
    free, total = _disk(status)
    if total and free == 0:
        reasons.append("no_space_left")
    limit = _count(status.get("DownloadLimit"))
    if limit is not None and 0 < limit < words.NEAR_ZERO:
        reasons.append("speed_limit_near_zero")
    listed = status.get("NewsServers")
    if isinstance(listed, list):
        rows = [r for r in listed if isinstance(r, dict)]
        if not any(flag(r.get("Active")) for r in rows):
            reasons.append("no_news_server_on")
    return reasons, resume if "paused_for_a_time" in reasons else None


async def queue(context: ToolContext, arguments: QueueInput) -> Queue:
    instance = choose_instance(context, KIND, arguments.instance)
    state = await _stream(
        context,
        instance,
        "queue",
        take=arguments.limit,
        offset=arguments.offset,
        newest_first=False,
        download=arguments.download,
    )
    items, note = await masking(POOL, _project_queue, state)
    reasons: list[words.Why] = []
    unchecked: list[words.Why] = []
    resume = None
    if state.total > 0:
        client = context.client(instance)
        try:
            status = as_dict(_result(await get_json(client, "status"), instance), KIND, instance)
            reasons, resume = _not_moving(status)
        except (ToolError, ServiceError):
            # The queue is the answer: with no status, no reason can be said, and none is known.
            unchecked = list(_NEEDS_STATUS)
        finally:
            await client.aclose()
    return Queue(
        instance=instance,
        total=state.total,
        returned=len(items),
        truncated=state.total > arguments.offset + len(items),
        items=items,
        not_moving_because=reasons,
        not_moving_unchecked=unchecked,
        resume_at=resume,
        note=note,
    )


# --- nzbget_history -------------------------------------------------------------------------------


class Outcome(StrEnum):
    """The first part of a history ``Status`` (``FAILURE`` of ``FAILURE/FETCH``)."""

    SUCCESS = "SUCCESS"
    WARNING = "WARNING"
    FAILURE = "FAILURE"
    DELETED = "DELETED"


class HistoryInput(QueueInput):
    pages_by = "offset"
    outcome: Outcome | None = Field(default=None, description="Only entries with this outcome")


class HistoryJob(ToolItem):
    id: int | None = Field(description="NZBGet's id of the job (NZBID)")
    download: str | None = Field(description=download_code.DESCRIPTION)
    name: str | None
    kind: str | None = Field(description="NZB, URL for a failed fetch, or DUP for a hidden entry")
    category: str | None
    state: str | None = Field(description="NZBGet's own word: an outcome, a slash and a stage")
    state_meaning: str | None = Field(description="That word in a plain sentence, where known")
    error: str | None = Field(description="The sentence again, for a failure or a warning")
    completed: str | None = Field(description="When it went to the history")
    size_bytes: int | None
    download_seconds: int | None
    postprocess_seconds: int | None
    health_percent: float | None
    par_status: str | None
    unpack_status: str | None
    move_status: str | None
    script_status: str | None
    delete_status: str | None
    url_status: str | None


class History(ToolOutput):
    """NZBGet's history, newest first. NZBGet answers every entry at once, and does not page it:
    MCParr reads the answer as it arrives (a history of 10,000 entries is tens of megabytes) and
    keeps the page. ``total`` is exact for the outcome asked for."""

    counts_offset_rows = True
    items_field = "items"

    instance: str
    total: int
    returned: int
    truncated: bool
    items: list[HistoryJob]
    note: str | None = None

    def text(self) -> str:
        lines = [f"{KIND} {self.instance}: {self.returned} of {self.total} history entries"]
        if self.note is not None:
            lines.append(self.note)
        lines.extend(f"{h.completed} {h.state}: {h.name}" for h in self.items)
        return "\n".join(lines)


def _history_job(item: Mapping[str, Any], declared: masker.Declared | None) -> HistoryJob:
    status = _state(item.get("Status"))
    meaning = HISTORY_MEANINGS.get(status) if status is not None else None
    health = whole(item.get("Health"))
    return HistoryJob(
        id=whole(item.get("NZBID", item.get("ID"))),
        download=_download(item),
        name=_field("history.name", item.get("Name", item.get("NZBName")), declared),
        kind=word(item.get("Kind")),
        category=_field("history.category", item.get("Category"), declared),
        state=status,
        state_meaning=meaning,
        error=meaning if status and status.startswith(("FAILURE", "WARNING")) else None,
        completed=_time(item.get("HistoryTime")),
        size_bytes=_bytes(item, "FileSize"),
        download_seconds=_count(item.get("DownloadTimeSec")),
        postprocess_seconds=_count(item.get("PostTotalTimeSec")),
        health_percent=round(health / 10, 1)
        if health is not None and 0 <= health <= 1000
        else None,
        par_status=word(item.get("ParStatus")),
        unpack_status=word(item.get("UnpackStatus")),
        move_status=word(item.get("MoveStatus")),
        script_status=word(item.get("ScriptStatus")),
        delete_status=word(item.get("DeleteStatus")),
        url_status=word(item.get("UrlStatus")),
    )


def _project_history(state: _Read) -> tuple[list[HistoryJob], str | None]:
    page = state.page()
    declared = None if _names_too_long(page) else _declared_for(state, page)
    return [_history_job(item, declared) for item in page], _note(declared)


async def history(context: ToolContext, arguments: HistoryInput) -> History:
    instance = choose_instance(context, KIND, arguments.instance)
    outcome = arguments.outcome.value if arguments.outcome is not None else None
    state = await _stream(
        context,
        instance,
        "history",
        take=arguments.limit,
        offset=arguments.offset,
        newest_first=True,
        outcome=outcome,
        download=arguments.download,
    )
    items, note = await masking(POOL, _project_history, state)
    return History(
        instance=instance,
        total=state.total,
        returned=len(items),
        truncated=state.total > arguments.offset + len(items),
        items=items,
        note=note,
    )


# --- nzbget_transfer ------------------------------------------------------------------------------


class NewsServer(ToolItem):
    number: int = Field(description="The server's number in NZBGet's settings (Server1, Server2)")
    name: str | None = Field(
        description="Always null: NZBGet gives a server's name only in its configuration, which "
        "MCParr never reads"
    )
    active: bool | None = Field(description="Whether the server is enabled")
    downloaded_total: int | None = Field(description="Bytes downloaded from it since installation")
    articles_success: int | None = Field(description="Articles fetched, since installation")
    articles_failed: int | None = Field(
        description="Articles it failed to give, since installation"
    )


class Transfer(ToolOutput):
    """NZBGet's transfer state. Downloading, post-processing and the scan of the incoming folder
    are paused separately: ``paused`` is downloading only. ``downloaded_session`` is since NZBGet
    started."""

    instance: str
    paused: bool | None = Field(description="Downloading is paused")
    post_processing_paused: bool | None
    scan_paused: bool | None
    paused_because: str | None = Field(
        description="Where known: the quota, or a pause that a scheduled resume will end"
    )
    resume_at: str | None = Field(description="When a scheduled resume will start downloading")
    standby: bool | None = Field(description="Nothing is being downloaded")
    download_speed: int | None = Field(description="Bytes per second")
    average_download_speed: int | None = Field(description="Bytes per second since NZBGet started")
    download_limit: int | None = Field(description="Bytes per second; 0 is no limit")
    left_bytes: int | None = Field(description="Still to download, the whole queue")
    paused_bytes: int | None = Field(description="Of left_bytes, in files that are paused")
    eta_seconds: int | None = Field(
        description=(
            "MCParr's figure: left_bytes without paused_bytes, over download_speed; null when not "
            "downloading"
        )
    )
    downloaded_session: int | None
    downloaded_today: int | None
    downloaded_month: int | None
    quota_reached: bool | None = Field(description="Downloading waits: the day's or month's quota")
    free_bytes: int | None = Field(description="Free space in the download folder")
    total_bytes: int | None = Field(description="Size of the disk of the download folder")
    uptime_seconds: int | None
    post_processing_jobs: int | None
    url_jobs: int | None = Field(description="NZB files still being fetched from a URL")
    servers: list[NewsServer]

    def text(self) -> str:
        where = "paused" if self.paused else "downloading"
        return (
            f"{KIND} {self.instance}: {where}, {self.download_speed} B/s, "
            f"{self.left_bytes} bytes left, {len(self.whole().servers)} news servers"
        )


def _disk(status: Mapping[str, Any]) -> tuple[int | None, int | None]:
    """Free and total bytes of the download folder's disk. A total of 0 is what NZBGet writes
    where it has no folder or cannot read it: then neither is known."""
    free, total = _bytes(status, "FreeDiskSpace"), _bytes(status, "TotalDiskSpace")
    return (free, total) if total else (None, None)


def _servers(volumes: object, active: Mapping[int, bool | None]) -> list[NewsServer]:
    by_number: dict[int, dict[str, Any]] = {}
    for volume in volumes if isinstance(volumes, list) else ():
        number = whole(volume.get("ServerID")) if isinstance(volume, dict) else None
        if number is not None and number > 0 and len(by_number) < MAX_SERVERS:
            by_number[number] = volume
    servers: list[NewsServer] = []
    for number in sorted(set(by_number) | set(active))[:MAX_SERVERS]:
        volume = by_number.get(number)
        success = failed = None
        if volume is not None and isinstance(volume.get("ArticlesPerDays"), list):
            days = [d for d in volume["ArticlesPerDays"] if isinstance(d, dict)]
            success = sum(_count(d.get("Success")) or 0 for d in days)
            failed = sum(_count(d.get("Failed")) or 0 for d in days)
        servers.append(
            NewsServer(
                number=number,
                name=None,
                active=active.get(number),
                downloaded_total=_bytes(volume, "TotalSize") if volume is not None else None,
                articles_success=success,
                articles_failed=failed,
            )
        )
    return servers


class _PausedSize:
    """The bytes of paused files in the queue, summed as the queue arrives."""

    def __init__(self) -> None:
        self.total = 0

    def add(self, item: object) -> None:
        if isinstance(item, dict):
            self.total += _bytes(item, "PausedSize") or 0


async def transfer(context: ToolContext, arguments: InstanceInput) -> Transfer:
    instance = choose_instance(context, KIND, arguments.instance)
    client = context.client(instance)  # one client for both reads
    try:
        status = as_dict(_result(await get_json(client, "status"), instance), KIND, instance)
        volumes = _result(await get_json(client, "volumes"), instance)
        paused_files = _PausedSize()
        await _each(client, instance, "queue", paused_files.add)
    finally:
        await client.aclose()
    active: dict[int, bool | None] = {}
    listed = status.get("NewsServers")
    for server in listed if isinstance(listed, list) else ():
        number = whole(server.get("ID")) if isinstance(server, dict) else None
        if number is not None and number > 0:
            active[number] = flag(server.get("Active"))
    speed = _bytes(status, "DownloadRate")
    if speed is None:
        speed = _count(status.get("DownloadRate"))
    left = _bytes(status, "RemainingSize")
    quota = flag(status.get("QuotaReached"))
    paused = flag(status.get("DownloadPaused"))
    resume = _time(status.get("ResumeTime"))
    because = None
    if quota:
        because = "the daily or monthly quota is reached, so downloading waits"
    elif paused and resume is not None:
        because = "paused; a scheduled resume will start it"
    free, total = _disk(status)
    return Transfer(
        instance=instance,
        paused=paused,
        post_processing_paused=flag(status.get("PostPaused")),
        scan_paused=flag(status.get("ScanPaused")),
        paused_because=because,
        resume_at=resume if paused else None,
        standby=flag(status.get("ServerStandBy")),
        download_speed=speed,
        average_download_speed=_bytes(status, "AverageDownloadRate")
        or _count(status.get("AverageDownloadRate")),
        download_limit=_count(status.get("DownloadLimit")),
        left_bytes=left,
        paused_bytes=paused_files.total,
        eta_seconds=(
            math.ceil((left - paused_files.total) / speed)
            if left is not None
            and left >= paused_files.total
            and speed
            and speed > 0
            and not paused
            and not quota
            else None
        ),
        downloaded_session=_bytes(status, "DownloadedSize"),
        downloaded_today=_bytes(status, "DaySize"),
        downloaded_month=_bytes(status, "MonthSize"),
        quota_reached=quota,
        free_bytes=free,
        total_bytes=total,
        uptime_seconds=_count(status.get("UpTimeSec")),
        post_processing_jobs=_count(status.get("PostJobCount")),
        url_jobs=_count(status.get("UrlCount")),
        servers=_servers(volumes, active),
    )


# --- nzbget_messages ------------------------------------------------------------------------------


class MessageKind(StrEnum):
    ANY = "any"
    WARNING = "warning"
    ERROR = "error"


class MessagesInput(OffsetInput):
    narrows = ("kind",)
    kind: MessageKind = Field(default=MessageKind.ANY, description="Warnings, errors or both")


class Message(ToolItem):
    id: int | None
    kind: str | None = Field(description="WARNING or ERROR")
    time: str | None
    text: str | None


class Messages(ToolOutput):
    """The warnings and errors in NZBGet's screen log, newest first: the last 1000 entries of every
    kind are read and these are picked from them. ``total`` is exact when the log held fewer than
    1000 entries, and null when older ones may be left. The text is free text, with hosts,
    addresses, login names and paths in it, masked as any text from a service is."""

    items_field = "items"
    # Past the rows read there is none, and ``reach`` is where a longer log is spoken for.
    empty_page_is_the_end = True

    instance: str
    total: int | None
    returned: int
    truncated: bool
    items: list[Message]
    offset: int = Field(default=0, exclude_if=lambda value: value == 0)
    read_rows: int | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="How many warnings and errors the last "
        f"{LOG_WINDOW} log entries hold, which is as far as `offset` reaches; absent when the log "
        f"held fewer than {LOG_WINDOW} entries and all of it was read",
    )

    def reach(self, arguments: ToolInput) -> int | None:
        return self.read_rows

    def text(self) -> str:
        of = f" of {self.total}" if self.total is not None else ""
        lines = [
            f"{KIND} {self.instance}: {self.returned}{of} "
            + ("warning or error" if self.total == 1 else "warnings and errors")
            + shown_range(self.returned, self.offset)
        ]
        lines.extend(f"{m.time} {m.kind}: {m.text}" for m in self.items)
        lines.extend(self.own_notes())
        return "\n".join(lines)

    def own_notes(self) -> list[str]:
        if self.read_rows is None:
            return []
        return [
            f"Only the last {LOG_WINDOW} entries of the log are read: older warnings and errors "
            "are not reached, and the total is not known."
        ]


_CLOSING_WORDS: Final = _ATTEMPT_CLOSES
# The sentences of NZBGet that hold a link, or the name it makes of one (``MakeNiceUrlName``: the
# host and the path with the query, or the link whole when it is not valid). Each regex has the
# link in its group 1.
_LINK_SENTENCES: Final = tuple(
    re.compile(pattern)
    for pattern in (
        r"\bURL (?!is not valid)(\S+?)(?=:? failed|: |:$|$| redirected to)",
        r"redirected to (\S+)",
        r"\bDownload (\S+) (?:failed|cancelled|completed)",
        r"\bDownloading (\S+)$",
        r"\bDeleting (?:active )?URL (\S+)",
        r"\bCancelling hanging (?:url|feed) download (\S+)",
        r"^Queue (\S+)$",
        r"\bDeleting (\S+) from feed history",
        r"URL is not valid: (.*)",
        r"Unsupported protocol in URL: (.*)",
        r"\bURL: (.*)",
        r"\bToo many redirects for (\S+)",
    )
)
_WEB_RESOURCE: Final = re.compile(r"(Web-Server: [^\r\n]*?, Resource: ).*", re.DOTALL)
_SCHEME: Final = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_PLAIN_HOST: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,252}(?::\d{1,5})?$")


# Links in a log line, whatever the sentence (a list of sentences keeps missing one). The line is
# read word by word, so that the time grows with its length, and each word in two ways.
#
# A word that is a host followed by ``/`` or ``?`` (with or without a scheme, a port, a user name
# and password before the host, in quotes or brackets) is cut to the host, together with what
# follows it up to the next white space and past that while ``key=value`` words go on. A path
# starts with ``/``, ``\\``, ``~``, ``.`` or a drive letter and is never one, and without a scheme
# or a user name the host must be a dotted name ending in letters, an address of four numbers, or
# carry a port with a letter in the host, so that ``2026/12/24``, ``1/2``, ``MB/s``, ``22:00/06:00``
# and a release name such as ``Show.S01E01.1080p/file.mkv`` stay. One with a single ``/`` and no
# ``?`` that ends in a media, archive or repair file's ending (``Some.Movie/ep.mkv``) stays too.
#
# Any other word with a slash (also ``\\``, ``%2F``, ``;``) or a ``?`` and a query is not known for
# a link, since a host of one word cannot be told from a folder (``indexer/rss/KEY/get.nzb``): it
# keeps its folder and release names, loses everything from its first ``?`` and loses each part
# between slashes that has the form of a key (:func:`_is_key`). What is hidden is declared.
_WORD_START: Final = re.compile(
    r"(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*://)?"
    r"(?P<user>[^\s/@?#\"'<>()\[\]{}]+@)?"
    r"(?P<host>[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*)"
    r"(?P<port>:\d{1,5})?"
    r"(?=[/?])"
)
_LEAD: Final = re.compile(r"[\"'(<\[{,;:=]*")
_DOTTED_HOST: Final = re.compile(r"^(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,24}$|^\d{1,3}(?:\.\d{1,3}){3}$")
_CLOSERS: Final = re.compile(r"[\"')\]>}.,;:]+$")
_KEY_VALUE: Final = re.compile(r"[A-Za-z0-9_.-]{1,64}=\S*")
_FILE_ENDING: Final = re.compile(
    r"\.(?:mkv|mp4|m4v|avi|mov|wmv|ts|srt|sub|idx|ass|rar|r\d\d|zip|7z|par2|nfo|jpg|png|mp3|flac)"
    r"[\"')\]>}.,;:]*$",
    re.IGNORECASE,
)
_SEPARATORS: Final = re.compile(r"(/|\\|;|%2[Ff]|%5[Cc])")
_PATH_START: Final = re.compile(r"^(?:[/\\~.]|[A-Za-z]:[/\\])")
_QUERY: Final = re.compile(r"\?(?=[^\s.,;:!?)\]}'\"])")


def _is_key(part: str) -> bool:
    """Whether ``part`` has the form of a key: letters and digits alone, ``KEY_LENGTH`` or more,
    that are neither a number nor words (:func:`~mcparr.safety.links.is_plain`)."""
    return len(part) >= KEY_LENGTH and part.isalnum() and part.isascii() and not is_plain(part)


def _is_link_word(found: re.Match[str], core: str) -> bool:
    if found.group("scheme") or found.group("user"):
        return True
    if found.group("port"):  # ``22:00/06:00`` is two times, not a host and its port
        return re.search(r"[A-Za-z]", found.group("host")) is not None
    if _DOTTED_HOST.match(found.group("host")) is None:
        return False
    rest = core[found.end() :]
    return not (
        rest.count("/") == 1
        and "?" not in rest
        and _FILE_ENDING.search(rest) is not None
        and not _is_key(rest.strip("/").rsplit(".", 1)[0])
    )


def _loose(core: str, keys: list[str]) -> str | None:
    """``core`` without its query and its key-like parts, or None if it needs neither."""
    if _PATH_START.match(core) or "[REDACTED" in core:
        return None
    changed = False
    query = _QUERY.search(core)
    if query is not None:
        core, changed = core[: query.start()], True
    pieces = _SEPARATORS.split(core)
    for index in range(0, len(pieces), 2):
        part = pieces[index]
        inner = part.strip("\"'()[]<>{},:=")
        if inner and _is_key(inner):
            keys.append(inner)
            pieces[index] = part.replace(inner, REDACTED)
            changed = True
    return "".join(pieces) if changed else None


def _walk(line: str) -> tuple[str, list[str], list[str]]:
    """``line`` with its links cut (see above), the links it held as URLs and the keys it hid
    from words that are not known for links."""
    out: list[str] = []
    urls: list[str] = []
    keys: list[str] = []
    words = list(re.finditer(r"\S+", line))
    pos = i = 0
    while i < len(words):
        word = words[i].group(0)
        lead = _LEAD.match(word)
        start = lead.end() if lead else 0
        core = word[start:]
        found = _WORD_START.match(core)
        replacement: str | None = None
        used = 1
        if found is not None and _is_link_word(found, core):
            closers = _CLOSERS.search(core)
            replacement = (
                f"{found.group('host')}{found.group('port') or ''}"
                f"{closers.group(0) if closers else ''}"
            )
            body = f"{found.group('user') or ''}{found.group('host')}{found.group('port') or ''}"
            urls.append(f"{found.group('scheme') or 'https://'}{body}{core[found.end() :]}")
            while i + used < len(words) and _KEY_VALUE.fullmatch(words[i + used].group(0)):
                used += 1
        else:
            replacement = _loose(core, keys)
        if replacement is not None:
            out.append(line[pos : words[i].start()])
            out.append(word[:start] + replacement)
            pos = words[i + used - 1].end()
        i += used
    out.append(line[pos:])
    return "".join(out), urls, keys


def _host_only(link: str) -> str:
    """A link or the name made of one without its userinfo, path, query and fragment: the host
    (and port) at most, or the redaction marker when what is left is not a host."""
    rest = _SCHEME.sub("", link, count=1)
    cut = min((i for i in (rest.find(c) for c in "/?#") if i != -1), default=len(rest))
    host = rest[:cut].rpartition("@")[2]
    return host if _PLAIN_HOST.match(host) else REDACTED


def _links(value: str) -> list[str]:
    """What the sentences of :data:`_LINK_SENTENCES` hold, whole."""
    return [
        *(m.group(1) for rx in _LINK_SENTENCES for m in rx.finditer(value)),
        *_walk(value)[1],
    ]


_FORWARD_MARK: Final = " (forwarded for: "
_FORWARD_GLUE: Final = "), but username ("
_REQUEST_FROM: Final = re.compile(
    r'(Received request ")(.*)(" from (?:add-user|restricted user))', re.DOTALL
)
# What NZBGet's own methods are called (the names ``XmlRpc.cpp`` compares): the name in a refused
# request is written by whoever sent it, and stays only if it is one of these.
_METHODS: Final = frozenset(
    (
        "append",
        "appendurl",
        "checkupdates",
        "clearlog",
        "config",
        "configtemplates",
        "deleteextension",
        "downloadextension",
        "dump",
        "editqueue",
        "editserver",
        "fetchfeed",
        "history",
        "listfiles",
        "listgroups",
        "loadconfig",
        "loadextensions",
        "loadlog",
        "log",
        "logscript",
        "logupdate",
        "pause",
        "pausedownload",
        "pausedownload2",
        "pausepost",
        "pausescan",
        "postqueue",
        "previewfeed",
        "rate",
        "readurl",
        "reload",
        "resetservervolume",
        "resume",
        "resumedownload",
        "resumedownload2",
        "resumepost",
        "resumescan",
        "saveconfig",
        "scan",
        "scheduleresume",
        "servervolumes",
        "shutdown",
        "startscript",
        "startupdate",
        "status",
        "sysinfo",
        "systemhealth",
        "testdiskspeed",
        "testextension",
        "testnetworkspeed",
        "testserver",
        "testserverspeed",
        "updateextension",
        "urlqueue",
        "version",
        "viewfeed",
        "writelog",
    )
)


def _request_name(found: re.Match[str]) -> str:
    name = found.group(2)
    shown = name if name.lower() in _METHODS else REDACTED
    return f"{found.group(1)}{shown}{found.group(3)}"


def _login_line(out: str) -> str:
    """A refused sign-in's line: what the forwarding header and the user name hold is written by
    whoever reaches the login, so it is hidden, except a header that is addresses alone."""
    mark = out.find(_FORWARD_MARK)
    opens = out.find(_ATTEMPT_OPENS)
    if mark != -1 and (opens == -1 or mark < opens):
        begin = mark + len(_FORWARD_MARK)
        rest = out[begin:]
        closed = out.rstrip().endswith(_CLOSING_WORDS)
        if rest.count(_FORWARD_GLUE) == 1 and rest.find(_FORWARD_GLUE) >= 0:
            header, _, after = rest.partition(_FORWARD_GLUE)
            out = f"{out[:begin]}{_addresses_or_hidden(header)}{_FORWARD_GLUE}{after}"
        else:
            # Without the one closing of the header before the user name (a line NZBGet cut, or
            # one that holds it twice) nothing tells where the header ends: all of it is hidden.
            return f"{out[:begin]}{REDACTED}{_CLOSING_WORDS if closed else ''}"
    start = out.find(_ATTEMPT_OPENS)
    while start != -1:
        begin = start + len(_ATTEMPT_OPENS)
        # NZBGet cuts a line at 1,024 characters. A line that ends with the closing words is whole,
        # and what is typed is all up to the last of them; any other line is cut, and all after
        # the opening is typed.
        closed = out.rstrip().endswith(_CLOSING_WORDS)
        end = out.rstrip().rfind(_CLOSING_WORDS, begin) if closed else -1
        end = len(out) if end == -1 else end
        out = f"{out[:begin]}{REDACTED}{out[end:]}"
        start = out.find(_ATTEMPT_OPENS, begin + len(REDACTED))
    return out


def _addresses_or_hidden(header: str) -> str:
    for part in header.split(","):
        try:
            ipaddress.ip_address(part.strip())
        except ValueError:
            return REDACTED
    return header


def _scrub(value: str) -> str:
    """A log line without what a refused sign-in typed or forwarded, the host NZBGet says it runs
    on (unless an address), the path of a request, and the path and query of any link."""
    out = _login_line(value)
    out = _REQUEST_FROM.sub(_request_name, out)
    out = _WEB_RESOURCE.sub(lambda m: f"{m.group(1)}{REDACTED}", out)
    out = _walk(out)[0]
    for rx in _LINK_SENTENCES:
        out = rx.sub(lambda m: _replace_group(m, _host_only(m.group(1))), out)
    return _RUNS_ON.sub(_hide_host, out)


def _replace_group(found: re.Match[str], new: str) -> str:
    whole_match, start = found.group(0), found.start(0)
    return whole_match[: found.start(1) - start] + new + whole_match[found.end(1) - start :]


def _hide_host(found: re.Match[str]) -> str:
    host = found.group(2)
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return f"{found.group(1)}{REDACTED}{found.group(3)}"
    return found.group(0)


def _project_messages(
    wanted: Sequence[Mapping[str, Any]],
) -> list[Message]:
    """Each entry's text masked with the login names the log itself gives away (NZBGet writes the
    name tried in a refused sign-in). Runs in a worker thread."""
    deadline = time.monotonic() + DEADLINE
    names: list[masker.Literal] = []
    links: dict[str, None] = {}
    for entry in wanted:
        value = entry.get("Text")
        if not isinstance(value, str):
            continue
        for link in _links(value):
            if len(links) < MAX_URLS:
                links[link if _SCHEME.match(link) else f"https://{link}"] = None
        for key in _walk(value)[2]:
            if (lit := _literal(key, masker.Category.CREDENTIAL)) is not None:
                names.append(lit)
        value = _scrub(value)
        for host in (*_HOST_IN_PARENS.findall(value), *_HOST_AFTER_WORDS.findall(value)):
            names.extend(host_literals(host))
    declared = _declared(links, names, deadline)
    messages: list[Message] = []
    for entry in wanted:
        _check(deadline)
        value = entry.get("Text")
        value = _scrub(value) if isinstance(value, str) else value
        shown = (
            redacted(KIND, "message.text", value)
            if declared is None
            else text(KIND, "message.text", value, max_length=MESSAGE_LENGTH, declared=declared)
        )
        messages.append(
            Message(
                id=whole(entry.get("ID")),
                kind=word(entry.get("Kind")),
                time=_time(entry.get("Time")),
                text=shown,
            )
        )
    return messages


async def messages(context: ToolContext, arguments: MessagesInput) -> Messages:
    instance = choose_instance(context, KIND, arguments.instance)
    log = as_list(await _rpc(context, instance, "log"), KIND, instance)
    kinds = {"WARNING", "ERROR"} if arguments.kind is MessageKind.ANY else {arguments.kind.upper()}
    picked = [e for e in log if isinstance(e, dict) and e.get("Kind") in kinds]
    picked.sort(key=lambda e: whole(e.get("ID")) or 0, reverse=True)
    # NZBGet's ``log`` call answers a window of the screen log and the tool reads the last
    # LOG_WINDOW entries: the page is cut from the warnings and errors among them.
    wanted = picked[arguments.offset : arguments.offset + arguments.limit]
    shown = await masking(POOL, _project_messages, wanted)
    complete = len(log) < LOG_WINDOW
    return Messages(
        instance=instance,
        total=len(picked) if complete else None,
        returned=len(shown),
        truncated=arguments.offset + len(shown) < len(picked) or not complete,
        offset=arguments.offset,
        read_rows=None if complete else len(picked),
        items=shown,
    )


# --- nzbget_categories ----------------------------------------------------------------------------


class Categories(ToolOutput):
    """The categories NZBGet's queue and history use. Its configured list is in its settings,
    which MCParr never reads, so a category nothing uses is not here. ``truncated`` is true when
    there were more than 200 distinct names."""

    cut_field = "categories"

    instance: str
    categories: list[str]
    truncated: bool

    def text(self) -> str:
        return f"{KIND} {self.instance}: {len(self.categories)} categories in use\n" + "\n".join(
            self.categories
        )


class _Names:
    def __init__(self) -> None:
        self.found: dict[str, None] = {}
        self.over = False

    def add(self, item: object) -> None:
        name = item.get("Category") if isinstance(item, dict) else None
        if not isinstance(name, str) or not name or name in self.found:
            return
        if len(self.found) >= MAX_CATEGORIES or len(name) > tq.MAX_NAME:
            self.over = True
        else:
            self.found[name] = None


def _category_names(names: Iterable[str]) -> list[str]:
    return tq.category_names(KIND, sorted(names))


async def categories(context: ToolContext, arguments: InstanceInput) -> Categories:
    instance = choose_instance(context, KIND, arguments.instance)
    names = _Names()
    for rule in ("queue", "history"):
        await read_each(
            context, instance, rule, names.add, within="result", rows=("NZBID", "NZBName")
        )
    shown = await masking(POOL, _category_names, list(names.found))
    return Categories(instance=instance, categories=shown, truncated=names.over)


TOOLS: Final = (
    ToolSpec(
        name="nzbget_queue",
        title="NZBGet queue",
        description=(
            "NZBGet's download queue in its own order: a `download` code (the same as an arr's "
            "queue gives, null for a job no arr added; `download` as an argument lists that one, "
            "with its total), name, category, status (its own word and a plain sentence), "
            "priority, size, what is left, progress and health, and `standing` (the same words as "
            "the other download clients). `not_moving_because` says why the whole queue does "
            "not move where NZBGet states it: paused, paused for a time (with `resume_at`), "
            "quota reached, no free space, a speed limit under 10 KiB/s, or no news server "
            "switched on, from one more read of its status. Empty means NZBGet states no "
            "reason, not that the queue moves; whether a news server accepts a connection is "
            "not in its status. Never a URL, folder, file name or job parameter."
        ),
        service=KIND,
        input_model=QueueInput,
        output_model=Queue,
        run=queue,
        requests=("queue", "status"),
    ),
    ToolSpec(
        name="nzbget_history",
        title="NZBGet history",
        description=(
            "NZBGet's history, newest first, for an outcome if asked: a `download` code (as in the "
            "queue, also an argument), name, category, status (an "
            "outcome and a stage, as NZBGet writes it, with a plain sentence), when, size, "
            "download time and the par, unpack, move, script, delete and URL results. Never a "
            "URL, folder, file name or job parameter."
        ),
        service=KIND,
        input_model=HistoryInput,
        output_model=History,
        run=history,
        requests=("history",),
    ),
    ToolSpec(
        name="nzbget_transfer",
        title="NZBGet transfer",
        description=(
            "Whether NZBGet is downloading, speed and limit, what is left, quota, free disk, and "
            "per news server the articles fetched and failed. Downloading, post-processing and "
            "the scan are paused separately, and each is said. Free space of the download folder. "
            "News servers are numbered, and NZBGet gives no names in this answer."
        ),
        service=KIND,
        input_model=InstanceInput,
        output_model=Transfer,
        run=transfer,
        requests=("status", "volumes", "queue"),
    ),
    ToolSpec(
        name="nzbget_messages",
        title="NZBGet messages",
        description=(
            "The warnings and errors in NZBGet's screen log, newest first, from its last 1000 "
            "entries. Free text: addresses, links, paths, the host NZBGet runs on and the host of "
            "a news server in the sentences of NZBGet that give one are masked, and what a "
            "refused sign-in typed as its user name is always hidden. A news server's own name "
            "(its label) and a host in a sentence MCParr does not know show."
        ),
        service=KIND,
        input_model=MessagesInput,
        output_model=Messages,
        run=messages,
        requests=("log",),
    ),
    ToolSpec(
        name="nzbget_categories",
        title="NZBGet categories",
        description="The category names NZBGet's queue and history use. Not its configured list.",
        service=KIND,
        input_model=InstanceInput,
        output_model=Categories,
        run=categories,
        requests=("queue", "history"),
    ),
)

NZBGET: Final = ServiceKind(
    schema=SCHEMA,
    request_list=REQUESTS,
    probe=probe,
    probe_requests=("version",),
    tools=TOOLS,
    headers=headers,
    values=frozenset(
        {
            ValueKind.ADDRESS,
            ValueKind.EMAIL,
            ValueKind.USER_NAME,
            ValueKind.FILE_PATH,
            ValueKind.TRACKER_NAME,
        }
    ),
)

"""Threadfin (PRD sections 4 and 5): whether its tuner answers, and what its playlists hold now.

Threadfin (MIT; ``src/webserver.go``, ``src/hdhr.go``, ``src/struct-hdhr.go``,
``src/struct-webserver.go``, ``src/system.go``, ``src/data.go``, ``src/xepg.go``, ``src/m3u.go``
and ``src/buffer.go``, read 2026-12-22 at commit 6b9c0cc, version 1.2.40) is an M3U proxy
that shows IPTV playlists to a media server as an HDHomeRun tuner. It has no API key. Three
requests are on the list. None makes Threadfin fetch a playlist or a guide, and none writes a
file of its own, except that a login by a user whose record has no entry for the API right makes
it write that record (``checkAuthorizationLevel``, ``WriteUserData``):

- ``GET /discover.json`` (``Index`` and ``getDiscover``): the version and ``TunerCount``, which is
  the global Tuner setting: a playlist whose buffer is ``threadfin``, ``ffmpeg`` or ``vlc`` has a
  limit of its own (``getTuner`` in ``buffer.go``). It needs no setting and no login.
  ``DeviceAuth`` is Threadfin's lower-case app name.
- ``GET /lineup_status.json`` (``getLineupStatus``): ``ScanInProgress``, 1 while Threadfin
  rebuilds its channel database from the playlists it has stored, and also while it saves a
  channel mapping and writes its guide and playlist files.
- ``POST /api/`` with the body ``{"cmd":"status"}`` (``API``): the number of streams in its
  playlists, of those that pass its filters, and of XEPG channels, and its guide source. The API is
  off by default (``defaults["api"] = false``) and answers 423 then, which is reported as ``off``.
  Its other ``cmd`` values (``update.m3u``, ``update.hdhr``, ``update.xmltv``, ``update.xepg``)
  download playlists and guides, so the rule pins the body to ``status``. With "authentication for
  the API" on, Threadfin wants a login first: an instance may have a user name and a password,
  and MCParr then sends ``{"cmd":"login",...}`` and the status command with the token, and no
  other command. The token is kept in memory for the call (each answer replaces it, and the last
  one, unused, stays valid in Threadfin for 60 minutes). A wrong login answers 200 with ``status``
  false and ``User authentication failed``, a user without the API right ``No authorization``,
  and a login while the API sign-in is off ``status`` true and no token
  (``API``, ``checkAuthorizationLevel``, ``createError``).

``Index`` and ``API`` call ``setGlobalDomain(r.Host)`` on each request, unless Threadfin's own
domain setting (``HttpThreadfinDomain``) is set. That is in memory, but a rebuild Threadfin starts
afterwards writes that host into its streaming URLs, its playlist file's guide address and its
image addresses (``createStreamingURL``, ``buildM3U`` in ``m3u.go``, ``buildXEPG`` in
``xepg.go``). So an instance must use the address the media server uses for Threadfin, or
Threadfin's domain setting must be set. An answer cannot show the problem: ``BaseURL`` always
names the host the request named, unless the domain setting is set, and MCParr cannot tell which
host the media server uses.
When Threadfin's source is not XEPG it also logs a line (``setGlobalDomain``) on each request.

``streams.xepg`` is counted only by ``cleanupXEPG``, which runs only when the guide source is
``XEPG``; the default source is ``PMS`` (``defaults["epgSource"]``), where the media server's
lineup is the filtered streams (``getLineup``). So the count is returned only for XEPG.

Not on the list: ``GET /lineup.json`` (it writes Threadfin's streaming-URL cache file), ``/m3u/``
and ``/xmltv/`` (the generated playlist and guide, with every channel and its address),
``/stream/`` (it opens a stream), and ``/data/``, the web interface's socket: its
``getServerConfig`` answer holds the settings, with each playlist's source address, which can
carry an account's login. That answer alone holds the number of clients streaming now, so MCParr
cannot say how many tuners are in use, and no read gives the time of a playlist's or guide's last
update.

Returned: the version, the tuner setting, whether a rebuild is running, and from the API the
counts and the guide source, each parsed as a number or a word, and a finding from them.
``BaseURL``, ``LineupURL``, ``DeviceID`` and ``FriendlyName`` of ``/discover.json`` and
``url.dvr``, ``url.m3u`` and ``url.xepg`` of the API are never returned. No text of Threadfin's
reaches the model, so there is nothing to fence: an API answer that is not the expected one is
reported by a fixed word, never by its ``err`` text.
"""

from __future__ import annotations

import json
import re
from enum import StrEnum
from typing import Final

from pydantic import Field

from mcparr import reasons
from mcparr.config import KindSchema
from mcparr.kinds.base import Probe, ServiceKind, clean_version
from mcparr.kinds.common import (
    InstanceInput,
    as_dict,
    choose_instance,
    flag,
    get_json,
    whole,
)
from mcparr.kinds.servarr import NoOptions
from mcparr.outbound.client import (
    LoginPaused,
    LoginWithheld,
    Response,
    ServiceClient,
    ServiceError,
)
from mcparr.outbound.login import LoginAnswerUnexpected, LoginForm, LoginRejected
from mcparr.outbound.rules import BodyKind, RequestList, RequestRule
from mcparr.tools.registry import ToolContext, ToolError, ToolOutput, ToolSpec, UnexpectedAnswer

KIND: Final = "threadfin"

# ``System.AppName``: ``DeviceAuth`` in ``/discover.json``, which another HDHomeRun emulator (xTeVe
# says ``xteve``) or a real tuner does not send.
APP_NAME: Final = "threadfin"
# ``httpStatusError(w, r, 423)`` when ``Settings.API`` is false.
API_OFF: Final = 423
# Threadfin never answers these on /api/, so they come from something in front of it.
IN_FRONT: Final = frozenset({401, 403})
UNEXPECTED_LOGIN: Final = "unexpected login answer"
SOURCES: Final = frozenset({"PMS", "XEPG"})
# More than any playlist has: Threadfin's own counts are lengths of lists in memory.
MAX_COUNT: Final = 10_000_000


SCHEMA: Final = KindSchema(
    name=KIND,
    credential_parts=frozenset({"username", "password"}),
    required_parts=frozenset(),
    options=NoOptions,
    together_parts=frozenset({"username", "password"}),
)

# What the instance form shows under the URL: Threadfin keeps the host of each request.
URL_NOTE: Final = (
    "Use the address your media server uses for Threadfin. Threadfin writes the host it is asked "
    "at into the stream, guide and image addresses it builds next, unless its own domain setting "
    "is set"
)

REQUESTS: Final = RequestList(
    kind=KIND,
    rules=(
        RequestRule("discover", "GET", "/discover.json"),
        RequestRule("lineup_status", "GET", "/lineup_status.json"),
        # The only two commands that are ever sent to /api/. ``cmd`` is pinned in each, and the
        # login's two credential keys and the status's token are the only keys that are free.
        RequestRule(
            "login",
            "POST",
            "/api/",
            body=BodyKind.JSON,
            fixed_body={"cmd": "login"},
            free_body=frozenset({"username", "password"}),
        ),
        RequestRule(
            "api_status",
            "POST",
            "/api/",
            body=BodyKind.JSON,
            fixed_body={"cmd": "status"},
            free_body=frozenset({"token"}),
        ),
    ),
)

# ``randomString`` in Threadfin's internal/authentication: 40 letters, digits, ``-`` and ``_``.
_TOKEN: Final = re.compile(r"[A-Za-z0-9_-]{8,128}")
# ``createError(010)`` and ``errors.New("No authorization")`` (``checkAuthorizationLevel``): the
# answer to a login is ``{"status":false,"err":...}`` with one of these, and the text is only
# compared, never shown.
_WRONG_LOGIN: Final = "User authentication failed"
_NO_RIGHT: Final = "No authorization"
WRONG_LOGIN_REASON: Final = "login rejected"
NO_RIGHT_REASON: Final = "login lacks the API right"


def _session(response: Response) -> str | None:
    """The token of a login's answer; None if there is none (Threadfin's API sign-in is off, and
    the login answers ``{"status":true}``); LoginRejected for a wrong user name or password, or
    for a user without the API right. LoginAnswerUnexpected for an answer that doesn't say the
    login was accepted, another refusal too: nothing is stored, and a stored rejection stays."""
    try:
        data = json.loads(response.content)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise LoginAnswerUnexpected from None
    if not isinstance(data, dict):
        raise LoginAnswerUnexpected
    if data.get("status") is False:
        error = data.get("err")
        if error == _WRONG_LOGIN:
            raise LoginRejected(WRONG_LOGIN_REASON)
        if error == _NO_RIGHT:
            raise LoginRejected(NO_RIGHT_REASON)
    if data.get("status") is not True:
        raise LoginAnswerUnexpected
    token = data.get("token")
    return token if isinstance(token, str) and _TOKEN.fullmatch(token) else None


LOGIN: Final = LoginForm(
    rule="login",
    fields=lambda c: {"username": c["username"], "password": c["password"]},
    session=_session,
    parts=frozenset({"username", "password"}),
    # After a login that ended in an HTTP error that is no rejection (a proxy's 401 or 403, a 502),
    # none is sent for this long, as for Nginx Proxy Manager, so a loop of calls is not a loop of
    # logins. A login Threadfin refuses is stored instead, and not sent again at all.
    backoff_seconds=60.0,
    # Threadfin never answers 401 on /api/ (a refusal is a 200 with status false), so a 401 is from
    # something in front of it, which did not judge the credential: not a rejection.
    rejected_statuses=frozenset(),
    rules=frozenset({"api_status"}),
    body_key="token",
)


def _count(value: object) -> int | None:
    number = whole(value)
    return number if number is not None and 0 <= number <= MAX_COUNT else None


def _source(value: object) -> str | None:
    """The guide source, if it is one of the two Threadfin has (``EpgSource``: PMS or XEPG)."""
    return value if isinstance(value, str) and value in SOURCES else None


def _tuner(data: dict[str, object], instance: str) -> tuple[str | None, int | None]:
    """The version and tuner count of a ``/discover.json`` answer, or ToolError if it is not
    Threadfin's."""
    if data.get("DeviceAuth") != APP_NAME:
        raise UnexpectedAnswer(f"{KIND} instance {instance!r}: the answer is not Threadfin's")
    return clean_version(data.get("FirmwareVersion")), _count(data.get("TunerCount"))


class Api(StrEnum):
    read = "read"
    off = "off"
    refused = "refused"
    refused_signed_in = "refused_signed_in"
    blocked = "blocked"
    sign_in_unexpected = "sign_in_unexpected"
    sign_in_rejected = "sign_in_rejected"
    no_api_right = "no_api_right"
    failed = "failed"


class Finding(StrEnum):
    """What the numbers show, from the first condition that holds, in this order."""

    rebuilding = "rebuilding"  # ScanInProgress is 1: the counts may be partial
    counts_unknown = "counts_unknown"  # the API was not read
    no_playlist_loaded = "no_playlist_loaded"  # streams.all is 0
    all_filtered_out = "all_filtered_out"  # streams in playlists, none passes the filters
    no_xepg_channel = "no_xepg_channel"  # source XEPG, streams pass, no channel enabled
    nothing_seen = "nothing_seen"


SENTENCES: Final[dict[Finding, str]] = {
    Finding.rebuilding: "Threadfin is rebuilding its channels now (or saving a mapping), so "
    "its counts can be partial: read again in a minute.",
    Finding.counts_unknown: "The counts, or an answer they depend on, are unknown (the API was "
    "not read, or Threadfin's answer could not be read), so nothing can be said about its "
    "playlists or channels from here.",
    Finding.no_playlist_loaded: "No stream is in any playlist: none has loaded, or its source "
    "sent none.",
    Finding.all_filtered_out: "Its playlists hold streams but none passes its filters (Threadfin "
    "wants a filter for more than 480 streams).",
    Finding.no_xepg_channel: "Its guide source is XEPG and streams pass its filters, but no "
    "channel is enabled, so the media server is given none.",
    Finding.nothing_seen: "Nothing wrong is seen in these counts. They do not show a playlist's "
    "age, the guide, a stream that fails to open, or who is watching.",
}


NOTES: Final[dict[Api, str]] = {
    Api.off: "its API is off: turn it on in Threadfin's settings to show the counts",
    Api.refused: "its API wanted a sign-in or did not answer as expected: add a Threadfin user "
    "with the API right to the instance's user name and password",
    Api.refused_signed_in: "its API refused the status command after the instance's sign-in was "
    "accepted: check that the user has the API right and that Threadfin's API settings are on",
    Api.blocked: "something in front of Threadfin (a proxy or a login page) refused the request; "
    "no credential was judged or stored",
    Api.sign_in_unexpected: "Threadfin's answer to the sign-in was not one it gives (something "
    "in front of it may have answered), or the last sign-in failed and none is sent for a "
    "minute; nothing was stored",
    Api.sign_in_rejected: "its user name or password was refused, and is not sent again until "
    "changed or retried from the instance's Test",
    Api.no_api_right: "the instance's Threadfin user lacks the API right",
    Api.failed: "its API answered with an error or a redirect (see api_http_status)",
}

# What Test says when the instance has a user name and the API sign-in did not work: one sentence
# each. An instance with no user name never touches the API, so Test cannot fail on it.
PROBLEMS: Final[dict[Api, str]] = {
    Api.off: "Threadfin answers, but its API is off, so the sign-in could not be tried: turn the "
    "API on in its settings, or remove the user name and password from the instance",
    Api.refused: "Threadfin answers, but its API did not give a status: check its API settings",
    Api.refused_signed_in: "Threadfin accepted the sign-in but its API refused the status "
    "command: check that the user has the API right and that its API settings are on",
    Api.blocked: "something in front of Threadfin (a proxy or a login page) refused the request "
    "to its API, so the sign-in was not judged",
    Api.sign_in_unexpected: "Threadfin's answer to the sign-in was not one it gives (something "
    "in front of it may have answered), or the last sign-in failed and none is sent for a "
    "minute: nothing was stored",
    Api.sign_in_rejected: "Threadfin refused the instance's user name or password: change them, "
    "or retry from Test once Threadfin accepts them; they are not sent again until then",
    Api.no_api_right: "Threadfin accepted the user name and password, but the user lacks the "
    "API right: give it that right in Threadfin",
    Api.failed: "Threadfin answers, but its API failed with an error or a redirect",
}
# The word Test logs for each problem (mcparr.reasons), by what was found, never by its text.
PROBLEM_REASONS: Final[dict[Api, str]] = {
    Api.off: reasons.REFUSED,
    Api.refused: reasons.REFUSED,
    Api.refused_signed_in: reasons.REFUSED,
    Api.blocked: reasons.REFUSED,
    Api.sign_in_unexpected: reasons.UNEXPECTED_ANSWER,
    Api.sign_in_rejected: reasons.REFUSED,
    Api.no_api_right: reasons.REFUSED,
    Api.failed: reasons.APP_ERROR,
}
NO_SIGN_IN_NEEDED: Final = (
    "Threadfin's API needs no sign-in (its API authentication is off), so the user name and "
    "password are not used"
)


class Status(ToolOutput):
    instance: str
    version: str | None
    tuner_setting: int | None = Field(
        description="Threadfin's global Tuner setting, how many streams it allows at once for a "
        "playlist with no buffer of its own. A playlist buffered by Threadfin, ffmpeg or vlc has "
        "its own limit, which is not shown"
    )
    rebuilding: bool | None = Field(
        description="Whether Threadfin is rebuilding its channel database from its playlists now; "
        "it is also true while it saves a channel mapping"
    )
    api: Api = Field(
        description="read: the counts below are Threadfin's; off: its API is off in its settings; "
        "refused: its API wanted a sign-in (add a user name and password to the instance), "
        "refused the command or did not answer in JSON; failed: its API answered with an error "
        "or a redirect (api_http_status says which); sign_in_rejected: its user name or "
        "password was refused, and MCParr will not send it again until it is changed or retried "
        "from the instance's Test; no_api_right: the user lacks Threadfin's API right; "
        "refused_signed_in: the sign-in was accepted but the status command was refused; "
        "blocked: something in front of Threadfin answered 401 or 403, which Threadfin never "
        "does on its API, so no credential was judged; sign_in_unexpected: the answer to the "
        "sign-in was not one Threadfin gives, or the last sign-in failed and none is sent for a "
        "minute"
    )
    api_http_status: int | None = Field(
        default=None,
        description="The HTTP status its API answered with, when api is failed; None otherwise",
    )
    playlist_streams: int | None = Field(
        description="Streams in all its playlists (None unless api is read). 0 means no playlist "
        "has loaded"
    )
    filtered_streams: int | None = Field(
        description="Of those, streams that pass its filters. Not viewers. With its guide source "
        "PMS (the default) these are what the media server is given"
    )
    guide_source: str | None = Field(description="Its guide source: PMS (the default) or XEPG")
    xepg_channels: int | None = Field(
        description="With guide source XEPG only: channels that are on and not hidden, which are "
        "what the media server is given. None for any other source, where "
        "Threadfin does not keep this count current"
    )
    finding: Finding = Field(
        description="What the numbers show: rebuilding, counts_unknown (the API was not read, or "
        "an answer could not be read: never read it as nothing wrong), no_playlist_loaded, "
        "all_filtered_out, no_xepg_channel or nothing_seen"
    )

    def text(self) -> str:
        parts = [f"{KIND} {self.instance}: tuner {self.version or 'version unknown'}"]
        if self.tuner_setting is not None:
            parts.append(f"Tuner setting {self.tuner_setting} (a buffered playlist has its own)")
        line = ", ".join(parts)
        if self.api is Api.read:
            if self.guide_source == "XEPG":
                given = f"the {_shown(self.xepg_channels)} XEPG channels enabled"
            elif self.guide_source == "PMS":
                given = f"the {_shown(self.filtered_streams)} filtered streams"
            else:
                given = "an unknown number of channels"
            line += (
                f"; {_shown(self.playlist_streams)} streams in its playlists, "
                f"{_shown(self.filtered_streams)} after its filters, guide source "
                f"{self.guide_source or 'unknown'}: the media server is given {given}"
            )
        else:
            note = NOTES[self.api]
            if self.api is Api.failed and self.api_http_status is not None:
                note = f"{note[:-1]}, HTTP {self.api_http_status})"
            line += f"; stream counts unavailable: {note}"
        return f"{line}. {SENTENCES[self.finding]}"


def _shown(count: int | None) -> str:
    return "unknown" if count is None else str(count)


def _finding(
    rebuilding: bool | None,
    api: Api,
    streams: int | None,
    filtered: int | None,
    source: str | None,
    xepg: int | None,
) -> Finding:
    if rebuilding:
        return Finding.rebuilding
    # Anything that could not be read is unknown, never "nothing wrong".
    if (
        rebuilding is None
        or api is not Api.read
        or streams is None
        or filtered is None
        or source is None
        or (source == "XEPG" and xepg is None)
    ):
        return Finding.counts_unknown
    if streams == 0:
        return Finding.no_playlist_loaded
    if filtered == 0:
        return Finding.all_filtered_out
    if source == "XEPG" and xepg == 0:
        return Finding.no_xepg_channel
    return Finding.nothing_seen


async def _api(client: ServiceClient) -> tuple[Api, dict[str, object], int | None]:
    """The status answer of Threadfin's API, or why there is none, and the HTTP status of a
    failure. A 423 is how Threadfin says its API is off: expected, not a failure. Any other
    status (a redirect, a 404, a 500) leaves the tuner's data intact."""
    try:
        data = as_dict(await get_json(client, "api_status"), KIND, client.instance)
    except LoginWithheld:
        return Api.sign_in_rejected, {}, None
    except LoginPaused:
        return Api.sign_in_unexpected, {}, None
    except ServiceError as error:
        if error.status == API_OFF:
            return Api.off, {}, None
        if error.status in IN_FRONT:
            return Api.blocked, {}, None
        if error.reason == UNEXPECTED_LOGIN:
            return Api.sign_in_unexpected, {}, None
        if error.reason == WRONG_LOGIN_REASON:
            return Api.sign_in_rejected, {}, None
        if error.reason == NO_RIGHT_REASON:
            return Api.no_api_right, {}, None
        if error.status is not None:
            return Api.failed, {}, error.status
        raise
    except ToolError:
        return _refused(client), {}, None
    if flag(data.get("status")) is not True or "version.threadfin" not in data:
        return _refused(client), {}, None
    return Api.read, data, None


def _refused(client: ServiceClient) -> Api:
    """Refused, and whether the instance's sign-in had been accepted by then."""
    return Api.refused_signed_in if client.signed_in else Api.refused


async def probe(client: ServiceClient) -> Probe:
    """Test and ``stack_health``: the tuner's answer, and, if the instance has a user name, the
    API sign-in too, so a rejected one can be retried from Test. With no user name the API is
    not touched, whether it is on or off."""
    data = as_dict(await get_json(client, "discover"), KIND, client.instance)
    version, _ = _tuner(data, client.instance)
    if not client.can_sign_in:
        return Probe(version=version)
    api, _, _ = await _api(client)
    if api is not Api.read:
        return Probe(version=version, problem=PROBLEMS[api], reason=PROBLEM_REASONS[api])
    return Probe(version=version, note=None if client.holds_token else NO_SIGN_IN_NEEDED)


async def status(context: ToolContext, arguments: InstanceInput) -> Status:
    instance = choose_instance(context, KIND, arguments.instance)
    client = context.client(instance)
    try:
        tuner = as_dict(await get_json(client, "discover"), KIND, instance)
        lineup = as_dict(await get_json(client, "lineup_status"), KIND, instance)
        api, counts, http_status = await _api(client)
    finally:
        await client.aclose()
    version, tuner_setting = _tuner(tuner, instance)
    scanning = whole(lineup.get("ScanInProgress"))
    rebuilding = scanning == 1 if scanning in (0, 1) else None
    # Threadfin leaves a count of 0 out of its answer (``omitempty``), so a count that is not
    # there is 0.
    read = api is Api.read
    streams = _count(counts.get("streams.all", 0)) if read else None
    filtered = _count(counts.get("streams.active", 0)) if read else None
    if streams is not None and filtered is not None and filtered > streams:
        filtered = None  # more pass the filters than there are: the answer is not to be trusted
    source = _source(counts.get("epg.source")) if read else None
    xepg = _count(counts.get("streams.xepg", 0)) if read and source == "XEPG" else None
    return Status(
        instance=instance,
        version=version,
        tuner_setting=tuner_setting,
        rebuilding=rebuilding,
        api=api,
        api_http_status=http_status,
        playlist_streams=streams,
        filtered_streams=filtered,
        guide_source=source,
        xepg_channels=xepg,
        finding=_finding(rebuilding, api, streams, filtered, source, xepg),
    )


TOOLS: Final = (
    ToolSpec(
        name="threadfin_status",
        title="Threadfin status",
        description=(
            "Threadfin, the live TV proxy between IPTV playlists and the media server: its "
            "version, its global Tuner setting (a playlist with its own buffer has its own limit), "
            "whether it is rebuilding its channels now, and, if its API is on in its settings, "
            "how many streams its playlists hold, how many pass its filters, its guide source and, "
            "for XEPG, how many channels are enabled. A finding says what the numbers show: no "
            "playlist loaded, all filtered out, no XEPG channel, a rebuild running, or nothing "
            "wrong seen; with its API off or refused the counts are unknown, not fine (if its API "
            "wants a sign-in, the instance needs a Threadfin user name and password). It does "
            "not show who is watching, how many tuners are in use, a playlist's or the guide's "
            "age, or a stream that fails to open. Each request makes Threadfin keep the Host it "
            "was sent, and a rebuild it starts later writes that into its stream, guide and image "
            "addresses. When live TV fails, pair it with plex_sessions or tautulli_activity (what "
            "the media server is streaming now), docker_containers (whether Threadfin's container "
            "is up or restarting) and docker_logs (its log, if "
            "its container is listed in the Docker instance). No playlist or guide is fetched and "
            "no address is returned."
        ),
        service=KIND,
        input_model=InstanceInput,
        output_model=Status,
        run=status,
        requests=("discover", "lineup_status", "api_status"),
    ),
)

THREADFIN: Final = ServiceKind(
    schema=SCHEMA,
    request_list=REQUESTS,
    probe=probe,
    probe_requests=("discover", "api_status"),
    tools=TOOLS,
    login=LOGIN,
)

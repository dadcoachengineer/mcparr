"""The tier of the caller of a request: how far it may go (:class:`~mcparr.writes.classes.Tier`).

:func:`caller_tier` is the one place that says it. It reads the tokens in force at the time of the
call, so a tier lowered, or a token revoked, expired or replaced, counts at once, whatever the
client's session was begun with. Whatever cannot be told is ``read``, which allows no action: a
call over stdio, a request the HTTP layer did not let in, a token that is not on the list.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Final

from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from starlette.requests import HTTPConnection

from mcparr.tokens import TokenSet
from mcparr.writes.classes import Tier

# Where the HTTP layer puts a :class:`LiveTokens` in a request's scope.
LIVE_TOKENS_KEY: Final = "mcparr.live_tokens"


@dataclass(frozen=True)
class LiveTokens:
    """The tokens in force and the time, both as of when they are asked for."""

    tokens: Callable[[], TokenSet]
    clock: Callable[[], float]


def caller_tier(request: object) -> Tier:
    """The tier of the token ``request`` (an MCP call's HTTP request, or None) came with, as the
    token is now."""
    if not isinstance(request, HTTPConnection):
        return Tier.READ
    user = request.scope.get("user")
    live = request.scope.get(LIVE_TOKENS_KEY)
    if not isinstance(user, AuthenticatedUser) or not isinstance(live, LiveTokens):
        return Tier.READ
    principal = user.access_token.client_id
    token = next((t for t in live.tokens().tokens if t.principal == principal), None)
    if token is None or token.expired(live.clock()):
        return Tier.READ
    return token.tier

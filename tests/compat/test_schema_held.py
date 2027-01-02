"""A client that listed the tools of 0.9.0 and has not listed them again holds that release's
output schemas, and its SDK validates each answer against them."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import anyio
import pytest
import yaml
from mcp import ClientSession, types

from compat.folders import unpack
from compat.releases import Release, Sonarr, message, this_release
from compat.steps import set_level

OLD = "0.9.0"


def validate(schema: dict[str, Any], result: dict[str, Any]) -> None:
    """``result`` of stack_health as the SDK's client checks it where it holds ``schema``."""

    async def check() -> None:
        send, receive = anyio.create_memory_object_stream[Any](1)
        async with send, receive:
            session = ClientSession(receive, send)
            # What listing the tools keeps.
            session._tool_output_schemas["stack_health"] = schema
            answer = types.CallToolResult.model_validate(result, by_name=False)
            await session.validate_tool_result("stack_health", answer)

    anyio.run(check)


def test_0_9_0s_schema_takes_the_answer_that_says_a_search_needs_a_higher_level(
    tmp_path: Path, sonarr: Sonarr, older: Callable[[str], Release]
) -> None:
    folder = unpack(OLD, tmp_path / "data", sonarr.port)
    name, token = next((n, v) for n, v in folder.tokens.items() if n != "default")
    with older(OLD).serve(folder.path) as server:
        listed = message(server.wire(token, "modern")[1])["result"]["tools"]
    held = next(tool["outputSchema"] for tool in listed if tool["name"] == "stack_health")

    config = yaml.safe_load((folder.path / "config.yaml").read_text())
    config["writes"] = {
        "enabled": True,
        "instances": {"sonarr-main": {"indexer": True, "actions": {"sonarr_search_episode": True}}},
    }
    (folder.path / "config.yaml").write_text(yaml.safe_dump(config))
    with this_release().serve(folder.path) as server:
        server.login(folder.password)
        set_level(server, name, "local")
        result = server.call(token, "stack_health")

    structured = result["structuredContent"]
    assert structured["changes_withheld"] == "token_level"
    assert "Searching or approving needs a token at Read, write and search." in structured["notes"]
    validate(held, result)
    # The check is a real one: a value that 0.9.0 does not know is refused.
    unknown = {**result, "structuredContent": {**structured, "changes_withheld": "search_level"}}
    with pytest.raises(RuntimeError, match="Invalid structured content"):
        validate(held, unknown)

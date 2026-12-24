"""A tool's memory of what it read from an instance, in MCParr's database (#118)."""

from __future__ import annotations

import functools
import json
from collections.abc import Collection, Mapping

import anyio

from mcparr.db import Database, DatabaseError
from mcparr.tools.registry import (
    MAX_MEMORY_KEY,
    MAX_MEMORY_ROWS,
    MAX_MEMORY_VALUE,
    TooLarge,
    ToolError,
    ToolMemory,
)


class DatabaseMemory(ToolMemory):
    """The :class:`~mcparr.tools.registry.ToolMemory` of one instance of a kind."""

    def __init__(self, db: Database, kind: str, instance: str) -> None:
        self._db = db
        self._kind = kind
        self._instance = instance

    async def read(self, prefix: str) -> dict[str, object]:
        try:
            # Read and decoded off the event loop: an instance may keep many values.
            return await anyio.to_thread.run_sync(self._decoded, prefix)
        except DatabaseError as error:
            raise ToolError(f"MCParr's database could not be read: {error}") from None

    def _decoded(self, prefix: str) -> dict[str, object]:
        values: dict[str, object] = {}
        for key, text in self._db.memory_read(self._kind, self._instance, prefix).items():
            try:
                values[key] = json.loads(text)
            except (ValueError, RecursionError):
                continue
        return values

    async def write(self, items: Mapping[str, object]) -> None:
        encoded: dict[str, str] = {}
        for key, value in items.items():
            try:
                text = json.dumps(value, separators=(",", ":"), allow_nan=False)
            except (TypeError, ValueError, RecursionError) as error:
                raise ToolError("a value to keep is not JSON") from error
            if not 0 < len(key) <= MAX_MEMORY_KEY or len(text.encode()) > MAX_MEMORY_VALUE:
                raise TooLarge("a value to keep is too large")
            encoded[key] = text
        if not encoded:
            return
        write = functools.partial(
            self._db.memory_write, self._kind, self._instance, encoded, max_rows=MAX_MEMORY_ROWS
        )
        try:
            kept = await anyio.to_thread.run_sync(write)
        except DatabaseError as error:
            raise ToolError(f"MCParr's database could not be written: {error}") from None
        if not kept:
            raise TooLarge(f"{self._instance}: MCParr keeps no more for this instance")

    async def forget(self, keys: Collection[str]) -> None:
        if not keys:
            return
        forget = functools.partial(self._db.memory_forget, self._kind, self._instance, list(keys))
        try:
            await anyio.to_thread.run_sync(forget)
        except DatabaseError as error:
            raise ToolError(f"MCParr's database could not be written: {error}") from None

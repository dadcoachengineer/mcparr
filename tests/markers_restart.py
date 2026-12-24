"""One run of a server process, for the tests of numbers that go on after a restart (#420): it opens
the data directory, serves one call over HTTP with the texts it is given, prints what the client
got as JSON and, with ``crash``, ends at once as a killed process does, with no clean-up."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

import anyio
import markers_service as ms


async def main(data_dir: Path, texts: list[str], mode: str) -> None:
    service = ms.make(data_dir)
    result = await ms.call(service, ms.Case(texts=texts, max_length=400))
    sys.stdout.write(
        json.dumps(result.structured_content["items"] if result.structured_content else [])
    )
    sys.stdout.write("\n")
    sys.stdout.flush()
    if mode == "crash":
        os._exit(9)


if __name__ == "__main__":
    folder = Path(sys.argv[1] if sys.argv[1] != "-" else tempfile.mkdtemp())
    anyio.run(main, folder, json.loads(sys.argv[2]), sys.argv[3])

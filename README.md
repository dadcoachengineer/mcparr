# MCParr

An MCP server that lets an AI assistant read the state of a self-hosted media stack: the arr apps, the
download client and its helpers, request and media servers, transcoding, and the book apps. It reads; it
never acts.

**MCParr reads only state the apps have already stored.** No tool makes an app search an indexer, contact
a tracker, refresh metadata, test a connection, scan a library or change a download. That makes it safe
for users of private trackers, where an automated search or a stalled torrent has consequences for the
account.

> **Status: pre-alpha.** Nothing is usable yet. The specification is [`docs/PRD.md`](docs/PRD.md); the
> build follows its section 11.

## Hard rules

MCParr's seven hard rules (R1-R7: stored state only, no writes, no passthrough, no secrets out, untrusted
text is data, fail closed, and no reconfiguration by the assistant) are in
[`docs/PRD.md`, section 6](docs/PRD.md#6-hard-rules). Each is proven by a test.

## Services

The per-service table (the endpoints each tool reads, the least-privileged credential the app accepts,
and what is never returned) is filled in as each service is built.

| Service | Endpoints read | Least-privileged credential | Never returned |
|---|---|---|---|

## Development

```sh
uv sync
uv run ruff check . && uv run ruff format --check .
uv run mypy
uv run pytest
uv run python scripts/check_hygiene.py
```

Contributors and AI agents follow [`AGENTS.md`](AGENTS.md).

## Security

See [`SECURITY.md`](SECURITY.md).

## License

MIT, see [`LICENSE`](LICENSE). Third-party notices are in [`THIRD_PARTY_NOTICES`](THIRD_PARTY_NOTICES).

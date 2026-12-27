## Summary

-

## Test plan

- [ ] `uv run ruff check . && uv run ruff format --check .`
- [ ] `uv run mypy`
- [ ] `uv run pytest`
- [ ] `uv run python scripts/check_hygiene.py`
- [ ] The diff holds nothing from a real installation (addresses, hostnames, names, keys)
- [ ] No new request that searches an indexer, contacts a tracker or writes to a service, except an action in `src/mcparr/writes/shipped.py` (PRD R1, R2)
- [ ] Each new field is rated for privacy and prompt injection (AGENTS.md, Sensitive fields)

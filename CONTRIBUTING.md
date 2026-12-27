# Contributing to MCParr

Thank you for helping. MCParr reads the state of people's media stacks, some of them on private
trackers, so a few rules matter more here than in most projects. They are in
[`AGENTS.md`](AGENTS.md), written for AI agents and followed by everyone who contributes; the
product contract is [`docs/PRD.md`](docs/PRD.md). This file is the short version.

## Before you start

- **Questions** go to [Discussions](https://github.com/dadcoachengineer/mcparr/discussions);
  [`SUPPORT.md`](SUPPORT.md) says where everything else goes. Everyone taking part follows the
  [code of conduct](CODE_OF_CONDUCT.md).
- **Found a vulnerability?** Report it privately, as [`SECURITY.md`](SECURITY.md) says, not in an
  issue.
- **A bug** starts with an issue, using the bug form. A pull request that fixes it names the issue.
- **A new service, or a new tool** for one, starts with the new-service form, so the requests it
  would send can be agreed before any code: each must be one the app's documentation or source
  confirms, and never a search, a test or anything that makes the app contact an indexer or a
  tracker (PRD rule R1). A new tool only reads. A new change (PRD rule R2) starts with an issue.
- **Testing a release?** See the [beta tester guide](docs/beta-testing.md).

## The rules that matter most

- **No requests to trackers or indexers,** directly or by making another app send one: no indexer
  search or test in Prowlarr, no filter or indexer test in autobrr, no search command in Sonarr or
  Radarr.
- **Fixtures only.** Tests and scripts run against hand-built or recorded fixtures. None calls a
  live service.
- **Nothing from your own installation** goes into the repository, an issue or a pull request: no
  real addresses, hostnames, container names, tracker names, account names, keys or tokens. Fixtures
  use obviously fake values (`fake-api-key-0000`) and documentation addresses (`192.0.2.0/24`,
  `198.51.100.0/24`, `203.0.113.0/24`, `2001:db8::/32`, `*.example`). `scripts/check_hygiene.py`
  fails CI on a private-range address.
- **Licenses.** MCParr is MIT. Nothing from GPL or AGPL projects, including the Servarr apps: not
  code, CSS, icons or artwork; such projects are a source of ideas only. Permissively licensed code
  may be reused, with its notice added to [`THIRD_PARTY_NOTICES`](THIRD_PARTY_NOTICES).
- **Sensitive fields.** Each field an adapter returns is rated for privacy and for prompt
  injection, and the rating sets whether it is masked, shown or fenced. See
  [`AGENTS.md`](AGENTS.md#sensitive-fields).
- **Grounding.** A service's endpoint, field or credential scope is confirmed from that app's
  documentation or source and cited in the per-service table in
  [`docs/services.md`](docs/services.md). If it cannot be confirmed, say so there.

## Building and testing

Python 3.12 or later, with [uv](https://docs.astral.sh/uv/); Node.js for the web interface.

```sh
uv sync
uv run ruff check . && uv run ruff format --check .
uv run mypy
uv run pytest
uv run python scripts/check_hygiene.py
```

```sh
cd ui
npm ci
npm run build
npx playwright install chromium      # once
npm run test:e2e
```

The interface is a React and TypeScript (strict) app in `ui/`, built with Vite into
`src/mcparr/web/static/`, which ships inside the package and is not committed. `npm run dev` serves
it with hot reload and sends `/api` to a server on port 9797. Start that server with
`MCPARR_ALLOWED_ORIGINS=http://localhost:5173`, so the dev page passes the Origin allowlist.

`scripts/gate.sh` runs all of the above, as CI does (see
[Scripts for contributors](#scripts-for-contributors)).

`uv run pytest` runs the whole suite in one process. CI runs it in two parts: `uv run pytest -n 4
-m "not timing"` in four processes, so a test must not share a port, a file, an environment variable
or a module's state with another, and then `uv run pytest -m timing --no-cov` in one. A test that
asserts how long a call takes (linear in the length of the text, under N seconds) is marked
`@pytest.mark.timing`. It runs without coverage, whose tracer slows some code far more than other
code, so what it proves needs a test of its own as well.

Every behaviour has a test that checks the behaviour, not the implementation, and coverage stays at
or above the floor in `pyproject.toml`. Each of the PRD's hard rules (R1 to R7) has a test that
proves it; a change that weakens one is a change to the PRD, made on purpose.

## Scripts for contributors

Four scripts in `scripts/`, in the order you need them. None calls a live service, and none commits
or pushes.

1. **`scripts/sync_counts.py`** sets the number of apps and tools that `README.md` and
   `site/index.html` state, from the registry. Run `uv run python scripts/sync_counts.py` after you
   add an app or a tool. With `--check` it changes nothing and exits 1 if a count is wrong, which
   is what `tests/test_docs_counts.py` checks, from the same list of places.
2. **`scripts/gate.sh`** is the whole check before a pull request is ready, the steps CI runs:
   lint, format, types, hygiene, the tests with the coverage floor, then the timing tests alone.
   Run it from any folder of the repository. `-j N` sets the processes of the parallel test run
   (default 4), and `--ui` adds the build and the browser tests of `ui/`, which use port 9799, so
   run one at a time. The whole output goes to `gate-logs/` (not committed), the messages of a
   failure are printed, and the last line is `GATE OK <commit>` (with `+changes` if the tree is not
   committed) or `GATE FAILED`, with exit code 1. A test fails when CI runs a step the gate lacks.
3. **`scripts/settle_merge.py`** helps when merging `main` into your branch stops with conflicts.
   Run it during the merge. It settles only what is certain in Markdown files: both sides added
   `CHANGELOG.md` entries, list items or table rows, each side changed a different table row, a
   reworded entry that the other side moved, and exactly one `## Unreleased` heading. It prints
   `settled` or `left` for each file, writes a file only when all of it is settled, never takes one
   side silently and never stages or commits. `--dry-run` shows what it would do. Plain conflict
   markers work too: it reads the base from git's index. Settle what it leaves by hand, and read
   `git diff` before you `git add`.
4. **`scripts/compare_changes.py OLD_HEAD NEW_HEAD [NEW_BASE]`** is for a reviewer. After the
   author merged a newer base (`origin/main` unless you name another), it walks each merge since
   the head that was reviewed. It shows what `git show --remerge-diff` finds in it (what the merge
   changed beyond git's own result, which includes the work of a merge driver in `.gitattributes`),
   and lists any commit the merge brought in that is not in the base. It prints `SAME` and exits 0
   when every commit since is a merge with nothing of either kind. Anything else is shown with
   `DIFFERENT`. A rebase, a git older than 2.36, or a base that is the branch itself (the head, a
   commit since the reviewed head, or one that holds it) gives `CANNOT JUDGE`; both exit 1. `SAME`
   is only as good as the base: for one other than `origin/main` the answer says which commit it
   measured against. A merge that changes what code means while its lines stay as they were is not
   seen. Git runs without your own configuration.

## Tools for changes to masking

Two more, for a change to how text is masked (`AGENTS.md` says when). Both run by hand and none is
a gate.

- **Hypothesis** (a development dependency, MPL-2.0, so nothing of it is in the package) makes
  up texts and shrinks a failure to a short one. `uv run pytest tests/safety/test_hyp_*.py` runs
  a fixed number of examples that are the same on every run (`derandomize`) and takes about 20
  seconds. For a long run by hand:
  `MCPARR_HYPOTHESIS_EXAMPLES=100000 nice uv run pytest tests/safety/test_hyp_*.py --no-cov`,
  and add `MCPARR_HYPOTHESIS_RANDOM=1` to draw other texts each time.
  The tests plant fake secrets that MCParr holds (`test_hyp_held`, `test_hyp_base64`), secrets
  that only a key's name or a shape can tell (`test_hyp_unheld`), links and logins
  (`test_hyp_links`), and compare the masker with `redact()` (`test_hyp_masker`). A pass means
  that no text of the kinds in `tests/safety/hyp_gen.py` and `hyp_unheld.py` showed a planted
  secret, not that none can: each strategy says what it does not make.
- **`scripts/break_changed_lines.py`** breaks, one at a time, each place on the lines your
  branch changes in `src/` (comparisons, `and` and `or`, numbers, `return`, a dropped call, a
  branch taken or never, and parts of a regular expression). It runs the suite once under
  coverage to learn which tests run each line (`--tests` names fewer files), runs only those
  for each break, and lists each break that all of them passed. It works in a copy and writes
  nothing in your tree. A listed break is a test you may lack, or a break that changes nothing
  (read each). An empty list does not show that the lines are right.

## Pull requests

- Work on a branch (`feat/...`, `fix/issue-N-...`, `docs/...`, `test/...`); keep each pull request
  to one change, small enough to review in one pass.
- The title is under 70 characters. The body has a `## Summary` and a `## Test plan` (the template
  sets them out).
- Add a line to the `## Unreleased` section of [`CHANGELOG.md`](CHANGELOG.md) for anything a user
  would notice.
- Before you push, read your diff for anything from your own installation.
- Every pull request gets an adversarial review before it is merged; see
  [`AGENTS.md`](AGENTS.md#review-and-merge-policy).

## Releases

A release is a pull request that sets `version` in `pyproject.toml` (then `uv lock`) and adds the
version's notes to `CHANGELOG.md`, and, once it is merged, a tag `vMAJOR.MINOR.PATCH` on that commit
of `main`. The Release workflow refuses a tag that is not on `main`, does not match the version,
has no notes or whose commit has no successful CI run on `main` (`scripts/release_ci_check.sh`).
Wait for CI on `main` to succeed before you tag, and tag the commit that CI actually ran on. If the
workflow refuses a tag for lack of CI, re-run CI if it was cancelled, then re-run the failed Release
run. A tag cannot be moved once a tag ruleset protects `v*`. The workflow then publishes, in order:

1. **The image.** It builds and smoke-tests the image and checks the version it reports, then builds
   both platforms, pushes them, smoke-tests the pushed image again by its digest and attests it
   (`scripts/release_image.sh`). The job runs in the `release` environment. The smoke test of the
   pushed image covers the runner's platform. If it fails, the tags are already pushed but nothing
   is attested, and PyPI and the GitHub Release do not run. Point `:latest` and `:MAJOR.MINOR` back
   at the previous release's digest with `docker buildx imagetools create -t IMAGE:latest
   IMAGE@sha256:PREVIOUS` (and the same for `:MAJOR.MINOR`).
2. **PyPI.** It builds the sdist and the wheel (`scripts/release_dists.sh`), installs each, checks
   that each serves the interface, then attests them and uploads them to PyPI by trusted publishing,
   from the `pypi` environment.
3. **The GitHub Release,** with the notes (`scripts/release_notes.sh`) and the two files.

A pull request that changes the release's build runs every build and check without publishing, as
the scripts do on a machine with Docker, uv and Node.js.

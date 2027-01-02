# Agent instructions

Rules for any AI agent that works in this repository. `docs/PRD.md` is the product contract; this file is
how work on it is done. Each fact is stated once, in the place a reader would look for it: link to it
rather than repeating it.

## Hard rules

- **No requests to private trackers or indexers.** Never send a request to a tracker or an indexer, directly
  or by making another app do it: no indexer search or test in Prowlarr, no filter or indexer test in
  autobrr, no search command in Sonarr or Radarr. This is why PRD rule R1 exists. One exception: on the
  project's test server, a search in Sonarr, Radarr or Lidarr may be run once that app has been read to
  have 0 indexers and 0 import lists. Never on any other installation.
- **Confirmation.** A deletion or a change of more than one item is confirmed by a person. Only an action
  marked `at_once` may run without a question; adding one is a PRD change. Words to the assistant must
  never lead to two confirmations of one change.
- **Fixtures only.** Build and test against hand-built or recorded fixtures. No test, script or CI job
  calls a live service.
- **Torrents.** Never remove, change or mark as failed any torrent or download, anywhere.
- **Credentials.** Never type, print or commit a key, token, password or cookie. Fixtures use values that
  are obviously fake (`fake-api-key-0000`, `user@example.com`), and addresses from the documentation
  ranges: `192.0.2.0/24`, `198.51.100.0/24`, `203.0.113.0/24` (RFC 5737) and `2001:db8::/32`
  (RFC 3849). `scripts/check_hygiene.py` fails CI on any private-range address.
- **Public repository.** Nothing from anyone's own installation goes in: no real addresses, hostnames,
  container or host names, tracker names, account names, emails or personal details. Before every push,
  check the diff for them.
- **The PRD's hard rules (R1-R7)** each need a test that proves them. A change that weakens one is a
  change to `docs/PRD.md`, made on purpose and reviewed as such.

## Licenses

- MCParr is MIT. Code from another MIT (or similarly permissive) project may be reused only after reading
  it, with its copyright and license notice listed in `THIRD_PARTY_NOTICES`.
- Nothing from GPL or AGPL projects: not code, CSS, icons, artwork or logos. Such projects are a source of
  ideas only. The Servarr apps (Sonarr, Radarr, Prowlarr) are GPL-3.0: the web interface recreates their
  conventions in MCParr's own code.
- Every icon set or other asset that ships is permissively licensed and listed in `THIRD_PARTY_NOTICES`.

## Grounding

A service's endpoint, field or credential scope is confirmed from that app's documentation or source, and
cited in the per-service table in `docs/services.md`. If it cannot be confirmed, say so there; do not guess.

## Sensitive fields

Every field an adapter returns is rated on two things before it ships, in the new-service issue
and in the adapter's PR:

- **Privacy:** how much the field tells the model about the person or their installation. In
  three tiers:
  - **Credentials:** keys, tokens, passwords, cookies, passkeys.
  - **Identifying:** emails; accounts and nicks at outside services, such as a tracker or an IRC
    network; login names; IP addresses and hostnames; the name a player reports for its device
    (`device`, `device_name`), which is often what a person called it ("Anna's phone") or, if
    nobody did, a model or a browser.
  - **Descriptive:** file paths; tracker, indexer and channel names; the display names of a media
    server's own users, which say who is watching.
- **Prompt injection:** whether someone other than the operator can write the text, such as a
  release name, an indexer comment, or an error a remote server sent.

A tracker's host, which a torrent's tracker field shows, counts as a tracker name (descriptive),
not as a hostname (identifying): it is shown. A passkey in the tracker's URL is a credential.

A device's name is identifying, and so is masked by default, but it is an ordinary word as often as
a name (a browser reports "Chrome", a TV app "TV"): it is hidden in its own field alone
(`device_text()` in `kinds/common.py`) and not declared for the whole result as a person's name is,
so the same word in a platform, an app or a title stays readable.

The ratings set the handling:

- A credential is never returned and is masked wherever it appears. No setting can show it (R4).
- An identifying field is masked by default.
- A descriptive field that troubleshooting needs is shown by default.
- Text someone other than the operator can write is fenced as untrusted (R5), whatever its privacy
  rating, and capped in length.
- A field that answers no question the tool is for is not returned at all.

Each masked kind of field is a category the operator can switch per service in the web interface
(`masking:` in `config.yaml`), and these ratings set its default. A credential can never be shown
(PRD rule R4). A setting reaches the results and errors a tool returns to the assistant, and not
Activity, the application log or the log export: `_for_assistant` and `_for_record` in
`service.py` are the two ways text is masked, and only the first reads a setting. Showing a kind
writes back only the runs the default hid as that kind (`safety/shown.py`); a password before a
shown address, and any run beside a held value, stays hidden.

Every kind's text goes through the shared masker (`src/mcparr/safety/masker.py`): `text()` and
`message()` (and `device_text()`, for a device's name) in `kinds/common.py` are its path, with nothing to switch on for a new kind. A kind
writes no masking code of its own (`tests/test_kinds_use_the_masker.py` is a tripwire for a direct
call of the redactor or the fence, also under another name; a helper that returns raw text, an
f-string or `ToolError(str(error))` it does not see, so review does). `text_keeping()` in
`kinds/common.py` lets a run of digits and dots that a field's own form tells from an address (an
image's four-number tag) show, and only Docker's image field may call it. For each
call a kind declares every sensitive value it read, also from fields it drops (a URL it never
returns), as a `Literal` with its category (a URL's password is `credential`), and passes them to
`text()` as `declared`, so each value is masked in every free-text field of the call. A URL is
read by the shared reader, `src/mcparr/safety/urls.py`, not by an adapter's own code; a tracker's
URL is read with its passkeys (qBittorrent: every path segment and parameter value of 16 or more
characters, or of 8 or more with a letter and a digit). Declare values, not patterns. The
masker finds each value, and each held credential, in the encodings migration bar 2 names (#333):
any case, percent-encoding in UTF-8 or Latin-1, JSON string escapes, HTML character references
(decimal, hex, zero-padded, named), and the value split by invisible or default-ignorable
characters. A form outside that list may be missed. A URL is read for more than its credentials where a
setting governs what it holds: `url_literals(url, users=True, hosts=True)` declares its user name
(3 characters or more) as a `user_name` and each host it may have as an `address`, and
`host_literals` does so for a host label. Uptime Kuma declares both for each monitor's URL and host label, qBittorrent the user
name of each tracker URL. A host that is one plain word (`plex`, `nas`) is not declared, since it
is what a service goes by and every name that holds it would be hidden; nor is an address the
shape passes already hide. A value MCParr holds only as a user name, for any
instance, enabled or disabled, whatever its source, now or as an old value after it changed (the
credential file marks such an entry `"user_name": true`), is found as the redactor finds it (as
written, all uppercase or all lowercase, as a whole word if short); one held as a credential
anywhere is a credential. Where the redactor's shape passes would fall back to the output of an
older pass set (a session-cookie key, a bearer value glued to an address), the masker masks the
words (runs between white space) that the outputs disagree on and keeps the rest; it masks the
whole text only where the text holds a marker of its own, an output cannot be matched to the text
(white space beside a marker apart), or what it wrote could be read as showing something an output
hides: as with the same header twice with other secrets between, or a header glued to a value or to
another secret. A text the passes do not fall back on is masked as on main, byte for byte, but
for the space a pass writes after a header's colon (`X-Plex-Token:abc123`), which is let go in
laying its output over the text (`tests/safety/test_masker_main.py` holds main's output for 364
realistic lines). The move's PR adds a corpus of the adapter's realistic text with a snapshot of
main's output for it, compared under several hash seeds, as `tests/masking_corpus.py` does for
Kuma, and lists each difference from main with its reason.

The errors a tool returns, the labels, and Activity's arguments (`src/mcparr/service.py`) use
it too, and so does the application log (`mask_for_log`: no setting reaches it, and it
numbers nothing). What the assistant reads (an error) and what MCParr writes down (a label, an
Activity entry) are masked by two functions, `_for_assistant` and `_for_record`, each from the text as it
came and never from the other's output, so that a service's settings can reach the first and not
the second. A validation message's place has the held values removed
before it is cut. An error that the masker hides whole keeps the tool's masked name, and the cause
where MCParr wrote it.

A new kind declares two things: `values`, the kinds of value its results can hold (a setting
offers exactly those; a kind with free text and none fails a test), and, for what it knows is
sensitive beyond what a call holds, `declared=` literals on `text()`. A field filled from a fixed
list by an app (`word()`, `shown.fixed()`) is text from outside: it is masked as `text()` masks, a
held credential in it in any case. What MCParr names itself (an instance's name, a kind, a tool,
a schema's fixed values), numbers, and an id a client passes back (`word(..., identifier=True)`)
stay as they are, and the result's last check still looks for a held credential as it is written.
A held user name that is one of those names (NZBGet's login `nzbget`, or an instance called
`admin`) hides nothing outside the fences of a text, where MCParr writes (`safety/own.py`): what
stands outside a fence is MCParr's own, since a service's text is fenced and the fence escapes `<`.
A held password, key or cookie never gets this, and a user name inside a fence is hidden as before.

### Before you change how text is masked

Run the tools in this order, before the code and again before the PR leaves draft. Each judges
only what it was given, so read what it lists.

1. `uv run python scripts/compare_masking.py` (`--base` names the base; it does not fetch). Read
   "partly fixed" first and finish each line, or say in the PR why not. Add a missing input to
   `tests/safety/shapes.py`.
2. `uv run pytest tests/safety/test_hyp_*.py`. Hypothesis makes up texts and shrinks a failure. A
   new form of link, encoding or value needs a strategy in `tests/safety/hyp_gen.py` (a secret
   that nothing holds: `hyp_unheld.py`). Once, run it long: `MCPARR_HYPOTHESIS_EXAMPLES=100000`.
3. `uv run python scripts/break_changed_lines.py`. Read each break that no test noticed: a test
   you lack, or a break that changes nothing.

What no tool does for you:

- **Two of a kind means change the approach.** When a second input of one kind gets past a fix,
  find a form in which the rule holds for every input (a parser, a union with the older output).
- **Name the yardstick.** An oracle built from the code under test proves nothing. List the kinds
  of input the test leaves out.
- **Claim what was measured.** Give the number and what it covers. No "every", "never" or "by
  construction" in a PR, a docstring or the changelog unless it was shown.

## Git and pull requests

- Work on a feature branch: `feat/...`, `fix/issue-N-...`, `docs/...`, `test/...`. Never commit to `main`;
  never force-push.
- A bug fix starts with a GitHub issue, and its PR references it.
- Commit messages are in the imperative mood and end with the trailers for the agent's model and
  session, for example:

  ```text
  Co-Authored-By: Claude <noreply@anthropic.com>
  Claude-Session: <session URL>
  ```

- A PR title is under 70 characters. Its body has `## Summary` (bullets) and `## Test plan` (a
  checklist), and ends with the tool's generated-by line and the session URL.
- One PR per step of PRD section 11, each small enough for one review to converge.
- No TODOs in merged code: fix it, or file an issue.

## Code

- Python 3.12 or later, typed throughout; `mypy --strict`, `ruff check` and `ruff format --check` pass.
- TypeScript in strict mode once the interface exists.
- Every behaviour has a test; tests check behaviour, not implementation. Coverage stays at or above the
  floor that `pyproject.toml` enforces (PRD section 10).
- No `print` or `console.log` left for debugging; no bare `except`.
- A new app, or a new way to join two apps, updates the made-up world, the links table and, where fitting, a
  question in `tests/scenarios/` (see `docs/testing-questions.md`); a test fails for a kind that is in neither
  the world nor its list of kinds not yet in it.

## Review and merge policy

- **The gate before review:** `scripts/gate.sh` runs the steps CI runs (lint, format, types, hygiene,
  tests with the coverage floor, timing tests) and ends with `GATE OK <commit>`. An author runs it
  on the head before asking for review (`--ui` when `ui/` changed). Where a review runs the gate is
  set below.
- **Bringing a branch up to date:** merge `main` into the branch and settle conflicts with
  `scripts/settle_merge.py`, which settles only what is certain (changelog entries, list items,
  table rows, one `## Unreleased` heading), names each file it left, and changes nothing else.
  `uv run python scripts/sync_counts.py` sets the app and tool counts afterward. A merge changes
  the base, so the verdict is invalid. `scripts/compare_changes.py OLD_HEAD NEW_HEAD` shows what
  the merges since the reviewed head changed beyond git's own result (`git show --remerge-diff`,
  git 2.36 or later) and what they brought in that `origin/main` lacks; `SAME` means nothing, and
  anything else is what the reviewer reads. A base other than `origin/main` is named in the
  answer, and `SAME` is only as good as that choice. It does not replace the review of the new
  pair.
- **The release gate** is an independent adversarial review. Open each PR as a draft. A fresh subagent that
  did not write the change, defined in `.claude/agents/release-reviewer.md`, reviews the full diff between
  the exact base SHA and the exact head SHA, tasked to break it, and returns `SHIP` or `BLOCK`.
- **Severities:**
  - P0: breaks a hard rule above or PRD R1-R7, leaks a secret or anything from a real installation, or
    adds a GPL or AGPL work.
  - P1: a correctness or security bug, or a hard rule that no test proves.
  - P2: a bug on an edge case, a missing test for new behaviour, CI that does not check what it claims,
    or documentation that contradicts the code or the PRD.
  - P3: a nit or a suggestion.
- **Any P0-P2 finding means `BLOCK`.** Fix it, then the new base and head pair is reviewed again. A change
  to the base or the head invalidates a verdict.
- **A light re-review** is enough when the last review found the code correct and blocked only on
  tests or wording, and only tests and docs have changed since the head it reviewed. Anything else
  (`src/`, `ui/`, `scripts/`, `pyproject.toml`, the Dockerfile, CI), a comment there included, also
  when it comes in by merging `main`, needs a full review. `tests/safety/shapes*.py` counts as code,
  not as a test. The agent running the build decides that it is a light re-review, from the last
  review's own words, and gives the reviewer that review and its head. A fresh reviewer confirms
  both, and `git diff --stat` from that head, checks the fix and that each new test fails when its
  rule is broken, and runs the full gate. A leak or a new defect it sees still blocks.
- On `SHIP` and green CI, both on the same head, the PR is marked ready. The owner merges it, or the
  agent squash-merges it, pinned to the reviewed head (`--match-head-commit`), when the owner has
  authorized that in the agent's session, for that PR or as a standing grant for the build. Without
  that authorization the agent leaves the PR ready and does not merge. A `BLOCK` is never merged.
- After a merge, the agent checks that the merged head is the reviewed head, reads the merged diff against
  the merge's parent, and watches `main`'s CI to the end.
- Subagents (the reviewer included) run on Sonnet or Opus. Independence comes from a fresh agent that did
  not write the change, not from the model.

## Processes and checkouts

Stop only processes you started, by their id; never kill by name pattern. In a checkout shared with
others, never `git stash` or `git checkout --`; use a worktree per branch.

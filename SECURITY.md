# Security policy

## Reporting a vulnerability

Please report security issues privately through GitHub's
[private vulnerability reporting](https://github.com/dadcoachengineer/mcparr/security/advisories/new) for
this repository. Do not open a public issue for a vulnerability.

Include what you found, how to reproduce it, and the version or commit. You will get an acknowledgement,
and a fix or a decision, through the advisory.

## Supported versions

MCParr is pre-release. Only the latest release and the `main` branch are supported: a fix is published
as a new release, with a security advisory that names the versions it affects.

## What counts as a vulnerability

MCParr's security model is its hard rules, in [`docs/PRD.md`, section 6](docs/PRD.md#6-hard-rules), and
the web interface's rules in section 7. A way to break any of them is a vulnerability, for example:

- making MCParr send a request that is not on a service's request list (R1), above all one that searches
  an indexer or contacts a tracker;
- a write to a service other than a [listed change](docs/services.md#the-one-change-whether-sonarr-monitors-a-series)
  that the owner switched on, asked for with a token whose level allows it (R2), or a process
  started;
- a change that a person is to confirm sent without a yes from the program that was asked;
- a change sent without a preview, sent twice for one question or code, sent without a journal
  entry, or other than its preview showed;
- a tool argument that reaches an arbitrary URL, path, parameter or query (R3);
- a credential, token, cookie, email or address in a tool result, an error, a log or an export (R4);
- text from a service that escapes its untrusted-text fence (R5);
- an MCP client changing MCParr's configuration or reaching the interface's routes (R7);
- bypassing the interface's login, setup token, CSRF protection or credential origin binding.

Two things are not vulnerabilities: a program that answers MCParr's question by itself, since
MCParr cannot tell who answered, and an assistant that confirms a change after you let it
([what an assistant can and cannot do](docs/changes.md#what-an-assistant-can-and-cannot-do)).

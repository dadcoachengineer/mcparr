<img src="https://raw.githubusercontent.com/dadcoachengineer/mcparr/main/ui/public/favicon.svg" alt="MCParr's mark" width="64" height="64">

# MCParr

**Agentic ops for your media.** Website: [mcparr.com](https://mcparr.com/).

MCParr is an MCP server that gives an AI assistant one view of a self-hosted media stack: the arr
apps, the download client and its helpers, request and media servers, transcoding, and the book
apps. Your assistant correlates state across the services you connect, so troubleshooting goes
from clicking through one web interface after another to asking one question, and its diagnosis
tells you what to fix.

**Today MCParr only reads, and only state the apps have already stored.** No tool makes an app
search an indexer, contact a tracker, refresh metadata, test a connection, scan a library or change a
download. That makes it safe for users of private trackers, where an automated search or a stalled
torrent has consequences for the account. Named actions, each confirmed by a person and logged, are
the planned next step: see [From diagnosis to action](#from-diagnosis-to-action).

> **Status: public beta.** Every service in [`docs/PRD.md`](https://github.com/dadcoachengineer/mcparr/blob/main/docs/PRD.md) section 11 is built except
> OpenAudible, along with the web interface and the [container image](#the-container-image). Its
> tests run against recorded and hand-built fixtures, never a live service. Releases have also
> been run against one self-hosted stack; what that found is fixed or tracked in the
> [issues](https://github.com/dadcoachengineer/mcparr/issues); [beta testers](#help-and-beta-testing)
> with other stacks are welcome. Releases are published as the
> container image and to PyPI; each has a GitHub Release with its notes, which are also in
> [`CHANGELOG.md`](https://github.com/dadcoachengineer/mcparr/blob/main/CHANGELOG.md).

## What you can ask

| Ask | What the assistant reads | Tools |
|---|---|---|
| *Why isn't this in Plex yet?* | The title in Sonarr's, Radarr's and Plex's libraries in one call, then the queue and the torrent, to see where it stopped. | `stack_find`, `sonarr_queue`, `radarr_queue`, `qbittorrent_torrents` |
| *What's broken across the stack right now?* | Whether each instance answers, and its version; each app's own health checks; monitors that are down. | `stack_health`, `sonarr_status`, `radarr_status`, `prowlarr_status`, `bazarr_status`, `kuma_status` |
| *Why is this download stuck?* | The arr queue's tracked state, errors and messages, and the torrent's state, progress and last activity. | `sonarr_queue`, `radarr_queue`, `qbittorrent_torrents` |
| *Why did this transcode fail?* | The failed file's error line from its latest job report, and each job's outcome, times and frames decoded. | `tdarr_failed`, `tdarr_job`, `tdarr_file` |
| *Who's watching, and is it transcoding?* | Each session's user, item, state, progress, whether it is transcoded, the app, and LAN or WAN. | `plex_sessions`, `tautulli_activity` |
| *Is an indexer down?* | Each indexer's state as Prowlarr stored it: enabled, disabled until, most recent failure. No indexer is tested or searched. | `prowlarr_indexers`, `prowlarr_history`, `prowlarr_status` |
| *What's missing, and what's coming?* | Missing episodes and films, the release calendar, and subtitles still wanted. | `sonarr_missing`, `sonarr_calendar`, `radarr_missing`, `radarr_calendar`, `bazarr_wanted` |

Every tool, with the exact requests it may send, is in [Services](#services) and on the interface's
Tools page.

## Quickstart

**1. Run it.** With Docker Compose, on the machine your assistant runs on. The image runs as user
`10001`, so first make its data directory, owned by that user:

```sh
mkdir mcparr && sudo chown 10001:10001 mcparr
```

On Docker Desktop for Mac, in our test, the `chown` was not needed: Docker Desktop's file sharing
let the container write the folder as it was.

Then this `compose.yaml`, and `docker compose up -d`:

```yaml
services:
  mcparr:
    image: ghcr.io/dadcoachengineer/mcparr:0.3
    container_name: mcparr
    restart: unless-stopped
    ports:
      - "127.0.0.1:9797:9797"
    volumes:
      - ./mcparr:/config
```

The `container_name` is what step 4 uses to reach the container. To reach MCParr from another
machine, see [the container image](#the-container-image) for the Host and Origin allowlists.

**2. Sign in.** Open `http://localhost:9797`. On the first start, MCParr writes a one-time setup
token, readable only by its own user:

```sh
docker exec mcparr cat /config/setup-token
```

Enter it and choose the administrator's password. (Or create the administrator in a terminal, with
`docker exec -it mcparr mcparr admin create`.)

The container's log warns that MCParr is bound to every IPv4 address while its Host allowlist holds
only `localhost`. With this setup that is expected: the port is published on `127.0.0.1` only, and
you reach MCParr as `localhost`. The warning matters once you reach it by another name.

**3. Add your apps.** On the Instances page, **Add instance** lists the apps MCParr reads. Give each
one its address and its API key or other credential; **Test** checks the address and the key with
that app's read-only probe, listed in [Services](#services). A credential is kept in MCParr's
credential file and never shown again.

**4. Connect your assistant.** Pick one:

- **Claude Code, over HTTP.** In Settings, General, switch on the HTTP transport and make a bearer
  token (it is shown once). Then:

  ```sh
  claude mcp add --transport http mcparr http://localhost:9797/mcp \
    --header "Authorization: Bearer <token>"
  ```

  ([Claude Code's MCP documentation](https://code.claude.com/docs/en/mcp))

- **Claude Desktop, over standard input and output.** A local client starts MCParr itself, so no
  token is needed. Add this to `claude_desktop_config.json` (on macOS in
  `~/Library/Application Support/Claude/`, on Windows in `%APPDATA%\Claude\`), then restart Claude
  Desktop:

  ```json
  {
    "mcpServers": {
      "mcparr": {
        "command": "docker",
        "args": ["exec", "-i", "mcparr", "mcparr", "--stdio"]
      }
    }
  }
  ```

  The stdio process runs in the container beside the server and shares its data directory. Without
  Docker, use `"command": "uvx"` and `"args": ["mcparr", "--data-dir", "/path/to/mcparr", "--stdio"]`.
  If Claude Desktop cannot find `docker` or `uvx`, give the command's full path (`which docker`).
  ([Connecting local servers to Claude Desktop](https://modelcontextprotocol.io/quickstart/user))

- **Any other MCP client** that speaks Streamable HTTP: the endpoint is `/mcp`, with the header
  `Authorization: Bearer <token>`. A client that starts its server itself runs `mcparr --stdio`.

Then ask: *"Is anything in my media stack unhealthy?"*

## From diagnosis to action

Today the assistant tells you what is wrong and what to fix, and you fix it. The planned next step
is named actions, such as a rescan of one item, a requeue of one file, or a restart of a container
from an allowlist. The assistant that found the problem proposes the one action that fixes it, a
person confirms it, and it is logged. Each action will be built on the same foundation as today's
tools: requests pinned in code, arguments typed and checked, and every call in the activity log.
None will make an app search an indexer or contact a tracker. This is planned, not built, and is a
separate design ([`docs/PRD.md`](https://github.com/dadcoachengineer/mcparr/blob/main/docs/PRD.md) section 11).

## Help and beta testing

MCParr is in public testing. Questions go to
[Discussions](https://github.com/dadcoachengineer/mcparr/discussions), bugs to the
[issue forms](https://github.com/dadcoachengineer/mcparr/issues/new/choose), and what you find
while testing to a beta test report: the [beta tester guide](docs/beta-testing.md) says what to
try. [`SUPPORT.md`](SUPPORT.md) lists where everything goes, [`CONTRIBUTING.md`](CONTRIBUTING.md)
how to contribute, and the [code of conduct](CODE_OF_CONDUCT.md) applies everywhere.

## Running in detail

From PyPI, from release 0.2.0 (Python 3.12 or later), with [uv](https://docs.astral.sh/uv/):

```sh
uvx mcparr --version
```

or `pip install mcparr`; or use [the container image](#the-container-image).

MCParr keeps its state in one data directory: `--data-dir`, else `$MCPARR_DATA_DIR`, else
`~/.config/mcparr` (`/config` in the container). It holds `config.yaml`, the `0600` credential file
`credentials.json` (created at the first start, holding the per-install secret), and the shared
database `mcparr.db`, which also holds what a tool keeps of what it read (`tdarr_missing_video`'s
judged files), dropped with its instance at the hourly prune, or, under `mcparr --stdio` alone, at
the next start. A credential file that goes missing after the first start stops startup, rather than
being replaced.

| Command | What it does |
|---|---|
| `mcparr` | The server process: one HTTP port for MCP at `/mcp` (when switched on) and the web interface. |
| `mcparr --stdio` | MCP over standard input and output, for a local client that starts MCParr itself. Logs go to standard error. |
| `mcparr check` | Validates `config.yaml`, the credential file and every credential reference, then exits. |
| `mcparr token` | Creates the HTTP transport's bearer token. It is printed once and stored only as a hash. |
| `mcparr admin create` | Creates the web interface's administrator. It prompts for the password, which it never takes as an argument. |

The HTTP transport is off by default. To use it, set `server.http_transport.enabled: true` in
`config.yaml`, run `mcparr token`, and give the client `Authorization: Bearer <token>`. The Host and
Origin allowlists apply to the whole port. By default they admit only `localhost`. Set
`server.allowed_hosts` and `server.allowed_origins`, or `MCPARR_ALLOWED_HOSTS` and
`MCPARR_ALLOWED_ORIGINS` (comma-separated, and they win), to reach MCParr by another name.
The server listens on `server.bind`, `127.0.0.1` by default; `MCPARR_BIND` (an IP address, such as
`0.0.0.0`) wins over it, so a container can listen on every IPv4 address before any `config.yaml`
exists. An `MCPARR_BIND` that is not an IP address stops startup, and a port already in use ends
it with one line and exit code 2. The log's startup line says in words which addresses the server
listens on (such as every IPv4 address, IPv6 loopback only, or one IPv4 address) and where that
came from, since the log removes IP addresses (#12). An IPv6 address, `::` included, listens for
IPv6 only; `0.0.0.0` listens on every IPv4 address.

Each tool answers with structured content, as its output schema describes, and one text block: a
short text form (a count line and one line per item), then the line `The structured result, as JSON:`
and the same structured content, serialized. A client that gives the model only the text block, as
some do, still passes on every field, as the MCP specification recommends (2025-06-18, Tools,
Structured Content). A result's structured content is limited to 256 KiB of JSON; the text block
repeats it, so a whole answer can be about twice that. A list that would pass the limit, at any `limit`
a tool accepts, is cut from the end to the most items that fit, with `returned` and `truncated` set as
when it reaches `limit`. A list still over the limit with one item, and any other result over the
limit, is refused.

### The container image

Each release is published as `ghcr.io/dadcoachengineer/mcparr`, for `linux/amd64` and `linux/arm64`,
tagged with its version (`0.3.0`), its minor version (`0.3`, which moves to that minor version's
newest release) and `latest`. Each carries a signed build provenance attestation, which the GitHub CLI
checks:

```sh
gh attestation verify oci://ghcr.io/dadcoachengineer/mcparr:0.3.0 --owner dadcoachengineer
```

A minor-version tag never moves to the next minor version: to go from 0.2 to 0.3, change the tag.
Release 0.3.0 uses the data directory of 0.2.7 as it is, as 0.2.0 used that of 0.1.0.

Or build an image from a checkout; the build compiles the interface into the package, so it needs
nothing installed but Docker:

```sh
docker build -t mcparr .
```

The image runs `mcparr` as user `10001`, not root, on the official `python:3.13-slim` base. It keeps
its data directory in the volume `/config`, sets `MCPARR_BIND=0.0.0.0` so it listens on every IPv4 address
of the container, and exposes port 9797. A host directory mounted at `/config` must be writable by
user `10001`, or the container started with `--user` set to the directory's owner. The Host allowlist
still admits only `localhost` until you set it, so give the name you will use:

```yaml
services:
  mcparr:
    image: ghcr.io/dadcoachengineer/mcparr:0.3
    restart: unless-stopped
    ports:
      - "9797:9797"
    environment:
      MCPARR_ALLOWED_HOSTS: mcparr.example.com
      MCPARR_ALLOWED_ORIGINS: http://mcparr.example.com:9797
    volumes:
      - ./mcparr:/config
```

An origin is the scheme, name and port the browser uses: behind a reverse proxy that serves
`https://mcparr.example.com`, that is the origin to allow. On the first start, the setup token is in
`setup-token` in the volume (see below). `scripts/smoke_container.sh IMAGE` checks a built image: it
runs as a user that is not root, starts on an empty volume, and serves only an allowed Host. CI runs it
on every pull request. Besides MCParr, the image holds its base image's software (Debian and Python)
and MCParr's Python dependencies, each under its own license; none of the dependencies is GPL or
AGPL.

### The web interface's administrator

The web interface always needs a login. There is one administrator, created in one of two ways:

- run `mcparr admin create` (add `--username NAME` to choose a name other than `admin`); or
- open the interface and enter the one-time setup token. While no administrator exists, each start
  of the server writes a new token to the file `setup-token` in the data directory (mode `0600`).
  The token is never logged. The file is deleted once an administrator exists, however it was
  created, and from then on the setup page is not found.

Passwords are 12 to 1024 characters and are stored as Argon2id hashes. A session ends after a day
without use, or a week after login. After five failed logins (or wrong setup tokens) from one
address within 15 minutes, that address waits. After 30 from all addresses together, every
address that has failed waits too; an address with no failures still gets its attempt, so
failures from elsewhere cannot lock the administrator out. A login that succeeds takes back only
its own attempt: the address's earlier failures still count. On the setup page a wrong token
counts, and a right one with a password that is refused does not. An IPv6 client counts by its
/64, and an IPv4 client reached over IPv6 (`::ffff:192.0.2.5`) by its IPv4 address. A request
body sent to the interface's API, a login's or any other, that has not arrived within 10 seconds
is refused (408).
A refused login, setup token or password confirmation is written to MCParr's log at most once a
minute for each of the three, and the next such line counts the ones in between (#12).

Behind a reverse proxy MCParr sees only the proxy's address, so every client would share one
limit. List the proxy in `server.trusted_proxies` (addresses or networks, such as
`["192.0.2.10"]`), and MCParr counts the nearest `X-Forwarded-For` address that is not itself a
trusted proxy. A proxy that reaches MCParr's dual-stack socket as `::ffff:192.0.2.10` matches an
entry in either form. The header is read from the nearest entry back; an entry that is not a plain address,
such as `192.0.2.5:4711` with a port, ends the search, and the last address read counts, which may
be the proxy's own. Without that setting the header is ignored, because any client can send it.

### Instances in the interface

The interface's Instances page edits `config.yaml` and the credential file for you:

- A change is checked as a start would check it, then written so that a failure part-way leaves
  files a reload accepts. The file before it is kept as `config.yaml.bak`. If `config.yaml` cannot
  be replaced, the credential file is put back as it was, when that can be written, so a new stored
  value is not left without its instance; a stored value the change replaces is held as an old value
  (below) from the first write, whatever step fails (#20). Saving rewrites `config.yaml`, so
  **comments in it are not kept**. A symbolic link at `config.yaml` is written through; mount the
  data directory rather than `config.yaml` alone.
- If `config.yaml` changed since the page loaded (by hand, or from another tab), the change is
  refused; reload the page. The file is compared again just before it is replaced, so an edit made
  while a change is being checked is kept too (#23). Only `config.yaml` is compared: two tabs that
  each replace only a stored credential value both succeed, and the last one saved wins, when
  `config.yaml` is already as the interface writes it (a hand-written file is rewritten by the first
  save, and the second tab is then refused) (#20). If `config.yaml` has an error, the page shows it
  and saves nothing until it is fixed by hand.
- **Add instance** lists the apps by their own names, in groups (Arr apps, Downloads, Media,
  Books, System). Type to filter: case, spaces and punctuation are ignored, and an app is also
  found by other names it covers (Overseerr and Jellyseerr for Seerr). Enter picks the only match.
- A credential entered in the form is kept in the credential file, and is never shown again; the
  form only says that one is set. A credential can also name an environment variable or a file.
- When a credential changes, its old value is still removed from every answer for
  `server.changed_credentials_held_days` (30 by default; 0 turns this off), since an app's log can
  still hold it, as a failed login written before the change. An old stored value is kept in the
  credential file until then, so it survives a restart, and the hourly prune then removes it from
  the file; an old value from an environment variable or a file is kept in memory only, so a restart
  (an upgrade, say) ends its hold. Renaming an instance keeps its old values. A change to
  `config.yaml` that removes instances and adds others is read as renames, so old values held in
  memory move to the new name: a removed and an added instance of the same app at the same address
  are paired when they are the only such pair, then, if exactly one removed and one added instance
  are left and they are of the same app, those two. Deleting an instance on the Instances page drops
  its old values at once (an instance removed by editing `config.yaml` keeps its stored ones until
  their time).
  Setting 0 under Settings, General removes every old value from the credential file at once. At
  most 16 are kept per instance, and fewer if the credential file would otherwise grow past the 64
  KiB MCParr reads, those held shortest dropped first; a value too long for the file at all is
  refused. Old values are never sent to an app. Expired values leave the file when an instance or
  the general settings are saved, and at the hourly prune of the server process; deleting an
  instance or rotating the MCP token does not prune the others', and a deployment that only runs
  `mcparr --stdio` has no hourly prune, so expired values stay in its file (no longer held after a
  restart) until a save in the interface.
- The form has two modes, switched by **Show advanced** on the Instances page and kept in the
  browser. **Basic**, the default, shows each credential as one labelled field (API key, or user
  name and password) whose value MCParr stores; an optional field left empty stays not set, or,
  if it is already set, keeps its value (removing it is under Show advanced). A
  credential that comes from an environment variable or a file is shown there, not changed, and a
  Save keeps it. **Advanced** adds the choice of source for each credential: stored by MCParr, an
  environment variable, a file, or (for an optional part) not set. The mode changes only the form:
  `config.yaml` accepts every source either way.
- A credential is sent only to an address you have confirmed for it. Saving a new instance, a new
  URL, a new name or a newly stored credential asks for your password again, and so does Test
  when the address is not yet confirmed. Test confirms nothing itself, but the password you gave it
  counts for a Save, from the same browser session within five minutes, of exactly the credentials
  and addresses that Test was to send, so that Save does not ask again. (A credential named by an
  environment variable or a file is matched by its name, not its value.) A stored credential is
  confirmed for one address at a time. A credential named by an environment variable or a file
  keeps every address confirmed for it, even after no instance uses it, since instances can share
  the name: an instance that uses that name moves to any of those addresses without the password
  (#20). Wrong passwords count as failed logins.
- Test sends the kind's status request only, never the app's own connection test. For a kind read
  from files, it checks that the files it needs are there and readable, so its answer tells the
  signed-in administrator whether a path exists where MCParr runs, and whether MCParr can
  read it (#20).
- Test is limited, since it sends a request to the address the form names even for a kind with no
  credential: 60 Tests per client address in ten minutes, and 4 at a time. Once 120 have been sent
  in ten minutes, only a client address that has not tested yet gets one. Past a limit, Test
  answers that it is busy or limited, and when to try again.

### Tools and Activity in the interface

The Tools page lists every tool with the requests it may send: the same list its client holds, so
the page cannot show more or less than MCParr enforces: each request's method, path, query
(pinned values, free names, and any parameter that carries the credential) and body (its kind,
pinned values, free names, and pinned or empty arrays) (#23). Its switches are the `tools` section of
`config.yaml` (`default`, and `overrides` per tool), written the same way as the Instances page.
An override naming a tool this MCParr does not have (one renamed or removed by an upgrade) still
stops startup (R6); when it is `config.yaml`'s only problem, the page names those tools and offers,
after a confirmation, to remove their switches, which changes no tool that is served.
A tool switched on is offered only while an enabled instance of its service exists. The Activity
page lists every tool call, with its arguments redacted (as typed, with characters that do not print
escaped), and filters by tool, instance and outcome. A call that named no instance is listed under
the one its tool chose, when it read exactly one instance of its own service. Results are not kept.
A Test from the Instances page is logged with its outcome and the same short reason the page shows,
such as `request failed (HTTP 401)`, or, for a service read from files, the configured path that
could not be used.

### Settings in the interface

Settings, General edits the `server` section of `config.yaml`, makes the HTTP transport's bearer
token, and changes the administrator's login. Each change asks for your password again, because
these settings decide who can reach MCParr. The bind address, port and URL base apply at the next
restart; new retention periods at the next hourly prune; everything else at once (a new period for
hiding changed credentials applies to values that change after it, and 0 also stops hiding the old
values kept so far). A change that
would refuse the page you are using (its host or origin left off the allowlists) is refused.
MCParr cannot check a new bind address or URL base the same way: after the restart, the page is
at the new address and path. A new bearer token is shown once and only its hash is kept. A client's
stream opened under the old token ends at its next message, a ping at most 15 seconds after the
change is loaded.
Changing the login ends every other session; the one that made the change is given a new session id
and CSRF token and stays signed in. A list set by `MCPARR_ALLOWED_HOSTS` or
`MCPARR_ALLOWED_ORIGINS`, and a bind address set by `MCPARR_BIND`, is shown read-only, since the
environment wins.

Settings, Logging adds, edits, switches off and removes the [log export](#log-export) destinations,
and shows each one's export health. Adding one, switching one on, or changing one that is on asks
for your password again, because it decides where the logs go; switching one off or removing it does
not. Test sends one test record to the destination as the form has it; a destination that is not
saved and on needs the password for that too. The test record goes to the destination directly and
is not kept in MCParr's own log, so no later export sends it again. Settings, UI holds the theme and
the date and time formats; they are kept in the browser, not on the server.

### Default port

MCParr listens on **9797** by default. No Servarr app uses that port by default, for HTTP or HTTPS.
Each app's defaults are in `src/NzbDrone.Core/Configuration/ConfigFileProvider.cs` of its
repository's default branch (read 2026-12-16):

| App | HTTP | HTTPS | Source |
|---|---|---|---|
| Sonarr | 8989 | 9898 | [Sonarr/Sonarr](https://github.com/Sonarr/Sonarr/blob/develop/src/NzbDrone.Core/Configuration/ConfigFileProvider.cs) |
| Radarr | 7878 | 9898 | [Radarr/Radarr](https://github.com/Radarr/Radarr/blob/develop/src/NzbDrone.Core/Configuration/ConfigFileProvider.cs) |
| Lidarr | 8686 | 6868 | [Lidarr/Lidarr](https://github.com/Lidarr/Lidarr/blob/develop/src/NzbDrone.Core/Configuration/ConfigFileProvider.cs) |
| Readarr | 8787 | 6868 | [Readarr/Readarr](https://github.com/Readarr/Readarr/blob/develop/src/NzbDrone.Core/Configuration/ConfigFileProvider.cs) |
| Prowlarr | 9696 | 6969 | [Prowlarr/Prowlarr](https://github.com/Prowlarr/Prowlarr/blob/develop/src/NzbDrone.Core/Configuration/ConfigFileProvider.cs) |
| Whisparr | 6969 | 8008 | [Whisparr/Whisparr](https://github.com/Whisparr/Whisparr/blob/v2-develop/src/NzbDrone.Core/Configuration/ConfigFileProvider.cs) |

### Log export

The server process can send its application log and its activity log (one entry per tool call, never
a tool's result) to syslog collectors, such as rsyslog, Vector, Graylog or a SIEM. Destinations are
set on Settings, Logging, or in `config.yaml`:

```yaml
log_export:
  - name: collector           # lowercase letters, digits and dashes
    host: 192.0.2.20
    transport: tcp            # udp (the default), tcp or tls
    framing: newline          # tcp only: newline (the default) or octet-counting
    port: 514                 # default 514, or 6514 for tls
    format: rfc5424           # or rfc3164
    message: json             # or text
    facility: user            # any RFC 5424 facility name, local0 to local7 included
    hostname: mcparr          # default: this machine's host name
    app_log: true
    activity: true
    max_bytes: 8192           # 480 to 65507 (UDP: at most 2048); longer text is cut, marked
    # tls only: certificate checks are on unless tls_verify is false; tls_ca_file names an
    # extra CA certificate (PEM) for a collector with a private CA.
```

- The record's HOSTNAME is the destination's `hostname`, or else the host name MCParr's process
  sees. In a container that is the container's own host name, by default its short id, which
  changes each time the container is replaced; set `hostname` (or the container's host name) to keep
  one name across replacements.
- The formats follow [RFC 5424](https://www.rfc-editor.org/rfc/rfc5424) (app name `mcparr`, the
  process as PROCID, the stream, `app` or `activity`, as MSGID, no structured data) and
  [RFC 3164](https://www.rfc-editor.org/rfc/rfc3164) (its timestamp is UTC). TCP framing follows
  [RFC 6587](https://www.rfc-editor.org/rfc/rfc6587), and TLS follows
  [RFC 5425](https://www.rfc-editor.org/rfc/rfc5425), which always uses octet counting.
- The message is one JSON object (`time`, `stream`, `level`, `message` and the stream's own fields),
  or plain text. Every record is one line: control characters, CR and LF included, are escaped. In
  plain text, an activity record is `tool call` and `key=value` pairs; a tool, outcome, client or
  instance value that holds a space, `"` or `=` is quoted, so it cannot pass for more pairs.
  Records are already redacted, as everywhere else.
- A new destination starts with the records written after it is added, and so does a destination
  or stream switched off and on again (MCParr reads the settings every second, so a switch undone
  within that second goes unseen). Each destination keeps its place per stream in the
  database, so a restart of MCParr neither loses nor repeats records. Delivery is at least once:
  a connection that fails partway through a batch (at most 100 records) sends that batch again,
  and over UDP or a connection the collector drops at the moment of sending, a record can be lost.
- A destination that fails reconnects with backoff, from 1 second up to 1 minute, and catches up.
  Failing, falling more than 5 minutes behind, and records that retention removed before they were
  sent show as health messages on System, Status.
- Only the server process exports, and only one at a time per data directory: it holds a lease in
  the database, so a second server (an overlapping container replacement) waits. An install that
  only ever runs `mcparr --stdio` exports nothing, but the server exports what stdio processes
  wrote.

## Hard rules

MCParr's hard rules (R1-R7) are in [`docs/PRD.md`, section 6](https://github.com/dadcoachengineer/mcparr/blob/main/docs/PRD.md#6-hard-rules).

## Services

The per-service table (the endpoints each tool reads, the least-privileged credential the app
accepts, and what is never returned) is filled in as each service is built. Each endpoint was
confirmed in the app's source on its default branch, read 2026-12-16. History is newest first;
other lists keep the order the table gives, or the app's own default (a queue by time left). Every
request is pinned by method, exact path and fixed query values (PRD R1), and every text value
returned is redacted and then fenced as untrusted (R4, R5).

| Service | Endpoints read | Least-privileged credential | Never returned |
|---|---|---|---|
| Stack | `stack_health`: each instance's probe, and nothing else. `stack_find`: one title across stored data, reading every enabled instance of five kinds at once, each through requests on its own list. Sonarr's `GET /api/v3/series` and Radarr's `GET /api/v3/movie`: the whole library, matched in MCParr by title, sort title and alternate titles (and Radarr's original title), ignoring case and accents, as `sonarr_item` and `radarr_item` match. Plex's `/library/sections`, then each movie and show section's `/library/sections/{id}/all` with `X-Plex-Container-Start=0`, `title` and `X-Plex-Container-Size`, and each music section's with `type=9` pinned (its albums, where an audiobook library keeps its books). Plex's `title` filter means "contains", and the media query language uses a comma for "or", so a comma in a title may widen the match (whether Plex reads a comma sent encoded, as `%2C`, that way is not confirmed); every item is checked again in MCParr against its title, original title and sort title, so a widened page can hold fewer real matches than the limit. Calibre-Web's `GET /opds/search`, as `calibreweb_find` sends it; Calibre-Web matches titles, authors, tags, series and other fields. ReadMeABook's `GET /api/requests?take=100`: its newest 100 requests (its own cap), matched in MCParr by book title; when 100 come back, the result says there may be more. A title that is empty once accents and case are set aside is refused, here and in `sonarr_item` and `radarr_item`. Not used: Sonarr's and Radarr's lookups (TVDB and TMDB), Plex's `/hubs/search` and `/library/search`, and any other search that asks an external provider. Each instance has 15 seconds; one that fails or runs out of time is reported beside the others, never in place of them. Each Calibre-Web instance gets one OPDS request, which counts toward its limit of three a minute. OpenAudible's `books.json`, which the PRD lists, is not read: that kind is not built yet. Sources: as in each service's row; for Plex's media queries, [`LukeHagar/plex-api-spec`](https://github.com/LukeHagar/plex-api-spec) `description.md` (Media Queries) and `plex-api-spec.yaml` (`listContent`), and python-plexapi's `LibrarySection.search` and `utils.SEARCHTYPES` (album is 9) | Each instance's own credential, as in its row. The community OpenAPI description marks `/library/sections/{id}/all` as needing an admin token, as it marks several other paths MCParr reads; the Plex row says which token to use. | As in each service's row. |
| Sonarr | `GET /api/v3/system/status`, `/health` (`sonarr_status`); `/queue` (`sonarr_queue`); `/history` (`sonarr_history`); `/wanted/missing` (`sonarr_missing`); `/calendar` (`sonarr_calendar`); `/series` and `/series/{id}`, the id a whole number only (`sonarr_item`). `/series`, the whole library, is read as it arrives, one entry at a time, keeping only the entries a search needs, so a library of up to 128 MiB of JSON (Radarr's entries run to about 3 KiB a movie) costs little memory. Source: [`src/Sonarr.Api.V3`](https://github.com/Sonarr/Sonarr/tree/develop/src/Sonarr.Api.V3) | The API key (Settings, General), sent as `X-Api-Key` ([`AuthenticationBuilderExtensions.cs`](https://github.com/Sonarr/Sonarr/blob/develop/src/Sonarr.Http/Authentication/AuthenticationBuilderExtensions.cs)). Sonarr has no read-only key: this key can change anything, and only the request list keeps MCParr to reads. | Paths (install, app data, series and download folders), the URL base, download ids, history `data` (it can hold a release's download URL, with an indexer key or passkey), wiki links. `series/lookup` (a TVDB search), `command`, `release` and `indexer` are not on the list. |
| Radarr | `GET /api/v3/system/status`, `/health` (`radarr_status`); `/queue` (`radarr_queue`); `/history` (`radarr_history`); `/wanted/missing`, by title (`radarr_missing`); `/calendar` (`radarr_calendar`); `/movie` and `/movie/{id}`, the id a whole number only (`radarr_item`). `/movie`, the whole library, is read as it arrives, one entry at a time, keeping only the entries a search needs, so a library of up to 128 MiB of JSON (Radarr's entries run to about 3 KiB a movie) costs little memory. Source: [`src/Radarr.Api.V3`](https://github.com/Radarr/Radarr/tree/develop/src/Radarr.Api.V3) | The API key (Settings, General), sent as `X-Api-Key` ([`AuthenticationBuilderExtensions.cs`](https://github.com/Radarr/Radarr/blob/develop/src/Radarr.Http/Authentication/AuthenticationBuilderExtensions.cs)). No read-only key exists, as for Sonarr. | As for Sonarr, and the movie file's details. `movie/lookup` (a TMDB search), `movie/{id}/folder`, `command`, `release` and `queue/grab` are not on the list. |
| Bazarr | `GET /api/system/health` (`bazarr_status`); `/api/episodes/wanted`, `/api/movies/wanted` (`bazarr_wanted`); `/api/episodes/history`, `/api/movies/history` (`bazarr_history`), each paged by `start` and `length`, newest first. Source: [`bazarr/api`](https://github.com/morpheus65535/bazarr/tree/master/bazarr/api) | The API key (Settings, General), sent as `X-API-KEY` ([`bazarr/api/utils.py`](https://github.com/morpheus65535/bazarr/blob/master/bazarr/api/utils.py), `authenticate`). Bazarr has no read-only key. | Bazarr's version: `GET /api/system/status` asks Sonarr and Radarr for theirs as it answers, so it is not on the list. Never: file and subtitle paths, subtitle ids, scene names, tags, settings. A health issue names its object, which for a root folder Bazarr cannot reach is that folder's path. `/api/providers/*` (a manual search of the subtitle providers) is not on the list. |
| Prowlarr | `GET /api/v1/system/status`, `/health` (`prowlarr_status`); `/indexer`, `/indexerstatus` (`prowlarr_indexers`); `/history`, with `/indexer` for the names (`prowlarr_history`). Source: [`src/Prowlarr.Api.V1`](https://github.com/Prowlarr/Prowlarr/tree/develop/src/Prowlarr.Api.V1) | The API key (Settings, General), sent as `X-Api-Key` ([`AuthenticationBuilderExtensions.cs`](https://github.com/Prowlarr/Prowlarr/blob/develop/src/Prowlarr.Http/Authentication/AuthenticationBuilderExtensions.cs)). No read-only key exists. | An indexer's `fields` (its settings: keys, cookies, user names), URLs and implementation; a history record's `Url`, `InfoUrl` and `Host` (a request URL can hold an indexer key or passkey), download ids and download clients. Nothing that reaches an indexer is on the list: no `search`, no indexer test or action, no newznab or download route. |
| autobrr | `GET /api/config` (the version, for the status check); `/api/irc` (`autobrr_irc`); `/api/filters`, `/api/filters/{id}` (`autobrr_filters`); `/api/release`, newest first (`autobrr_releases`). Source: [`internal/http`](https://github.com/autobrr/autobrr/tree/develop/internal/http) | An API key (Settings, API keys), sent as `X-API-Token` ([`middleware.go`](https://github.com/autobrr/autobrr/blob/develop/internal/http/middleware.go)). From v1.91.0 a key can be limited per resource: give it `read` on config, irc, filters and releases, and nothing else. v1.90.0 and earlier have only full-access keys. | IRC servers, ports, passwords, nicks, NickServ accounts, invite commands, bouncers and proxies; a filter's external filters (exec commands, webhooks) and notifications; an action's download client and settings; a release's download and info URLs (each can hold a passkey) and torrent ids. A connection error's text has each of a network's IRC values removed: an invite command also word by word, and a value under four characters only as a word or with digits after it (an alternative nick such as `bob2`; a value of digits alone only as a word, so a port's digits stay). An e-mail address at such a value, or at a host under it, is masked whole, and anything shaped like a host name is masked, though not its port number. No filter, indexer or client test, IRC command or restart, or release retry is on the list. |
| FlareSolverr | `GET /health` (`flaresolverr_health`). Source: [`src/flaresolverr.py`](https://github.com/FlareSolverr/FlareSolverr/blob/master/src/flaresolverr.py) | None: FlareSolverr has no authentication. | Its version: `GET /` can start a browser to read its user agent, so it is not on the list. `POST /v1`, which runs a browser request, never is. |
| MouseHole | `GET /health` (the status check); `GET /metrics` (`mousehole_status`): both read its state file. Source: [`src/backend/app.ts`](https://github.com/t-mart/mousehole/blob/master/src/backend/app.ts) | None: both requests are served without a login. With `MOUSEHOLE_PROXY_SECRET` set, MouseHole refuses every request without its `Mousehole-Proxy-Secret` header with 403 ([`http-boundary.ts`](https://github.com/t-mart/mousehole/blob/master/src/backend/http-boundary.ts), `requireProxySecret`); MCParr sends no such header, so the status check and `mousehole_status` fail with an error. | Its cookie and state. `POST /updates` (which contacts its tracker), `PUT /cookie`, `POST /login` and `GET /state` are not on the list. |
| qBittorrent | With a user name and password, `POST /api/v2/auth/login` first, once per call; with an API key, no login. Then `GET /api/v2/app/version` (the status check); `/api/v2/transfer/info` (`qbittorrent_transfer`); `/api/v2/torrents/info`, newest first, by state filter and category, with `/api/v2/torrents/count` for the total when there is no filter (`qbittorrent_torrents`); `/api/v2/torrents/categories` (`qbittorrent_categories`). Source: [`src/webui`](https://github.com/qbittorrent/qBittorrent/tree/master/src/webui), read at 4.6.7 to 5.3.0 | The Web UI user name and password ([`authcontroller.cpp`](https://github.com/qbittorrent/qBittorrent/blob/master/src/webui/api/authcontroller.cpp)). qBittorrent has one Web UI account, and it can change anything: only the request list keeps MCParr to reads. Or, from 5.2, the Web UI's API key (`api_key`), with the same full access: give one or the other. MCParr sends the key as `Authorization: Bearer` and never logs in with it, since a key session needs no login and qBittorrent refuses `auth/*` to one ([`webapplication.cpp`](https://github.com/qbittorrent/qBittorrent/blob/release-5.2.0/src/webui/webapplication.cpp), `apiKeySessionInitialize`). A wrong key starts no session, so the read is refused: 403 in releases 5.2.0 to 5.3.1, 401 on `master` after them. It is not counted as a failed login either way. Versions before 5.2 ignore the header and refuse the read with 403. A key that is not `qbt_` and 28 letters or digits, the shape qBittorrent issues ([`apikey.cpp`](https://github.com/qbittorrent/qBittorrent/blob/release-5.2.0/src/base/utils/apikey.cpp)), is not sent, and the log says so. With a user name and password, qBittorrent bans an address after repeated failed logins, so a rejected login (`Fails.` up to 5.1, HTTP 401 from 5.2) is stored, found by an HMAC of the credential alone, and no login with that credential is sent again, by any tool, the status check or Test, until it changes: not after a rename or a new way of writing the address, and not for another instance given the same credential. A banned address (HTTP 403) is reported, not stored. | A torrent's tracker URL (its path and query can hold a passkey: only the host is returned), magnet link, hash, save, download, content and root paths, comment and creator; a category's save path; the session cookie. No torrent action (stop, delete, recheck, reannounce, set a category), `app/preferences`, `sync`, RSS or search (which runs search plugins against websites) is on the list. |
| qbit_manage | No request: the end (2 MiB) of its log file, `qbit_manage.log`, from a read-only mount named in the instance's `log_file` option (`qbitmanage_last_run`). Both log formats, `text` and `json`. Source: [`qbit_manage.py`](https://github.com/StuffAnThings/qbit_manage/blob/develop/qbit_manage.py) (`Finished Run`, `Run Time`) and [`modules/logs.py`](https://github.com/StuffAnThings/qbit_manage/blob/develop/modules/logs.py) (the formats), read at v4.15.0 and v5.0.0 | None: the file is read, not the app. Mount only the `logs` folder, read-only, not the whole config directory (its `config.yml` can hold qBittorrent's password or API key). | Everything in the log but the last finished run's time, run time and counts: no torrent names, paths, command names or messages. A count's label can hold a tag name from its config, so it is redacted and fenced. |
| Kometa | No request: two files in its `logs` folder, from a read-only mount named in the instance's `logs_folder` option (`kometa_last_run`). The end (2 MiB) of `meta.log`, which each run starts afresh. While a run is under way, the start (256 KiB) of `meta.log` for its start time, and the end of `meta-1.log`, the run before. The interface's Test checks only `meta.log`: a first run has no `meta-1.log`. Source: [`kometa.py`](https://github.com/Kometa-Team/Kometa/blob/master/kometa.py) (`Starting`/`Finished … Run`, the footer, the Warning, Error and Critical summaries) and [`modules/logs.py`](https://github.com/Kometa-Team/Kometa/blob/master/modules/logs.py) (the format, the rotation to `meta-1.log`), read at v2.2.0 and v2.5.5 | None: the files are read, not the app. Mount only the `logs` folder, read-only, not the whole config directory (its `config.yml` holds the Plex token and other services' keys). | Everything in the log but the last finished run's type, times, run time, versions, and its Warning, Error and Critical summaries: the totals, and the 20 most frequent messages. A message can hold a title, a path or a service's error text, so it is redacted and fenced. The per-library status tables are not returned. |
| Recyclarr | No request: its debug logs, from a read-only mount named in the instance's `logs_folder` option (`recyclarr_last_run`). It lists `server/` (v9: `recyclarr-server_<time>.debug.log`, one for each server process, holding many sync jobs) and `cli/` (v7 and v8: `recyclarr_<time>.debug.log`, one for each run), at most 1,000 entries each, taking regular files only, never a link to one, and entering no subfolder of them. It reads the end (2 MiB) of the newest of each until it finds a sync, at most ten (as many as Recyclarr keeps), and reports the one that finished last. A v9 job that timed out, was canceled or faulted (no job line, only its error; `SyncJobExecution.cs`) is reported as such. The `.verbose.log` files, which hold HTTP bodies, are never read. Source: `SyncResultLogger.cs`, `InstanceSyncProcessor.cs`, `CompositeSyncPipeline.cs`, `SyncJobExecution.cs`, `SyncJobRunner.cs`, `ScheduledSyncTrigger.cs`, `ServerLogger.cs` and `LogSetup.cs` at [v9.1.0](https://github.com/recyclarr/recyclarr/tree/v9.1.0/src); `InstanceSyncProcessor.cs`, `PreviewPipelinePhase.cs`, `Program.cs` and `JanitorCleanupTask.cs` at [v8.8.1](https://github.com/recyclarr/recyclarr/tree/v8.8.1/src) (and v8.0.0 and v8.4.0 for scopes); `FileLogSinkConfigurator.cs`, `GenericSyncPipeline.cs`, `CommandSetupInterceptor.cs` and `JanitorCleanupTask.cs` at [v7.4.0](https://github.com/recyclarr/recyclarr/tree/v7.4.0/src). Rendering: [Serilog Expressions](https://github.com/serilog/serilog-expressions) `CompiledMessageToken.cs` (strings unquoted) | None: the files are read, not the app. Mount only the `logs` folder, read-only, not the config directory (`recyclarr.yml` and `secrets.yml` hold Sonarr's and Radarr's API keys). | Everything but the last sync's times, status, and for each instance (up to 20): its status, whether it completed, its custom format, quality profile and quality size counts, and whether media naming or management changed; and up to 10 warnings and errors. Instance names and messages are redacted and fenced. Recyclarr writes a message's later lines with no prefix, so text it relays from Sonarr, Radarr or a guide could add a record. No log says whether a run was a preview (`sync --preview`, or a preview job through v9's API; scheduled jobs never are): a preview is reported as a sync, with no counts from v8 on and, in v7, the custom format counts it would have made. |
| Plex | `GET /identity` (the version; it needs no token) and `/library/sections` (the probe's test of the token; `plex_libraries`); `/library/recentlyAdded` and `/library/sections/{id}/recentlyAdded` (`plex_recent`), paged by `X-Plex-Container-Start=0` and `X-Plex-Container-Size`; `/library/metadata/{id}` with `skipRefresh=1` and `includeGuids=1` pinned (`plex_item`, with `/library/sections` for its section's agent; it also gives up to five media versions, each with its running time, its parts' total size, container, overall bitrate, video codec, resolution label, width and height, and the first video stream's bitrate and frame rate, from the same answer's `Media`, `Part` and `Stream`, never a part's `file` or `key`; Plex documents the running time in milliseconds and the size in bytes, but neither Plex nor python-plexapi states the bitrates' unit. MCParr gives them in kbit/s as Plex sends them, a unit measured rather than documented: on one server, a movie's size in bits over its running time in milliseconds equalled its overall bitrate exactly for 18 of 31 movies and came close for most of the rest ([#118](https://github.com/dadcoachengineer/mcparr/issues/118))): without `skipRefresh=1` Plex may refresh the item from its local media and analyse it as it answers, and no parameter that checks files, refreshes, augments metadata or adds external media is ever sent; `/status/sessions` (`plex_sessions`); `/library/sections/{id}/collections` (`plex_collections`) and `/library/collections/{id}/items` (`plex_collection`, a collection's members), each paged like `plex_recent` (Plex documents that a collection of more than 100 items must be paged); a `PUT` on that path adds items to a collection, and only `GET` is in the list; `/library/sections/{id}/all` with only a `title` filter, paged, and `type=9` pinned for a music section's albums (`stack_find`, see the Stack row). Ids are whole numbers only, so no side-effecting GET on the same paths (a section's `refresh`, `optimize`, `emptyTrash`; an item's `matches`) can be reached. Source: [developer.plex.tv/pms](https://developer.plex.tv/pms/), with [`LukeHagar/plex-api-spec`](https://github.com/LukeHagar/plex-api-spec) (community OpenAPI description, MIT) and [python-plexapi](https://github.com/pkkid/python-plexapi) (BSD-3-Clause; `base.py` sends `skipRefresh=1`) for facts. A collection's item count (`childCount`) and whether it is smart (`smart`) are not described in Plex's documentation (1.2.5): they are read as python-plexapi's `collection.py` reads them, and `smart` is taken as a boolean, `0`/`1` or `"0"`/`"1"`, and as false when Plex leaves it out, which it does for a regular collection ([#132](https://github.com/dadcoachengineer/mcparr/issues/132)), as python-plexapi does. Not confirmed: whether Plex redirects (MCParr refuses any redirect), and the meaning of a `local://` or legacy agent GUID. | An `X-Plex-Token`, sent as a header with `Accept: application/json`. Plex has no read-only or scoped token: a transient token has its caller's access. `/status/sessions` is marked admin only in the OpenAPI description, so `plex_sessions` needs the server owner's token; what a shared or managed user's token gets there is not documented. | File and folder paths (`Part.file`, `Location.path`), players' addresses (`address`, `remotePublicAddress`), machine ids, device names, user ids and avatars, the transcode session, section UUIDs, and the plex.tv account name. A user is named by their display name only. Whether an item is matched is read from its GUID's scheme (`plex://` and a legacy `com.plexapp.agents.*` matched; `local://` and `com.plexapp.agents.none` not): a heuristic, since Plex documents only `plex://`. |
| Tautulli | Every call is `GET [<http_root>]/api/v2`, pinned by its `cmd` and the parameters that shape it: `get_tautulli_info` (the version, from Tautulli's own process; the probe); `get_activity` (`tautulli_activity`; Tautulli asks Plex for its sessions and each session's item as it answers, keeps the item in a file in its own cache folder, and, for a user it does not know yet, refreshes its user list from plex.tv: an exception PRD R1 names); `get_history` (`tautulli_history`), Tautulli's own database, with `grouping=0`, `include_activity=0`, `order_column=date`, `order_dir=desc`, `start=0`, a `length` from 1 to 500 and a `media_type` of movie, episode, track or live (never collection or playlist, for which Tautulli asks Plex); `get_libraries_table` (`tautulli_libraries`), Tautulli's own database as of its last library refresh, never `get_libraries`, which asks Plex for every library's counts. Source, v2.19.2: [`api2.py`](https://github.com/Tautulli/Tautulli/blob/v2.19.2/plexpy/api2.py), [`webserve.py`](https://github.com/Tautulli/Tautulli/blob/v2.19.2/plexpy/webserve.py), [`datafactory.py`](https://github.com/Tautulli/Tautulli/blob/v2.19.2/plexpy/datafactory.py), [`libraries.py`](https://github.com/Tautulli/Tautulli/blob/v2.19.2/plexpy/libraries.py), [`pmsconnect.py`](https://github.com/Tautulli/Tautulli/blob/v2.19.2/plexpy/pmsconnect.py) | The API key from Tautulli's settings, sent as the `X-Api-Key` header, which Tautulli reads from v2.18.0 (`api2.py`, `_api_validate`), so it is never in a URL. Tautulli has no read-only key: the key, and a mobile device token, can call every command, including `delete_history`, `sql` and `restart`. If Tautulli has no password set and does not allow public access without one, it refuses an API call from outside its local network (HTTP 403; `webstart.py`). | Addresses (`ip_address`, `ip_address_public`), machine ids, player (device) names, user ids, user names, emails, avatars, file paths, Plex's server id, library artwork (which can be a custom URL), Tautulli's host name, and Tautulli's own error messages. A user is named by their display name only. |
| Maintainerr | `GET /api/settings/version` (the probe: plain text, from Maintainerr's own environment; `0.0.0` is reported as unknown) and `GET /api/collections/overlay-data` with no parameters (`maintainerr_collections`, `maintainerr_pending`): every collection with all its items, from Maintainerr's database alone. Maintainerr 3.4.0 or later. `GET /api/collections` is not used, since for an item without stored ids it asks the media server and TMDB or TVDB; nor are the paging routes, which ask the media server; nor `GET /api/app/status`, which asks GitHub for updates; nor `activate` and `deactivate`, which are GETs that change the media server's collections. An item's due time is computed as the collection worker computes it: `addDate` plus the window in fixed days, for an active collection whose action is not "do nothing" (a quality-profile change is due at once), skipping an item whose rule evaluation failed unless it was added by hand. Not known from the database, so not reported: whether an item is excluded, playing when the worker runs, or, on a media server with a trash (Plex) and for an item only its rule keeps, in the trash or whose trash state the media server leaves unconfirmed; the worker defers such an item to its next run (`readTrashState`). A negative window, which Maintainerr refuses on save (`validateDeletionWindow` in `rules.service.ts`), is reported as unscheduled. The action is the one stored: Radarr's handler runs `unmonitor_delete_existing` on a movie as a delete (`radarr-action-handler.ts`). `overlay-data` answers every item in one response, so the tools fail on an answer past MCParr's 16 MiB response limit. Times are to the day, as Maintainerr records them. Sources: [`collections.controller.ts`](https://github.com/Maintainerr/Maintainerr/blob/v3.34.0/apps/server/src/modules/collections/collections.controller.ts), [`collections.service.ts`](https://github.com/Maintainerr/Maintainerr/blob/v3.34.0/apps/server/src/modules/collections/collections.service.ts), [`collection-worker.service.ts`](https://github.com/Maintainerr/Maintainerr/blob/v3.34.0/apps/server/src/modules/collections/collection-worker.service.ts), [`rules.service.ts`](https://github.com/Maintainerr/Maintainerr/blob/v3.34.0/apps/server/src/modules/rules/rules.service.ts), [`radarr-action-handler.ts`](https://github.com/Maintainerr/Maintainerr/blob/v3.34.0/apps/server/src/modules/actions/radarr-action-handler.ts), [`settings.controller.ts`](https://github.com/Maintainerr/Maintainerr/blob/v3.34.0/apps/server/src/modules/settings/settings.controller.ts) | None: Maintainerr has no inbound authentication. It stores an API key setting but checks no request against it, so anyone who can reach its port can change it: keep it on a trusted network. | Collection descriptions and manual collection names, poster paths (`image_path`), sizes, the media server's collection id, and the ids of the Sonarr, Radarr and quality profiles a collection uses. Maintainerr stores no item titles: an item is named by its TMDB, TVDB and media server ids. |
| Seerr (also Overseerr and Jellyseerr) | `GET /api/v1/request/count` (the probe, and `seerr_request_counts`) and `GET /api/v1/request` with `skip=0` pinned and `take`, `filter` and `mediaType` from closed lists (`seerr_requests`, newest first). `sortDirection` is never sent: Overseerr's validator refuses a parameter its specification lacks, and so `mediaType`, which Overseerr lacks too, is sent only when asked for. `GET /api/v1/status` is not used, since it asks GitHub for updates (Overseerr always does), so the version is not reported. Nor is any search, discovery, movie, TV, person, collection or media endpoint, which can look titles up at TMDB, nor `GET /api/v1/settings/discover/reset`, a GET that clears and rebuilds a table. Seerr 3 and Jellyseerr 2 ask each Sonarr and Radarr configured in them for its quality profiles as they answer `GET /api/v1/request` (cached for an hour): a read, not a search. A request's title is the one a Sonarr or Radarr instance in MCParr stores for its id, from `GET /api/v3/series` or `GET /api/v3/movie`: for TV, its TVDB id in every Sonarr first, then its TMDB id where Sonarr's series records carry one; for a movie, its TMDB id (each library is read once per call, and only when a request needs it; an instance that cannot be read is named, and costs only its titles). Media status 6 means deleted in Overseerr and blocklisted in Seerr and Jellyseerr, but `GET /api/v1/request` never lists a request whose media is blocklisted, so there a 6 is reported as deleted; and Seerr's list of all requests leaves those out. Sources: [`server/routes/request.ts`](https://github.com/seerr-team/seerr/blob/v3.5.2/server/routes/request.ts), [`server/middleware/auth.ts`](https://github.com/seerr-team/seerr/blob/v3.5.2/server/middleware/auth.ts), [`server/routes/index.ts`](https://github.com/seerr-team/seerr/blob/v3.5.2/server/routes/index.ts), [`seerr-api.yml`](https://github.com/seerr-team/seerr/blob/v3.5.2/seerr-api.yml), [Overseerr v1.35.0](https://github.com/sct/overseerr/tree/v1.35.0) | An API key, sent in the `X-Api-Key` header. It acts as the first administrator: there is no read-only or scoped key. | Requesters' and modifiers' emails, Plex and Jellyfin user names and ids, avatars and permissions (a display name that falls back to an email is redacted), the root folder, server, profile and tag ids, the profile name, the media's service, media, Plex and Tautulli URLs, rating key, external service ids and slugs, and `serviceErrors`. |
| Tdarr | `GET /api/v2/status` (the version; it needs no key) then `GET /api/v2/get-nodes` (to check the key), the probe; `GET /api/v2/get-nodes` (`tdarr_nodes`, and the files being worked on now for `tdarr_queue`): the connected nodes, each with its worker limits and workers. Tdarr lists only connected nodes, so a node that is not listed is offline. `POST /api/v2/cruddb` with `data.collection` pinned to `LibrarySettingsJSONDB` and `data.mode` to `getAll`, and no other key (`tdarr_queue`, `tdarr_stats`): the libraries' ids and names. `POST /api/v2/cruddb` with `data.collection` pinned to `FileJSONDB`, `data.mode` to `getById`, and only `data.docID` free (`tdarr_file`, `tdarr_missing_video`; the collection and mode as Tdarr's OpenAPI document lists them, and as Tdarr's own plugins call `getById` with a record's id): one file's record, whose id is its path. `tdarr_file` sends the path it is given, a full path from a root of at most 200 characters, with no `.` or `..` part and no control character (Unicode's Cc; format characters, such as the zero-width joiner in an emoji, are taken, as file names hold them, and the activity log shows them escaped); no MCParr tool returns a full path, only names, so it is copied from Tdarr, and a longer one cannot be asked for. As every tool's arguments are, that path is recorded in the activity log (and so in an export of it), with held values removed; a path `tdarr_missing_video` keeps is sent only as `data.docID`, and no error, result or log line holds it; `tdarr_missing_video` sends a listed suspect's kept path, to drop a suspect whose file Tdarr no longer has (an empty answer, `null` or `{}`: taken as no record, which is not confirmed, as Tdarr's documentation does not say how it answers for a record it does not have; another file's record, or an answer of any other shape, keeps the suspect), one lookup per suspect listed, at most `limit` plus 100 a call. If Tdarr answered a missing record with an error instead, the first such lookup would stop the checks for that call, and `stopped_by` would say so. A suspect is listed unchecked when its path was not kept, once Tdarr has failed during the call, or once 100 lookups have found a file gone; and a file replaced under the same path keeps its record, so it stays listed. `tdarr_file` gives `found` false for the same three answers, and an error for any answer that is not that file's record. No other collection or mode can be sent: `cruddb` also inserts, updates and removes, and other collections hold users, API keys and settings. `POST /api/v2/stats/get-pies` with only `data.libraryId`, one call per library and only with an id Tdarr listed (`tdarr_queue`, `tdarr_stats`; Tdarr 2.24.01 or later): file counts by transcode and health-check status, codec, container and resolution, where a missing category means no files. A file being worked on keeps its `Queued` status, and no answer says which library a worker's file is in, so the queue reports files being processed per instance. `POST /api/v2/client/status-tables` with `data.opts.table` pinned to `table3` (transcodes that failed or were cancelled) or `table6` (health checks that did), `data.start` to 0, `data.filters` and `data.sorts` to empty arrays, and only `data.pageSize` free (`tdarr_failed`, at most 25 a table): the same endpoint rewrites every file record when its `opts` hold `setAll` and `updatedObj`, and another word in place of `status-tables` can act on workers, so both are pinned, and so is every array, as empty. `POST /api/v2/client/status-tables` with `data.opts.table` pinned to `table5` (files whose health check passed), `data.sorts` pinned to exactly `[{"id": "lastHealthCheckDate", "desc": true}]` (newest check first; accepted by Tdarr in one installation's field test, #118), `data.filters` to an empty array, and only `data.start` and `data.pageSize` free (`tdarr_missing_video`): pages of 20 file records, at most 10 a call, each read from 10 rows before where the last stopped, since a file leaving the table moves every later row up. A row is a whole file record (about 2 to 15 KB, mostly probe data); of it MCParr reads the footprint id, file name, library id, the health check's date, and from `ffProbeData` the first video stream that is not a still image: its frame rate (`avg_frame_rate`, else `r_frame_rate`) and its `NUMBER_OF_FRAMES` tag (alone, or with a suffix such as `-eng`, case ignored; a stored probe can lack a tag the file has, so a file without one is compared by rate only). For up to `files` newly checked files a call (default 20, at most 50), one at a time, it lists the file's reports and reads its latest health-check report, and the one before when that did not succeed, and takes the frames and time from its last ffmpeg progress record, as `tdarr_job` does. MCParr keeps, per file, in its database: the footprint id, the check's date, the file's name, its full path (only to ask Tdarr later whether it still has the file: never returned, and not kept when it holds a value MCParr hides, or when it would make the file's entry too large to keep), library id, job id and the numbers, or why it could not judge the file (no health-check report, no successful check, no progress line, nothing to compare, or a report Tdarr no longer has); no report text and no probe data. A file whose stored probe has neither a usable frame rate nor a usable `NUMBER_OF_FRAMES` tag (Tdarr keeps a cut-down probe for some files, with no rate anywhere in it) is never judged: it is counted as nothing to compare, unless an earlier step already stopped it (no report, say) (#171). MCParr also keeps where a scan is: the row to read next, the newest check date of the pass, the check date of the last dated row it went by, and a mark of the last row it went by (a hash of the key Tdarr gives the row, the file's path, or of the whole row if it has none; not the path itself), all from Tdarr's answers (no argument sets them), so the next call goes on from there. Two calls on one instance at once are both correct but mostly judge the same files, doubling the requests to Tdarr: run one at a time per instance (#175). A suspect says the latest successful health check decoded too few frames, which is about the check, not the file: a check that stopped early falls short of the frame tag as missing video does, and a progress record whose frames lag its running time falls short of the rate. In one installation's field report each suspect played back, one of each kind, played in full (#188); play a suspect to confirm. A suspect's `footprint_id` is what `tdarr_job` takes for its job reports, and its `job_id` names one of the jobs listed there; a suspect gives its file's name, not its path, so `tdarr_file` needs the full path copied from Tdarr (#214). A suspect whose report holds ffmpeg's `Too many packets buffered for output stream` warning has `check_held_up` true, as does `tdarr_file` for that check: in FFmpeg's current source (`fftools` on `master`, read for facts only; the version Tdarr bundles was not checked) a progress record's `frame=` counts the first video stream's packets the muxer has taken and its `time=` the furthest any stream reached, and that warning comes from the queue that holds packets until every stream is ready, so the check's own output was held up and a count as low as one frame can be the check's, not the file's (#174); such a file is still listed, and a check judged by an MCParr before 0.2.6 has it null until its next check. The warning is looked for anywhere in the judged report, so a report holding two ffmpeg runs is flagged if either was held up. The scan reads on from a page only if it holds that last row, or a file checked later than that date; any other page, an empty one included, may begin below files the scan has not read, because more files left the table than the overlap covers, and the scan steps back a page. In a table that does not change, the last row is always in the overlap, so rows with no footprint id or date, items that are not file records, and tied dates never hold the scan up, as long as Tdarr returns files checked at the same moment in the same order on each read: an assumption, since Tdarr documents its sort only by the field it sorts on. A page shorter than the 20 rows asked for is taken as the end of the table: an assumption that Tdarr returns as many rows as asked for while it has them, since its source is not public. A table that changes as it is read costs only reading again. A call that judges no file and ends no further through the table than it began says so in `stopped_by`; while the scan is held up, by files leaving faster than it steps back or by that order changing, at least one call in each round of stepping back says so. Items with no key (a row without `_id`, or an item that is not a file record) are told apart only by their content, so two alike could be taken for each other while files leave the table; Tdarr keys every file record by its path, so only a malformed answer has such items. A later call skips files whose check date is unchanged, and a new scan stops at the first file the last completed scan had seen. This rests on a file entering the healthy table with a check date newer than that scan: Tdarr sets the date with each health check, but a file that came back into the table keeping an older date (a database restore, say) would not be judged until it is checked again. Kept files are removed with the instance (or when it is renamed), and a suspect's when a lookup finds its file gone; not when any other file leaves Tdarr's table, so the memory grows with the files a library ever held, up to 100,000 an instance. A full memory evicts nothing: each later call stops at the first new file, says so in `stopped_by` and still lists the suspects it holds; removing the instance, or renaming it, clears its memory at the next hourly prune (or, under `mcparr --stdio` alone, at the next start); the memory belongs to the instance's name, so pointing an instance at another Tdarr, or adding one under a removed instance's name before then, keeps it, and the new server's files checked no later than the kept pass are not judged until they are checked again (rename the instance to start afresh); a file that leaves stays counted with its last check's date until it would be listed as a suspect: Tdarr is asked first whether it still has the file, and one it no longer has is dropped, with what was kept of it. A refusal about one file (a 4xx other than 401, 403, 407 or 429), an answer too large to read or one not in the expected shape counts that file as a report Tdarr no longer has, and the scan goes on; any other failure stops the call, and the next one goes on from that file. Rows with no footprint id or check date are counted, not judged. `POST /api/v2/list-footprintId-reports` with only `data.footprintId` (`tdarr_failed`, `tdarr_job`, `tdarr_missing_video`): the names of one file's job reports, `<footprint>()<version>()<kind>()<jobId>()<start>.txt`, as Tdarr's own plugins read them; a name of another form or of another file is left out. `GET /api/v2/job-reports/{jobId}` with a job id from such a name (`tdarr_failed`, `tdarr_job`, `tdarr_missing_video`; in Tdarr 3.12.00's document, and its first version is not confirmed): one report's text and job record (outcome, start and end); `tdarr_job` returns the last lines of each report, at most 500 a job and 160 KiB of JSON in all, the latest job's first, so that its result stays under the server's 256 KiB limit. Tdarr stores no error message for a failed file, so a failure's error is the last line that names an error or a failure in its latest report of the check that failed (the kind in the report's name, read as `transcode` or `healthcheck`: Tdarr does not document how it spells the kind there, but every report name in one installation's field report used exactly these two, in lower case (#137); when no report's kind reads as either, its latest report), and none when that job's outcome says it succeeded or was not required, or it has no such report; in `tdarr_job`, a job whose outcome says it succeeded (`Transcode success`, `Success`, `Successfully transcoded`; not one that also says no, not, never, fail, fails, failed, failure, failures, error, errors, cancelled or canceled, as `Not successful` or `Did not complete successfully`), or whose whole outcome is `Not required` (Tdarr's outcome when a flow decides a file needs no transcode, as in one installation's field report, #150), has none; and from the last ffmpeg progress record in a report (from a `frame=` to the line's end, holding `fps=`, as `frame= … fps= … time=…`) `tdarr_job` gives the frames decoded, the running time reached and their ratio (`implied_fps`), each null when the report has no such line or time: a ratio far below the file's frame rate suggests missing video, read with the job's outcome, since an interrupted job stops early; only the last 5,000 lines of a report are searched, each in its first 2,048 characters. Report lines, and the error line taken from them, are cut to 2,048 characters and reduced before they are redacted and fenced: the job, node and worker that wrote a line (`<job>:Node[…]:Worker[…]:`) are removed, any other `Node[…]` or `Worker[…]` name is blanked, and the node or worker a job is sent to is removed with the rest of its line (after `sending job to Node relay:` or `sending job to worker:`); a node's configuration (from the line's first `{` before `"nodeName"`, or from `"nodeName"`, to the line's end) and a flow function's source (a string under a `"code"` key that starts its line, when it starts with `//` or `/*` or holds an escaped line break, to the line's end) are left out; a path from a root (`/`, `\`, a drive such as `C:\`, or a network path such as `\\server\share\` or `//server/share/`) keeps only its last part (a file's name), whether it is quoted or, without spaces, unquoted, so an unquoted path with spaces can keep some of its folders, and a relative path (`media/tv/…`, `~user/…`), a `file://` URL and a path straight after a colon (`path:/media/…`) are kept; and Tdarr's file record (`fileVfileVersionLogJSONString:` and what follows) is left out. They still hold the commands Tdarr wrote. Flow names are not read: they are kept in `FlowsJSONDB` beside each flow plugin's inputs, which can hold another app's API key. Not used: `read-job-file`, `search-job-reports`, `search-db`, the node protocol, and every endpoint that scans, requeues, restarts, updates or deletes, such as `scan-files`, `set-all-status`, `update-node`, `restart-ui` (a GET) and `updater/check`. Tdarr's server is closed source and documents few answers: shapes are from its OpenAPI document and from public clients, read leniently, and a start time's unit (seconds or milliseconds) is told by its size. Sources: [Tdarr's API documentation](https://docs.tdarr.io/docs/api), [authentication](https://docs.tdarr.io/docs/other/authentication), [Tdarr 3.12.00's OpenAPI document](https://github.com/OrellBuehler/tdarr-mcp/blob/30c60a8f559a734bbd35db6ecd831279b3883bbd/tdarr-openapi.json) (as kept by an MIT-licensed client), [Homarr's Tdarr integration](https://github.com/homarr-labs/homarr/blob/0589fc3c2b983717ea3db91e5065db0ca69e8036/packages/integrations/src/media-transcoding/tdarr-integration.ts) and [tdarr-exporter](https://github.com/homeylab/tdarr-exporter/blob/b86527e0d97f871b53786e9541a51c087b9cd086/README.md), read for facts only | An API key, sent in the `x-api-key` header, or none when Tdarr's authentication is off (it is on by default from Tdarr 3.00.00). A key can call every endpoint: there is no read-only or scoped key. | Node addresses (`remoteAddress`), each node's `config` (server address and port, process id, path translators), worker process ids, the folders of a worker's file (only its name is kept), plugin ids, resource stats, the libraries' folders, cache, output and flow ids, anything from another `cruddb` collection, a failed file's record beyond its name, library, status, time and footprint id (no `ffProbeData` or history), a file's record beyond what `tdarr_missing_video` and `tdarr_file` read (its probe data is read for the video stream's codec, frame rate and frame tag only, and never returned whole or kept; its path, kept by `tdarr_missing_video`, is never returned), and a report's file name, download path, node names and job record beyond its status and times; in report lines, folder paths (see the limit above), node and worker names in the line forms described above, a node's configuration, a flow function's code that reads as source (see the limit above), and Tdarr's file record. |
| ReadMeABook | `GET /api/version` (the version, from ReadMeABook's environment; it needs no token) then `GET /api/requests` with `take=1` (to check the token), the probe; `GET /api/requests` (`readmeabook_requests`, and `stack_find` with `take=100` only): stored requests, newest first, from ReadMeABook's database alone, with its counts by status group. Only `take` (at most 100, ReadMeABook's own cap), `status` (a group: active, waiting, completed, failed or cancelled) and `type` (audiobook or ebook) are sent; never `cursor`, `myOnly` or a literal status. Checking a token records when it was last used, in ReadMeABook's own database. `GET /api/health` is not used: its error answer quotes the database's error. Nothing that reaches Audible (`/api/audiobooks/*`, `/api/authors/*`, `/api/series/*`), Prowlarr (`/api/admin/settings/prowlarr/indexers`) or a download client (`/api/admin/downloads/active`) is on the list. Status `warn` is in ReadMeABook's schema and in none of its groups; what sets it is not confirmed. Sources, v1.4.0: [`src/app/api/requests/route.ts`](https://github.com/kikootwo/ReadMeABook/blob/v1.4.0/src/app/api/requests/route.ts), [`src/app/api/version/route.ts`](https://github.com/kikootwo/ReadMeABook/blob/v1.4.0/src/app/api/version/route.ts), [`src/lib/middleware/auth.ts`](https://github.com/kikootwo/ReadMeABook/blob/v1.4.0/src/lib/middleware/auth.ts), [`src/lib/constants/api-tokens.ts`](https://github.com/kikootwo/ReadMeABook/blob/v1.4.0/src/lib/constants/api-tokens.ts), [`prisma/schema.prisma`](https://github.com/kikootwo/ReadMeABook/blob/v1.4.0/prisma/schema.prisma) (AGPL-3.0, read for facts only) | An API token (`rmab_...`, Settings, API tokens), sent as `Authorization: Bearer`. A token is not read-only: ReadMeABook allows a token a short list of endpoints, among them `POST /api/requests` (a new request, which starts a search) and a request's cancel, so only MCParr's request list keeps it to reads. An admin-role token lists every user's requests; a user-role token, its own. | Requesters (Plex user names, emails, ids), error messages (they can quote a download client or indexer), the selected release (it can hold a download URL with a passkey), custom search terms, file paths, ASINs, Plex and Audiobookshelf ids, narrators, covers and descriptions. |
| Shelfmark | `GET /api/stats` (the probe, and `shelfmark_stats`): counts of Shelfmark's request and download history rows, read on a read-only database connection, with no titles or user names. Shelfmark reports no version to this key. No title is read, by choice: MCParr holds only the read-only key, which Shelfmark lets reach `/api/stats` alone. With authentication on, Shelfmark's only other credentials are a user's sign-in (through any of its login methods) and the admin key, which its documentation calls root-equivalent, since an admin can set a script the server runs. Among the endpoints with titles that are not used, `GET /api/activity/snapshot` and `GET /api/status` (the download lists) also write delivery states to Shelfmark's database as they answer and can reopen a failed request; others, such as `GET /api/queue/order`, `GET /api/requests`, `GET /api/admin/requests` and `GET /api/activity/history`, read only. Also not used: `GET /api/health` (no version), `GET /api/localdownload` (a downloaded file), the other `/api/admin/*` routes (users and settings), `GET /api/restart` (a GET that ends the process), `GET /api/debug`, and every endpoint that searches release sources or metadata providers or fetches a URL (`/api/releases`, `/api/metadata/*`, `/api/covers/*`). Sources, v1.8.0: [`docs/api-access.md`](https://github.com/calibrain/shelfmark/blob/v1.8.0/docs/api-access.md), [`shelfmark/core/auth_middleware.py`](https://github.com/calibrain/shelfmark/blob/v1.8.0/shelfmark/core/auth_middleware.py), [`shelfmark/core/stats_routes.py`](https://github.com/calibrain/shelfmark/blob/v1.8.0/shelfmark/core/stats_routes.py), [`shelfmark/core/stats.py`](https://github.com/calibrain/shelfmark/blob/v1.8.0/shelfmark/core/stats.py), [`shelfmark/core/activity_routes.py`](https://github.com/calibrain/shelfmark/blob/v1.8.0/shelfmark/core/activity_routes.py), [`shelfmark/core/request_routes.py`](https://github.com/calibrain/shelfmark/blob/v1.8.0/shelfmark/core/request_routes.py) (MIT, read for facts) | The read-only key (`SHELFMARK_API_KEY_READONLY`), sent as `X-Api-Key`: Shelfmark lets it reach `GET /api/stats` and nothing else, and refuses it any write. Never give MCParr the admin key (`SHELFMARK_API_KEY`), which can do anything (if it were, MCParr's request list would still send only `GET /api/stats`). With Shelfmark's authentication off, no key is needed and none is checked. The first Shelfmark release with the read-only key is not confirmed (it is in v1.8.0). | Everything but the counts: Shelfmark's answer has no titles or user names. |
| Calibre-Web (also Calibre-Web Automated) | Through OPDS only. `GET /opds/stats` (the probe, `calibreweb_stats`, and the total of `calibreweb_recent`): counts of books, authors, tags and series in Calibre's database; `GET /opds/new` with no parameter (`calibreweb_recent`): the first page of the most recently added books, as many as Calibre-Web's books-per-page setting (60 by default); `GET /opds/search` with only `query` (`calibreweb_find`): the books in Calibre's own database that the user may see and that match, by title, author, tag, series or other field, in one feed, asking no external provider. A book's `updated` time is the feed's: in Calibre-Web its last metadata or cover change, in Calibre-Web Automated its date added. No OPDS route reports Calibre-Web's version, and its `/stats` page needs a browser login, so the version is not reported. Not used: `/opds/download/...`, which records the download in Calibre-Web's own database, and `/opds/hot`, which can delete download records as it answers; covers, which Calibre-Web Automated renders and caches on request; `/opds/search/<term>`, which reads `RAW_URI`, a WSGI server variable that not every server sets; the metadata search (`/metadata/*`), which asks external providers; and the updater, which asks GitHub. `calibreweb_ingest` sends no request: it lists Calibre-Web Automated's ingest folder from a read-only mount named in the instance's optional `ingest_folder` option, giving each regular file's path in the folder, size and last change, up to 8 subfolders down and 20,000 entries, and following no link. A name ending in one of Calibre-Web Automated's temporary suffixes (`.crdownload`, `.download`, `.part`, `.uploading`, `.temp`) is reported as partial, and its `.cwa.json` and `.cwa.failed.json` manifests as manifests. Calibre-Web Automated usually removes a file after processing it; it keeps, for example, a file of a format its settings ignore. Its processing state is in its config folder, which MCParr does not read, so a file being imported is not told from one waiting. A feed is parsed with `defusedxml`, refusing any DTD or entity; a feed that is not well-formed Atom (a custom comments column can hold raw HTML) is an error. Sources, Calibre-Web 0.6.28: [`cps/opds.py`](https://github.com/janeczku/calibre-web/blob/0.6.28/cps/opds.py), [`cps/usermanagement.py`](https://github.com/janeczku/calibre-web/blob/0.6.28/cps/usermanagement.py), [`cps/main.py`](https://github.com/janeczku/calibre-web/blob/0.6.28/cps/main.py) (the rate limit), [`cps/templates/feed.xml`](https://github.com/janeczku/calibre-web/blob/0.6.28/cps/templates/feed.xml); Calibre-Web Automated v4.0.8: [`cps/opds.py`](https://github.com/crocodilestick/Calibre-Web-Automated/blob/v4.0.8/cps/opds.py), [`cwa-ingest-service/run`](https://github.com/crocodilestick/Calibre-Web-Automated/blob/v4.0.8/root/etc/s6-overlay/s6-rc.d/cwa-ingest-service/run), [`scripts/ingest_processor.py`](https://github.com/crocodilestick/Calibre-Web-Automated/blob/v4.0.8/scripts/ingest_processor.py) (GPL-3.0, read for facts only) | A Calibre-Web user name and password, sent as HTTP Basic authentication. Make a user for MCParr with no rights beyond viewing: no download, upload, edit or admin right is needed. Calibre-Web limits OPDS to three requests a minute for each user name and clears the count on a successful login, so a real user is needed, not the anonymous Guest, whose count is never cleared. Calibre-Web Automated records an OPDS call in its own activity log (`cwa.db`) when it already knows the user, from a session or a reverse-proxy login header; that is an access record and changes no book. `calibreweb_recent`'s total is the library's book count from `/opds/stats`, which does not apply a user's visibility limits. | Comment text, tags, series, ratings, languages, publishers, custom columns, cover and download links, and the library's title. A book is identified by its Calibre id and UUID. |
| Docker (optional) | Through a socket proxy that passes only reads to the Docker Engine API; MCParr never mounts the Docker socket. `GET /version` (the probe): the Engine's `Version`. `GET /containers/json?all=true` (`docker_containers`): every container, running or not, with its name, image (an image pinned by digest, `name@sha256:…`, or named by its id, `sha256:…`, has the digest returned whole in `image_digest`, since a digest is public and says exactly what runs; any other hex in the name is still redacted), state, Docker's status summary, creation time, Compose project and service labels, and each port's container port, published host port and protocol. `GET /containers/{name}/json` (`docker_container`): one container's image and its digest, as above, state, exit code and error, whether it ran out of memory, start and finish times, restart count and policy, health status, failing streak and last three checks (their output redacted), Compose project and service, network names, and each mount's destination inside the container, type and whether it is writable. `GET /containers/{name}/logs?stdout=true&stderr=true&timestamps=true&tail=N` (`docker_logs`, with the inspection before it): up to 500 of a container's last log lines, each with its time and stream, redacted and fenced, fitted to the result size from the newest. `docker_logs` reads only a container named in the instance's `log_containers` option (empty by default, so none), and only when Docker's inspection gives that exact name, so an id or id prefix that resolves to a container is refused. A container with a TTY writes its log as one stream, so its lines have no stream; any other is read as Docker's multiplexed frames, and an answer that is not one is an error. `follow` is never sent. The Engine API documents logs for the `json-file` and `journald` logging drivers. The paths carry no API version, so the Engine answers at its current version; the specification calls that deprecated, to be removed in a future release, and the specification of Engine 29.10.2 (API 1.57) still documents it. Not used: everything else, including `/containers/{id}/archive` and `/export` (a container's files), `top`, `stats`, `changes`, `exec`, `/images`, `/info`, `/events`, `/volumes` and `/secrets`. A log is split at `\n` only, and only the last lines asked for are read, each cut to 8 KiB, so a log of progress-bar `\r` separators or one huge line costs no more than its size. Sources: the Engine API specification, `api/swagger.yaml`, at [v27.5.1](https://github.com/moby/moby/blob/v27.5.1/api/swagger.yaml) (API 1.47), [v28.0.0](https://github.com/moby/moby/blob/v28.0.0/api/swagger.yaml) (API 1.48) and [docker-v29.10.2](https://github.com/moby/moby/blob/docker-v29.10.2/api/swagger.yaml) (API 1.57) (Apache-2.0) | No credential: the proxy is the boundary. With [Tecnativa's docker-socket-proxy](https://github.com/Tecnativa/docker-socket-proxy) (Apache-2.0), set `CONTAINERS=1` and leave `POST=0`, so it passes only `GET` and `HEAD`; `VERSION` is granted by default. That proxy still answers reads MCParr never sends, such as a container's environment and `/containers/{id}/archive`, which copies files out of a container, so let only MCParr reach it: put both on a network of their own and do not publish the proxy's port. MCParr's request list, not the proxy, limits it to the four reads above. | A container's environment, command, entrypoint and arguments, its labels other than Compose's project and service, mounts' host paths, published ports' host addresses, network addresses, and container ids. |
| Uptime Kuma | `GET /metrics` (the probe, and `kuma_status`): Kuma's Prometheus text. For each monitor, `monitor_status` (1 up, 0 down, 2 pending, 3 maintenance), `monitor_response_time` and, for a monitor that checks a certificate, `monitor_cert_is_valid` and `monitor_cert_days_remaining`, labelled with its name and type (and its id from Kuma 2.0). The version is the `app_version` metric that Kuma's `prometheus-api-metrics` library (Apache-2.0) adds from Kuma's `package.json` (at the 2.0.2 tag that file says 2.0.1, so that is what is reported). Kuma sets a monitor's metrics at its heartbeats and removes them when it stops, so a paused monitor, and one with no heartbeat yet, is not listed; before 2.0 the labels carry no id, so two monitors with the same name, type, URL, host and port share one entry. Not used: the socket.io interface, which can change monitors, and other routes such as `/api/push/...`, which records a heartbeat, and status pages and badges. Sources, Uptime Kuma 1.23.16 and 2.0.2 (MIT): [`server/server.js`](https://github.com/louislam/uptime-kuma/blob/2.0.2/server/server.js), [`server/auth.js`](https://github.com/louislam/uptime-kuma/blob/2.0.2/server/auth.js), [`server/prometheus.js`](https://github.com/louislam/uptime-kuma/blob/2.0.2/server/prometheus.js); [`prometheus-api-metrics` 3.2.1](https://www.npmjs.com/package/prometheus-api-metrics/v/3.2.1) `src/metrics-middleware.js` | An API key (Settings, API Keys), sent as the HTTP Basic password with an empty user name. In 1.23.16 and 2.0.2, `/metrics` is the only route that checks an API key, so the key reaches nothing else. With Kuma's authentication off, no key is needed. Until a first API key is created, Kuma checks a user name and password at `/metrics` instead, so create one. A key can be given an expiry date and can be switched off in Kuma. Kuma allows 60 API requests a minute in all, shared with any Prometheus scraper. | Each monitor's URL, host name and port (a URL can hold a credential), and every other metric. |

Kinds that read files from a mount (qbit_manage, Kometa, Recyclarr and Calibre-Web's ingest folder)
read in a worker thread that a tool call leaves behind when it ends: at the call's deadline (120
seconds), the call is reported as timed out even if a hung network mount still holds the read. At
most 8 such reads run at once across MCParr, counting those under way and those left behind; past
that, a file kind's tool fails at once with `FileReadsStuckError` until one ends, while every other
tool and MCParr's own work go on. The interface's Test checks those paths the same way and reports
an error if they do not answer within 15 seconds (#190). A read left behind ends only when the mount
does, and MCParr waits for it when it exits: mounting NFS `soft`, with a `timeo` and `retrans` you
can wait out, bounds both (#72, #186).

## Development

```sh
uv sync
uv run ruff check . && uv run ruff format --check .
uv run mypy
uv run pytest
uv run python scripts/check_hygiene.py
```

The web interface is a React and TypeScript (strict) app in `ui/`, built with Vite into
`src/mcparr/web/static/`, which ships inside the package and is not committed:

```sh
cd ui
npm ci
npm run build                        # type-check, then build into the package
npx playwright install chromium      # once
npm run test:e2e                     # end-to-end tests against a real server
```

`npm run dev` serves the interface with hot reload and sends `/api` to a server on port 9797; start
that server with `MCPARR_ALLOWED_ORIGINS=http://localhost:5173` so the dev page's changes pass the
Origin allowlist.

A release is a pull request that sets `version` in `pyproject.toml` (then `uv lock`) and adds the
version's notes to `CHANGELOG.md`, and, once it is merged, a tag `vMAJOR.MINOR.PATCH` on that commit
of `main`. The Release workflow refuses a tag that is not on `main`, does not match the version or
has no notes. It then publishes, in order:

1. **The image.** It builds and smoke-tests the image and checks the version it reports, then builds
   both platforms, pushes them and attests them (`scripts/release_image.sh`).
2. **PyPI.** It builds the sdist and the wheel (`scripts/release_dists.sh`), installs each, checks
   that each serves the interface, then attests them and uploads them to PyPI by trusted publishing,
   from the `pypi` environment.
3. **The GitHub Release,** with the notes (`scripts/release_notes.sh`) and the two files.

A pull request that changes the release's build runs every build and check without publishing, as
the scripts do on a machine with Docker, uv and Node.js.

Contributors and AI agents follow [`AGENTS.md`](https://github.com/dadcoachengineer/mcparr/blob/main/AGENTS.md).

## Security

See [`SECURITY.md`](https://github.com/dadcoachengineer/mcparr/blob/main/SECURITY.md).

## License

MIT, see [`LICENSE`](https://github.com/dadcoachengineer/mcparr/blob/main/LICENSE). Third-party notices are in [`THIRD_PARTY_NOTICES`](https://github.com/dadcoachengineer/mcparr/blob/main/THIRD_PARTY_NOTICES).

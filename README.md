<img src="https://raw.githubusercontent.com/dadcoachengineer/mcparr/main/ui/public/favicon.svg" alt="MCParr's mark" width="64" height="64">

# MCParr

**Agentic ops for your media.** [mcparr.com](https://mcparr.com/)

MCParr connects your AI assistant to your self-hosted media stack. Ask why a show never showed up in
Plex, and it checks Sonarr, the download queue, qBittorrent and Plex in one go, and tells you where
things stalled. It's an open-source MCP server for 32 apps, from the arrs to Tdarr and Calibre-Web.

**It reads, and changes only what you switch on.** MCParr reads what your apps have already stored.
Reading sends no request that makes an app search an indexer, contact a tracker or rescan a
library. MCParr can also make a few changes, such as turning monitoring of a Sonarr series on or off,
setting the category or tags of one torrent in qBittorrent, restarting a container you list, or
approving or declining a pending request in Seerr. Each change is off by default, and MCParr asks
you in the conversation before it, unless you let the assistant confirm; some changes always need a
person.
Sonarr, Radarr and Lidarr may download things, or drop or unmatch a waiting download, because of a
change, and other tools may act on a category or tag. A
container you restart does what it does at startup, such as contacting trackers or indexers or
scanning its library. Read
[Changes](https://github.com/dadcoachengineer/mcparr/blob/main/docs/changes.md) first.

> **Public beta.** Every planned service is built. Tests run against recorded
> fixtures, never a live service, and releases have also been run against one self-hosted stack.
> Beta testers with different setups are very welcome: see [Help](#help-and-beta-testing).

<img src="https://raw.githubusercontent.com/dadcoachengineer/mcparr/main/docs/media/demo.webp" alt="Claude Desktop answering five questions through MCParr, on example data: why an episode isn't in Plex, why its download stalled, who's waiting for it, what else is broken, and what's downloading. The waits are sped up." width="720">

*A real Claude Desktop session on example data, with the waits sped up. With sound on
[mcparr.com](https://mcparr.com).*

## What you can ask

Questions that take more than one app. The tools that answer them read what each app has stored,
and your assistant puts the answers together.

| Ask | The apps it goes through, and what each tells it |
|---|---|
| *Why isn't my episode there?* | Sonarr says the episode is downloading. SABnzbd says the same download is paused, and a queue says when no news server is switched on. |
| *What can I delete that nobody has watched?* | Plex, Jellyfin or Emby for the item and its play marks, Tracearr or Tautulli for the history, Radarr for the size. If it could not read every user, it says so and never calls a title unplayed. |
| *Who asked for this, and did they watch it?* | Seerr for the request, Tracearr or Tautulli for the plays and how far they got. MCParr gives the person one code in both, so the plays match, also when names are hidden. |
| *Which release did this file come from, and what did Tdarr do to it?* | Radarr or Sonarr for the grab and the file, autobrr for the release, qBittorrent for the download (Sonarr, Radarr, Lidarr and the download clients name it by one code; autobrr does not), Tdarr by the file's name, even if its ending changed, and its job report for what it did. |
| *Is everything fine with my stack?* | `stack_health` gives each app's own health warnings, and your assistant then looks at the Docker container behind an app that does not answer. |

Also: how much space do finished downloads hold that still seed? Why did this transcode fail? Is an
indexer down?

**New in 0.9.0:** a simpler page for changes, which can turn themselves off after 1, 4 or 24 hours.
MCParr can change monitoring, quality profiles and tags in Sonarr, Radarr and Lidarr, set a
torrent's category and tags in qBittorrent, restart a container and decline a request, each off
until you switch it on. Not every program can show the question MCParr asks
([which can](https://github.com/dadcoachengineer/mcparr/blob/main/docs/changes.md#which-programs-can-show-the-question)).

## Quickstart

**1. Run it** with Docker Compose, on the machine your assistant runs on. The image runs as user
`10001`, so make its data directory first:

```sh
mkdir mcparr && sudo chown 10001:10001 mcparr
```

Then save this as `compose.yaml` and run `docker compose up -d`:

```yaml
services:
  mcparr:
    image: ghcr.io/dadcoachengineer/mcparr:0.9
    container_name: mcparr
    restart: unless-stopped
    ports:
      - "127.0.0.1:9797:9797"
    volumes:
      - ./mcparr:/config
    security_opt:
      - no-new-privileges:true
    read_only: true
```

The last two lines are optional hardening; the
[install notes](https://github.com/dadcoachengineer/mcparr/blob/main/docs/install.md) say what
they do.

**2. Sign in.** Open `http://localhost:9797`. The first start writes a one-time setup token:

```sh
docker exec mcparr cat /config/setup-token
```

Enter it and choose a password. (Or run `docker exec -it mcparr mcparr admin create`.)

**3. Add your apps.** On the Instances page, click **Add instance**. Give each app its address and
API key, then click **Test**. Test sends only that app's read-only probe, listed in
[`docs/services.md`](https://github.com/dadcoachengineer/mcparr/blob/main/docs/services.md). Keys
are never shown again.

MCParr hides every password, key and token that it stores from your assistant, and no setting shows
one. At first it hides addresses, email addresses and user names as well. On the Tools and Masking
page, you choose what each app may show.

**4. Connect your assistant.** Pick one:

- **Claude Code, over HTTP.** Switch on the HTTP transport in Settings, General, then make a
  bearer token on Home (it is shown once). Then:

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

  The stdio process runs in the container beside the server and shares its data directory. It never
  makes changes. Without
  Docker, use `"command": "uvx"` and `"args": ["mcparr", "--data-dir", "/path/to/mcparr", "--stdio"]`.
  If Claude Desktop cannot find `docker` or `uvx`, give the command's full path (`which docker`).
  ([Connecting local servers to Claude Desktop](https://modelcontextprotocol.io/quickstart/user))

- **Any other MCP client** that speaks Streamable HTTP: the endpoint is `/mcp`, with the header
  `Authorization: Bearer <token>`. A client that starts its server itself runs `mcparr --stdio`.

Then ask: *"Is anything in my media stack unhealthy?"*

Reaching MCParr from another machine, reverse proxies, PyPI, upgrades and every setting are in
[Installing and running MCParr](https://github.com/dadcoachengineer/mcparr/blob/main/docs/install.md).

## The web interface

MCParr's web interface is where you connect your apps, see how each one is doing, choose what each
tool may request and what it shows, switch changes on, and check every call your assistant made.
These show example data.

<img src="https://raw.githubusercontent.com/dadcoachengineer/mcparr/main/site/assets/screenshots/home-dark.png" alt="Home in the dark theme: four figures (19 of 20 apps answer, 1 warning, 38 calls in 24 hours, 112 of 114 tools on), a Needs attention table with an error for qBittorrent, which can't be reached, and a warning for Radarr HD, then the apps by group with their state, and the steps to connect an assistant." width="720">

*Home: what needs attention.*

<img src="https://raw.githubusercontent.com/dadcoachengineer/mcparr/main/site/assets/screenshots/instances-dark.png" alt="The Instances page in the dark theme: cards for example instances, among them Sonarr, Radarr HD, Lidarr, Transmission, Deluge, SABnzbd, NZBGet, Jellyfin, Emby and Tracearr, each with a state: Working, Radarr HD with one report, Radarr 4K switched off, and qBittorrent that can't be reached. Some have a friendly name, such as Docker host." width="720">

*Instances: every app and how it is doing.*

<img src="https://raw.githubusercontent.com/dadcoachengineer/mcparr/main/site/assets/screenshots/tools-dark.png" alt="The Tools and Masking page in the dark theme: a search for Sonarr that lists the apps it finds, with Sonarr open: its tools with an on switch each, a description, and how many requests each sends." width="720">

*Tools and Masking: what each app may do.*

<img src="https://raw.githubusercontent.com/dadcoachengineer/mcparr/main/site/assets/screenshots/activity-dark.png" alt="The Activity page: a table of example tool calls with time, tool, instance, client, arguments, outcome, duration and result size. A failed qbittorrent_torrents call shows the reason unreachable under its error." width="720">

*Activity: every call, and why one failed.*

## Services

| Area | Apps |
|---|---|
| Library managers | Sonarr, Radarr, Lidarr, Bazarr, Recyclarr |
| Indexers and grabs | Prowlarr, autobrr |
| Download | qBittorrent, Deluge, SABnzbd, NZBGet, qbit_manage, Transmission, FlareSolverr, MouseHole |
| Requests and cleanup | Seerr (also Overseerr and Jellyseerr), Maintainerr |
| Media server and stats | Plex, Jellyfin, Emby, Tautulli, Tracearr, Kometa, Threadfin |
| Transcoding | Tdarr |
| Books | ReadMeABook, Shelfmark, Calibre-Web (also Calibre-Web Automated), OpenAudible |
| Platform (optional) | Docker (through a socket proxy), Uptime Kuma, Nginx Proxy Manager |

You can run more than one of an app, like a second Radarr for 4K. Exactly what each tool reads, the
least-privileged key it needs, and what it never returns are in
[`docs/services.md`](https://github.com/dadcoachengineer/mcparr/blob/main/docs/services.md). The
Tools and Masking page shows each tool's requests.

MCParr has 121 tools across these 32 apps, and your assistant only sees the tools that are switched
on and have an enabled instance of their app. A fresh server with no apps connected offers just
`stack_health`, `stack_find` and `stack_timeline`, and each app's tools appear when you add and
enable an instance of it. So an MCP directory that scans an unconfigured server, like Glama, lists
3 tools. The full list is in
[`docs/services.md`](https://github.com/dadcoachengineer/mcparr/blob/main/docs/services.md). The
tools that make changes are not in that count. Each is offered only once you
[switch it on](https://github.com/dadcoachengineer/mcparr/blob/main/docs/changes.md#switching-it-on).

## What's next

More fixes, each a named change that is off until you switch it on, like rescanning one item or
requeueing one file. Each previews first, is confirmed and is recorded. No general write access, no
arbitrary API calls, and no season, series or library searches. Planned, with
no date yet ([`docs/PRD.md`](https://github.com/dadcoachengineer/mcparr/blob/main/docs/PRD.md) section 11).

## Documentation

- [Installing and running MCParr](https://github.com/dadcoachengineer/mcparr/blob/main/docs/install.md): the container image, PyPI, reverse
  proxies, the data directory and the command line
- [The web interface](https://github.com/dadcoachengineer/mcparr/blob/main/docs/web-interface.md): signing in, instances, tools, activity and
  settings
- [Services](https://github.com/dadcoachengineer/mcparr/blob/main/docs/services.md): what every tool reads, and the credential it needs
- [Changes](https://github.com/dadcoachengineer/mcparr/blob/main/docs/changes.md): switching a change on, and what its answers mean
- [Log export](https://github.com/dadcoachengineer/mcparr/blob/main/docs/log-export.md): sending logs to a syslog collector
- [The hard rules](https://github.com/dadcoachengineer/mcparr/blob/main/docs/PRD.md#6-hard-rules) (R1 to R7), each proved by a test
- [`CHANGELOG.md`](https://github.com/dadcoachengineer/mcparr/blob/main/CHANGELOG.md): what changed in each release
- Listings: [MCParr on Glama](https://glama.ai/mcp/servers/dadcoachengineer/mcparr), where you can
  browse its tools and their quality score, and the official
  [MCP Registry](https://registry.modelcontextprotocol.io/v0/servers?search=io.github.dadcoachengineer/mcparr)
  as `io.github.dadcoachengineer/mcparr`.
  [![MCParr on Glama](https://glama.ai/mcp/servers/dadcoachengineer/mcparr/badges/score.svg)](https://glama.ai/mcp/servers/dadcoachengineer/mcparr)

## Help and beta testing

Questions go to [Discussions](https://github.com/dadcoachengineer/mcparr/discussions), bugs to the
[issue forms](https://github.com/dadcoachengineer/mcparr/issues/new/choose). If you're testing the
beta, the [beta tester guide](https://github.com/dadcoachengineer/mcparr/blob/main/docs/beta-testing.md) says what to try and how to report it.
[`SUPPORT.md`](https://github.com/dadcoachengineer/mcparr/blob/main/SUPPORT.md) lists where everything goes.

## Contributing, security and license

[`CONTRIBUTING.md`](https://github.com/dadcoachengineer/mcparr/blob/main/CONTRIBUTING.md) covers building, testing and releases, and AI agents
follow [`AGENTS.md`](https://github.com/dadcoachengineer/mcparr/blob/main/AGENTS.md). The [code of conduct](https://github.com/dadcoachengineer/mcparr/blob/main/CODE_OF_CONDUCT.md) applies
everywhere. Report a vulnerability as [`SECURITY.md`](https://github.com/dadcoachengineer/mcparr/blob/main/SECURITY.md) says.

MIT, see [`LICENSE`](https://github.com/dadcoachengineer/mcparr/blob/main/LICENSE). Third-party notices are in
[`THIRD_PARTY_NOTICES`](https://github.com/dadcoachengineer/mcparr/blob/main/THIRD_PARTY_NOTICES).

<!-- mcp-name: io.github.dadcoachengineer/mcparr -->

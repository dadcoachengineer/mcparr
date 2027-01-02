# Installing and running MCParr

The [Quickstart](../README.md#quickstart) gets you running with Docker Compose. This page covers
everything else: the container image in detail, installing from PyPI, the data directory, reaching
MCParr from another machine, and the command line.

## The container image

Each release is published as `ghcr.io/dadcoachengineer/mcparr`, for `linux/amd64` and
`linux/arm64`. It's tagged with its version (`0.10.0`), its minor version (`0.10`, which moves to that
minor version's newest release) and `latest`. Each image carries a signed build provenance
attestation, which the GitHub CLI checks:

```sh
gh attestation verify oci://ghcr.io/dadcoachengineer/mcparr:0.10.0 --owner dadcoachengineer
```

**Upgrading.** A minor-version tag never moves to the next minor version: to go from 0.5 to 0.6,
change the tag. Read [Upgrading to 0.10.0, and going back](#upgrading-to-0100-and-going-back). Coming
from 0.8 or older, also read
[Upgrading to 0.9.0, and going back](#upgrading-to-090-and-going-back), from 0.7 or older
[Upgrading to 0.8.0, and going back](#upgrading-to-080-and-going-back), and from 0.6 or older
[Upgrading to 0.7.0, and going back](#upgrading-to-070-and-going-back). Release 0.4.0 uses the data directory of 0.3.0 as it is. Release 0.4.1 opens that of
0.4.0 and adds a `seq` column to its table of rejected logins in place, keeping the schema version.
0.4.0 can still use the database afterwards: it names the columns it writes and never reads the new
one. It refuses a `config.yaml` in which a Tdarr instance sets `time_zone`, new in 0.4.1, so remove
that option before going back. Release 0.4.2 opens the data directory of 0.4.1 and adds a table of
login leases when it opens the database, keeping the schema version. 0.4.1 can still use the
database afterwards and ignores that table, and 0.4.2 adds no configuration options. Release 0.4.3
opens the data directory of 0.4.2 and, when it opens the database, adds two columns to the activity
table for each call's transport and client address, keeping the schema version. 0.4.2 can still use
the database afterwards: it names the columns it reads and writes, and its new rows have no
transport or address. 0.4.3 adds no configuration options, but an OpenAudible instance that already
sets `library_file` is now searched by `stack_find`, which reads each book's title, author,
narrator, series, year, length and audio types from that file; remove the option to keep its
contents unread. Release 0.4.4 changes nothing in the data directory when it opens it, and adds no
configuration options. When a user name changes, the old one that it keeps in the credential file is
marked as a user name, and 0.4.3 reads that entry as before. Release 0.5.0 opens the data directory
of 0.4.4 and adds two tables for the log of masking changes and a column to the activity table,
keeping the schema version. 0.4.4 can still use the database afterwards. It refuses a `config.yaml`
that has a `masking` section, an instance of Nginx Proxy Manager or Threadfin, or a switch for one
of their tools, all new in 0.5.0. So before going back, set every choice on the Tools and Masking
page back to its default, which takes the section out, and remove those instances. Then take every
line that begins with `npm_` or `threadfin_` out of `overrides` under `tools`: removing an instance
leaves its tools' switches in the file, and 0.4.4 refuses one that is off as well. A copy of the
data directory, made while MCParr is stopped, is the surest way back. Release 0.6.0 opens the data
directory of 0.5.0 and adds a column, with an index, to the activity table for the reason a call
failed, keeping the schema version. 0.5.0 can still use the database afterwards: it names the
columns it reads and writes, so its new rows have no reason. Activity shows none for them, and for
the rows made before 0.6.0. 0.5.0 and 0.6.0 took turns on one data directory with made-up data, and
no row was lost. 0.5.0 refuses a `config.yaml` that gives an instance a `friendly_name`, that has an
instance of Lidarr, Jellyfin, Emby, Tracearr, SABnzbd, NZBGet, Deluge or Transmission, or that has a
switch under `overrides` for a tool of one of those apps or for `sonarr_storage` or
`radarr_storage`, all new in 0.6.0, and it names the first thing it refuses. So before going back,
take the friendly names out, remove those instances, and take every line that begins with `lidarr_`,
`jellyfin_`, `emby_`, `tracearr_`, `sabnzbd_`, `nzbget_`, `deluge_`, `transmission_`,
`sonarr_storage` or `radarr_storage` out of `overrides` under `tools`: removing an instance leaves
its tools' switches in the file. Release 0.6.1 changes nothing in the data directory of 0.6.0 and
adds no configuration options, so the way back to 0.6.0 is open at any time. 0.5.0 ignores an entry
in the `masking` section that it does not know, such as the device names (`device_name`), with one
line in its log, and it returns no device names at all. Upgrade every MCParr process that shares a
data directory, the server and any `--stdio` process, together: an older one stores rejected logins
that a newer one's retry can't tell apart from earlier ones, it takes no lease before a login, so it
can log in at the same instant as a newer one, and it records no transport, address or reason.

Release 0.6.0 adds an optional `friendly_name` to an instance in `config.yaml` (#468). An older
MCParr refuses a file that has one, so before going back, remove every `friendly_name` line (or each
friendly name in the Instances form, then save). The instance's name, its credential and its
settings are not touched by it, so nothing else needs to change.

Release 0.6.2 keeps several named bearer tokens (#464). The token of 0.6.1 stays where it was, in
`credentials.json`, and is the token named `default`, so an upgrade cuts nobody off and writes
nothing. The others, and each token's expiry, are in a new `tokens.json` that 0.6.1 never reads or
writes, and when each was last used is in a new table of the database, which 0.6.1 ignores. After
going back, `default` works as before and every other token is refused, since 0.6.1 does not know it.
A `default` that was revoked stays revoked. A token with an expiry is not `default`: 0.6.1 cannot
see an expiry. If 0.6.1 replaces its token, that one becomes `default` when you upgrade again, and
the other tokens are all still there. The activity table gains two columns, the token's id and its
name at the call, with an index, keeping the schema version. 0.6.1 names the columns it uses, so it
writes its rows with no token, and Activity shows none for them.

Release 0.6.2 also keeps small snapshots of the apps (#537), in a new table that 0.6.1 ignores, and
adds the setting `server.keep_snapshots`. It's on by default and then not written to `config.yaml`.
Once you turn it off, the file has the line `keep_snapshots: false`, and 0.6.1 refuses a file with
it. So before going back, turn the snapshots on again in Settings, General, or delete that line.

Release 0.6.3 adds the option `local_accounts` to a Seerr instance (#611). 0.6.2 and older refuse a
`config.yaml` that has it, the whole file and not only that instance. So before going back, remove
every row in the Instances form and save, or delete the `local_accounts` lines from the file. If
nothing else stands under that instance's `options:`, delete that line too: 0.6.2 and 0.6.3 both
refuse an `options:` with nothing under it.

How fast a revoke or a replaced token takes effect: the tokens are read apart from `config.yaml`, so
a configuration that fails to reload cannot keep a revoked token alive. The server compares the
size, modification time and inode of the two files at each request, and reads their contents every
2 seconds, so a change made with `mcparr token` or by hand is in force at the next request. A file
rewritten in place with the same size and modification time (so the same inode, too) differs in
none of the three values, and is found by the 2 second read. A change made in this server's web
interface is in force before the page is answered. A response already
open ends at its next message, and the server sends a ping every 15 seconds (the MCP library's
default), so a quiet connection ends within about 15 seconds (from the library's default, not
timed). If `tokens.json` cannot be read later, every named token is refused, `default` goes on, and
`stack_health` says so. If it is damaged at the start, the server and the web interface start with
`default` alone, and `mcparr check` reports an error. This version takes one lock around every
write of the credential file and `tokens.json`. 0.6.1 does not, so one process of each version
writing at the same instant can still lose a change: run one version against a data directory.

**After upgrading.** Recreate the container (with Compose, `docker compose up -d` after changing
the tag), or restart the server where you installed it from PyPI, and restart or reconnect every MCP
client that runs MCParr over stdio. A client starts its `mcparr --stdio` process once and keeps it,
so until the client reconnects, that process answers as the release it started as: with the
configuration it read then, and without any newer tools. Then call `stack_health`, over HTTP and
over each stdio client, and check that its `mcparr_version` is the release you installed: that is
the check for both transports.

Each computer that runs `mcparr --stdio` has a data directory of its own, with its own instances,
tool switches and masking, so upgrade it by itself, as you upgrade the server. A tool added by a
release follows the setting New tools of that computer's own configuration: where it is off, the
tool is not offered, and nothing is wrong with the release. `stack_health` says in `transport`
whether you reached MCParr over `http` or `stdio`, and in `tools_switched_off` how many tools of the
apps that have an instance are switched off. After an upgrade, a client that still holds the old
description of the tools can show "Structured content does not match the tool's output schema".
That was seen in Claude Code after going from 0.5.0 to 0.6.0, and reconnecting the client ended it.

**After switching a tool on.** MCParr tells its clients that the tool list changed, over stdio as
well as HTTP. Whether a client then asks for the list again is up to the client: Claude Desktop
took the new tools up only after it was restarted (observed on 2026-12-24, one install). If a tool
you switched on is not offered, restart the client.

Where MCParr is installed from PyPI and upgraded in place, as `pip install --upgrade` or `uv tool
upgrade` does, `stack_health` also notices a process that isn't the release installed. Its
`installed_version` is the release installed on disk now, read from MCParr's own package metadata at
each call; when that differs from `mcparr_version`, its messages start with a warning such as
`MCParr 0.6.1 is running, but 0.6.2 is installed`. It lists the names in the folder MCParr is
installed in, to find its own `dist-info` folder, reads the start of that folder's `METADATA`, and
keeps or returns nothing else; it sends nothing. `installed_version` is null, with no warning, when
the install can't be read: during an upgrade, say, or when the read takes more than 2 seconds. It is
null too when the install was not read on that call because another read was still running, a hung
one or the server's own check below, since only one runs at a time (two calls at once can briefly
see this). It is null as well after uv rebuilds a tool environment for another Python minor version,
since the folder the running process was installed in is then gone. A container's install never
changes under a running process, and a `uvx` run that isn't of an installed tool may run a newer
release from another cached environment, which this check doesn't look at, so for those
`mcparr_version` is the only check. With `uv tool install`, `uvx mcparr` runs that tool's
environment, so a `uv tool upgrade` is seen.

The server process makes the same read when it starts and every 10 minutes after, and when the two
differ it shows the same warning among its health messages, on the web interface's System and Status
pages (#319). The warning goes when a later check finds the two match, or can't read the install,
which is unknown rather than stale. A read made while another is still running, the server's or a
`stack_health` call's, is skipped and leaves the warning as it was; meanwhile `stack_health` shows
the warning the server last set. Since `stack_health` reads at each call and the server every 10
minutes, System can lag a `stack_health` answer by up to 10 minutes. A `mcparr --stdio` process has
no web interface and makes no such read of its own; its `stack_health` reads at each call.

**What's in it.** The image runs `mcparr` as user `10001`, not root, on the official
`python:3.13-slim` base. It keeps its data in the volume `/config`, listens on every IPv4 address of
the container (`MCPARR_BIND=0.0.0.0`), and exposes port 9797. Besides MCParr, it holds the base
image's software (Debian and Python) and MCParr's Python dependencies, each under its own license.
None of the dependencies is GPL or AGPL.

**Hardening.** MCParr never needs to gain privileges, and it writes only under `/config`: the
database, the setup token, the stored credentials and their temporary files live there, and the
image sets `PYTHONDONTWRITEBYTECODE=1`. So you can add two options to the compose file's `mcparr`
service:

```yaml
    security_opt:
      - no-new-privileges:true
    read_only: true
```

or, with `docker run`:

```sh
docker run -d --name mcparr -p 127.0.0.1:9797:9797 -v ./mcparr:/config \
  --security-opt no-new-privileges:true --read-only \
  ghcr.io/dadcoachengineer/mcparr:0.10
```

`no-new-privileges` stops a process in the container from gaining privileges through a setuid
binary. `read_only: true` makes the rest of the container's filesystem read-only, and the
`./mcparr:/config` mount stays writable. MCParr writes nothing outside `/config`, and in our test it
needed no `tmpfs`: with both options, the interface starts, answers an allowed Host and refuses any
other, and writes `credentials.json`, the database and the setup token under `/config`. CI runs that
check on every pull request (`scripts/smoke_container.sh IMAGE hardened`). SQLite may use a
temporary file for a very large sort; if anything needs scratch space, add `tmpfs: /tmp`
(`--tmpfs /tmp` with `docker run`).

**The data directory's owner.** A host directory mounted at `/config` must be writable by user
`10001`, or start the container with `--user` set to the directory's owner. On Docker Desktop for
Mac, in our test, this wasn't needed: its file sharing let the container write the folder as it
was.

**Building it yourself.** From a checkout, with nothing installed but Docker (the build compiles
the interface into the package):

```sh
docker build -t mcparr .
```

`scripts/smoke_container.sh IMAGE` checks a built image: it runs as a user that is not root, starts
on an empty volume, and serves only an allowed Host. CI runs it on every pull request. With
`hardened` as a second argument, it runs the image read-only, with `no-new-privileges` and a named
volume at `/config`.

## Upgrading to 0.10.0, and going back

**Upgrading** from 0.9.0 is a change of the tag from `0.9` to `0.10`, or an upgrade of the PyPI
install. 0.10.0 opens the data folder of 0.9.0 as it is. The changes you switched on stay on, the
new ones are off, and every token keeps its level. Indexer searches and approvals need a token with
the level [**Read, write and search**](changes.md#searching-for-episodes-movies-and-albums). If you
let the assistant confirm monitoring, a change of 2 or more episodes or albums now asks a person;
with no one there to answer, it isn't made. Upgrade every MCParr process that shares a data folder
together.

**Going back:** 0.9.0 opens the data folder of 0.10.0 too. Two things are worth doing first:

1. If you ever chose **No one** for an indexer search or an approval, even if you took it back,
   remove its line under `writes.confirmers` in `config.yaml`: `sonarr_search_episode`,
   `radarr_search_movie`, `lidarr_search_album` or `seerr_approve_request`. Choosing **Me** on the
   page does not remove it.
   While a line is there, 0.9.0 asks you before every change, and its Changes page says why.
2. If you tied a container to a [media server](changes.md#while-something-is-playing), take the tie
   out: on the Changes page, remove the name from **Container that runs …**, press **Clear** for any
   container under **Tied to a missing server**, and save. While `media_servers` is in
   `config.yaml`, 0.9.0 restarts nothing on that Docker instance. Once it is out, 0.9.0 restarts the
   container without looking for streams.

The rest needs nothing:

- 0.9.0 has no indexer searches or approvals. Its Changes page has a line for each one you switched on.
- A **Read, write and search** token can still make 0.9.0's changes. 0.9.0 calls its level
  **Indexer changes**. It has its level again after you upgrade.
- A [time limit](changes.md#a-time-limit) still ends changes on time, and the Journal stays.

## Upgrading to 0.9.0, and going back

**Upgrading** from 0.8.1 is a change of the tag from `0.8` to `0.9`, or an upgrade of the PyPI
install. 0.9.0 opens the data folder of 0.8.1 as it is. The changes you switched on stay on, with no
time limit, and every token keeps its level. Upgrade every MCParr process that shares a data folder
together.

**Going back:** 0.8.1 opens the data folder of 0.9.0 too. It does not know the
[time limit](changes.md#a-time-limit) on **Allow changes**: while `enabled_until` is in
`config.yaml`, it keeps every change off and its Changes page says so. If you set a limit, press
**Turn everything off** before you go back. Where that button is greyed out, remove the line by hand.

## Upgrading to 0.8.0, and going back

**Upgrading** from 0.7.1 is a change of the tag from `0.7` to `0.8`, or an upgrade of the PyPI
install. 0.8.0 opens the data folder of 0.7.1 as it is, with the changes you switched on still on
and the new ones off. Upgrade every MCParr process that shares a data folder together.

**Going back:** 0.7.1 opens the data folder of 0.8.0 too, without the new changes. If you ever let
the assistant confirm one of the new ones, even if you took it back, 0.7.1 asks you before every
change until you remove that line under `writes.confirmers` in `config.yaml`. Its Changes page says
so.

0.8.1 uses the data folder of 0.8.0 as it is, and adds no setting. You can go between the two by
changing the version. In 0.8.0 and older, saving an app can remove its stored login
([0.8.1's notes](https://github.com/dadcoachengineer/mcparr/releases/tag/v0.8.1) say which apps).

## Upgrading to 0.7.0, and going back

**Upgrading** from 0.6.3 is a change of the tag from `0.6` to `0.7`, or an upgrade of the PyPI
install. 0.7.0 opens the data folder of 0.6.3, and of 0.5.0, as it is. It adds tables to the
database and does not rewrite `config.yaml`. Both upgrades were tested with made-up data. Nothing
is switched on, and every token only reads until you give it a level
([Changes](changes.md#switching-it-on)). Upgrade every MCParr process that shares a data folder
together.

0.7.1 uses the data folder of 0.7.0 as it is, and adds no setting. You can go between the two by
changing the version, with nothing to do first.

**Going back to 0.6.3 or older** takes one step first, if anything was ever saved on the Changes
page, even if all of it is off now. `config.yaml` then has a `writes` section, and 0.6.3 and older
refuse to start with it. **While 0.7.0 or later is still installed**, before you change the version,
remove the section:

```sh
docker exec mcparr mcparr config strip-writes
```

Where MCParr is installed from PyPI, run `mcparr config strip-writes`, with `--data-dir` if you use
one. It cuts only that section, keeps the file as it was in a copy beside it, and prints the
copy's name. The first copy is `config.yaml.before-strip-writes`. A later one gets a number, such
as `config.yaml.before-strip-writes.1`, and the file without a number is then the older one.
Where it cannot cut the section without changing other settings, it changes nothing and says why.
Then change the version.

**Token levels.** An older release gives no token more than read access. 0.6.3 drops the levels
when it next writes the token list, such as when a token is made, renamed or revoked. Otherwise,
and on 0.5.0, which does not write that list, **a token has its level again after you upgrade
again.** So revoke any token you do not trust, and look at the levels after upgrading again.

**Coming forward again** after `strip-writes`, changes are off. Switch them on again on the Changes
page. Putting the last-named copy back over `config.yaml` also restores the switches, but it undoes
whatever you saved in that file in between. The journal is as you left it: the older releases
tested, 0.6.3 and 0.5.0, do not touch it.

**Restoring a copy of the data folder.** Stop MCParr. Put the copy **in place of the whole folder**,
not over it. Copying files over it can mix older and newer files. **MCParr does not notice that a
whole older folder was put back.** That brings back the old switches, token levels, who confirms and
any token you revoked. So switch **Allow changes** off right away, and follow
[these steps](changes.md#restoring-a-backup).

Where only some files were put back and the database does not match `journal.head`, 0.7.0 refuses
changes until you confirm the restore on the Journal page.

## Reaching MCParr from another machine

By default MCParr answers only to the name `localhost`. That's why the container's log warns, on
the Quickstart setup, that it is bound to every IPv4 address while its Host allowlist holds only
`localhost`. With the port published on `127.0.0.1` and reached as `localhost`, that's expected.
The warning matters once you reach MCParr by another name.

To use another name, add it to the Host and Origin allowlists. They apply to the whole port, the
interface and `/mcp` alike:

```yaml
services:
  mcparr:
    image: ghcr.io/dadcoachengineer/mcparr:0.10
    restart: unless-stopped
    ports:
      - "9797:9797"
    environment:
      MCPARR_ALLOWED_HOSTS: mcparr.example.com
      MCPARR_ALLOWED_ORIGINS: http://mcparr.example.com:9797
    volumes:
      - ./mcparr:/config
```

An origin is the scheme, name and port the browser uses. Behind a reverse proxy that serves
`https://mcparr.example.com`, that's the origin to allow. The lists can also be set in
`config.yaml` (`server.allowed_hosts` and `server.allowed_origins`). The environment variables take
comma-separated lists, and they win over the file.

Behind a reverse proxy, also list the proxy in `server.trusted_proxies`, so failed logins are
counted per client rather than all at the proxy's address, and Activity shows each MCP client's own
address. See [the web interface](web-interface.md#signing-in) and
[MCP over HTTP](#mcp-over-http).

## Watching MCParr with an uptime monitor

`GET /healthz` says whether MCParr is up. It needs no login and no token, and it works with MCP over
HTTP switched off too.

| Answer | Meaning |
| --- | --- |
| 200, `{"status":"ok"}` | MCParr answers and can read its database |
| 503, `{"status":"unhealthy"}` | MCParr answers, but can't read its database |

It says nothing else: no version, names, settings or counts. For a 503, look in MCParr's log for a line
that starts `health check failed`. If the disk doesn't answer at all, that line comes only once it
does, or never.

In Uptime Kuma, add a monitor of the type HTTP(s) with the URL `http://mcparr.example.com:9797/healthz`
(with a `server.url_base`, that comes before `/healthz`).

- **The name in the URL must be on the Host allowlist** ([above](#reaching-mcparr-from-another-machine)).
  Otherwise the answer is a 403, which the monitor shows as down.
- **Your apps don't count.** MCParr is up when Sonarr is down. `stack_health` and the Home page show
  the apps.
- **A mistake in `config.yaml` doesn't count while MCParr runs**, since it goes on with the last
  settings that worked. Home shows the mistake. MCParr doesn't start with such a file, and
  then the monitor shows it as down.
- A result is given again for 5 seconds, so asking more often tells you nothing new.

The image has no Docker `HEALTHCHECK`.

## The listening address

The server listens on `server.bind`, `127.0.0.1` by default. `MCPARR_BIND` (an IP address, such as
`0.0.0.0`) wins over it, so a container can listen on every IPv4 address before any `config.yaml`
exists. An IPv6 address, `::` included, listens for IPv6 only. `0.0.0.0` listens on every IPv4
address.

An `MCPARR_BIND` that isn't an IP address stops startup. A port already in use ends it with one line
and exit code 2. The log removes IP addresses, so its startup line says in words which addresses the
server listens on, and where that setting came from (#12).

## Stopping

MCParr ends by itself within about 7 seconds of SIGTERM, which is before the 10 seconds that
`docker stop` waits. A request still open after 3 seconds is cut off, and a stop that is not done
after 7 seconds ends the process. When something had to be cut off, the log has one line that
starts `stop cut something off` and says what kind of thing it was. It never holds what a client
sent. When the process is ended after 7 seconds, the line is written on a best-effort basis and
may be missing, if the log itself is what was stuck (#449).

A POST to `/mcp` has 30 seconds, counted from when it began, to send its whole body, however
slowly the client sends it; after that it gets a 408. An MCP request is one small JSON message, so a
client that works needs a fraction of a second, and one that takes 30 seconds is stalled. The limit
is also what lets a stop end when a client has stopped sending.

A tool call still running when a stop begins is ended at once and answered with an error result
(`interrupted: MCParr is stopping`), and Activity shows it as an error with the reason `stopped`;
the log line then names the tool and never its arguments. A call that arrives after the stop began
is refused the same way. MCParr lets the server go on once each of those answers is written, for
at most 2 seconds, which come before the 3 seconds that open requests get; if an answer was not
written in time, the log line says how many (#552). A request that is cut off before it was answered gets HTTP 503, with
`Connection: close`, and not a 500.

**Over stdio.** The MCP specification has a client end a stdio server by closing the server's
input ([Lifecycle, Shutdown](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle#shutdown),
read 2026-12-24) and says nothing of requests that were already read. MCParr answers every request it
has read before the input closed, for at most 3 seconds; what is still open then is cut off, and
one log line says how many. With nothing open, it ends at once, as before (#493).

## Default port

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

## Installing from PyPI

From release 0.2.0, with Python 3.12 or later and [uv](https://docs.astral.sh/uv/):

```sh
uvx mcparr --version
```

Or `pip install mcparr`.

## The data directory

MCParr keeps all its state in one data directory: `--data-dir`, else `$MCPARR_DATA_DIR`, else
`~/.config/mcparr` (`/config` in the container). It holds:

- `config.yaml`, the configuration.
- `credentials.json`, mode `0600`, which holds the stored credentials and the per-install secret.
  It's created at the first start. If it goes missing after that, MCParr refuses to start rather
  than make a new one.
- `mcparr.db`, the database: the activity log (with each MCP over HTTP call's client address),
  MCParr's own log, and what a tool keeps between
  calls (`tdarr_missing_video`'s judged files). A tool's kept data is dropped with its instance at
  the hourly prune, or under `mcparr --stdio` alone, at the next start. It also holds the
  [journal](changes.md#the-journal) of changes.
- `journal.key` and `journal.head`, which check the journal. They appear with its first entry.
  Keep them with the database when you copy the folder.

## Commands

| Command | What it does |
|---|---|
| `mcparr` | The server: one HTTP port for the web interface and, when switched on, MCP at `/mcp`. |
| `mcparr --stdio` | MCP over standard input and output, for a client that starts MCParr itself. Logs go to standard error. |
| `mcparr check` | Checks `config.yaml`, the credential file and every credential reference, then exits. |
| `mcparr token` | Makes a new bearer token named `default` and replaces the old one of that name only. It's printed once and stored only as a hash, and it starts with `mcp_default_`. A `default` made by an earlier release has no such start and keeps working. |
| `mcparr token make NAME [--expires never\|30d\|90d\|1y\|YYYY-MM-DD]` | Makes another token beside the others and prints it once. |
| `mcparr token list` | Lists each token's name, when it was made, its expiry, last use and state, never a token. Where a token has a level above read-only, it lists the levels too (`local` is **Read and write**, `indexer` is **Read, write and search**). |
| `mcparr token revoke NAME`, `mcparr token rename OLD NEW` | Takes a token off the list, or changes its name. |
| `mcparr journal verify` | Checks the [journal](changes.md#the-journal) of changes. It changes nothing. |
| `mcparr config strip-writes` | Removes the `writes` section from `config.yaml`, before [going back](#upgrading-to-070-and-going-back) to 0.6.3 or older. |
| `mcparr admin create` | Creates the web interface's administrator. It prompts for the password and never takes it as an argument. |

## MCP over HTTP

The HTTP transport is off by default. Switch it on in Settings, General (the token is made on Home), or set
`server.http_transport.enabled: true` in `config.yaml` and run `mcparr token`. Clients then send
`Authorization: Bearer <token>` to `/mcp`. The Home page makes the token and shows the setup for
Claude Code, Codex, Open WebUI and other clients; [the web interface](web-interface.md) describes it.

**Behind a reverse proxy.** `server.trusted_proxies` is used in three places, all on MCParr's one
port: the web interface's failed-login count, its per-client limit on Test (on the Instances and
Logging pages), and the client address that Activity records for each call to `/mcp` (#324). It
changes no access control: the Host and Origin allowlists and the bearer token still decide who
reaches `/mcp`, and a listed proxy gets no more than any other client. MCParr reads
`X-Forwarded-For` only when the direct peer is a listed proxy, and then takes the nearest address in
it that isn't itself a listed proxy. Otherwise it records the peer's own address, so a client can't
forge the header. A hop that isn't a bare address, such as one with a port, stops the walk, so
Activity then shows the proxy's address. To check the setting, make a call through the proxy and
open the Activity page: it should show `http` and the client's address, not the proxy's.

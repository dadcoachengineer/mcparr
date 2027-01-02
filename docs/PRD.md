# MCParr: product requirements

MCParr is a public, open-source project (MIT). This document is written for the agent that builds it.
Read all of it, then section 13.

## 1. What it is

An MCP server that lets an AI assistant read the state of a self-hosted media stack: the arr apps, the
download client and its helpers, request and media servers, transcoding, and the book apps. It reads, and it
can make a few changes if you switch them on. A web interface in the style of the Servarr apps (Sonarr, Radarr,
Prowlarr) configures it and shows what it has done, and it can send its own logs to any syslog collector.

Its rule, and what sets it apart: **MCParr reads only state the apps have already stored.** Reading makes
no app search an indexer, contact a tracker, refresh metadata, test a connection, scan a library or change
a download. A change the owner switches on does only what R2 names. That makes reading safe for users of
private trackers, where an automated search or a stalled torrent has consequences for the account.

## 2. Problem

AI assistants are useful for diagnosing a media stack ("why is this stuck?", "did last night's jobs
run?", "did my request fail?"). The existing MCP servers for these apps (section 3) each either include a
read tool that runs an indexer search, or carry write and passthrough paths, or cover only part of a
stack. Without a fitting server, an assistant ends up writing its own scripts against each app's API with
full API keys, which is the least safe option of all.

## 3. Prior art (read 2026-12-16, from each project's README and docs)

| Project | License, language | Borrow | Why not adopt |
|---|---|---|---|
| [bardesss/arr-mcp](https://github.com/bardesss/arr-mcp) | MIT, TypeScript | Fencing of untrusted text; per-tool output schemas; no tool takes a URL | `get_releases` is a read tool that runs an interactive indexer search; write tools present, gated per service; no Tdarr, autobrr, ReadMeABook, Calibre-Web or OpenAudible |
| [chase-roohms/arrchimedes](https://github.com/chase-roohms/arrchimedes) | MIT, Python | An exact per-tool allowlist that fails startup on an unknown name; explicit field projections; its Python service clients are a code-reuse candidate | First commit 2026-12-14; `prowlarr_search` is a read tool that queries indexers; covers the arr apps, Seerr, Tautulli, Plex, Bazarr, qBittorrent and SABnzbd |
| [ni-c/calibreweb-mcp](https://github.com/ni-c/calibreweb-mcp) | MIT, TypeScript | Calibre-Web through OPDS with a view-only account; `untrusted: true` markers; control and bidi character stripping | Calibre-Web only |
| [CarlDog/servarr-mcp](https://github.com/CarlDog/servarr-mcp) | MIT, TypeScript | Value-shape patterns for redacting secrets in free text | Not read-only; its release search tools query indexers |
| [dinglebear-ai/yarr](https://github.com/dinglebear-ai/yarr) | AGPL-3.0, Rust | Ideas only: AGPL code is not copied into an MIT project | Its default mode runs model-written JavaScript against each app's full API |

Copying MIT code is allowed when its copyright and license notice are kept: list every source in a
`THIRD_PARTY_NOTICES` file. The table comes from documentation, not source: read any code before reusing
it.

## 4. MVP scope: services

Every service below is in the MVP. Each is optional at run time: a service with no configured instance
registers no tools. A kind can have several instances (for example a second Radarr for 4K).

| Group | Services |
|---|---|
| Library managers | Sonarr, Radarr, Lidarr, Bazarr |
| Indexers and grabs | Prowlarr, autobrr |
| Download | qBittorrent, Deluge, SABnzbd, NZBGet, qbit_manage, Transmission, FlareSolverr, MouseHole |
| Requests and cleanup | Seerr (also Overseerr and Jellyseerr), Maintainerr |
| Media server and stats | Plex, Jellyfin, Emby, Tautulli, Tracearr, Kometa, Threadfin |
| Transcoding | Tdarr |
| Books | ReadMeABook, Shelfmark, Calibre-Web Automated (and Calibre-Web), OpenAudible |
| Platform (optional) | containers and their logs through a Docker socket proxy; Uptime Kuma; Nginx Proxy Manager |

Recyclarr is included through its log (`recyclarr_last_run`), since it is a scheduled job with no API.
Tdarr's nodes are read through the Tdarr server's API (`tdarr_nodes`); MCParr never connects to a node.
Stack managers such as Dockge get no tools of their own: the Docker module reads their containers.

## 5. Tools (MVP, all read-only)

Names follow `<service>_<thing>`. A tool for a kind with several instances takes an `instance` argument.
Each tool returns a fixed projection: a field not in its schema is not returned. Lists are paged (`limit`,
default 50, maximum 500) and report `total`, `returned` and `truncated`. A list whose result would pass
the server's size limit is cut from the end to fit, and marked truncated, rather than refused.

| Service | Tools |
|---|---|
| Stack | `stack_health` (every instance: reachable, version, health messages; MCParr's installed version; for an instance that works but has a tool that needs an option set (Calibre-Web's ingest folder, Docker's `log_containers`) which tool and option, with its state unchanged (#479); for Sonarr, Radarr, Lidarr, Prowlarr and Bazarr, how many warnings and errors the app reports about itself, the first five shortened, and the tool that shows all: one more stored-results request for each, with the probe, #450); `stack_find` (a title across stored data only, with each match's TMDB, TVDB and IMDB ids, an artist's MusicBrainz id and a book's ASIN where the app stores them: the Sonarr, Radarr, Lidarr and Plex libraries, Calibre-Web's own catalogue through OPDS, ReadMeABook's requests and, where its library file is named, OpenAudible's library; never an app's search that reaches an external provider); `stack_timeline` (what has happened since a time, default 24 hours and at most 14 days, from the apps that date their answers: Docker's container list, with at most 100 container details per instance, asked by the container's id, for the exact times, and the history of Sonarr, Radarr and Lidarr and SABnzbd's history, each through the app's own tool and its R1 rules, never an app's search or a tracker; it stores nothing, says which instances it read in full, in part or not at all, and compares versions, warnings and whether an app answered from the snapshots `stack_health` keeps (`server.keep_snapshots`, on by default: per instance a time, whether it answered, its version, counts, a keyed code per warning and, for Sonarr, Radarr and Lidarr, a keyed code and the free bytes of each root folder, at most one in 6 hours, 30 days, taken by `stack_health` or by `stack_timeline` itself, which probes an app, reads its warnings and its root folders only when its last snapshot is 6 hours old or more, in a time limit of its own; see web-interface.md), saying the free space at each latest snapshot with its time (no request for it), the containers removed between two snapshots (which keep two keyed codes for each, of its name and id; names are held in memory only, so after a restart only the number is given), naming the instances it could not compare and why; no title, path or release name, only counts, fixed words, names of containers and the reasons the apps give, fenced) |
| Sonarr, Radarr | `<kind>_status`, `<kind>_storage` (size, free space and percent used of each disk the app sees, and its root folders, led by the free space of each root folder, lowest first; Sonarr lists fixed drives only, Radarr network drives too), `<kind>_queue` (the tracked downloads, those the app does not recognize included and marked `unknown`; each with its series, episode or movie id and a download code made from its `downloadId`; one series, episode or season, or one movie, can be asked for, #531), `<kind>_history` (newest first; `since` and a series or movie id narrow it; the same ids and code; a failed or ignored download or a deleted file gives the app's own `reason`, and nothing else of the event's `data`, #531), `<kind>_missing` (the stored wanted list; by series or movie id or title), both paged with `offset`, `<kind>_calendar`, `<kind>_item` (one library item by id or local title, with its file's name, size and quality; Sonarr's lists one season's episodes on request, a page at a time, each with its id, number, air date, file name and TVDB id, and for an episode with no file that is queued its queue state and download code; the file name, never a folder, is what `tdarr_file` takes to find the file in Tdarr, #498) |
| Lidarr | `lidarr_status`, `lidarr_storage` (as Sonarr's and Radarr's: each disk the app sees, fixed and network drives, and its root folders, led by their free space), `lidarr_queue` (the tracked downloads, those Lidarr does not recognize included and marked `unknown`, each with a `download` code, the same in every app; one artist or album can be asked for, #531), `lidarr_history` (newest first, each event with its `download` code and, for a failed or ignored download or a deleted file, the app's own `reason`; `since`, an event and an artist id narrow it), `lidarr_missing` (the stored wanted list; by artist id or name), both paged with `offset`, `lidarr_calendar`, `lidarr_item` (one artist by id or local name, with its albums on request) |
| Bazarr | `bazarr_status`, `bazarr_wanted`, `bazarr_history` |
| Prowlarr | `prowlarr_status`, `prowlarr_indexers` (name, protocol, enabled, priority, stored failure state; never the indexer's fields), `prowlarr_history` |
| autobrr | `autobrr_irc`, `autobrr_filters` (the set match fields and action names; no client credentials), `autobrr_releases` (push status and rejections) |
| qBittorrent | `qbittorrent_transfer`, `qbittorrent_torrents` (name, category, state, progress, ratio, seeding time, times, tracker host only, a download code made from the hash (never the hash; one download can be asked for by its code), and each torrent's seeding goal: its limits, how far it is, and which limit is nearest), `qbittorrent_categories` (the names, and for each category the number of torrents and their size by goal; sizes are an upper bound, never what removing would free), `qbittorrent_log` (qBittorrent's own log as it holds it in memory, warnings and critical messages by default; never the user name tried at a failed login; everyday messages (normal) are never read, so it is not complete; `contains` searches up to 10,000 messages a call, from the newest after `offset`; reads the torrents to hide their tracker values, and shows no message text where it cannot) |
| NZBGet | `nzbget_queue`, `nzbget_history` (each job with a `download` code made from its `drone` parameter, the one an arr sets, and null for a job no arr added; `download` as an argument lists that one; not paged by NZBGet, read as it arrives and paged by MCParr; never a URL, folder or parameter), `nzbget_transfer` (downloading, post-processing and scan paused apart, speed, quota, disk, per news server counts and no name), `nzbget_messages` (warnings and errors of its log), `nzbget_categories` (those in use) |
| Deluge | `deluge_transfer`, `deluge_torrents` (name, label, state, `standing`, error text masked, progress, ratio, seeding time, times, tracker host only, and a download code made from the hash, never the hash; the whole library is read), `deluge_categories` (the Label plugin's names, masked with the torrents' tracker values) |
| SABnzbd | `sabnzbd_queue` (a `download` code made from the job's id, which is not returned, the same one the arrs and the torrent clients give for the same download, and as an argument that lists one job; name, category, state, priority, size, bytes left, progress, time left, added, labels), `sabnzbd_history` (the same for finished jobs, with when it completed, download and post-processing time and the failure message; no link, password or path field, and a path inside a message follows the owner's masking setting), `sabnzbd_transfer` (paused and why, speed and limit, queue size, free space, quota, each news server's traffic), `sabnzbd_status` (each news server's connections), `sabnzbd_warnings`, `sabnzbd_categories`. News server names are hidden and the numbers of two tools are not the same list; a host in a message is hidden by its form in any language, a release's name with no known tag can be hidden as one, and a one-word host in a translated sentence shows where the server's keyword is not `host:port` |
| qbit_manage | `qbitmanage_last_run` (time and summary counts, from its log) |
| Transmission | `transmission_transfer` (speeds, totals, limits, alternative speeds, counts and the free bytes of the download folder, which `session-get` names and which is never returned), `transmission_torrents` (as qBittorrent's, with the same download code, with all its labels as the category and its error; tracker host only), `transmission_categories` (its labels); four RPC methods only, `session-get`, `session-stats`, `torrent-get` and `free-space`, each with its whole body pinned |
| FlareSolverr | `flaresolverr_health` (`GET /health`; never `POST /v1`, which runs browser requests) |
| MouseHole | `mousehole_status` (its stored last update result and time; never its update trigger) |
| Seerr | `seerr_requests`, `seerr_request_counts` (from Seerr's stored request records, never its search or media endpoints, which can look titles up at TMDB: each request's media type, TMDB or TVDB id and status, with a title only where Sonarr's or Radarr's stored library holds that id (Plex is not used: it has no read by an external id short of listing a whole library with its GUIDs); requester display name only, and their `person` code (the same person in every app, made from the media server account id with the installation's secret; no email or id); the media server's own id of the title (Plex rating key, Jellyfin or Emby item id) where Seerr has it; one title by `tmdb_id`, searched among the newest requests only; narrowed by a title text (`search`, among a bounded number of requests, on Sonarr's and Radarr's titles) or by a `person` code (filtered by Seerr, found in its user list); optionally, the administrator's `local_accounts` setting says which person a local account is, and the answer says that the code is the setting's) |
| Maintainerr | `maintainerr_collections`, `maintainerr_pending` (items scheduled for removal or another of its actions, such as unmonitoring, and when) |
| Plex | `plex_libraries`, `plex_recent`, `plex_item` (title, agent, GUID, matched or not, added, and each media version's running time, size, codec, resolution and bitrates), `plex_sessions` (title, user display name, state; no address), `plex_collections` (a library's collections: title, item count, smart or not) and `plex_collection` (a collection's members) |
| Jellyfin | `jellyfin_libraries`, `jellyfin_recent`, `jellyfin_item` (title, type, added, external ids, and each media version's running time, size, codec, resolution and bitrates), `jellyfin_collections`, `jellyfin_collection` (a collection's members), `jellyfin_sessions` (title, user name, state, play method; no address or user id, and a device's name only if the setting shows it; a live TV stream is marked live and has no progress), `jellyfin_history` (each stop: when, who, what, from the activity log, which has every stop, also one after a few seconds; it says how far back it read and that Jellyfin keeps 30 days by default; never the log's own sentences) and `jellyfin_tasks` (scheduled tasks: state, progress, last result). Items are read through `ids`, never through an item's own path; a library or collection id is sent as a parent only after the server's own list has named it; no request starts a task, a scan or a refresh |
| Emby | `emby_libraries`, `emby_recent`, `emby_item`, `emby_collections`, `emby_collection`, `emby_sessions`, `emby_history` and `emby_tasks`: the same reads as Jellyfin's tools, with Emby's own paths under `/emby`, query names and `X-Emby-Token` header; `emby_history` lists stops, reads each user the activity log names by that user's number (at most 25, and says how many plays it left without a name) and does not claim how long Emby keeps its log. Items are read through `Ids`, never through an item's own path; no request starts a task, a scan or a refresh |
| Tautulli | `tautulli_activity`, `tautulli_history`, `tautulli_libraries` (no addresses, emails or tokens) |
| Tracearr | `tracearr_status`, `tracearr_streams`, `tracearr_history`, `tracearr_watched`, `tracearr_violations` (GET under `/api/v2/public/` only, never its v1 API, whose key can stop a stream; no addresses, locations or raw violation evidence; a play's and a stream's media server id of the item, to follow it to Plex, Jellyfin or Emby; a play's and a violation's `person` code, read from Tracearr's `/users`, and `person` as a filter) |
| Kometa | `kometa_last_run` (from its log: time, errors, summary) |
| Recyclarr | `recyclarr_last_run` (from its log: time, errors, what it synced) |
| Tdarr | `tdarr_nodes` (each node: online, workers by type, current jobs; and whether all nodes are paused), `tdarr_queue` (per library: files queued and in error, for transcode and health check; files processing, per instance, since Tdarr does not say which library a worker's file is in; whether all nodes are paused, and whether every node with workers is paused by its own switch), `tdarr_stats` (per library: counts by codec, container and decision), `tdarr_failed` (files whose last transcode or health check failed or was cancelled: library, time, and why: the reason Tdarr keeps in the file's row (Tdarr 3.10.00 and later), else the line of the latest job report that names the reason; flow names are not read, since Tdarr keeps them beside flow plugins' inputs, which can hold another app's API key), `tdarr_job` (one file's jobs, by its footprint id: outcome, timings, frames decoded and the running time reached, from the report's last ffmpeg progress line, the end of each job's report, capped), `tdarr_missing_video` (files that passed their health check but whose latest successful check decoded too few video frames: fewer than the release's `NUMBER_OF_FRAMES` tag, or far fewer per second than the stream's frame rate; newest checks first, a capped number of files per call, keeping in MCParr's database what it judged and where the scan is, both taken from Tdarr's answers and never from an argument, so the next call goes on and a later scan reads only newer checks, and counting the files it could not judge, by reason; a suspect whose file Tdarr no longer has is dropped, by one lookup each, and `docs/services.md` lists when one is listed unchecked), `tdarr_file` (one file by its full path, or by its name alone as `radarr_item`, `sonarr_item` and `tdarr_failed` give it, with or without its ending, since a transcode can change it: several files with the name are listed, library and footprint id each, and none is chosen; name, library, health-check and transcode status and times, footprint id, the video stream's codec, rate and frame tag, and the frames its latest health check decoded when `tdarr_missing_video` judged it) |
| ReadMeABook | `readmeabook_requests` (type, status, progress, title, author, times; counts by status group; requesters not named) |
| Shelfmark | `shelfmark_stats` (its counters, with its read-only API key: books downloaded in the last 7 and 30 days by format, the queue, requests by outcome, recent failures; no titles: by choice, MCParr holds only the read-only key, which, of the endpoints that need a credential, Shelfmark lets reach `/api/stats` alone; with authentication on its only other credentials are a user's sign-in and the admin key, which Shelfmark calls root-equivalent; and Shelfmark's download lists, `/api/activity/snapshot` and `/api/status`, also write to its database as they answer and can reopen a failed request) |
| Calibre-Web | `calibreweb_find` (a match in its own catalogue; named as `stack_find` is, since a tool name cannot be the verb "search"), `calibreweb_recent`, `calibreweb_stats` (through OPDS); `calibreweb_ingest` (the files in Calibre-Web Automated's ingest folder, from a read-only mount named in the Calibre-Web instance's options) |
| OpenAudible | `openaudible_status` (its status fields, library count, last library save time, and the parsed fields of recent log records of known kinds, never a record's text; from read-only mounts of only the files it reads: the status file, the log file and, optionally, the library file, of which `openaudible_status` reads only the modified time; never `OpenAudible/` itself, which on one install held its sign-in, license and web-password files; the log file's `tmp` folder may be mounted instead of the file alone. `stack_find` searches the library file by title and keeps only each book's title, author, narrator, series, release year (when written YYYY-MM-DD) length and Audible ASIN, and, of the books it returns, the audio types the library lists for each (each file's kind and type only, not checked on disk, #310); never the Audible account id, download links, file names or paths (#249)) |
| Docker (optional) | `docker_containers`, `docker_container` (never its environment), `docker_logs` (an allowlist of containers; redacted and fenced; blank lines left out and counted; `since`, `contains`, which searches only the masked text as shown, and `exclude`, which leaves out the lines whose shown text holds a text and counts them) |
| Uptime Kuma (optional) | `kuma_status` (each monitor's name, type, status, response time, certificate days left; never its URL or host; named so since a tool name cannot be the verb "monitor", which in the arr apps is a write), from `GET /metrics` with a Kuma API key; no socket.io client, since that interface can change monitors |
| Threadfin | `threadfin_status` (its version, global Tuner setting and whether it is rebuilding its channels, from `GET /discover.json` and `/lineup_status.json`; its stream counts, guide source and, for XEPG, enabled channels, from `POST /api/` with the body `{"cmd":"status"}` and, if its API wants a sign-in and the instance has a user, the token of a `{"cmd":"login"}` first, and no other command; `off` for its 423; a fixed finding for what the numbers show, never "fine" when the counts are unknown; how many channels are left up to Plex's limit of 480, from the count that fits the guide source, with a finding when it is passed or under 5 percent is left, which matters only if the media server is Plex; whether the address in `/discover.json` differs from the one MCParr asked at (Threadfin's own domain setting is set, or something in front of it sends its own `Host`) or is the same (MCParr cannot tell, and recommends the setting), never the address; no address, no playlist or guide fetched, never its update commands) |
| Nginx Proxy Manager (optional) | `npm_status` (its version), `npm_proxy_hosts` (domain names, whether on, the scheme and port forwarded to, SSL forced, websockets, certificate and access list ids, how many custom locations, whether it has custom config and, for the host's config and its locations' each, whether it holds access rules (rules, no_rules or unknown: a hint, read as nginx reads it); the forward host name, with an IP address masked; never the config, a user name or an owner), `npm_certificates` (name, domain names, provider, expiry and days left, soonest first, and whether each is used, unused or unknown, with how many proxy hosts, redirection hosts, 404 hosts and streams use it and how many of those are off; a filter for the unused; never a certificate or key), `npm_access_lists` (name, satisfy-any, pass-auth, how many logins and client rules; never a login or an address), with a View-only NPM account's login: a token kept in memory for a day, and a rejected login stored as R1 says |

For each service the builder confirms the read endpoints and the least-privileged credential the app
accepts, and lists both in `docs/services.md`. Where an app has no read-only credential, it says so there.

## 6. Hard rules

Each must be proven by a test.

- R1. **Stored state only.** No request that makes an app search, grab, refresh, rescan, test, sync or
  reannounce, or contact an indexer, tracker or metadata provider, but for the exceptions below. Each
  service has a list of the requests the server may send, and a test fails on any other.
  A request is pinned by its HTTP method and an exact
  path template (no prefix matching: Plex, for one, has side-effecting GETs such as a section refresh) and,
  for an API that carries the operation in a parameter or the body, by that value too: Tautulli's `cmd`
  (every call is `GET /api/v2?cmd=<name>`, reads and deletes alike), and Tdarr's `data.collection` and
  `data.mode` in `POST /api/v2/cruddb` (only read modes; its modes include insert, update and removeOne).
  A JSON body holds only scalars and the arrays its rule pins: empty ones (Tdarr's status tables
  take `filters: []` and `sorts: []`), or one pinned to one exact value, compared with each value's
  JSON type and never an argument (Tdarr's healthy table, `table5`, is read with `sorts` pinned to
  `[{"id": "lastHealthCheckDate", "desc": true}]`, newest check first, #118). Any other array, and
  a pinned one with any other item, is refused (`tests/outbound/test_rules.py`). A JSON body is
  read as strict UTF-8: one with a byte order mark, in UTF-16 or UTF-32, or not valid UTF-8 is
  refused too (#4).
  One exception is accepted, because `tautulli_activity` (section 5) has no other source: Tautulli's
  `get_activity` asks Plex for its sessions as it answers, and when a session's user is not yet in
  Tautulli's database, Tautulli first refreshes its own user list from plex.tv. That changes no media,
  library or download, and contacts no indexer, tracker or metadata provider.
  Exceptions, made on purpose, for changes the owner switches on (R2):
  - Restarting a container: the app does what it does at startup, such as contacting trackers or
    indexers or scanning its library.
  - Declining a request: Seerr asks TMDB for the title, to write its message.
  - Approving a request: Seerr asks TMDB, and sends it to Sonarr or Radarr, which may search your
    indexers and download. Approving a show Sonarr has can make it search the series' missing
    episodes of other seasons.
  - The preview of an approval: for the title and the episode count of each request it names, and of
    no other, MCParr sends Seerr's `GET /api/v1/movie/{id}` or `GET /api/v1/tv/{id}`, which ask
    TMDB. Only a GET, pinned to those two paths, from that action alone: no read tool can send one
    (`tests/writes/test_action_seerr_approve.py`).
  - Searching for episodes, movies or albums you name: the app searches your indexers and may
    download what it finds. One command, `EpisodeSearch`, `MoviesSearch` or `AlbumSearch`, whose
    name is pinned and whose ids are those of the items read; no library, season, series or artist
    command, and no empty list (`tests/writes/test_search.py`).

  Some reads are POSTs (logins, Tdarr's API), so the method is part of the pin. The HTTP client follows no
  redirects and has a timeout on every request.
  A rejected login is never retried on MCParr's own: the rejection is stored in the shared
  database (section 8) and found by an HMAC of the credential alone, under a per-install secret
  (kept in the credential file, section 8), not by the instance's name or address, so neither a
  rename nor another way of writing the address frees it (#166). Every process reads it before
  logging in, until the credential changes, because qBittorrent bans an address after repeated
  failed logins. It errs towards not logging in: another instance given the same credential is not
  logged in with it either. Only an acceptance is kept per app: once an app has accepted a
  credential, later calls to that app wait for no login to another app with the same credential,
  since a password that is right for one app says nothing of another and a ban belongs to one app.
  The acceptance is held in memory for the pair of credential and address, and ends with any
  rejection of the credential, a changed credential or a restart (#515). Everything else of a login
  still holds for an accepted app: its pause after a failed login, the stored rejection, one login at
  a time to it in this process, and a lease for it in the database, so the server and a `--stdio`
  process send one try, not two, after a password changed, whichever of them has accepted the
  credential: a login to an app that has not takes the credential's lease and then the app's, one
  that has takes the app's alone, so a holder of the app's never waits for the credential's, and
  both are given back whichever way a login ends. A call that waits for
  another instance's login and runs out of time ends as `waited`, naming that instance, not as
  `timed out`. Logins with one credential are sent one at a time by every process
  that shares the database, the server and any `--stdio` process alike (#286): a process takes a
  lease on the credential in the database before it sends one and gives it back once the login's
  outcome is stored. Another process waits for it, or is withheld at once if the credential is
  already rejected (`test_two_processes_send_one_login_at_a_time_with_one_credential`). A lease
  whose process ended expires on its own, after the call's time limit, one request timeout and 30
  seconds. That expiry is read from the wall clock, so a forward step of the clock larger than what
  is left of a lease (an NTP step, a resumed virtual machine, `docker pause`) ends it early, and
  another process can then log in before the first has stored its answer. A waiting process polls
  the lease every 0.1 seconds and holds no place in a queue: behind a steady run of logins by
  another process it can wait out its own time limit and fail as `waited`, sending no login.
  Once sent, a login is not cut off by a cancel or by the call's time limit: it runs until
  it is answered, or until one request timeout past that limit, so a rejection that arrives is
  stored (`test_a_login_cancelled_before_its_answer_waits_for_it_and_stores_a_rejection`,
  `test_a_rejection_that_arrives_as_the_deadline_fires_is_stored`). A login with no answer by then
  stores nothing, as one that times out does: no answer says nothing about the credential.
  Only the administrator lifts a rejection, from an instance's Test
  with the button of its own (#46), and only a login that succeeds clears it. A retry claims the
  rejections stored before it took its mark and sends one login; they stay in the store,
  withholding the credential from every process, until that login succeeds. A ban, an error, a
  cancel or a crash leaves them, and a rejection is stored again. One retry sends at most one
  login. Of two retries whose marks are both taken before either login is sent, the second
  is withheld if the first's login is rejected
  (`test_two_retries_at_once_send_one_login`) or ends with a ban, an error or no answer
  (`test_two_retries_at_once_send_one_login_after_a_ban_or_error`): the first's claim, or the
  rejection stored over it, is newer than the second's mark. If the first succeeds, its clear
  leaves the second nothing to claim, so the second logs in too, with a credential that has just
  worked (`test_two_retries_at_once_log_in_twice_when_the_first_succeeds`). A retry whose
  mark is taken while another retry's login is unanswered takes it after that claim.
  It is withheld if that login is rejected, since the rejection is stored above its mark
  (`test_a_retry_sent_while_another_is_unanswered_is_withheld_if_that_is_rejected`). It sends its
  own login if that one ends with a ban, an error or no answer, which store nothing newer
  (`test_a_retry_sent_while_another_is_unanswered_sends_its_own_login`). It logs in too if that
  one succeeds (`test_a_retry_sent_while_another_is_unanswered_logs_in_too_if_that_succeeds`).
- R2. **No changes unless you allow them.** MCParr can make only the changes named here:
  - Sonarr: turn monitoring of a series on or off.
  - Sonarr, Radarr and Lidarr: monitor or unmonitor episodes, movies and albums, set a quality
    profile, add or remove allowed tags, and create an allowed tag (a person always confirms that).
  - Sonarr, Radarr and Lidarr: search for episodes, movies or albums you name, 25 at most. Never a
    season, series, artist or library, and never a special. The token needs the level Read, write
    and search, set under Settings, Access; no token is raised on upgrade.
  - qBittorrent: set the category or the tags of one torrent.
  - Docker: restart a container the owner listed.
  - Seerr: decline a pending request. A person always confirms it, since it tells whoever asked. A
    synced watchlist may request the title again.
  - Seerr: approve a pending movie or show request, 25 at most in one call, one fixed request for
    each. A person confirms, unless you chose **No one** and the call is one movie. The token needs
    the level Read, write and search.

  Each is off by default. The main switch, **Allow changes**, can have a time limit: 1, 4 or 24 hours chosen
  on the page, or a time written in `config.yaml`; without one it is on until you turn it off. When the time
  runs out that switch alone turns off, by the server's clock, and nothing previewed or asked before then is
  sent. Confirmation follows the size of the action. A change of more than one item, and any deletion: a
  person confirms every time. Any other change: MCParr asks you, unless you let the assistant confirm; some
  need a person whatever you set. A new install asks you for everything. MCParr asks at most once for one
  call. An action marked for it may run without a question where you choose **No one**; the searches for
  episodes, movies and albums, and approving a request, are the ones marked. A search for one item, or the
  approval of one movie request, runs unasked only while it has an hourly limit and a wait between repeats,
  and its answer then says what the question would have. Approving a show, which can make Sonarr search the
  series' other missing episodes, needs a person, who is told the episode count or that it is not known.
  Each change is sent at most once and recorded. Each sends one fixed request of its own; the request lists
  in R1 are for reading. MCParr makes no other change to an app. Sonarr, Radarr and Lidarr may download
  things, or drop or unmatch a queued download, because of a change, and other tools may act on a torrent's
  category or tags.
  A restart is refused for a container not on the owner's list, for MCParr's own (and for every container where
  MCParr runs in one and cannot tell which), for the proxy it talks to as far as it can recognize it (by the
  URL's host or port), one that mounts the Docker socket or a usual folder of it, an essential one, an image
  known by name as a database, an auto-remove one, one whose network others use and one that is not running
  (`tests/writes/test_action_docker.py`).
  A restart is refused too for a container the owner tied to a Plex, Jellyfin or Emby instance
  (`writes.docker.<instance>.media_servers`) while that server plays anything, paused or not, and
  wherever MCParr cannot tell: at the preview and again before the send. The tie is the owner's
  alone: never guessed, no argument, and no tool reads or sets it
  (`tests/writes/test_restart_playing.py`, `tests/writes/test_media_ties.py`).
  MCParr starts no
  process and runs no command, in its own container or another (no `exec`, also not through the Docker
  module): every read is an HTTP request on its list (R1) or a read of a mounted file. A database that
  needs a write to be read (SQLite in WAL mode writes its `-shm` file) is read through the app's API,
  never as a mounted file.
- R3. **No passthrough.** No tool takes a URL, an API path, a query string or SQL. Arguments are typed. A
  free-text argument (a title to find) is only matched against stored data, by MCParr or by the app's own
  store (Calibre-Web's catalogue), never by an external provider. An argument sent to an app is encoded
  as a single path segment, a single query value or, for an API that takes its arguments in a JSON body
  (Tdarr's `cruddb`, status tables and report list), a single JSON scalar at a fixed key set by the JSON
  serializer, never by building text; so it can add no segment, parameter or key, nor change one the R1
  list pins. An action (R2) can also take a list of 1 to 25 items, each bounded: whole numbers, or
  texts an app acts on, no item twice. It goes out as a JSON list or, in a form, as one value with
  commas between names that hold none. The R1 list is matched against the request as finally sent,
  its serialized body included. An
  enumerated argument is checked against a closed list. One argument may be a whole number or a text, each form bounded (`check_input_schema` allows that one pair of types: a media server's item id, as `plex_item` and `tracearr_history` take it, since apps give it either way). A file's path (`tdarr_file`'s `file_path`,
  #118) is a value of that kind, not an API path: it is sent only as Tdarr's `data.docID`, one JSON
  scalar at a key the R1 list pins with the collection `FileJSONDB` and the mode `getById`, so Tdarr
  looks up that one record; it must be a full path from a root with no `.` or `..` part and no
  control character (Unicode category Cc), at most 200 characters. A file's name (`file_name`, #498)
  is the other: a name alone, sent only as Tdarr's `data.string` in a search whose size bounds the R1
  list pins, with no separator in it. Tdarr (3.11.00, measured 2026-12-24) matches it literally,
  ignoring case, over each whole record as compact JSON, and logs it as an INFO line; MCParr sends
  the longest plain ASCII run of the name's stem and keeps the records whose own last part is the
  name, both in one Unicode form and ignoring case.
  For a JSON-RPC API (one path, the method in the body) a rule pins the whole body, every key, array
  and value, each compared by its JSON type, and only the places it names are free: one whole number in
  a stated range, or one string that a stated pattern matches as a whole. A credential in a form body
  is added by the client from the kind's declaration, and no tool gives it.
- R4. **No secrets out.** No API key, password, cookie, session id, passkey, announce URL or Plex
  token in any result or error, whatever a setting says; and, unless the operator shows that kind of
  value for that service in `config.yaml` (`masking:`, written by the web interface), no user email,
  user name or IP address either. A result from a service that shows more than its defaults opens
  with `Kinds shown: ...`, and Activity records the same list; Activity, the application log and
  the log export always hide credentials, addresses, email addresses and user names, whatever a
  setting shows (the assistant wrote a call's arguments, so a path in them reads in Activity). A masked tracker or indexer name, display name or path is
  hidden in its field and wherever else the same result holds it. A tool that reads several
  services (`stack_find`, `stack_health`) follows no service's setting: it masks as the defaults
  do. The texts `stack_health` shows of an app's own warnings are never more open than the defaults and
  never more open than that app's setting: a kind is hidden there if either hides it, so an app that
  shows addresses in its own tools still has them hidden here, and an app whose paths are hidden has
  them hidden here too. Structured results are projected by allowlist. A log
  read from a known format returns only an allowlist of record types and fields (for OpenAudible, whose
  log holds Audible decryption keys and the account name, only records of known kinds). All free text
  (log lines, error bodies) then passes a value-shape redactor as a backstop: query parameters such as `apikey`, `token`
  and `passkey`, announce URLs, `X-Plex-Token`, `Authorization` and `Cookie` values, long hex and base64
  runs, email addresses, and IPv4 and IPv6 addresses, and a Tracearr API key by its `trr_pub_`
  prefix. A passkey in the path of a download, RSS or
  torrent link is hidden by its length and what it reads like, and in autobrr's errors every link's
  path is; keys that this does not recognize are listed in `docs/web-interface.md` ("A passkey in
  a download link"). So "no passkey" holds for a key MCParr holds, one in an announce URL and one
  the shapes find, and not for every key an app writes. The IPv4 pattern matches four parts, each a whole number from 0 to 255,
  with no further `.digit` part on either side, so a version such as Sonarr's `4.0.20.3014` is left intact;
  structured version fields are projected by allowlist and never pass the redactor.
  Before that redactor, and again over each whole result, the value of every credential part MCParr
  holds (stored, read from a file or from the environment, for every instance, enabled or not, the
  user name included), and for `server.changed_credentials_held_days` (default 30; 0 turns it off)
  after a part's value changes, its old value too (an app's log can still hold it: kept in the
  credential file for a stored part and removed from it when its time ends, in memory until the next
  restart for one from a file or the environment, kept when its instance is renamed (a removed and
  an added instance are paired as `renamed` in `src/mcparr/runtime.py` says), and dropped at
  once when the instance is deleted in the interface), and for the same days from a Test in the
  interface, each value that Test uses that no instance has now, one typed in and never saved, say,
  or the old value of a changed credential, held from that Test on (#281: the app can log a password
  it was sent; held in the memory of the process that ran the Test only, the 32 used last at most,
  never written down, so a restart ends its hold and a `--stdio` process on the same data directory
  never holds it; a reload keeps it unless the reload turns old values off or an instance then has
  the value; MCParr's own log stops removing it at the first tool call or reload after its time
  ends), is removed as itself, whatever its shape: as is, in Unicode's composed and decomposed
  forms, JSON-escaped (as Python, Go and .NET write JSON), percent-encoded (as Python, Go,
  JavaScript and .NET do, in either case of hex, and twice) and markup-escaped (as the fence,
  Python, Go and .NET do), and each credential of 4 or more characters also as Base64 (either
  alphabet, padded or not, in a longer run, or encoded twice; the whole run is removed; outside
  the shared masker one of 4 to 7 characters only as a whole word of what is decoded; #365),
  and the base64 credentials of the `Authorization: Basic` header MCParr
  sends each instance of the running configuration (not yet a Test's unsaved values or an old
  value; #134; where marking a form 0.4.1 did not hold, or a step after the mark such as a
  path's split, a cut or a trim, would leave text that the same output with 0.4.1's forms alone
  keeps masked, the whole output is masked instead, each output checked as it is returned or
  kept, an Activity entry's names and arguments included), from every
  result, error and Activity entry and from each record of MCParr's own
  log, written in a tool call or not (#134): its message and its exception and stack text, while the
  time, level and logger name, set by the code that logs and never text from a service, are written
  as they are (#195);
  a form shorter than 8 characters, of a value shorter than 8, only where it stands as a whole
  word, `_` and `-` counting as boundaries, so a short user name that is also an ordinary word in
  the stack (an app's or a container's name) masks that word wherever it stands alone.
  What MCParr names itself (an app's kind, an instance's name, a tool's name) stays readable where
  MCParr writes it, outside every fence, as a word of its own, also when a held user name has the
  same text (NZBGet's default login is `nzbget`): in a result's fields and lines, in
  `stack_health` and in the error for an unknown instance (#517). A service's text is fenced, and
  there the user name is hidden as before. A held password, key or cookie is hidden everywhere,
  also when it has the text of an instance's name or its kind: that instance gets a health warning
  that names it, never the value or which word it matches, and the way out is another password or
  key for that login.
  An instance that holds a value shorter than 5 characters (a 4-digit PIN, say), now or as an old
  value still held, gets a health warning that names it, never the value (#134); so does an
  instance, saved or not, that a Test used such a value for, until that value's hold ends (#281).
  An instance whose user name MCParr finds and masks in text it returns or logs gets a health
  warning that names it, never the value, until the next reload (#300). In a Tdarr report line or
  path, a user name, or a held value beside it, holding `/`, `\`, a quote, a bracket, a space or a
  JSON escape can be missed, or noted from a part left out, and so can one beside a held value
  that changes the line's structure. A name in a Tdarr report line MCParr read and did not return
  gives the warning too.
  Where MCParr cuts service text before the redactor runs, a held value the cut would split is
  removed whole; where it rewrites service text first (a path shortened to its last part,
  invisible characters removed), held values are removed before it.
  Where a service cut it first (a log line Docker split into partial messages, a
  health check's output Docker kept 4096 bytes of), MCParr joins the parts again, or removes the
  part of a held value left at the cut: any length at a cut it knows of, 3 characters or more at the
  start of the first log line of each stream in an answer, which may or may not go on from a line
  split before it. Values are found in the text as it came and with the characters a fence removes
  taken out (#167), and every value or part that overlaps another, such as a user name inside a
  password, is hidden with it under one marker. Until the
  redactor's last pass a held value stands as a mark of letters, so the shape patterns (an email
  address, a host name, a token) read the text around it as they would the value, and mask that
  shape whole as before, unless the held value supplied something the shape depends on, such as an
  `@`, digits, mixed case, hex, the start of a JWT, a boundary, or its length. Then the rest of that
  shape may show, never the held value. A held value used as a key before an `=` also masks the
  value after it, as the marker always has. A key of a result that the tool's output model names as
  a field at that place (in the model itself or a model inside it) is MCParr's text, not a
  service's, and is left as it is; so is a map's key where the model allows only fixed keys there (a
  `Literal` or an enum) and the key is one of them, and a value where that model allows only fixed
  values and the value is one of them. Every other key and every other value is cleaned, a free
  map key and a free-text value equal to a fixed one included. Where the model allows two kinds of
  object or two kinds of array at a place, or any value, what is there is cleaned whole, keys
  included. The redactor sees text as a fence will show it: text bound for a fence is redacted as
  the one line the fence makes of it; held values are found both as written and with the
  characters a fence removes taken out, each value also in the form such cleaning gives it, all at
  once and overlapping ones together; and those characters are removed before any shape is
  matched. So neither such a character nor a line break hides a secret's shape or a held value, or
  a part of one (#167), at a cut too (#134). A result that is no longer valid once cleaned is not
  returned.
  Errors carry the service, instance and HTTP status, never the URL.
  **Numbered markers (#333).** In a result or an error sent over HTTP,
  an address, host name, email, user name, tracker name, person's name or device name reads
  `[REDACTED-IP-1]`, `[REDACTED-HOST-1]`, `[REDACTED-EMAIL-1]`, `[REDACTED-USER-1]`,
  `[REDACTED-TRACKER-1]`, `[REDACTED-NAME-1]` or `[REDACTED-DEVICE-1]` (#535: the name a player reports
  for its device, which is what a person called it or, if nobody did, its model or browser, in the sessions and histories of Plex, Jellyfin, Emby, Tautulli and Tracearr, hidden
  unless a setting shows it, so two plays on one device can be told from two devices): one number for each value, the same in the structured
  data, the text and every call until MCParr restarts. In autobrr's errors, only the host of a
  link (right after `http://` or `https://`) has a number: any other run that autobrr hides as a
  host name reads `[REDACTED-HOST]`. A client cannot read the value from its
  marker. It can learn that two markers are one value, in which order values were first seen in the
  process, and how many distinct values the process has met. It can also test a guess: a value it
  puts in a tool argument that comes back in a masked text (a container's name for
  `docker_container`, a title for `sonarr_item`, `radarr_item`, `lidarr_item`, `calibreweb_find` or `stack_find`, a file's path or name for `tdarr_file`)
  comes back as the number of that value, so it learns whether its guess is the value that was
  masked. If the numbering fails, the call answers without numbers and logs one warning. Such a call, and any call over HTTP while numbers are off, still makes text from outside that is written like a numbered marker read as text. If a reload cannot clear the table of numbers, numbers stop and Health says so; the next reload tries again with a new table, whose numbers begin again. Near the 256 KiB limit a result over HTTP can hold one item fewer than over stdio, as a number is longer than a plain marker. A credential
  keeps `[REDACTED]`, also a user name that is held as one. At most 16 values of a kind are
  numbered in a call; a later one keeps the marker it has without numbers. Text from outside that is
  written like a numbered marker is made to read as text (its brackets become parentheses). Over
  stdio, in the log, in Activity and in the log export a marker has no number. The table behind
  the numbers is in memory, keeps at most 4,096 values of a kind, and forgets a value that a
  credential comes to equal. Within one running server, a number is never given to a second value, also after a restart or
  a reload that builds a new table: the highest number of each kind (a count, never a value) is
  stored with the row of the call, before the client has the result, and the numbers go on from
  there. A number from before a restart is no longer known to the Lookup page. If the database
  cannot be written or read, no call fails: the numbers go on in memory, may begin again after the
  next start, and Health and the Lookup page say so. A database restored from an older backup
  has lower counts, which MCParr cannot notice: numbers given since the backup can be given
  again. One data folder belongs to one running server. Two servers on one folder are not supported:
  they can give the same number to different values, and MCParr does not detect or warn about it.
  The counters stop at 999,999,999 of a kind, past which a marker reads without a number.
  A value pushed out (someone who can put many distinct addresses into results can do it, 16 new
  ones a call) gets a new number when it returns, never an old one. A result with a value past the 16th ends
  its text with a line that says those have no number.
- R5. **Untrusted text is data.** Every free-text value from a service (titles, release names, torrent
  names, announces, log lines) is fenced as `<<untrusted:SERVICE.FIELD>>…<</>>`, its own angle brackets
  escaped, control, zero-width and bidi characters stripped, and its length capped.
  A name the assistant takes from an answer and hands to the next tool (#505) has its whole fences
  removed and `&amp;`, `&lt;` and `&gt;` undone once, in every argument that is free text, where the
  arguments are validated; an argument with a fixed set of values or a pattern is never loosened by
  it, and lengths are checked on the result. What the fence cannot give back stays as it is: a cut
  text keeps its truncation marker, removed characters and line breaks are not restored, and a
  masked word such as `[REDACTED-HOST-1]` is never unmasked. Someone who types `&amp;` meaning those
  five characters searches for `&` (type `&amp;amp;` for them); a search only reads.
- R6. **Fail closed.** An unknown tool name in the allowlist, an unknown config key or an unreadable
  credential file stops startup with a clear message. A wrong value in the settings for changes does not
  stop MCParr; no change is switched on because of it, and the Changes page shows the mistake.
- R7. **The assistant cannot reconfigure MCParr.** No MCP tool reads or changes the configuration, a
  credential, the tool allowlist, the log level or a log export destination. Only the web interface,
  behind its own login, and the config file on disk change them; a test proves no tool reaches the
  interface's routes. A tool may keep what it read from an instance in MCParr's database, so a later
  call need not read it again (`tdarr_missing_video`, #118): bounded, never configuration, never
  taken from an argument, and dropped once its instance is removed or renamed: at the server's
  hourly prune, or when a process that only serves stdio starts.

## 7. Web interface

A browser interface for configuring MCParr and seeing what it has done. It looks and behaves like the
Servarr apps, so their users feel at home: a left sidebar of sections with icons, a page toolbar of
actions, sortable tables, edit forms in modals, a health count in the sidebar, a dark theme by default and
a light one. Sonarr, Radarr and Prowlarr are GPL-3.0 (their repositories, read 2026-12-16), so MCParr
recreates the conventions in its own code: no Servarr code, CSS, icons, artwork or logo is copied. Icons
come from a permissively licensed set, listed in `THIRD_PARTY_NOTICES`.

Pages:

| Page | What it shows or does |
|---|---|
| Home | The page after signing in. A row of figures (apps that answer, warnings, calls in 24 hours with the failed ones, tools that are on), what needs attention, the apps in a table with their version, answer time and state, how to connect an assistant (the address of `/mcp`, the bearer token, the commands to copy), the latest calls and failures, what the assistant may see, and the system's version and log export. On an install with no app it shows the first steps. The states come from one kept answer shared with Instances (`GET /api/v1/states`: the probes of `stack_health`, kept for 60 seconds, sent only when someone asks). |
| Activity | Every tool call: time, client, tool, instance, arguments (redacted), outcome, duration, result size, and the transport (stdio or HTTP) with, over HTTP, the client address after `server.trusted_proxies` (#324). Filters by tool, instance and outcome. Results themselves are not kept. |
| Journal | The record of changes: every change sent, refused or asked about, and every change of what may be changed, newest first, one entry per change opening to its steps. Filters by event and by what needs a look, a full check, marking an unknown outcome as looked at, and accepting a restored backup. |
| Instances | One card per configured instance, sorted by name, with its icon, its state in words and its version. Add and edit in a modal: kind, an optional friendly name (#468: shown first, with the app and the id small and gray beside it, on every page; the id stays what a tool takes), id (`name` in `config.yaml`), URL, credential, enabled. A Test button sends that kind's status request from the R1 list (never the app's own connection-test endpoint), with R1's no-redirect rule and timeout; for a kind read from files (Kometa, Recyclarr, qbit_manage, OpenAudible, an ingest folder), it checks that the mount is readable and the expected file is there. |
| Tools and Masking | One page, with a drawer for each app (#461). Closed, a drawer is one row: the app's name, how many of its tools are on, and what it shows beyond the defaults. Open, it has the app's tools (description, the requests it may send as a read-only view of the R1 list, or "reads a file", and a switch each, which is the allowlist, with a switch for all of the app's tools that changes switches only) and the kinds of value it may show the assistant, as Masked or Shown, one setting per kind (a credential has none: it is said once for every app), with a warning where a setting shows more than its default. The tools that belong to no app (`stack_find`, `stack_health`) have their own place, and show of an app nothing that the defaults or that app's setting hide. A search, filters, Open all and Close all, a count of unsaved changes and a question before leaving. One Save writes the `tools` and `masking` sections together, in one request, or neither (`PUT /api/v1/apps`; the older `PUT`s to `/api/v1/tools` and `/api/v1/settings/masking` still work); a change applies at Save with no password, and the log of masking changes is on the page. The old addresses of the two pages lead here. |
| Settings, General | Bind address, port and URL base (these three apply at the next restart), the allowed Host names and Origins (section 8), the login, the HTTP transport (on or off; its bearer token is made on Home), log level, retention of activity (default 30 days) and of application-log records (default 14 days), and how long a changed credential's old value is still removed from answers (default 30 days). |
| Settings, Access | Bearer tokens: make, edit (name or level) and revoke, with when each was made, expires and was last used. A new token is read-only unless another level is chosen when it is made; a level above read-only is recorded in the journal before the token is written, and `default` is never given one. A rename sets the level back to read-only. |
| Settings, Changes | Allow changes with its time limit, what the running server offers, and Turn everything off. A drawer for each app with a switch for each change, all off by default, who confirms it, and the tags or containers it works on. Protected tags and limits under Advanced. |
| Settings, Logging | Log export destinations (section 8): add, edit, switch off, and a Test button that sends one test message. |
| Settings, UI | Theme (dark, light, follow the system), date and time formats. |
| System, Status | Folded into Home (its address still opens Home): version, runtime, data directory, and health messages (an unreachable instance, a credential the app rejects, a tool switched on whose instance is missing, a credential value short enough to mask ordinary words, a user name found in text MCParr returned or logged, a server process that isn't the MCParr release installed on disk). |
| System, Logs | MCParr's own log in a table with a level filter, and its rotated log files to view or download. |

Rules for the interface (each proven by a test):

- Login is always required; there is no "off for local addresses" setting. The administrator is created
  either with a CLI command (`mcparr admin create`, which prompts for the password and never takes it as
  an argument) or on the first visit with a one-time setup token. The token exists only while no
  administrator exists: at each start without one, the server writes a new token to a file in the data
  directory with mode `0600`, never to a log, the database or an export, and deletes it when an
  administrator is created, however that happens; from then on the setup page returns not-found. Wrong
  tokens are rate-limited like logins. Passwords are hashed with Argon2id; the session cookie is `HttpOnly`, `Secure` when
  served over HTTPS, and `SameSite=Strict`; every change carries a CSRF token; failed logins are
  rate-limited.
- A stored credential is never sent back to the browser: the form shows that it is set and offers to
  replace it. The HTTP transport's bearer token is shown once, when it is created or regenerated, and
  stored as a hash.
- Every credential, stored or named by a reference, is sent only to an origin (scheme, host and port) the
  administrator has confirmed for it. Confirmed bindings are kept in the database, and the HTTP client
  checks them on every request. An instance with no confirmed binding sends no credential and shows a
  health message: that covers an instance or reference added or changed by editing `config.yaml` by
  hand, and every instance of an install configured from files. In the interface, a Save confirms the
  address it writes (a new instance, a changed URL or name, a reference named in another instance), with
  no password: the form names the address beside the buttons first. An address changed by hand is
  confirmed only by its own button, "Confirm address", a request that changes nothing else; a Save that
  changes something else leaves it unconfirmed. Test sends the credential to the address in the form,
  also an unconfirmed one, and records no binding. Given up (#369): the interface used to ask for the
  administrator's password to confirm an address, so a stolen session could not point a credential at
  another host. It no longer does. A person at a signed-in browser, or anyone holding its session, can
  point a stored credential at another server. They can also name an environment variable or a file as
  a credential's source and send its value to an address of their choice, by Test or by saving an
  instance, make a new MCP token, add a log destination, and change the allowlists, the trusted proxies
  and the address the server listens on. A file source may not read one of MCParr's own files, and
  is refused at Save, at Test and at use. What guards the rest: a session ends after a day idle or
  seven days, signing out ends it, HTTPS keeps it from being read in transit, and the Origin and CSRF
  checks and the throttles stand in front of every change; the HTTP client's check on every request
  but a Test's guards the stored credentials. The password is asked
  for again only to change the administrator's username or password, and a `password` sent with any
  other request is refused as an unknown field.
- Text from the services and the logs is rendered as text, never as HTML.
- A content security policy without inline script, and `frame-ancestors 'none'`.
- A change applies without a restart, except the bind address, port and URL base. Every MCParr process (the server, and any `mcparr --stdio`
  process a client starts, which serves no interface) reads `config.yaml` at start and reloads it when it,
  the credential file or a referenced credential file changes; on reload it rebuilds its tool registry and sends MCP's `tools/list_changed` notification
  to its own clients. A reload that fails validation keeps the running configuration and raises a health
  message.

Each instance kind declares its fields (URL, credential, options) in one schema, and the instance form
is generated from it, so adding a service needs no interface code.

## 8. Configuration, transport, distribution

- The data directory (`/config` in the container) holds `config.yaml`, the database and the log files.
  The web interface edits `config.yaml` with an atomic write, after the same validation as startup.
- Logs and processes: every process writes its application-log records and activity entries, after the R4
  redactor, to the database (SQLite in WAL mode with a busy timeout, so several processes can write). The
  server process writes the rotated log files from it and prints its own application log to standard
  output, as containers expect. A stdio process never writes to standard output, which is its MCP
  channel; it writes to the database and to standard error.
- Credentials: the credential file is a separate file in the data directory with mode `0600`. MCParr
  creates it at its first start, and it always holds the per-install secret of R1, even when every
  credential is a reference; a credential file that exists but cannot be read stops startup (R6).
  Credentials entered in the interface are stored in it. Or, instead, the config names a reference, which the interface shows without reading the
  value back. A reference is an environment variable name, or a file with a format and an optional key:
  `raw` (the whole file, trimmed), `dotenv` (the value of `KEY=`), or `yaml` (a dotted path such as
  `qbt.pass`). A credential with several parts (a login's user and password) has one reference per part.
  A file reference may not name one of MCParr's own files in its data directory
  (`credentials.json`, `mcparr.db` with its `-wal`, `-shm` and `-journal`, `config.yaml` and
  `config.yaml.bak`, `setup-token`, `journal.key`, `journal.head`, and the temporary files made
  when writing them), however the path is spelled (a link, `..`, a hard link), and also where one
  of them is itself a link to a file elsewhere. It is refused at Save and at Test, and stops startup like a missing file; any
  other file there, such as a key file you keep in the data directory, is read as before.
  A referenced value that is not a plain string (a YAML tag such as `!ENV`, a list) is refused at startup
  (R6).
- One port serves the interface at `/`, its API at `/api/v1` (session login), `/healthz` and, when switched on, the
  MCP Streamable HTTP transport at `/mcp` (bearer token, and Origin validation as the MCP transport
  specification requires). A Host allowlist applies to the whole port, against DNS rebinding; its entries
  are names or addresses without a port, matched against the `Host` header with its port removed. The
  Origin allowlist also applies to the whole port (the interface, `/api/v1` and `/mcp`): a request whose
  `Origin` header is not on it is refused with 403; a request without an `Origin` header (a non-browser
  MCP client) still passes the Host check and its own authentication. Its entries are full origins
  (`scheme://host[:port]`). `GET /healthz` needs no login and no token, for an uptime monitor (#675): it
  answers only `{"status":"ok"}` (200) or `{"status":"unhealthy"}` (503, the database cannot be read),
  never a reason, a version, a name or a setting, and sends no request to an app. Both
  lists are set in Settings, General, in `config.yaml` (`server.allowed_hosts`, `server.allowed_origins`) or by
  the environment (`MCPARR_ALLOWED_HOSTS`, `MCPARR_ALLOWED_ORIGINS`, which win), so a locked-out
  interface can be fixed without it. Settings shows each list's effective value and where it comes
  from, and a list set by the environment is read-only there. By default the Host list holds only `localhost`
  and the Origin list only the server's own origins at `localhost`; a server bound to every
  address answers no other name until one is set, and says so in its log at start. `mcparr --stdio` serves
  MCP over stdio for a local client. The builder picks a default port that no Servarr app uses by default.
- Distribution: a Python package runnable with `uvx mcparr`, and a container image that runs as a non-root
  user. The address the server listens on is `server.bind` (`127.0.0.1` by default), or `MCPARR_BIND`,
  which wins, so the image can listen on every IPv4 address (`0.0.0.0`) before any `config.yaml` exists; Settings shows
  it read-only when the environment sets it. File sources (OpenAudible, Kometa and qbit_manage logs, an
  ingest folder) are read-only mounts.

### Log export

MCParr can send its logs to one or more syslog collectors, so they land wherever the user keeps logs
(VictoriaLogs, Graylog, Splunk, a SIEM, or a relay such as Vector or rsyslog).

- Two streams, each switched on per destination: the application log, and the activity log (one entry
  per tool call, with the fields of the Activity page except the transport and client address;
  never a tool's results).
- Format: syslog per RFC 5424 (the default) or RFC 3164 (for collectors that parse only the older form),
  chosen per destination, app name `mcparr`, with a configurable facility and hostname, and the
  severity mapped from the log level. The message is one JSON object per entry (time, stream, level,
  message and, for activity, its fields) so a collector can index fields; a plain-text option is there
  for collectors that cannot parse JSON. Every exported record is one line: in any format, CR, LF and
  other control characters in the text are escaped, so text from a service cannot forge a second record,
  and the header fields (hostname, app name) are limited to the characters the RFC allows. A record
  longer than a configurable limit (default 8 KiB) is cut, with a marker saying so.
- Transport: UDP; TCP with newline framing or octet counting (both in RFC 6587; newline is the default,
  as rsyslog and Vector expect); or TLS (RFC 5425), which uses octet counting, with certificate checks
  on by default.
- The server process is the only exporter, and it holds a lease in the database while it exports, so a
  second server on the same data directory (an overlapping container replacement) waits instead of
  sending the same records. It reads new records from the database in order, so entries
  written by short-lived stdio processes are exported too, and remembers per destination the last record
  sent, so a restart neither loses nor repeats entries. Export never slows a tool call. A destination
  that fails reconnects with backoff and catches up; if it falls so far behind that retention removes
  records before they are sent, the gap is counted. A failing or lagging destination shows as a health
  message on Home, under Needs attention.
- Export runs only while the server process runs: an install that only ever runs `mcparr --stdio`
  exports nothing.

## 9. Technology

Python 3.12 or later, the official MCP Python SDK, `httpx`, `pydantic` models for output schemas, an ASGI
web framework (Starlette or FastAPI), SQLite for activity, and `pytest`. The interface is React with
TypeScript in strict mode, built with Vite into static files that ship inside the package and the image.
Every tool declares an output schema and returns structured content plus one text block: a short text
form (a count line and one line per item), then the structured content serialized as JSON, as the MCP
specification recommends for clients that give the model only text.

## 10. Quality bar and acceptance

- Unit tests per service against hand-built or recorded fixtures: each projection drops an unlisted field;
  seeded secrets (an API key, a passkey in an announce URL, a Plex token, an email address, an IPv4 and
  an IPv6 address, an Audible key in a log line) never appear; a four-part version string such as
  `4.0.20.3014` in free text is left intact; untrusted text is fenced and escaped.
- The R1 request-list test, including a Tautulli `cmd` and a Tdarr operation outside the list, a title
  argument holding `/`, `?` and `&`, and a Tdarr argument holding a JSON fragment; the R2
  registry test; config tests for R6; the R7 route test.
- Log export tests: RFC 5424 and RFC 3164 formats, both RFC 6587 framings, and TLS with octet counting,
  against a fake collector;
  a seeded secret absent from the bytes sent; entries from a stdio process exported by the server after
  the stdio process exits; a down destination neither blocks a tool call nor loses entries within
  retention, and catches up when it returns; a TLS destination with a bad certificate refused; a seeded
  CR and LF in a service's text produce one record, not two, in every format and framing.
- Credential binding tests: a new instance naming an existing reference at another origin, and an
  instance whose URL changes, are bound by the Save that writes them, with no password; an address
  changed by hand is bound only by the confirm request, and not by a Save of something else; a
  password sent with any change but the login's is refused; every route of the interface refuses a
  request with no session, with only the MCP bearer token, and (for a change) with no CSRF token or no
  Origin.
- Setup and login tests: the setup page refuses without the setup token; the token works once, is gone
  and the page returns not-found once an administrator exists (also when created with the CLI), and the
  token appears in no stored, logged or exported record; a qBittorrent login rejected in one process is
  not attempted by a second process, also in an install that names only references, whose credential
  file is created at first start and keeps its secret across restarts.
- Binding tests: an instance added or changed by a hand edit of `config.yaml`, and every instance of an
  install configured from files, sends no credential until its binding is confirmed in the interface
  by the confirm request.
- Interface tests: each rule in section 7; no stored credential in any `/api/v1` response; Playwright
  end-to-end tests for first-run setup, login, adding and testing an instance, switching a tool off and
  seeing it leave the tool list, and reading the logs.
- At least 90% line and branch coverage of the Python code.
- README: install, configuration, screenshots of the interface, a per-service table (endpoints read,
  least-privileged credential, what is never returned), the security model and the hard rules.
- `SECURITY.md`, `LICENSE` (MIT), `THIRD_PARTY_NOTICES`.
- CI: lint, type check (Python and TypeScript), tests, interface build, container build.

## 11. Build order

One pull request each, each small enough for one review to converge:

1. Skeleton: config and its reload, credential references and the origin-binding check, transports,
   allowlist, fencing, redaction, the request-list harness, the shared database (activity, application
   log, stored login rejections), `stack_health`.
2. Interface shell: login and first-run setup, layout and themes, System Status and Logs.
3. Interface: Instances (the generated forms and Test), Tools, Settings, Activity.
4. Log export, and its Settings page.
5. Sonarr, Radarr, Bazarr, Prowlarr.
6. qBittorrent, qbit_manage, autobrr, FlareSolverr, MouseHole.
7. Seerr, Maintainerr, Plex, Tautulli, Kometa, Recyclarr.
8. Tdarr.
9. ReadMeABook, Shelfmark, Calibre-Web, OpenAudible.
10. The Docker and Kuma modules, `stack_find`, the README and a first release.

Later, not in the MVP: more changes like these, such as requeuing a file. None of
them breaks R1. A separate design.

## 12. Decided

- Python (section 9): arrchimedes' clients can be reused, and the official SDK is mature.
- The name: on 2026-12-16 `mcparr` was unregistered on PyPI and npm, and `github.com/cameronsjo/mcparr`,
  which a web search listed, returned 404.

## 13. For the builder

Build in this repository, following section 11 and `AGENTS.md`. Test against fixtures, never against a
live private-tracker indexer.

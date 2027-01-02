# Changelog

Each release's notes, newest first. The Release workflow publishes a version's section, from its
heading to the next, as the notes of that version's GitHub Release.

## 0.10.0

MCParr can now search for episodes, movies and albums you name, and approve requests in Seerr, each
off until you switch it on. It can also refuse to restart a container while its media server plays.

**Upgrading from 0.9.0:**

- Change the image tag from `0.9` to `0.10` and recreate the container, or upgrade the PyPI install
  and restart it. Upgrade every MCParr that shares a data folder together.
- The changes you switched on stay on, and the new ones are off. Every token keeps its level.
- If you let the assistant confirm monitoring, a change of 2 or more episodes or albums now asks a
  person. With no one there to answer, it isn't made.
- Indexer searches and approvals need a token with the new level **Read, write and search**. A
  **Read and write** token can't make them, and neither can the `default` token or stdio.
- 0.9.0 opens the data folder of 0.10.0, so you can
  [go back](https://github.com/dadcoachengineer/mcparr/blob/v0.10.0/docs/install.md#upgrading-to-0100-and-going-back).
  Read that first if you chose **No one** for an indexer search or an approval, or tied a container
  to a media server.

**Added:**

- **Search for episodes, movies and albums** in Sonarr, Radarr and Lidarr, up to 25 you name. Never
  a season, series or library search. The app may download what it finds, and may replace a file
  you have. MCParr asks you first. Where you choose **No one**, one item runs without a question, up
  to 20 an hour and 100 a day
  ([changes](https://github.com/dadcoachengineer/mcparr/blob/v0.10.0/docs/changes.md#searching-for-episodes-movies-and-albums)).
- **Approve requests** in Seerr, Overseerr and Jellyseerr. Radarr or Sonarr may then search and
  download, and MCParr can't undo it. One question covers up to 20 requests at the default limits,
  never more than 25. Where you choose **No one**, one movie runs without a question; a show, or
  more than one request, still asks you. MCParr approves one request of a show at a time, and the
  next 5 minutes later, because two close together can lose a season. A show's 4K and other
  requests don't wait for each other
  ([changes](https://github.com/dadcoachengineer/mcparr/blob/v0.10.0/docs/changes.md#approving-a-request)).
- **Read, write and search**, a token level for indexer searches and approvals.
- **No restart while something plays.** Tie a container to your Plex, Jellyfin or Emby instance
  under **Settings, Changes**. MCParr then refuses to restart it while that server plays, or while
  it can't tell. Other containers restart as before
  ([changes](https://github.com/dadcoachengineer/mcparr/blob/v0.10.0/docs/changes.md#while-something-is-playing),
  [#674](https://github.com/dadcoachengineer/mcparr/issues/674)).

**Changed:**

- A change of the monitoring of 2 or more episodes or albums now always asks a person, also where
  you let the assistant confirm.
- MCParr now tells the assistant never to ask you to confirm one change twice, and who asks
  ([changes](https://github.com/dadcoachengineer/mcparr/blob/v0.10.0/docs/changes.md#how-often-you-are-asked)).

**Fixed:**

- `stack_health`'s first line no longer counts a disabled instance in the total, and an answer cut
  to fit no longer lists one as having a problem
  ([#696](https://github.com/dadcoachengineer/mcparr/issues/696)).
- An answer that comes after its question closed now says so, unless MCParr restarted in between,
  and the **Journal** records it. The **Journal** names a change's switch as the **Changes** page
  does, and says which limit refused a call
  ([#699](https://github.com/dadcoachengineer/mcparr/issues/699)).

## 0.9.0

**Settings, Changes** is simpler: what is on now is at the top, and changes can turn themselves off
after a while. Nothing changes in which changes MCParr can make, when it asks you, or what it sends
to your apps.

**Upgrading from 0.8.1:**

- Change the image tag from `0.8` to `0.9` and recreate the container, or upgrade the PyPI install
  and restart it. Upgrade every MCParr that shares a data folder together.
- The changes you switched on stay on, with no time limit until you choose one. Every token keeps
  its level.
- The data folder stays as it is, so you can
  [go back to 0.8.1](https://github.com/dadcoachengineer/mcparr/blob/v0.9.0/docs/install.md#upgrading-to-090-and-going-back).
  If you set a time limit, first press **Turn everything off**, or remove the `enabled_until` line
  from `config.yaml` where that button is greyed out.

**Added:**

- **Settings, Changes** is new. At the top: **Allow changes**, what is on now, and **Turn
  everything off**, which saves at once. Below, one line for each app opens to its changes, who
  confirms each, and its tags or containers. Protected tags and limits are under **Advanced**.
- **Allow changes** can turn itself off after 1, 4 or 24 hours, or stay on until you turn it off.
  The page offers 1 hour first. MCParr 0.8.1 switches nothing on while a time limit is set
  ([changes](https://github.com/dadcoachengineer/mcparr/blob/v0.9.0/docs/changes.md#a-time-limit)).
- **Make a token** has a **Level** field. **Read only** stays the default.
- Where changes are on but your assistant is offered no tool for them, `stack_health` now says why:
  the token's level, the `default` token, or stdio
  ([#680](https://github.com/dadcoachengineer/mcparr/issues/680)).
- While changes are on, every other page says so in one line that leads to **Settings, Changes**.

**Changed:**

- After a change that MCParr asked you about, the answer says that the question was answered with
  **Run**. It does not claim that a person answered. A change the assistant confirmed does not say
  it ([#679](https://github.com/dadcoachengineer/mcparr/issues/679)).
- The refusal for a container under **Never restart** now uses those words, not "essential"
  ([#679](https://github.com/dadcoachengineer/mcparr/issues/679)).
- The token level **Local changes** is now called **Read and write**. `tokens.json`, the API and the
  command line still say `local`.
- The switch for each kind of change is gone from the page: switching on a change now switches on
  its kind too. A change that was on under a kind that was off shows as off, and stays off until you
  switch it on.
- **Tags MCParr may change** is now **Tags it may use**, and **A person** under **Who confirms** is
  now **Me**.
- The **Journal** says its short words, such as `gate` and `guard: …`, as sentences. What is
  stored does not change.

**Fixed:**

- **Test** of an app that can't be reached now writes the "can't be reached" line alone, not a
  second line after it. A Test soon after, within that line's minute, still writes its own
  ([#688](https://github.com/dadcoachengineer/mcparr/issues/688)).
- A refused change that lists allowed names, such as tags or containers, now leaves out a name
  that MCParr would refuse for a stored user name, password or key in it, or would partly hide, and
  only counts it
  ([#689](https://github.com/dadcoachengineer/mcparr/issues/689)).
- A tag change in Sonarr, Radarr or Lidarr that was read back as asked now says which tags were
  added or removed. Before, it said what was asked for
  ([#679](https://github.com/dadcoachengineer/mcparr/issues/679)).

## 0.8.1

A save could remove an app's stored login. This release fixes that, and makes refusals and problems
clearer. Nothing changes in what MCParr may change, when it asks you, or what it sends.

**Upgrading from 0.8.0:**

- **Check your logins.** If you ever edited Uptime Kuma, Transmission, Tdarr, Threadfin or Shelfmark
  under **Instances**, its login may be gone. Open the app there with **Show advanced** off: a
  stored login says so, such as "API key is set". If yours is gone, type it again and save. Home may
  not show it: an app that answers without a login still says **Working**, as Threadfin always does.
- Pull the image again and recreate the container: the tag `0.8` now means 0.8.1. Or upgrade the
  PyPI install and restart it. Upgrade every MCParr that shares a data folder together.
- There is no new setting, and the data folder stays as it is. You can go back to 0.8.0 by changing
  the tag to `0.8.0`, but there a save can remove a login again.

**Fixed:**

- Saving an app under **Instances**, even just its new name, removed its stored login if the app's
  login is optional: Uptime Kuma, Transmission, Tdarr, Threadfin and Shelfmark, in every version up
  to 0.8.0. For qBittorrent the save was refused instead. A save now keeps the login
  ([#682](https://github.com/dadcoachengineer/mcparr/issues/682)).
- The Journal now records a change refused because a tag or a container is not on your lists, with
  the reason and what was asked for, masked
  ([#677](https://github.com/dadcoachengineer/mcparr/issues/677)).

**Added:**

- `/healthz`, a health check for an uptime monitor such as Uptime Kuma. It needs no login or token
  and says only whether MCParr is up
  ([#675](https://github.com/dadcoachengineer/mcparr/issues/675)).
- **Settings, Changes** warns of a saved name under **Tags MCParr may change** or **May be restarted**
  that contains a user name MCParr stores, since a change with it can be refused
  ([#678](https://github.com/dadcoachengineer/mcparr/issues/678)).
- A warning before a save that removes a stored login, such as "Saving removes the stored API key."

**Changed:**

- An app that can't be reached now gets one short line in the log, at most once a minute, that says
  which app and what failed. The full error is there at debug level.
- **Home**, the instance **Test** and the **Journal** say what is wrong, or what was changed, in
  plainer words.
- A change refused for its text now says that the text may contain a user name, password or key
  that MCParr stores, or characters or a size it does not accept, so your allowed lists may not be
  the cause
  ([#678](https://github.com/dadcoachengineer/mcparr/issues/678)).
- In an app's form, why a save failed now shows beside **Save**, and the buttons stay in view as
  you scroll.

## 0.8.0

More changes your assistant can make: in Sonarr, Radarr, Lidarr, qBittorrent, Docker and Seerr.
Each is off until you switch it on, and MCParr asks you first unless you let the assistant confirm.
Some always need your yes, such as declining a request, making a new tag and any change to a torrent
on a private tracker.

**Upgrading from 0.7.1:**

- Change the image tag from `0.7` to `0.8` and recreate the container, or upgrade the PyPI install
  and restart it. Then reconnect every client, so that it reads the new tools.
- Upgrade every MCParr that shares a data folder together, and each computer that runs
  `mcparr --stdio` by itself.
- The data folder stays as it is, and the changes you switched on stay on. You can
  [go back to 0.7.1](https://github.com/dadcoachengineer/mcparr/blob/v0.8.0/docs/install.md#upgrading-to-080-and-going-back).
- To use the new changes: tags and containers work only for the names you list under **Settings,
  Changes**, and restarting a container also needs
  [a socket proxy that allows the restart](https://github.com/dadcoachengineer/mcparr/blob/v0.8.0/docs/restart-proxy.md).
- If you go back to 0.7.1 after making a new `default` token, that token keeps working, but 0.7.1
  is more likely to miss it if it stands alone in a log line.

**Added:**

- Changes in Sonarr, Radarr and Lidarr, each off until you switch it on: monitor or unmonitor
  episodes, movies and albums, set a quality profile, add or remove tags, and create a tag
  ([Changes](https://github.com/dadcoachengineer/mcparr/blob/v0.8.0/docs/changes.md#sonarr-radarr-and-lidarr)). Tags are added or removed only where you
  allow them. A tag change shows the tags it adds or removes, and its preview and question say how
  many others stay.
- Two changes for qBittorrent, each off until you switch it on: `qbittorrent_set_category` and
  `qbittorrent_change_tags`. A category is refused where it could move files or change share
  limits. Tags work only for those you allow. See
  [Changes](https://github.com/dadcoachengineer/mcparr/blob/v0.8.0/docs/changes.md#a-torrents-category-and-tags).
- **Restart a container** (`docker_restart_container`), off until you switch it on, for containers
  that you list. MCParr refuses some of those, such as its own and its socket proxy. It
  needs [a proxy that passes the restart](https://github.com/dadcoachengineer/mcparr/blob/v0.8.0/docs/restart-proxy.md). See
  [Changes](https://github.com/dadcoachengineer/mcparr/blob/v0.8.0/docs/changes.md#restarting-a-container).
- A change you can switch on, `seerr_decline_request`: decline a pending request in Seerr,
  Overseerr or Jellyseerr. MCParr always asks you first. The person who asked, and Seerr's
  notification channels, can be told, and MCParr can't undo it.
- **Settings, Changes** sets which tags MCParr may change and which are protected, and which
  containers it may restart. `config.yaml` works too.
- `sonarr_series` filters by `status`, `monitored` and `complete`. Complete means that Sonarr
  counts at least one episode and each one it counts has a file. Each row also says how many
  episodes it did not count (#646).

**Changed:**

- A new `default` bearer token starts with `mcp_default_`, so MCParr can tell it from other text
  and mask it in its log. One made before has no such start and keeps working.
- In `config.yaml`, a list of tags, containers or `person_clients` with a name that has a space at
  its start or end, or a character that does not show, is no longer read.
- The Journal names what a change to one of these lists added and removed.
- The Journal's "Another server took over" is now "MCParr took over changes". The opened
  entry and the guide say that a restart or an upgrade is the usual reason (#655).
- Where the answer to a change is lost, MCParr reads the app again and says what it found, if it
  could read it. The outcome stays unknown unless that proves the change, and nothing is sent
  again.
- The error answer of a change follows the service's masking settings, as the error of a read
  does. A credential is never shown.

**Fixed:**

- Looking up one torrent with `download`, and the category lists of qBittorrent and Transmission,
  now hide a tracker's passkey or user name also where it belongs to another torrent that is read,
  as the torrent list does (#661). On a very large library, names can be hidden, or Transmission's
  category list can give an error.
- Deluge's label list and `qbittorrent_log` now hide those values too (#661). Both read every
  torrent for that, and hide every name or message text where they can't; `note` says why. Reading
  the log can now stop after about 10 seconds: `search_stopped` is then `time`, and `next_offset`
  leads on.
- Where a list hides every torrent name because it is more than MCParr can mask, it now advises a
  smaller limit or a category only where that can help. Transmission and Deluge read every torrent
  whatever they are asked.
- An error that quotes an app's text, after a failed change or a request that Transmission refused,
  no longer loses the end mark of that text. Where the text cannot be shown safely with its marks,
  the error says that the details are left out (#651).
- A series with no episodes, for which Sonarr's list sends no statistics, now reads as 0 of 0
  episodes and size 0. In `sonarr_series`, `has_file`=false and `complete`=false find it, and it
  is no longer counted as not saying its size or files, as it was in 0.7.1. `sonarr_item` and
  `stack_find` say 0 episodes instead of leaving the count out.

## 0.7.1

Clearer answers, mostly from the first production test of 0.7.0. The apps and tools are the same,
and nothing changes in when MCParr asks you, or in what it sends to change something.

**Upgrading from 0.7.0:**

- Pull the image again and recreate the container: the tag `0.7` now means 0.7.1. Then reconnect
  every client. One that keeps 0.7.0's description of the tools can say "Structured content does not
  match the tool's output schema" until it reconnects.
- Upgrade each computer that runs `mcparr --stdio` by itself.
- There is no new setting, and `config.yaml` and the database stay as they are. You can go back to
  0.7.0 by changing the tag.

**Changed:**

- The answer to a successful change, and to a repeat of its call, also says in its structured part
  what was changed: a message, the series' title, and the value before and after.
- A "no" to MCParr's question now says which kind it was: **Do not run**, a decline by your program,
  or a form with no choice. None of them proves that a person answered.
- A pause for one series says why, when your own token's call started it.
- When a limit refuses a change after MCParr has read the series, the Journal row also says what was
  asked. Older rows stay as they are.
- The guide to changes (`docs/changes.md`) also names the **Submit** button of the Claude desktop app.
- **Sonarr's two series tools have their own titles.** `sonarr_item` is now "Sonarr series details".
- **A series line says more.** `sonarr_series` and `sonarr_item` say "not monitored" where that is
  so, and `sonarr_series` also gives the status, such as "ended".

**Fixed:**

- **Tdarr:** `tdarr_nodes` and `tdarr_queue` say when Tdarr's **Pause all nodes** is on, so a paused
  Tdarr no longer looks like a stuck one. `tdarr_queue` also says when every node with workers is
  paused by its own switch. When MCParr can't tell, it says unknown. To read the setting, both tools
  now send one more request. MCParr takes only the pause from it (#643).
- The kept answer to a repeated change could lose the mark that ends a title from Sonarr, for a
  title such as "Secret: Example" on a series with no year. MCParr now leaves the details out where
  that would happen.

## 0.7.0

MCParr can now make one change: turn monitoring of a Sonarr series on or off. It is off by default.
Everything else still only reads, with the same 32 apps.

**Upgrading from 0.6.3:**

- Pull the image again with the tag `0.7` and recreate the container, then reconnect every client.
  Upgrade each computer that runs `mcparr --stdio` by itself. 0.5.0's data folder can be upgraded
  too.
- Nothing is switched on. `config.yaml` is not rewritten, the database gains tables, and every token
  only reads until you give it a level.
- **Going back to 0.6.3 or older:** if anything was ever saved on the Changes page, run
  `mcparr config strip-writes` **before** you change the version, while 0.7.0 is still installed.
  Older releases refuse to start with the `writes` section. A token may have its level again when
  you upgrade again, so revoke what you don't trust.
  [The upgrade guide](https://github.com/dadcoachengineer/mcparr/blob/v0.7.0/docs/install.md) has
  the details, also for restoring a copy of the data folder.

**New:**

- **Monitor or unmonitor a series in Sonarr** (`sonarr_set_monitored`). Sonarr may download episodes
  of a series you monitor. Unmonitoring does not stop downloads already started.
- **MCParr asks you before each change,** unless you let the assistant confirm. If you confirm, a
  program that can't show the question can't make the change. A yes shows that the program answered,
  not that a person did. If the assistant confirms, it can make the change without showing it to you.
- **Each change is sent at most once and recorded** in a journal, with limits on how many.
- **A level for each token.** Every token only reads until you raise it.
- **`mcparr config strip-writes`,** for going back.

[Changes](https://github.com/dadcoachengineer/mcparr/blob/v0.7.0/docs/changes.md) says how to switch
it on.

**Fixed:**

- **A token just made or revoked could briefly be judged by the old list.** While MCParr was reading
  the token files again, as its hourly cleanup could, a request arriving during the read was
  checked against the list from before: a new token was refused, and a revoked one was still
  accepted until the read ended.

## 0.6.3

Corrections from the first days with 0.6.2, and a few things its testers asked for. The apps and
tools are the same as in 0.6.2, and MCParr is still read-only.

**Upgrading from 0.6.2:**

- Pull the image again and recreate the container: the tag `0.6` now means 0.6.3. Then reconnect
  every client. One that keeps 0.6.2's description of the tools can say "Structured content does not
  match the tool's output schema" until it reconnects.
- Upgrade each computer that runs `mcparr --stdio` by itself.
- **Going back to 0.6.2:** if you use the new `local_accounts` setting of a Seerr instance, take it
  out first: remove every row in the instance's form and save, or delete the `local_accounts` lines
  from `config.yaml`, and the `options:` line above them if nothing else stands under it. 0.6.2
  refuses a file that has the setting, even with an empty list.
  [The upgrade guide](https://github.com/dadcoachengineer/mcparr/blob/v0.6.3/docs/install.md) has
  the details.

**New:**

- **`stack_timeline` says which containers were removed** ([#623](https://github.com/dadcoachengineer/mcparr/issues/623)) between two snapshots of a
  Docker. The database keeps two keyed codes for each container and no name. Names are held in
  memory only, so after a restart the answer gives just the number. A snapshot reads one more
  container list for this, unless `docker_containers` is switched off, and removals are reported only
  between two snapshots taken since the upgrade.
- **`stack_timeline` says how much space was free** ([#627](https://github.com/dadcoachengineer/mcparr/issues/627)) where Sonarr, Radarr and Lidarr keep
  their media, with the time of the snapshot it comes from. It sends no request for this.
- **Narrow `seerr_requests` by title or by person** ([#627](https://github.com/dadcoachengineer/mcparr/issues/627)). `search` compares the titles that
  Sonarr and Radarr hold, passing over accents and case, among up to 2,000 requests a call, and says
  how many it read. `person` takes the code an earlier answer gave. For it, MCParr now reads Seerr's
  user list (`GET /api/v1/user`).
- **Say which person a local Seerr account is** ([#611](https://github.com/dadcoachengineer/mcparr/issues/611)). The `local_accounts` setting of a Seerr
  instance gives that account's requests a `person` code, and the answer says that the code comes
  from the setting. In the instance's form it shows with **Show advanced** on.
- **Leave lines out of a log** ([#627](https://github.com/dadcoachengineer/mcparr/issues/627)). `docker_logs` takes `exclude`, such as a text that all of
  an unpacker's progress lines hold. The call reads back through the last 2,000 lines until the lines
  asked for are left, and says how many it left out.

**Fixed:**

- **A container that keeps crashing is listed as trouble also when its name is hidden**
  ([#618](https://github.com/dadcoachengineer/mcparr/issues/618)). `stack_timeline` couldn't read its restart count before.
- **`seerr_requests` leads to the last request** ([#624](https://github.com/dadcoachengineer/mcparr/issues/624)). When its last page was cut for size, it
  named no next `offset`, and a reader stopped early.
- **A search that matches nothing says so** ([#625](https://github.com/dadcoachengineer/mcparr/issues/625)). `npm_proxy_hosts` said "0 of 0 proxy hosts",
  as if there were none. It now says how many it searched. `radarr_item`, `sonarr_item`,
  `lidarr_item` and `calibreweb_find` also say that nothing matches.
- **A cut page of `qbittorrent_log` says how many older messages follow in all** ([#626](https://github.com/dadcoachengineer/mcparr/issues/626)), except
  with `contains`, where the number isn't known.
- **One Save or Test marks the wrong fields of a form together** ([#619](https://github.com/dadcoachengineer/mcparr/issues/619)). In Settings, General, a
  number not written in digits no longer hides a wrong bind address or URL base, and a port out of
  range no longer hides an allowed hosts or origins list that leaves you out. In the instance form,
  a wrong address, id, credential or value the page cannot read no longer hides another, and a taken
  id or friendly name is marked at its field. Two checks can still come later: with no list of
  allowed origins, this page's origin is judged once the port is right, and an environment variable
  or a file that a credential names is read once the rest of the form is right.

## 0.6.2

A token for each assistant, "what happened last night?" in one call, and lists of your whole
library. MCParr is still read-only, with the same 32 apps and seven new tools.

**Upgrading from 0.6.1:**

- Pull the image again and recreate the container: the tag `0.6` now means 0.6.2. Then reconnect
  every client. One that keeps 0.6.1's description of the tools can say "Structured content does not
  match the tool's output schema" until it reconnects, and doesn't know the new tools.
- Upgrade each computer that runs `mcparr --stdio` by itself.
- **Your token keeps working.** It's called `default` now, and the upgrade changes nothing about it.
- **MCParr keeps small snapshots of your apps now,** for 30 days, so that it can say what has
  changed. The switch is in Settings, General, and turning it off deletes them.
- **Going back to 0.6.1:** `default` works, and 0.6.1 refuses the other tokens. If you turned the
  snapshots off, turn them on again first, or take the line `keep_snapshots` out of `config.yaml`:
  0.6.1 refuses a file that has it. [The upgrade guide](https://github.com/dadcoachengineer/mcparr/blob/v0.6.2/docs/install.md)
  has the details.

**New:**

- **A token for each assistant** ([#464](https://github.com/dadcoachengineer/mcparr/issues/464)).
  Settings, Access lists the tokens with their expiry and last use, and makes, renames and revokes
  them. A revoked token is refused at the next request. Activity shows which token made a call.
  "Connect an assistant" on Home adds a token beside the others; before, it replaced the only one.
  On the command line there are `mcparr token make`, `list`, `rename` and `revoke`. `mcparr token`
  alone still prints a new token and replaces only `default`.
- **`stack_timeline` says what has happened since a time** ([#537](https://github.com/dadcoachengineer/mcparr/issues/537), [#612](https://github.com/dadcoachengineer/mcparr/issues/612)):
  24 hours unless you ask for more, up to 14 days. It reads Docker, Sonarr, Radarr, Lidarr and
  SABnzbd. Trouble comes first, then what was restarted or made anew, then ordinary successes as
  counts. A container that keeps crashing is told from one that was restarted by hand, also after an
  update that restarted everything. It says which apps it read and which not.
- **It also says what has changed** in your apps: another version, new or gone warnings, an app that
  stopped answering, and free space that fell by at least 50 GB and a tenth. For that,
  `stack_health` and `stack_timeline` take a snapshot of each app, at most every 6 hours. It holds
  no title, path or message, and a stack of 25 apps needs about 500 KB.
- **List a whole library** ([#536](https://github.com/dadcoachengineer/mcparr/issues/536)), with
  filters, a sort and totals: `radarr_movies`, `sonarr_series`, `lidarr_artists`,
  `jellyfin_library` and `emby_library`. They answer what is in 4K, what takes the most space, and
  what was added lately.
- **What has nobody watched?** `jellyfin_library` and `emby_library` answer it over all users. They
  say "nobody" only when every user could be read, and leave out a film somebody is part way
  through.
- **`qbittorrent_log`** reads qBittorrent's own warnings and errors, with a search
  ([#481](https://github.com/dadcoachengineer/mcparr/issues/481), [#598](https://github.com/dadcoachengineer/mcparr/issues/598)). Everyday messages are never read,
  and the name tried at a failed login is never shown.
- **An album in Lidarr is found by its title,** in `stack_find` and `lidarr_item`
  ([#538](https://github.com/dadcoachengineer/mcparr/issues/538)).
- **"Did they watch it?"** `tautulli_history` can be narrowed by title and by person
  ([#584](https://github.com/dadcoachengineer/mcparr/issues/584)).
- **A log check for a Docker instance** ([#480](https://github.com/dadcoachengineer/mcparr/issues/480)):
  it reads the last 500 lines of a container's log and shows how many values MCParr would hide in
  it. Only counts leave the server.
- **Forms mark wrong fields together,** each with its own sentence
  ([#558](https://github.com/dadcoachengineer/mcparr/issues/558), [#613](https://github.com/dadcoachengineer/mcparr/issues/613)).
  Some checks run only after others pass, so another field can be marked at the next Save.

**Fixed:**

- **`npm_proxy_hosts` matches `search` itself.** Before, it sent the text to Nginx Proxy Manager,
  which also searches values that MCParr hides. An assistant could so find out a hidden address
  piece by piece, by which hosts came back. This was found in our own review, and only a proxy host
  whose domain name is itself an IP address was open to it.
- **A password before a host with no dot is hidden too,** such as `user:Zq9xK3mV@nas`
  ([#562](https://github.com/dadcoachengineer/mcparr/issues/562)). It has to have 8 characters or
  more, no dot, a letter, and a digit or a mark. A shorter or simpler one can still show, unless
  MCParr holds it. The price: a label and a value written the same way are hidden as well, such as
  `commit:3f2a9bc1@main`.
- **The lists that 0.6.1 cut short can be read on**
  ([#519](https://github.com/dadcoachengineer/mcparr/issues/519), [#586](https://github.com/dadcoachengineer/mcparr/issues/586), [#597](https://github.com/dadcoachengineer/mcparr/issues/597)).
  The notes of 0.6.1 said that 21 lists could still be cut without a way to read on. There were
  more: the test that counted them had overlooked seven tools. `offset` goes up to 1,000,000 now.
  Where MCParr reads only part of a list, the answer says so: the first 500 rows of a queue, 2,000
  entries of Nginx Proxy Manager, Docker's last 2,000 lines and the 20,000 messages that
  qBittorrent keeps. A very long list of categories is still cut, and says so too.
- **A page past the end says so,** in every list
  ([#599](https://github.com/dadcoachengineer/mcparr/issues/599), [#614](https://github.com/dadcoachengineer/mcparr/issues/614)). Before, the answer was empty without
  a word.
- **A cut list says how many rows follow,** where the app gives the number
  ([#582](https://github.com/dadcoachengineer/mcparr/issues/582)).
- **A Seerr request by a local account says why its `person` is empty.**
- **Calibre-Web's search returns a book only if its title or authors match as shown.** One that
  Calibre-Web finds only by its series or a tag is not returned.
- **The notes of the queues promise less** ([#585](https://github.com/dadcoachengineer/mcparr/issues/585)):
  a row that the app matched to nothing can't be reached with `series_id`, `movie_id` or
  `artist_id`.

## 0.6.1

Fixes for what testing 0.6.0 on a real stack showed: a long list can be read to its end, and a log
says the right number of lines it leaves out. MCParr is still read-only, with the same apps and
tools.

**Upgrading from 0.6.0:**

- Pull the image again and recreate the container: the tag `0.6` now means 0.6.1. Then reconnect
  every client. One that keeps 0.6.0's description of the tools can say "Structured content does not
  match the tool's output schema" until it reconnects.
- Upgrade each computer that runs `mcparr --stdio` by itself.
- There is nothing to set, and the data directory stays as it is, so going back to 0.6.0 needs no
  step of its own.

**Fixed:**

- **Long lists can be read to their end.** 0.6.0 cut a long answer to fit a client and could not
  give the rest ([#574](https://github.com/dadcoachengineer/mcparr/issues/574)).
  These take `offset` now: `qbittorrent_torrents`, `tautulli_history`, `kuma_status`,
  `autobrr_releases`, `docker_logs`, `docker_containers`, `prowlarr_indexers`, `npm_proxy_hosts`,
  `npm_certificates` and `npm_access_lists`. While a list changes, reading on can repeat or skip an
  entry.
- **Every tool that reads on says how,** on each page that has a next one it can reach: "Ask with
  offset=N to read on." Before, a page that ended at your own `limit` often did not
  ([#580](https://github.com/dadcoachengineer/mcparr/issues/580)).
- **`docker_logs` says how many lines it leaves out.** With long lines it said 8 where it was 47
  ([#573](https://github.com/dadcoachengineer/mcparr/issues/573)). A log can be
  read back to Docker's last 2,000 lines, and the answer says when older ones may exist.
- **`autobrr_releases` gives a total only when it knows it.** With `push_status` it counted pushes,
  not releases ([#579](https://github.com/dadcoachengineer/mcparr/issues/579)).
- **The storage tools no longer contradict themselves.** They said that a root folder is on none of
  the listed disks, also when it was on one
  ([#575](https://github.com/dadcoachengineer/mcparr/issues/575)).
- **More torrents fit in one answer:** 10 to 30% more with made-up torrents, the most where they
  have no goal limits. The empty parts of a torrent's goal are left out.
- **A cut answer gives advice that helps.** It no longer names an argument the call already used, or
  tells you to raise `lines` when it is at its most.

**New:** `stack_health` says whether you reached MCParr over HTTP or over `mcparr --stdio`, and how
many tools of your apps are switched off
([#576](https://github.com/dadcoachengineer/mcparr/issues/576)). A `--stdio` process
has the settings of its own computer, so it can offer other tools than your server.

**Known:** 21 other lists can still be cut without a way to read on, such as `bazarr_history`,
`plex_collection` and `prowlarr_history`. The answer says when that happens.

## 0.6.0

MCParr now answers questions that no single app can: who asked for a film and watched it, why a
download isn't moving and where it is in the client, whether the whole stack is well. Eight new apps
make it 32 apps and 114 tools, and MCParr is still read-only.

**Before you upgrade, do this:**

- Change the image's tag in your compose file from `0.5` to `0.6`. If you run MCParr more than once
  on one data directory, upgrade all of them together, and reconnect every client.
- If you may want to go back, copy the data directory while MCParr is stopped. Release 0.6.0 opens
  the data directory of 0.5.0 and adds a `reason` column to the activity table of its database.
  0.5.0 runs on that database afterwards, and no row was lost when the two took turns on one data
  directory (tested with made-up data).

**Good to know:**

- **New tools:** for the apps you run, only `sonarr_storage` and `radarr_storage` are new, and they
  follow the setting New tools, which is on unless you turned it off. The other 45 belong to the
  eight new apps, and your assistant is offered them only once you add an instance of one, and, if
  New tools is off, once you switch them on. Each app's drawer on the Tools and Masking page has
  **All tools of this app**, to switch them together.
- **Going back:** 0.5.0 refuses a `config.yaml` with a `friendly_name`, with an instance of one of
  the eight new apps, or with a switch under `tools: overrides` for a new tool. Remove those first.
  It ignores a Masking entry for device names and says so in its log. `docs/install.md` has the
  steps.
- **No answer is longer than 40,000 characters,** measured on its text and on its structured form. A
  longer list is cut from the end, and the text says how many are not shown and how to read the
  rest. A log keeps its newest lines. Before, an answer could reach 256 KB, and Claude Code saved
  anything over 50,000 characters to a file that your assistant could not open.
- **`notes`:** what a tool says about its own answer, such as how to read on or what a figure leaves
  out, now also stands in the structured part, as a list of sentences. Claude Code gives its
  assistant only that part
  ([#566](https://github.com/dadcoachengineer/mcparr/issues/566)).
- **Device names are hidden by default,** since they often hold a person's name. Show them on the
  Tools and Masking page.
- **If a client knows the field names of 0.5.0:** comparing the output of all 67 tools of 0.5.0 with
  this release found no field removed or renamed. Fields were added, and these mean something else
  now:
  - `sonarr_history`, `radarr_history`, `seerr_requests`: `total` can be null.
  - `radarr_item`: each of `items` has more fields.
  - `tdarr_file`: it also takes `file_name`, and `found` is false where several files have the name.
  - `tdarr_failed`, `tdarr_job`: `error` is the reason Tdarr gives.
  - `tdarr_missing_video`: `judged_now` counts the files it looked at.
  - `plex_item`, `plex_collection`: `rating_key` can be text.
  - `threadfin_status`: `finding` has two more values, `plex_limit_passed` and `plex_limit_close`.
  - `docker_logs`: blank lines are skipped, and their number is said.
  - `docker_containers`: a published port is listed once, not for IPv4 and IPv6 each.
  - `stack_find`: it also searches Jellyfin, Emby and Lidarr.
  - Any result can have `left_out`, the rows MCParr could not read.

**What you can ask now:**

- **"Who asked for this, and did they watch it?"** `person` is one code for one person in Seerr,
  Tracearr, Tautulli, Plex, Jellyfin and Emby
  ([#534](https://github.com/dadcoachengineer/mcparr/issues/534)). It is made from the account id
  with a secret, and adds no name. `jellyfin_item` and `emby_item` say whether anyone has played an
  item, and answer no only when every user was read
  ([#520](https://github.com/dadcoachengineer/mcparr/issues/520)).
- **"Why isn't this download moving?"** Every job and torrent of SABnzbd, NZBGet, qBittorrent,
  Transmission and Deluge has `standing` in the same words
  ([#531](https://github.com/dadcoachengineer/mcparr/issues/531)). SABnzbd and NZBGet queues give
  `not_moving_because` where the app says so, and a failed download in Sonarr, Radarr or Lidarr
  gives the app's `reason`.
- **"Where is this download, in the client?"** A `download` code is the same in the arrs and the
  clients ([#498](https://github.com/dadcoachengineer/mcparr/issues/498)). `stack_find` gives the
  TMDB, TVDB and IMDb ids of a title, `sonarr_item` lists a season's episodes with their files, and
  `tdarr_file` finds a file by its name.
- **"Is everything fine?"** `stack_health` says how many warnings and errors Sonarr, Radarr,
  Prowlarr, Lidarr and Bazarr report about themselves
  ([#450](https://github.com/dadcoachengineer/mcparr/issues/450)), lists a tool that cannot be used
  until an option is filled in ([#479](https://github.com/dadcoachengineer/mcparr/issues/479)), and
  takes `instance` or `kind` to read one.

**New apps:** Lidarr, Jellyfin, Emby, Tracearr
([#391](https://github.com/dadcoachengineer/mcparr/issues/391)), SABnzbd, NZBGet, Deluge and
Transmission, all read-only. Also new: `sonarr_storage` and `radarr_storage` for how full the disks
are ([#362](https://github.com/dadcoachengineer/mcparr/issues/362)), how far qBittorrent's torrents
are from their goal ([#453](https://github.com/dadcoachengineer/mcparr/issues/453)), whether a
certificate in Nginx Proxy Manager is still used
([#478](https://github.com/dadcoachengineer/mcparr/issues/478)), and `since` and `contains` for
`docker_logs` ([#477](https://github.com/dadcoachengineer/mcparr/issues/477)).

**The web interface:**

- **Home** ([#460](https://github.com/dadcoachengineer/mcparr/issues/460)) says whether MCParr is
  working, what needs attention, and how to connect an assistant (a token dialog gives the setup for
  Claude Code, Codex, Open WebUI and others).
- **Instances** show each app's state and version
  ([#462](https://github.com/dadcoachengineer/mcparr/issues/462)). An instance can have a friendly
  name beside its id ([#468](https://github.com/dadcoachengineer/mcparr/issues/468)), and Docker's
  containers for logs are chosen with checkboxes
  ([#503](https://github.com/dadcoachengineer/mcparr/issues/503)).
- **Tools and Masking** are one page with a drawer for each app
  ([#461](https://github.com/dadcoachengineer/mcparr/issues/461)).
- **Activity says why a call failed**, in one word
  ([#421](https://github.com/dadcoachengineer/mcparr/issues/421)).
- **A save is in force when the page says it is saved,** and the Copy buttons work over plain http
  ([#530](https://github.com/dadcoachengineer/mcparr/issues/530)).

**Hidden more reliably:**

- A device's name, as above.
- A tracker's passkey of 16 or more characters in the path of a download link
  ([#444](https://github.com/dadcoachengineer/mcparr/issues/444)), and the user name and password in
  the path of an IPTV link ([#476](https://github.com/dadcoachengineer/mcparr/issues/476)). A
  shorter passkey, or one of small letters alone, can still show. A path that only looks like such a
  link, such as a camera's `/live/1/2/3.ts`, is hidden too. A Tracearr API key is hidden by its
  prefix.
- A user name that MCParr holds has one number in every app
  ([#514](https://github.com/dadcoachengineer/mcparr/issues/514)), and no longer hides MCParr's own
  words, such as NZBGet's default login `nzbget`
  ([#517](https://github.com/dadcoachengineer/mcparr/issues/517),
  [#561](https://github.com/dadcoachengineer/mcparr/issues/561)).
- A key written after a login in one line could show its second half
  ([#550](https://github.com/dadcoachengineer/mcparr/issues/550)). It is hidden now, and 0.5.0 shows
  it.
- The user name and password of a link could show when the link's host was an address, or the whole
  link was encoded ([#527](https://github.com/dadcoachengineer/mcparr/issues/527)). They are hidden
  now, and 0.5.0 shows them.
- Shown correctly now: an image tag of four numbers
  ([#410](https://github.com/dadcoachengineer/mcparr/issues/410)) and the name of a release in
  autobrr's errors ([#443](https://github.com/dadcoachengineer/mcparr/issues/443)).

**Fixed:**

- `stack_health` called any answer `ok`, also a page of another service. Now the answer must be the
  app's ([#506](https://github.com/dadcoachengineer/mcparr/issues/506)).
- An instance that points at another app, with that app's address and key, was `ok`, so
  `radarr_missing` could list episodes as movies. Test, `stack_health`, Home and Instances now say
  "this is Sonarr, not Radarr"
  ([#560](https://github.com/dadcoachengineer/mcparr/issues/560)). Emby gives no name of its own, so
  a Jellyfin instance that points at an Emby server is not noticed.
- An answer that could not be read showed as an empty list in many tools, so "nothing queued" could
  mean "could not read". It now says the answer is not in the expected shape
  ([#540](https://github.com/dadcoachengineer/mcparr/issues/540)).
- A name copied from one answer, such as `Tom & Jerry`, is found by the next tool. Before, the
  answer had escaped it, and the tool found nothing
  ([#505](https://github.com/dadcoachengineer/mcparr/issues/505)).
- Downloads that Sonarr or Radarr cannot match are in their queue
  ([#411](https://github.com/dadcoachengineer/mcparr/issues/411)).
- Instances with the same login no longer wait for each other once the app has accepted it
  ([#515](https://github.com/dadcoachengineer/mcparr/issues/515)).
- A stop ends within Docker's 10 seconds, tells a client what it cut off, and waits for the answers
  of the calls it ended ([#449](https://github.com/dadcoachengineer/mcparr/issues/449),
  [#491](https://github.com/dadcoachengineer/mcparr/issues/491),
  [#552](https://github.com/dadcoachengineer/mcparr/issues/552)).
- `tdarr_failed` and `tdarr_job` give the reason a job failed
  ([#442](https://github.com/dadcoachengineer/mcparr/issues/442)), `kuma_status` says what a down
  push monitor means ([#452](https://github.com/dadcoachengineer/mcparr/issues/452)), and several
  tools say what they do not cover ([#533](https://github.com/dadcoachengineer/mcparr/issues/533)).

## 0.5.0

You decide what your assistant may see. Until now MCParr hid every address, email address and user
name, whatever you thought of it. The new page **Settings, Masking** has a setting for each app and
each kind of value: show the addresses that qBittorrent returns, for example, or hide Radarr's
folder paths and tracker names. Every password, key and token that MCParr stores is always hidden,
and no setting shows one. Two new apps, Nginx Proxy Manager and Threadfin, make it 24 apps and 67
tools, and MCParr is still read-only.

**Before you upgrade:**

- Release 0.5.0 opens the data directory of 0.4.4 and adds to its database. The defaults hide what
  0.4.4 hid, except the file names of films and episodes in autobrr's errors and the codec and group
  in a release's name. In your compose file, change the image's tag from `0.4` to `0.5`. If you run
  MCParr more than once on one data directory (the server and a `--stdio` client), upgrade all of
  them together, and reconnect every client.
- **Going back:** the database works in 0.4.4 too, but 0.4.4 refuses a `config.yaml` with a
  `masking` section, or with an instance of one of the two new apps. Set the Masking page back to
  its defaults and remove those instances first.
- **A short, common password hides more than before.** One of 4 to 7 characters, such as `plex` or
  `movies`, is now hidden in every app, in any letter case and inside longer words, so `Plexiglass`
  reads `[REDACTED]iglass`. A longer password avoids it.
- **A script that sends your MCParr password with a settings change gets an error 400.** Leave the
  password out: only a change of the username or the password needs it now.
- **A credential read from a file can't name one of MCParr's own files** (`credentials.json`, the
  database, `config.yaml`) any more, which 0.4.4 allowed. If an enabled instance does,
  MCParr doesn't start until you change it.

**New:**

- **Settings for what your assistant sees**
  ([#333](https://github.com/dadcoachengineer/mcparr/issues/333)). By default, addresses, email
  addresses, user names and IRC nicks are hidden, and folder paths, tracker names and display names
  are shown, as before. A setting that shows more than its default says so on the page and at the
  top of each result. The page keeps a log of every change, also of one made by hand in
  `config.yaml`. Activity, the log and the log export always hide addresses, email addresses and
  user names.
- **Hidden values can be told apart.** When your assistant connects over HTTP, an address reads
  `[REDACTED-IP-1]`, and the same address has the same number in every app's results, so your
  assistant can see that two apps talk to one machine without learning which. Hosts, email
  addresses, user, tracker and display names have numbers as well. A client that starts
  `mcparr --stdio` gets the placeholders without numbers.
- **The Lookup page says what a placeholder stands for.** Paste `[REDACTED-IP-1]`, or the sentence
  your assistant wrote, and see the value, where it was seen and when. Only a signed-in person can
  use it. The values are kept in memory alone and are gone after a restart. A password is never
  kept.
- **Nginx Proxy Manager** ([#330](https://github.com/dadcoachengineer/mcparr/issues/330)): its
  proxy hosts, its certificates with the days they have left, and its access lists as counts. Give
  MCParr an NPM user of its own that can only view. An account with two-factor sign-in doesn't work.
- **Threadfin:** its version and tuner setting, whether it is rebuilding its channels, and why it
  has none, such as no playlist loaded or every stream filtered out. Add it with the address that
  your media server uses for it, because Threadfin writes that address into the links it builds.
  Where its API needs a sign-in, give MCParr a user with the API right alone. A login that Threadfin
  or Nginx Proxy Manager rejects isn't sent again until you click **Send one login again** on its
  instance.
- **Live TV** ([#373](https://github.com/dadcoachengineer/mcparr/issues/373)): Plex and Tautulli say
  which streams are live, and Tautulli names the channel. A live stream no longer shows how far it
  is, or counts as 100% watched.
- **Fewer password prompts** ([#369](https://github.com/dadcoachengineer/mcparr/issues/369)): in the
  web interface, a save no longer asks for your password. Before a stored credential goes to an
  address, a line above the buttons names it, and an address changed by hand in `config.yaml` waits
  for its own **Confirm address** button. The other side of it: whoever uses your signed-in browser
  can change any setting but the login, and can send a stored credential to an address of their
  choice. A session ends after a day without use, or after seven days.

**Hidden more reliably:** every app's text, every error, Activity and MCParr's own log now go
through one shared filter.

- It finds a stored password, key or token in any letter case, and written as a percent, HTML or
  JSON escape or in Base64 ([#365](https://github.com/dadcoachengineer/mcparr/issues/365)).
- It also knows more forms of credentials that MCParr doesn't store: a password named in a sentence
  (`the password is ...`, which can also hide a harmless word such as `Argon2id`), a password in
  quotes in the arguments that Activity shows
  ([#386](https://github.com/dadcoachengineer/mcparr/issues/386)), and a few less common ones, such
  as AWS key IDs and encoded logins ([#366](https://github.com/dadcoachengineer/mcparr/issues/366),
  [#380](https://github.com/dadcoachengineer/mcparr/issues/380)). It knows these by their form only,
  so it can miss one.
- An Uptime Kuma monitor whose name holds the host it watches, or the user name of its URL, has that
  part hidden, unless you show it for Uptime Kuma. A host of one plain word, such as `plex`, is not
  hidden, or too many names would be.
- An address in a field that an app fills from a fixed list, such as Plex's agent, is left out
  unless you show addresses for that app.
- A log record of more than 65,536 characters is cut without showing a piece of a password at the
  cut, and is no longer lost whole when one lies across it.

**Easier to read:**

- **autobrr's errors show the file name of a film or an episode**
  ([#384](https://github.com/dadcoachengineer/mcparr/issues/384)), such as
  `Some.Movie.2023.1080p.WEB-DL.mkv`, and still hide the host around it. Music, books and games, and
  names with unusual labels, stay hidden, and a release's name without a file extension is still
  partly hidden ([#443](https://github.com/dadcoachengineer/mcparr/issues/443)). An IRC network with
  a thousand values and an error of 1 MB took MCParr 12 seconds to read, and now takes less than one
  ([#336](https://github.com/dadcoachengineer/mcparr/issues/336)).
- **A release's codec and group stay**
  ([#383](https://github.com/dadcoachengineer/mcparr/issues/383)): `WEB.H265-LongExampleGr0up` read
  as a key before. A group of 20 or more characters is still hidden.
- **Activity shows the name of a tool whole**
  ([#409](https://github.com/dadcoachengineer/mcparr/issues/409)), also when a password is a word in
  it. Rows from before stay as they were.
- **Docker's ports and mounts come in the same order each time**
  ([#402](https://github.com/dadcoachengineer/mcparr/issues/402)), and a container's name is its
  own, not an alias.

**Fixed:**

- A tool switched off could still be called for up to 2 seconds. A save on the Tools and Masking
  pages now applies before it answers, and says so if it can't
  ([#408](https://github.com/dadcoachengineer/mcparr/issues/408)). A `--stdio` process follows
  within a few seconds.
- `tdarr_failed` and `tdarr_job` say why a plugin failed a file, where they gave an empty heading
  before ([#439](https://github.com/dadcoachengineer/mcparr/issues/439)).
- A `config.yaml` that an editor was still writing while MCParr read it could stay half read, with
  instances missing, until the next change or a restart. MCParr now reads it again
  ([#445](https://github.com/dadcoachengineer/mcparr/issues/445)).
- On a phone, the buttons of an instance's dialog no longer run past its edge
  ([#385](https://github.com/dadcoachengineer/mcparr/issues/385)).
- The Status page says what a password of fewer than 5 characters really hides.

Known problems that this release doesn't fix:

- A tracker's passkey in the path of a download link can show in autobrr's errors and in an app's
  log, as in 0.4.4 ([#444](https://github.com/dadcoachengineer/mcparr/issues/444)). MCParr hides one
  of 32 characters or more that has only the digits 0-9 and the letters a-f, and nearly every long
  one that mixes capitals, small letters and digits. A shorter one, or one of other small letters
  and digits, shows.
- An image tag with a four-part version is hidden as an address
  ([#410](https://github.com/dadcoachengineer/mcparr/issues/410)).
- Downloads that Sonarr or Radarr doesn't recognize are missing from their queue
  ([#411](https://github.com/dadcoachengineer/mcparr/issues/411)).
- Activity doesn't say why a call failed
  ([#421](https://github.com/dadcoachengineer/mcparr/issues/421)).

## 0.4.4

A patch release that masks more of what an app's text can give away, and hides less of the text
around it. The names of qBittorrent torrents and Uptime Kuma monitors go through a new shared
masker, which also hides a tracker's passkey or a monitor's password where a name holds one. Every
other name reads as in 0.4.3. In text from any service, the redactor now masks a password before an
IPv6 address or a `%40`, a bare IPv6 address with a colon after it, a password with punctuation in a
login with no scheme, a password before `localhost` or one word with a port
(`user:hunter2x@postgres:5432`), and the whole of a password that holds an `&`. A long list of
torrents no longer holds up other requests: its masking runs beside them, for at most 10 seconds,
and `qbittorrent_torrents` says in the new `note` when it had to hide names because of it.
`kuma_status` and `tdarr_nodes` say more in their text. Release 0.4.4 opens the data directory of
0.4.3 as it is and adds no configuration options. An old user name that it keeps in the credential
file is marked as one, and 0.4.3 reads such an entry as before. Upgrade every MCParr process that
shares a data directory, the server and any `--stdio` process, together. The image's minor-version
tag stays `0.4`. Known and not fixed in it:
[#311](https://github.com/dadcoachengineer/mcparr/issues/311),
[#343](https://github.com/dadcoachengineer/mcparr/issues/343),
[#365](https://github.com/dadcoachengineer/mcparr/issues/365),
[#366](https://github.com/dadcoachengineer/mcparr/issues/366) and
[#380](https://github.com/dadcoachengineer/mcparr/issues/380). They belong to the next steps of the
shared masker ([#333](https://github.com/dadcoachengineer/mcparr/issues/333)).

- **A schemeless password with punctuation, a one-word host, or an `&` in a secret is masked
  whole:** `user:hunter2x!tail@192.0.2.1` showed the password up to its last `!`,
  `user:hunter2x@localhost` and `app:hunter2x@postgres:5432` (how Docker names a service) showed
  it whole, and `password=a&b` and `?token=fake&pass0000&page=2` showed what follows the `&`.
  Now each is `[REDACTED]` or `[REDACTED-EMAIL]`: the name before the colon and a port stay.
  This is one last step over the answer of the passes that ran before it, every pick among their
  outputs included. It only replaces text by a marker, or widens a marker, so it shows no
  character that those passes hide, and a text that they mask whole is still masked whole. A
  text that is cut to a length limit is cut where it was before. A result that is cut to a size,
  such as a log, can hold more lines, as masked lines are shorter.
  - A secret's value ends only where a next parameter starts (a name and `=`, as in `&page=2`),
    at an HTML reference such as `&amp;`, or at the marks that ended it before. A harmless ending
    with no `=` (`&flag`) is hidden with the value. A password that holds `&`, letters and `=`
    in a row (`a&b=c`) can't be told from a next parameter, and is masked as far as the `&`.
  - A password may hold any mark except white space, quotes, a backtick, `@` and these:
    `: , ; & = | < > ( ) [ ] { }`. It does not start with `/` or `\`, or with hex digits and
    dots and then `/`, or after a line number (`main.py:42:TODO/bob@example.com` keeps
    `TODO/`). A package URL (`pkg:npm/foo@1.0.0`), an image reference
    (`@sha256:0123`) and `word:word@word` with no port read as before. The host is a name with a
    dot, an IPv4 or IPv6 address, `localhost`, or one word with a letter in it and a port of 1
    to 5 digits (`user:hunter2x@nas`, with no port, still shows).
  - A marker such as `[REDACTED]` that stands in the input is read as one the passes wrote, so a
    login or a value before it may be hidden with it.
  - Cost, beside the redactor without the step: the same for plain text, 1.1 to 1.8 times for text
    dense with `&` and `@`, and linear in the length. A call that holds a value with `&`, a quote
    or the like makes each answer that the step changes once more. For 1,500 texts that is 1.1
    times the time for log lines, and 2.6 times where every text holds a login to hide.
  ([#357](https://github.com/dadcoachengineer/mcparr/issues/357),
  [#364](https://github.com/dadcoachengineer/mcparr/issues/364)).
- **A session cookie or a bearer token in an error no longer hides the whole text:** in an Uptime
  Kuma monitor name or a torrent name, a text with a cookie such as `sid_1=abc123`, or a bearer
  value glued to an address, was hidden whole. Now only the words that carry it are `[REDACTED]`
  and the rest shows. The whole text is still hidden where it can't be checked, for example when
  it already holds a `[REDACTED]`, or a header glued to another secret
  ([#333](https://github.com/dadcoachengineer/mcparr/issues/333)).
- **A password before an IPv6 address, or after `%40`, is masked:** `user:password@` before an
  IPv6 address (bare or in brackets, a `%zone`, a port, a trailing colon or full stop), `%40` in
  place of the `@`, and either glued to a key (`remote=user:password@...`) showed the password.
  Now the password and the address are masked. A port that is also a valid last group
  (`::1:6697`) goes with the address. A login before an IPv4 address after `%40` is masked
  too
  ([#335](https://github.com/dadcoachengineer/mcparr/issues/335),
  [#338](https://github.com/dadcoachengineer/mcparr/issues/338),
  [#339](https://github.com/dadcoachengineer/mcparr/issues/339)).
- **A bare IPv6 address with a colon after it is masked, and so is a zone with punctuation in
  brackets:** `dial tcp 2001:db8::1: i/o timeout`, `host 2001:db8:0:1:2:3:4:5: down` and
  `mysql://user:password@2001:db8::1: refused` showed the address, and `[2001:db8::1%br-lan]` showed
  `-lan]`. Now each address is `[REDACTED-IP]` and the colon stays. A colon that could belong to
  the address (`2001:db8::1:8080`) is read as the longest address, so that port goes with it. Still
  shown: an address followed by a port it can't take in (`2001:db8::1:65535`, or a port after an
  address of 8 groups), and `2001:db8:1:2:3:4:5::`, which shows with or without a colon
  ([#359](https://github.com/dadcoachengineer/mcparr/issues/359)).
- **Names show nothing the redactor hides, and invisible characters hide less:** a torrent or
  monitor name with a declared value glued to other text could show a piece the redactor would
  have hidden; now it is hidden, and a name the masker can't line up with the redactor's output
  is hidden whole. A credential of 3 characters or fewer is still masked as a whole word when
  an invisible character is in it or an emoji selector (U+FE0E, U+FE0F) beside it, and one
  written as a percent, JSON or HTML escape is masked even with an invisible character inside
  the escape
  ([#353](https://github.com/dadcoachengineer/mcparr/issues/353),
  [#350](https://github.com/dadcoachengineer/mcparr/issues/350)).
- **`qbittorrent_torrents` hides names it can't fully check:** masking names against tracker URLs
  takes time, and a crafted torrent could make it take minutes, so one call has limits and works
  for at most 10 seconds (a slow or busy machine hits them sooner). Past them, every torrent
  name, category and tracker host is `[REDACTED]`, and the new `note` says why. States, sizes and
  times still show, and a smaller `limit` or a category may avoid it. 500
  torrents that share 400 trackers fit, and so do 500 with 20 tracker URLs of their own and 2
  passkeys of up to 64 characters in each. A tracker host of more than 253 characters, the longest
  a host name can be, is not shown. This masking and Uptime Kuma's run in a worker thread,
  so other requests don't wait for them
  ([#352](https://github.com/dadcoachengineer/mcparr/issues/352)).
- **qBittorrent's torrent names and categories move to the shared masker** (#333). A tracker URL
  holds a passkey, and a torrent's name or category that held one showed it. Now
  `qbittorrent_torrents` reads every torrent's tracker, and every `tr=` of its magnet link, in the
  answer (also the one past the limit), and masks what each URL holds wherever it appears in any
  torrent's name or category: a URL's password, the value of a parameter named as a credential's,
  and each path segment or parameter value of 16 or more characters, or of 8 or more with both a
  letter and a digit. A word such as `announce` or `tracker.php` is too short to count. A path
  segment of a tracker's own URL that looks like a passkey, such as `x264-1080p`, is masked in the
  names of that call too. Each is found in any case, percent-encoded, with JSON string escapes,
  with HTML character references, and split by invisible characters. Category names are masked the
  same way, and a held credential of 4 or more characters is masked inside a longer word. The
  tracker's host is shown as before, and no tracker URL or magnet link is returned. Uptime Kuma
  reads its URLs with the same shared code and masks no passkeys. Every other name reads as before:
  the change is tested against 0.4.3's output on a corpus of torrent names, categories and
  trackers under several hash seeds.
- **Uptime Kuma's monitor names move to the shared masker** (#333). A monitor's URL can hold a
  password or a token, and a name that held one of them without the URL around it showed it. Now
  `kuma_status` reads every monitor's URL in the call, and each URL's password and the value of each
  parameter named as a credential's (`token=`, `apikey=`, in the query or the fragment) is masked
  wherever it appears in any monitor's name, with the credentials MCParr holds, in one pass. A
  password with an `@` in it, a host in any script, and a URL in another URL's parameter are read
  too. A parameter's value shorter than 4 characters, or `true`, `false`, `none`, `null`, `yes`,
  `no` or `health`, is no secret and is not masked. Each is found in any case (also where a change
  of case changes a character's length, as `ß` and `SS` do), percent-encoded in UTF-8 or Latin-1,
  with JSON string escapes, with HTML character references (decimal, hex, zero-padded or named), and
  split by invisible or default-ignorable characters. A credential of 4 or more characters is masked
  inside a longer word too. A URL's user name and host name in a monitor's name are shown as before,
  and a user name MCParr holds only as a user name (for any instance, enabled or disabled, whatever
  its source, and an old one held after it changed) is masked as before (as written, all uppercase
  or all lowercase): user names wait for a per-service setting. A value held as a password or any
  other credential anywhere is masked as a credential. An old stored user name is marked as one in
  the credential file (`"user_name": true` on its entry); an entry without the mark, as earlier
  versions wrote them, is a credential, and earlier versions read a marked entry as before. A name
  cut to its 200 characters is now cut before a marker, never inside one. Text that the redactor
  would give in its older form, which can show what a later fix masks, is masked whole. Every other
  name reads as before: the change is tested against 0.4.3's output on a corpus of monitor names
  under several hash seeds. The other adapters move to the shared masker one at a time.
- **`kuma_status` says a monitor can be missing after Kuma restarts:** Kuma keeps its metrics in
  memory and sets a monitor's only at its heartbeats, so after a restart a live monitor is not
  listed until its next heartbeat, which for a push monitor can be its whole interval. The tool's
  description said only that a paused monitor is not listed, so a monitor that dropped out could
  be read as paused, or a down one as recovered. The description, and `docs/services.md`, now say
  so. The result is unchanged: MCParr keeps no earlier read to compare against (#341).
- **`tdarr_nodes`'s text gives each node's engine and version:** each node's line now says its
  engine (such as `rust`) and its version, or that the version is unknown (Tdarr 3.11 sends none),
  as the structured result already did. A client that reads only the text saw neither
  ([#344](https://github.com/dadcoachengineer/mcparr/issues/344)).

## 0.4.3

A patch release. Activity records how each MCP call came and, over HTTP, the client's address;
`stack_health`, System and Status warn when the running MCParr isn't the release installed; and
`stack_find` searches OpenAudible's library. The redactor finds held values in more encodings and
faster, masks more of the text beside them and of `Bearer`, token, tracker URL and qBittorrent 5.2
cookie text, names in a health warning a user name it finds in other text, and checks every text it
masks against what 0.4.1 showed. The rest are fixes for Tdarr, OpenAudible, Recyclarr and autobrr,
and upgrade notes for stdio clients and OpenAudible's log mount. An OpenAudible instance that
already sets `library_file` is now searched by `stack_find`, which reads each book's title, author,
narrator, series, year, length and audio types from it; remove the option to keep its contents
unread. Release 0.4.3 opens the data directory of 0.4.2 and adds two columns to the activity table
when it opens the database, keeping the schema version, and 0.4.2 can still use the database
afterwards. There are no new configuration options. Upgrade every MCParr process that shares a data
directory, the server and any `--stdio` process, together. The image's minor-version tag stays
`0.4`. Four redactor gaps found while testing this release are not fixed in it:
[#311](https://github.com/dadcoachengineer/mcparr/issues/311),
[#335](https://github.com/dadcoachengineer/mcparr/issues/335),
[#338](https://github.com/dadcoachengineer/mcparr/issues/338) and
[#339](https://github.com/dadcoachengineer/mcparr/issues/339). They move to the shared masker
([#333](https://github.com/dadcoachengineer/mcparr/issues/333)).

- **Activity shows how each MCP call came, and from which address over HTTP:** each entry now
  records its transport, `stdio` or `http`, and for `http` the client's address after
  `server.trusted_proxies`, shown under the client's name. So behind a reverse proxy you can check
  from MCParr itself that the setting works: the page shows the client's address, not the proxy's.
  The address comes from the resolver the web interface already used for its login and Test limits,
  so `X-Forwarded-For` is read only when the direct peer is a trusted proxy, and it decides no
  access. It's kept in `mcparr.db` with its entry and removed with it after the activity retention
  period. No MCP tool returns it, and log export doesn't send it. Entries recorded before this show
  neither; the database gains the two columns at the first start, with no new schema version
  ([#324](https://github.com/dadcoachengineer/mcparr/issues/324)).
- **System and Status say when the running server isn't the MCParr installed:** a server upgraded
  in place (`pip install --upgrade`, `uv tool upgrade`) and not restarted kept serving the old
  release, and only `stack_health` said so. The server process now makes the same read of its
  installed version when it starts and every 10 minutes after, and when it differs from the running
  one, sets a health message worded as `stack_health`'s warning, so the web interface's System and
  Status pages show it too. A later check that finds the two match, or can't read the install,
  clears it. The read is the one `stack_health` makes, in a worker thread with a 2-second deadline,
  and only one runs at a time across the check and `stack_health`; a read skipped because another
  runs leaves the message as it was. Since `stack_health` reads at each call and the check every 10
  minutes, System can lag a `stack_health` answer by up to 10 minutes. A `mcparr --stdio` process
  makes no such read of its own ([#319](https://github.com/dadcoachengineer/mcparr/issues/319)).
- **`stack_find` says which audio types OpenAudible's library lists for a book:** each book found in
  `books.json` now comes back with `audio_types`, the distinct types its `files` list names for
  entries of kind `audio` (such as AAX, M4B or MP3; sorted, each fenced), and its detail ends
  "OpenAudible lists audio:" and the types. Of each entry only `kind` and `type` are read, never
  `path`, and a type is kept only if it is 2 to 8 capital letters and digits. It is what the library
  lists, not files checked on disk, and it is not taken to mean a book is downloaded or converted.
  Only the books returned (at most 10) have their files looked at: a returned book that lists more
  than 1,000 files (a real library's largest book held 65) or more than 8 distinct audio types makes
  the file reported and not searched, and each entry looked at counts toward the search's budget. On
  one fast machine, ten returned books at that cap added about 2 ms to the search of a 32 MiB
  library (0.2 s either way) ([#310](https://github.com/dadcoachengineer/mcparr/issues/310)).
- **OpenAudible file times before the year 1000 keep a four-digit year on Linux:** `status.changed`
  and `library_saved` padded the year with `strftime`, which glibc does not pad, so year 5 showed as
  `5-04-19T09:46:40Z` on Linux and `0005-04-19T09:46:40Z` on macOS. The year is now padded the way
  log event times are ([#320](https://github.com/dadcoachengineer/mcparr/issues/320)).
- **`stack_health` says when the running MCParr isn't the one installed:** after an upgrade in place
  (`pip install --upgrade`, `uv tool upgrade`), a running server or `mcparr --stdio` process kept
  answering as the release it started as, and only its `mcparr_version` told. `stack_health` now
  reads the version installed on disk at each call, from the `METADATA` of MCParr's own `dist-info`
  folder, and gives it as `installed_version`; when that differs from `mcparr_version`, its messages
  start with a warning to restart MCParr or reconnect the MCP client that started it. The read runs
  in a worker thread and is given up after 2 seconds, and only one runs at a time. An install it
  can't read in that time gives a null `installed_version` and no warning, as does a call made while
  another read is still running, and this check can never fail `stack_health`. A container's install
  never changes under it, so there the two always match. The upgrade notes in
  [docs/install.md](docs/install.md) now also say to recreate the container or restart the server,
  and that checking `mcparr_version` applies over HTTP and stdio alike
  ([#315](https://github.com/dadcoachengineer/mcparr/issues/315)).
- **`openaudible_status` shows a library scan as one event:** OpenAudible logs a scan as two
  records, its changes (new and updated books) and its totals (books not in library and metadata
  errors). On one install the two were logged in the same second and came back as two events, each
  with `?` for the other's counts. They are now one event when they are logged in the same second,
  in either order and with only other events of that second between them, or when the totals come
  right after the changes and at most a second later. Any other scan record stays an event of its
  own, so a record whose other half was cut off at the start of the log read takes none from the
  next scan: its missing counts are null, and its text leaves them out instead of showing `?`. What
  the count of books not in library counts is not confirmed, so the description of the
  `not_in_library` field no longer says what it counts
  ([#309](https://github.com/dadcoachengineer/mcparr/issues/309)).
- **OpenAudible's library search refuses a file no real library could be:** `stack_find` now reports
  a `books.json` with more than 50,000 books, or with more title text than a search folds (3,000,000
  characters, each title's counted before and after folding), as one it did not search, and stops
  reading it there. It also matches the first 300 characters of a title (as much as it shows)
  instead of 1,000. Matching titles, in every tool that does, now drops combining marks before
  decomposing a title as well as after: the result is the same for every code point and for 250,000
  mixed strings (checked on Unicode 15.0, 15.1 and 16.0), so a run of combining marks out of order
  no longer costs a quadratic reordering (characters that decompose into marks, such as U+0F73,
  still do, and the budget bounds them). A library of 4,800 books with 300-character titles, about
  what 32 MiB holds at one install's size per book, is searched, and a generated library of 4,700
  books (31.9 MiB, titles of 68 characters on average) uses a fifth of the budget and is searched in
  0.14 s. On crafted 32 MiB files with no real book, on one fast machine, a search that took 10.3 s
  (`[0,0,...]`), 5.4 s (`[{},{},...]`), 8.7 s (titles of 300 U+FDFA, which never match), 4.1 s
  (titles of 300 combining marks out of order), 8.8 s (titles of U+0344 and U+0F73, each two marks
  out of order), 3.6 s (titles of 300 U+0F73) or 5.4 s (titles of 120 U+0F75, 120 U+0F73 and 60
  U+FF9E, the slowest measured) now stops in 0.03 s, 0.04 s, 0.14 s, 0.09 s, 0.46 s, 1.1 s and 1.6
  s. A file that does not parse now says it "could not be read as OpenAudible's library (it may have
  been saving); try again", as a read during OpenAudible's in-place save can end that way, not that
  it "is not OpenAudible's". OpenAudible options that cannot be used no longer fail the whole
  `stack_find` call: that instance's source says its options cannot be used
  ([#312](https://github.com/dadcoachengineer/mcparr/issues/312)).
- **`tdarr_queue` says when a library's schedule is always on:** a library whose schedule is on in
  every hour of the week had a correct schedule (`off_slots: 0`, `on_now: true`) but nothing about
  it in its line of text, so a reader couldn't tell whether the schedule was read at all. The line
  now ends `; schedule always on`. A schedule that can't be read still says `; schedule not
  readable`, and one off all week or part of it reads as before
  ([#314](https://github.com/dadcoachengineer/mcparr/issues/314)).
- **Reconnect stdio clients after an upgrade:** the upgrade notes in
  [docs/install.md](docs/install.md) now say to restart or reconnect every MCP client that runs
  `mcparr --stdio`, and to check `stack_health`'s `mcparr_version` afterwards. In the 0.4.2 field
  test, a client kept the stdio process it started before the upgrade and went on answering as
  0.3.0, with the old configuration's instances and without the Tdarr tools, until it reconnected
  ([#315](https://github.com/dadcoachengineer/mcparr/issues/315)).
- **`stack_find` searches OpenAudible's library:** where an OpenAudible instance names its
  `library_file` (`books.json`, at most 32 MiB), `stack_find` matches book titles in it, ignoring
  case and accents. Only each book's title, author, narrator, series and its number, release year
  and length are kept, the text redacted and fenced; every other field, such as the Audible account
  id, download links, file names and paths, is dropped as the file is read. A larger file is
  reported, not searched. The fields were confirmed from one install's `books.json` (about 500
  books, 3.5 MB), read as keys and types only. Without `library_file`, OpenAudible is not
  searched. On one install OpenAudible rewrote `books.json` in place (the same file across a
  save), so a single-file mount saw each save; this is observed, not documented by OpenAudible
  ([#249](https://github.com/dadcoachengineer/mcparr/issues/249)).
- **`tdarr_nodes` reports each node's engine, and says it has no version on Tdarr 3.11:** Tdarr
  3.11.00's `get-nodes` sends no node version (the key structure of a node was read with keys and
  types only), so `version` was null for every node. Each node now has `engine` (`nodeEngine`, a
  short tag such as `rust`, null if it is not one), `version` still reads `nodeVersion` when an
  older Tdarr sends it, and the tool's description points to `stack_health` for the server's
  version. `protocolVersion` is not read (#299).
- **autobrr error text masks more around a removed value:** when a network's own values (its
  server, nick, password, account, proxy or invite words) are taken out of a connection error, the
  text around one is read as one run, as it was before the value was taken out of it: a token or
  `Bearer` value right beside one is masked with it, a credential header such as `Cookie:` right
  after one is masked to the end of the line (in each of 20,000 generated errors, with the check
  below giving 0.4.1's error for some), and a JSON Web Token right after one is masked whole.
  The local part of an address is masked too when its host starts with the value (also with a
  percent-encoded `@`, which is masked with it), when it runs into another address, or when it
  starts right after the value, a host name the value ran into is still masked, and a short held
  value right after one is still found
  ([#212](https://github.com/dadcoachengineer/mcparr/issues/212)).
- **Held values leave less of their neighbors showing:** in text that holds one of the values
  MCParr holds, a hex run of 32 or more characters right beside the value is masked with the token
  run it is part of, and an IPv6 address right beside it, a `Bearer` credential right after it and
  a credential header right after it are masked too. In such text, a value after `=` that follows
  any marker that names what it masked is masked (`[REDACTED-EMAIL] = x`), as is a value after a
  marker's `=` when the value before took that marker in with it, and a value after a marker stops
  before a tracker URL nested in it, which is then masked whole. An email address whose last label
  is longer than 63 characters is masked to the end of the run it ends in, and a run that goes on
  from a masked address to another `@` is masked with it to the end of that run
  ([#212](https://github.com/dadcoachengineer/mcparr/issues/212)).
- **No word or character shows more often than in 0.4.1:** each text the redactor reads with a
  held value's mark in it or that a fix below can change, and each autobrr error, is checked
  against what 0.4.1 gives for the same text, and where the new output shows any word, or any
  character, more times than 0.4.1's output does, an output that shows no more is given instead
  (the passes for text with no mark, or 0.4.1's own). So every word, and every character outside
  markers and whitespace, in the redactor's output and in an autobrr error appears at least as
  many times in what 0.4.1 gave for the same text, before any length cut a kind makes after
  redacting. A held value found in a form 0.4.1 did not hold, or across a hidden character at a
  cut, is the one exception for words: its mark can split a word 0.4.1 showed whole, the value in
  it, into words 0.4.1 did not show on their own. Such output still shows no character more times
  than 0.4.1's, and no run between whitespace and markers that 0.4.1's output does not hold
  ([#134](https://github.com/dadcoachengineer/mcparr/issues/134)). Each of MCParr's own markers
  (`[REDACTED]`, `[REDACTED-URL]`, `[REDACTED-EMAIL]`, `[REDACTED-IP]` and `[REDACTED-HOST]`)
  and each held value's mark is read as whitespace (any Unicode whitespace); a marker the app
  wrote itself is not
  ([#296](https://github.com/dadcoachengineer/mcparr/issues/296)). A word is a run of characters
  between whitespace, less any of `` /:@.,;()[]<>"'=-?`{} `` at its ends, and every word left with
  any character counts, at any length (`$$!!*~` and `+` too). A character is any one that is not
  whitespace, so punctuation that makes no word (`;;==;;`) is counted too. Words are compared
  whole, never as part of a longer word, and words and characters by count, not by where they
  appear. For autobrr the text inside the fence is compared, and 0.4.1's error is also given
  where the new one shows any form of a network or held value that 0.4.1's does not, as written
  or percent-decoded (a value under 4 characters counts only as a word). Giving 0.4.1's output
  costs only the extra masking, never what 0.4.1 hid. A kind that cuts the redacted text to a
  length can keep words and characters that 0.4.1's cut dropped, since the new text can be
  shorter; each is one 0.4.1's redactor showed. A list result cut to fit the 256 KiB limit
  ([#106](https://github.com/dadcoachengineer/mcparr/issues/106)) can likewise keep items that
  0.4.1's cut dropped, since its items can be shorter; each item shows no more than 0.4.1's for
  the same item. In generated text, 0.4.1's output is given for
  about 5% of autobrr errors built like real ones, and for 0% to about 24% of other autobrr
  errors, depending on the corpus (attack-shaped, fuzzed, log-like, Unicode, token-built and
  adversarial). On the mark path the passes for text with no mark are given for up to about 12% of
  texts in log-like, fuzzed, Unicode and adversarial corpora, and for about 15% to 25% in corpora
  built from the tokens the fixes read (`Bearer`, keys, tracker URLs, case variants). Mostly that
  is where the new masking splits a word that 0.4.1 showed glued to its neighbors
  ([#212](https://github.com/dadcoachengineer/mcparr/issues/212)).
- **Text with no held value's mark is redacted as before:** the redactor every kind shares runs
  the passes above only on text that holds a held value's mark, which it writes where it removes
  a held value, now or before a kind's own step. Text with none is redacted by it as in 0.4.1,
  so these maskings do not apply to it, but for the fixes below, each given only where the output
  shows no word or character more often than 0.4.1's. In log-like, fuzzed, Unicode, attack-shaped
  and adversarial generated text with no mark, the fixes change about 1% of outputs or less, and
  the check gives 0.4.1's output for about a quarter of a percent or less; in text built from the
  tokens the fixes read, they change about 20% to 36%, and the check gives 0.4.1's output for
  about 12% to 20%. autobrr's own step for the local part of an address is the exception: it
  masks a little more in any error, with a held value or not (`u_1@` in
  `SASL u_1@ops@example.com failed`, which 0.4.1 showed)
  ([#212](https://github.com/dadcoachengineer/mcparr/issues/212)).
- **Held values are found in more encodings:** besides the forms held before, each value MCParr
  holds is also removed as Go, .NET and JavaScript write it: Go's JSON escapes for `<`, `>` and
  `&`, .NET's JSON escapes (`\u00E9`, `\u002B`), percent-encoding in lower-case hex (.NET's
  `HttpUtility.UrlEncode`), Go's `url.PathEscape`, `encodeURIComponent` and .NET's `UrlEncode`,
  percent-encoded twice, the quote entities of Python, Go and .NET (`&quot;`, `&#34;`, `&#39;`),
  .NET's `&#233;` for a character from 160 to 255, and Unicode's composed and decomposed forms.
  Where the mark of such a form, glued to the text beside it, would keep a pass from masking what
  the same text with 0.4.1's forms alone has masked (a hex run, an address, a token, an autobrr
  network value), or a step after the mark (a Tdarr path's split at its last separator, a cut,
  a trim) would show more, the whole output is masked instead. Each output is checked as it is
  returned or kept, against the same steps with 0.4.1's forms alone: a kind's text and messages,
  a Tdarr file name, a kept file name as its text shows it, a report error, job report and frame
  count, a Docker log line and health output, an autobrr error, a tool's error result, the
  client, tool and instance names and the arguments of an Activity entry, and MCParr's own log.
  A Tdarr job takes no less of a result's room for report lines than with 0.4.1's forms alone,
  and autobrr's errors are read in a worker thread. A user name in an output masked this way is
  not noted ([#300](https://github.com/dadcoachengineer/mcparr/issues/300)).
  The `Authorization: Basic` credentials MCParr sends each Calibre-Web and Uptime Kuma instance of
  the running configuration are held too, not yet a Test's unsaved values or an old value
  ([#134](https://github.com/dadcoachengineer/mcparr/issues/134)).
- **Held values are found faster:** a text is searched only for the values whose longest run of
  letters and digits it holds, so 180 held values cost little more than the one a line holds (a
  set of Tdarr report lines that each hold one value took 25 times as long before), and a long
  run of the character a value is made of is masked in one pass
  ([#134](https://github.com/dadcoachengineer/mcparr/issues/134)).
- **A cut leaves no part of a held value with a hidden character in it:** where MCParr cuts or
  trims service text before the redactor (Docker log lines, Tdarr report lines), a held value is
  found with the characters a fence removes taken out too, so a zero-width character inside one no
  longer leaves its first part at the cut
  ([#134](https://github.com/dadcoachengineer/mcparr/issues/134)).
- **An autobrr network value that overlaps a held value is masked whole:** a nick whose end runs
  into a held value (`irc-nick` before `fakeuser01`), in any case, no longer leaves its first part.
  Where the error 0.4.1's passes give is the one returned, it masks the overlap too, unless that
  would show something 0.4.1's error hid; then the whole error is masked
  ([#134](https://github.com/dadcoachengineer/mcparr/issues/134)).
- **A user name found in other text is named in a health warning:** when MCParr finds and masks an
  instance's user name in text it returns or logs (a container's or an image's name, a log line),
  the instance gets a health warning that names it, never the value, until the next reload. In a
  Tdarr report line or path, a user name, or a held value beside it, holding `/`, `\`, a quote, a
  bracket, a space or a JSON escape can be missed or noted from a part left out, and so can one
  beside a held value that changes the line's structure. A name in a Tdarr report line MCParr
  read and did not return (`tdarr_failed` returns a report's last error line, `tdarr_job` its last
  lines) gives the warning too. A user name used for nothing else keeps that text readable; see
  docs/services.md
  ([#300](https://github.com/dadcoachengineer/mcparr/issues/300)).
- **A user name in a folder Tdarr's line drops gives no warning when a cut is checked:** where a
  held value split by a hidden character crosses a Tdarr report line's cut, the cut is checked
  against 0.4.1's forms, and that check no longer notes a user name in the line's folders, which
  are left out of what is returned
  ([#331](https://github.com/dadcoachengineer/mcparr/issues/331)).
- **A JSON Web Token right after a held value is masked whole:** with the run the value ends, as
  the token pass masked it; the token's payload and signature showed before. Like each fix here,
  it applies where the check above allows: a token glued to what follows it, as in
  `<held value><token>&x=1`, is still given as 0.4.1 gave it, signature and all
  ([#284](https://github.com/dadcoachengineer/mcparr/issues/284)).
- **An unkeyed `Bearer` value is masked through `!` and `$`:** `Bearer abcdef123456!rest-of-token`
  left `!rest-of-token` showing; a `!` or `$` that starts an address is still left for the email
  pass. It applies where the check above allows: `Bearer abcdef123456!rest-of-token&x=1` is still
  given as 0.4.1 gave it ([#285](https://github.com/dadcoachengineer/mcparr/issues/285)).
- **A tracker URL nested in another after a keyed value and ` = ` is masked whole:** in
  `apikey=k = https://t.example/announce?u=https://inner.example/a&u=jsmith`, `&u=jsmith` showed
  ([#288](https://github.com/dadcoachengineer/mcparr/issues/288)).
- **qBittorrent's session cookie is masked by its 5.2 name:** qBittorrent 5.2 names it for the
  Web UI's port (`QBT_SID_8080`), a name that no longer ends in `SID`, so only the `Cookie:` and
  `Set-Cookie:` header forms were masked. Unquoted (`QBT_SID_8080=x`) it is now masked with its
  name, and as a quoted key with a space after the colon (`"QBT_SID_8080": "x"`) its value is;
  compact JSON (`{"QBT_SID_8080":"x"}`) is still given as 0.4.1 gave it. This is new for any key
  that ends in `sid_` and one to five digits, qBittorrent's or not: the value after `my_sid_42 = `
  or `"session_sid_1": ` is now masked, where 0.4.1 showed it; glued to its key (`my_sid_42=x`) it
  is still given as 0.4.1 gave it
  ([qBittorrent#23228](https://github.com/qbittorrent/qBittorrent/pull/23228)).
- **Keyed and `Bearer` values near 4 KiB are masked whole with a held value in them:** such a
  value within its 4,096-character limit as written could be longer with a held value's mark in
  place of the value, and its end was left; a quoted value right after its key's `=`
  (`password="..."`), which 0.4.1 showed whole at that length, is still given as 0.4.1 gave it
  ([#134](https://github.com/dadcoachengineer/mcparr/issues/134)).
- **`recyclarr_last_run` no longer reports an older log's sync as the last one:** a v9 server
  keeps writing health-check and request records between jobs, so a sync a day or two old can lie
  more than 2 MiB before the end of its log. When a server log's end holds no sync, it is now
  searched back for the last one, at most 32 MiB of logs in all and for at most 20 seconds (a
  log's end read is shorter than 2 MiB when less of that is left). If none is found within that
  bound and the log goes back further, or the log shrinks while it is read, or the records around
  the line found back can't be read as a sync, the last sync is reported unknown
  (`last_sync_known` false, `unknown_reason` says which) instead of an older log's, and the v7 and
  v8 run logs are not read, since the server's sync could be later. An older server log is read
  only when the newer ones were searched to their start and hold no sync
  ([#298](https://github.com/dadcoachengineer/mcparr/issues/298)). A v7 or v8 run's log longer
  than 2 MiB whose end holds no `Processing` record is searched back the same way, within the same
  bound, for its last one, instead of the run before being reported; the records between the part
  read around it and the end, if any, are not read, and `skipped_bytes` gives their length
  ([#305](https://github.com/dadcoachengineer/mcparr/issues/305)). New fields: `last_sync_known`,
  `unknown_reason`, `searched_bytes` and `skipped_bytes`.
- **OpenAudible: mount its `tmp` folder for the log, not `log.txt` alone:** on one install,
  OpenAudible rewrites `status.json` in place, so mounting that one file works, but it creates
  `tmp/log.txt` anew each time it starts, so a single-file mount of the log goes stale after an
  OpenAudible restart. The docs and the `log_file` option now recommend mounting the
  `OpenAudible/tmp` folder read-only, with `log_file` pointing inside it. On that
  install it held `log.txt`, `log.txt.lck` and temporary audio during conversions, and none of
  the sign-in, license or web-password files, which were in `OpenAudible/`. `log.txt` itself
  held, among other values, the Audible account name, a device id, a sync token and decryption
  keys, which a single-file mount exposes just the same; MCParr reads only allowlisted records
  and never returns those values. This was observed on one install, not documented by
  OpenAudible ([#297](https://github.com/dadcoachengineer/mcparr/issues/297)).

## 0.4.2

A patch release. Tdarr 3.11.00's library schedules are read, a credential that Test used stays
held after the Test, and qBittorrent logins no longer lose a rejection or race another process.
The rest are fixes for Recyclarr, qBittorrent and Kometa. Release 0.4.2 opens the data directory
of 0.4.1 and adds a table of login leases when it opens the database, keeping the schema version,
and 0.4.1 can still use the database afterwards. There are no new configuration options. Upgrade
every MCParr process that shares a data directory, the server and any `--stdio` process, together.
The image's minor-version tag stays `0.4`.

- **Tdarr 3.11.00's library schedules are read:** `tdarr_queue` reported every library's schedule
  as not readable on Tdarr 3.11.00, which names Thursday's slots `Thur` and ends each day's last
  slot at `00` (`Sun:23-00`), not `Thu` and `24` as MCParr assumed. Both spellings are now read,
  and so is a node schedule whose last slot is `23-00`, inferred from the library's since no node
  had its schedule on. A schedule that is still not read now has a note saying which check it
  failed, such as `it has 167 slots, not 168`
  ([#293](https://github.com/dadcoachengineer/mcparr/issues/293)).
- **A tested credential stays held:** a password or key that Test used and no instance has now, one
  typed in and never saved, say, is now removed from every answer and from MCParr's own log for
  `server.changed_credentials_held_days` after the Test, as a changed value is, since the app may
  have written it into a log that a later `docker_logs` call reads. It is kept in the server
  process's memory only, never written down, the last 32 at most, so a restart ends its hold and a
  `--stdio` process doesn't hold it ([#281](https://github.com/dadcoachengineer/mcparr/issues/281)).
- **qBittorrent logins: no lost rejection, one login at a time across processes:** a login that
  was cancelled, or whose call ran out of time, while its answer was on the way stored nothing, so
  a rejection qBittorrent had counted could be followed by another login. A login once sent now
  runs to its answer, up to one request timeout past its call's time limit, and a rejection is
  stored. No answer by then still stores nothing. And the server and a `--stdio` process sharing a
  data directory could each send a login with the same credential at the same instant, before
  either stored a rejection. A process now takes a short lease on the credential in the database
  before it logs in, and the other waits for its outcome. A lease left by a process that ended
  expires after 70 seconds. MCParr adds the table of leases when it opens the database, with no
  new schema version, so 0.4.1 still opens it and ignores the table. A process of 0.4.1 or earlier
  takes no lease, so upgrade the server and any `--stdio` process together
  ([#286](https://github.com/dadcoachengineer/mcparr/issues/286)).
- **Recyclarr reads a crafted log in time; a malformed qBittorrent key is not kept:**
  `recyclarr_last_run` tried every instance name a log held against each record, so a 2 MiB log
  crafted with thousands of names took from 6 to 12 seconds to read in our tests. It now reads such
  a log in well under a second, with the same answers
  ([#52](https://github.com/dadcoachengineer/mcparr/issues/52)). The warning that a qBittorrent
  `api_key` is not the shape qBittorrent issues, given once for each key, now remembers each key by
  an HMAC with a key of the process's own, so the server's memory no longer keeps the last 32 such
  keys ([#88](https://github.com/dadcoachengineer/mcparr/issues/88)).
- **Kometa: a cut-short Report Error is no longer read as a clean run:** when the end of `meta.log`
  that `kometa_last_run` reads began inside a `Report Error` whose later lines, each blank or a
  border, filled everything before the footer, the run was reported as clean with no counts. It is
  now reported as a failed report ([#292](https://github.com/dadcoachengineer/mcparr/issues/292)).

## 0.4.1

A patch release. A qBittorrent login that was rejected can be tried again from Test, Tdarr's
schedules explain an idle queue, and a credential value shorter than 5 characters gets a health
warning. The rest are fixes, for Kometa, Recyclarr, Tdarr, Seerr, Calibre-Web, OpenAudible and
the web interface among others, and clearer notes. Release 0.4.1 opens the data directory of 0.4.0
and adds a column to its table of rejected logins in place. 0.4.0 can still use the database
afterwards, but not a configuration in which a Tdarr instance sets the new `time_zone` option.
Upgrade every MCParr process that shares a data directory, the server and any `--stdio` process,
together. The image's minor-version tag stays `0.4`.

- **A rejected qBittorrent login can be tried again:** a 401 from a reverse proxy or a failed host
  check withheld the credential until you changed it. Once you've fixed the cause, **Send one login
  again** under the instance's Test result sends one login, once you confirm with your MCParr
  password. The rejection is cleared only if that login succeeds: a rejection, a ban, an error or a
  cut-off retry leaves the credential withheld. Two retries sent at once send one login, unless the
  first succeeds: then the second logs in too, with the credential that just worked. A retry sent
  while another's login is still unanswered is withheld if that login is rejected, sends its own if
  that login ends with a ban, an error or no answer, and logs in too if it succeeds
  ([#46](https://github.com/dadcoachengineer/mcparr/issues/46)).
- **Tdarr schedules explain an idle queue:** `tdarr_queue` gives each library's Process Library
  setting and the hours its schedule is off, and `tdarr_nodes` whether each node's schedule is on
  and its worker limits by hour. Set the new `time_zone` option on a Tdarr instance (an IANA name
  such as `America/Chicago`, the zone of Tdarr's server clock) and both also say what applies now
  and when it next changes, by the server's clock and in UTC. Without it, which hour is now is
  reported as unknown ([#268](https://github.com/dadcoachengineer/mcparr/issues/268)).
- **A health warning for a short credential value:** an instance that holds a value shorter than
  5 characters, such as a 4-digit PIN, now gets a warning on System, Status and in `stack_health`
  naming the instance, never the value. Such a value is masked wherever it stands on its own,
  which can blank out ordinary words in tool results, a year for one. An old value still held
  after a change gets its own warning, with the date it is held until
  ([#134](https://github.com/dadcoachengineer/mcparr/issues/134)).
- **Kometa: a failed report no longer reads as a clean run:** when the last record before
  `kometa_last_run`'s footer is a `Report Error`, Kometa failed while writing its summaries, and
  text in an error message can pose as a summary. The run now sets `report_failed`, reads no
  counts and says so, where it used to show 0 warnings and 0 errors. When `meta.log` is missing,
  as between a run's rollover and its first record, the call reads the previous log and sets
  `log_missing` instead of failing; a missing logs folder is still an error
  ([#50](https://github.com/dadcoachengineer/mcparr/issues/50)).
- **Kometa: a Report Error of several lines is a failed report too:** when the message of a
  `Report Error` just before `kometa_last_run`'s footer ran to several lines, its later lines could
  pose as a summary and be read as the run's counts. The records of that message are now read
  together, so the run sets `report_failed` and reads no counts. A message that runs past the
  start of the 2 MiB read is reported the same way
  ([#271](https://github.com/dadcoachengineer/mcparr/issues/271)).
- **Recyclarr: a v9 job's problems are counted more exactly:** a failed job's results (`stopped
  with`, `Planning outcome`, `completed with fault`) now count, and so does every unscoped
  `Unexpected sync fault` record of the job, including one logged before an instance's
  `Processing` record, and one in a job that timed out or was canceled. An instance that faulted
  before its `Processing` record is listed when its result names that fault. An unscoped server
  record such as a request log no longer counts as the job's, and each fault counts once.
  `warnings` and `errors` can differ from before
  ([#52](https://github.com/dadcoachengineer/mcparr/issues/52)).
- **Tdarr: a library name several libraries share is refused:** `library=<name>` on
  `tdarr_queue` and `tdarr_stats` read the first of them without saying so. It now lists their ids,
  so you can give an id instead, and an exact id is matched before any name. In `tdarr_nodes`'
  text, a worker limit that Tdarr doesn't give shows as `?`, not `None`
  ([#63](https://github.com/dadcoachengineer/mcparr/issues/63)).
- **`tdarr_failed` answers when Tdarr is slow:** instead of timing out, it returns the files it
  read, and counts those whose job reports it had no time to read in `reports_unavailable`
  ([#65](https://github.com/dadcoachengineer/mcparr/issues/65)).
- **Tdarr request bodies are checked as strict UTF-8:** a JSON body with a byte order mark, in
  UTF-16 or UTF-32, or not valid UTF-8 is refused before it is sent, as any other malformed body
  is. The bodies MCParr builds are plain ASCII, so no request changes
  ([#4](https://github.com/dadcoachengineer/mcparr/issues/4)).
- **Seerr: a slow Sonarr or Radarr library costs only its titles:** `seerr_requests` reads the
  libraries it takes titles from within 30 seconds in all. Past that, it returns the requests with
  the titles it found and names the instances it did not get to in `titles_unavailable`, instead of
  timing out and returning nothing. A library entry with no title no longer hides a later entry
  with the same id. That Seerr never lists a request whose media is blocklisted is now stated for
  Seerr v3.5.2 only, since Jellyseerr's source was not checked
  ([#61](https://github.com/dadcoachengineer/mcparr/issues/61)).
- **qBittorrent: a malformed API key is logged once:** the warning that an `api_key` not in the
  shape qBittorrent issues is not sent is logged once per key, not each time MCParr builds a client
  for the instance ([#88](https://github.com/dadcoachengineer/mcparr/issues/88)).
- **Uptime Kuma: what a new monitor shows, and a parse off the event loop:** `kuma_status` said a
  monitor not yet checked is left out. A monitor with no status yet may in fact be listed with
  only its certificate figures, its status unknown, and the tool and `docs/services.md` now say
  so. Kuma's metrics are parsed on a worker thread, so a large metrics page doesn't hold up the
  server's other work ([#74](https://github.com/dadcoachengineer/mcparr/issues/74)).
- **Plex: `stack_find` can't hang closing its connection:** when its deadline cuts off a search
  of Plex, the connection is still closed, but for at most 5 seconds, so a close that never ends
  can't hold the call open ([#81](https://github.com/dadcoachengineer/mcparr/issues/81)).
- **Calibre-Web: `calibreweb_recent` counts what the feed shows:** `total` now counts the feed's
  first page, and `truncated` comes from the feed alone, so a user who may see only part of the
  library is no longer told books were left out when every book they may see came back. The
  library's book count, which ignores what a user may see, moves to a new field,
  `library_total`. Calibre-Web answers over 4 MiB are refused, since parsing one takes many times
  its size in memory; a search that matches too many books says to use more specific words
  ([#70](https://github.com/dadcoachengineer/mcparr/issues/70)).
- **File reads: a folder is checked as a folder:** the interface's Test refuses a file where a
  folder is needed, such as Calibre-Web Automated's ingest folder or Recyclarr's logs folder,
  instead of passing it and leaving the tool to fail. The ingest walk no longer follows a
  subfolder swapped for a link after it was listed, and an entry it cannot look at marks the
  listing incomplete instead of failing it or being left out unsaid
  ([#72](https://github.com/dadcoachengineer/mcparr/issues/72)).
- **OpenAudible: an unreadable `books.json` no longer fails `openaudible_status`:** `library_saved`
  is null and the new `library_error` names the error's type, never the path
  ([#250](https://github.com/dadcoachengineer/mcparr/issues/250)).
- **Clearer database errors, and a call that fails is no longer logged as `cancelled`:** a file
  that is not a database is named by its SQLite code, a path with a NUL byte is a database error,
  and a tool call that fails outside its run is recorded as `error`, not `cancelled`
  ([#7](https://github.com/dadcoachengineer/mcparr/issues/7),
  [#9](https://github.com/dadcoachengineer/mcparr/issues/9)).
- **A Test refused as busy no longer counts against your limit:** in the web interface, an
  instance's or a log destination's Test that is refused because other Tests are running no
  longer uses up one of your Test attempts
  ([#90](https://github.com/dadcoachengineer/mcparr/issues/90)).
- **A release must pass CI first, and its image is checked as pushed:** the Release workflow
  refuses a tag whose commit has no successful CI run on `main`. After it pushes the image, it
  smoke-tests the pushed image by its digest and checks the version it reports before attesting
  it; if that fails, nothing is attested and neither PyPI nor the GitHub Release is published.
  The image job runs in the `release` environment
  ([#97](https://github.com/dadcoachengineer/mcparr/issues/97)).
- **The container docs show the hardening options:** the README's compose example and the install
  notes add `no-new-privileges` and a read-only root filesystem, with a `docker run` form. MCParr
  writes nothing outside `/config`. `scripts/smoke_container.sh IMAGE hardened` checks this in CI
  ([#84](https://github.com/dadcoachengineer/mcparr/issues/84)).
- **Notes made more exact:** `docs/web-interface.md` says why the redaction of free text hides
  more than it must, such as a CDN image's file name, a job id or an IP address, loopback
  included, and why it stays that way
  ([#114](https://github.com/dadcoachengineer/mcparr/issues/114)). In `docs/services.md`,
  Shelfmark's read-only key reaches `/api/stats` alone of the endpoints that need a credential
  ([#69](https://github.com/dadcoachengineer/mcparr/issues/69)); with a push-status filter,
  autobrr's `total` can count a release once per matching push
  ([#43](https://github.com/dadcoachengineer/mcparr/issues/43)); and a Bazarr health issue's text
  can hold a path, which is redacted and fenced
  ([#41](https://github.com/dadcoachengineer/mcparr/issues/41)).
- **The README explains the tool count:** your assistant sees an app's tools once you add an
  enabled instance of it, so a server with no apps connected, as a directory scans it, lists 2 of
  the 62 ([#259](https://github.com/dadcoachengineer/mcparr/issues/259)).
- **Screenshots in the README:** the Instances, Tools and Activity pages of the web interface, on
  example data.
- **The README links MCParr's listings:** its page on Glama, with a score badge, and its entry in
  the official MCP Registry, where 0.4.0 is published as `io.github.dadcoachengineer/mcparr`.
- **A link-preview card for mcparr.com:** a shared link to the site now shows "Ask your AI
  assistant why a show never made it to Plex" instead of a screenshot too small to read.

## 0.4.0

OpenAudible, the 22nd app, and a project website at [mcparr.com](https://mcparr.com/) with a demo
video. The README is now a front page, with guides in `docs/`. Release 0.4.0 uses the data
directory of 0.3.0 as it is. The image's minor-version tag is now `0.4`: change `0.3` to upgrade.

- **Ready to list in the MCP Registry:** the README names the server
  `io.github.dadcoachengineer/mcparr`, as the registry requires to list a PyPI package, and the
  image carries the same name in its `io.modelcontextprotocol.server.name` label.
- **A smaller source package** (#252): the sdist leaves out the website's video and images and the
  README's animated demo, about 7 MB that nothing in the package uses.
- **The website's stylesheet can't go stale** (#253): the page links it by a URL versioned from
  its hash, so returning visitors get new styles with new markup. Before, a cached stylesheet
  left the demo video at full size, running off the page. The video's size attributes are now
  960 by 540, so it overflows far less even without its styles. The caption under the video is
  gone: the video says it all, and it keeps an accessible name.
- **A demo video** on the website and in the README: Claude Desktop answering five questions
  through MCParr, from why an episode isn't in Plex to what's downloading, in a real session on
  example data with the waits sped up. The site plays it muted with controls. Its
  Content-Security-Policy now allows media from the site itself (`media-src 'self'`), and the
  smoke test checks the video is served as MP4 and answers range requests.
- **OpenAudible** (#247): `openaudible_status` reads two files OpenAudible writes, from read-only
  mounts: its status file, for the library counts, what it is downloading or converting, and whether
  it is connected and licensed; and the end of its XML log, for recent library scans, finished
  downloads and conversions, and drained queues. Only records of those kinds are read, each matched
  whole, and only their fields come back: never the account name, a token or a path. Warnings come
  back by where they were logged, never their message. Optionally, the library file's modified time
  says when OpenAudible last saved its library; its contents are never read. The formats were
  confirmed on OpenAudible 5.4 only. `stack_find` does not search OpenAudible's library, as the PRD
  had planned: each entry holds the Audible account id and a download link (#249).
- **A shorter README** (#223): the front page is the pitch, what you can ask, the quickstart, the
  services and what's next. The rest moved to guides in `docs/`: `install.md`, `web-interface.md`,
  `services.md` (the per-service table) and `log-export.md`. Development and releases moved to
  `CONTRIBUTING.md`. The densest edge-case paragraphs are now a sentence or two each.
- **The website says it plainly** (#223): shorter copy throughout, a concrete example in place of
  abstract wording, the hard rules in plain words, and no note about made-up screenshot data.
- **The README links the website** (#223), now that it is served at mcparr.com.
- **The website's image is published** (#223): each change to the site on `main` builds it for
  linux/amd64 and linux/arm64, smoke-tests it, and publishes `ghcr.io/dadcoachengineer/mcparr-site`
  with a build provenance attestation, so a host can run it pinned by digest instead of building it.
- **The website takes the arr projects' layout** (#223): a black top bar with uppercase links and
  icons, a grey hero with a carousel of interface screenshots, and each question an assistant can
  answer as a feature row beside the tools it calls; the services, rules, plans and quickstart are
  unchanged. MCParr's own code and colors; still no script and no outside request.

- **A container for the website** (#223): `site/Dockerfile` serves the page with an unprivileged
  nginx, pinned by digest, on a read-only root filesystem, with a Content-Security-Policy that
  allows no script and nothing from elsewhere. CI builds it and checks the page, its assets, a
  404 and the headers with `scripts/smoke_site.sh`.

- **The Quickstart runs the current release** (#239, from the 0.3.0 field test): the compose
  files in the README and on the site named the `0.2` image, which is 0.2.7, without the fix for
  #216. They name the current minor version now (`0.4` in this release), and a test fails when
  an image tag in any document but this changelog (the README, the site, `docs/`, `.github/`) is
  not the released version or its minor version. The README also says that the `chown` was not
  needed on Docker Desktop for Mac in our test, and that the first start's warning about the Host
  allowlist is expected with the Quickstart's setup.

- **The website names its home, mcparr.com** (#223): a canonical link and Open Graph tags, so a
  link to the site previews with its title, description and a screenshot of the interface.

- **The code of conduct names the reporting paths that exist** (#236): GitHub sends a report to
  the maintainers only for an organization's repositories, so a report goes to GitHub, and a
  breach of the code that GitHub's rules may not cover is raised in a short issue.

- **CI type-checks the website's screenshot scripts** (#230): `ui/tsconfig.site.json` checks
  `site/scripts` as strictly as the interface, against the interface's own packages, and the
  Interface job runs it (`npm run typecheck:site`).

## 0.3.0

The public beta. MCParr now leads with what it is for: the README opens with the questions an
assistant can answer across a stack, a quickstart from `docker compose` to a connected client,
and the planned step from diagnosis to action; a project website lives in `site/`; and the
repository is ready for beta testers, with a contributing guide, issue forms, a beta tester
guide, Discussions, `SUPPORT.md` and a code of conduct. Also: a credential's value after a key at
a tracker URL's end is redacted, and General and Tools offer only real changes.

- **Where to get help** (#231): Discussions are open for questions and ideas; `SUPPORT.md` says
  where each kind of post goes, the issue chooser links to Discussions, `CODE_OF_CONDUCT.md` sets
  out how people treat each other here and how to report content, and the README has a short help
  and beta testing section.

- **General and Tools offer only what they can stand behind** (#225, from the 0.2.7 field test).
  On General, spaces around a value, or blank lines in a list, are no change, so Save is not
  offered for them; and Refresh sets the form back to the settings as stored, unsaved edits
  included, as Tools does. On Tools, while `config.yaml` cannot be used, the New tools selector
  shows "unknown" rather than "on".

- **A credential's value after a key at a tracker URL's end is redacted** (#216). In
  `…/announce?password= x`, `auth=Bearer x` or `token: x` at the end of a tracker URL, the URL's
  mask took the key, and the value after it showed. The value is now masked too, after every other
  pass, so nothing they read changes; also when the tracker URL is itself the value of a key, or
  is nested in another. Still known gaps: a value there that is quoted, holds a backslash or
  starts with `>`, as each may as well end the string or tag the URL is in, so masking it would
  break that text's structure; and autobrr's error texts, which are redacted twice and keep the
  value for the second pass, as they keep a nested URL.

- **A project website, in `site/`** (#223): plain HTML and CSS with no script and no outside
  request, which serves from any static web server. It shows what MCParr is for, the services and
  tools, the rules it keeps today, the planned named actions, screenshots of the interface (taken
  from fake data by `site/scripts/screenshots.spec.ts`), and the quickstart.

- **Contributing** (#223): `CONTRIBUTING.md` sets out the rules that matter most and how to build
  and test; issue forms for a bug, a beta test report and a new service each ask that nothing from
  the reporter's installation be pasted; a pull request template; and a
  [beta tester guide](docs/beta-testing.md).

- **The README opens with what MCParr is for** (#223): the questions an assistant can answer with
  it and the tools each uses, a quickstart from `docker compose` to a connected client (Claude
  Code over HTTP, Claude Desktop over stdio through `docker exec -i`, or any MCP client), and the
  planned named actions. The reference follows as before.

## 0.2.7

The interface polish release: edit dialogs that keep focus and ask before Escape discards a
change, and numbers read only as exact decimal text; a Logging Test that sends once, asks for the
password once and names failures broadly; a page that survives a failed poll and returns to the
login when the session lapses; Tools and General pages that offer only real changes, and a Tools
page that can remove switches for tools MCParr no longer has. Also: a URL nested in a tracker URL
is redacted with it, and a plain-text log export record is quoted pairs only (its format changed).

- **The Tools page can remove switches for tools MCParr does not have** (#23). Such a switch, left
  by an upgrade that renamed or removed a tool, makes `config.yaml` unusable, and the page could
  only show the error. When it is the only problem, the page now names those tools and, after a
  confirmation, removes exactly those switches (`POST /api/v1/tools/drop-unknown`, at the
  revision shown), keeping the old file as `config.yaml.bak`. Startup still refuses such a file.

- **Log export follow-ups** (#35). A plain-text activity record is now `tool call` followed by
  `key=value` pairs only (`tool=… outcome=… client=… instance=…`, then the counts and the
  arguments), where it began `tool call NAME: OUTCOME`. A tool, outcome, client or instance value
  that holds a space, a `"` or an `=` is quoted, with `"` escaped, so a name a client chooses can
  no longer pass for extra pairs. A server that loses the export lease and takes it back clears the places of
  destinations switched off again, even when its own streams did not change.

- **The Instances and Logging editors are steadier** (#27, #38). An edit dialog keeps Tab inside
  it, gives focus back to what opened it, and asks before Escape discards a change. A number
  option is read only as decimal text (`0x10` and `1e3` are refused for a whole number), and a
  whole number past 2^53, which would be rounded, is refused. On Logging, a held Enter sends one
  Test, and Enter in the password prompt repeats the last action tried, even one refused in the
  form. A Save of the destination this session just tested with the password needs no second
  password, unless one is given, which is checked. A failed Test says only whether the TLS
  connection failed, the collector could not be reached, or the CA file cannot be used, not the
  system's error. Logging Tests now count toward the same limits as the instances' Tests.
  Typing the password a change asks for is not itself an edit, and an editor opened from the kind
  picker gives focus back to Add instance. The restart notice on General now stays through a
  login change, and a status poll refused for want of a login leaves no error behind it.

- **A URL nested in a tracker URL's query is redacted with it** (#4). A tracker (announce or
  scrape) URL's span ended before the next scheme, so `…/announce?next=https://…/KEY` kept the
  inner URL, path and all. A URL that is the value of a tracker URL's parameter (after `=`, or
  `%3D` encoded) is now masked with it, however deep: after every other pass, so those passes
  read it as before and nothing they found is lost; a list joined with `,`, `;` or `|` still keeps
  each URL apart. Text that a kind redacts again later (autobrr's error texts) keeps its nested
  URL for that later pass, as before. The redactor's known gaps now name that case, the
  2048-character bounds before and after `announce` (a token cut by the second keeps its tail),
  and a key at a tracker URL's own end whose value follows after a space or a quote (#216).

- **The Tools and General pages show only real changes** (#29, #31). On Tools, a tool flipped to
  match the default (after the default moved back) counts as following it, so Save is not
  offered to store an override equal to the default, and Refresh is unavailable while a save is
  in flight. On General, a restart is said to be needed only when a bind address, port or URL base
  sent differs from the one loaded, not when only its spaces do, and Refresh ends the notice. A
  copy of a new token the browser refuses says "Copy failed". Times in the default formats are
  again written by one formatter, as the locale joins a date and a time (in ja-JP, with no
  comma), and each time formatter is made once.

- **The web interface keeps its page through a failure, and ends a lapsed session** (#17). A
  failed status check (a 503, or no answer during a restart) no longer replaces a logged-in page
  with "MCParr cannot be reached": the page stays, and the Status page shows the error. A page
  that cannot reach MCParr when it loads tries again every 10 seconds, or at once with Try
  again. A request refused because the session ended (it expired, or was ended elsewhere) goes
  straight back to the login. On the Logs page, an answer for a level no longer shown is
  ignored, and a level's style comes from a fixed list. A light theme kept in the browser is
  applied before the page is first drawn, so it no longer shows dark for a moment.

- **`tdarr_missing_video` says how a suspect leads to `tdarr_job` and `tdarr_file`** (#214). A
  suspect's `job_id` names one of the jobs `tdarr_job` lists for its `footprint_id`, which is
  what `tdarr_job` takes; the tool's description and the README now say so, and that a suspect
  gives its file's name, not its path, so `tdarr_file` needs the full path from Tdarr.

## 0.2.6

The second part of the backlog review: tighter login limits and a trusted dual-stack proxy;
short IRC nicks with digits found, and an address at a secret masked; a hand edit to
`config.yaml` during a save kept, and the credential file put back when a save fails; a hung
mount no longer stalls Test; quieter, clearer logs and startup messages; Tdarr health checks
worded as checks and their held-up output named; and a Tools page that shows every part of a
request's rule.

- **The login limits are tighter, and a dual-stack proxy is trusted** (#15, #25). A login that
  succeeds now takes back only its own attempt, so the address's earlier failures still count; a
  right setup token with a refused password no longer counts as a failure. A peer reached as
  `::ffff:` plus an IPv4 address is matched against IPv4 `trusted_proxies` as well as IPv6 ones,
  so its `X-Forwarded-For` is read. A request body must arrive within 10 seconds (408). A new
  bearer token is written over the credential file as it is after the password check, so a change
  saved meanwhile is kept. The README says how an `X-Forwarded-For` entry with a port is read.
- **`autobrr_irc` finds a short nick with digits after it** (#43). A nick under four characters
  was removed from a connection error only as a whole word, so an alternative nick such as `bob12`
  kept it; `bob_0` was already found. It is now found when digits follow it; the digits stay, and a
  value of digits alone is still found only as a word. The local part of an e-mail address at a
  removed value, such as the IRC server, or at a host under it, is now masked too
  (`[REDACTED]@[REDACTED]`).
- **A hand edit to `config.yaml` during a save is kept** (#23). The interface checked the file's
  revision when a change began, then wrote it after checking the change; an edit in between was
  overwritten, and the backup was the file as first read. The file is now compared again just
  before it is replaced, the change refused if it differs, and the backup is the file on disk.
- **A failed save puts the credential file back** (#20). A save whose `config.yaml` write failed
  after the credential file was written left the new stored value with no instance, kept on disk.
  The credential file is now put back as it was. A value the save replaces is held as an old value
  from its first write, so it is still removed from answers if a later step fails too.
- **`maintainerr_pending` names two more things its answer cannot show** (#59). Its description
  says the worker also defers an item in Plex's trash, and that on a Radarr collection
  `unmonitor_delete_existing` deletes the movie. The README adds both, that a negative window is
  reported as unscheduled, and that the tools fail on an answer past the 16 MiB response limit.
  Each is grounded in Maintainerr 3.34.0's source.
- **The README says MouseHole's proxy secret blocks MCParr** (#43). With `MOUSEHOLE_PROXY_SECRET`
  set, MouseHole answers every request without its header with 403, its status check and
  `/metrics` included, so MCParr's status check and `mousehole_status` fail with an error.
- **The interface's Test no longer hangs on a hung mount** (#190). Test checked a file kind's paths
  (qbit_manage, Kometa, Recyclarr, and Calibre-Web's ingest folder after its probe) in a shared
  worker thread with no deadline. It now checks them as a tool reads them (#186), and reports an
  error if they do not answer within 15 seconds.
- **A withheld login says the credential was rejected, by this or another instance** (#173). Since
  0.2.5 a rejection is found by the credential alone, so an instance can be blocked by a rejection
  another instance recorded; the message no longer says its own login was rejected.
- **`tdarr_missing_video` words a suspect as a short health check, not damaged media** (#188). A
  suspect is a file whose latest successful health check decoded too few frames: a check that
  stopped early falls short of the frame tag as missing video does, and in one installation each
  suspect played back, one of each kind, played in full. The tool's title, its descriptions, its
  text and the README now say so, and suggest playing the file to confirm. The tool's name and
  fields are unchanged.
- **The interface offers a reload after an upgrade** (#184). A page left open across an upgrade
  kept running the old interface, so new controls were missing. When the status it polls every 30
  seconds reports another server version than the one the page first saw, a banner says MCParr was
  updated and offers to reload.
- **MCParr's own log keeps its time, level and logger name** (#195). Since 0.2.5 held values are
  removed from the log outside tool calls too, but from the whole formatted line, so a held value
  that was also a word of a logger's name hid that name on every line. Only the message and the
  exception and stack text are redacted now; a held value that is a word of a message is still
  removed there. A logger whose name ends in a credential word (such as `mcparr.web.auth`) no
  longer has the first word of each message masked.
- **The R3 name guard checks each word of an argument's name** (#164). A tool argument whose whole
  name was `path`, `url`, `query` or the like was refused at startup, but `base_url` or `file_path`
  passed. Each word of the name (split at `_`, `-`, digits and case, a plural read as its
  singular) is now checked, and `tdarr_file`'s `file_path` is the one named exception, as PRD R3
  allows. A run-together name such as `filepath` is still one word: each argument's type and
  pattern, not its name, is what keeps a URL or path out.
- **`tdarr_missing_video` and `tdarr_file` say when a health check's output was held up**
  (#174). In one installation's field report, suspects showed `frame=1` over a file's whole
  running time after repeated `Too many packets buffered for output stream` warnings, and played
  normally. In FFmpeg's current source (the version Tdarr bundles was not checked), `frame=` counts the first video stream's packets the muxer took and
  `time=` the furthest any stream reached, and that warning comes from the queue that holds
  packets until every stream is ready. A suspect, and `tdarr_file`, now carry `check_held_up`
  when the judged report holds the warning, and the text form says so beside the file. Such a
  file is still listed; a check judged before this version has it null until its next check.
- **The Tools page shows every part of a request's rule** (#23). It left out the body's kind (JSON
  or form), arrays a rule pins or requires empty (Tdarr's sort and filters for
  `tdarr_missing_video`), and query parameters that carry a credential, although the README said
  the page cannot show less than MCParr enforces. `/api/v1/tools` now gives `body`, `empty_arrays`,
  `fixed_arrays` and `auth_query` for each request, and the page shows them.
- **The Activity page's filter lists read an index** (#23). Each Activity request ran three
  `SELECT DISTINCT` queries over the whole activity table. The table now has an index on `tool`,
  `instance` and `outcome`, made when the database is opened, so a database from an earlier
  release gains them at the next start; its schema version is unchanged, and an earlier release
  still opens it.
- **A port in use ends the start with one line, and the startup line names no address** (#12).
  The server opens its port before it opens its log or starts serving, so a port in use prints
  `mcparr: cannot listen on <address> port <port>: <reason>` and exits with code 2, in place of
  a long traceback. The log's startup line said `serving on [REDACTED-IP] port …`, since the log
  removes IP addresses; it now says in words which addresses it listens on and where that came
  from, such as `serving on port 9797 (every IPv4 address, from MCPARR_BIND)`. An IPv6 address,
  `::` included, listens for IPv6 only, as it did when uvicorn opened the port.
- **Refused logins, setup tokens and password confirmations are logged once a minute** (#12).
  Each was one log line, and so one database row, per attempt: bounded per client by the login
  throttle, but not overall. Each kind is now written at most once a minute, as refused requests
  have been since 0.2.5 (#180), with the next line counting the ones in between.

## 0.2.5

Fixes from a backlog review: held values found past invisible characters and line breaks, and
removed from MCParr's own log; a rejected login found by its credential; MCP streams ended when
their token changes; file reads on a hung mount left behind at the call deadline; and fixes for
dates past 9999, deeply nested JSON, tool-switch saves, blocked site storage and long IRC lists.

- **A secret split by an invisible character is removed** (#167). The redactor ran before the fence
  removed zero-width, format and control characters, so a secret with such a character inside the
  word that gives it its shape (an announce URL's `announce`, a `passkey=` or `password=`) passed
  it, and came out of the fence whole. The redactor now removes those characters before it matches
  a shape, and finds held values both as written and with those characters taken out, so neither
  a held value with one inside it nor one that holds or overlaps another leaves a part behind,
  also where a kind removes held values before it shortens a path (but not yet at a cut: #134).
  A line break did the same where the fence turns it into a space (`Bearer`, then a line break,
  then the token): text bound for a fence is now redacted as that one line. MCParr's own log
  keeps a record's lines.
- **Renaming a qBittorrent instance no longer lets a rejected login be tried again** (#166). A
  rejected login was found by the instance's name and the credential, so after a rename MCParr sent
  one more login with a credential qBittorrent had already rejected (PRD R1). It is now found by the
  credential alone, under any name and however the address is written, and logins with one
  credential share one lock. So another instance given a credential that was rejected is not logged
  in with it either: change the credential to try again. Stored rejections keep their form: one
  stored by 0.2.4 still counts, and a 0.2.4 process sharing the data directory still finds one
  stored here under the instance that recorded it. (Note added 2026-12-18, #173.) So after the
  upgrade, an instance still given a credential that any instance had rejected under 0.2.4 sends no
  login until its credential changes, even if the instance that recorded the rejection has since
  been given a new one.
- **An answer nested too deeply to parse is "not JSON", not an internal error** (#163). A
  service's answer, a qbit_manage log line or a request body nested past Python's recursion limit
  raised `RecursionError` where a parse error was handled.
- **Saving the tool switches needs both `default` and `overrides`** (#23). A `PUT /api/v1/tools`
  that left `default` out set it to enabled, and one that left `overrides` out dropped every
  override, either of which could switch tools on. A request missing either is now refused and
  nothing is written. The interface always sends both.
- **Maintainerr: no error on a date near the year 9999, and a quality-profile change shows as at
  once** (#59). `maintainerr_pending` failed with an internal error when an item's `addDate` plus
  the window passed the end of the calendar; that item's `due` is now null. `maintainerr_collections`
  showed "change_quality_profile after N days", but the worker changes the profile at once, as the
  pending list already computed.
- **The interface works when the browser blocks site storage** (#17, #31). Reading the theme from
  `localStorage` threw, so the page stayed blank; saving the theme, the date and time formats or the
  Basic/Advanced choice threw too, and the choice was not applied. Each choice now applies to the
  page and is only not kept.
- **A refused request is logged at most once a minute for each reason** (#12). Anyone who can
  reach the port can be refused (a Host or Origin off the allowlist, a wrong bearer token), and each
  log line is a row in the shared database, so a client could fill the application log. The next
  line says how many refusals of that kind it stands for.
- **`autobrr_irc` is paged** (#43). It takes `limit` and returns `total`, `returned` and
  `truncated`, as every other list does. A network's channels and a filter's indexers are capped at
  100, with `channels_total`/`channels_truncated` and `indexers_total`/`indexers_truncated`.
- **MCParr's own log removes held values outside a tool call too** (#134). A credential value an
  app wrote back could reach a log line through an error's text written outside a tool call (a
  reload, the interface's Test, a background task), where only the shape-based redactor ran; the
  log is shown in the interface and can be sent off the host. Each process now holds the running
  configuration's values for its log from its first line and after every reload, and the
  interface's Test also holds the values it sends, saved or not.
- **An open MCP stream ends when its token is replaced** (#12). A client's event stream opened before
  the bearer token was regenerated, or before the HTTP transport was switched off, kept receiving
  notifications. It now ends at its next message (a ping comes every 15 seconds). The `Host` header's
  port must be from 1 to 65535, and only the spaces and tabs HTTP allows are trimmed from `Host`,
  `Origin` and the token: a no-break space around one is refused.
- **Recyclarr: no error on a log named for 9999-12-31** (#179). A run whose clock passed midnight on
  the last day a date can hold raised an internal error; its lines are now read up to midnight.
- **A file read on a hung mount no longer holds its tool call or MCParr's worker threads** (#186).
  qbit_manage, Kometa, Recyclarr and Calibre-Web's ingest folder read in a thread their call leaves
  behind at its deadline; at most 8 such reads run at once, and past that those tools fail at once
  with `FileReadsStuckError` instead of starting another.

## 0.2.4

Two new Tdarr tools (`tdarr_missing_video` finds files whose video is missing, and `tdarr_file`
reads one file), old credential values kept hidden for a while after a change, and fixes for
removing held values and for Tdarr outcomes.

**Rolling back to 0.2.3** (note added 2026-12-18). 0.2.3 refuses to start with a setting or a tool
it does not know, so first remove from `config.yaml` `server.changed_credentials_held_days`
(written only while it is set to something other than its default, 30) and any `tools.overrides`
entry for `tdarr_file` or `tdarr_missing_video`. 0.2.3 also ignores the old credential values 0.2.4
keeps hidden (`retired` in `credentials.json`) and drops them at its next save, so after a rollback
an old value is no longer removed from what tools return.

- **`tdarr_file`, and suspects whose file is gone drop out** (#118). `tdarr_file` reads one file
  Tdarr knows by its full path through one new pinned request (`cruddb`, collection `FileJSONDB`,
  mode `getById`, the path its only free value): its name, library, health-check and transcode
  status and times, footprint id, video stream, and the frames its latest health check decoded when
  `tdarr_missing_video` judged it. `tdarr_missing_video` now keeps each judged file's path, never
  returned, and drops a suspect when a lookup finds Tdarr no longer has its file, so a file removed,
  or replaced under another path, after it was found drops out with what was kept of it; a suspect
  is listed unchecked when its path was not kept or Tdarr failed (the README lists when). PRD R3
  states that a file's path sent this way is a value, not an API path.
- **`tdarr_missing_video`: files whose video is missing, library-wide** (#118). Lists files that
  passed Tdarr's health check but whose latest successful check decoded too few video frames: fewer
  than the release's `NUMBER_OF_FRAMES` tag (video missing anywhere, as gaps in the middle) or far
  fewer per second than the stream's frame rate (video that stops early), with both thresholds as
  arguments. It reads Tdarr's healthy table newest first through one new pinned request (`table5`,
  its sort pinned to the health check's date), judges a capped number of files per call, and keeps
  what it judged and where the scan is in MCParr's database, so the next call goes on and a later
  scan reads only newer checks. It says how many files it could not judge, and why, and how many
  requests each call sent. Request rules can now pin a JSON array to one exact value, compared with
  each value's type, and PRD R1 says so.
- **Old credential values: follow-ups** (#157). A credential file nested too deeply to parse is
  refused as invalid instead of stopping the server's hourly prune. Of old values held until the
  same second, the one just replaced is now kept longest when the file must shrink. The Settings
  hint says an old value can be dropped before its time (at most 16 an instance, and fewer if the
  file would grow too large), and the README states how renames are recognised and when expired
  values leave the file.
- **A map keyed by fixed values keeps its keys** (#154). Where a tool's result has a map whose keys
  can only be a `Literal` or an enum's values, a key that is one of them is kept when a held value
  equals it, as fixed values already were (#145). Before, the key was cleaned, the result no
  longer validated, and the call was refused. PRD R4 now also states that a place allowing two
  kinds of object or array is cleaned whole.
- **A changed credential's old value is still removed for a while** (#148). After a credential
  changed, MCParr no longer held its old value, so an app's log line written before the change, such
  as a failed login, came back with it in clear. The old value is now removed from every answer for
  `server.changed_credentials_held_days` (default 30, also under Settings, General; 0 turns it off).
  An old stored value is kept in the credential file, where it already was, so it survives a
  restart, and is removed from it when its time ends, or at once when the period is set to 0 under
  Settings; one from an environment variable or a file is kept in memory only, so a restart ends its
  hold. A rename keeps them and deleting the instance drops them at once. At most 16 are kept per
  instance, fewer if the credential file would grow past what MCParr reads, and old values are never
  sent to an app.
- **A field name is kept only where its model puts it** (#149). Since 0.2.3, a key of a result that
  equals any of the output model's field names was kept wherever it appeared, so a map's key
  supplied by an app, equal to a field name, was not cleaned of a held value. No tool returns such a
  map yet. A key is now kept only where the model names it as a field, and a map's keys are always
  cleaned. Field names and fixed values are now kept in one pass over the result guided by its
  schema, in place of cleaning everything and putting the fixed values back.
- **A Tdarr job that was not required has no error** (#150). A job whose outcome is `Not required`,
  Tdarr's outcome when a flow decides a file needs no transcode, never said it succeeded, so
  `tdarr_job` (and the report `tdarr_failed` reads) took its error from a report line that only
  mentions errors, such as a corruption check's clean summary. That whole outcome, in any case and
  with any number of spaces, now has no error, as a success has; an outcome that only contains it,
  such as `Transcode not required`, does not.

## 0.2.3

Fixes for removing held credential values, and for Tdarr outcomes.

- **A short held user name that is a word of a result's field names no longer makes the tool refuse
  it** (#143). Since 0.2.1, a held value under 8 characters that is a word of one of a result's own
  field names was scrubbed from that key too, so the result no longer validated and the tool refused
  every call. A key that is exactly one of the tool's output field names is MCParr's own text and is
  now kept wherever it appears; every other key, and every value but the fixed ones in the next
  entry, is still cleaned. Such a user name still masks the same word where it stands alone in a
  service's data, such as a name; a user name that is not an ordinary word in the stack avoids that.
- **Nor one that is a result's fixed value** (#145). A held value that is, or as a whole word is
  part of, one of a result's fixed values (an app's kind such as `sonarr`, a source, a level, a
  state) was scrubbed from that value too, so the result no longer validated and was refused:
  Recyclarr's last run whenever it reports that app, for one. Where a tool's output allows only
  fixed values and the value is one of them, it is now kept; the same word in free text is still
  cleaned.
- **More Tdarr outcomes read as succeeded or not** (#139). A Tdarr job whose status says
  `Successfully …` now counts as succeeded and has no `error`, in `tdarr_job` and in the report
  `tdarr_failed` reads. A status that names success but also says no, not, never, fail, failed,
  failure, error, cancelled or canceled anywhere, as `Did not complete successfully` does, does not
  count; before, only a `no` or `not` right before `success` was caught.

## 0.2.2

Fixes for Plex and Tdarr.

- **A regular Plex collection reads as not smart** (#132). Plex leaves the `smart` flag out of a
  regular collection, so `plex_collections` gave `smart: null` for every regular one; a missing
  flag now reads as `false`, as python-plexapi reads it. The bitrate fields of Plex media now say
  their unit, kbit/s: Plex does not document it, but on one server size over running time equalled
  the overall bitrate exactly for 18 of 31 movies and came close for most of the rest (#118).
- **Tdarr report lines lose the node and worker a job was sent to** (#130). Tdarr writes the node
  and worker it sends a job to, and the node's whole configuration as JSON, near the start of a job,
  and `tdarr_job`'s report lines kept those names. They are now removed, and the configuration is
  left out.
- **A successful Tdarr job has no error** (#131). `tdarr_job` set `error` on a job that succeeded,
  to a report line that only mentioned an error, such as a flow function's code or the ffmpeg
  command a health check ran. A job whose outcome says it succeeded now has none, and a flow
  function's code is left out of the report lines when it reads as source (it starts with a comment
  or spans lines).
- **A failed Tdarr file's error comes from the check that failed** (#137). `tdarr_failed` took a
  file's error from its latest job report of any kind, so a health check that ran after a failed
  transcode, and succeeded, could give the transcode its error. The error now comes from the latest
  report of the check that failed (or the latest report, when no report's name gives a check; the
  spelling of the kind in a report's name is not documented), and is null when that job's outcome
  says it succeeded or there is no report of that check.

## 0.2.1

A security fix for 0.1.0 and 0.2.0
([GHSA-g586-q6f4-wwfc](https://github.com/dadcoachengineer/mcparr/security/advisories/GHSA-g586-q6f4-wwfc)):
upgrade.

- **A credential MCParr holds is never returned.** The redactor masks text by its shape, so a
  credential with no recognisable shape, which an app writes back into text MCParr returns (a log
  line, an error), could pass it. MCParr now removes the values themselves: every credential part it
  holds (stored, read from a file or from the environment, for enabled and disabled instances, the
  user name included, in case a password was typed in its place), as is, JSON-escaped,
  percent-encoded or markup-escaped, from every tool result, error and Activity entry. A value is
  removed before free text is cut to length, and a Docker or Tdarr log line cut before it is
  redacted loses a value the cut would split whole. A log line Docker split into partial messages
  (over 16 KiB) is joined again, and where Docker cut text first (a health check's output, or the
  start of each stream's first log line returned), the part of a held value left at the cut is
  removed, with any held value that overlaps it (a user name inside a password): at the start of a
  first log line, a part of 3 characters or more. Values written inside or over one another are
  hidden together, and a shape a held value is part of (an email address, a host name, a token) is
  still masked whole, unless the held value supplied something the shape depends on (such as an `@`,
  digits, mixed case, hex, the start of a JWT, a boundary, or its length), when the rest of it may
  show, never the held value. A held value used as a key before an `=` also masks the value after
  it, as the marker always has. Values are removed again from each whole result; a result that is no
  longer valid once cleaned is refused rather than returned. A form of a value shorter than 8
  characters, such as a user name like `admin`, is matched only as a whole word, and so is masked
  where it stands alone in an answer.

## 0.2.0

The first release on PyPI. It adds Plex collection reads, extends the Plex item and Tdarr job
reads, makes the instance form easier, and fixes what the first use of 0.1.0 against a running
stack found.

- **On PyPI.** MCParr is published to PyPI: run it with `uvx mcparr`, or install it with
  `pip install mcparr` (Python 3.12 or later). The upload uses PyPI's trusted publishing, with
  PyPI's own attestations, and the sdist and wheel also carry a GitHub build provenance attestation.
- **GitHub Releases.** Each release has a GitHub Release with these notes and the sdist and wheel.
- **The sdist holds the web interface.** It was left out of the sdist, so a wheel built from the sdist
  (as `uv build` and pip build one) served no interface. The 0.1.0 image was not affected: its build
  makes the wheel from the source tree.
- **The text block carries the whole result** (#104). A tool's text block held only a short summary,
  so a client that gives the model only the text lost fields such as a torrent's category and size
  or a Tdarr job's footprint id. It now holds the summary, then the structured result as JSON.
- **A long list is cut to fit, not refused** (#106). A list tool whose result passed the 256 KiB limit,
  at a `limit` its schema allows, answered only "the result is too large". It now returns as many
  items as fit, from the start, marked `truncated`.
- **Title search works on a large library** (#99). Searching Radarr or Sonarr by title, and
  `stack_find` and the titles of `seerr_requests`, read the whole library, and failed with
  "response too large" past 16 MiB of JSON (about 5,300 movies). The library is now read one entry
  at a time, keeping only what the search needs, up to 128 MiB.
- **Image digests are shown** (#100). `docker_containers` and `docker_container` redacted the
  digest of an image pinned by digest, as they redact any long hex. A digest in Docker's own form,
  `sha256:` and 64 lower-case hex digits, after `@` or as an image id, is now returned whole in
  `image_digest`. The redactor itself is unchanged.
- **Activity and Logs read better** (#101). Arguments are shown as typed (`Séance`, not
  `S\u00e9ance`); a call that named no instance is listed under the one its tool chose; and a
  failed Test is logged with its reason, such as `request failed (HTTP 401)`.
- **Tdarr report lines lose folders, node names and file records** (#105). The error line of
  `tdarr_failed` and `tdarr_job`, and `tdarr_job`'s report lines, could carry a file's full path,
  the node and worker that wrote them, and a piece of Tdarr's file record. A path now keeps only its
  last part, the node and worker names are removed, and the file record is left out.
- **A destination switched off and on again starts afresh** (#115). Switching a log destination
  off could leave its place in the export saved after the exporter cleared it, if a batch was being
  saved at that moment, so switching it on again resent the records written while it was off. The
  exporter now waits for the destination's task to finish before it clears the place.
- **Credential fields read as they should** (#102). The instance form listed a kind's credential
  parts alphabetically, so a password came before its user name, and masked the user name too. It
  now shows a user name first and as typed, then the password, then any other part, each with a
  label (`API key`, not `api_key`).
- **Changing the password keeps you signed in** (#102). Saving a new administrator login ended
  every session, the one that made the change included, so the page dropped to the login form. It
  still ends every other session; the one that made the change gets a new session id and CSRF token
  and stays signed in.
- **Basic and Advanced instance forms** (#108). The instance form opened a source picker for every
  credential. It now starts in Basic mode, one labelled field per credential stored by MCParr, and
  **Show advanced** (kept in the browser) brings back environment variables and files. An instance
  that already uses one is shown, not changed, in Basic mode.
- **One password for Test, then Save** (#102). A new instance asked for the administrator's
  password at Test and again at Save. A Save from the same session within five minutes, of exactly
  the credentials and addresses a password-confirmed Test was to send, no longer asks again.
- **Plex collections** (#103). `plex_collections` lists a library's collections, with each one's
  item count, what it holds and whether it is smart; `plex_collection` lists one collection's
  members. Both are paged reads by whole-number id, so an assistant can check a collection's
  result in Plex itself.
- **A kind picker to scan** (#102). Add instance listed the kinds by their internal names, in one
  row. It now shows each app by its own name, grouped by role, with a filter box (Enter picks the
  only match). In Basic mode, an optional credential already set says how to remove it.
- **Decode totals in `tdarr_job`** (part of #118). From a report's last ffmpeg progress line, each
  job gives the frames decoded, the running time reached and their ratio (`implied_fps`), so a
  file that has lost most of its video, while the container still reports its full length, shows
  as a ratio far below its frame rate.
- **Media fields in `plex_item`** (part of #118). Each version of an item's media gives its
  running time, size, container, codec, resolution, and the overall and video bitrates and frame
  rate, from the request `plex_item` already sends, to set beside a short decode that `tdarr_job`
  shows.

## 0.1.0

The first release, published as a container image. MCParr is pre-alpha: it is tested against
recorded and hand-built fixtures, not yet against a running stack.

- **57 read-only MCP tools.** 55 cover 21 services: Sonarr, Radarr, Bazarr, Prowlarr, autobrr,
  FlareSolverr, MouseHole, qBittorrent, qbit_manage, Kometa, Recyclarr, Plex, Tautulli, Maintainerr,
  Seerr (also Overseerr and Jellyseerr), Tdarr, ReadMeABook, Shelfmark, Calibre-Web (also Calibre-Web
  Automated), Uptime Kuma and, optionally, Docker through a read-only socket proxy. `stack_health` and
  `stack_find` work across them. OpenAudible is not in this release.
- **The hard rules are code** (PRD R1-R7):
  - every request is on a pinned list, with no redirects;
  - nothing is written;
  - arguments are typed;
  - results are projected by allowlist and redacted;
  - untrusted text is fenced;
  - failures close;
  - a tool cannot reconfigure MCParr.

  No tool makes an app search an indexer, contact a tracker or change a download.
- **Transports.** MCP over stdio (`mcparr --stdio`), and over HTTP at `/mcp`. HTTP is off by default
  and needs a bearer token; Host and Origin allowlists apply to the whole port.
- **A web interface** in the style of the Servarr apps, with light and dark themes:
  - instances, with each credential confirmed by the administrator before it is sent;
  - tools switched on and off, with the requests each may send;
  - activity, logs and settings.
- **Log export** of the application and activity logs to syslog collectors, over UDP, TCP or TLS, as
  RFC 5424 or RFC 3164, in text or JSON.
- **The container image** `ghcr.io/dadcoachengineer/mcparr:0.1.0`:
  - for linux/amd64 and linux/arm64;
  - runs as a user that is not root;
  - carries a signed build provenance attestation.

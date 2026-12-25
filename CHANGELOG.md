# Changelog

Each release's notes, newest first. The Release workflow publishes a version's section, from its
heading to the next, as the notes of that version's GitHub Release.

## Unreleased

- **Unknown is not "no", and Enter in a search saves nothing
  ([#569](https://github.com/dadcoachengineer/mcparr/issues/569),
  [#570](https://github.com/dadcoachengineer/mcparr/issues/570)):** while `config.yaml` cannot be
  read, Home and General no longer say "No token is set." or offer "Make a token": they say that
  MCParr can't tell until the file can be read. While loading, or after a failed request, they say
  nothing of the token. Home asks again on the status poll it already has, so a repaired file
  shows without Refresh. The token dialog warns whenever a token is set or might be, and reads
  the state again when the button is pressed: if another session set one meanwhile, it shows the
  warning, puts the focus on it and sends nothing until the button is pressed again. Enter in
  the container search no longer saves the form, and the two notes for a save that is not in
  force now say where the reason is: on Home, under "Needs attention".
- **Every sentence of a text stands in the structured part too
  ([#566](https://github.com/dadcoachengineer/mcparr/issues/566)):** Claude Code gives its assistant
  only the structured part, so the sentence of a cut answer (ask again with `offset=N` or a smaller
  `limit`) and the other sentences a text writes beside its list (what storage figures are, how far
  back a history read, where to continue, Tdarr's clock) were lost to it. Every tool now has
  `notes`, a list of them, absent where there is none, and counted toward the 40,000 characters.
- **Another app's address and key, and answers that aren't the app's
  ([#560](https://github.com/dadcoachengineer/mcparr/issues/560),
  [#559](https://github.com/dadcoachengineer/mcparr/issues/559)):** an instance set up with another
  app's address and key (Sonarr's in a Radarr instance, and the other pairs of Sonarr, Radarr,
  Lidarr and Prowlarr, or Jellyfin's in an Emby one) is no longer `ok`: Test, `stack_health`, Home
  and Instances say "this is Sonarr, not Radarr: check the address and the key". A missing or
  unknown name is accepted as before. `tracearr_streams`, `flaresolverr_health`,
  `mousehole_status`, `shelfmark_stats`, `npm_status`, `docker_container`, `autobrr_filters` with
  an id, and `sonarr_item`, `radarr_item` and `lidarr_item` with an id now refuse an answer that
  isn't the app's, not "0 streams" or "unknown".
- **A failed request's error keeps the kind and the instance's name readable
  ([#561](https://github.com/dadcoachengineer/mcparr/issues/561)):** where a login name is the
  same as an instance's name or its kind (NZBGet's default is `nzbget`), `nzbget_queue: [REDACTED]
  instance '[REDACTED]': unreachable` is now `nzbget_queue: nzbget instance 'nzbget': unreachable`,
  as #517 did for results. Only what MCParr writes is kept, found by where it stands in the message
  (the kind and the name at its start). The reason after them, which can hold an app's words, and a
  tool name or an instance that a caller sent are masked as before. A password with the same text
  still hides it.
- **The masker shows no more than the redactor does, also behind a session value with a login
  ([#550](https://github.com/dadcoachengineer/mcparr/issues/550)):** in
  `sid_1=user:pw@192.0.2.1,apikey: KEY&REST` the masker hid the login with the name of the key
  after it, and the last step then found no name to read: `&REST` of the key showed, where the
  redactor hides the key whole. The check that the masker never shows what the redactor hides now
  holds the redactor's answer with its last step, and runs where no value was found but the
  passes fell back. 0.5.0 has it too.
- **Home over plain http, and a new token ([#530](https://github.com/dadcoachengineer/mcparr/issues/530)):**
  the Copy buttons now work where the browser gives a page no clipboard (plain http): a selected
  field and the browser's copy command, which says "Copied" only if it worked, and where neither
  works the text is selected with a line that says how to copy it. An app that accepts the
  connection and never answers reads "Didn't answer in time" and no longer "Can't be reached". A
  new bearer token is in force when the dialog shows it: it was refused for up to 2 seconds, and
  the token it replaced still worked for as long. Every save waits the same way, so a transport
  switched off, an allowed host or an instance changed is in force when the page says it is saved,
  and the answer says `applied: false` where it is not yet (a token made then says so, and that the
  old one still works). A copy the browser refuses selects the text for a copy by hand.
- **A stop waits for the answers of the calls it ended
  ([#552](https://github.com/dadcoachengineer/mcparr/issues/552)):** on a very busy machine a
  client could get an empty answer, because the server was let go a fixed 0.1 seconds after the
  call ended, and the call's entry in Activity or the writing of its answer could take longer. The
  server now goes on when each answer is written, for at most 2 seconds (3 more are for open
  requests, within the 7 of the whole stop), and the log line says how many answers were not
  written in time. A stop with no call running is as fast as before.
- **Small things ([#494](https://github.com/dadcoachengineer/mcparr/issues/494)):** a count of one
  reads "1 warning" and "1 more root folder", not "1 warnings"; the "Read the containers again"
  button ignores clicks while it reads, so quick clicks send one request; `tdarr_file` tries the
  next longest run of the name when the first matches too many files; `seerr_requests` says when a
  search that read every request was still cut by its limit; `stack_health` does not send you to a
  tool that is switched off; an instance that is switched off is called disabled in the error;
  the person-code sentence in tool descriptions is shorter; `npm_certificates` says that "unused"
  is no advice to delete one.
- **Why a download failed, and one title's downloads, in Sonarr, Radarr and Lidarr
  ([#531](https://github.com/dadcoachengineer/mcparr/issues/531)):** a history event of a failed or
  ignored download, or of a deleted file, gives `reason`, the app's own words ("Manually marked as
  failed", or the reason a file was deleted), masked and cut like any text from an app. Nothing
  else of the event's `data` is returned, since it can hold a download link with a key. The
  queues take `series_id`, `episode_id` and `season` (Sonarr), `movie_id` (Radarr) and
  `artist_id` and `album_id` (Lidarr), so an assistant no longer reads the whole list, up to
  70,000 characters. The app filters by series, movie or artist itself and `total` counts the
  rows kept; a filter it lacks is applied here, and with more than 500 rows queued the answer
  says it may have missed some. `sonarr_item` with `episodes` gives an episode with no file its
  queue state, error and `download` code, for one more read of that series' queue. The
  descriptions of `sonarr_missing`, `sonarr_item` and the queues lead from one to the next.
  A queue narrowed to one title says how many downloads the app can't match to a title, which
  such a list never holds, or that it could not read it. If the queue of an episode list can't be
  read, the episodes are given with a note, and several downloads of one episode give their
  number and the one with a problem. An indexer's name in a `reason` is hidden with the other
  tracker names, also one a text says without the " (Prowlarr)" that Prowlarr adds, and every
  read of queue or history rows declares them in one place. `sonarr_item`, `radarr_item` and
  `lidarr_item` say they have no play data. A health text that names an indexer shows it as the
  app wrote it. The queues are read on with `offset` and declare the arguments that narrow
  them, so a long one leads to every row of the first 500 once, and says where the others can be
  reached (`series_id`, `movie_id`, `artist_id`), since a queue can change between two pages. An
  episode list that is cut to fit names the episodes not shown that have a queued download with
  a problem.
  Old answers are as they were, plus these fields.
- **Every answer fits a client
  ([#532](https://github.com/dadcoachengineer/mcparr/issues/532)):** an answer of about 64 KB and
  more (`tracearr_history` at 100, `sonarr_queue`, the histories of both media servers) was too
  large for a client, which put it in a file that the assistant could not open. An answer is now
  at most 40,000 characters, measured on its text block and on its structured content (Claude Code
  takes 50,000 characters of text and 25,000 tokens; its documentation names no limit for the
  other clients; the tokens of Chinese, Japanese or Korean text were not measured). A list is cut
  from the end, for every tool in one place; `returned`, `truncated`, the totals and the counts in
  the first line stay those of the whole list. The text says how many are not shown and the one
  way the tool has to get at them: `offset`, a smaller `limit` where an app's cursor would lead
  past the cut (Tracearr), the arguments that really narrow it, or that the rest cannot be shown.
  A log keeps its newest lines. `stack_health` shortens each app's own warnings before it drops
  an instance, drops one with a problem only when more have a problem than fit, names every
  instance it does not show (`not_shown_well`, `not_shown_with_problem`), and takes `instance` and
  `kind` to read one, and says then that the others were not checked. The lines of a log, report or feed in one answer share 24 KiB, not 160 KiB
  or more. Nothing changes for an answer that fits.
- **Docker: choose the containers for logs with checkboxes (#503):** on the Instances page the
  option "Containers whose logs may be read" lists the containers by name, each with a checkbox,
  read from Docker with the request `docker_containers` already sends (no new permission on the
  socket proxy). A line says all containers on the host are listed, not only media services. They
  are in three groups with their counts: Checked, Media services (containers that run an app MCParr
  knows, found by image, Compose service and name, whole names only) and Other containers, folded
  when there are more than ten and open when a search finds some. A stopped container is marked.
  Nothing is checked in advance and there is no "select all". A checked container Docker no longer
  lists stays, marked *not found*, until it is unchecked. Where the names can't be read, a name can
  be typed. With Show advanced the JSON field stays. `config.yaml` is the same.
- **An answer that can't be read is no longer shown as an empty list
  ([#540](https://github.com/dadcoachengineer/mcparr/issues/540)):** when an app answered with JSON
  in another form (a list of rows that aren't objects, or an object where a list belongs), 23 tools
  showed no rows and no error, so "nothing queued" could mean "MCParr couldn't read it". They now
  say the answer is not in the expected shape, as `stack_health` has since #506. A row that is
  not an object, or lacks the key every row of that app has, is left out from among good ones, and
  the result begins with a line saying how many. A list the app sends empty is still empty.
  `qbittorrent_transfer`, `seerr_request_counts` and `tdarr_nodes` refuse an object that lacks what
  the app always sends. Item lookups by title, and the streamed library and torrent readers, follow
  the same rule, and `left_out` in the structured result says how many rows were left out. A test gives every tool of every kind these answers, so a new tool is held to
  it too.
- **A friendly name for an instance (#468):** an optional `friendly_name` on an instance (letters of
  any language, spaces and common signs, up to 60 characters, one line), the first field in the
  Instances form, where a new instance's name is offered from it (`Radarr UHD` gives
  `radarr-uhd`). Home, the Instances cards, Activity and its Instance filter show it first with the
  app and id (`Radarr · movies-uhd`) in gray beside it, and the health messages MCParr writes give
  it with the id in brackets. The form calls the name the Id. `stack_health` gives both, and the
  answer that asks which instance to read lists both (a quote or backslash in the name is escaped
  there), but a tool still takes the id only. Two instances can't share one, nor use another's
  name, and names that look alike (full width letters, another case, extra spaces) count as the
  same. Changing it changes nothing else. It has no `<` or `>`, and no invisible character, except
  the joiner inside an emoji such as a family. A stored password or key can't be saved in it, in
  any case or encoding the pages would hide: the form refuses it at the field, without repeating it
  or saying whose it is. A `config.yaml` edited by hand shows it hidden, and the form leaves the
  field empty with a sentence. A user name is hidden where it is part of a longer friendly name, and readable where it
  is the whole name, like an instance's name. An older MCParr refuses a `config.yaml` that has one
  (`docs/install.md`).
- **One code for a person in every app
  ([#534](https://github.com/dadcoachengineer/mcparr/issues/534)):** `person` (`pn-` and nine
  letters) in Seerr's requests, Tracearr's history and violations, Tautulli's activity and history,
  and the sessions and histories of Plex, Jellyfin and Emby is the same for the same person, made from
  their media server account id with the installation's secret, so "who asked for this, and did they
  watch it?" can be matched. No name, email or id is added, and the code shows where names are
  hidden. `plex_sessions` gives the server's owner none (Plex calls the owner 1), so the owner's
  requests match Tautulli's and Tracearr's plays and not Plex's sessions. Tracearr's streams have none
  (no user id), and its history says why when a code is null because its users could not be read. `tracearr_history`, `tracearr_violations` and `tracearr_watched` take `person` as a filter,
  and read Tracearr's `/users`.
- **Say what an answer doesn't cover
  ([#533](https://github.com/dadcoachengineer/mcparr/issues/533)):** `stack_health` says it covers
  reachability, version and health checks only; Recyclarr and qbit_manage say that their schedule is
  not known; `tracearr_history` says that a search by TMDB id leaves out unmatched plays and how to
  find them, and that it answers who played an artist.
- **The name of a device, hidden by default
  ([#535](https://github.com/dadcoachengineer/mcparr/issues/535)):** a device's name ("Living Room
  TV") is a kind of value of its own, `device_name`, which the Tools and Masking page lists for
  Plex, Jellyfin, Emby, Tautulli and Tracearr. It is in the new `device` field of their sessions
  (Plex, Jellyfin, Emby, Tautulli, Tracearr) and of the Tautulli and Tracearr histories; the
  Jellyfin and Emby activity log has no device field, so their histories have none. It is the name the player
  reports: what a person called the device or, if nobody did, its model or browser. The separate
  model, id and address fields are not returned. It is hidden unless you show it, for
  all apps or for one, and it often holds a person's name. Hidden, it reads `[REDACTED-DEVICE-1]`
  over HTTP, so two plays on one device can be told from plays on two (and Lookup finds it), and
  `[REDACTED]` over stdio. Only the `device` field is hidden: the same word in another field (a browser the app calls
  "Chrome", a title) stays readable. An existing
  `config.yaml` needs no change: without an entry, the name is hidden.
- **`item_id` for the history of Jellyfin and Emby
  ([#531](https://github.com/dadcoachengineer/mcparr/issues/531)):** `jellyfin_history` and
  `emby_history` can be asked for one item, by the id `jellyfin_item` or `emby_item` takes. The log
  has no such filter, so MCParr reads up to 10 pages of 200 entries (3 without `item_id`) and keeps
  that item's stops; `oldest_entry` and `scanned` say how far back it looked, and `next_offset`
  where to go on.
- **Why a download does not move, in one set of words
  ([#531](https://github.com/dadcoachengineer/mcparr/issues/531), part 1):** every job and torrent
  of SABnzbd, NZBGet, qBittorrent, Transmission and Deluge has `standing`, from one list shared by
  the five (`downloading`, `seeding`, `queued`, `waiting`, `stalled`, `paused`, `checking`,
  `repairing`, `unpacking`, `moving`, `failed`), beside the client's own `state`. `sabnzbd_queue`
  and `nzbget_queue` also give `not_moving_because` for the whole queue where the app states it:
  paused, paused for a time, quota used up, no free space, a speed limit under 10 KiB/s, no news
  server switched on, and for SABnzbd no server accepting a connection. SABnzbd asks for its news
  servers (one more read) only when jobs wait with no speed and nothing else explains it, and
  NZBGet reads its status once more. Empty means the app states no reason, not that the queue
  moves. `deluge_torrents` returns Deluge's own text for a torrent in Error, or for a tracker that
  says an error, as `error`, masked (a link with a key in it is hidden), and a path in it follows
  the owner's setting for Deluge, as Transmission's does. Transmission is asked for `isStalled`,
  Deluge for `message` and `tracker_status`.
  `sabnzbd_transfer` and `sabnzbd_queue` now say why they can count differently: `queued_jobs`
  does not count paused jobs or jobs being checked, and the queue's `total` counts every job.
- **Instances with the same login no longer hold each other up
  ([#515](https://github.com/dadcoachengineer/mcparr/issues/515)):** once an app has accepted a
  login, a later call to that app does not wait for a login to another app that shares the
  credential, since a ban belongs to one app. The acceptance is kept in memory for the credential
  and the app's address, and ends with a rejection, a changed credential or a restart. Until it is
  known, calls still wait their turn, so a wrong login is sent once. A call whose time runs out
  while it waits now ends as `waited` (`waited for another instance with the same login (<name>),
  which hasn't answered`), a new reason, and not as `timed out`. `stack_health` says the same
  for an app it did not get to ask. An accepted app keeps its login pause and a lease for itself.
  qBittorrent's login counts as accepted only with a session or its own word, not a proxy's page.
- **A held user name no longer hides MCParr's own words
  ([#517](https://github.com/dadcoachengineer/mcparr/issues/517)).** NZBGet's default login is
  `nzbget`, which hid the app's name and an instance of that name in `stack_health`, in the
  `instance` field and in the error for an unknown instance; they now read as they are, also over
  HTTP, while a user name in an app's own text is hidden as before. A password, key or cookie with
  the text of an instance's name still hides it, and the instance gets a health warning.
- **Whether anyone has played an item, on Jellyfin and Emby
  ([#520](https://github.com/dadcoachengineer/mcparr/issues/520)):** `jellyfin_item` and
  `emby_item` give `played_by_anyone` (yes, no, or null), `users_played`, `users_read`,
  `users_total` and a `played_note`. The mark belongs to a user, so the tool reads the item once
  for each user the server lists, at most 25, and names no one. It says no only if every user
  was read and none has the mark; a user whose read was refused, who cannot see the item, or
  whose answer has no mark counts as not read, never as not played. Emby can mark an item played
  with a count of 0, so the mark counts, not the number. A show, season, collection or album
  answers null with a note. The answer for a user list that cannot be read is null, and the item
  is still returned. `jellyfin_history` and `emby_history` take `offset` and give `next_offset`,
  to read further back in the log (a play can come twice if the log grew between two calls). `false` is about that item only: another copy of a film in another folder has its own mark. The users are read four at a time. Every tool that lists plays (`jellyfin_history`,
  `emby_history`, `tracearr_history`, `tracearr_watched`, `tautulli_history`)
  says in one sentence that a title missing there may still have been played. `plex_item`, `plex_recent`, `jellyfin_recent`, `emby_recent` and `stack_find` say they have no play data, the two Maintainerr lists say what they do not prove, and `radarr_item` and `sonarr_item` say they know nothing about plays. A list of the items nobody has played is not added: it would need every item's id and
  every user's played ids, which is far more than one bounded request.
- **Over HTTP, one held user name has one numbered marker in every app
  ([#514](https://github.com/dadcoachengineer/mcparr/issues/514)).** A user name that MCParr holds
  read `[REDACTED-USER-1]` in Tracearr but plain `[REDACTED]` in Jellyfin, Emby and any other app
  whose tool declared nothing for the call. Now every app gives it the same number, so two apps can
  be joined by person; a value that is also held as a password stays plain, and stdio is unchanged.
- **A Home page (#460):** the page after signing in says whether it is working (figures, what
  needs attention, each app with its version, answer time and state), how to connect an assistant
  (the address of `/mcp`, the bearer token and the commands to copy), the last day's calls and
  failures, what the assistant may see, and the version. The bearer token is made there, and
  General links to it. Making one opens a dialog that takes you to a connected assistant: the token
  once, a choice of client (Claude Code, Codex, Open WebUI and others) with its setup and the token,
  recommended instructions for the assistant's prompt, and a line when the first call comes in.
  Status is part of Home, and its old address opens Home. The token dialog asks before Back, a
  link, a reload or closing the tab ends it while the token is neither copied nor marked as saved,
  and says so if another session makes a newer token. The setup texts quote the address for a
  shell and for TOML, and Codex's has two blocks (the `export` line, the config file). Open WebUI's
  steps follow its current documentation.
  Home never says "fine" for what it does not know: an app that has not answered this run is
  shown as checking (with its old result marked as old), and after the last try as not having
  answered in time; the Warnings figure says "Checking" until every app and MCParr's own status
  are in.
- **Instances shows each app's state (#462):** cards are sorted by name (`radarr2` before
  `radarr10`), lower, with a neutral icon, the app's proper name, its state in words and its
  version, and a search box from 12 instances on. Home and Instances read one kept answer
  (`GET /api/v1/states`, 60 seconds, sent only when someone asks), and a login an app rejected is
  not sent again. What the apps say about themselves (#467) is in the same answer, read by the
  function `stack_health` uses, and listed on Home under Needs attention, three for each app and
  then one line for the rest. The Warnings figure counts what the apps report, errors and warnings apart, and an app that works but reports problems says how many beside Working.
- **Polish (#463):** every page names an app as the picker does, from one list; running text is
  limited to 80 characters; times say how long ago with the exact time on hover; empty pages say
  what to do first; a page with unsaved changes asks before it is left; a name MCParr refuses is
  explained in words, with the nearest allowed name offered.
- **`stack_health` no longer calls an answer that isn't the app's `ok`
  ([#506](https://github.com/dadcoachengineer/mcparr/issues/506)):** Sonarr, Radarr, Prowlarr and
  Lidarr said `ok` for any JSON, such as a list, and qBittorrent for any text, so a page of another
  service at the address passed. The status check of every kind now needs a key the app always
  sends (its version, or the one its tools read), or, for qBittorrent and Maintainerr, a version
  that starts with a digit. Anything else is `error`, "the answer is not in the expected shape"
  as the app's own tools say, and asks whether the address is right or a login page or proxy is in
  front of the app. An entry of the health list that is not one of the app's checks is no warning
  any more. Before, `{}` also passed for autobrr, Bazarr, Calibre-Web, Docker, Emby, FlareSolverr,
  Jellyfin, MouseHole, ReadMeABook, SABnzbd, Seerr, Shelfmark and Tdarr.
- **A name from one answer works in the next tool
  ([#505](https://github.com/dadcoachengineer/mcparr/issues/505)):** `Tom & Jerry` came back as
  `Tom &amp; Jerry`, and `stack_find`, `radarr_item` and the other tools found nothing when it was
  handed to them. For every tool, in each argument that is free text, whole fence marks are now
  removed and `&amp;`, `&lt;` and `&gt;` undone once, where the arguments are validated. An argument
  with a fixed set of values is left as it came, one with a pattern only if the pattern takes both
  forms, and lengths are checked on the result. Activity still shows the argument as the client
  sent it. Not undone: a text cut to length keeps its `…[truncated]` marker, removed characters and
  line breaks stay as the fence made them, and a masked word such as `[REDACTED-HOST-1]` stays. If
  you type `&amp;` and mean those five characters, a search now looks for `&`; type `&amp;amp;`.
  A fence is read only up to the first `<`, which the fence escapes, so a text of unclosed marks costs
  time in proportion to its length; a value over 16,384 characters is left as it came. A whole fence is
  removed even where the argument's pattern refuses its marks, such as a container's name, and the
  result is then checked as if typed.
- **A code for each download, the same in every app
  ([#498](https://github.com/dadcoachengineer/mcparr/issues/498), part 1):** the queue and the
  history of Sonarr, Radarr and Lidarr, the torrents of qBittorrent, Transmission and Deluge, and
  the queue and history of SABnzbd and NZBGet have a `download` field: `dl-` and nine letters and
  digits, made from the download's id (a torrent's hash in either case, SABnzbd's job id, NZBGet's
  `drone` parameter) with a key derived from the installation's secret. The same download has the
  same code in every app, so an assistant that sees a stuck episode in `sonarr_queue` finds it in
  the client by an equal field, and the clients, SABnzbd and NZBGet take `download` as an argument.
  A torrent's hash is never returned, nor is SABnzbd's job id (`sabnzbd_queue` and `sabnzbd_history` have no `id`; a job without a code is told from another of its name by its place in the list), and a title that holds an id shows the code in its place. An
  id under 16 characters (an NZBGet job no arr added, which has only its NZB id, or an NzbVortex job
  with only its number) gets `null` and is not hidden in a title, since a short id could match
  another download. Without the secret, nobody can check a hash against a code, and another
  installation gives other codes. The queue and the history also give `series_id` and `episode_id`
  (Sonarr) and `movie_id` (Radarr). Transmission is asked for one more field, `hashString`. NZBGet
  reads only the `drone` parameter. A search of a client's list by `download` reads the whole list
  as a stream, so qBittorrent's `total` is the number of torrents that have the code; SABnzbd's
  search reads 500 jobs at a time, newest first, ends with the page that holds the job, and refuses
  one not among the first 10,000. Answers have the new fields and no other change.
- **`stack_find` follows a title from app to app (#498):** each match gives `tmdb_id`, `tvdb_id` and
  `imdb_id`, null where the app stores none (an Emby item may have none), and a book gives `asin`.
  They come from Sonarr's and Radarr's libraries, Plex's `Guid` list, which its title and album
  requests now ask for with `includeGuids=1`, Jellyfin's and Emby's `ProviderIds`, which their title
  search now names in `fields`, ReadMeABook's stored requests and OpenAudible's library file. An id
  that doesn't have its form (a number, `tt` and digits, ten capital letters and digits) is left
  out. No request is added and none goes to a metadata provider. `sonarr_item` also gives
  `tmdb_id`. An artist in Lidarr gives its `musicbrainz_id`. TMDB and TVDB number movies and shows
  separately, so an equal number means the same title only among movies or among shows.
- **NZBGet, read-only:** `nzbget_queue`, `nzbget_history`, `nzbget_transfer`, `nzbget_messages` and
  `nzbget_categories`, through its JSON-RPC API with HTTP Basic authentication. Every request is one
  `POST /jsonrpc` whose whole body is pinned, so none can reach `config`, which gives the news
  servers' passwords to the control user. The history, which NZBGet does not page, is read as it
  arrives and only the page is kept.
- **Follow a title from the arrs to Tdarr by its file name
  ([#498](https://github.com/dadcoachengineer/mcparr/issues/498), part 2):** `sonarr_item` with
  `episodes` true lists the episodes of one season (the newest unless `season` is given), a page at
  a time (`offset`, `limit`): each episode's id, number, title, air date, monitored flag, whether
  the file is there, its file name, size and quality, and TVDB id. `radarr_item` gives the movie's
  file name, size and quality. Only the name is returned, the last part of the stored path, never a
  folder, and it is masked as any name. `tdarr_file` takes `file_name` in place of `file_path`: it
  searches Tdarr's stored files by the name (one `POST /api/v2/search-db`, the size bounds pinned),
  also finds a file whose ending a transcode changed (`.avi` to `.mkv`) and says so (`matched_by`),
  and where several files have the name it lists them, with library and footprint id, and picks
  none. The new request is `GET /api/v3/episode` with `includeEpisodeFile=true`, which reads stored
  rows only (Sonarr's source is cited in `docs/services.md`). Answers without the new arguments are
  as before, plus the new fields.
- **Follow a title from Tracearr or Seerr to the media server
  ([#498](https://github.com/dadcoachengineer/mcparr/issues/498), part 3):** `tracearr_history`,
  `tracearr_streams` and `seerr_requests` give the media server's own id of the title (a Plex rating
  key, or a Jellyfin or Emby item id), and `plex_item`, `jellyfin_item` or `emby_item` takes it as it
  is: `plex_item` and `plex_collection` now accept a rating key as a number or as text. Tracearr's
  tools also give `server_id`, the same as `tracearr_status`, and `tracearr_history` can be asked for
  one item by `rating_key` and `server_id`, which finds a play Tracearr could not match to a title.
  `seerr_requests` can be asked for one title by `tmdb_id`; Seerr cannot filter by it, so MCParr
  searches the newest 250 requests and says how many it searched. Fields added; none removed.
- **SABnzbd:** its queue, history, speed, pause and why, free space, quota, news servers' traffic
  and connections, warnings and categories, read-only. SABnzbd has no key that only reads, so MCParr
  sends only these reads with the API key in the request body, and no link, key or password of a
  job or server is shown.
- **A stop tells the client what it cut off
  ([#491](https://github.com/dadcoachengineer/mcparr/issues/491),
  [#492](https://github.com/dadcoachengineer/mcparr/issues/492),
  [#493](https://github.com/dadcoachengineer/mcparr/issues/493)):** a tool call still running when
  MCParr stops is ended with an error result, which Activity records with the new reason `stopped`,
  and the log line names the tool. A request cut off before it was answered gets HTTP 503 with
  `Connection: close`, not 500. A `mcparr --stdio` process now answers every request it read before
  its input closed, for up to 3 seconds, where it used to drop all but the first few; what is still
  open then is cut off, with one log line that says how many.
- **`qbittorrent_categories` and `qbittorrent_torrents` say how far torrents are from their goal
  (#453):** `qbittorrent_categories` keeps its names and adds, for all torrents and for each
  category ("no category" its own entry), how many torrents there are and their size in bytes,
  split into goal reached, not reached yet, no goal and still downloading (plus not checked, for a
  torrent that is checking, moving or in error), and how many share files. Sizes are an upper
  bound, and the answer says so: hard-linked and cross-seeded files count each time, and
  snapshots or a recycle bin keep space. `qbittorrent_torrents` gives each torrent a `goal`: its
  ratio, seeding time and inactive time limits (no limit told from not known), the share of the
  goal reached, and the nearest limit. `past_goal` shows only torrents past their goal. A torrent
  that qbit_manage holds at no limit has no goal in qBittorrent and counts as that. Everything
  comes from `torrents/info`, which was already read: no request was added, and nothing changes,
  stops or removes a torrent. `docs/services.md` has the facts read from qBittorrent's source.
  A goal is called reached only where qBittorrent itself would act: a torrent never active (its
  `last_activity` is its added time), a time past a year on 4.x, a ratio of -1 and an inactive
  time with no `Date` header to measure from are left unmeasured, each with its reason. A goal is
  only the limits set in qBittorrent, not a tracker's own rules, and reaching it may only stop the
  torrent: the torrents past their goal are split by what qBittorrent 5.x does there. A torrent
  with no size is counted and flagged. The `Date` is trusted only within 2 minutes of MCParr's clock (a proxy writes its own), and a mode of `Default` still gives an answer where it cannot matter. `qbittorrent_categories` reads the list as it arrives, so
  a library over 16 MiB (about 9,000 torrents) is counted, and past 128 MiB it gives the names and
  says the sizes were not read.
- **Lidarr** (read-only): `lidarr_status`, `lidarr_storage`, `lidarr_queue` (downloads Lidarr
  cannot match to an artist are listed, marked `unknown`, with `known_total` and `unknown_total`),
  `lidarr_history` (`since`, an event and `artist_id` narrow it, read on with `offset`; at most
  250 events a page, and none of a deleted artist or album),
  `lidarr_missing` (read on with `offset`; `artist_id` or `name` keep one artist's albums),
  `lidarr_calendar` and `lidarr_item`, Lidarr's own warnings in `stack_health`, and artists in
  `stack_find`. They are named and work as Sonarr's and Radarr's do. With Lidarr that makes 30
  apps and 103 tools.
- **A Tracearr API key is hidden by its prefix.** A key that starts `trr_pub_` and has 20 or more
  letters, digits, `_` or `-` after it is hidden, as is the front of one a cut text ends in. Of
  20,000 made-up keys of 43 characters, 233 showed in part before and none now. Only that prefix
  is read this way: other apps' keys are hidden only by the shapes above.
- **A tracker's passkey in the path of a download link is hidden**
  ([#444](https://github.com/dadcoachengineer/mcparr/issues/444)). In autobrr's errors, the path of
  every link is now `[REDACTED]` (a push to qBittorrent no longer shows `/api/v2/torrents/add`). In
  other text, such as an app's log, a run of 16 or more letters and digits in the path, query or
  fragment of a link with `download`, `torrent`, `rss`, `dl` or `nzb` in it is hidden unless it
  reads as words, a title or a number. The link may have no scheme, may be percent-encoded,
  JSON-escaped or nested in another link, and may be cut. A key of mixed capitals and digits shows
  in fewer than 1 in 2,000 cases, one of small letters alone in 4 in 100 at 16 characters. Not
  recognized: a key under 16 characters, one written in pieces joined by a dot, `-`, `_`, `&` or
  `%`, one made of short capitalized chunks, and a link broken over two lines. The rates for each
  kind of key and the rest are in `docs/web-interface.md`.
- **A login in the path of a link is hidden**
  ([#476](https://github.com/dadcoachengineer/mcparr/issues/476)). IPTV providers put the user name
  and password in the path of a stream link (`/live/USER/PASSWORD/12345.ts`, also `movie`, `series`
  and `/timeshift/USER/PASSWORD/60/START/1.ts`). Both now read `[REDACTED]` in a link with a host,
  with or without a scheme, and in a request line (`GET /live/U/P/1.ts`). What follows the number
  never matters (`1.m3u8|Referer=http://a.example/`). In a query, a user name beside a password,
  key, token or secret, or beside a `p` (`?u=U&p=P`), is hidden too
  (`get.php?username=...&password=...`). Not recognized: a path with no word in front
  (`/USER/PASSWORD/12345` looks like `/user/repo/123`) and a user name with no secret beside it.
  Lines with no login also change when they have the shape, such as a camera's
  `https://host/live/1/2/3.ts` and `https://host/hls/live/123/segment/45.ts`. A container that works
  with such links, such as an M3U proxy, should stay out of the list for `docker_logs`.
- **Deluge:** `deluge_transfer`, `deluge_torrents` and `deluge_categories`, read-only, through the Web UI's JSON-RPC (Deluge 2.0 to 2.2). The password gives an administrator's session, so only MCParr's request list keeps it to reads. MCParr asks first whether the Web UI has a daemon and never connects one.
- **`sonarr_queue` and `radarr_queue` list downloads the app doesn't recognize
  ([#411](https://github.com/dadcoachengineer/mcparr/issues/411)):** a download added to the client
  by hand, or a release the app could not match to a series or movie, used to be left out, and the
  tool said `0 of 0 queued`. Each now shows with `unknown` true and the app's own messages, and the
  result has `known_total` and `unknown_total`, so a count says how many rows are which (a season pack
  is a row for each episode). The tools ask the app with `includeUnknownSeriesItems=true` (Sonarr) or
  `includeUnknownMovieItems=true` (Radarr), which only stop the app dropping those entries from its
  in-memory queue, and read up to 500 rows in one request: the counts are of those rows, and are null
  when more are queued.
- **Paging and filters for the arrs' history and missing lists
  ([#362](https://github.com/dadcoachengineer/mcparr/issues/362) item 4):** `sonarr_missing` and
  `radarr_missing` take `offset` to read the next page (the result has `total`, so a client knows when
  to stop), and `series_id` or `movie_id` and `title` to keep one series' or movie's entries (the apps
  have no such filter on that route, so MCParr reads every page, up to 10,000 records, and filters).
  `sonarr_history` and `radarr_history` take `offset`, `since` (an ISO date or time) and
  `series_id` or `movie_id`: one page of the app's paged history, newest first, with older rows
  dropped. With `since`, `total` is exact when the page held a row on or after it and reached an
  older row or the end, and null otherwise (also for a page past every match). An app too old to filter by id (Radarr before 5.2) is named. A call without the new
  arguments gives the answer it gave.
- **`sonarr_storage` and `radarr_storage`: how full is the disk
  ([#362](https://github.com/dadcoachengineer/mcparr/issues/362) item 1):** percent used, used, free
  and size of each disk the app sees (mounts of one file system are one disk), and each root folder's state, from the app's
  `/api/v3/diskspace` and `/api/v3/rootfolder`: no mount is added to MCParr's container. They are
  tools of their own, and not a part of the status tools, so a status call stays a health check and
  the root folders' listing is read only when asked for. The figures are what the app sees for its
  folders' disk, also over a network share, and say nothing of snapshots or a recycle bin behind
  it. Paths follow the file path setting, and each disk has a number so two can be told apart when
  paths are hidden. Sonarr lists fixed drives only, so a network share has no size in
  `sonarr_storage` (its root folder's free space is shown, and Radarr's tool may have the size);
  Radarr lists network drives too. The first line gives each root folder's own free space,
  lowest first (three at most, the rest counted), after any folder that is not accessible or
  reports none; a disk's size and percent are added only when the disk's path and free space
  (within 0.1 percent) both match the folder's, else its size is not known.
  The tools count goes up by two.
- **The Docker tools** ([#477](https://github.com/dadcoachengineer/mcparr/issues/477)):
  `docker_logs` leaves blank lines out, says how many, and makes up the count with older lines in
  at most one more request (up to 2,000 lines read). New arguments: `since`, a duration such as
  `2h` or a time with its zone, and `contains`, a plain-text search of the lines read in the text
  as it is shown, so a hidden value can't be found, whole or in pieces. It says how many lines were
  searched. With `since` the first line says how far back the answer looked where older lines
  were left out. `docker_containers` shows each published port once (IPv4 and IPv6 were two
  entries), with `scope` (`all`, `specific` or `loopback`) and no address, and adds `health`
  (`none`, `starting`, `healthy`, `unhealthy`). The restart count stays in `docker_container`.
- **`npm_certificates` says whether a certificate is still used
  ([#478](https://github.com/dadcoachengineer/mcparr/issues/478)):** each one now has how many
  proxy hosts, redirection hosts, 404 hosts and streams use it, how many of those are switched off
  (they still use it), and `usage`: `used`, `unused` or `unknown`. `unknown` is what an older Nginx
  Proxy Manager gives for a kind of host it can't list (redirection and 404 hosts from v2.12.3,
  streams from v2.13.0), so a certificate is never called unused for want of an answer.
  `only_unused` keeps the unused ones, and the answer totals the unused and the unknown. It
  can't see a custom config that names a certificate's files. The tool asks for the host lists
  with the certificates (one request, or up to three against an older NPM, which answers HTTP 500
  to a list it doesn't know), reads each certificate as it arrives and keeps only the counts. The
  account needs nothing beyond View on certificates.
- **`npm_proxy_hosts` says whether a host's custom config holds access rules:**
  `config_access_rules` and `location_access_rules` (custom locations have a config of their own)
  are `rules`, `no_rules` or `unknown`. It looks for `allow`, `deny`, `auth_basic`, `auth_request`
  and `satisfy` as nginx reads them (comments, quotes, blocks and line breaks; `allow all` and
  `auth_basic off` are no rules) and says `unknown` for an `include`, Lua, a `return` of a 4xx or
  of a variable, or text it can't read. A hint that rules exist, never who can reach the host. No
  part of the config is returned.
- **Apps that work but are not set up completely say so
  ([#479](https://github.com/dadcoachengineer/mcparr/issues/479)):**
  - `threadfin_status` has `address_check`. Threadfin keeps the host of each request and writes it
    into its stream, guide and image addresses at its next rebuild, unless its own domain setting
    is set. `differs` means the address in its answer is not the one MCParr asked at, so the
    setting is set or a proxy sends its own `Host` (MCParr cannot tell which). `same` means MCParr
    cannot tell whether the setting is set, and recommends it. The address is never returned, and
    no request is added.
  - `threadfin_status` has `plex_channels_left`, how many more channels Plex can be given up to
    the 480 Threadfin warns above, from the count that fits the guide source, and two findings,
    `plex_limit_passed` and `plex_limit_close` (under 5 percent left). Both come after every
    earlier finding, and matter only if the media server is Plex.
  - `stack_health` has `incomplete` for an instance that works but whose tool cannot be used until
    an option is filled in: Calibre-Web's `ingest_folder` for `calibreweb_ingest`, Docker's
    `log_containers` for `docker_logs`. The state and the app's own warnings do not change, and a
    tool that is switched off is not listed. `setup_gaps` gives the same list from the
    configuration alone, with no request. Home lists each such tool last in "Needs attention", with
    the label "Setup" and a link to the instance, and the Instances page shows it on the app's card;
    it is no error and no warning of the app, so the Warnings figure does not count it, the app
    stays "Working", and the first line of `stack_health` does not count it either.
  - The install and web interface docs say that Claude Desktop took up a newly switched-on tool
    only after a restart.
- **MCParr stops within Docker's 10 seconds
  ([#449](https://github.com/dadcoachengineer/mcparr/issues/449)):** a client that sent the head of
  a request to `/mcp` and then nothing kept MCParr running after `docker stop`, until Docker
  killed it. Now an open request is cut off 3 seconds after the signal, a request to `/mcp` whose
  body has not arrived 30 seconds after it began is answered with 408, and a stop that is still not
  done after 7 seconds ends the process. When a stop cuts something off, the log says so in one
  line. The log export saves its place also for a batch a stop cut short.
- **Tools and Masking on one page, with a drawer for each app (#461, #463):** the Tools page and
  Settings, Masking are now one page. Each app is a drawer that closes to one row (its tools that
  are on, and what it shows beyond the defaults) and opens to its tools and its kinds of value, with
  a search, filters, Open all and Close all, a count of unsaved changes and a question before you
  leave.
  One Save writes both the `tools` and `masking` sections of `config.yaml`, or neither
  (`PUT /api/v1/apps`; the two older routes still work). Masked and Shown are two buttons, a tool
  that reads a file says so instead of "0 requests", and the label "own setting" is gone. `#/tools`
  and `#/settings/masking` lead to the new page.
- **New app: Jellyfin.** Eight read-only tools: `jellyfin_libraries`, `jellyfin_recent`,
  `jellyfin_item`, `jellyfin_collections`, `jellyfin_collection`, `jellyfin_sessions`,
  `jellyfin_history` and `jellyfin_tasks`, and Jellyfin joins `stack_find`. Jellyfin's API key has
  no scope, so it acts as an administrator; MCParr's request list is what keeps every call a read.
  `docs/services.md` says which Jellyfin versions were read (10.8 to 10.11 and 12) and what differs
  between them.
- **New app: Emby.** The same eight tools, named `emby_*`, and Emby joins `stack_find`. Emby's source
  is closed, so `docs/services.md` lists what was read in its public documentation and what could
  not be confirmed. With Jellyfin that makes 27 apps and 90 tools.
- **`tdarr_failed` and `tdarr_job` say why a job failed (#442, #362 item 3):** a transcode with an
  encoder that ffmpeg doesn't have gave `Transcoding error encountered. Check sections above.`,
  and a health check of a damaged file gave `Error encountered when processing "<file>"`. Now
  `tdarr_failed` gives the reason Tdarr keeps in the file's row (`transcodeErrorReason`,
  `healthCheckErrorReason`; Tdarr 3.10.00 and later) when it has one and the job did not succeed
  or get cancelled, with no request for the report. Else, and in `tdarr_job`, the error is the
  last line of the report that names the reason: `Unknown encoder 'no_such_encoder'`, or `error
  while decoding MB 17 16`. A line that only points elsewhere, names the file, or is one of
  ffmpeg's or HandBrake's closing statistics (`0 frames decoded; 0 decode errors`) counts only
  when no better line stands above it, and a clause that is a count of nothing (`0 errors`,
  `errors=0`, `no errors`) is no error. A line gives way only when it is recognized whole, so
  `Process exited with code 0 but failed to write output` stays a cause. A row's reason that only
  points elsewhere gives way to a better line of the report. The reason is masked, and its paths
  cut to a file's name, like any report line.
  ffmpeg's `Unknown encoder`, `Unknown decoder`, `Unknown filter` and `Unrecognized option` now
  count as naming a reason; a line that says only `failure` yields to a line above it that says
  `error` or `failed`. `tdarr_job` also gives a `detail`: the codec's own line above the error,
  without its address, as `[eac3] error decoding the audio block`. The tool descriptions,
  `docs/PRD.md` and `docs/services.md` no longer say Tdarr stores no error message.
  `tdarr_missing_video`'s summary said `0 files judged (1 now)` when the one file it looked at
  could not be judged: it now says `0 suspects of 0 files judged in all, 1 not judged; this call
  looked at 1 file`.
- **`stack_health` says what an app reports about itself
  ([#450](https://github.com/dadcoachengineer/mcparr/issues/450)):** it said `ok` for an app that
  answered, also when Radarr, say, had a health warning. For Sonarr, Radarr, Prowlarr and Bazarr it
  now adds how many warnings and errors the app reports, the first five shortened, and the tool
  that shows all of them, and its first line no longer reads as if all were well. `state` still
  means whether MCParr can read the app. Each such app gets one more request, for the results of
  its last health checks, at the same time as its status request; the Test button sends no more
  than before. An app whose list can't be read keeps its state, and the answer says its warnings
  were not read and counts it as not fully checked, not as healthy. The warnings' text is masked as
  the defaults mask it and also where the app's own setting hides more, and never shows more than
  either. The list has 3 seconds once the status request has answered.
- **What MCParr tells an assistant when it connects now points to the right tool:** for "is
  everything fine?" or "why is this red?" it says to start with `stack_health` (when listed) and use
  the tools it names, says what `stack_find` is for, what `[REDACTED]` and its numbered forms mean
  and where a number is looked up, and that a tool that isn't listed is switched off or its app
  isn't set up. The first 512 characters hold the read-only rule, the fence and `stack_health`.
- **The status tools of Sonarr, Radarr, Prowlarr and Bazarr, and the last-run tools of qbit_manage,
  Kometa and Recyclarr, are worded for the questions an assistant gets** ("is it healthy?", "why is
  it red?", "did the nightly job run?"): descriptions only.
- **`kuma_status` says what a down push monitor means
  ([#452](https://github.com/dadcoachengineer/mcparr/issues/452)):** its job either reported a
  problem or stopped reporting, and Uptime Kuma's metrics can't tell which. The tool's description
  says so, and so does the answer once when a push monitor is down, with a pointer to the apps' own
  tools, which hold the cause. A group is down because a monitor in it is.
- **Activity says why a call failed (#421):** a failed call is recorded with one word beside its
  outcome, from a fixed list of MCParr's own (`unreachable`, `timed out`, `refused`, `not found`,
  `unknown instance`, `not confirmed`, `bad arguments`, `too large`, `switched off`,
  `unexpected answer`, `app error`, `unreadable`, `internal`), chosen from the kind of failure and
  never from an app's text. It is on the Activity page and its filters, in `GET /api/v1/activity`
  (`reason`) and in the log export (`reason`, only for a failed call). A Test from the Instances
  page logs the same word. Release 0.6.0 adds a column to the activity table when it opens the
  database, as 0.5.0 did, so 0.5.0 still starts on it, and rows made before have none.
- **`docker_containers` and `docker_container` show an image's version
  ([#410](https://github.com/dadcoachengineer/mcparr/issues/410)):** a tag of four numbers, as in
  `emby/embyserver:4.10.3.0`, read `[REDACTED-IP]`, so the answer no longer said which version runs.
  The tag, after the last `:` of the image's name and after its last `/`, is no longer read as an
  address. A registry named by its address (`192.0.2.10:5000/app:1.2`) is still hidden, also with
  a four-number tag behind it, and so are a value MCParr holds and an address in any other field. An address written as a
  tag (`x:192.0.2.10`) can't be told from a version and is shown.
- **Tracearr** ([#391](https://github.com/dadcoachengineer/mcparr/issues/391)): a read-only app with
  five tools (status, streams, history, watched and violations). MCParr sends it GET requests under
  `/api/v2/public/` only, never its v1 API, whose key can also stop a stream. A violation gives each
  condition as the test it was (what was measured, how it was compared, the limit) and never shows
  the address, the error text of an action or the evidence. The watched and history tools say what
  Tracearr leaves out of their lists.
- **Transmission:** three new tools, `transmission_transfer`, `transmission_torrents` and
  `transmission_categories`, read-only. A torrent has the fields qBittorrent's has: all its labels
  as the category, Transmission's own word for its state, ratio, size, times, the tracker's host
  and, when Transmission reports one, its error. Only `session-get`, `session-stats`,
  `torrent-get` and `free-space` are ever sent, each with its whole body fixed, and
  `free-space` asks only for the download folder that `session-get` named in the same call.
  No hash, magnet link or tracker URL is returned, and no folder but in a torrent's error text,
  which the Masking page's `file_path` setting hides. A wrong user name or password is sent once
  and never again until it changes.
- **autobrr's errors show the release's name**
  ([#443](https://github.com/dadcoachengineer/mcparr/issues/443)). The error of a failed push
  repeats the release's name, and the first part of a name with no file extension read
  `[REDACTED-HOST]`. The name is now shown as the answer's `name` field shows it, also with spaces
  or signs such as `+`, `&`, `'` or `[`. A value MCParr stores, a host or key beside the name, and a
  name that is a host name from end to end (`Some.Show.WEB`) stay hidden. A host written inside a
  longer name MCParr does not store (`Show.irc.example.net.1080p`) is shown. Over HTTP the host of a
  link in autobrr's errors reads `[REDACTED-HOST-1]` with a number, and so does the same host
  written bare in the same text.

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

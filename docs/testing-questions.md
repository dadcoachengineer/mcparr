# Testing real questions

The tools these questions use only read. MCParr's main value is correlation: an answer from one app that
leads to the right call to another. `tests/scenarios/` tests that with a made-up stack, so a
change that breaks a join, or a question an assistant used to answer well, fails a test before a
person notices (issue #490). It makes no network call and needs no running app.

What is in it:

- `world.py`: one made-up world as plain data (seven titles, four people, downloads in different
  states, two disks, six containers, monitors, one nightly job) with times fixed to one `NOW`. A
  *situation* is a small function that changes the world, such as `episode_stuck` or
  `media_disk_full`.
- `apps.py` and `apps_*.py`: for each app kind in the world, a function from the world to the
  answers the real app gives. The real `McpService` is called through the MCP client over an httpx
  mock transport that tells the apps apart by host. `NOT_IN_THE_WORLD` lists the kinds that are not
  in the world yet, each with a reason. A test fails for a kind that is in neither place.
- `links.py` and `test_links.py`: the table below, proved on the world in both directions.
- `questions.py` and `test_questions.py`: the catalog of real questions.
- `test_stress.py`: every tool the service offers, at the limits of its own schema, in pages, at
  once, and against apps that misbehave. No tool is listed by hand. A tool of an app that fails
  (500, 401, 404, a refusal, a timeout, HTML, half a body) must refuse by name.
- `filters.py` and `test_filters.py`: the rule for every argument that filters. The filtered answer
  is a true part of the whole answer and holds only entries that fit. An argument the rule cannot
  judge is in `UNJUDGED` with the reason, and a test fails for an argument in neither table.
- `test_states.py`: each torrent client shows each state the world gives it, in its own words.
- `test_ids.py`: an id from one answer is taken back by another tool in every form (text, number,
  case), or refused with the argument named.
- `test_played.py`: what MCParr does not know about plays (#520). A mark a user set is never read
  as not played, a user who could not be read makes the answer "not known", a second copy has a
  mark of its own, and every tool that lists titles says in its description what it does not know.
  The question `delete-unwatched` walks the same case.
- `conftest.py`: the whole-stack survey is read once for the run (under `-n`, by the first worker,
  into a file the others read), because it is the longest read of the folder.
- `test_values.py` and `test_usenet_history.py`: values a wrong reading can be told from (a search
  time, a proxy host that is off, what NZBGet's status of a finished job means). Bazarr and
  Maintainerr are in the world, with the questions `has-subtitles` and `leaving-soon-watched`.
- `test_standing.py` and `test_states.py`: why a whole download client does not move (#541). Each
  case gives SABnzbd or NZBGet one trouble (no news server, blocked servers, a full disk, a disk
  that could not be read, a pause with and without a timer, a failed read) and expects exactly the
  reasons MCParr names, no more and no fewer. The same shared `standing` word is read for every
  state of every torrent client. The question `nothing-downloads` walks the case.
- `test_people.py`: one person, one code, in every app (#543), a device's name hidden until the
  owner shows it (#542) and an instance's own name (#529). The questions `who-asked-did-they-watch`
  and `which-radarr-is-4k` walk the main cases. The harness now runs with the masking defaults a
  real install has, so a name that is hidden by default is hidden here too.
- The question `release-to-converted-file` follows one film (Copper Tide, `traced_title`) from
  Radarr's grab through autobrr, qBittorrent and Radarr's import (`.mp4`) to Tdarr's file (`.mkv`)
  and the job that converted it.
- Answers that fit (#545): the questions `radarr-all-right` (`stack_health` for one kind says it
  checked only that kind and how many others it did not), `list-every-torrent` (a list of 152 is
  cut, the answer names the offset to read on, and following it gives each torrent once) and
  `log-newest-lines` (a cut log drops its oldest lines, never its newest).
- Downloads that failed and a show that is stuck (#546): the questions `why-did-my-download-fail`
  (the history gives the app's own reason for each failed grab, and only failures) and
  `where-is-this-show-stuck` (one series' queue holds the blocked episode and not the download that
  Sonarr cannot match, which the answer counts and says is not listed). `test_arr_ids.py` takes
  the series, episode and movie ids from one answer into the next call.
- `test_clock.py`: one frozen clock for the whole world (`harness.world_clock`). The survey gives
  the same answers a year later and in another time zone. A new kind that reads the real clock
  fails there.
- The library lists (#536): the questions `what-is-in-4k` and `what-takes-the-most-space` (Radarr's
  whole library, filtered and sorted in MCParr, with the total of the whole filter), `added-last-month`
  (Jellyfin's date filter, which the server lacks) and `movies-nobody-watched` (a user who could not
  be read means no item is called played by nobody; another copy's mark is said as that copy's).
- `scripts/ask_questions.py`: ask the same questions by hand, with any MCP client.

Run it with `uv run pytest tests/scenarios`.

## The links between apps

Each row is a step a title, a person or a download takes between two apps, and how the two answers
join. **id** means a value both answers hold, equal for the right thing and different for the
others. **name** means only a title, release or user name joins them, which breaks on a spelling
or an escape (`&` comes back as `&amp;`). **none** means nothing in the answers joins them. Times,
sizes and states never count. The last column is the smallest change that would make a weak join
an id. The table is written by `links.py`, and a test fails if this copy is not the same.

<!-- links:begin (written from tests/scenarios/links.py: a test keeps it in step) -->

| Step | From | To | Join | What joins them | The smallest addition |
| --- | --- | --- | --- | --- | --- |
| request to library | `seerr_requests: tmdb_id, tvdb_id, rating_key, jellyfin_media_id, title` | `radarr_item (hd): tmdb_id, imdb_id, title` | **id** | tmdb_id | none needed |
| find to library | `stack_find: id, tmdb_id, tvdb_id, imdb_id, title` | `radarr_item (hd): tmdb_id, imdb_id, title` | **id** | tmdb_id and imdb_id of the movie, and the Radarr id | none needed |
| find to library | `stack_find: id, tmdb_id, tvdb_id, imdb_id, title` | `sonarr_item: tvdb_id, imdb_id, title, file_name` | **id** | tvdb_id, imdb_id and the Sonarr id of the series | none needed |
| find to library | `stack_find: id, tmdb_id, tvdb_id, imdb_id, title` | `plex_item: external_ids, title, show` | **id**: glass, hard, lantern, unseen; **name**: paper | the Plex rating key is the id of the match; for a show it is the show's key, and plex_item is asked for an episode, which has a key of its own | return the show's key (grandparent_rating_key) in plex_item for an episode |
| library to cleanup | `maintainerr_pending: tmdb_id` | `radarr_item (hd): tmdb_id, imdb_id, title` | **id** | tmdb_id | none needed |
| library to subtitles | `bazarr_wanted (movies): title` | `radarr_item (hd): tmdb_id, imdb_id, title` | **name** | movie title: Bazarr gives no id of Radarr's | return the Radarr movie id (and Sonarr's series and episode ids) in bazarr_wanted and bazarr_history |
| request to library | `seerr_requests: tmdb_id, tvdb_id, rating_key, jellyfin_media_id, title` | `sonarr_item: tvdb_id, imdb_id, title, file_name` | **id** | tvdb_id | none needed |
| library to request | `radarr_item (hd): tmdb_id, imdb_id, title` | `seerr_requests (tmdb_id asked): tmdb_id, title` | **id** | tmdb_id: seerr_requests takes it as an argument and finds the title's requests | none needed |
| request to library item | `seerr_requests: tmdb_id, tvdb_id, rating_key, jellyfin_media_id, title` | `plex_item: external_ids, title, show` | **id**: glass, lantern; **name**: paper | rating_key for a film; for a show Seerr holds the show's key, and plex_item is asked for an episode, which has a key of its own | return the show's key (grandparent_rating_key) in plex_item for an episode |
| request to library item | `seerr_requests: tmdb_id, tvdb_id, rating_key, jellyfin_media_id, title` | `jellyfin_item: external_ids, title` | **id** | jellyfin_media_id | none needed |
| request to viewer | `seerr_requests: requester` | `plex_sessions: user` | **id**: ben, cleo, dara; **none**: anna | the person code, except for the server's owner: Plex's own sessions give the owner the local id 1, which is no person, so the owner's code is null there and Seerr's, Tautulli's and Tracearr's is not | give the owner's plex.tv account id in Plex's sessions, which Plex does not do |
| request to viewer | `seerr_requests: requester` | `tautulli_history: user` | **id** | the person code (pn-...), made from the account id of the media server | none needed |
| request to viewer | `seerr_requests: requester` | `tracearr_history: user` | **id** | the person code (pn-...), made from the account id of the media server | none needed |
| request to viewer | `seerr_requests: requester` | `jellyfin_history: user` | **name**: ben, cleo | the display name; Seerr shows a person's email when they have no display name, and MCParr hides emails (Jellyfin's user names are lower case) | return the account id Seerr holds for the person (plexId or jellyfinUserId, not secret) and the id of the media server's own user in Tautulli, Tracearr and the session lists |
| search to grab | `prowlarr_history: release` | `sonarr_history: release` | **name** | release name | return the download id (the torrent hash) in both histories: each app holds it |
| search to grab | `prowlarr_history: release` | `radarr_history: release` | **name** | release name | return the download id (the torrent hash) in both histories: each app holds it |
| search to grab | `autobrr_releases: name` | `sonarr_history: release` | **name** | release name | autobrr's release has the torrent id of its tracker; Sonarr's history holds the same: return both |
| search to grab | `autobrr_releases: name` | `prowlarr_history: release` | **name** | release name | return the indexer's torrent id in both |
| grab to download | `sonarr_queue: release` | `qbittorrent_torrents: name` | **id** | download: the same code in the arr's queue and in the client's answer | none needed |
| grab to download | `radarr_queue: release` | `qbittorrent_torrents: name` | **id** | download: the same code in the arr's queue and in the client's answer | none needed |
| grab to download | `sonarr_queue: release` | `transmission_torrents: name` | **id** | download: the same code in the arr's queue and in the client's answer | none needed |
| grab to download | `sonarr_queue: release` | `deluge_torrents: name` | **id** | download: the same code in the arr's queue and in the client's answer | none needed |
| grab to download | `radarr_queue: release` | `transmission_torrents: name` | **id** | download: the same code in the arr's queue and in the client's answer | none needed |
| grab to download | `sonarr_history: release` | `qbittorrent_torrents: name` | **id** | download: the same code in the arr's queue and in the client's answer | none needed |
| grab to download | `sonarr_queue: release` | `sabnzbd_queue: name` | **id** | download: the same code in the arr's queue and in the client's answer | none needed |
| grab to download | `sonarr_queue: release` | `nzbget_queue: name` | **id** | download: the same code in the arr's queue and in the client's answer | none needed |
| grab to download | `radarr_queue: release` | `nzbget_queue: name` | **id** | download: the same code in the arr's queue and in the client's answer | none needed |
| grab to download | `lidarr_queue: release` | `sabnzbd_queue: name` | **id** | download: the same code in the arr's queue and in the client's answer | none needed |
| import to transcode | `radarr_item (hd): tmdb_id, imdb_id, title` | `tdarr_file (file_name): file` | **name** | radarr_item's file_name is tdarr_file's file_name; it finds the file also when a transcode changed the ending | none that makes an id: two folders can hold a file of one name, and tdarr_file then lists the matches and picks none |
| import to transcode | `sonarr_item: tvdb_id, imdb_id, title, file_name` | `tdarr_file (file_name): file` | **name** | sonarr_item's file_name of an episode (asked with episodes) is tdarr_file's file_name | none that makes an id: two folders can hold a file of one name, and tdarr_file then lists the matches and picks none |
| import to library | `radarr_item (hd): tmdb_id, imdb_id, title` | `plex_item: external_ids, title, show` | **id** | tmdb and imdb ids | none needed |
| import to library | `sonarr_item: tvdb_id, imdb_id, title, file_name` | `plex_item: external_ids, title, show` | **name** | the show's name: an episode's Plex ids are its own, not the show's | return the show's ids in plex_item for an episode (its grandparent's guids) |
| import to library | `radarr_item (hd): tmdb_id, imdb_id, title` | `jellyfin_item: external_ids, title` | **id** | tmdb and imdb ids | none needed |
| import to library | `radarr_item (hd): tmdb_id, imdb_id, title` | `emby_item: external_ids, title` | **id** | tmdb and imdb ids | none needed |
| two versions | `radarr_item (hd): tmdb_id, imdb_id, title` | `radarr_item (uhd): tmdb_id, imdb_id, title` | **id** | tmdb and imdb ids: the same film, not which copy | none needed |
| two versions | `radarr_item (hd and uhd): tmdb_id, imdb_id` | `plex_item: media[] (two versions)` | **none** | nothing says which of Plex's versions is which Radarr copy | return the arr instance's file id or quality name next to each of Plex's versions |
| library to viewer | `radarr_item (hd): tmdb_id, imdb_id, title` | `tracearr_history: tmdb_id, imdb_id, tvdb_id, title` | **id**: glass, lantern; **name**: hard | tmdb and imdb ids; Tracearr gave none for the film it could not match, so only its name | follow the play's rating_key to plex_item or jellyfin_item, whose ids join Radarr |
| library to viewer | `sonarr_item: tvdb_id, imdb_id, title, file_name` | `tracearr_history: tmdb_id, imdb_id, tvdb_id, title` | **id** | tvdb and imdb ids | none needed |
| library to viewer | `plex_item: external_ids, title, show` | `tracearr_history: tmdb_id, imdb_id, tvdb_id, title` | **id**: glass, lantern, paper; **name**: hard | tmdb and imdb ids for a film, and rating_key for an episode (the show's key is grandparent_rating_key); the film Hard was played on Jellyfin, so Plex joins it by name | none for a play on another server: follow its rating_key to that server's item tool |
| library to viewer | `jellyfin_item: external_ids, title` | `tracearr_history: tmdb_id, imdb_id, tvdb_id, title` | **id** | tmdb and imdb ids | none needed |
| library to viewer | `radarr_item (hd): tmdb_id, imdb_id, title` | `tautulli_history: title` | **name** | title; tautulli_history returns no id of the media | return Plex's rating key (and the guids) in tautulli_history |
| library to viewer | `sonarr_item: tvdb_id, imdb_id, title, file_name` | `tautulli_history: title` | **name** | the show's name inside the play's title | return Plex's rating key (and the guids) in tautulli_history |
| library to viewer | `plex_item: external_ids, title, show` | `tautulli_history: title` | **name** | title; the rating key is in Tautulli's answer but not in MCParr's | return rating_key in tautulli_history |
| library to viewer | `tautulli_history: title` | `tracearr_history: tmdb_id, imdb_id, tvdb_id, title` | **name** | title | return rating_key in tautulli_history and in tracearr_history |
| monitor to container | `kuma_status: name` | `docker_containers: name` | **name**: plex, qbittorrent, sonarr; **none**: radarr-hd, radarr-uhd | the name, when a person gave the monitor the container's name | no addition: a monitor's name is free text; Kuma's metrics carry no group, address or container |
| container to MCParr instance | `docker_containers: name` | `stack_health: instance, kind` | **name**: plex, qbittorrent, sonarr, tdarr; **none**: radarr-hd, radarr-uhd | the container's name against the instance's kind or name | no addition: MCParr holds no host or port of an instance, so a container's port cannot be matched |
| monitor to MCParr instance | `kuma_status: name` | `stack_health: instance, kind` | **name**: plex, qbittorrent, sonarr; **none**: radarr-hd, radarr-uhd | the monitor's name against the instance's kind or name | no addition: a monitor's name is free text |
| proxy host to app | `npm_proxy_hosts: domain_names` | `stack_health: instance, kind` | **name**: seerr; **none**: plex | the host name, only when it holds the instance's name (8 characters or more) | no addition: MCParr holds no address of an app, and the host's forward address is masked |

<!-- links:end -->
<!-- links:end -->

When a tool improves a join, the test fails until the table says so. That is the point: a better
join has to be written down, and a worse one is caught.

## Fields nobody listed

The table above holds the joins somebody wrote down. A second test reads every tool of the
made-up stack and finds the rest by itself. `tests/scenarios/test_discovery.py` keeps two lists in
`tests/scenarios/snapshots/`:

* `shared_fields.txt`: fields of different tools that hold an equal value for something, like a
  rating key in Plex, Tracearr and Seerr. A new field that another tool also holds shows up as a
  changed line, whether or not the table knows it. Add a `Link` for it.
* `never_filled.txt`: fields that no made-up app fills. A field a tool returns but the made-up app
  does not send cannot be measured, so it is listed here until the app sends it.

`left_out` and `notes` (the sentences of a text, #566) are not in the survey's lists: `left_out` is
in an answer only when rows could not be read, and `notes` holds MCParr's own words, which the
survey does not compare. `tests/scenarios/test_notes.py` reads the same worlds and checks `notes`. Tests of their own (`tests/test_answers_that_fit.py`, `tests/test_unreadable_is_not_empty.py`) hold them.

The survey asks every tool the service offers, a tool that needs an id or a name with one taken
from an earlier answer, as an assistant would. A tool it cannot ask because the world has nothing to ask it with is named in
`NOT_CALLED` in `discover.py` with the reason, and the test fails for any other: first make the
made-up app serve the endpoint. A new tool joins by itself.

Ids and names count whatever their value, so each app of the world keeps its ids in a range of
its own (Emby 7001 and up, Tdarr and Plex theirs). If two apps' ids meet, change the world, not the
rule.

A field that holds a word from a closed list (a `Literal` in the tool's answer, like `standing` or
`not_moving_because`) is left out of `shared_fields.txt`: the same word in two tools says nothing
about which thing it belongs to. A test checks that no field that names a thing is ever closed, so
the rule cannot hide an id. A client's own word (`state`) is open and still counts.

When one of these lists changes, do it in this order:

1. Read the changed line. Say what the new or lost field is and whether it is a join.
2. Decide what the field is, and do the one thing that fits:
   * **A join between two apps for one title, person or download** (the same code in a queue and a
     client): add a `Link` in `links.py`. The table above is rewritten from it.
   * **An id that one answer gives and another call takes** (`series_id`, `episode_id`,
     `movie_id`): put it in a question's path, so that the id from one answer is the argument of
     the next, and add a fact that holds only if the right rows come back. For the arrs this is
     `where-is-this-show-stuck`, and `test_arr_ids.py` tries an id that is not the title's.
   * **A coincidence** (two apps whose ids are the same number): change the world so that the
     numbers differ. Do not write the list to hide it.
   * **A field no made-up app sends**: make the app in `apps_*.py` send it. Leave it in
     `never_filled.txt` only when the world has no value for it.
3. Only then write the new list with `PYTHONPATH=tests uv run python -m scenarios.discover --write`.

`--write` prints the difference it writes. The failing test says the same in order: the new
fields, the made-up app (and its file) that should send them, the table of links, then `--write`.

Do not do step 3 without step 1 and 2. Writing the list first hides the change that the test
exists to show.

## You added a tool and a test complains

Run `uv run pytest tests/scenarios -n 3`. A new tool needs nothing by hand unless one of these
fails, and each says what to do:

| The test | What it says | What to do |
| --- | --- | --- |
| `test_filters` | an argument could filter and is in neither list | Add a `Filter` in `filters.py` (a world where two entries differ, so the filter can cut), or put the argument in `UNJUDGED` with the reason. |
| `test_discovery` (shared fields) | a field holds a value another tool holds | The four ways above. |
| `test_discovery` (never filled) | a field no made-up app sends | Make the app send it, or leave it listed. |
| `test_discovery` (tools not asked) | a tool the survey did not ask | Make the made-up app serve its endpoint (`apps_*.py`), or give the world the thing the tool needs to be asked. Only if the world cannot have it, name the tool in `NOT_CALLED` in `discover.py` with the reason. |
| `test_played` | a tool that lists titles has no sentence about plays | Give its description the shared sentence (`NO_PLAY_DATA`) and list it in `SAYS`, or say in `NEEDS_NO_SENTENCE` why it needs none. |
| `test_stress` | a tool breaks at the limit of its own arguments or an app that fails, answers as if nothing was wrong for an answer of the wrong shape, or a page skips a row ("a row is missing between the pages") | Fix the tool. It must answer or refuse by name, never leak and never be silent. Only a tool that cannot be fixed now goes into `SILENT_FOR_A_SHAPE` with the issue. |
| `test_coverage` | a kind of app is in neither the world nor `NOT_IN_THE_WORLD` | Add the made-up app in `apps_*.py`, or list the kind with a reason. |

A tool the survey reports as new is done when it has a question, a fact in a question, or a reason
written next to it. A tool with none of them has not been tried.

## Add a question in five steps

A question is an entry in `QUESTIONS` in `questions.py`. For example, "is the 4K copy of Glass
Meridian on its way?":

1. **Say it in the words an owner would use**, and write the situation in one sentence. If the
   stack has to be different, use or add a function in `world.py` that changes the world
   (`change=`). If it is the world as it is, use `same` and `needs_situation=False`.
2. **Write the path**: the tool calls an assistant would make, in order. A later step takes its
   arguments from an earlier answer with a function of the answers so far (see `movie_id_of`).
3. **Write the facts a good answer needs** with `says("text", "tool")`, which looks in the answers
   of that tool (or of all) as a person reads them: no fences, no escapes, any case.
4. **Write the trap**: a wrong claim a careless reading would make, with `claims(...)`. No answer
   may state it.
5. **Set `max_calls`** to what the path takes, and run `uv run pytest tests/scenarios/test_questions.py`.

```python
Question(
    id="upgrade-4k",
    ask="Is the 4K copy of Glass Meridian on its way?",
    situation="The 4K Radarr has the film queued and its torrent is 62 percent done.",
    change=same,
    path=(
        Step("radarr_queue", {"instance": "uhd"}),
        Step("qbittorrent_torrents", {"filter": "downloading"}),
    ),
    facts=(
        says("downloading: glass meridian (2020)", "radarr_queue"),
        says("glass.meridian.2020.2160p.uhd.bluray.remux-example [downloading] 62%"),
    ),
    trap=claims("0 of 0 queued", "radarr_queue"),
    max_calls=2,
    needs_situation=False,
)
```

If MCParr cannot answer the question, write it as a **gap**: add `gap=` with one sentence on what
is missing, and `missing=` with the facts that are in no answer. The test proves they are absent
and fails when one appears, so the entry is turned into a question when a tool gets better.

## When a gap or a weak link closes

A test fails by design when a tool starts to return what a gap says is missing, or when a `name` or
`none` join becomes an `id`. Then: (1) change the entry to match what the test measured: a gap
becomes a question (drop `gap=` and `missing=`, add the fact to `facts`), a link gets its new `join`;
(2) run `PYTHONPATH=tests uv run python -m scenarios.links` and paste the table in this file;
(3) remove `smallest` for a link that is an id now, and the expected-failure mark of a filed problem
that is fixed (`test_known_problems.py`, `test_stress.py`).

A new app or a new way to join two apps updates the world, the links and, where fitting, a question.

## Ask by hand

`uv run python scripts/ask_questions.py` lists the questions. `--serve ID` serves that question's
world over stdio for any MCP client, and `--record FILE` writes a file to grade each answer as
right, slow, gap, misled or wrong. It starts no assistant, holds no key and sends nothing.

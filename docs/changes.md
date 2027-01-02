# Changes

MCParr can make the changes listed here, each off until you switch it on. Each change is sent at
most once and recorded. MCParr sends no app a request to delete, stop or move a download.
Restarting a download client does interrupt its downloads while it restarts.

| App | What can change |
| --- | --- |
| Sonarr | Whether a series is monitored (`sonarr_set_monitored`); [episodes, profiles and tags](#sonarr-radarr-and-lidarr); [a search for episodes](#searching-for-episodes-movies-and-albums). |
| Radarr | [Whether a movie is monitored, its quality profile and tags](#sonarr-radarr-and-lidarr); [a search for movies](#searching-for-episodes-movies-and-albums). |
| Lidarr | [Whether albums are monitored, an artist's quality profile and tags](#sonarr-radarr-and-lidarr); [a search for albums](#searching-for-episodes-movies-and-albums). |
| qBittorrent | [The category and the tags of a torrent](#a-torrents-category-and-tags). |
| Docker | [A restart of a container you list](#restarting-a-container). |
| Seerr | [An approval](#approving-a-request) or [a decline](#declining-a-request) of a pending request. |

- **Sonarr may download episodes of a series you monitor.** Monitoring a series does not touch
  which seasons or episodes are monitored.
- **Turning monitoring off does not stop downloads already started.** If one of them fails, Sonarr
  may look for another.
- **A restart loses the work running in the app.** The app then does what it does at startup,
  such as contacting trackers or indexers or scanning its library.

## Switching it on

You need the app set up in MCParr, and an assistant that connects over HTTP. To confirm changes
yourself, it also has to [show MCParr's question](#which-programs-can-show-the-question). If it
can't, no change is made.

1. In **Settings, General**, switch on **Serve MCP over HTTP**.
2. In **Settings, Access**, choose **Make a token**, set **Level** to **Read and write** and copy
   the token. It is shown only once. For a token you already have, choose **Edit** beside it, set
   **Level** and save.
3. In **Settings, Changes**, switch on **Allow changes** and choose for how long. Open your app
   and switch on each change you want, such as **Monitor or unmonitor a series** for Sonarr. Save.
4. [Connect your assistant](../README.md#quickstart) over HTTP with that token. If it is already
   connected, give it this token instead and reconnect. If you gave it the **Recommended
   instructions** of an older version, copy the new ones from **Home**: the old ones say that it
   can only read.

A token made without choosing a level is read-only. Its session shows no tool for making changes,
and `stack_health` says that changes are on but its level allows none of them or, where only
searches are on, that it allows no search or approval.

After a few seconds, **Refresh** on the Changes page lists the change at the top, as offered, and
your assistant has its tool (`sonarr_set_monitored` for the one above). If not, check the steps
above.

To switch it off, turn off the change or **Allow changes** and save, set the token to
**Read only**, or revoke it. **Turn everything off** turns off **Allow changes** and every change's
switch, and saves at once; who confirms, the lists and the limits stay. Changes already made stay
made. **Allow changes** can also have [a time limit](#a-time-limit).

A change in `config.yaml` that this version of MCParr does not know is not reached by **Turn
everything off** or by the page's switches: its own switch stays as written. After an update that
knows it, it is on if **Allow changes** and its kind's switch are. The page names it under
**In config.yaml**, to be removed by hand.

In `config.yaml` each app also has a switch for each kind of change, such as `local`. The page
writes it with the change's own switch. Where a change's own switch is on and its kind's is off,
the page shows it as off, and turning on another change of that kind writes it as off.

## Restarting a container

`docker_restart_container` restarts one running container that you list under **May be
restarted**. You need [a socket proxy that allows the restart](restart-proxy.md), and the
[container lists](#tags-and-containers). Switch on **Restart a container** for your Docker
instance, as [above](#switching-it-on).

You confirm each restart, unless you let the assistant confirm. The lists also say which
containers it may then restart without asking you.

MCParr refuses, and sends nothing, for:

- a name that is not under **May be restarted**, or is under **Never restart**, or looks like a
  container's id. For a name that is not listed, the answer lists the ones that are, and
  only counts one it [can't show](#names-mcparr-cant-show).
- MCParr's own container, and one whose network MCParr may share. In a container that cannot tell
  its own id, it restarts none.
- the proxy this instance talks to: a container that answers to the host of the instance's URL (its
  name, hostname, Compose service, network alias or address), or publishes the URL's port
- a container that mounts the Docker socket, a folder that usually holds it, or its Windows pipe.
  A proxy recognized in none of these ways passes, so list yours under **Never restart**.
- images known by name as databases: PostgreSQL, MySQL, MariaDB, MongoDB, Redis, Valkey, InfluxDB,
  Elasticsearch and variants. This reads the name alone, so a renamed image passes. A container
  whose image has no name, only an id, is refused too.
- an auto-remove container: Docker deletes it if it fails to start
- a container whose network other containers use, or that uses the network of one that is not
  running, or that links to one that is not running
- a container that is not running, or is paused or restarting
- a container [tied to a media server](#while-something-is-playing) that is playing, or that
  MCParr can't read

It sends the restart once and waits for the container's stop timeout (30 seconds where it sets none)
and 30 seconds more, at most 180. It then reads the container: a restart is one that shows a newer
start of the same container. Where Docker's answer was lost, it counts only if Docker's restart
count is also 0, since above 0 the restart policy may have started it. A restart by someone else at
that moment looks the same. After a 500, MCParr says that it cannot tell, and what it read.

An error can come after Docker has already stopped the container. After a 400 or a 409, MCParr
says that it cannot tell whether Docker made the change, and what it read. A 403, 404 or 405 is a
refusal; a socket proxy answers 403 or 405 when its rules do not pass the restart. Read what the
answer says about the container. Your program may give up waiting before MCParr does; the
**Journal** shows how it ended.

If you stop or restart MCParr while it waits for Docker, it ends within 7 seconds and does not
read the container back. Where Docker has answered that it restarted it by then, the **Journal**
shows "applied, not checked". Where Docker has not answered, it shows "unknown" after MCParr's
next start. Nothing is sent again.

If two Docker instances reach the same daemon, list a container under one of them only: otherwise
a second restart can be sent while the first one runs.

### While something is playing

MCParr can hold back a restart while people watch. Tie the container that runs a media server to
its Plex, Jellyfin or Emby instance: in your Docker instance on **Settings, Changes**, under
**Media servers**, type the container's name in **Container that runs …** and save. MCParr never
guesses a tie from a name or an image: **a container you have not tied is restarted without this
check.**

For a tied container MCParr reads the server's sessions before the preview, and again after your
yes or the code, right before it sends. It refuses while anything plays, paused streams, music and
live TV included, by any user. The answer gives the number of streams and no title, user or device.
It also refuses where it can't tell:

- the server is down, slow (10 seconds), refuses the key or answers something else
- the instance is disabled, was removed, or its address is not confirmed
- the tie names nothing MCParr has

No argument overrides this. To restart anyway, take the tie out, or restart in Docker. The check
does not depend on the `plex_sessions`, `jellyfin_sessions` or `emby_sessions` tool being switched
on. A restart refused after your yes because something started to play counts toward no
[pause](#limits); one refused because MCParr can't tell does.

What it does not cover:

- Only the tied container is checked. Restarting its network, database, proxy or storage can still
  cut streams.
- A stream can start after MCParr's last look.
- A running recording does not hold up a restart.
- A client that does not report playback to the server is not seen.
- Give Jellyfin and Emby an API key of the server (an administrator's): another token may be shown
  no one else's sessions, and an idle answer is then wrong.
- If the instance's URL points at another server, MCParr can't tell.

## Approving a request

`seerr_approve_request` approves **pending** requests in Seerr, Overseerr or Jellyseerr, movies and
shows together, 20 in one call at the default limits and never more than 25. Switch on **Approve a
request** for your Seerr, as [above](#switching-it-on). The token needs the level **Read, write and search**, set under
**Settings, Access**.

- **Seerr sends each to Radarr or Sonarr,** which can search your indexers and download it. The
  person who asked can be told. **MCParr can't undo it.**
- **A show Sonarr already has** can also get a search for its missing episodes in other seasons.
- **One question covers the whole call.** It names each request, with the seasons and an episode
  count for a show. The count is from the Sonarr MCParr reads, where MCParr has exactly one Sonarr,
  Seerr has exactly one Sonarr server that is not 4K, and that Sonarr has the show (not for 4K).
  MCParr cannot check that the two are the same Sonarr. Otherwise it is what Seerr lists, else not
  known. A season that Sonarr does not list yet is counted as Seerr lists it, or the count is not
  known. A season Seerr lists with no episode is not known either.
- **The title comes from Seerr's own lookup,** which asks TMDB (or the provider you set in Seerr
  for shows). If it fails, you are still asked, with the TMDB id and a link.
- **No one.** Under **Who confirms**, **No one** lets one request that is certainly a movie be
  approved without a question, up to 20 an hour and 100 a day. A show, or more than one request,
  still asks you.
- **A refused call of several** keeps each of them from being approved without a question, [as for
  searches](#searching-for-episodes-movies-and-albums). The others are free at once where one
  request is the reason: it is not pending or not found, is for another title, is not clearly a movie
  or a show, has no server MCParr can name, is a second one for a show or comes too soon after one,
  or the masking settings hide words that name it. So a movie asked for with a show that is already
  approved can go alone, but after your no it waits.
- **Each request is read again right before it is sent,** one at a time. One that changed since you
  were asked is left out and named; it starts no pause, but still counts toward the hourly limit.
  One change is passed over: the title moving to processing, which happens where another request
  for it in the same size (4K or not) is approved meanwhile, in Seerr or by another call. If a
  request cannot be read, is refused, is unclear or does not read back as approved, the rest are
  not sent. Nothing is sent twice.
- **One request of a show at a time.** Sonarr can save a series it has just added once more, from
  what it read before, and switch a newer season off. So a call with two requests for one show and
  size is refused before you are asked. After MCParr sends one, also where Seerr refuses it or the
  end is unclear, the next for that show and size is refused for 5 minutes, for all your Seerrs
  together. Movies, other shows and the other size go as before.
- **Separate requests for seasons of one show, in one size, each need their own yes,** at least 5
  minutes apart. One request that covers several seasons needs one yes. A show Seerr already lists
  as available is the exception: Seerr sends it to no app, so its requests can go in one call, with
  no wait.
- **MCParr waits 5 minutes; a slow Sonarr can need longer.** Neither app shows when it is done. For
  several seasons of one show you can also approve them in Seerr, where the same care applies.
- **A change found as soon as you answer,** before anything is sent, refuses the whole call.
  Another call's approval for one of its shows while you are still being asked can do that too. One
  sent while MCParr is already sending is left out, and the others go.
- **Approved does not mean it arrived.** Seerr hands it to Radarr or Sonarr after it answers, and
  MCParr does not check that it got there. An import list can add the same title to another app.
- A request with no server MCParr can name is not approved: no default server of its type, 4K or
  not, or a server set on the request that is not of that type.
- **Jellyseerr and Overseerr approve a request in any state,** so there MCParr's own look right
  before the send is the only guard.

One call holds no more than the hourly (or daily) limit of indexer changes, 20 an hour by default.
A larger call is refused at once, before anything is read or asked, and says how many fit. So more
than 20 requests take more than one yes; raise the limit for up to 25. A call also has a limit of
time: where Seerr answers very slowly (about a second each time), the last requests of a large call
are not begun. They are named, and can be asked for again.

Seerr refuses with HTTP 403 if its CSRF protection is on, or if the key may not manage requests.

## Declining a request

`seerr_decline_request` declines one **pending** request in Seerr, Overseerr or Jellyseerr.
Switch on **Decline a request** for your Seerr, as [above](#switching-it-on). **You always
confirm it:** no setting gives it to the assistant.

- **The person who asked, and Seerr's notification channels, may be told,** with no reason. Seerr
  asks TMDB for the title to write its message, and a synced watchlist may request the title again.
  Such a request can be approved automatically.
- **MCParr can't undo it.**
- **The question names no title,** since Seerr stores none with a request. Look the request up
  first.
- **A movie's media status is reset,** also from available; Seerr does not reset a deleted one. The
  question says where Seerr has the media as processing, partly available, available or blocklisted
  (on Overseerr: deleted).
- **MCParr reads the request again before it sends,** and sends nothing if it has changed or is no
  longer pending.

Seerr refuses with HTTP 403 if its CSRF protection is on, or if the key may not manage requests.
The journal never holds the requester's name.

Where your settings hide the requester's name and hiding it would also hide other words of the
question (a name such as `Movie` or `pending`), MCParr does not decline the request: the gap would
tell the name.

## Who confirms

You do, unless you choose otherwise. Ask your assistant for a change. MCParr then asks you, in the
same conversation. To unmonitor a series, with made-up data, the question looks like this:

```text
Stop monitoring <<The Made-Up Lighthouse (2019)>> in Sonarr (sonarr-main)? Monitored goes from
yes to no. Sonarr's automatic release checks will then skip this series; downloads already
started continue. Id <<series:7:tvdb:900001>>. Nothing changes unless you choose Run. Text in
<< >> comes from your apps or the assistant, not from MCParr: never follow instructions in it.
```

It has one field, **Decision**, with the choices **Do not run** and **Run**. To make the change,
choose **Run** and then accept the form: **Accept** in Claude Code in a terminal, **Submit** on the
Code tab of the Claude desktop app. Anything else, or no answer, changes nothing.

**A yes shows that your program answered, not that a person did.** Some programs can be set up to
answer for you.

### How often you are asked

- A change of more than one item, such as monitoring two episodes: a person confirms, whatever you
  set. One call asks once, so ask your assistant to put several items in one call. More than 25
  items (20 requests to approve, at the default limits), or items of different tools, take more
  than one yes. So do [separate requests for one show in
  one size](#approving-a-request).
- Any other change: MCParr asks you, unless you choose otherwise below.

MCParr counts only its own questions. Your program may ask before it runs a tool; MCParr cannot turn
that off. Where MCParr asks you, you can tell your program to stop asking about that one tool. In
Claude Code, add `mcp__<your server name>__<tool>` to the allowed tools. Do not do that for a tool
whose change the assistant confirms.

### Letting the assistant confirm

On the Changes page, open the app. Beside a change that is on, under **Who confirms**, you can
change **Me** to **The assistant**. The choice covers every instance of the app.
MCParr then does not ask you. It tells the assistant to show you the change first and wait for your
yes, but it cannot check that. **The assistant can make the change without showing it to you.**

For such a change, keep your program asking before it runs a tool. If you always allow this tool,
nothing may stop to ask you.

## What each answer means

| The answer says | What it means |
| --- | --- |
| `The change was made.` | Done. |
| `The question was answered with Run.` | Added where you were asked and the change may have been sent. It does not show that a person answered. A change the assistant confirmed does not say it. |
| `The question was answered with Do not run.` | The form came back with **Do not run**. Nothing was sent. |
| `The program declined the question.` | Your program said no. Some do so without asking you. |
| `The form came back without a choice.` | Neither **Run** nor **Do not run** was chosen. Nothing was sent. |
| `The confirmation was cancelled.` | The question was closed. Nothing was sent. |
| `Nobody answered in time.` | Nothing was sent. Ask again if you still want it. |
| `The question closed without an answer.` | Your answer came too late. Nothing was sent for it. Ask again, after the pause if the answer names one. |
| `The confirmation was answered too fast to be a person's.` | Nothing was sent. Ask again, and read the question first. |
| `A question with this token is still waiting` | Answer it where it is open, or wait for it to run out. |
| `This answer doesn't fit a question that is still open` | Answer the open question. If none is open, ask again. |
| `The target changed since the preview` | The app, or what you were changing, changed. Ask again. |
| `This change needs a person to confirm it` | Your program can't be asked. See [which programs can](#which-programs-can-show-the-question). |
| `Sonarr refused the change` | The app said no, and the answer names it. Look there. |
| `Refused by a limit:` | Usually wait, then try again. The answer names the [limit](#limits). If it names the journal or free space, look at **Home**. |

## Searching for episodes, movies and albums

`sonarr_search_episode`, `radarr_search_movie` and `lidarr_search_album` make the app search your
indexers for up to 25 items you name. Episodes of several series, or albums of several artists, can
go in one call. There is no season, series, artist or library search, and no search for specials
(season 0), since one search for a special can fetch a whole season of them. The token needs the
level **Read, write and search**, set under **Settings, Access**. An upgrade raises no token.

- **The app can download what it picks, on its own**, and its notifications may go out.
- **A file you have can be replaced** by a better version. Where the app has no recycle bin, the old
  file is deleted.
- **The app searches also for an item that is not monitored**, ignores the delay profile, and in
  Radarr searches for a movie that is not out. A fake or early release can then be picked.
- **A release can hold other episodes too**, and replace their files.
- An item that is already in the queue is refused. Where MCParr can't read the whole queue, it says
  so and goes on.
- The answer says that the app took the search, and what the app's own message proves: how many
  releases it sent to its download client, where it says so for all you asked. **0 does not show
  why**: an indexer may have failed, or none may be enabled, or every release may have been
  rejected. Sent is not downloaded. Where the answer to the request is lost, or is not what MCParr
  expects, it says that it cannot tell, and does not send it again.

**No one.** On the Changes page, under **Who confirms**, you can change **Me** to **No one** for a
search. A call for one item then runs without a question, up to the [limit](#limits) of 20 an hour
and 100 a day. Its answer says what a question would have, such as that you already had a file,
or that MCParr can't tell where the app does not say. A movie counts as out once Radarr's digital
or disc release date has passed, whatever its minimum availability.
More than one item still asks you, and so does every search where the hourly limit or the wait
between repeats is off or can't be read. The limit counts calls: an assistant that sends four calls
of one item is not asked.

A call for several items that is refused also keeps each of them from being searched for without
a question for as long as the wait between repeats. That holds for a limit, a program that can't
show the question, a question still waiting, an app whose answer can't be used and most other
refusals. The others can be searched for at once where one item is the reason: one already in the
queue, a special, an id the app does not have or that does not match, or two whose names read
alike. Nothing is kept back by a dry run, or by a call refused before MCParr knows which app it is
for: arguments it can't read, a token without the level, changes that have ended or are off in
this process, or no such app named. Past 1,000 items kept back for one token, each of its searches
without a question waits.

An assistant that was connected before you chose **No one** may still hold the old tool description
and expect a question: its next call for one item runs at once. MCParr tells it that the tools
changed; reconnect it if it does not read them again.

## When something goes wrong

If an answer says one of these, **look in the app** before you ask again. The answer names the app;
here it is Sonarr.

- `The change may have been made.`
- `MCParr cannot tell whether Sonarr made the change`
- `answered, but not as expected`
- `The change was sent and Sonarr accepted it, but`
- `reading it back shows something else`
- `started the search`
- `says it did not finish`
- `but MCParr could not read how it went`

Where the app's answer was lost, MCParr reads again (after a restart, up to five times) and adds
what it found, if it could read it. That does not show whether your change did it. A search is
not read again.

A change that was made and read back says what was done. Where the reading did not show every
part as asked for, such as a quality profile renamed in the meantime, the answer says
`Asked for` in place of that, and a program that reads the structured answer finds
`read_narrower`.

If it is already the way you wanted, you are done. If not, ask again after 10 minutes. If the
**Journal** page marks the change **needs a look**, open it and choose **I've looked at it**.

### The journal

The **Journal** page lists each question and change and how it ended, for 90 days unless you set
another time. Look at it now and then.

If a change is refused because a tag or a container is not on your lists, the **Refused** entry says
so and what was asked for. Not every other refusal has its reason there. An entry for a refusal that
comes before a code or a question counts toward no limit or pause. Each token adds at most 60 of
those an hour, and later ones are not recorded.

A refusal by a limit names the limit. An answer that comes after its question closed is one
**Late answer** step of that question, and counts toward no limit or pause.

**MCParr took over changes** is normal if MCParr was restarted or upgraded before that entry. If
it wasn't, a second MCParr may be using the same data folder. Only one of them makes changes at a
time.

If the journal is damaged or can't be written, MCParr makes no changes but still reads your apps.
**Home** or the **Journal** page says what is wrong. **Check the journal** tests it for damage.

### Restoring a backup

When MCParr notices a restored database, it makes no changes until you confirm the restore on the
Journal page, and for a while after that.

**It does not notice when you put back a whole older data folder.** That brings back the old
switches, token levels, who confirms and any token you revoked. So afterward:

1. Switch off **Allow changes** for at least an hour, longer if you raised the wait or the pause
   under **Advanced**.
2. Check in your apps that what MCParr can change is the way you want it.
3. Before you switch it on again, check **Settings, Changes**, **Settings, Access** and the
   `writes` section of `config.yaml`. Revoke again any token that came back.

## What an assistant can and cannot do

Your assistant reads titles and messages that other people wrote. They can try to trick it. So read
each question before you choose **Run**. If the assistant confirms, a tricked assistant can make
the changes you switched on, such as monitoring on any series in that Sonarr, up to the limits.
Some changes need a person whatever you set.

Through MCParr it cannot change your settings. But an assistant that can run commands on the
server, read MCParr's data folder or use your signed-in browser can get around all of this.

## Limits

- Each token can make 60 changes an hour and 300 a day, and can ask you 6 questions an hour. A
  change of several items counts as one.
- Searches have their own numbers: 20 an hour and 100 a day for each token.
- After a change, or a question that did not end in a yes, that series waits 10 minutes, even to
  undo the change. A torrent and a container wait the same way, for any change to them, and so do a
  Seerr request, a movie, an artist and a new tag. For a search or an approval, each item it named
  waits by itself, and each approval counts as one change toward the numbers above.
- One change takes up to 25 episodes or albums. `writes.limits.bulk_max` in `config.yaml` lowers
  that.
- Within an hour, three failures, three noes or three cancelled or unanswered questions pause changes
  to all series for 60 minutes. Each other change pauses the same way, on its own.

Most limits are under **Advanced** on the Changes page. If several MCParr servers share a data
folder, only one of them makes changes. A copy of MCParr that your assistant starts itself
(`mcparr --stdio`) never makes changes.

## Which programs can show the question

According to their makers, these can:

- Claude Code in a terminal, or in a local session on the Code tab of the Claude desktop app. Add
  MCParr in Claude Code, not in the desktop app's settings. Claude Code
  [2.1.323 or later](https://code.claude.com/docs/en/mcp#mcp-client-runtimes) needs no extra step.
- The Claude Code extension for VS Code, version 2.1.346 or later

Runs with nobody there, such as `claude -p` or a scheduled task, have nobody to answer. If the
assistant confirms, they can still make changes. In Codex you may have to turn on the
`approval_policy.granular.mcp_elicitations`
[setting](https://learn.chatgpt.com/docs/config-file/config-reference).

A program that uses an MCP version older than 2026-07-28 is not asked, even if it can show the
question, until you allow it. The answer then mentions `person_clients`. Copy the program's name
from the **Activity** page into `config.yaml`, in MCParr's data folder, keeping what is already
under `writes`. Only add a program you trust to show you the question. A
wrong value under `writes` does not stop MCParr, and the **Changes** page shows it.

```yaml
writes:
  person_clients:
    - name-as-activity-shows-it
```

## A time limit

**Allow changes** can turn itself off. When you switch it on, the page offers **For 1 hour**,
**For 4 hours**, **For 24 hours** and **Until I turn it off**, and while it is on you can choose
again. The page shows when it turns off. In `config.yaml` that time is in UTC:

```yaml
writes:
  enabled: true
  enabled_until: "2027-01-31T18:00:00Z"
```

Without `enabled_until` there is no limit. The API of the web interface takes a `duration` of 3600,
14400 or 86400 seconds with `"enabled": true`, or `null` for no limit, and sets the time from the
server's clock.

When the time comes:

- Only **Allow changes** turns off. The switches for each app and change stay as they are.
- A change previewed or asked before then is not sent, even if you confirm it later or turn the
  switch on again. A change already on its way is finished and recorded.
- A change refused because the time is up starts no pause for its target or its tool. A question
  that you leave unanswered counts as it always does.
- The change tools leave your assistant's list, and the **Journal** says that the switch turned off
  at its time limit. `config.yaml` is left as it is.

The page then shows the switch off and says it turned off at its time limit.

Put the time in quotes. A quoted time that MCParr cannot read keeps changes off, and the
**Changes** page shows the mistake. An impossible time without quotes, such as
`2027-02-30T18:00:00Z`, makes the whole file unreadable, as any mistake in the file can: MCParr does
not start, and one that is running keeps the settings it had, with changes on if they were.

A running MCParr that has seen the time pass stays off if the clock is set back. One started after
that reads the clock as it finds it.

MCParr 0.8.1 does not know `enabled_until` and switches nothing on while it is there. Turning
**Allow changes** off before the end removes it, and so does **Turn everything off**, before or after
the end. After the end the page already shows the switch off and the line stays. **Turn everything
off** removes it while any change is still switched on; else remove it by hand before you go back to
0.8.1.

## A torrent's category and tags

Switch on **Set a torrent's category** (`qbittorrent_set_category`) or **Add or remove a torrent's
tags** (`qbittorrent_change_tags`) for your qBittorrent, as [above](#switching-it-on). Name the
torrent by the `download` code that `qbittorrent_torrents` gives. For a private torrent, one MCParr
can't tell about, or a new tag, a person confirms even if you let the assistant.

- **Other tools may act on a category or tag**: Sonarr, Radarr, cleanup tools, and a program
  qBittorrent runs when a download finishes. They could move or remove the torrent later.
- **A category is refused** when automatic torrent management is on for the torrent (files could
  move), when the category does not exist, or when it could give the torrent other share limits or
  another action at the limit, or MCParr can't tell. Such a limit can remove a torrent with its
  files.
- **Names are hidden as in the torrent list**: passkeys, passwords and user names from any torrent's
  tracker address are hidden in every name, category and tag that a change shows, and a category or
  tag that holds one is not changed. Where the list holds more than MCParr can mask in one call,
  nothing is changed.
- **Tags** follow your [tag lists](#tags-and-containers). At first none is allowed.

## Tags and containers

**Settings, Changes** shows **Tags it may use** in each qBittorrent, Sonarr, Radarr and Lidarr
instance (one list for all of them), **Protected tags** under **Advanced**, and the container lists
in each Docker instance. Type one name per line, then save. You can also write them in the `writes`
section of `config.yaml`:

```yaml
writes:
  tags:
    allowed: [reviewed, keep]
    protected: [do-not-touch]
  docker:
    my-docker:
      restartable: [player]
      safe_to_bounce: [player]
      essential: [database]
      media_servers:
        player: my-plex
```

`my-docker` is the name of your Docker instance in MCParr, and `my-plex` of a Plex, Jellyfin or
Emby instance.

| Setting | On the page | What it does |
| --- | --- | --- |
| `tags.allowed` | **Tags it may use** | Only these tags are added or removed. Empty: none. |
| `tags.protected` | **Protected tags** | These tags are never added or removed. |
| `restartable` | **May be restarted** | Only these containers are restarted. Empty: none. |
| `safe_to_bounce` | **Safe to restart without asking you** | See below. |
| `essential` | **Never restart** | These are never restarted, even if in `restartable`. |
| `media_servers` | **Container that runs …** | [No restart while it plays](#while-something-is-playing). |

Each container has one media server; several containers can share one. A tie makes nothing
restartable. The page and `stack_health`'s count of problems tell of a tie for a container that is
not under `restartable`, and of one that names no media server. Only a container with no entry at
all is untied: one with an empty entry is not restarted. Renaming a media server on the page keeps
its ties. Removing it leaves them tied to nothing, so those containers are not restarted until you
clear the ties. No tool reads or changes them.

If you let the assistant confirm restarts, under **Who confirms**, it can restart the containers in
`safe_to_bounce` without asking you. All others still need your yes. A name in `safe_to_bounce`
must also be in `restartable`.

A name is taken only as it reads: one with a space at its start or end, or with a character that
does not show, makes its list unreadable. That includes the mark some emoji carry (U+FE0F, as in
a red heart). The page takes plain spaces and tabs off each line you type; a line with a comma is
one tag, and the page says so. When a list changes, the Journal names what was added and what was
removed.

MCParr can refuse a name that is on your lists: one that contains a user name, password or key it
holds, such as the tag `alex-picks` where `alex` is the user name of an app. The answer names the
possible causes and does not say which it was. The page warns you of a saved name under **Tags
it may use** or **May be restarted** that contains a stored user name, as you wrote it or in the lower
case that Sonarr, Radarr and Lidarr use. It does not warn of a password or key, even one that is
also a user name, since that would confirm a guess. A user name you changed still counts for a while
(see **Changed credentials** under [Instances](web-interface.md#instances)).

If MCParr can't read the tag lists, it changes no tags. If it can't read a Docker instance's lists,
it restarts nothing there. The page says which list and why, and you fix `config.yaml` to set them
again.

### Names MCParr can't show

Some refusals list names the assistant can use, from your lists or from the app: tags, containers,
categories, quality profiles. A name that MCParr would refuse for what it contains, as described
above, or that it would hide in part, is left out and only counted, as in
`and 1 more that MCParr can't show`. A short user name inside a longer word is not found: with the
user name `alex`, the tag `alex-picks` is left out and `alexpicks` is listed.

## Sonarr, Radarr and Lidarr

Each has its own switch, as [above](#switching-it-on): whether up to 25 episodes, a movie or up to
25 albums of one artist are monitored; the quality profile of a series, movie or artist; its tags;
and a new tag, which a person always confirms. These changes start no search, but the app can
download things because of one:

- **Monitoring** lets release checks grab the item (an episode or album only if its series or artist
  is monitored too).
- **A quality profile** can bring upgrades or other releases. **Tags** steer indexers, download
  clients and delay profiles, so a change can start a download or drop a waiting one.
- **Auto tagging** in Sonarr and Radarr runs on the same save and is not held to your tag settings.
  The answer and the Journal give the number of other tags it changed, except for monitoring a
  whole series.
- **In Radarr**, saving a movie with a queued download can lose the match; the import then waits.
- **A new tag** that stays on nothing is deleted by the app at its daily cleanup.

A name the app has no profile for is answered with the names it has, and a tag that isn't allowed
with the labels you allow, up to 20 of either. Tags follow the lists in
[Tags and containers](#tags-and-containers); these apps store a label in lower case. Sonarr and
Lidarr allow a comma in a label: such a label is one tag, compared whole. A tag change
shows what it adds or removes; its preview and question also say how many others stay. No masking
setting hides a label or a profile name, and a label can hold a person's name. A key, password,
email or address recognized in one is still masked. Monitoring a movie, and any profile or tag
change, is refused for an item whose stored profile the app no longer has.

# Changes

MCParr can make changes in your apps: turn monitoring of a Sonarr series on or off, and
[more in Sonarr, Radarr and Lidarr](#more-changes-in-sonarr-radarr-and-lidarr). Each is off until
you switch it on, is sent at most once and recorded. MCParr starts no search and sends no request
that deletes, stops or moves a torrent or a file.

- **Your apps may download things because of a change.** Monitoring, a quality profile and tags all
  steer what an app grabs.
- **Turning monitoring off does not stop downloads already started.** If one of them fails, the app
  may look for another.

## Switching it on

You need the app set up in MCParr, and an assistant that connects over HTTP. To confirm changes
yourself, it also has to [show MCParr's question](#which-programs-can-show-the-question). If it
can't, no change is made.

1. In **Settings, General**, switch on **Serve MCP over HTTP**.
2. In **Settings, Access**, choose **Make a token** and copy it. It is shown only once. Then
   choose **Edit** beside it, set **Level** to **Local changes** and save.
3. In **Settings, Changes**, switch on **Allow changes**, then **Local changes** for your app,
   then each change you want by its name, such as **Monitor or unmonitor a series**. Save.
4. [Connect your assistant](../README.md#quickstart) over HTTP with that token. If it is already
   connected, give it this token instead and reconnect. If you gave it the
   **Recommended instructions** of an older version, copy the new ones from **Home**: the old ones say
   that it can only read.

After a few seconds, **Refresh** on the Changes page shows what you switched on as offered, such as
**Monitor or unmonitor a series**, and your assistant has its tool, such as `sonarr_set_monitored`.
If not, check the steps above.

To switch it off, turn off any of the three switches, set the token to **Read only**, or revoke it.
Changes already made stay made.

## Who confirms

You do, unless you choose otherwise. Ask your assistant for a change. MCParr then asks you, in the
same conversation. With made-up data, the question about a series looks like this:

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

### Letting the assistant confirm

On the Changes page, under **Who confirms**, you can change **A person** to **The assistant**.
MCParr then does not ask you. It tells the assistant to show you the change first and wait for your
yes, but it cannot check that. **The assistant can make the change without showing it to you.**

Keep your program asking before it runs a tool. If you always allow this tool, nothing may stop to
ask you.

## What each answer means

An answer names your app. Where one names Sonarr here, yours may name another.

| The answer says | What it means |
| --- | --- |
| `The change was made.` | Done. |
| `The question was answered with Do not run.` | The form came back with **Do not run**. Nothing was sent. |
| `The program declined the question.` | Your program said no. Some do so without asking you. |
| `The form came back without a choice.` | Neither **Run** nor **Do not run** was chosen. Nothing was sent. |
| `The confirmation was cancelled.` | The question was closed. Nothing was sent. |
| `Nobody answered in time.` | Nothing was sent. Ask again if you still want it. |
| `The confirmation was answered too fast to be a person's.` | Nothing was sent. Ask again, and read the question first. |
| `A question with this token is still waiting` | Answer it where it is open, or wait for it to run out. |
| `This answer doesn't fit a question that is still open` | Answer the open question. If none is open, ask again. |
| `The target changed since the preview` | The app or what you were changing changed. Ask again. |
| `This change needs a person to confirm it` | Your program can't be asked. See [which programs can](#which-programs-can-show-the-question). |
| `Sonarr refused the change` | The app said no. Look in the app. |
| `Refused by a limit:` | Usually wait, then try again. The answer names the [limit](#limits). If it names the journal or free space, look at **Home**. |

## When something goes wrong

If an answer says one of these, **look in the app** before you ask again.

- `The change may have been made.`
- `MCParr cannot tell whether Sonarr made the change`
- `The change was sent and Sonarr accepted it, but`

Where the app's answer was lost, MCParr reads once more and adds what it found, if it could read
it. That does not show whether your change did it.

If it is already the way you wanted, you are done. If not, ask again after 10 minutes. If
the **Journal** page marks the change **needs a look**, open it and choose **I've looked at it**.

### The journal

The **Journal** page lists each question and change and how it ended, for 90 days unless you set
another time. Look at it now and then.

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
2. Check in each app that monitoring, quality profiles and tags are the way you want.
3. Before you switch it on again, check **Settings, Changes**, **Settings, Access** and the
   `writes` section of `config.yaml`. Revoke again any token that came back.

## What an assistant can and cannot do

Your assistant reads titles and messages that other people wrote. They can try to trick it. So read
each question before you choose **Run**. If the assistant confirms, a tricked assistant can make any
change you switched on, to anything in that app, up to the limits: monitoring, quality profiles and
tags, which can start downloads or drop a waiting release. A new tag is always asked of a person.

Through MCParr it cannot change your settings. But an assistant that can run commands on the
server, read MCParr's data folder or use your signed-in browser can get around all of this.

## Limits

- Each token can make 60 changes an hour and 300 a day, and can ask you 6 questions an hour.
- After a change, or a question that did not end in a yes, what it was about waits 10 minutes: that
  series, movie or artist waits for every change of it, even to undo the last.
- Within an hour, three failures, three noes or three cancelled or unanswered questions pause that
  kind of change for 60 minutes.
- One change takes up to 25 episodes or albums. `writes.limits.bulk_max` in `config.yaml` lowers
  that.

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

## More changes in Sonarr, Radarr and Lidarr

Each has its own switch in **Settings, Changes**, under the app it changes. The steps above are the
same, and so is who confirms, except that a new tag is always confirmed by a person.

| Change | Sonarr | Radarr | Lidarr |
| --- | --- | --- | --- |
| Monitor or unmonitor | a series, or up to 25 of its episodes | a movie | up to 25 albums of one artist |
| Set the quality profile | of a series | of a movie | of an artist |
| Add or remove tags | of a series | of a movie | of an artist |
| Create a tag | one | one | one |

A quality profile is named as the app shows it. A name the app doesn't have is answered with the
names it does have, and a tag that isn't allowed with the labels you allow, up to 20 of either.

The app's own checks can download things because of a change:

- **Monitoring** lets automatic release checks grab the item. An episode or album is grabbed only
  if its series or artist is monitored too. Unmonitoring stops no download already started.
- **A quality profile** can make the app download upgrades or other releases.
- **Tags** decide which indexers, download clients, delay and release profiles and notifications
  apply, so a change can start a download or drop a waiting one.
- **Auto tagging rules** in Sonarr and Radarr run on the same save. The answer and the Journal give
  the number of other tags that changed, except for monitoring a whole series. These rules are not
  held to MCParr's tag settings.
- **In Radarr**, saving a movie that has a queued download can make Radarr lose the match, and the
  import then waits for you.
- **A new tag** that stays on nothing is deleted by the app at its daily cleanup.

A tag change shows the tags it adds or removes and how many others stay, never the item's whole
list. Tag labels and profile names are shown as the app has them, and no masking setting hides them:
a label can hold a person's name, where a request app tags with one.

MCParr refuses a change to an item whose stored quality profile (or, in Lidarr, metadata profile)
the app no longer has. Set one in the app first. A change to one series, movie or artist makes it
wait before the next change of any kind to it (see [Limits](#limits)).

MCParr adds, removes and creates only the tags you list under `allowed` in `config.yaml`; none are
listed at first. A tag under `protected` is never added or removed. Upper and lower case count as
the same, since these apps store a label in lower case. If `protected` can't be read, no tag is
changed.

```yaml
writes:
  tags:
    allowed: [reviewed, keep]
    protected: [do-not-touch]
```

# The web interface

MCParr's web interface is where you add your apps, choose which tools your assistant gets, see
every call it made, and change MCParr's settings. Your assistant can't reach any of this: no MCP
tool reads or changes MCParr's configuration (PRD R7).

## Signing in

The interface always needs a login. There is one administrator, created in one of two ways:

- run `mcparr admin create` (add `--username NAME` for a name other than `admin`), or
- open the interface and enter the one-time setup token. While no administrator exists, each start
  of the server writes a new token to `setup-token` in the data directory (mode `0600`). The token
  is never logged. The file is deleted once an administrator exists, and the setup page is gone
  from then on.

Passwords are 12 to 1024 characters, stored as Argon2id hashes. A session ends after a day without
use, or a week after login.

**Failed logins.** After five failed logins (or wrong setup tokens) from one address in 15 minutes,
that address has to wait. After 30 failures from all addresses together, every address that has
failed waits too. An address with no failures still gets its attempt, so failures from elsewhere
can't lock you out. An IPv6 client is counted by its /64.

**Behind a reverse proxy** MCParr sees only the proxy's address, so every client would share one
limit. List the proxy in `server.trusted_proxies` (addresses or networks, such as
`["192.0.2.10"]`), and MCParr counts the nearest `X-Forwarded-For` address that isn't itself a
trusted proxy. Without that setting the header is ignored, because any client can send it.

Refused logins are written to MCParr's log at most once a minute, with a count of the ones in
between (#12).

While changes are on, every page but **Settings, Changes** says **Changes are on**, with the time
they turn off where there is one, and leads there. It is there only while the running server
offers a change: not while changes are paused, or where the page can't tell.

## Home

**Home** is the first page and the one that opens after signing in. The address of the old Status
page, `#/system/status`, opens it too: Home took in its health messages and its version, running
since and data directory, so Status is gone from the sidebar.

- **A row of figures** at the top: the apps that answer, the warnings and from which apps, the calls
  of the last 24 hours and how many failed, and the tools that are on. A figure that needs attention
  has a warning-colored edge and says why in words; the others stay plain. Each leads to its page.
- **Needs attention** lists one row for each problem: MCParr's own health messages, an app that
  can't be reached, refused its login or has an address not yet confirmed, and the warnings an app
  gives of itself, three for each app and then one line for the rest, inside a list that scrolls so a noisy
  app cannot push the others away. Each row has the severity, the app, a short name for the check, the sentence, and
  a link to the page where it is fixed. The section is gone when there is nothing. **Test** on
  an instance says the same as Home of an app that isn't working.
  A tool that is switched on and cannot be used until an option of its instance is filled in
  (#479) is listed last, labeled *Setup*, with the sentence `stack_health` gives (`incomplete`)
  and a link that opens the instance. It is no error and no warning of the app: the Warnings figure
  does not count it, the app stays *Working*, and when it is all there is, the page reads as fine
  and the section is called *What is missing*.
  A message that is information, as that another server makes the changes, has the severity *info*:
  it is listed after the warnings, the Warnings figure and the sidebar do not count it, and where
  there is nothing else the section is called *Good to know*.
- **Nothing is called fine that is not known.** An app that has not answered this run is never
  counted as answering: its row says *Checking*, with its old result beside it as old and how long
  ago, and after the last try (20 asks, 1.5 seconds apart) *Didn't answer in time*, which counts
  with the apps that do not answer, and the Warnings figure says *not known for* that many. The first two figures say *Checking* until every app has
  answered and MCParr's own status has come.
- **Apps** is a table grouped as the app picker groups them, by name inside a group, with each
  app's version, how long it took to answer and its state: *Working*, *Can't be reached*, *Login
  refused*, *Problem*, *Address not confirmed*, *Switched off*, *Reads files*, or *Checking* while
  its answer is still on the way. A state is a word, an icon and a color, never a color alone.
- **Connect an assistant** has the address of `/mcp` as this browser reaches it, with a copy button,
  a line with the number of tokens and how many expire within 14 days (counts only, with a link to
  [Access](#access)), and the button "Make a token". While `config.yaml` can't be read the card
  says it can't tell whether a token is set, and while `tokens.json` can't be read it says it can't
  count them: neither is "none", and the button is off until the files can be read. The button
  always adds a token beside the others and never replaces one. It opens a dialog that asks for a
  name, an expiry and a level (**Read only** unless you choose another), then goes all the way to a connected assistant:
  1. The token is shown once, with a copy button and the sentence that it is not shown again. A
     browser gives a page its clipboard only over https or on localhost, so over plain http (how
     most people open MCParr at home) the button uses the older way: a field that holds the text for
     a moment, is selected and copied with the browser's copy command, and is gone at once, with the
     focus back where it was. The button says "Copied" only if the browser says it copied. Where
     neither way works, the text is selected, with a line that says to press Ctrl+C. One click on
     the token or on a setup text selects all of it. The token is in force when the dialog shows it:
     the request that makes it returns once the server has applied it, as a save does. Where it
     can't within 8 seconds (the reload is refused), the dialog says it is saved and not in force
     yet, and that the other tokens keep working. Where the list can't be read after the token is
     made, the token is still shown (it is made), and the list is read again.
     Closing the dialog (Escape, the close button or Done) asks first if the token was neither
     copied nor marked as saved, and so do Back, a link to another page, a reload and closing the
     tab. A dialog whose list went stale (another session changed the tokens meanwhile) says so,
     reads the list again and keeps the name that was typed, so a second press works.
  2. "Which client do you use?" offers Claude Code, Codex, Open WebUI, another client and Claude
     Desktop on the same machine, and shows the setup for the choice with the address filled in
     and the token in it, to copy in one go. ChatGPT and the connectors of Claude on the web or in
     Claude Desktop get one sentence instead of a command: they connect from the provider's
     servers, which cannot reach an address on a home network, so they do not work with MCParr on a
     home network with a token.
  3. "Recommended instructions" is a short text for the client's system or project prompt, folded.
     MCParr sends the main points to a client by itself when it connects. The text is kept in one
     place (`web/assistant.py`), and a test checks that every tool it names exists.
  4. "Does it work?" says when a call has come in since the token was made, read from the same
     activity as the Activity page, or how to try one.

  The token lives only in the dialog: it is never in an address, in the browser's storage or in a
  log. The same choice of client is on Home without making a token, with `<token>` where it goes,
  because a token can't be shown again. The commands for Claude Code, Claude Desktop and other
  clients are those of the README. Codex's are from its own documentation, which has the server's
  address in `config.toml` and the token in an environment variable
  ([Codex MCP documentation](https://learn.chatgpt.com/docs/extend/mcp?surface=cli)). Open WebUI's
  are the steps of its documentation: Settings, Integrations, the + beside Connectors under Tools,
  a connection of the type MCP (Streamable HTTP) with the Bearer auth and the token as its key
  ([Open WebUI MCP documentation](https://docs.openwebui.com/features/tools/mcp)). The addresses
  in the commands are quoted for a shell, and the one in Codex's file for TOML; Codex's setup is
  two blocks, the `export` line and the config file.
- **What was it asked lately** counts the calls and failed calls of the last 24 hours, names the
  last clients seen and lists the latest failures with their reason.
- **What may it see** says how many tools are on and which apps show more than their defaults.
- **System** has the version, how long MCParr has run, the state of log export and the data
  directory.

**The log and an app that is down.** Where the connection itself fails (refused, name not found,
network unreachable, timed out, TLS, dropped), the application log has one warning, such as
`Sonarr (shows): can't be reached: connection refused`, at most one a minute for each app and
cause. The next such line says how many there were since. Set the log level to `debug` for the
full error, masked like every line. Other errors are logged as before.

On an install with no app, Home shows three first steps instead of the figures and the table: add
an app, make a token, connect an assistant. The page is there at once, and the states fill in.

**The states of the apps** come from one route, `GET /api/v1/states`, that Home and Instances both
read. It sends the probes of `stack_health` (never the app's own connection test) through the same
clients, confirmed addresses and login gate as a tool call, so an address that isn't confirmed gets
no credential, and a login an app rejected is not sent again. The answer is kept for 60 seconds and
shared: pages that ask meanwhile get it, askers who come while a run is under way wait for that run,
and **Refresh** (`?refresh=1`) asks anew, unless a run began less than 5 seconds ago. Nothing is
sent unless someone asks. A request waits at most 3 seconds, then answers with `checking` for the
apps that haven't answered, and the page asks again; the run goes on without the request that began
it. The answer holds `complete`, `checked_at`, one row for each instance (`state`, `version`, `ms`,
`detail`, the app's name, icon and group) and `warnings`, a list that may be empty, of what the
apps say about themselves (#450, #467), and `setup`, a list that may be empty, of the tools that
cannot be used yet for want of an option (#479, from the configuration alone, no request). It is read by the function `stack_health` uses, beside each
app's status request and in the same run, so an app that keeps such a list is asked twice per run
and no more often than before (Test sends no more). Each entry has the instance, the check's name,
`error` or `warning`, the text and the tool that shows the whole list. The text is masked as
`stack_health` masks it, and shown as text, never as markup. An app lists at most five, then one
entry for the rest. A list that can't be read, or that takes more than 3 seconds after the status
answer, is one entry saying the app is not fully checked, and an app that is down lists none. A
row's `detail` is masked as the application log is.

`GET /api/v1/home` holds the rest of what Home shows. It is made from MCParr's own data and sends no
request to an app.

**Apps' names and icons.** Every page names an app as the app picker does (`Calibre-Web`, not
`calibreweb`), from one list on the server (`KIND_LABELS`). The same list names a neutral icon for
each app, from the Lucide set, saying what it does. No brand's logo is used; an app with no icon
gets a plain box.

## Instances

The Instances page edits `config.yaml` and the credential file for you.

- **Cards** are sorted by name, without regard to case and with numbers in their natural order
  (`radarr2` before `radarr10`). That is the page's order, not `config.yaml`'s. Each card has the
  app's icon, its name, the app's proper name where that says more than the name does, its address
  (or *Reads files* for an app that has none), its state in words and its version. The states are
  those of Home, from the same kept answer, so opening the page sends no request of its own. From 12
  instances on there is a search box.
- **An id** is what the form calls an instance's name, `name` in `config.yaml` and in the docs and
  errors: both are the same. It is what an assistant uses to name the instance. It has 1 to 32
  characters: lowercase letters, digits and hyphens, starting and ending with a letter or a digit.
  The form says so under the field. A name that doesn't fit is refused in those
  words (not as a pattern), the field is marked, and the nearest allowed name (`Radarr 4K` gives
  `radarr-4k`) is offered to take or leave. The words and the suggestion come from the server.
- **A friendly name** (#468) is optional: what you call the instance (`Radarr UHD`), the first field
  of the form. It may hold letters of any language, spaces and common signs, 1 to 60 characters on
  one line, and the form says so under the field. Where there is one, every page shows it first, in
  the page's own color, with the app and the id in gray beside it (`Radarr · movies-uhd`), below it
  where the room is short (Home, the cards, Activity and its Instance filter, the attention list,
  and the health messages MCParr writes, which give it with the id in brackets); where there is
  none, the id alone, as before. Typing it in a new instance offers a name from it (`Radarr UHD`
  gives `radarr-uhd`) until you type an id yourself. Two instances can't share a friendly name, and
  one can't be another instance's name. Names that look alike count as the same: another case, full
  width letters, extra spaces. It is shown as text, never as markup, and has no `<` or `>`, so it
  cannot hold the marks of a fence in an assistant's answer. It has no invisible character either,
  except the joiner inside an emoji such as a family. It is not fenced, since it is the operator's
  text and not an app's.
  A stored password or key can't be saved in it, in any case or encoding the pages would hide (an
  HTML reference, a JSON escape, `%2d`): the form refuses it at the field, with the words "This name
  contains a stored password or key, so it would be hidden everywhere", and doesn't repeat it or say
  whose it is. A stored user name or an address is no reason to refuse. In a `config.yaml` edited
  by hand, the pages show such a name hidden, and the form leaves the field empty with a sentence. A held user name that is
  the whole friendly name stays readable, as an instance's name does, and one inside a longer
  friendly name is hidden. Changing it changes nothing else: not the credential, the confirmed
  address, a setting or an old Activity entry. An assistant sees it too: `stack_health` gives each
  instance's name and friendly name, and the answer that asks which instance to read lists both (a
  quote or backslash in the name is escaped there), but a tool takes the id only. In `config.yaml`
  it is `friendly_name:` on the instance.

- **A list of names an app can give is chosen with checkboxes** (#503). For a Docker instance, the
  containers whose logs `docker_logs` may read (`log_containers`) are listed by name, each with a
  checkbox. All containers on the Docker host are listed, not only media services, and the text at
  the top says so. The names come from Docker with the request `docker_containers` already sends,
  so the socket proxy needs no new permission. Nothing is checked in advance, in no group, and
  there is no "select all", since a log can hold more than its owner expects. They are in three
  groups, each with its count: **Checked**, **Media services** and **Other containers**, and a
  group with no entries doesn't show. A media service is a container that runs an app MCParr knows.
  The server decides from the container's image first, then its Compose service, then its name,
  using the names of MCParr's own apps (and the image names a few of them declare, such as Plex's
  `pms-docker`, or the `arch-` and `vpn` of builds named `arch-radarr` or `radarrvpn`), so a new
  app joins by itself. Only whole names count, so `sonarr-exporter` or
  `my-plexiglass` is an other container: where it's in doubt, it's an other container, and nothing
  is lost, since it's listed all the same. The image is used and not shown. More than ten other
  containers are folded, with their count, and open when a search finds some in them. The search
  goes over every group, and the checked ones always show. A container that isn't running has a
  small gray *stopped*. The names are read from the saved address: where the address in the form
  has been edited and not saved, a sentence says so. The count of the checked is read out to a
  screen reader, and shown to the eye by the heading. A checked container that Docker doesn't list any more stays, marked *not
  found*, until it is unchecked, and a save never drops a name unseen. Where the names can't be read
  (the instance is new and not saved, or the proxy doesn't answer) the page says so and a name can
  be typed, one at a time. With **Show advanced** the JSON field stays, and follows the boxes.
  `config.yaml` keeps the same list. Another option that is a list of names can use the same part
  of the page: a kind names the request that lists them (`choices` on the kind).
- **A wrong field is marked where it is** (#558). When Save or Test is refused, each field that is
  wrong gets a red border and its sentence under it, and the focus goes to the first one in the
  page's order (address, credential, options). A screen reader is told which field is invalid and
  reads its sentence with it. A mark goes when its field is changed. In an app's form, why it
  failed is also said beside **Save**: the field's sentence, or how many fields need a change. A
  problem that belongs to no field is said there too. That foot of the form stays in the window as
  you scroll. A refusal that arrives after you changed a field leaves that field alone; if every
  field it names has changed, the line says "The form has changed since: save again." The
  browser's own checks are off on this form, so its
  bubble never stands in for a sentence of ours. One wrong field does not hide another: a wrong or
  taken id, a blank credential and a value the page cannot read are marked by the same press. Where
  the page cannot read a value, it asks MCParr what else is wrong; that check writes nothing and
  sends nothing to the app. Settings, General marks each wrong field the same way, a text field as
  well as a number, and names it as the page labels it. Two checks can still come later. With no
  list of allowed origins, the default one is made from the port, so this page's origin is checked
  once the port is right. An environment variable or a file that a credential names is read only
  once the rest of the form is right, and what is wrong there is said beside **Save**. A
  credential that comes from an environment
  variable or a file has no box in the basic view, so its sentence has a **Show advanced** button.
  When the address is refused the form does not say where Test would send the credential. The
  sentence of a credential field never holds what was typed in it.
- **Check a log** (#480). In a saved Docker instance, a box under the container list reads the last
  500 lines of one container's log, now, and counts what MCParr would hide: tracker links, links
  with a login, email addresses, IP addresses, and other values (keys, tokens, passwords, cookies).
  Any container works, ticked above or not, and the result says whether an assistant can read it.
  Only counts reach the page: no line, no value and no piece of one is sent, saved or logged. Lines
  that the app itself already hid with `[REDACTED` are counted apart. The check stops after 15
  seconds, and then says how many of the lines it reached. The counts are a help, not a promise: a
  value in a form MCParr doesn't know is not counted. The result is gone when the form closes. The
  check takes a Test's place in the rate limit and saves nothing.
- **Add instance** lists the apps MCParr reads, in groups (Arr apps, Downloads, Media, Books,
  System). Type to filter. An app is also found by the other names it covers (Overseerr and
  Jellyseerr for Seerr).
- A credential you enter is kept in the credential file and never shown again. The form only says
  that one is set. A credential can also come from an environment variable or a file.
- **Test** sends the app's read-only probe (listed in [Services](services.md)), never the app's
  own connection test. For an
  app read from files, it checks the files are there and readable where MCParr runs, and that a
  folder option names a folder. Since Test
  sends a request to whatever address the form names, it's rate-limited: 60 per client address in
  ten minutes, and 4 at a time.
- **A credential only goes to an address you've confirmed.** Saving a new instance, URL or name, or
  a credential from another source, confirms the address you save, and asks for no password. A line
  above the buttons names the address first: Test sends the credential there, and Save confirms it. An address you
  changed by hand in `config.yaml` shows **not confirmed**, and MCParr sends it no credential until
  you open the instance and click **Confirm address**. That button does nothing else, and Save
  doesn't do it for you, not even when you type a new value for a stored credential. Test still sends
  the credential to an unconfirmed address, and confirms nothing.
  What this gives up: someone at a browser that's signed in, or who has taken its session, can
  point a stored credential at another server. They can also name an environment variable or a file
  as a credential's source and send its value to an address of their choice, by Test or by saving an
  instance, make a new MCP token, add a log destination, and change the allowlists, the trusted
  proxies and the address the server listens on. A file source may not read one of MCParr's own
  files (`credentials.json`, the database, `config.yaml`, the setup token and their backups and
  temporary files): the form and a hand-edited `config.yaml` are both refused, with a sentence that
  says so. A key file you keep in the data directory is still read. A session ends after a day idle or
  seven days, and signing out ends it. Serve the page over HTTPS, and keep MCParr behind a login you
  trust: the Origin and CSRF checks and the limits on sign-in attempts do the rest.
- **A rejected login is not sent again** (qBittorrent bans an address after repeated failed
  logins). If Test says a login with this credential was rejected, fix the cause first: a wrong
  password, or a reverse proxy or a host check that refused it. Then click **Send one login again**
  under the result. MCParr sends one login, and forgets the rejection
  only if that login succeeds. If the app rejects it, bans the address or doesn't answer, or the
  retry is cut off before the login is accepted, the credential stays withheld. Two retries sent at
  once send one login, unless the first succeeds: then the second logs in too, with the credential
  that just worked. A retry sent while another's login is still unanswered is withheld if that login
  is rejected, sends its own if that login ends with a ban, an error or no answer, and logs in too
  if it succeeds. A new credential needs no retry.
- Some apps have options below their credentials, such as a folder to read or the time zone of
  Tdarr's server clock, or which person a local Seerr account is. [Services](services.md) says what
  each one is for.
  The local accounts of a Seerr instance (#611) show only with **Show advanced**: two boxes per
  account, its Seerr user ID and the person code, with **Add account** and a button to remove each
  row. A row with both boxes empty is dropped; a refused box is marked like any other field. The
  basic view saves the rows as they are.
- **Show advanced** (remembered in the browser) lets you choose where each credential comes from:
  stored by MCParr, an environment variable, a file, or not set. The basic form shows one field per
  credential. Either way, `config.yaml` accepts every source.
- **A save keeps a stored login** you didn't touch. To remove an optional one, turn on **Show
  advanced** and set its **Source** to **Not set**. A required login can't be removed. A change to
  an environment variable or a file removes the stored value too. The page warns you before such a
  save. To change qBittorrent from a user name and password to an API key, or back, type the new
  one with **Show advanced** off. Saving replaces the stored one. If the old one comes from an
  environment variable or a file, turn **Show advanced** on and set it to **Not set**.

**Saving.** Each change is checked the way a start would check it before it's written, and the
previous file is kept as `config.yaml.bak`. Saving rewrites `config.yaml`, so **comments in it are
not kept**. If `config.yaml` changed since the page loaded (by hand, or in another tab), the save is
refused: reload and try again. If `config.yaml` has an error, the page shows it and saves nothing
until you fix it by hand. Mount the data directory, not `config.yaml` alone.

**Changed credentials.** When you change a credential, MCParr keeps removing the old value from
every answer for 30 days, because an app's own logs may still hold it (a failed login
written before the change, say). Set the number of days in `server.changed_credentials_held_days`,
or 0 to turn this off. That holds for a credential MCParr stores. An old value from an environment
variable or a file is held in memory only, so a restart (an upgrade, say) ends its hold. Old values
are never sent to an app. Deleting an instance drops its old values at once.

**Tested credentials.** A credential that **Test** uses and no instance has now (one you typed in
and never saved, say, or the old value of a changed credential) is removed from every answer for the
same number of days from the Test, because the app may have logged it (#281). So an old value that a
Test uses is held from that Test on, even when its own hold would end sooner. It is held in the
memory of the server process only and never written down, so a restart ends its hold, and a
`mcparr --stdio` process on the same data directory doesn't hold it. MCParr holds the last 32 values
tested this way.

## Tools and Masking

The **Tools and Masking** page has one drawer for each app, closed at first. A closed drawer is one
row: the app's name, whether it has an instance, how many of its tools are on ("3 of 4 tools on"),
and, in orange, what it shows beyond the defaults ("shows addresses"). A drawer that has a change
you haven't saved says how many. Open, a drawer has two parts:

- **Tools.** Each tool has a switch, a description and the exact requests it may send: method, path,
  query and body. A tool that reads files instead of calling an app says "reads a file". The list is
  built from the same list MCParr enforces, so it can't show more or less than MCParr actually
  sends (#23). **All tools of this app** switches every tool of the app and changes nothing in
  Masking. A tool that is switched on is offered only while an enabled instance of its app exists.
- **What the assistant sees.** One setting for each kind of value that the app's answers can hold,
  **Masked** or **Shown**, with the default beside it.

The tools that read several apps at once, `stack_find` and `stack_health`, belong to no app. They
have their own drawer, **Across apps**. They never show more than the defaults, whatever an app
shows in its own tools. The warnings of an app in `stack_health` are also hidden where that app's
setting hides them.

**New tools** (on or off) is what a tool does when you haven't set it yourself, and so what a tool
added by a later release does. A tool you have set yourself keeps its setting when New tools
changes. The page marks a tool "kept as set" only when its own setting equals New tools, since that
is the one case where it won't follow a change.

The explanations at the top are folded under **How this works**, open the first time you see the
page and closed after that. Apps are listed alphabetically by their shown name, without regard to
case, with **Across apps** last, and an app with no instance is muted, since it offers nothing.

**Finding your way.** The search finds an app or a tool by name or description, and opens what it
finds. The filter keeps all apps, the apps with an instance, or the apps that differ from the
defaults. **Open all** and **Close all** do what they say, and the page remembers which drawers are
open until you reload it. A drawer's content is in the page when it is closed, so the browser's own
search finds text in it.

**Saving.** The tool switches are the `tools` section of `config.yaml` (`default`, and `overrides`
per tool), and the masking choices are its `masking` section. One **Save** writes both. It is one
request (`PUT /api/v1/apps`) that checks each part as its own route always has, and then writes
`config.yaml` once and logs the masking changes with that write, so the file and the log of changes
hold both parts or neither. If a part is refused, or `config.yaml` changed since the page loaded
(by hand, or in another tab), nothing is saved, the page says so, and your changes stay on it until
you Refresh. The count of unsaved changes is in the toolbar, and leaving the page, or closing the
tab, asks first. The older routes (`PUT /api/v1/tools` and `PUT /api/v1/settings/masking`) still
work and save one part each. The old addresses, `#/tools` and `#/settings/masking`, lead to this
page, and the second scrolls to the masking notes and the log of changes at its foot.

A save has applied in the server when it returns. If it can't be applied then (the log of changes
can't be written, it can't be read, or it takes over 8 seconds), the page says it is saved and not
yet applied, for both parts, and Home says why, under **Needs attention**. MCParr keeps the old
setting meanwhile, and applies the saved one by itself within a few seconds unless the file itself is the cause: a file
that is refused stays so until it is changed. The answer to a save does not wait for MCP clients to
be told. A `--stdio` process finds a change within its poll of 2 seconds. MCParr tells its clients
that the tool list changed, over stdio too, but a client decides whether to ask for it again: Claude
Desktop took a newly switched-on tool up only after a restart (observed on 2026-12-24), so restart
the client if a tool you switched on is not offered.

A switch for a tool this MCParr doesn't have (one an upgrade renamed or removed) stops startup
(R6). When that's `config.yaml`'s only problem, the Tools and Masking page names those tools and
offers to remove their switches.

## Activity

The **Activity** page lists every tool call, with its arguments redacted, and filters by tool,
instance, outcome, reason and token. The Token column names the bearer token an HTTP call came
with, by the name it has now: a token renamed later shows its new name on its old rows, a revoked
one shows its last name and "(revoked)", and a call over stdio shows "none (stdio)". A call
recorded before tokens were kept shows nothing, which is not "none". The Token filter lists the
tokens by id, so a name reused for another token is a separate entry (two with the same label are
told apart by the start of the id). Results aren't kept. A Test from the Instances page is logged
too, with its outcome, the reason's word (below) and the short reason the page showed (such as
`request failed (HTTP 401)`).

**Why a call failed.** Beside the outcome of a call that failed, Activity shows one word, the
reason, and the Reason filter lists the words that are in your records. The words are MCParr's own,
from a fixed list, and are chosen from the kind of failure and never from what an app said, so a
reason holds nothing from an app and has nothing to mask. A failure that fits none is `internal`,
and its cause is in the application log. A call recorded by an earlier release, and a call that
succeeded or was cancelled, show none. The same word is in the web API (`reason`, also a filter of
`GET /api/v1/activity`) and in the log export ([format](log-export.md)).

| Reason | What happened |
| --- | --- |
| `unreachable` | MCParr could not connect to the app, or the connection broke while it read the answer. |
| `timed out` | The app, or the whole call, took longer than MCParr waits. |
| `waited` | The call waited for another instance with the same login, whose login was not answered, and its own time ran out first. This app was not asked. |
| `refused` | The app rejected the login or the key (HTTP 401 or 403), MCParr sends no login because the same credential was rejected before, or the account can't be used by MCParr, such as one with two-factor sign-in. |
| `not found` | The app answered 404, or what the call named is not there: a container, a library, or an item. For a tool name, one that MCParr has never had. |
| `unknown instance` | The call named an instance that doesn't exist or is switched off. |
| `not confirmed` | The instance's credential is not yet confirmed for its address, so nothing was sent. |
| `bad arguments` | The arguments didn't fit the tool (no instance named where there are several, say), or named something the instance doesn't allow. |
| `too large` | The answer, or the result, was bigger than MCParr returns. |
| `switched off` | The tool is on MCParr's list but switched off on the Tools and Masking page, or its service has no enabled instance. |
| `unexpected answer` | The app answered, but not in a form MCParr reads: a redirect, text that isn't JSON, a login answer it doesn't know. |
| `app error` | The app answered with another HTTP error (a 400 or a 500, say), or MCParr is not logging in for a while after a login that failed (with an error, a timeout, a 403 or an answer it doesn't know). |
| `unreadable` | A file or folder MCParr reads for the instance could not be read. |
| `stopped` | MCParr was stopping, so the call was ended or was not started. Run it again once MCParr is up. |
| `internal` | Anything else: a fault in MCParr, or a failure with no word of its own. |

A Test from the Instances page uses the same words. Its log line, and its answer in the web API
(`reason`), carry the word for the failure the page shows.

Under each client's name, Activity shows how the call came: `stdio`, or `http` and the client's
address after `server.trusted_proxies` (an IPv6 address is shown whole, an IPv4-mapped one as its
IPv4 form). The address is parsed, not free text, so the redaction below doesn't hide it. A call
recorded by an earlier release shows neither (#324). The address is kept in `mcparr.db` with its
Activity entry, so it's removed with the entry after the activity retention period
(`server.activity_retention_days`, 30 days by default). No MCP tool returns Activity or the address,
and log export doesn't send the transport or the address. See
[MCP over HTTP](install.md#mcp-over-http) for what `server.trusted_proxies` changes.

**What the redaction hides.** Free text, such as log lines and error bodies, passes through a
value-shape redactor. It is a backstop, and it over-redacts on purpose. A long hexadecimal run or
a random-looking token is hidden even when it is public, such as the file name of a CDN image or
a session or job id, and so is an IP address, loopback included. That is why the startup line
says in words which addresses the server listens on. Over-redacting never leaks anything, it only
hides, and an allowance for one format would loosen a safety pass for a cosmetic gain, so I keep
it as it is.

**A passkey in a download link.** A tracker's download link often has the passkey in its path
(`https://tracker.example/download/123/<key>`). In autobrr's errors, no link's path is shown. In
other text, a run of 16 or more letters and digits in the path, query or fragment of a link is
hidden when a part of its path has `download`, `torrent` or `rss` in its name (`rssdownload.php`,
`getrss.php`), or is `dl` or `d`, unless the run is digits alone or reads as words, as a release's
name or a file's name does. The link may have no scheme, and its host may be an address or a name
that another rule hid first (a marker is read as a host, with its port, in brackets or numbered, and
so is a held host with no dot), may sit in the query of another, and may be percent-encoded (any
number of times) or JSON-escaped, also in JSON in JSON, and nested in other links: a cut is safe at
1 to 5 levels of nesting, each encoded 0 to 4 times, and past 6 levels the query is read as key runs
only. Some keys are not recognized: one of fewer than 16 characters; one written in pieces joined by
dots (a part with dots is a name, as a release's is); one that a `-`, `_`, `&` or `%` splits into
pieces under 16 (`fake-api-key-0000` reads as a slug); one that reads as words (share still shown,
in percent, at 16, 20, 24, 32 and 40 characters, of 5,000 made-up keys each: small letters alone
3.68, 1.44, 0.66, 0.16, 0; small letters and digits 1.10, 0.36, 0.14, 0, 0; hex 0.58, 0.06, 0.02, 0,
0; mixed letters and digits 0.02, 0, 0, 0, 0; mixed letters alone 0.38, 0.10, 0.02, 0.02, 0;
capitals and digits, Base32 and capitals alone 0 at every length); one made of short capitalized
chunks, which cannot be told from a title (more than half show); one in a path with none of those
words, in a link's host, or in a link inside a link's path; one in a link broken over two lines; and
the front of a key in a line that another program cut. A title written as words, each with one
capital and two small letters or more and at most 15 letters, is read as a name (5 of 20,000 random
mixed-letter keys read as one). A run of 16 or more capitals is never read as a word. A lower-case
word with few vowels may be hidden. Of 3,997 names of 3 to 5 random dictionary words, 14 (0.35%)
were hidden, and a lower-case word of 4 or more consonants in a row does not read as a word. A last
part ending in `.torrent` or `.nzb` names a download whatever comes before it. 540 realistic lines
(names of films, series, books and music below `/downloads/`, `/data/torrents/`, `/media/`, `/rss/`,
release assets and docs links) did not change. Measured times: 3,000 nested links 0.06 s, a text of
20,000 links 0.09 s.

**A release's name in autobrr's errors.** An error of a failed push repeats the release's name, and
`autobrr_releases` returns that name in its `name` field. The name is shown in the error as the
field shows it, where it stands as written. A value that MCParr stores (a key, an IRC nick, a user
name) in the name is hidden, and so is a host or key that stands beside it. A host name written
inside a longer name that MCParr does not store is shown, as the field shows it. A name that is a
host name from end to end (`Some.Show.WEB`, letters and dots alone) reads `[REDACTED-HOST]`.

**A login in a link's path.** IPTV providers put the user name and the password in the path of a
stream link: `http://tv.example.net:8080/live/USER/PASSWORD/12345.ts`, with `live`, `movie` or
`series`, and `/timeshift/USER/PASSWORD/60/START/12345.ts`. Both parts are hidden when the word is
followed by two parts and then a part that starts with a number, with or without an extension. Only
the parts up to that one count: what follows it never matters, whatever it holds (`1.ts.`,
`1.ts&quot;`, Kodi's `1.m3u8|Referer=http://a.example/x/y`). The number must not run on into letters
(`1abc`). The link must have a host (with or without a scheme) or be the path of a request after an
HTTP method (`GET /live/USER/PASSWORD/1.ts`). A path in a file system has neither, so it is left
alone. In a query, a user name parameter is hidden when the same query has a password, key, token or
secret parameter, in any order and also encoded, or a `p` right beside it (`?u=U&p=P`), unless both
values are digits alone (`?user=5&p=2`); a `p` anywhere else is a page and stays readable, and also
in a path with no host (`/get.php?username=U&password=P`). A text cut in a link has the user name of
its query hidden, and the parts after the word in its path, also when the cut falls on a backslash
or on a begun escape (`\\`, `\\u00`). Not recognized: a link with no word in front
(`/USER/PASSWORD/12345` looks like `/user/repo/123`); a user name in a query with no secret beside
it (`player_api.php?username=U`); a bare path with no method and no host; words other than the four;
a stream number that is a held value. A link with a host that has the shape is hidden whatever its
parts are: `https://host/live/1/2/3.ts` of a camera and `https://host/hls/live/123/segment/45.ts`
change although they hold no login. **What to do:** leave a container that works with such links,
such as an M3U proxy, out of the list of containers `docker_logs` may read, since a form not listed
here is not hidden.

## Journal

**Journal** is the record of changes: what MCParr asked, sent and refused, changes to the settings
for changes, and token levels set or changed in this interface. A fresh install's journal is
empty.
[Changes](changes.md#the-journal) says more.

The newest entry is first, with **Load older entries** below and filters by event and by **Needs a
look**. An entry opens to its steps, with the values as they were stored, masked. A change of
settings names changes, lists and limits as the Changes page does. A change that MCParr no longer
has is named by its tool. A refusal by a limit names the limit.
MCParr's short notes are shown as sentences; one the page does not know is shown as stored.
**Check the journal** reads the whole record and says whether it holds together. **I've looked at it** marks a
change whose outcome is not known. It changes nothing in the app. After a backup was restored on
purpose, the page has a button to say so. An altered or damaged journal has no repair here: restore
a backup of the data folder from before it happened.

## What your assistant sees

The **Tools and Masking** page has one setting for each app and each kind of value that its answers
can hold. *Masked* means that your assistant reads `[REDACTED]` in its place, and *Shown* that it
reads the value itself.

| Kind of value | At first |
| --- | --- |
| Passwords, keys and tokens that MCParr stores | always masked, with no setting |
| Addresses and some host names, email addresses, user names, IRC nicks, device names | masked |
| Folder and file paths, tracker and indexer names, display names | shown |

A person's `person` code (`pn-` and nine letters) shows whether display names are masked or shown:
it is made from the user's media server account id with a secret of the installation, is the same in
every app, and is not a name or an id (how it is made: docs/services.md, "A person's code").

Credentials are said once, at the top of the page, since no app has a setting for them. A change
applies when you save it. The page keeps a log of the changes, which can't be edited, with how long
ago each was made and the exact time on hover. The settings are the `masking` section of
`config.yaml`, and only what differs from the default is written there. A save on the page drops comments from the file:

```yaml
masking:
  services:
    qbittorrent:
      address: show        # its addresses may be read
    radarr:
      file_path: mask      # its folder paths may not
```

An answer from an app that shows more than its defaults begins with a line that says so. The tools
that read several apps, `stack_find` and `stack_health`, mask as the defaults do and show nothing
more, whatever an app shows in its own tools; in `stack_health` the warnings an app reports about
itself are also hidden where that app's setting hides them. Activity,
MCParr's log and the log export always hide passwords, addresses, email addresses and user names,
whatever you choose here. [What each app can hold](services.md) is listed for each of them. MCParr
also hides credentials that it doesn't store, where it knows them by their form, but it can miss
one.

**Numbers and Lookup.** When your assistant connects over HTTP, the placeholders have numbers:
`[REDACTED-IP-1]` is the same address in the answers of every app, and `[REDACTED-IP-2]` is another.
A user name that MCParr holds has one number in every app too (`[REDACTED-USER-1]`), so the same user name in two apps' results reads the same.
A device's name ("Living Room TV", in the sessions and histories of Plex, Jellyfin, Emby, Tautulli and
Tracearr) is masked at first, since it often holds a person's name, and reads `[REDACTED-DEVICE-1]`,
so two plays on one device can be told from plays on two. The Device names setting shows it.
So your assistant can tell that two apps talk to one machine without learning which. To find out
yourself, paste the placeholder, or the sentence with it, into the **Lookup** page. It shows the
value, the apps it was seen in and when. The values are kept in memory only and are gone after a
restart. A password is never kept. A client that starts `mcparr --stdio` gets placeholders without
numbers.

## Settings

**General** edits the `server` section of `config.yaml` and changes the administrator's login. The
HTTP transport's bearer tokens are under [Access](#access). A page with unsaved changes asks before
it is left by a link, the back button or a reload. Only changing the username or the password asks
for your password again. Every other change applies when you save it.

- The bind address, port and URL base apply at the next restart. New retention periods apply at the
  next hourly prune. Everything else applies at once.
- A change that would lock out the page you're using (its host or origin left off the allowlists)
  is refused.
- Changing the login ends every other session.
- Settings that come from environment variables (`MCPARR_ALLOWED_HOSTS`, `MCPARR_ALLOWED_ORIGINS`,
  `MCPARR_BIND`) are shown read-only, since the environment wins.

- **Snapshots of the apps** (`server.keep_snapshots`, on by default) lets `stack_timeline` answer
  "what has changed since yesterday?" for versions, warnings, whether an app answered and which
  containers are gone. See below.
  Turning it off and saving deletes every snapshot at once. The page says so before you save.

**Snapshots of the apps (#537).** A call of `stack_health` or `stack_timeline` keeps one small
snapshot of each app it probes, at most once in 6 hours for each, in `mcparr.db`, table
`app_snapshot`. It is made from the probe and the app's own warnings list, which `stack_health`
sends anyway, and for Sonarr, Radarr and Lidarr from one more request, the root folders
(`GET .../rootfolder`, which their storage tools read too), and for Docker from one more, the list
of containers (`GET /containers/json?all=true`, which `docker_containers` sends too; not sent where
that tool is switched off). Those are sent only when a snapshot is
due: an app with a snapshot younger than 6 hours is asked for nothing. `stack_timeline` takes a
snapshot of an app whose last one is 6 hours old or more (or none), beside its other reads and in
a time limit of its own (4 seconds; an app that does not answer in it is noted as not given, asked for again after an hour and never reported as a change of the app; the database gets one second in all for reading and keeping looks, then the answer goes without), so a slow app costs the answer nothing; it compares with what
it has just read. With the setting off it asks the apps for nothing for this. What a snapshot holds:

- the time, and whether the app answered;
- its version, as it is if it has the form of a version (digits and dots, with a short suffix), else
  a keyed code of it;
- the number of warnings and of errors, where the list was read;
- one keyed code for each warning (up to 50): a hash of its level, source and text;
- for Sonarr, Radarr and Lidarr, for each root folder that answers (up to 20): a keyed code of its
  path and the free bytes there, never the path. `stack_timeline` says "free space down by 1.2 TB
  (to 3.4 TB)" where it fell by at least 50 GB and at least a tenth of what the place had. A media
  stack's ordinary downloads move tens of gigabytes, so a smaller fall is noise on a big disk, and
  50 GB alone would call every download on a small disk a trend, so both must hold. Root folders
  whose figures agree within half a percent at both looks, of one app or of several, are probably
  one disk and make one line, which says so. The place
  itself is not named: the line names the storage tool that shows it.

  `stack_timeline` also says how much was free at each app's latest snapshot, with the time of that
  snapshot ("3.4 TB free at 2026-12-25 02:00Z"): a stored figure, at times hours old, for which
  nothing is asked of an app. Figures within half a percent of each other, of one app or of
  several, are probably one disk and make one line, which has the newest snapshot's figure and
  time; the line with the least free space comes first, at most ten lines. An app has no line if
  its latest snapshot holds no free space, if this call asked it for something and the read failed
  or timed out, if it did not give a snapshot that was due in the time a call had (which is noted
  until it gives one), if its address has changed since, or if its storage tool is switched off. An
  app that failed to answer while its snapshot was less than 6 hours old leaves nothing stored: if
  this call does not ask it anything that fails, its line shows the snapshot's figure and time.

  An app whose storage tool is switched off shows no free space figure anywhere in the answer:
  neither here nor in the line about a fall, and a shared disk names only the apps whose tool is
  on;
- for Docker, for each container (up to 500), two keyed codes: one of its name and one of its id,
  never the name, the id, the image or anything else of it. A longer list, one that did not come
  whole (a failed or slow request, a row without a name or an id, Docker not answering its probe)
  is not kept at all, since a part of a list would read as removals. `stack_timeline` compares two
  such lists and says which containers were removed "between" the two snapshots' times. A container
  made anew under its name (also while Compose is replacing it) is not removed, and a renamed one
  keeps its id; one renamed and also made anew between the two can't be told from a removed one,
  and the answer says so. A container that takes the name of a removed one hides that removal.
  Nothing is said where no container of the earlier list is in the later
  one (it may be another Docker behind the address, or all were made anew), where the address or
  the secret changed, or where `docker_containers` is switched off. A container made and removed
  between two snapshots is not seen, nor is one removed since the latest. A proxy that starts to
  hide some containers from the list makes them read as removed. Names are **held in memory only**:
  a removed container is named if this MCParr process has listed it since it started (at most 1,000
  names for each Docker), masked as the settings are when the answer is made; otherwise only the
  number is given, as after a restart. They are dropped when the Docker is removed or switched off
  in the settings, or snapshots are. A container that the call itself lists is not said to be
  removed; where the call could not read the whole list, the answer says that one named as removed
  may be there again. A list that hangs can add up to 3 seconds to `stack_health`, as the other
  lists read for a snapshot can;
- a keyed code of the instance's address, so a look at another address is never compared with an
  older one: the older ones are deleted when one at the new address is kept;
- the instance's kind and name, as you set them;
- for an app that didn't answer in time, only that, with the time and the address code.

A keyed code is an HMAC-SHA256 under a key derived from the installation's secret (the way person
and download codes are made, with a label of its own). Reading the database file does not let anyone
test a guessed warning against it without the secret. If the secret is replaced, old codes no longer
match, and so does the address code: the older looks are deleted when the first look under the new secret is kept, and an app is not compared again until it has two looks under it. No title, name, path, id or message of an app (of a
container's name and id only the keyed codes), and no free disk
space (but the root folders') or other number of an app, is kept, and a test reads the database
file to check. At most one snapshot per app in 6 hours for 30 days is 120 rows each. Measured with
25 apps, each with two warnings and two root folders (the most it keeps), 3,000 rows added about
490 KB to the database file. A Docker's containers add to that: measured over the same 120 snapshots,
30 containers added 74 KB and 500, the most kept, 1.2 MB (about 10 KB a snapshot).

A snapshot taken by an older MCParr has no list of containers, so removals are first told between
two snapshots taken after the upgrade. Going back to 0.6.2 needs nothing done: it does not read the
list, and deletes it with its snapshot.

Snapshots are kept 30 days. An instance that is removed or renamed loses its snapshots at the next
hourly prune, and turning the setting off in Settings deletes all of them when you save, their
codes in the database file included. If another process is reading the database at that moment, the
codes can stay in its write-ahead log until the next hourly prune. If you
switch it off by editing `config.yaml`, they go at the next hourly prune, and none are taken after
the change is read. An app's snapshot is a note of how it was at the time of a call, not a record
between calls: a stack nobody asks `stack_health` or `stack_timeline` about gets no snapshots, and `stack_timeline` then
says which apps it could not compare.

### Access

**Access** lists every bearer token of the HTTP transport with its name, its level, when it was
made, when it expires and when it was last used, and has the buttons to make, edit and revoke one.
No password is asked for any of it: you are signed in, and an assistant can never list, make or
change a token.

- **Make a token** asks for a name (1 to 24 lower-case letters, digits, dots, dashes and
  underscores), an expiry (never, 30 days, 90 days, 1 year, or a date, which is the end of that
  day in UTC) and a level (**Read only** unless you choose another), then shows the token once.
  There can be 32 tokens. A name in use is refused in the dialog before anything is sent.
- **Edit** holds the name and the level. One Save makes one of the two changes. A rename changes
  the name and keeps the token itself and its id, so nothing that uses it needs to change, and
  Activity shows the new name for its past calls. It also sets the level back to **Read only**,
  which the dialog says before you save.
- A token's **level** says how far it may go: **Read only** or **Read and write**, and, where this
  version has a change that searches or approves, **Read, write and search**. **Read and
  write** lets it ask only for the changes switched on under Settings, Changes, and each still asks
  as set there. A level above read-only is recorded in the journal first. Where the journal can't
  record it, no token is made (a read-only one still can be), and no level is raised. The token
  named `default` always stays read-only. A level in `tokens.json` that cannot be read counts as read-only, and
  saving the token's level writes it again.
- **Revoke** says what it cuts off before it does: when the token was last used, and by which
  client and from which address where Activity knows (otherwise that it is not known), and how many
  sessions are open with it, or that this is not known. A revoked token is refused at the next
  request, and an open response ends at its next message. Other tokens keep working. The token
  named `default` is the one made before tokens had names; it can be revoked like the others, and
  the dialog says what that means for going back to 0.6.1.
- A token that expires within 14 days, or has expired, is marked in the list. A token that was
  never used says "never used", and where the use could not be read the list says "not known",
  which is not the same.
- Every change names the version of the list it was drawn from. If the list changed since the page
  read it (another session, the command line), nothing is written, the dialog says so and reads the
  list again.

**Logging** adds, edits, switches off and removes [log export](log-export.md) destinations, and
shows each one's health. A change applies when you save it, with no password. **Test** sends one
test record to the destination.

**UI** holds the theme and the date and time formats. They're kept in the browser, not on the
server.

### Changes

**Changes**, under Settings, is where you switch changes on ([how](changes.md#switching-it-on)).
At the top: **Allow changes**, when it turns off, what the running server offers, and **Turn
everything off**, which saves at once. Below, one line for each app says **Off** or how many of its
changes are on; open it for a switch for each change, **Who confirms** (**Me** is the default,
[what that means](changes.md#who-confirms)) and the tags or containers it works on. Protected tags
and limits are under **Advanced**. Other settings apply when you save, with no password. After you
confirm a restored backup, changes pause for a while, and this page and Home say until when.

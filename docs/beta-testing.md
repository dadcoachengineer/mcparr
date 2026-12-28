# Beta tester guide

Thank you for trying MCParr. A beta test is most useful when it covers a stack we have not seen. Set
it up from the [README's quickstart](../README.md#quickstart) alone, ask it real questions, and tell us where it
helped and where it fell short.

## What MCParr does, and doesn't, while you test

MCParr reads. Each tool that reads sends the read-only requests listed for it on the Tools and
Masking page, and each app's Test sends that app's read-only probe, listed in
[Services](services.md). The one exception is the [change](changes.md) you can switch on, whether
Sonarr monitors a series. It is off unless you switch it on, and you do not have to for a beta
test. MCParr sends nothing else. No request of MCParr's makes an app search an indexer, contact a
tracker, test a connection, scan a library or change a download. Monitoring a series can lead
Sonarr itself to download. The Activity page lists every tool call MCParr served. If you see MCParr
send a request that is not on those lists, or a change you did not switch on, that is a security
issue: report it privately, as [`SECURITY.md`](../SECURITY.md) says.

## What to try

1. **Install** from the README's quickstart, and note anything that was unclear or took longer than
   it should.
2. **Add your apps** on the Instances page and use **Test** on each. Note any app it could not reach
   or any error that did not say what to fix.
3. **Connect your assistant** and ask:
   - *Is anything in my media stack unhealthy?*
   - *Why hasn't* (a title you are waiting for) *shown up yet?*
   - *Is any download stuck, and why?*
   - *Who is watching right now, and is anything transcoding?*
   - *Is any indexer failing?*
   - *What's missing or coming up this week?*
   - If you run Tdarr: *Did any transcodes or health checks fail recently, and why?*
4. **Compare** an answer with what the app's own interface shows. A wrong or missing field is the
   most useful thing you can report.
5. **Look at the interface:** the request lists on the Tools and Masking page, the Activity page,
   and Settings.

## How to report

Open a [beta test report](https://github.com/dadcoachengineer/mcparr/issues/new?template=beta-report.yml).
Before you submit, remove everything from your own installation: addresses, hostnames, container
and account names, tracker names, keys and tokens. Replace them with `example` names, or addresses
such as `192.0.2.10`. MCParr's own output is redacted, but read what you paste.

# Log export

MCParr can send its own log and its activity log (one entry per tool call, never a tool's result)
to syslog collectors, such as rsyslog, Vector, Graylog or a SIEM. Set destinations up in Settings,
Logging, or in `config.yaml`:

```yaml
log_export:
  - name: collector           # lowercase letters, digits and dashes
    host: 192.0.2.20
    transport: tcp            # udp (the default), tcp or tls
    framing: newline          # tcp only: newline (the default) or octet-counting
    port: 514                 # default 514, or 6514 for tls
    format: rfc5424           # or rfc3164
    message: json             # or text
    facility: user            # any RFC 5424 facility name, local0 to local7 included
    hostname: mcparr          # default: this machine's host name
    app_log: true
    activity: true
    max_bytes: 8192           # 480 to 65507 (UDP: at most 2048); longer text is cut, marked
    # tls only: certificate checks are on unless tls_verify is false; tls_ca_file names an
    # extra CA certificate (PEM) for a collector with a private CA.
```

- The record's HOSTNAME is the destination's `hostname`, or else the host name MCParr's process
  sees. In a container that is the container's own host name, by default its short id, which
  changes each time the container is replaced. Set `hostname` (or the container's host name) to keep
  one name across replacements.
- The formats follow [RFC 5424](https://www.rfc-editor.org/rfc/rfc5424) (app name `mcparr`, the
  process as PROCID, the stream, `app` or `activity`, as MSGID, no structured data) and
  [RFC 3164](https://www.rfc-editor.org/rfc/rfc3164) (its timestamp is UTC). TCP framing follows
  [RFC 6587](https://www.rfc-editor.org/rfc/rfc6587), and TLS follows
  [RFC 5425](https://www.rfc-editor.org/rfc/rfc5425), which always uses octet counting.
- The message is one JSON object (`time`, `stream`, `level`, `message` and the stream's own fields),
  or plain text. Every record is one line: control characters, CR and LF included, are escaped. In
  plain text, an activity record is `tool call` and `key=value` pairs. A tool, outcome, client or
  instance value that holds a space, `"` or `=` is quoted, so it cannot pass for more pairs.
  The record of a call that failed has one more field, `reason` (JSON) or `reason=` (plain text,
  just before the arguments), a word of the fixed list in
  [Activity](web-interface.md#tools-and-activity). A record of a call that did not fail, or that an
  earlier release made, has no such field, and no other field has moved. The record of a call
  that came over HTTP has one more, `token` (or `token=`, just before the arguments): the name its
  bearer token had at the call, so a later rename does not change a line already sent. Neither its
  id nor the client's address is sent, and a call over stdio has no such field.
  Records are already redacted, as everywhere else.
- A new destination starts with the records written after it is added, and so does a destination
  or stream switched off and on again (MCParr reads the settings every second, so a switch undone
  within that second goes unseen). Each destination keeps its place per stream in the
  database, so a restart of MCParr neither loses nor repeats records. Delivery is at least once:
  a connection that fails partway through a batch (at most 100 records) sends that batch again,
  and over UDP or a connection the collector drops at the moment of sending, a record can be lost.
- A destination that fails reconnects with backoff, from 1 second up to 1 minute, and catches up.
  Failing, falling more than 5 minutes behind, and records that retention removed before they were
  sent show as health messages on Home, under Needs attention.
- Only the server process exports, and only one at a time per data directory: it holds a lease in
  the database, so a second server (an overlapping container replacement) waits. An install that
  only ever runs `mcparr --stdio` exports nothing, but the server exports what stdio processes
  wrote.

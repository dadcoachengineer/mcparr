import { RefreshCw, Save, UserRound } from "lucide-react";
import {
  type FormEvent,
  type ReactNode,
  useCallback,
  useEffect,
  useId,
  useRef,
  useState,
} from "react";

import {
  type Allowlist,
  ApiError,
  changeLogin,
  describeError,
  type GeneralSettings,
  generalSettings,
  type ServerLogLevel as LogLevel,
  type ServerSettings,
  saveGeneralSettings,
  type Session,
} from "../api";
import { ErrorNote, PageToolbar } from "../components/Layout";
import { TOKEN_UNKNOWN, tokenState } from "../token";
import {
  type DateFormat,
  formatTime,
  type Theme,
  type TimeFormat,
  useFormats,
  useLeaveGuard,
} from "../hooks";

// Settings (PRD section 7). General edits config.yaml's server section, switches the HTTP transport on or off (the bearer
// token is made on Home) and changes the login. Only changing the username or the password asks for the
// password again. UI holds this browser's own preferences.

const LOG_LEVELS: readonly LogLevel[] = ["debug", "info", "warning", "error"];

// The form's text for each server field. A field left as loaded is sent back exactly as loaded.
interface Draft {
  bind: string;
  port: string;
  url_base: string;
  allowed_hosts: string;
  allowed_origins: string;
  trusted_proxies: string;
  http_transport: boolean;
  log_level: LogLevel;
  activity_retention_days: string;
  log_retention_days: string;
  changed_credentials_held_days: string;
  keep_snapshots: boolean;
}

function draftOf(server: ServerSettings): Draft {
  return {
    bind: server.bind,
    port: String(server.port),
    url_base: server.url_base,
    allowed_hosts: (server.allowed_hosts ?? []).join("\n"),
    allowed_origins: (server.allowed_origins ?? []).join("\n"),
    trusted_proxies: server.trusted_proxies.join("\n"),
    http_transport: server.http_transport.enabled,
    log_level: server.log_level,
    activity_retention_days: String(server.activity_retention_days),
    log_retention_days: String(server.log_retention_days),
    changed_credentials_held_days: String(server.changed_credentials_held_days),
    keep_snapshots: server.keep_snapshots,
  };
}

function lines(text: string): string[] {
  return text
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter((line) => line !== "");
}

// The fields of this form that are numbers: the key of ServerSettings, and the label the page shows
// for it, which the sentences use (#613).
const NUMBERS = [
  ["port", "Port"],
  ["activity_retention_days", "Keep activity (days)"],
  ["log_retention_days", "Keep log records (days)"],
  ["changed_credentials_held_days", "Hide changed credentials (days)"],
] as const;
const LABELS: Readonly<Record<string, string>> = {
  ...Object.fromEntries(NUMBERS),
  bind: "Bind address",
  url_base: "URL base",
  allowed_hosts: "Allowed hosts",
  allowed_origins: "Allowed origins",
  trusted_proxies: "Trusted proxies",
  log_level: "Log level",
};

// Every wrong field at once: the key of the field, and a sentence that names it as the page does.
class WrongFields extends Error {
  readonly marks: Map<string, string>;

  constructor(marks: Map<string, string>) {
    super([...marks.values()].join(" "));
    this.marks = marks;
  }
}

function wholeNumber(text: string): boolean {
  return /^\s*\d+\s*$/.test(text);
}

const LIST_FIELDS: ReadonlySet<keyof Draft> = new Set([
  "allowed_hosts",
  "allowed_origins",
  "trusted_proxies",
]);

// Whether a field differs from its loaded value as it would be saved: spaces around a value, and
// blank lines in a list, are no change (#225).
function fieldChanged(field: keyof Draft, initial: Draft, draft: Draft): boolean {
  const before = initial[field];
  const after = draft[field];
  if (typeof before === "boolean" || typeof after === "boolean") {
    return before !== after;
  }
  if (LIST_FIELDS.has(field)) {
    return lines(before).join("\n") !== lines(after).join("\n");
  }
  return before.trim() !== after.trim();
}

// The server section to send: every field the administrator left alone as loaded, the rest from
// the form. An empty allowlist means the default (null), never an empty list.
function serverOf(loaded: ServerSettings, initial: Draft, draft: Draft): ServerSettings {
  const changed = (field: keyof Draft): boolean => fieldChanged(field, initial, draft);
  const wrong = new Map<string, string>();
  for (const [key, label] of NUMBERS) {
    if (changed(key) && !wholeNumber(draft[key])) {
      wrong.set(key, `${label} must be a whole number, 0 or more`);
    }
  }
  if (wrong.size > 0) {
    throw new WrongFields(wrong);
  }
  const list = (text: string): string[] | null => {
    const values = lines(text);
    return values.length === 0 ? null : values;
  };
  return {
    ...loaded,
    bind: changed("bind") ? draft.bind.trim() : loaded.bind,
    port: changed("port") ? Number(draft.port) : loaded.port,
    url_base: changed("url_base") ? draft.url_base.trim() : loaded.url_base,
    allowed_hosts: changed("allowed_hosts") ? list(draft.allowed_hosts) : loaded.allowed_hosts,
    allowed_origins: changed("allowed_origins")
      ? list(draft.allowed_origins)
      : loaded.allowed_origins,
    trusted_proxies: changed("trusted_proxies")
      ? lines(draft.trusted_proxies)
      : loaded.trusted_proxies,
    http_transport: changed("http_transport")
      ? { ...loaded.http_transport, enabled: draft.http_transport }
      : loaded.http_transport,
    log_level: draft.log_level,
    activity_retention_days: changed("activity_retention_days")
      ? Number(draft.activity_retention_days)
      : loaded.activity_retention_days,
    log_retention_days: changed("log_retention_days")
      ? Number(draft.log_retention_days)
      : loaded.log_retention_days,
    changed_credentials_held_days: changed("changed_credentials_held_days")
      ? Number(draft.changed_credentials_held_days)
      : loaded.changed_credentials_held_days,
    keep_snapshots: draft.keep_snapshots,
  };
}

function refusal(caught: unknown): string {
  const message = describeError(caught);
  return caught instanceof ApiError && caught.status === 409
    ? `${message}. Refresh the page.`
    : message;
}

function PasswordField({
  value,
  onChange,
}: {
  value: string;
  onChange: (value: string) => void;
}): ReactNode {
  return (
    <label>
      Your password
      <input
        type="password"
        autoComplete="current-password"
        required
        value={value}
        onChange={(event) => onChange(event.target.value)}
      />
    </label>
  );
}

export function GeneralSettingsPage({
  onLoginChanged,
}: {
  onLoginChanged: (session: Session) => void;
}): ReactNode {
  const [loaded, setLoaded] = useState<GeneralSettings | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [restartPending, setRestartPending] = useState(false);
  const [reads, setReads] = useState(0);

  // Refresh is a fresh read, which shows the settings as stored: it ends the notice that confirmed
  // a save (#31), and sets the form back to them, unsaved edits included, as Tools does (#225).
  // The read after a login change keeps both, as the restart is still due.
  const load = useCallback(async (fresh = true): Promise<void> => {
    try {
      setLoaded(await generalSettings());
      setError(null);
      if (fresh) {
        setRestartPending(false);
        setReads((count) => count + 1);
      }
    } catch (caught) {
      setError(describeError(caught));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const usable = loaded !== null && loaded.revision !== null && loaded.server !== undefined;
  return (
    <>
      <PageToolbar title="General">
        <button type="button" onClick={() => void load()}>
          <RefreshCw size={16} aria-hidden />
          Refresh
        </button>
      </PageToolbar>
      <ErrorNote message={error} />
      {loaded !== null && loaded.revision === null && (
        <ErrorNote message={`config.yaml cannot be used: ${loaded.error ?? "unknown error"}`} />
      )}
      {usable && (
        <>
          {restartPending && (
            <p className="ok" role="status">
              Saved. The new bind address, port or URL base applies when MCParr restarts.
            </p>
          )}
          <ServerForm
            key={`${loaded.revision}:${reads}`}
            settings={loaded}
            onSaved={(saved, restart) => {
              setLoaded(saved);
              setRestartPending((pending) => pending || restart);
            }}
          />
          <section className="card">
            <h2>Bearer token</h2>
            <p>
              {tokenState(loaded.token_set) === "unknown"
                ? TOKEN_UNKNOWN
                : tokenState(loaded.token_set) === "set"
                  ? "A token is set."
                  : "No token is set."}{" "}
              An assistant that connects over HTTP needs one. Tokens are made, renamed and revoked
              under <a href="#/settings/access">Access</a>.
            </p>
          </section>
        </>
      )}
      {loaded !== null && (
        <LoginForm
          username={loaded.username ?? ""}
          onChanged={(session) => {
            onLoginChanged(session);
            void load(false);
          }}
        />
      )}
    </>
  );
}

function Effective({ list }: { list: Allowlist | undefined }): ReactNode {
  if (list === undefined) {
    return null;
  }
  const from = { environment: "set by the environment", config: "set here", default: "default" };
  return (
    <span className="hint">
      In force ({from[list.source]}): {list.values.join(", ")}
    </span>
  );
}

function ServerForm({
  settings,
  onSaved,
}: {
  settings: GeneralSettings;
  onSaved: (settings: GeneralSettings, restart: boolean) => void;
}): ReactNode {
  const server = settings.server as ServerSettings;
  const [initial] = useState<Draft>(() => draftOf(server));
  const [draft, setDraft] = useState<Draft>(initial);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const heading = useId();
  // The fields that are wrong, by key, each with its sentence; the line that counts them; and the
  // field the focus is to go to (#613).
  const [marks, setMarks] = useState<ReadonlyMap<string, string>>(new Map());
  const [focusKey, setFocusKey] = useState<string | null>(null);
  const markId = useId();
  const inputs = useRef(new Map<string, HTMLInputElement | null>());
  useEffect(() => {
    if (focusKey !== null) {
      inputs.current.get(focusKey)?.focus();
    }
  }, [focusKey, marks]);

  const effective =
    settings.effective !== undefined && "allowed_hosts" in settings.effective
      ? settings.effective
      : null;
  const effectiveError =
    settings.effective !== undefined && "error" in settings.effective
      ? settings.effective.error
      : null;
  const hostsFromEnv = effective?.allowed_hosts.source === "environment";
  const bindFromEnv = effective?.bind?.source === "environment";
  const originsFromEnv = effective?.allowed_origins.source === "environment";
  const restart = settings.restart_fields ?? [];
  const dirty = (Object.keys(draft) as (keyof Draft)[]).some((key) =>
    fieldChanged(key, initial, draft),
  );
  useLeaveGuard(dirty, (route) => route === "/settings/general");

  const set = <K extends keyof Draft>(field: K, value: Draft[K]): void => {
    setMarks((current) => {
      if (!current.has(field)) {
        return current;
      }
      const next = new Map(current);
      next.delete(field);
      return next;
    });
    setDraft((current) => ({ ...current, [field]: value }));
  };

  async function submit(event: FormEvent): Promise<void> {
    event.preventDefault();
    let next: ServerSettings;
    try {
      next = serverOf(server, initial, draft);
    } catch (invalid) {
      if (invalid instanceof WrongFields) {
        showMarks(invalid.marks);
      } else {
        setError(invalid instanceof Error ? invalid.message : String(invalid));
      }
      return;
    }
    // A restart is needed when a value sent differs from the one loaded, not when its text does
    // (a space added to the bind address is no change) (#31).
    const needsRestart = restart.some(
      (field) =>
        JSON.stringify(next[field as keyof ServerSettings]) !==
        JSON.stringify(server[field as keyof ServerSettings]),
    );
    setBusy(true);
    setError(null);
    setMarks(new Map());
    try {
      const saved = await saveGeneralSettings(settings.revision as string, next);
      onSaved(saved, needsRestart);
    } catch (caught) {
      const named = new Map<string, string>();
      if (caught instanceof ApiError) {
        for (const problem of caught.problems) {
          if (problem.field === "server" && problem.key !== null) {
            named.set(
              problem.key,
              `${LABELS[problem.key] ?? problem.key.replace(/_/g, " ")} ${problem.message}`,
            );
          }
        }
      }
      if (named.size > 0) {
        showMarks(named);
      } else {
        setError(refusal(caught));
      }
    } finally {
      setBusy(false);
    }
  }

  // Marks every wrong field, and puts the focus on the first one in the page's order.
  function showMarks(wrong: Map<string, string>): void {
    setError(null);
    setMarks(wrong);
    const order = NUMBERS.map(([key]) => key as string);
    const first = order.find((key) => wrong.has(key));
    setFocusKey(first ?? null);
    // A field this page has no mark for says its sentence with the others, at the foot.
  }
  const unmarked = [...marks].filter(([key]) => !NUMBERS.some(([number]) => number === key));
  const summary =
    marks.size > 1
      ? `${marks.size} fields need a change.`
      : unmarked.length === 1
        ? (unmarked[0]?.[1] ?? null)
        : null;
  // Where one field is wrong its own sentence is the alert; where several, the count is.
  const note = (key: string): ReactNode => {
    const message = marks.get(key);
    return message === undefined ? null : (
      <p className="field-error" id={`${markId}${key}`} role={marks.size === 1 ? "alert" : undefined}>
        {message}
      </p>
    );
  };
  const markOf = (key: string) => ({
    ref: (element: HTMLInputElement | null) => void inputs.current.set(key, element),
    "aria-invalid": marks.has(key),
    "aria-describedby": marks.has(key) ? `${markId}${key}` : undefined,
  });

  return (
    <form
      className="card form settings"
      aria-labelledby={heading}
      aria-busy={busy}
      onSubmit={(event) => void submit(event)}
    >
      <h2 id={heading}>Server</h2>
      <fieldset disabled={busy}>
        <legend>Listening (applies at the next restart)</legend>
        <label>
          Bind address
          <input
            disabled={bindFromEnv}
            value={bindFromEnv ? (effective?.bind?.value ?? "") : draft.bind}
            onChange={(event) => set("bind", event.target.value)}
          />
          {bindFromEnv && <span className="hint">Set by MCPARR_BIND; change it there.</span>}
        </label>
        <label>
          Port
          <input
            inputMode="numeric"
            {...markOf("port")}
            value={draft.port}
            onChange={(event) => set("port", event.target.value)}
          />
          {note("port")}
          {effective?.allowed_origins.source === "default" && (
            <span className="hint">
              The default allowed origins follow the port: to change it, first add this page&apos;s
              origin to the allowed origins, or the change is refused.
            </span>
          )}
        </label>
        <label>
          URL base
          <input
            placeholder="none"
            value={draft.url_base}
            onChange={(event) => set("url_base", event.target.value)}
          />
        </label>
      </fieldset>
      <fieldset disabled={busy}>
        <legend>Who may connect</legend>
        <ErrorNote message={effectiveError} />
        <label>
          Allowed hosts, one per line
          <textarea
            rows={3}
            placeholder="default: localhost"
            disabled={hostsFromEnv}
            value={
              hostsFromEnv
                ? (effective?.allowed_hosts.values ?? []).join("\n")
                : draft.allowed_hosts
            }
            onChange={(event) => set("allowed_hosts", event.target.value)}
          />
          {hostsFromEnv && (
            <span className="hint">Set by MCPARR_ALLOWED_HOSTS; change it there.</span>
          )}
          <Effective list={effective?.allowed_hosts} />
        </label>
        <label>
          Allowed origins, one per line
          <textarea
            rows={3}
            placeholder="default: this server at localhost"
            disabled={originsFromEnv}
            value={
              originsFromEnv
                ? (effective?.allowed_origins.values ?? []).join("\n")
                : draft.allowed_origins
            }
            onChange={(event) => set("allowed_origins", event.target.value)}
          />
          {originsFromEnv && (
            <span className="hint">Set by MCPARR_ALLOWED_ORIGINS; change it there.</span>
          )}
          <Effective list={effective?.allowed_origins} />
        </label>
        <label>
          Trusted proxies, one address or network per line
          <textarea
            rows={2}
            placeholder="none"
            value={draft.trusted_proxies}
            onChange={(event) => set("trusted_proxies", event.target.value)}
          />
        </label>
        <label className="checkbox">
          <input
            type="checkbox"
            checked={draft.http_transport}
            onChange={(event) => set("http_transport", event.target.checked)}
          />
          Serve MCP over HTTP at /mcp
        </label>
      </fieldset>
      <fieldset disabled={busy}>
        <legend>Logging and retention</legend>
        <label>
          Log level
          <select
            value={draft.log_level}
            onChange={(event) => set("log_level", event.target.value as LogLevel)}
          >
            {LOG_LEVELS.map((level) => (
              <option key={level} value={level}>
                {level}
              </option>
            ))}
          </select>
        </label>
        <label>
          Keep activity (days)
          <input
            inputMode="numeric"
            {...markOf("activity_retention_days")}
            value={draft.activity_retention_days}
            onChange={(event) => set("activity_retention_days", event.target.value)}
          />
          {note("activity_retention_days")}
        </label>
        <label>
          Keep log records (days)
          <input
            inputMode="numeric"
            {...markOf("log_retention_days")}
            value={draft.log_retention_days}
            onChange={(event) => set("log_retention_days", event.target.value)}
          />
          {note("log_retention_days")}
        </label>
        <label>
          Hide changed credentials (days)
          <input
            inputMode="numeric"
            {...markOf("changed_credentials_held_days")}
            value={draft.changed_credentials_held_days}
            onChange={(event) => set("changed_credentials_held_days", event.target.value)}
          />
          {note("changed_credentials_held_days")}
          <span className="hint">
            After a credential changes, its old value is still removed from answers for this
            many days, since apps&apos; logs may hold it. An old value from an environment
            variable or a file is held only until MCParr restarts. At most 16 are kept for an
            instance, and fewer if the credential file would grow too large: past that, the one
            held shortest goes first, before its time. 0 turns this off and removes the old
            values kept so far.
          </span>
        </label>
        <label>
          Snapshots of the apps
          <label className="checkbox">
            <input
              type="checkbox"
              checked={draft.keep_snapshots}
              onChange={(event) => set("keep_snapshots", event.target.checked)}
            />
            Keep small snapshots, for 30 days
          </label>
          <span className="hint">
            Lets an assistant answer &ldquo;what has changed since yesterday?&rdquo; When it calls
            stack_health or stack_timeline, at most every 6 hours, MCParr notes each app&apos;s
            version, number of warnings and free space. No titles, paths or messages. About
            500 KB for 25 apps.
          </span>
          {initial.keep_snapshots && !draft.keep_snapshots && (
            <p className="warn" role="status">
              Saving deletes every snapshot kept so far, at once, and none are kept after. They
              cannot be brought back.
            </p>
          )}
        </label>
      </fieldset>
      <ErrorNote message={error ?? summary} />
      <div className="form-actions">
        <button type="submit" className="primary" disabled={!dirty || busy}>
          <Save size={16} aria-hidden />
          Save
        </button>
      </div>
    </form>
  );
}

function LoginForm({
  username,
  onChanged,
}: {
  username: string;
  onChanged: (session: Session) => void;
}): ReactNode {
  const [name, setName] = useState(username);
  const [newPassword, setNewPassword] = useState("");
  const [repeat, setRepeat] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [changed, setChanged] = useState(false);
  const heading = useId();

  async function submit(event: FormEvent): Promise<void> {
    event.preventDefault();
    setChanged(false);
    if (newPassword !== repeat) {
      setError("The new passwords do not match");
      return;
    }
    if (name === username && newPassword === "") {
      setError("Nothing to change");
      return;
    }
    if (password === "") {
      setError("Enter your password");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const session = await changeLogin(name, newPassword === "" ? null : newPassword, password);
      setNewPassword("");
      setRepeat("");
      setChanged(true);
      onChanged(session);
    } catch (caught) {
      setError(refusal(caught));
    } finally {
      setPassword("");
      setBusy(false);
    }
  }

  return (
    <form className="card form settings" aria-labelledby={heading} onSubmit={(e) => void submit(e)}>
      <h2 id={heading}>Login</h2>
      <p className="hint">
        Changing the login signs out every other session; this one stays signed in.
      </p>
      <label>
        Username
        <input
          autoComplete="username"
          required
          value={name}
          onChange={(event) => setName(event.target.value)}
        />
      </label>
      <label>
        New password (leave empty to keep it)
        <input
          type="password"
          autoComplete="new-password"
          value={newPassword}
          onChange={(event) => setNewPassword(event.target.value)}
        />
      </label>
      <label>
        New password again
        <input
          type="password"
          autoComplete="new-password"
          value={repeat}
          onChange={(event) => setRepeat(event.target.value)}
        />
      </label>
      <PasswordField value={password} onChange={setPassword} />
      <ErrorNote message={error} />
      {changed && (
        <p className="ok" role="status">
          The login is changed. Every other session was signed out.
        </p>
      )}
      <div className="form-actions">
        <button type="submit" disabled={busy}>
          <UserRound size={16} aria-hidden />
          Change the login
        </button>
      </div>
    </form>
  );
}

// --- Settings, UI: this browser's theme and date and time formats.

export function UiSettingsPage({
  theme,
  onTheme,
}: {
  theme: Theme;
  onTheme: (theme: Theme) => void;
}): ReactNode {
  const [formats, setFormats] = useFormats();
  const [now] = useState(() => Date.now() / 1000);
  return (
    <>
      <PageToolbar title="UI" />
      <section className="card form settings">
        <p className="hint">These apply to this browser only.</p>
        <label>
          Theme
          <select value={theme} onChange={(event) => onTheme(event.target.value as Theme)}>
            <option value="dark">Dark</option>
            <option value="light">Light</option>
            <option value="system">Follow the system</option>
          </select>
        </label>
        <label>
          Date format
          <select
            value={formats.date}
            onChange={(event) => setFormats({ ...formats, date: event.target.value as DateFormat })}
          >
            <option value="locale">This browser&apos;s</option>
            <option value="iso">ISO (2026-12-31)</option>
          </select>
        </label>
        <label>
          Time format
          <select
            value={formats.time}
            onChange={(event) => setFormats({ ...formats, time: event.target.value as TimeFormat })}
          >
            <option value="locale">This browser&apos;s</option>
            <option value="24h">24-hour</option>
            <option value="12h">12-hour</option>
          </select>
        </label>
        <p>
          Example: <span aria-label="Example time">{formatTime(now, formats)}</span>
        </p>
      </section>
    </>
  );
}

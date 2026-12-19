import { Plus, RefreshCw, Send } from "lucide-react";
import {
  type FormEvent,
  type KeyboardEvent,
  type ReactNode,
  useCallback,
  useEffect,
  useRef,
  useState,
} from "react";

import {
  ApiError,
  describeError,
  type Framing,
  type LogDestination,
  type LoggingSettings,
  loggingSettings,
  type MessageFormat,
  type SyslogFormat,
  type SyslogTransport,
  saveLoggingSettings,
  testLogDestination,
} from "../api";
import { ErrorNote, PageToolbar } from "../components/Layout";
import { Modal } from "../components/Modal";

// Settings, Logging (PRD sections 7 and 8): the syslog destinations MCParr's application log and
// activity log are sent to. Adding one, or changing where one sends, asks for the password again;
// so does a Test of a destination that is not saved and on. Switching one off or removing it does
// not.

const FACILITIES: readonly string[] = [
  "kern",
  "user",
  "mail",
  "daemon",
  "auth",
  "syslog",
  "lpr",
  "news",
  "uucp",
  "cron",
  "authpriv",
  "ftp",
  "ntp",
  "security",
  "console",
  "solaris-cron",
  ...Array.from({ length: 8 }, (_, n) => `local${n}`),
];

const DEFAULT_PORT: Record<SyslogTransport, number> = { udp: 514, tcp: 514, tls: 6514 };

const NEW_DESTINATION: LogDestination = {
  name: "",
  enabled: true,
  host: "",
  port: null,
  transport: "udp",
  framing: "newline",
  format: "rfc5424",
  message: "json",
  facility: "user",
  hostname: null,
  app_log: true,
  activity: true,
  max_bytes: 8192,
  tls_verify: true,
  tls_ca_file: null,
};

function target(destination: LogDestination): string {
  const port = destination.port ?? DEFAULT_PORT[destination.transport];
  const host = destination.host.includes(":") ? `[${destination.host}]` : destination.host;
  return `${destination.transport}://${host}:${port}`;
}

function streams(destination: LogDestination): string {
  const on = [destination.app_log && "application log", destination.activity && "activity"];
  return on.filter((name) => name !== false).join(" and ") || "nothing";
}

export function LoggingSettingsPage(): ReactNode {
  const [settings, setSettings] = useState<LoggingSettings | null>(null);
  const [error, setError] = useState<string | null>(null);
  // The destination being edited: its index in the list, or null for a new one.
  const [editing, setEditing] = useState<{ index: number | null } | null>(null);

  const load = useCallback(async (): Promise<void> => {
    try {
      const loaded = await loggingSettings();
      setSettings(loaded);
      setError(loaded.error ?? null);
    } catch (caught) {
      setError(describeError(caught));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const revision = settings?.revision ?? null;
  const destinations = settings?.destinations ?? [];
  const health = settings?.health ?? [];

  return (
    <>
      <PageToolbar title="Logging">
        <button
          type="button"
          className="primary"
          disabled={revision === null}
          onClick={() => setEditing({ index: null })}
        >
          <Plus size={16} aria-hidden />
          Add destination
        </button>
        <button type="button" onClick={() => void load()}>
          <RefreshCw size={16} aria-hidden />
          Refresh
        </button>
      </PageToolbar>
      <ErrorNote message={error} />
      {settings !== null && revision !== null && destinations.length === 0 && (
        <section className="card">
          <p>
            No log export destinations. Add a syslog collector to send it MCParr's application
            log and activity log.
          </p>
        </section>
      )}
      <div className="card-grid">
        {destinations.map((destination, index) => {
          const messages = health.filter((m) => m.destination === destination.name);
          return (
            <button
              key={destination.name}
              type="button"
              className="instance-card"
              disabled={revision === null}
              onClick={() => setEditing({ index })}
            >
              <span className="instance-name">{destination.name}</span>
              <span className="instance-kind">
                {destination.format.toUpperCase()}, {destination.message}, {streams(destination)}
              </span>
              <span className="instance-url">{target(destination)}</span>
              <span className="pills">
                {!destination.enabled && <span className="pill">disabled</span>}
                {messages.map((m) => (
                  <span key={m.message} className="pill pill-warning" title={m.message}>
                    {m.severity}
                  </span>
                ))}
              </span>
              {messages.map((m) => (
                <span key={m.message} className="hint">
                  {m.message}
                </span>
              ))}
            </button>
          );
        })}
      </div>
      {editing !== null && revision !== null && (
        <DestinationEditor
          destinations={destinations}
          index={editing.index}
          revision={revision}
          onClose={() => setEditing(null)}
          onSaved={(saved) => {
            setEditing(null);
            setSettings(saved);
            setError(saved.error ?? null);
          }}
        />
      )}
    </>
  );
}

interface EditorProps {
  destinations: LogDestination[];
  index: number | null;
  revision: string;
  onClose: () => void;
  onSaved: (saved: LoggingSettings) => void;
}

class FieldError extends Error {}

function whole(text: string, label: string, min: number, max: number): number {
  const value = Number(text);
  if (!/^\d+$/.test(text.trim()) || value < min || value > max) {
    throw new FieldError(`${label} must be a whole number from ${min} to ${max}`);
  }
  return value;
}

function DestinationEditor({
  destinations,
  index,
  revision,
  onClose,
  onSaved,
}: EditorProps): ReactNode {
  const original = index === null ? null : (destinations[index] ?? null);
  const [form, setForm] = useState<LogDestination>(original ?? NEW_DESTINATION);
  const [port, setPort] = useState(original?.port == null ? "" : String(original.port));
  const [maxBytes, setMaxBytes] = useState(String((original ?? NEW_DESTINATION).max_bytes));
  const [password, setPassword] = useState("");
  const [passwordPrompt, setPasswordPrompt] = useState<string | null>(null);
  // The action the password prompt is for, so Enter in it repeats that action and no other.
  const [pending, setPending] = useState<"save" | "test">("save");
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<{ ok: boolean; text: string } | null>(null);
  const [busy, setBusy] = useState(false);
  // Set at once, not at the next render: a held Enter repeats faster than a render (#38).
  const running = useRef(false);
  const [confirmDelete, setConfirmDelete] = useState(false);

  const set = <K extends keyof LogDestination>(key: K, value: LogDestination[K]): void =>
    setForm((current) => ({ ...current, [key]: value }));

  function destination(): LogDestination {
    return {
      ...form,
      name: form.name.trim(),
      host: form.host.trim(),
      port: port.trim() === "" ? null : whole(port, "Port", 1, 65535),
      max_bytes: whole(maxBytes, "Largest record", 480, 65507),
      hostname: form.hostname === null || form.hostname.trim() === "" ? null : form.hostname.trim(),
      tls_ca_file:
        form.tls_ca_file === null || form.tls_ca_file.trim() === ""
          ? null
          : form.tls_ca_file.trim(),
    };
  }

  async function run(
    which: "save" | "test" | "delete",
    action: (password: string | null) => Promise<void>,
  ): Promise<void> {
    if (running.current) {
      return;
    }
    if (which !== "delete") {
      // Enter in the password prompt repeats the last action tried, whatever became of it (#38).
      setPending(which);
    }
    const asked = passwordPrompt !== null && which !== "delete";
    if (asked && password === "") {
      // An empty password would only count as a failed login.
      setError("Enter your password");
      return;
    }
    running.current = true;
    setBusy(true);
    setError(null);
    try {
      await action(asked ? password : null);
      setPasswordPrompt(null);
      setPassword("");
    } catch (caught) {
      if (caught instanceof FieldError) {
        setError(caught.message);
      } else if (caught instanceof ApiError && caught.passwordRequired && which !== "delete") {
        setPending(which);
        setPasswordPrompt(caught.message);
      } else if (caught instanceof ApiError && caught.status === 409) {
        setError(`${caught.message}. Close this form and refresh the page.`);
      } else {
        setError(describeError(caught));
      }
      setPassword("");
    } finally {
      running.current = false;
      setBusy(false);
    }
  }

  // Enter in the password prompt repeats the action that asked for it; the Save button always
  // saves.
  function repeat(event: KeyboardEvent<HTMLInputElement>): void {
    if (event.key === "Enter" && pending === "test") {
      event.preventDefault();
      test();
    }
  }

  function save(event: FormEvent): void {
    event.preventDefault();
    void run("save", async (given) => {
      const changed = destination();
      const list =
        index === null
          ? [...destinations, changed]
          : destinations.map((d, i) => (i === index ? changed : d));
      onSaved(await saveLoggingSettings(revision, list, given));
    });
  }

  function test(): void {
    setResult(null);
    void run("test", async (given) => {
      const answer = await testLogDestination(destination(), given);
      setResult(
        answer.ok
          ? { ok: true, text: "Test message sent" }
          : { ok: false, text: `Test message not sent: ${answer.error ?? "failed"}` },
      );
    });
  }

  function remove(): void {
    if (index === null) {
      return;
    }
    void run("delete", async () => {
      onSaved(
        await saveLoggingSettings(
          revision,
          destinations.filter((_, i) => i !== index),
          null,
        ),
      );
    });
  }

  const tls = form.transport === "tls";
  const footer = (
    <>
      {original !== null &&
        (confirmDelete ? (
          <>
            <span className="confirm-text">Delete {original.name}?</span>
            <button type="button" className="danger" disabled={busy} onClick={remove}>
              Yes, delete
            </button>
            <button type="button" disabled={busy} onClick={() => setConfirmDelete(false)}>
              Keep it
            </button>
          </>
        ) : (
          <button
            type="button"
            className="danger"
            disabled={busy}
            onClick={() => setConfirmDelete(true)}
          >
            Delete
          </button>
        ))}
      <span className="spacer" />
      <button type="button" disabled={busy} onClick={test}>
        <Send size={16} aria-hidden />
        Test
      </button>
      <button type="button" disabled={busy} onClick={onClose}>
        Cancel
      </button>
      <button type="submit" form="destination-form" className="primary" disabled={busy}>
        Save
      </button>
    </>
  );

  return (
    <Modal
      title={original === null ? "Add destination" : `Edit ${original.name}`}
      onClose={onClose}
      footer={footer}
      guardEdits
    >
      <form id="destination-form" className="form" onSubmit={save} aria-busy={busy}>
        <fieldset disabled={busy}>
          <label>
            Name
            <input
              value={form.name}
              onChange={(event) => set("name", event.target.value)}
              required
            />
          </label>
          <label className="checkbox">
            <input
              type="checkbox"
              checked={form.enabled}
              onChange={(event) => set("enabled", event.target.checked)}
            />
            Enabled
          </label>
          <label>
            Host
            <input
              value={form.host}
              onChange={(event) => set("host", event.target.value)}
              placeholder="a name or an address"
              required
            />
          </label>
          <label>
            Transport
            <select
              value={form.transport}
              onChange={(event) => set("transport", event.target.value as SyslogTransport)}
            >
              <option value="udp">UDP</option>
              <option value="tcp">TCP</option>
              <option value="tls">TLS</option>
            </select>
          </label>
          <label>
            Port
            <input
              inputMode="numeric"
              value={port}
              onChange={(event) => setPort(event.target.value)}
              placeholder={`default (${DEFAULT_PORT[form.transport]})`}
            />
          </label>
          {form.transport !== "udp" && (
            <label>
              Framing
              <select
                value={tls ? "octet-counting" : form.framing}
                disabled={tls}
                onChange={(event) => set("framing", event.target.value as Framing)}
              >
                <option value="newline">A newline after each record</option>
                <option value="octet-counting">Octet counting</option>
              </select>
              {tls && <span className="hint">TLS always uses octet counting (RFC 5425).</span>}
            </label>
          )}
        </fieldset>
        <fieldset disabled={busy}>
          <legend>Records</legend>
          <label>
            Syslog format
            <select
              value={form.format}
              onChange={(event) => set("format", event.target.value as SyslogFormat)}
            >
              <option value="rfc5424">RFC 5424</option>
              <option value="rfc3164">RFC 3164 (BSD)</option>
            </select>
          </label>
          <label>
            Message
            <select
              value={form.message}
              onChange={(event) => set("message", event.target.value as MessageFormat)}
            >
              <option value="json">JSON</option>
              <option value="text">Text</option>
            </select>
          </label>
          <label>
            Facility
            <select
              value={form.facility}
              onChange={(event) => set("facility", event.target.value)}
            >
              {FACILITIES.map((facility) => (
                <option key={facility} value={facility}>
                  {facility}
                </option>
              ))}
            </select>
          </label>
          <label>
            Host name in each record
            <input
              value={form.hostname ?? ""}
              onChange={(event) => set("hostname", event.target.value)}
              placeholder="this machine's name"
            />
          </label>
          <label>
            Largest record, in bytes
            <input
              inputMode="numeric"
              value={maxBytes}
              onChange={(event) => setMaxBytes(event.target.value)}
            />
            <span className="hint">
              Longer text is cut, with a marker. Over UDP, records are at most 2048 bytes.
            </span>
          </label>
          <label className="checkbox">
            <input
              type="checkbox"
              checked={form.app_log}
              onChange={(event) => set("app_log", event.target.checked)}
            />
            Send the application log
          </label>
          <label className="checkbox">
            <input
              type="checkbox"
              checked={form.activity}
              onChange={(event) => set("activity", event.target.checked)}
            />
            Send the activity log
          </label>
        </fieldset>
        {tls && (
          <fieldset disabled={busy}>
            <legend>TLS</legend>
            <label className="checkbox">
              <input
                type="checkbox"
                checked={form.tls_verify}
                onChange={(event) => set("tls_verify", event.target.checked)}
              />
              Check the collector's certificate and name
            </label>
            <label>
              CA certificate file (optional)
              <input
                value={form.tls_ca_file ?? ""}
                onChange={(event) => set("tls_ca_file", event.target.value)}
                placeholder="the system's trusted certificates"
              />
            </label>
          </fieldset>
        )}
        {passwordPrompt !== null && (
          <div className="password-prompt">
            <p className="hint">{passwordPrompt}</p>
            <label>
              Your password
              <input
                type="password"
                autoComplete="current-password"
                value={password}
                onChange={(event) => setPassword(event.target.value)}
                onKeyDown={repeat}
                required
                autoFocus
              />
            </label>
          </div>
        )}
      </form>
      <ErrorNote message={error} />
      {result !== null && (
        <p className={`test-result ${result.ok ? "test-ok" : "test-error"}`} role="status">
          {result.text}
        </p>
      )}
    </Modal>
  );
}

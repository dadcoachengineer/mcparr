import { Lock, RefreshCw, Save } from "lucide-react";
import { type ReactNode, useCallback, useEffect, useMemo, useRef, useState } from "react";

import {
  ApiError,
  describeError,
  type MaskingChange,
  type MaskingChanges,
  maskingChanges,
  type MaskingProblem,
  type MaskingService,
  type MaskingSettings,
  maskingSettings,
  type MaskingValue,
  type MaskState,
  saveMaskingSettings,
} from "../api";
import { ErrorNote, PageToolbar } from "../components/Layout";
import { formatTime } from "../hooks";

// Settings, Masking (#333): which kinds of value each service shows the assistant. A change applies
// when Save is clicked, and asks for no password and no confirmation. Beside a setting that shows
// more than its default, a warning stands in the row from the moment it is chosen.

const PAGE_OF_CHANGES = 100;

type Draft = Record<string, Record<string, MaskState>>;

function draftOf(settings: MaskingSettings): Draft {
  return Object.fromEntries(
    settings.services
      .filter((service) => service.on_masker)
      .map((service) => [
        service.kind,
        Object.fromEntries(service.values.map((value) => [value.kind, value.current])),
      ]),
  );
}

// What the page shows for one service as saved: the kinds that show more than their default.
function widened(service: MaskingService): MaskingValue[] {
  return service.values.filter((v) => v.current === "show" && v.default === "mask");
}

export function MaskingSettingsPage(): ReactNode {
  const [settings, setSettings] = useState<MaskingSettings | null>(null);
  const [draft, setDraft] = useState<Draft>({});
  const [changes, setChanges] = useState<MaskingChanges | null>(null);
  const [limit, setLimit] = useState(PAGE_OF_CHANGES);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  // Set at once, not at the next render: a held Enter repeats faster than a render.
  const running = useRef(false);

  const show = useCallback((loaded: MaskingSettings): void => {
    setSettings(loaded);
    setDraft(draftOf(loaded));
    setError(loaded.error ?? null);
  }, []);

  const loadChanges = useCallback(async (count: number): Promise<void> => {
    try {
      setChanges(await maskingChanges(count));
    } catch (caught) {
      setError(describeError(caught));
    }
  }, []);

  const load = useCallback(async (): Promise<void> => {
    try {
      show(await maskingSettings());
    } catch (caught) {
      setError(describeError(caught));
    }
    await loadChanges(limit);
  }, [show, loadChanges, limit]);

  useEffect(() => {
    void load();
    // Only at the start and at Refresh: choosing to see older changes loads them alone.
  }, []);

  const revision = settings?.revision ?? null;
  const services = useMemo(() => settings?.services ?? [], [settings]);
  const problems = settings?.problems ?? [];

  const edited = useMemo(
    () =>
      services.some((service) =>
        service.values.some((value) => draft[service.kind]?.[value.kind] !== value.current),
      ),
    [services, draft],
  );
  // Saving also settles what the file holds that was shown as something else.
  const settles = problems.some((problem) => problem.fate !== "kept");

  async function save(): Promise<void> {
    if (revision === null || running.current) {
      return;
    }
    running.current = true;
    setBusy(true);
    setError(null);
    try {
      show(await saveMaskingSettings(revision, draft));
      await loadChanges(limit);
    } catch (caught) {
      const message = describeError(caught);
      setError(
        caught instanceof ApiError && caught.status === 409
          ? `${message}. Refresh the page.`
          : message,
      );
    } finally {
      running.current = false;
      setBusy(false);
    }
  }

  async function older(): Promise<void> {
    const next = limit + PAGE_OF_CHANGES;
    setLimit(next);
    await loadChanges(next);
  }

  const setUp = services.filter((service) => service.instances > 0);
  const others = services.filter((service) => service.instances === 0);

  return (
    <>
      <PageToolbar title="Masking">
        <button
          type="button"
          className="primary"
          disabled={revision === null || busy || !(edited || settles)}
          onClick={() => void save()}
        >
          <Save size={16} aria-hidden />
          Save
        </button>
        <button type="button" disabled={busy} onClick={() => void load()}>
          <RefreshCw size={16} aria-hidden />
          Refresh
        </button>
      </PageToolbar>
      <ErrorNote message={error} />
      <p className="hint page-hint">
        What each service may show the assistant, one kind of value at a time. A masked value is
        replaced by a marker. A change applies when you click Save. Activity, the logs and the log
        export always mask every kind of value, whatever is chosen here.
      </p>
      <Problems problems={problems} />
      {setUp.map((service) => (
        <ServiceCard
          key={service.kind}
          service={service}
          draft={draft[service.kind] ?? {}}
          disabled={revision === null || busy}
          onChange={(kind, state) =>
            setDraft((current) => ({
              ...current,
              [service.kind]: { ...current[service.kind], [kind]: state },
            }))
          }
        />
      ))}
      {others.length > 0 && (
        <details className="not-set-up" open={setUp.length === 0}>
          <summary>
            {setUp.length === 0 ? "Services" : "Services you have not set up"} ({others.length})
          </summary>
          {others.map((service) => (
            <ServiceCard
              key={service.kind}
              service={service}
              draft={draft[service.kind] ?? {}}
              disabled={revision === null || busy}
              onChange={(kind, state) =>
                setDraft((current) => ({
                  ...current,
                  [service.kind]: { ...current[service.kind], [kind]: state },
                }))
              }
            />
          ))}
        </details>
      )}
      <ChangeLog changes={changes} onOlder={() => void older()} />
    </>
  );
}

const FATE: Record<MaskingProblem["fate"], string> = {
  kept: "Kept",
  replaced: "Replaced on Save",
  removed: "Removed on Save",
};

function Problems({ problems }: { problems: MaskingProblem[] }): ReactNode {
  if (problems.length === 0) {
    return null;
  }
  return (
    <section className="card" aria-label="In config.yaml">
      <h2>In config.yaml</h2>
      <p className="hint">
        This is in the masking section of config.yaml and is not shown as a setting below. What Save
        does with each is named.
      </p>
      <ul className="problems">
        {problems.map((problem, index) => (
          <li key={`${problem.code}-${index}`}>
            <span className={problem.fate === "kept" ? "pill" : "pill pill-warning"}>
              {FATE[problem.fate]}
            </span>{" "}
            {problem.text}
          </li>
        ))}
      </ul>
    </section>
  );
}

interface CardProps {
  service: MaskingService;
  draft: Record<string, MaskState>;
  disabled: boolean;
  onChange: (kind: string, state: MaskState) => void;
}

function instances(count: number): string {
  return count === 1 ? "1 instance" : `${count} instances`;
}

function ServiceCard({ service, draft, disabled, onChange }: CardProps): ReactNode {
  const more = widened(service);
  return (
    <section className="card" aria-labelledby={`masking-${service.kind}`}>
      <h2 id={`masking-${service.kind}`}>
        {service.title}
        {service.instances > 0 && <span className="sub">{instances(service.instances)}</span>}
        {more.length > 0 && (
          <span className="pill pill-warning">
            shows {more.map((v) => v.title.toLowerCase()).join(", ")}
          </span>
        )}
      </h2>
      {service.on_masker ? (
        <ValueTable service={service} draft={draft} disabled={disabled} onChange={onChange} />
      ) : !service.has_values ? (
        <p className="hint">
          {service.title}'s results hold none of the kinds of value that a setting covers, so there
          is nothing to set.
        </p>
      ) : (
        <p className="hint">
          {service.title} still masks as before and has no settings here. They arrive when it moves
          to the shared masker. Anything written for it in config.yaml is ignored until then.
        </p>
      )}
    </section>
  );
}

function ValueTable({ service, draft, disabled, onChange }: CardProps): ReactNode {
  return (
    <table className="table kinds">
      <thead>
        <tr>
          <th scope="col">Kind of value</th>
          <th scope="col">What it covers</th>
          <th scope="col">Default</th>
          <th scope="col">Setting</th>
        </tr>
      </thead>
      <tbody>
        <tr className="locked">
          <th scope="row">Credentials</th>
          <td data-label="Covers">Keys, tokens, passwords, cookies, passkeys</td>
          <td data-label="Default">Never shown</td>
          <td data-label="Setting">
            <span className="always">
              <Lock size={14} aria-hidden />
              Always masked
            </span>
          </td>
        </tr>
        {service.values.map((value) => (
          <ValueRow
            key={value.kind}
            service={service}
            value={value}
            state={draft[value.kind] ?? value.current}
            disabled={disabled}
            onChange={(state) => onChange(value.kind, state)}
          />
        ))}
      </tbody>
    </table>
  );
}

function ValueRow(props: {
  service: MaskingService;
  value: MaskingValue;
  state: MaskState;
  disabled: boolean;
  onChange: (state: MaskState) => void;
}): ReactNode {
  const { service, value, state, disabled, onChange } = props;
  const id = `${service.kind}-${value.kind}`;
  const unsaved = state !== value.current;
  const wider = state === "show" && value.default === "mask";
  return (
    <tr>
      <th scope="row">{value.title}</th>
      <td data-label="Covers">
        {value.covers}
        {value.note !== null && <span className="why">{value.note}</span>}
      </td>
      <td data-label="Default">{value.default === "show" ? "Shown" : "Masked"}</td>
      <td data-label="Setting" className="setting">
        <div className="setting-line">
          <select
            id={id}
            aria-label={`${service.title} ${value.title.toLowerCase()}`}
            aria-describedby={`${id}-warning`}
            value={state}
            disabled={disabled}
            onChange={(event) => onChange(event.target.value as MaskState)}
          >
            <option value="mask">Masked</option>
            <option value="show">Shown</option>
          </select>
          {unsaved ? (
            <span className="pill pill-warning">unsaved</span>
          ) : (
            value.current !== value.default && <span className="pill">changed</span>
          )}
        </div>
        <div id={`${id}-warning`} aria-live="polite">
          {wider && unsaved && (
            <p className="warn">
              Once saved, the assistant will see {value.what} from {service.title} in every result
              and error. What it has read can't be taken back, and text other people wrote is in the
              same results.
            </p>
          )}
        </div>
      </td>
    </tr>
  );
}

const FIRST_CHANGES = 10;

function ChangeLog({
  changes,
  onOlder,
}: {
  changes: MaskingChanges | null;
  onOlder: () => void;
}): ReactNode {
  // The newest few at first: the rest of what is loaded is one button away.
  const [all, setAll] = useState(false);
  const loaded = changes?.changes ?? [];
  const visible = all ? loaded : loaded.slice(0, FIRST_CHANGES);
  const hidden = loaded.length - visible.length;
  return (
    <section className="card" aria-labelledby="masking-changes">
      <h2 id="masking-changes">Changes</h2>
      {changes === null ? null : loaded.length === 0 ? (
        <p className="hint">
          No changes yet. A change made here, or by editing config.yaml, is logged with who made it.
          The log is kept and cannot be edited from this page.
        </p>
      ) : (
        <>
          <table className="table changes">
            <thead>
              <tr>
                <th scope="col">Time</th>
                <th scope="col">Service</th>
                <th scope="col">Kind of value</th>
                <th scope="col">From</th>
                <th scope="col">To</th>
                <th scope="col">By</th>
              </tr>
            </thead>
            <tbody>
              {visible.map((change, index) => (
                <ChangeRow key={`${change.time}-${index}`} change={change} />
              ))}
            </tbody>
          </table>
          {hidden > 0 && (
            <div className="form-actions">
              <button type="button" onClick={() => setAll(true)}>
                Show {hidden} older {hidden === 1 ? "change" : "changes"}
              </button>
            </div>
          )}
          {hidden === 0 && changes.more && (
            <div className="form-actions">
              <button type="button" onClick={onOlder}>
                Load older changes
              </button>
            </div>
          )}
        </>
      )}
    </section>
  );
}

function ChangeRow({ change }: { change: MaskingChange }): ReactNode {
  return (
    <tr>
      <td data-label="Time" className="nowrap">
        {formatTime(change.time)}
      </td>
      <td data-label="Service">{change.service_title}</td>
      <td data-label="Kind of value">{change.kind_title}</td>
      <td data-label="From">{change.from}</td>
      <td data-label="To">{change.to}</td>
      <td data-label="By">
        {change.by}
        {change.notes.map((note) => (
          <span key={note} className="why">
            {note}
          </span>
        ))}
      </td>
    </tr>
  );
}

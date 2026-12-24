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
import { ErrorNote, NotAppliedNote, PageToolbar } from "../components/Layout";
import { formatTime } from "../hooks";

// Settings, Masking (#333): which kinds of value each service shows the assistant. A change applies
// when Save is clicked, and asks for no password and no confirmation. Beside a setting that shows
// more than its default, a warning stands in the row from the moment it is chosen.

// The newest few at first; each press of the button loads this many older ones.
const FIRST_CHANGES = 10;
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
  const [notApplied, setNotApplied] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  // Set at once, not at the next render: a held Enter repeats faster than a render.
  const running = useRef(false);

  // One load or save at a time, with its list of changes: an answer that comes late never replaces
  // a newer list, or the older rows that were asked for after it.
  const alone = useCallback(async (work: () => Promise<void>): Promise<void> => {
    if (running.current) {
      return;
    }
    running.current = true;
    setBusy(true);
    try {
      await work();
    } catch (caught) {
      setError(describeError(caught));
    } finally {
      running.current = false;
      setBusy(false);
    }
  }, []);

  const show = useCallback((loaded: MaskingSettings): void => {
    setSettings(loaded);
    setDraft(draftOf(loaded));
    setError(loaded.error ?? null);
  }, []);

  const loadChanges = useCallback(async (): Promise<void> => {
    try {
      setChanges(await maskingChanges(FIRST_CHANGES));
    } catch (caught) {
      setError(describeError(caught));
    }
  }, []);

  const load = useCallback(async (): Promise<void> => {
    setNotApplied(false);
    try {
      show(await maskingSettings());
    } catch (caught) {
      setError(describeError(caught));
    }
    await loadChanges();
  }, [show, loadChanges]);

  useEffect(() => {
    void alone(load);
    // Only at the start and at Refresh.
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
    if (revision === null) {
      return;
    }
    setError(null);
    setNotApplied(false);
    try {
      const answer = await saveMaskingSettings(revision, draft);
      show(answer);
      setNotApplied(answer.applied === false);
      await loadChanges();
    } catch (caught) {
      const message = describeError(caught);
      setError(
        caught instanceof ApiError && caught.status === 409
          ? `${message}. Refresh the page.`
          : message,
      );
    }
  }

  async function older(): Promise<void> {
    if (changes === null || changes.next_before === null) {
      return;
    }
    const page = await maskingChanges(PAGE_OF_CHANGES, changes.next_before);
    setChanges({ ...page, changes: [...changes.changes, ...page.changes] });
  }

  const withSettings = services.filter((service) => service.on_masker);
  const setUp = withSettings.filter((service) => service.instances > 0);
  const others = withSettings.filter((service) => service.instances === 0);

  return (
    <>
      <PageToolbar title="Masking">
        <button
          type="button"
          className="primary"
          disabled={revision === null || busy || !(edited || settles)}
          onClick={() => void alone(save)}
        >
          <Save size={16} aria-hidden />
          Save
        </button>
        <button type="button" disabled={busy} onClick={() => void alone(load)}>
          <RefreshCw size={16} aria-hidden />
          Refresh
        </button>
      </PageToolbar>
      <ErrorNote message={error} />
      <NotAppliedNote shown={notApplied} />
      <p className="hint page-hint">
        Masking keeps private details out of what the assistant reads: a masked value is replaced in
        the text by a marker such as <code>[REDACTED-IP]</code>. Here you choose, for each service
        and each kind of value, whether the assistant sees the value or the marker. A change applies
        when you click Save. Activity, the logs and the log export always hide passwords, addresses,
        email addresses and user names, whatever is chosen here. The tools that read several services
        at once, <code>stack_find</code> and <code>stack_health</code>, follow no service&apos;s
        choice: they mask as the defaults do.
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
      <NoSettings services={services} />
      <ChangeLog changes={changes} busy={busy} onOlder={() => void alone(older)} />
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
      <ValueTable service={service} draft={draft} disabled={disabled} onChange={onChange} />
    </section>
  );
}

function names(services: MaskingService[]): string {
  return services.map((service) => service.title).join(", ");
}

// The services that have no settings here yet, said once for all of them.
function NoSettings({ services }: { services: MaskingService[] }): ReactNode {
  const waiting = services.filter((service) => !service.on_masker && service.has_values);
  const nothing = services.filter((service) => !service.on_masker && !service.has_values);
  if (waiting.length === 0 && nothing.length === 0) {
    return null;
  }
  const setUp = waiting.filter((service) => service.instances > 0);
  return (
    <section className="card" aria-labelledby="masking-none">
      <h2 id="masking-none">No settings yet</h2>
      {waiting.length > 0 && (
        <p className="hint">
          These services always use the default masking and have no settings here yet. Anything
          written for them in config.yaml is ignored for now: {names(waiting)}.
          {setUp.length > 0 && <> You have set up: {names(setUp)}.</>}
        </p>
      )}
      {nothing.length > 0 && (
        <p className="hint">
          Nothing to set for {names(nothing)}: their results hold none of these kinds of value.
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
          {!unsaved && wider && (
            <span className="why">
              More than the default: the assistant sees {value.what} from {service.title}.
            </span>
          )}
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

function ChangeLog({
  changes,
  busy,
  onOlder,
}: {
  changes: MaskingChanges | null;
  busy: boolean;
  onOlder: () => void;
}): ReactNode {
  const loaded = changes?.changes ?? [];
  const older = (changes?.total ?? 0) - loaded.length;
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
              {loaded.map((change, index) => (
                <ChangeRow key={`${change.time}-${index}`} change={change} />
              ))}
            </tbody>
          </table>
          {changes.next_before !== null && older > 0 && (
            <div className="form-actions">
              {/* Not `disabled`, which would take the keyboard's focus away with it. */}
              <button type="button" aria-disabled={busy} onClick={onOlder}>
                Show older changes ({older})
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

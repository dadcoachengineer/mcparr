import { Plus, RefreshCw, ShieldCheck, SlidersHorizontal } from "lucide-react";
import {
  type FormEvent,
  type ReactNode,
  useCallback,
  useEffect,
  useId,
  useMemo,
  useState,
} from "react";

import {
  ApiError,
  confirmInstance,
  type CredentialPart,
  deleteInstance,
  describeError,
  type FileFormat,
  type Instance,
  type InstanceDraft,
  type InstanceList,
  type Kind,
  kinds as loadKinds,
  nameRule,
  instances as loadInstances,
  type SetupNote,
  type SourceDraft,
  type StateName,
  type StateRow,
  saveInstance,
  type TestResult,
  testInstance,
} from "../api";
import { ErrorNote, PageToolbar } from "../components/Layout";
import { Modal } from "../components/Modal";
import { AppIcon } from "../components/AppIcon";
import { NameChoices } from "../components/NameChoices";
import { StateLabel } from "../components/StateLabel";
import { useAdvanced, useStates } from "../hooks";
import {
  defaultText,
  type Field,
  FieldError,
  type FieldValue,
  fieldsOf,
  initialValue,
  NONE,
  offersNone,
  optionValues,
  UNSET,
} from "../schema";

type Source = "none" | "stored" | "env" | "file";

interface SourceForm {
  source: Source;
  // For a stored value: what was typed; empty keeps the value already set.
  value: string;
  isSet: boolean;
  env: string;
  file: string;
  format: FileFormat;
  key: string;
}

const UNCONFIRMED = "Nothing is sent to it until you confirm its address";
const RETRY_LOGIN =
  "The app rejected a login with this credential, so MCParr sends it no more. Fix the cause " +
  "(a wrong password, or a proxy or host check that refused it), then MCParr sends one login: " +
  "if it is rejected again, MCParr stops again.";

// The part of an address a credential is confirmed for. Null if it is not an address yet.
function originOf(address: string): string | null {
  try {
    return new URL(address.trim()).origin;
  } catch {
    return null;
  }
}

const SAME_SOURCE: readonly (keyof SourceForm)[] = ["source", "env", "file", "format", "key"];

const SOURCE_LABELS: Record<Source, string> = {
  none: "Not set",
  stored: "Stored by MCParr",
  env: "Environment variable",
  file: "File",
};

function sourceForm(instance: Instance | null, part: CredentialPart): SourceForm {
  const view = instance?.credential[part.name];
  const form: SourceForm = {
    // An optional part starts not set; a required one starts as a value MCParr stores.
    source: part.required ? "stored" : "none",
    value: "",
    isSet: false,
    env: "",
    file: "",
    format: "raw",
    key: "",
  };
  if (view === undefined) {
    return form;
  }
  switch (view.source) {
    case "stored":
      return { ...form, isSet: view.set };
    case "env":
      return { ...form, source: "env", env: view.env };
    case "file":
      return { ...form, source: "file", file: view.file, format: view.format, key: view.key ?? "" };
  }
}

function partLabel(kind: Kind, name: string): string {
  return kind.credential_parts.find((part) => part.name === name)?.label ?? name;
}

function sourceDraft(form: SourceForm): SourceDraft | null {
  switch (form.source) {
    case "none":
      return null;
    case "stored":
      return form.value === "" ? { source: "stored" } : { source: "stored", value: form.value };
    case "env":
      return { source: "env", env: form.env.trim() };
    case "file": {
      const draft: SourceDraft = { source: "file", file: form.file.trim(), format: form.format };
      // A whole-file credential takes no key, so one typed before choosing it is not sent.
      return form.format === "raw" || form.key.trim() === ""
        ? draft
        : { ...draft, key: form.key.trim() };
    }
  }
}

export function InstancesPage(): ReactNode {
  const [kindList, setKindList] = useState<Kind[]>([]);
  const [list, setList] = useState<InstanceList | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [choosing, setChoosing] = useState(false);
  const [editing, setEditing] = useState<{ kind: Kind; instance: Instance | null } | null>(null);
  const [advanced, setAdvanced] = useAdvanced();
  const [find, setFind] = useState("");
  const states = useStates();

  const load = useCallback(async (): Promise<void> => {
    try {
      const [loadedKinds, loaded] = await Promise.all([loadKinds(), loadInstances()]);
      setKindList(loadedKinds);
      setList(loaded);
      setError(loaded.error ?? null);
    } catch (caught) {
      setError(describeError(caught));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const byName = useMemo(() => new Map(kindList.map((kind) => [kind.name, kind])), [kindList]);
  const revision = list?.revision ?? null;
  const instances = list?.instances ?? [];
  const rows = useMemo(
    () => new Map((states.answer?.instances ?? []).map((row) => [row.instance, row])),
    [states.answer],
  );
  const notes = useMemo(() => {
    const by = new Map<string, SetupNote[]>();
    for (const note of states.answer?.setup ?? []) {
      by.set(note.instance, [...(by.get(note.instance) ?? []), note]);
    }
    return by;
  }, [states.answer]);
  const setupOf = (name: string): SetupNote[] => notes.get(name) ?? [];

  // A link with `?edit=name` (a setup note on Home) opens that instance once, then the address is
  // the page's own again.
  useEffect(() => {
    if (list === null || kindList.length === 0 || editing !== null) {
      return;
    }
    const query = window.location.hash.split("?")[1] ?? "";
    const wanted = new URLSearchParams(query).get("edit");
    if (wanted === null) {
      return;
    }
    window.history.replaceState(window.history.state, "", "#/instances");
    const instance = list.instances.find((item) => item.name === wanted);
    const kind = instance !== undefined ? kindList.find((k) => k.name === instance.kind) : undefined;
    if (instance !== undefined && kind !== undefined) {
      setEditing({ kind, instance });
    }
  }, [list, kindList, editing]);

  // By name without regard to case, and with numbers in their natural order (radarr2 before
  // radarr10). This is the page's order only, never config.yaml's.
  const shown = useMemo(
    () =>
      instances
        .filter((instance) => matches(instance, find))
        .sort((a, b) =>
          (a.label ?? a.name).localeCompare(b.label ?? b.name, undefined, {
            numeric: true,
            sensitivity: "base",
          }),
        ),
    [instances, find],
  );

  return (
    <>
      <PageToolbar title="Instances">
        <button
          type="button"
          className="primary"
          disabled={revision === null || kindList.length === 0}
          onClick={() => setChoosing(true)}
        >
          <Plus size={16} aria-hidden />
          Add instance
        </button>
        <button
          type="button"
          disabled={states.busy}
          onClick={() => {
            void load();
            states.refresh();
          }}
        >
          <RefreshCw size={16} aria-hidden />
          Refresh
        </button>
        <button
          type="button"
          aria-pressed={advanced}
          title="Environment variables and files as credential sources"
          onClick={() => setAdvanced(!advanced)}
        >
          <SlidersHorizontal size={16} aria-hidden />
          Show advanced
        </button>
      </PageToolbar>
      <ErrorNote message={error} />
      {list !== null && list.instances.length === 0 && list.revision !== null && (
        <section className="card">
          <p>
            {kindList.length === 0
              ? "This version of MCParr has no service kinds yet."
              : "No instances yet. Add one to let MCParr read that app."}
          </p>
        </section>
      )}
      {instances.length >= SEARCH_FROM && (
        <label className="instances-find">
          Find an instance
          <input
            type="search"
            name="find"
            value={find}
            autoComplete="off"
            onChange={(event) => setFind(event.target.value)}
          />
        </label>
      )}
      {instances.length >= SEARCH_FROM && find.trim() !== "" && (
        <p className="hint" role="status">
          {shown.length === 0
            ? "No instance matches."
            : `${shown.length} of ${instances.length} instances.`}
        </p>
      )}
      <div className="card-grid">
        {shown.map((instance) => {
          const kind = byName.get(instance.kind);
          const row = rows.get(instance.name);
          const state = stateOf(instance, row, states.answer !== null);
          return (
            <button
              key={instance.name}
              type="button"
              className="instance-card"
              disabled={kind === undefined || revision === null}
              onClick={() => kind !== undefined && setEditing({ kind, instance })}
            >
              <span className="instance-head">
                <AppIcon name={kind?.icon} />
                <span className="instance-text">
                  <span className="instance-name">{instance.label ?? instance.name}</span>
                  {instance.label ? (
                    <span className="instance-kind">{`${instance.app} · ${instance.name}`}</span>
                  ) : (
                    says(instance) && <span className="instance-kind">{instance.app}</span>
                  )}
                  <span className="instance-url">
                    {instance.url !== null ? instance.url : "Reads files, no address"}
                  </span>
                </span>
              </span>
              {setupOf(instance.name).map((note) => (
                <span key={note.tool} className="instance-setup" title={note.message}>
                  Setup: {note.tool} needs {note.option}
                </span>
              ))}
              <span className="instance-foot">
                {state !== null && (
                  <span title={state === "not_confirmed" ? UNCONFIRMED : undefined}>
                    <StateLabel
                      state={state}
                      detail={row?.detail}
                      reports={row?.reports}
                      before={row?.before}
                    />
                  </span>
                )}
                {row?.version != null && instance.enabled && (
                  <span className="instance-version">{row.version}</span>
                )}
              </span>
            </button>
          );
        })}
      </div>
      {choosing && (
        <Modal title="Add instance" onClose={() => setChoosing(false)}>
          <KindPicker
            kinds={kindList}
            onPick={(kind) => {
              setChoosing(false);
              setEditing({ kind, instance: null });
            }}
          />
        </Modal>
      )}
      {editing !== null && revision !== null && (
        <InstanceEditor
          kind={editing.kind}
          instance={editing.instance}
          revision={revision}
          advanced={advanced}
          onClose={() => setEditing(null)}
          onSaved={() => {
            setEditing(null);
            void load();
          }}
        />
      )}
    </>
  );
}

// An id to offer for a friendly name (`Radarr UHD` gives `radarr-uhd`): letters and digits, in
// small letters, with hyphens between. The server decides what is allowed; this only offers.
function idFrom(text: string): string {
  return text
    .normalize("NFKD")
    .replace(/[^\x00-\x7f]/g, "")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 32)
    .replace(/-+$/, "");
}

// A search box from this many instances on.
const SEARCH_FROM = 12;

// The app's proper name on a card only where it says more than the instance's own name does.
function says(instance: Instance): boolean {
  return !searchable(instance.name).includes(searchable(instance.app));
}

function matches(instance: Instance, filter: string): boolean {
  const wanted = searchable(filter);
  return [instance.name, instance.label ?? "", instance.app, instance.kind, instance.url ?? ""].some((text) =>
    searchable(text).includes(wanted),
  );
}

// What a card says: switched off and not confirmed are known from the list itself, the rest
// comes from the one kept answer the page asked for (#462). Nothing until it has come.
function stateOf(instance: Instance, row: StateRow | undefined, asked: boolean): StateName | null {
  if (!instance.enabled) {
    return "disabled";
  }
  if (!instance.confirmed) {
    return "not_confirmed";
  }
  if (row !== undefined) {
    return row.state;
  }
  return asked ? null : "checking";
}

// Letters and digits only, without case: "calibre web" finds Calibre-Web, "qbit manage" qbit_manage.
function searchable(text: string): string {
  return text.toLowerCase().replace(/[^\p{L}\p{N}]+/gu, "");
}

function kindMatches(kind: Kind, filter: string): boolean {
  const wanted = searchable(filter);
  return [kind.title, kind.name, ...kind.also].some((text) => searchable(text).includes(wanted));
}

function KindPicker({
  kinds,
  onPick,
}: {
  kinds: Kind[];
  onPick: (kind: Kind) => void;
}): ReactNode {
  const [filter, setFilter] = useState("");
  const shown = kinds
    .filter((kind) => kindMatches(kind, filter))
    .sort((a, b) => a.title.localeCompare(b.title, undefined, { sensitivity: "base" }));
  // The groups in the server's order (group_rank), each once.
  const ranks = new Map(shown.map((kind) => [kind.group, kind.group_rank]));
  const groups = [...ranks.keys()].sort(
    (a, b) => (ranks.get(a) ?? 0) - (ranks.get(b) ?? 0) || a.localeCompare(b),
  );
  const groupId = useId();
  return (
    <>
      <label>
        Find an app
        <input
          type="search"
          autoFocus
          autoComplete="off"
          spellCheck={false}
          value={filter}
          onChange={(event) => setFilter(event.target.value)}
          onKeyDown={(event) => {
            const [only] = shown;
            // Enter that ends an input method's composition is not a choice.
            const composing = event.nativeEvent.isComposing;
            if (event.key === "Enter" && !composing && shown.length === 1 && only !== undefined) {
              event.preventDefault();
              onPick(only);
            }
          }}
        />
      </label>
      {shown.length === 0 && <p className="hint">No app matches.</p>}
      {groups.map((group, index) => (
        <div
          key={group}
          className="kind-group"
          role="group"
          aria-labelledby={`${groupId}-${index}`}
        >
          <h3 id={`${groupId}-${index}`}>{group}</h3>
          <div className="kind-list">
            {shown
              .filter((kind) => kind.group === group)
              .map((kind) => (
                <button key={kind.name} type="button" onClick={() => onPick(kind)}>
                  <span className="kind-title">{kind.title}</span>
                  {kind.also.length > 0 && (
                    <>
                      {" "}
                      <span className="kind-also">also {kind.also.join(", ")}</span>
                    </>
                  )}
                </button>
              ))}
          </div>
        </div>
      ))}
    </>
  );
}

interface EditorProps {
  kind: Kind;
  instance: Instance | null;
  revision: string;
  // Basic shows each credential part as one labelled field; Advanced, every source.
  advanced: boolean;
  onClose: () => void;
  onSaved: () => void;
}

function InstanceEditor({
  kind,
  instance,
  revision,
  advanced,
  onClose,
  onSaved,
}: EditorProps): ReactNode {
  const fields = useMemo(() => fieldsOf(kind.options), [kind.options]);
  const [name, setName] = useState(instance?.name ?? "");
  // What its operator calls it (#468). For a new instance the name below follows it until the name
  // is typed in, and can be changed after.
  const [friendly, setFriendly] = useState(instance?.friendly_name ?? "");
  const [nameTyped, setNameTyped] = useState(instance !== null);
  const [url, setUrl] = useState(instance?.url ?? "");
  const [enabled, setEnabled] = useState(instance?.enabled ?? true);
  const [sources, setSources] = useState<Record<string, SourceForm>>(() =>
    Object.fromEntries(
      kind.credential_parts.map((part) => [part.name, sourceForm(instance, part)]),
    ),
  );
  const [values, setValues] = useState<Record<string, FieldValue>>(() =>
    Object.fromEntries(
      fields.map((field) => [field.name, initialValue(field, instance?.options ?? {})]),
    ),
  );
  // Options the administrator changed; the rest are sent back exactly as the instance has them.
  const [touched, setTouched] = useState<ReadonlySet<string>>(() => new Set());
  const [error, setError] = useState<string | null>(null);
  // The server's refusal of the name, and the allowed name it offers in its place.
  const [nameProblem, setNameProblem] = useState<{ message: string; suggestion: string | null } | null>(null);
  const nameHint = useId();
  const friendlyHint = useId();
  const [friendlyTouched, setFriendlyTouched] = useState(false);
  const friendlyError = useId();
  const [friendlyProblem, setFriendlyProblem] = useState<string | null>(null);
  const nameError = useId();
  const [result, setResult] = useState<TestResult | null>(null);
  const [busy, setBusy] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const original = instance?.name ?? null;

  function draft(): InstanceDraft {
    const credential: Record<string, SourceDraft> = {};
    for (const part of kind.credential_parts) {
      const form = sources[part.name];
      const source = form === undefined ? null : sourceDraft(form);
      if (source !== null) {
        credential[part.name] = source;
      }
    }
    const built: InstanceDraft = {
      kind: kind.name,
      name: name.trim(),
      friendly_name: friendly.trim(),
      enabled,
      credential,
      options: optionValues(fields, values, instance?.options ?? {}, touched),
    };
    return kind.url_required ? { ...built, url: url.trim() } : built;
  }

  async function run(action: () => Promise<void>): Promise<void> {
    setBusy(true);
    setError(null);
    setNameProblem(null);
    try {
      await action();
    } catch (caught) {
      if (caught instanceof ApiError && caught.field === "name") {
        setNameProblem({ message: caught.message, suggestion: caught.suggestion });
      } else if (caught instanceof ApiError && caught.field === "friendly_name") {
        setFriendlyProblem(caught.message);
      } else if (caught instanceof FieldError) {
        setError(caught.message);
      } else if (caught instanceof ApiError && caught.status === 409) {
        setError(`${caught.message}. Close this form and refresh the page.`);
      } else {
        setError(describeError(caught));
      }
    } finally {
      setBusy(false);
    }
  }

  function save(event: FormEvent): void {
    event.preventDefault();
    void run(async () => {
      await saveInstance(original, revision, draft());
      onSaved();
    });
  }

  function test(): void {
    setResult(null);
    void run(async () => setResult(await testInstance(draft(), original)));
  }

  // Sends the credential's login once more, clearing its rejection only if it succeeds (#46).
  // Only this button does it: a Test never does.
  function retryLogin(): void {
    void run(async () => setResult(await testInstance(draft(), original, true)));
  }

  // Confirms the address the instance is saved with, for its credentials. A separate act from
  // Save: an address changed by hand in config.yaml is confirmed only by this.
  function confirmAddress(): void {
    if (original === null) {
      return;
    }
    void run(async () => {
      await confirmInstance(original, revision);
      onSaved();
    });
  }

  // Where the credentials go when the form is tested or saved, if that is an address they are not
  // confirmed for: a new instance, a new name or address, another source, or an address changed
  // by hand. Null if nothing is sent or nothing is new.
  function newAddress(): { address: string; saved: boolean; unconfirmed: boolean } | null {
    const target = originOf(url);
    const sends = kind.credential_parts.some((part) => (sources[part.name]?.source ?? "none") !== "none");
    if (!kind.url_required || target === null || !sends) {
      return null;
    }
    if (instance === null) {
      return { address: target, saved: false, unconfirmed: false };
    }
    const unchanged =
      name.trim() === instance.name &&
      target === originOf(instance.url ?? "") &&
      kind.credential_parts.every((part) => {
        const now = sources[part.name];
        const was = sourceForm(instance, part);
        return now !== undefined && SAME_SOURCE.every((key) => now[key] === was[key]);
      });
    if (instance.confirmed && unchanged) {
      return null;
    }
    return { address: target, saved: unchanged, unconfirmed: !instance.confirmed };
  }

  function remove(): void {
    if (original === null) {
      return;
    }
    void run(async () => {
      await deleteInstance(original, revision);
      onSaved();
    });
  }

  const setSource = (part: string, change: Partial<SourceForm>): void =>
    setSources((current) => {
      const form = current[part];
      return form === undefined ? current : { ...current, [part]: { ...form, ...change } };
    });

  const sending = newAddress();
  const footer = (
    <>
      {original !== null &&
        (confirmDelete ? (
          <>
            <span className="confirm-text">Delete {original}?</span>
            <button type="button" className="danger" disabled={busy} onClick={remove}>
              Yes, delete
            </button>
            <button type="button" onClick={() => setConfirmDelete(false)}>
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
      {kind.testable && (
        <button type="button" disabled={busy} onClick={test}>
          Test
        </button>
      )}
      <button type="button" onClick={onClose}>
        Cancel
      </button>
      <button type="submit" form="instance-form" className="primary" disabled={busy}>
        Save
      </button>
    </>
  );

  return (
    <Modal
      title={original === null ? `Add ${kind.title}` : `Edit ${instance?.label ?? original}`}
      onClose={onClose}
      footer={footer}
      guardEdits
    >
      <form id="instance-form" className="form" onSubmit={save}>
        <label>
          Friendly name
          <input
            name="friendly_name"
            value={friendly}
            onChange={(event) => {
              setFriendly(event.target.value);
              setFriendlyTouched(true);
              setFriendlyProblem(null);
              if (!nameTyped) {
                setName(idFrom(event.target.value));
                setNameProblem(null);
              }
            }}
            maxLength={200}
            autoFocus
            aria-invalid={friendlyProblem !== null}
            aria-describedby={friendlyProblem !== null ? `${friendlyError} ${friendlyHint}` : friendlyHint}
          />
        </label>
        <p className="hint field-note" id={friendlyHint}>
          Optional. Shown first, with the id below small beside it. Any letters, spaces and common
          signs, up to 60 characters.
        </p>
        {instance?.friendly_name_hidden === true && !friendlyTouched && (
          <p className="warn-line" role="status">
            The saved friendly name contains a stored password or key, so pages show it hidden.
            Type another name, or leave this empty to have none.
          </p>
        )}
        {friendlyProblem !== null && (
          <p className="field-error" id={friendlyError} role="alert">
            {friendlyProblem}
          </p>
        )}
        <label>
          Id
          <input
            name="name"
            value={name}
            onChange={(event) => {
              setName(event.target.value);
              setNameTyped(true);
              setNameProblem(null);
            }}
            required
            aria-invalid={nameProblem !== null}
            aria-describedby={nameProblem !== null ? `${nameError} ${nameHint}` : nameHint}
          />
        </label>
        <p className="hint field-note" id={nameHint}>
          What an assistant uses to name this instance. {nameRule()}
        </p>
        {nameProblem !== null && (
          <p className="field-error" id={nameError} role="alert">
            {nameProblem.message}
            {nameProblem.suggestion !== null && (
              <>
                {" "}
                <button
                  type="button"
                  className="link-button"
                  onClick={() => {
                    setName(nameProblem.suggestion ?? name);
                    setNameProblem(null);
                  }}
                >
                  Use {nameProblem.suggestion}
                </button>
              </>
            )}
          </p>
        )}
        {kind.url_required && (
          <label>
            URL
            <input
              name="url"
              type="url"
              placeholder="http://192.0.2.10:8989"
              value={url}
              onChange={(event) => setUrl(event.target.value)}
              required
            />
            {kind.url_note !== null && <span className="hint">{kind.url_note}</span>}
          </label>
        )}
        <label className="checkbox">
          <input
            type="checkbox"
            checked={enabled}
            onChange={(event) => setEnabled(event.target.checked)}
          />
          Enabled
        </label>
        {(kind.alternatives ?? []).length > 0 && (
          <p className="hint">
            Give one credential:{" "}
            {(kind.alternatives ?? [])
              .map((parts) => parts.map((name) => partLabel(kind, name)).join(" and "))
              .join(", or ")}
            .
          </p>
        )}
        {kind.credential_parts.map((part) => {
          const form = sources[part.name];
          if (form !== undefined && !advanced) {
            return <BasicPart key={part.name} part={part} form={form} onChange={setSource} />;
          }
          return form === undefined ? null : (
            <fieldset key={part.name}>
              <legend>
                {part.label}
                {part.required ? "" : " (optional)"}
              </legend>
              <label>
                Source
                <select
                  value={form.source}
                  onChange={(event) =>
                    setSource(part.name, { source: event.target.value as Source })
                  }
                >
                  {(Object.keys(SOURCE_LABELS) as Source[])
                    .filter((source) => source !== "none" || !part.required)
                    .map((source) => (
                    <option key={source} value={source}>
                      {SOURCE_LABELS[source]}
                    </option>
                  ))}
                </select>
              </label>
              {form.source === "stored" && (
                <label>
                  Value
                  <input
                    type={part.secret ? "password" : "text"}
                    autoComplete="off"
                    spellCheck={false}
                    placeholder={form.isSet ? "set; type to replace it" : ""}
                    value={form.value}
                    onChange={(event) => setSource(part.name, { value: event.target.value })}
                  />
                </label>
              )}
              {form.source === "env" && (
                <label>
                  Variable name
                  <input
                    value={form.env}
                    onChange={(event) => setSource(part.name, { env: event.target.value })}
                  />
                </label>
              )}
              {form.source === "file" && (
                <>
                  <label>
                    File path
                    <input
                      value={form.file}
                      onChange={(event) => setSource(part.name, { file: event.target.value })}
                    />
                  </label>
                  <label>
                    Format
                    <select
                      value={form.format}
                      onChange={(event) =>
                        setSource(part.name, { format: event.target.value as FileFormat })
                      }
                    >
                      <option value="raw">The whole file</option>
                      <option value="dotenv">A key in a .env file</option>
                      <option value="yaml">A key in a YAML file</option>
                    </select>
                  </label>
                  {form.format !== "raw" && (
                    <label>
                      Key
                      <input
                        value={form.key}
                        onChange={(event) => setSource(part.name, { key: event.target.value })}
                      />
                    </label>
                  )}
                </>
              )}
            </fieldset>
          );
        })}
        {fields.length > 0 && (
          <fieldset>
            <legend>Options</legend>
            {fields.map((field) => (
              <OptionField
                key={field.name}
                field={field}
                value={values[field.name] ?? ""}
                names={
                  kind.choices?.includes(field.name) === true
                    ? {
                        instance: original,
                        advanced,
                        addressChanged: original !== null && url.trim() !== (instance?.url ?? ""),
                      }
                    : undefined
                }
                onChange={(value) => {
                  setTouched((current) => new Set(current).add(field.name));
                  setValues((current) => ({ ...current, [field.name]: value }));
                }}
              />
            ))}
          </fieldset>
        )}
      </form>
      {sending !== null && (
        <p className="address-line" role="note">
          {sending.saved
            ? `Test sends the credential to ${sending.address}, which is not confirmed. Save does not confirm it.`
            : sending.unconfirmed
              ? `${sending.address} is not confirmed yet. Saving these changes, a rename included, confirms it for the credential. Test sends the credential there without confirming it.`
              : `Test sends the credential to ${sending.address}. Save confirms that address for it.`}
        </p>
      )}
      {original !== null && instance !== null && !instance.confirmed && (
        <div className="confirm-address">
          <p className="hint">
            {instance.url === null
              ? "This instance has no address to confirm."
              : `The saved address ${instance.url} is not confirmed. MCParr sends no credential to it until you do. Confirming closes this form, so save any edits first.`}
          </p>
          {instance.url !== null && (
            <button type="button" disabled={busy} onClick={confirmAddress}>
              <ShieldCheck size={16} aria-hidden />
              Confirm address {instance.url}
            </button>
          )}
        </div>
      )}
      <ErrorNote message={error} />
      {result !== null && (
        <p className={`test-result test-${result.state}`} role="status">
          Test: {result.state}
          {result.version !== null && `, version ${result.version}`}
          {result.detail !== null && `: ${result.detail}`}
        </p>
      )}
      {result?.login_withheld === true && (
        <div className="login-retry">
          <p className="hint">{RETRY_LOGIN}</p>
          <button type="button" disabled={busy} onClick={retryLogin}>
            Send one login again
          </button>
        </div>
      )}
    </Modal>
  );
}

interface OptionProps {
  field: Field;
  value: FieldValue;
  onChange: (value: FieldValue) => void;
  // Set where the option is a list of names the app can list (#503): the saved instance to read
  // them from (null for a new one), and whether the advanced setting is on.
  names?: { instance: string | null; advanced: boolean; addressChanged: boolean } | undefined;
}

// A credential part in Basic mode: one field for a value MCParr stores. A part that comes from an
// environment variable or a file is shown, not changed, and a Save keeps it.
function BasicPart({
  part,
  form,
  onChange,
}: {
  part: CredentialPart;
  form: SourceForm;
  onChange: (part: string, change: Partial<SourceForm>) => void;
}): ReactNode {
  const title = `${part.label}${part.required ? "" : " (optional)"}`;
  if (form.source === "env" || form.source === "file") {
    const from =
      form.source === "env"
        ? `the environment variable ${form.env}`
        : `the file ${form.file}`;
    return (
      <p className="hint">
        {title}: from {from}. Show advanced to change it.
      </p>
    );
  }
  return (
    <>
      <label>
        {title}
        <input
          type={part.secret ? "password" : "text"}
          autoComplete="off"
          spellCheck={false}
          placeholder={form.isSet ? "set; type to replace it" : ""}
          value={form.value}
          onChange={(event) => {
            const value = event.target.value;
            // Typed, it is stored; left empty, a part already set keeps its value, and an optional
            // part never set stays not set.
            const stored = value !== "" || form.isSet || part.required;
            onChange(part.name, { value, source: stored ? "stored" : "none" });
          }}
        />
      </label>
      {form.isSet && !part.required && (
        <p className="hint">{part.label} is set. To remove it, use Show advanced.</p>
      )}
    </>
  );
}

function OptionField({ field, value, onChange, names }: OptionProps): ReactNode {
  const label = `${field.label}${field.required ? "" : " (optional)"}`;
  const hint =
    field.description === null ? null : <span className="hint">{field.description}</span>;
  if (names !== undefined && field.type === "json") {
    return (
      <NameChoices
        label={field.label}
        noun="container"
        nouns="containers"
        intro="All containers on this Docker host are listed below, not only media services. Check only the ones whose logs MCParr may read. A log can hold more than you expect."
        introTyped="Type the name of each container whose logs MCParr may read. A log can hold more than you expect."
        option={field.name}
        instance={names.instance}
        value={value}
        onChange={onChange}
        advanced={names.advanced}
        addressChanged={names.addressChanged}
      />
    );
  }
  const unset =
    field.required && !field.nullable
      ? null
      : field.required
        ? "None"
        : `Default (${defaultText(field)})`;
  if (field.type === "boolean" || field.type === "enum") {
    const choices: [string, string][] =
      field.type === "boolean"
        ? [
            ["true", "On"],
            ["false", "Off"],
          ]
        : field.choices.map((choice, index) => [String(index), String(choice)]);
    return (
      <label>
        {label}
        <select value={value} onChange={(event) => onChange(event.target.value)}>
          {(unset !== null || value === UNSET) && (
            <option value={UNSET}>{unset ?? "Choose"}</option>
          )}
          {offersNone(field) && <option value={NONE}>None</option>}
          {choices.map(([key, text]) => (
            <option key={key} value={key}>
              {text}
            </option>
          ))}
        </select>
        {hint}
      </label>
    );
  }
  const placeholder = unset === null ? "" : `default: ${defaultText(field)}`;
  const none = offersNone(field) ? (
    <label className="checkbox">
      <input
        type="checkbox"
        checked={value === NONE}
        onChange={(event) => onChange(event.target.checked ? NONE : UNSET)}
      />
      None
    </label>
  ) : null;
  if (field.type === "json") {
    return (
      <label>
        {label} (JSON)
        <textarea
          rows={4}
          placeholder={placeholder}
          value={value === NONE ? "" : value}
          disabled={value === NONE}
          onChange={(event) => onChange(event.target.value)}
        />
        {none}
        {hint}
      </label>
    );
  }
  return (
    <label>
      {label}
      <input
        inputMode={field.type === "string" ? undefined : "decimal"}
        placeholder={placeholder}
        value={value === NONE ? "" : value}
        disabled={value === NONE}
        onChange={(event) => onChange(event.target.value)}
      />
      {none}
      {hint}
    </label>
  );
}

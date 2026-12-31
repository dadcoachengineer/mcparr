import { Plus, RefreshCw, ShieldCheck, SlidersHorizontal } from "lucide-react";
import {
  type FormEvent,
  type ReactNode,
  useCallback,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
} from "react";

import {
  ApiError,
  type FieldProblem,
  checkInstance,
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
import { LogCheck } from "../components/LogCheck";
import { NameChoices } from "../components/NameChoices";
import { RecordRows } from "../components/RecordRows";
import { StateLabel } from "../components/StateLabel";
import { useAdvanced, useStates } from "../hooks";
import { problemSentence } from "../problem";
import {
  defaultText,
  emptyRow,
  type Field,
  FieldErrors,
  type FieldValue,
  fieldsOf,
  initialValue,
  NONE,
  offersNone,
  optionValues,
  rowsOf,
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
      // Said also for an optional part: one left "none" would be removed by the next Save.
      return { ...form, source: "stored", isSet: view.set };
    case "env":
      return { ...form, source: "env", env: view.env };
    case "file":
      return { ...form, source: "file", file: view.file, format: view.format, key: view.key ?? "" };
  }
}

function partLabel(kind: Kind, name: string): string {
  return kind.credential_parts.find((part) => part.name === name)?.label ?? name;
}

// The sentence for stored values a Save would remove (#682): a part with one whose source is now
// anything but a stored value. Null if there is none.
function removalWarning(
  kind: Kind,
  instance: Instance | null,
  sources: Record<string, SourceForm>,
): string | null {
  const labels = kind.credential_parts
    .filter((part) => {
      const view = instance?.credential[part.name];
      return view?.source === "stored" && view.set && sources[part.name]?.source !== "stored";
    })
    // In the middle of a sentence: "User name" is "user name", and "API key" stays.
    .map(({ label }) => label.replace(/^[A-Z](?=[a-z])/, (first) => first.toLowerCase()));
  const last = labels.pop();
  if (last === undefined) {
    return null;
  }
  const all = labels.length === 0 ? last : `${labels.join(", ")} and ${last}`;
  return `Saving removes the stored ${all}.`;
}

// In the basic view, typing another login whole replaces the stored one (#682): the stored parts of
// the other alternative that were not typed into are not set. Only stored parts: a variable or a
// file is not dropped by typing, since the line above Save speaks of stored values only.
function replaceTyped(kind: Kind, sources: Record<string, SourceForm>): Record<string, SourceForm> {
  const typed = (name: string): boolean =>
    sources[name]?.source === "stored" && sources[name].value.trim() !== "";
  const alternatives = kind.alternatives ?? [];
  // With both typed whole, neither is left untouched below, and the server says which it takes.
  const whole = alternatives.find((parts) => parts.every(typed));
  if (whole === undefined) {
    return sources;
  }
  const others = new Set(alternatives.flat().filter((name) => !whole.includes(name)));
  return Object.fromEntries(
    Object.entries(sources).map(([name, form]) => [
      name,
      others.has(name) && form.source === "stored" && form.value === ""
        ? { ...form, source: "none" as const }
        : form,
    ]),
  );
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
          title="Credential sources and options that few people need"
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
          onShowAdvanced={() => setAdvanced(true)}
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
  // Turns the advanced setting on, for a wrong field that is only there with it (#558).
  onShowAdvanced: () => void;
  onClose: () => void;
  onSaved: () => void;
}

// A field the page itself refuses, before anything is sent.
interface Fault {
  place: string;
  message: string;
}

// The page's own faults, and what the server's check of the rest of the form answered.
class FormFaults extends Error {
  readonly faults: Fault[];
  readonly checked: unknown;

  constructor(faults: Fault[], checked: unknown) {
    super(faults.map((fault) => fault.message).join(" "));
    this.faults = faults;
    this.checked = checked;
  }
}

const CHANGED_SINCE = "The form has changed since: save again.";

// A field of the form that the server refused, as the page marks it (#558): the sentence under the
// field, the mark on the field, and what a screen reader is told.
export interface Mark {
  ref: (element: HTMLElement | null) => void;
  invalid: boolean;
  describedBy: string | undefined;
  message: string | null;
  id: string;
}

// Where a refusal's field stands: a place per input. A credential part or an option the server
// could not name stands at the group (``credential:`` and ``option:``).
function placeOf(problem: FieldProblem): string {
  switch (problem.field) {
    case "credential":
      return `credential:${problem.key ?? ""}`;
    case "options":
      return `option:${problem.key ?? ""}`;
    default:
      return problem.field;
  }
}

function InstanceEditor({
  kind,
  instance,
  revision,
  advanced,
  onShowAdvanced,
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
  // What a Save or a Test sends, and what the line above Save speaks of.
  const meant = advanced ? sources : replaceTyped(kind, sources);
  // The advanced view shows each source, so it starts from what the basic view would have sent.
  const showAdvanced = (): void => {
    setSources(meant);
    onShowAdvanced();
  };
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
  // The fields the server refused, other than the two names, which have their own marks above; where
  // the focus goes; and the line said where a refusal is of fields changed since it was asked.
  const [containerNames, setContainerNames] = useState<string[] | null>(null);
  const [problems, setProblems] = useState<
    { place: string; message: string }[]
  >([]);
  const [focusAt, setFocusAt] = useState<{
    place: string;
    round: number;
  } | null>(null);
  const [summary, setSummary] = useState<string | null>(null);
  const refs = useRef(new Map<string, HTMLElement | null>());
  const marksId = useId();
  const wrong =
    problems.length +
    (nameProblem !== null ? 1 : 0) +
    (friendlyProblem !== null ? 1 : 0);
  const mark = (place: string): Mark => {
    const found = problems.find((problem) => problem.place === place);
    const id = `${marksId}${place.replace(/\W/g, "-")}`;
    return {
      ref: (element) => void refs.current.set(place, element),
      invalid: found !== undefined,
      describedBy: found !== undefined ? id : undefined,
      message: found?.message ?? null,
      id,
    };
  };
  const clearPlace = (place: string): void =>
    setProblems((current) =>
      current.filter((problem) => problem.place !== place),
    );
  // The page's order, which the first wrong field is found in.
  const order = [
    "friendly_name",
    "name",
    "url",
    "credential:",
    ...kind.credential_parts.map((part) => `credential:${part.name}`),
    "option:",
    ...fields.flatMap((field) => [
      `option:${field.name}`,
      ...(field.type === "records" ? rowsOf(values[field.name] ?? "") : []).flatMap((_, row) =>
        field.columns.map((column) => `option:${field.name}.${row}.${column.name}`),
      ),
    ]),
  ];
  // What is shown: an advanced field only with the advanced setting on. Its refusal is still said.
  const shownFields = fields.filter((field) => advanced || !field.advanced);
  const hiddenProblems = problems.filter((problem) =>
    fields.some(
      (field) =>
        !shownFields.includes(field) &&
        (problem.place === `option:${field.name}` || problem.place.startsWith(`option:${field.name}.`)),
    ),
  );
  // A row removed by its button is an edit too, though no value was typed. A row with every box
  // empty is not sent, so adding one is none.
  const filled = (value: string): string =>
    JSON.stringify(rowsOf(value).filter((row) => !emptyRow(row)));
  const rowsChanged = fields.some(
    (field) =>
      field.type === "records" &&
      touched.has(field.name) &&
      filled(values[field.name] ?? "") !== filled(initialValue(field, instance?.options ?? {})),
  );
  // Focus goes to the first wrong field once it is on the page: after the render that marks it,
  // and again after the advanced setting turns on a field that was not there.
  useEffect(() => {
    if (focusAt === null) {
      return;
    }
    const direct = refs.current.get(focusAt.place);
    const target =
      direct ??
      (focusAt.place === "option:"
        ? refs.current.get(`option:${fields[0]?.name ?? ""}`)
        : undefined);
    target?.focus();
  }, [focusAt, advanced, fields]);
  const [result, setResult] = useState<TestResult | null>(null);
  const [busy, setBusy] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const original = instance?.name ?? null;

  // What the form holds, and the faults the page itself finds. A field with a fault is left out
  // of the draft, which is then only checked, never saved or tested.
  function draft(): { built: InstanceDraft; faults: Fault[] } {
    const credential: Record<string, SourceDraft> = {};
    for (const part of kind.credential_parts) {
      const form = meant[part.name];
      const source = form === undefined ? null : sourceDraft(form);
      if (source !== null) {
        credential[part.name] = source;
      }
    }
    // The page's own faults are gathered, so that all are marked at once. An empty address is
    // one of them.
    const faults: Fault[] = [];
    if (kind.url_required && url.trim() === "") {
      faults.push({ place: "url", message: "A URL is required for this app." });
    }
    let options: Record<string, unknown> = {};
    try {
      options = optionValues(fields, values, instance?.options ?? {}, touched);
    } catch (caught) {
      if (!(caught instanceof FieldErrors)) {
        throw caught;
      }
      for (const error of caught.errors) {
        faults.push({ place: `option:${error.field}`, message: error.message });
      }
      const unread = new Set(caught.errors.map((error) => error.field));
      options = optionValues(
        fields.filter((field) => !unread.has(field.name)),
        values,
        Object.fromEntries(
          Object.entries(instance?.options ?? {}).filter(([name]) => !unread.has(name)),
        ),
        touched,
      );
    }
    const built: InstanceDraft = {
      kind: kind.name,
      name: name.trim(),
      friendly_name: friendly.trim(),
      enabled,
      credential,
      options,
    };
    return { built: kind.url_required ? { ...built, url: url.trim() } : built, faults };
  }

  // The draft to save or test. Where the page itself refuses a field, nothing is saved or sent to
  // the app: the server is asked what else is wrong, so that one press marks every field (#619).
  async function checkedDraft(saving: boolean): Promise<InstanceDraft> {
    const { built, faults } = draft();
    if (faults.length === 0) {
      return built;
    }
    let checked: unknown = null;
    try {
      await checkInstance(built, original, saving);
    } catch (caught) {
      checked = caught;
    }
    throw new FormFaults(faults, checked);
  }

  // What a place of the form holds now, as text: a refusal that comes back after the person has
  // changed a field must not mark it (#558). Read through a ref, since the answer comes after the
  // render this function was made in.
  const stampOf = (place: string): string => {
    if (place === "name") return name;
    if (place === "friendly_name") return friendly;
    if (place === "url") return url;
    if (place === "credential:") return JSON.stringify(sources);
    if (place.startsWith("credential:")) return JSON.stringify(sources[place.slice(11)] ?? null);
    if (place === "option:") return JSON.stringify(values);
    if (place.startsWith("option:")) {
      const option = place.slice(7).split(".")[0] ?? "";
      const value = values[option] ?? null;
      // An empty row is dropped as the form is sent, which is not a change to it.
      return fields.some((field) => field.name === option && field.type === "records")
        ? JSON.stringify(rowsOf(value ?? "").filter((row) => !emptyRow(row)))
        : JSON.stringify(value);
    }
    return "";
  };
  const latest = useRef(stampOf);
  latest.current = stampOf;

  async function run(action: () => Promise<void>): Promise<void> {
    const places = ["name", "friendly_name", "url", ...order];
    const sent = new Map(places.map((place) => [place, stampOf(place)]));
    const unchanged = (place: string): boolean => latest.current(place) === sent.get(place);
    // Rows with every box empty are not sent, so they leave the form: a row's number is then the
    // one the server names.
    setValues((current) => {
      const next = { ...current };
      for (const field of fields) {
        const value = current[field.name] ?? "";
        if (field.type === "records" && value !== "") {
          next[field.name] = JSON.stringify(rowsOf(value).filter((row) => !emptyRow(row)));
        }
      }
      return next;
    });
    setBusy(true);
    setError(null);
    setSummary(null);
    setNameProblem(null);
    setFriendlyProblem(null);
    setProblems([]);
    try {
      await action();
    } catch (caught) {
      if (caught instanceof FormFaults) {
        const { faults, checked } = caught;
        const refusal = checked instanceof ApiError ? checked : null;
        showProblems(refusal, faults, unchanged);
        // A check that could not be made: its sentence stands beside the page's own marks.
        if (checked !== null && (refusal === null || refusal.problems.length === 0)) {
          setError(describeError(checked));
        }
      } else if (
        caught instanceof ApiError &&
        caught.problems.length > 0 &&
        showProblems(caught, [], unchanged)
      ) {
        // Marked at its fields.
      } else if (
        caught instanceof ApiError &&
        (caught.field === "name" || caught.field === "friendly_name") &&
        !unchanged(caught.field)
      ) {
        setSummary(CHANGED_SINCE);
      } else if (caught instanceof ApiError && caught.field === "name") {
        setNameProblem({
          message: caught.message,
          suggestion: caught.suggestion,
        });
        setFocusAt({ place: "name", round: Date.now() });
      } else if (
        caught instanceof ApiError &&
        caught.field === "friendly_name"
      ) {
        setFriendlyProblem(caught.message);
        setFocusAt({ place: "friendly_name", round: Date.now() });
      } else if (caught instanceof ApiError && caught.status === 409) {
        setError(`${caught.message}. Close this form and refresh the page.`);
      } else {
        setError(describeError(caught));
      }
    } finally {
      setBusy(false);
    }
  }

  // Marks every field the page or a refusal names, puts the focus on the first in the page's
  // order, and says how many there are where there are several. The page's sentence stands for
  // its own fields. False where there is none this page can mark.
  function showProblems(
    refusal: ApiError | null,
    faults: Fault[],
    unchanged: (place: string) => boolean,
  ): boolean {
    const own = new Set(faults.map((fault) => fault.place));
    const placed = faults.filter((fault) => unchanged(fault.place));
    let named: { message: string; suggestion: string | null } | null = null;
    let friendlyMessage: string | null = null;
    let skipped = faults.length - placed.length;
    for (const problem of refusal?.problems ?? []) {
      const place = problem.field === "options" || problem.field === "credential" ? placeOf(problem) : problem.field;
      if (own.has(place)) {
        continue;
      }
      if (!unchanged(place)) {
        skipped += 1;
      } else if (problem.field === "name") {
        named = { message: problem.message, suggestion: refusal?.suggestion ?? null };
      } else if (problem.field === "friendly_name") {
        friendlyMessage = problem.message;
      } else if (["url", "credential", "options"].includes(problem.field)) {
        placed.push({ place, message: problem.message });
      }
    }
    const count =
      placed.length +
      (named !== null ? 1 : 0) +
      (friendlyMessage !== null ? 1 : 0);
    if (count === 0) {
      if (skipped > 0) {
        setSummary(CHANGED_SINCE);
        return true;
      }
      return false;
    }
    setNameProblem(named);
    setFriendlyProblem(friendlyMessage);
    setProblems(placed);
    const places = new Set([
      ...placed.map((item) => item.place),
      ...(named !== null ? ["name"] : []),
      ...(friendlyMessage !== null ? ["friendly_name"] : []),
    ]);
    const first = order.find((place) => places.has(place)) ?? [...places][0];
    if (first !== undefined) {
      setFocusAt({ place: first, round: Date.now() });
    }
    return true;
  }

  function save(event: FormEvent): void {
    event.preventDefault();
    void run(async () => {
      await saveInstance(original, revision, await checkedDraft(true));
      onSaved();
    });
  }

  function test(): void {
    setResult(null);
    void run(async () => setResult(await testInstance(await checkedDraft(false), original)));
  }

  // Sends the credential's login once more, clearing its rejection only if it succeeds (#46).
  // Only this button does it: a Test never does.
  function retryLogin(): void {
    void run(async () =>
      setResult(await testInstance(await checkedDraft(false), original, true)),
    );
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
    const sends = kind.credential_parts.some((part) => (meant[part.name]?.source ?? "none") !== "none");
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
        const now = meant[part.name];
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

  const setSource = (part: string, change: Partial<SourceForm>): void => {
    clearPlace(`credential:${part}`);
    clearPlace("credential:");
    setSources((current) => {
      const form = current[part];
      return form === undefined ? current : { ...current, [part]: { ...form, ...change } };
    });
  };

  const sending = mark("url").invalid ? null : newAddress();
  const removal = removalWarning(kind, instance, meant);
  const removalId = useId();
  // What is wrong with the fields, said beside Save: it follows the marks, so it goes as they do.
  const fieldLine =
    wrong > 1
      ? `${wrong} fields need a change.`
      : (nameProblem?.message ?? friendlyProblem ?? problems[0]?.message ?? summary);
  const footer = (
    <>
      {/* There before it says anything, so that a screen reader hears it arrive. */}
      <div className="removal-warning" aria-live="polite" aria-atomic="true">
        {removal !== null && (
          <p className="warn-line" id={removalId}>
            {removal}
          </p>
        )}
      </div>
      {(error !== null || fieldLine !== null) && (
        <div className="footer-error" role="alert">
          {error !== null && <p className="error">{error}</p>}
          {fieldLine !== null && <p className="error">{fieldLine}</p>}
        </div>
      )}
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
      <button
        type="submit"
        form="instance-form"
        className="primary"
        disabled={busy}
        aria-describedby={removal !== null ? removalId : undefined}
      >
        Save
      </button>
    </>
  );

  return (
    <Modal
      title={original === null ? `Add ${kind.title}` : `Edit ${instance?.label ?? original}`}
      onClose={onClose}
      footer={footer}
      pinFooter
      guardEdits
      changed={rowsChanged}
    >
      <form id="instance-form" className="form" noValidate onSubmit={save}>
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
            ref={(element) => void refs.current.set("friendly_name", element)}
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
          <p
            className="field-error"
            id={friendlyError}
          >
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
            ref={(element) => void refs.current.set("name", element)}
            aria-invalid={nameProblem !== null}
            aria-describedby={nameProblem !== null ? `${nameError} ${nameHint}` : nameHint}
          />
        </label>
        <p className="hint field-note" id={nameHint}>
          What an assistant uses to name this instance. {nameRule()}
        </p>
        {nameProblem !== null && (
          <p
            className="field-error"
            id={nameError}
          >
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
              onChange={(event) => {
                setUrl(event.target.value);
                clearPlace("url");
              }}
              required
              ref={mark("url").ref}
              aria-invalid={mark("url").invalid}
              aria-describedby={mark("url").describedBy}
            />
            {kind.url_note !== null && <span className="hint">{kind.url_note}</span>}
          </label>
        )}
        <FieldNote mark={mark("url")} />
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
        <FieldNote
          mark={mark("credential:")}
          takesFocus
          onShowAdvanced={advanced ? undefined : showAdvanced}
        />
        {kind.credential_parts.map((part) => {
          const form = sources[part.name];
          const here = mark(`credential:${part.name}`);
          if (form !== undefined && !advanced) {
            return (
              <BasicPart
                key={part.name}
                part={part}
                form={form}
                onChange={setSource}
                mark={here}
                onShowAdvanced={() => {
                  showAdvanced();
                  setFocusAt({
                    place: `credential:${part.name}`,
                    round: Date.now(),
                  });
                }}
              />
            );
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
                    ref={here.ref}
                    aria-invalid={here.invalid}
                    aria-describedby={here.describedBy}
                    onChange={(event) =>
                      setSource(part.name, { value: event.target.value })
                    }
                  />
                </label>
              )}
              {form.source === "env" && (
                <label>
                  Variable name
                  <input
                    value={form.env}
                    ref={here.ref}
                    aria-invalid={here.invalid}
                    aria-describedby={here.describedBy}
                    onChange={(event) =>
                      setSource(part.name, { env: event.target.value })
                    }
                  />
                </label>
              )}
              {form.source === "file" && (
                <>
                  <label>
                    File path
                    <input
                      value={form.file}
                      ref={here.ref}
                      aria-invalid={here.invalid}
                      aria-describedby={here.describedBy}
                      onChange={(event) =>
                        setSource(part.name, { file: event.target.value })
                      }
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
              <FieldNote mark={here} />
            </fieldset>
          );
        })}
        {hiddenProblems.map((problem) => {
          const here = mark(problem.place);
          return (
            <p key={problem.place} className="field-error" id={here.id}>
              {here.message}{" "}
              <button
                type="button"
                className="link-button"
                onClick={() => {
                  showAdvanced();
                  setFocusAt({ place: problem.place, round: Date.now() });
                }}
              >
                Show advanced
              </button>
            </p>
          );
        })}
        {(shownFields.length > 0 || mark("option:").message !== null) && (
          <fieldset>
            <legend>Options</legend>
            <FieldNote mark={mark("option:")} />
            {shownFields.map((field) =>
              field.type === "records" ? (
                <RecordRows
                  key={field.name}
                  field={field}
                  value={values[field.name] ?? ""}
                  mark={mark}
                  onChange={(value, place) => {
                    const option = `option:${field.name}`;
                    setProblems((current) =>
                      current.filter(
                        (problem) =>
                          problem.place !== option &&
                          problem.place !== "option:" &&
                          (place === null
                            ? !problem.place.startsWith(`${option}.`)
                            : problem.place !== place),
                      ),
                    );
                    setTouched((current) => new Set(current).add(field.name));
                    setValues((current) => ({ ...current, [field.name]: value }));
                  }}
                />
              ) : (
              <OptionField
                key={field.name}
                field={field}
                mark={mark(`option:${field.name}`)}
                onNames={setContainerNames}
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
                  clearPlace(`option:${field.name}`);
                  clearPlace("option:");
                  setTouched((current) => new Set(current).add(field.name));
                  setValues((current) => ({ ...current, [field.name]: value }));
                }}
              />
              ),
            )}
            {kind.name === "docker" && original !== null && (
              <LogCheck
                names={containerNames}
                instance={original}
                ticked={values["log_containers"] ?? "[]"}
                addressChanged={url.trim() !== (instance?.url ?? "")}
              />
            )}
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
      {result !== null && (
        <p className={`test-result test-${result.state}`} role="status">
          {testSays(result)}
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

// The Test button's line: the version and any note where it works, else what is wrong.
function testSays(result: TestResult): string {
  if (result.state !== "ok") {
    const at = result.version === null ? "" : ` (version ${result.version})`;
    return `Test: ${problemSentence(result.state, result.detail)}${at}`;
  }
  const version = result.version === null ? "" : `, version ${result.version}`;
  return `Test: ok${version}${result.detail === null ? "" : `: ${result.detail}`}`;
}

interface OptionProps {
  field: Field;
  value: FieldValue;
  onChange: (value: FieldValue) => void;
  // Set where the option is a list of names the app can list (#503): the saved instance to read
  // them from (null for a new one), and whether the advanced setting is on.
  names?:
    | { instance: string | null; advanced: boolean; addressChanged: boolean }
    | undefined;
  mark: Mark;
  // Told the names an option chosen from a list read (see NameChoices).
  onNames?: ((names: string[] | null) => void) | undefined;
}

// The sentence under a wrong field, in the style the names use: tied to the field by its id, which
// the field's aria-describedby names. The alert is beside Save, so this one is none.
// One that is about no single input takes the focus itself, which scrolls it into view, and in the
// basic view offers the advanced one.
function FieldNote({
  mark,
  takesFocus = false,
  onShowAdvanced,
}: {
  mark: Mark;
  takesFocus?: boolean;
  onShowAdvanced?: (() => void) | undefined;
}): ReactNode {
  return mark.message === null ? null : (
    <p
      className="field-error"
      id={mark.id}
      ref={takesFocus ? mark.ref : undefined}
      tabIndex={takesFocus ? -1 : undefined}
    >
      {mark.message}
      {onShowAdvanced !== undefined && (
        <>
          {" "}
          <button type="button" className="link-button" onClick={onShowAdvanced}>
            Show advanced
          </button>
        </>
      )}
    </p>
  );
}

// A credential part in Basic mode: one field for a value MCParr stores. A part that comes from an
// environment variable or a file is shown, not changed, and a Save keeps it.
function BasicPart({
  part,
  form,
  onChange,
  mark,
  onShowAdvanced,
}: {
  part: CredentialPart;
  form: SourceForm;
  onChange: (part: string, change: Partial<SourceForm>) => void;
  mark: Mark;
  onShowAdvanced: () => void;
}): ReactNode {
  const title = `${part.label}${part.required ? "" : " (optional)"}`;
  if (form.source === "env" || form.source === "file") {
    const from =
      form.source === "env"
        ? `the environment variable ${form.env}`
        : `the file ${form.file}`;
    return (
      <>
        <p className="hint">
          {title}: from {from}. Show advanced to change it.
        </p>
        {mark.message !== null && (
          <p
            className="field-error"
            id={mark.id}
          >
            {mark.message}{" "}
            <button
              type="button"
              className="link-button"
              onClick={onShowAdvanced}
            >
              Show advanced
            </button>
          </p>
        )}
      </>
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
          ref={mark.ref}
          aria-invalid={mark.invalid}
          aria-describedby={mark.describedBy}
          onChange={(event) => {
            const value = event.target.value;
            // Typed, it is stored; left empty, a part already set keeps its value, and an optional
            // part never set stays not set.
            const stored = value !== "" || form.isSet || part.required;
            onChange(part.name, { value, source: stored ? "stored" : "none" });
          }}
        />
      </label>
      <FieldNote mark={mark} />
      {form.isSet && !part.required && (
        <p className="hint">{part.label} is set. To remove it, use Show advanced.</p>
      )}
    </>
  );
}

function OptionField({
  field,
  value,
  onChange,
  names,
  mark,
  onNames,
}: OptionProps): ReactNode {
  const label = `${field.label}${field.required ? "" : " (optional)"}`;
  const hint =
    field.description === null ? null : (
      <span className="hint">{field.description}</span>
    );
  const aria = {
    ref: mark.ref,
    "aria-invalid": mark.invalid,
    "aria-describedby": mark.describedBy,
  };
  if (names !== undefined && field.type === "json") {
    return (
      <NameChoices
        problem={mark}
        onRead={onNames}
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
      <>
        <label>
          {label}
          <select
            value={value}
            {...aria}
            onChange={(event) => onChange(event.target.value)}
          >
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
        <FieldNote mark={mark} />
      </>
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
      <>
        <label>
          {label} (JSON)
          <textarea
            {...aria}
            rows={4}
            placeholder={placeholder}
            value={value === NONE ? "" : value}
            disabled={value === NONE}
            onChange={(event) => onChange(event.target.value)}
          />
          {none}
          {hint}
        </label>
        <FieldNote mark={mark} />
      </>
    );
  }
  return (
    <>
      <label>
        {label}
        <input
          {...aria}
          inputMode={field.type === "string" ? undefined : "decimal"}
          placeholder={placeholder}
          value={value === NONE ? "" : value}
          disabled={value === NONE}
          onChange={(event) => onChange(event.target.value)}
        />
        {none}
        {hint}
      </label>
      <FieldNote mark={mark} />
    </>
  );
}

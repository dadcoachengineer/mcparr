import {
  ChevronRight,
  ChevronsDownUp,
  ChevronsUpDown,
  RefreshCw,
  Save,
  Search,
  X,
} from "lucide-react";
import {
  memo,
  type ReactNode,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";

import {
  ApiError,
  type AppView,
  type AppsSave,
  type AppsView,
  apps as loadApps,
  describeError,
  dropUnknownOverrides,
  type MaskingChanges,
  maskingChanges,
  type MaskState,
  saveApps,
  type Switch,
  type ToolView,
} from "../api";
import { ErrorNote, NotAppliedNote, PageToolbar } from "../components/Layout";
import { readStored, useLeaveGuard, writeStored } from "../hooks";
import {
  ChangeLog,
  Choice,
  CredentialNote,
  type Draft,
  draftOf,
  MaskingPart,
  maskingEdits,
  narrowedKinds,
  Problems,
  widenedKinds,
} from "./Masking";
import { effective, flipped, isOn, type Overrides, ToolsPart } from "./Tools";

// Tools and Masking on one page (#461): for each app a drawer, closed to one row that says what
// the app may do and what it shows, open to its tools and its kinds of value. One Save writes
// both sections of config.yaml, or neither. The page's heading is for assistive technology; the
// sidebar names it.

// The newest few at first; each press of the button loads this many older ones.
const FIRST_CHANGES = 10;
const PAGE_OF_CHANGES = 100;

// The tools that read several apps at once belong to no app.
const SHARED_KIND = "stack";
const SHARED_TITLE = "Across apps";

type Filter = "all" | "set-up" | "differs";

// Which drawers are open outlives the page's own state, so leaving for another page and coming
// back finds them as they were. A reload starts them closed.
let remembered: ReadonlySet<string> = new Set();

// Where an app's icon goes, in front of its name. The list of apps with their icons is the
// server's one list of app names; until the page reads it, no icon is drawn.
function appIcon(_kind: string): ReactNode {
  return null;
}

type ToolDrafts = Record<string, Overrides>;
type MaskDrafts = Record<string, Draft>;

function withShared(view: AppsView): AppView[] {
  const named = view.apps.filter((app) => app.tools.length > 0 || app.values.length > 0);
  if (view.shared.length === 0) {
    return named;
  }
  return [
    ...named,
    {
      kind: SHARED_KIND,
      title: SHARED_TITLE,
      instances: 0,
      has_values: false,
      values: [],
      tools: view.shared,
    },
  ];
}

function toolDraftsOf(apps: AppView[]): ToolDrafts {
  return Object.fromEntries(
    apps.map((app) => [app.kind, Object.fromEntries(app.tools.map((t) => [t.name, t.override]))]),
  );
}

function maskDraftsOf(apps: AppView[]): MaskDrafts {
  return Object.fromEntries(apps.map((app) => [app.kind, draftOf(app)]));
}

function toolEdits(app: AppView, draft: Overrides, defaultSwitch: Switch): number {
  return app.tools.filter(
    (tool) => effective(draft[tool.name] ?? null, tool.override, defaultSwitch) !== tool.override,
  ).length;
}

// The apps, not counting the place for the tools that belong to none.
function namedApps(list: AppView[]): number {
  return list.filter((app) => app.kind !== SHARED_KIND).length;
}

// An app that differs from the defaults as saved: a tool with a setting of its own that is not
// what New tools gives, or a kind of value that is not at its default.
function differs(app: AppView, savedDefault: Switch): boolean {
  return (
    app.tools.some((tool) => tool.override !== null && tool.override !== savedDefault) ||
    app.values.some((value) => value.current !== value.default)
  );
}

function plural(count: number, one: string, many: string = `${one}s`): string {
  return `${count} ${count === 1 ? one : many}`;
}

export function AppsPage({ focus }: { focus?: "masking" }): ReactNode {
  const [view, setView] = useState<AppsView | null>(null);
  const [defaultSwitch, setDefaultSwitch] = useState<Switch>("enabled");
  const [toolDrafts, setToolDrafts] = useState<ToolDrafts>({});
  const [maskDrafts, setMaskDrafts] = useState<MaskDrafts>({});
  const [changes, setChanges] = useState<MaskingChanges | null>(null);
  const [open, setOpen] = useState<ReadonlySet<string>>(remembered);
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState<Filter>("all");
  const [error, setError] = useState<string | null>(null);
  const [notApplied, setNotApplied] = useState(false);
  const [saved, setSaved] = useState(false);
  const [busy, setBusy] = useState(false);
  const [confirmDrop, setConfirmDrop] = useState(false);
  // Set at once, not at the next render: a held Enter repeats faster than a render.
  const running = useRef(false);

  const apps = useMemo(() => (view === null ? [] : withShared(view)), [view]);

  const show = useCallback((loaded: AppsView): void => {
    const shown = withShared(loaded);
    setView(loaded);
    setConfirmDrop(false);
    setDefaultSwitch(loaded.default ?? "enabled");
    setToolDrafts(toolDraftsOf(shown));
    setMaskDrafts(maskDraftsOf(shown));
    setError(loaded.error ?? null);
  }, []);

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

  const loadChanges = useCallback(async (): Promise<void> => {
    try {
      setChanges(await maskingChanges(FIRST_CHANGES));
    } catch (caught) {
      setError(describeError(caught));
    }
  }, []);

  const load = useCallback(async (): Promise<void> => {
    setNotApplied(false);
    setSaved(false);
    try {
      show(await loadApps());
    } catch (caught) {
      setError(describeError(caught));
    }
    await loadChanges();
  }, [show, loadChanges]);

  useEffect(() => {
    void alone(load);
    // Only at the start and at Refresh.
  }, []);

  useEffect(() => {
    remembered = open;
  }, [open]);

  useEffect(() => {
    if (focus === "masking" && view !== null) {
      document.getElementById("masking")?.scrollIntoView({ block: "start" });
    }
  }, [focus, view === null]);

  const revision = view?.revision ?? null;
  const locked = revision === null || busy;
  const savedDefault = view?.default ?? "enabled";

  // --- what has changed, as the page holds it now ---

  const editsByApp = useMemo(() => {
    const counts = new Map<string, number>();
    for (const app of apps) {
      counts.set(
        app.kind,
        toolEdits(app, toolDrafts[app.kind] ?? {}, defaultSwitch) +
          maskingEdits(app, maskDrafts[app.kind] ?? {}),
      );
    }
    return counts;
  }, [apps, toolDrafts, maskDrafts, defaultSwitch]);

  const defaultMoved = view !== null && defaultSwitch !== savedDefault;
  const unsaved =
    [...editsByApp.values()].reduce((sum, count) => sum + count, 0) + (defaultMoved ? 1 : 0);
  // Saving also settles what the file holds that was shown as something else.
  const settles = (view?.problems ?? []).some((problem) => problem.fate !== "kept");
  const toolsMoved =
    defaultMoved ||
    apps.some((app) => toolEdits(app, toolDrafts[app.kind] ?? {}, defaultSwitch) > 0);
  const maskingMoved = apps.some((app) => maskingEdits(app, maskDrafts[app.kind] ?? {}) > 0);

  useLeaveGuard(unsaved > 0, (route) => route === "/tools" || route === "/settings/masking");

  // --- saving: one request, both halves ---

  async function save(): Promise<void> {
    if (revision === null) {
      return;
    }
    setError(null);
    setNotApplied(false);
    setSaved(false);
    const parts: AppsSave = {};
    if (toolsMoved) {
      const overrides: Record<string, Switch> = {};
      for (const app of apps) {
        const draft = toolDrafts[app.kind] ?? {};
        for (const tool of app.tools) {
          const value = effective(draft[tool.name] ?? null, tool.override, defaultSwitch);
          if (value !== null) {
            overrides[tool.name] = value;
          }
        }
      }
      parts.tools = { default: defaultSwitch, overrides };
    }
    if (maskingMoved || settles) {
      parts.services = Object.fromEntries(
        apps.filter((app) => app.has_values).map((app) => [app.kind, maskDrafts[app.kind] ?? {}]),
      );
    }
    try {
      const answer = await saveApps(revision, parts);
      show(answer);
      setNotApplied(answer.applied === false);
      setSaved(true);
      await loadChanges();
    } catch (caught) {
      const message = describeError(caught);
      const refused = caught instanceof ApiError && (caught.status === 400 || caught.status === 409);
      setError(
        refused
          ? `${message}. Nothing was saved, and your changes are still on this page.${
              caught.status === 409 ? " Refresh to load the file as it is now, which drops them." : ""
            }`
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

  async function drop(names: string[], configRevision: string): Promise<void> {
    await dropUnknownOverrides(configRevision, names);
    await load();
  }

  function refresh(): void {
    if (unsaved > 0 && !window.confirm("Refreshing drops your unsaved changes. Continue?")) {
      return;
    }
    void alone(load);
  }

  // --- the drawers' handlers: stable, so a change redraws only the drawer it is in ---

  const onTool = useCallback(
    (kind: string, tool: ToolView, on: boolean, current: Switch): void => {
      setSaved(false);
      setToolDrafts((drafts) => ({
        ...drafts,
        [kind]: { ...drafts[kind], [tool.name]: flipped(tool, on, current) },
      }));
    },
    [],
  );

  const onAllTools = useCallback(
    (kind: string, tools: ToolView[], on: boolean, current: Switch): void => {
      setSaved(false);
      setToolDrafts((drafts) => ({
        ...drafts,
        [kind]: {
          ...drafts[kind],
          ...Object.fromEntries(tools.map((tool) => [tool.name, flipped(tool, on, current)])),
        },
      }));
    },
    [],
  );

  const onMask = useCallback((kind: string, value: string, state: MaskState): void => {
    setSaved(false);
    setMaskDrafts((drafts) => ({ ...drafts, [kind]: { ...drafts[kind], [value]: state } }));
  }, []);

  const onToggle = useCallback((kind: string, isOpen: boolean): void => {
    setOpen((current) => {
      if (current.has(kind) === isOpen) {
        return current;
      }
      const next = new Set(current);
      if (isOpen) {
        next.add(kind);
      } else {
        next.delete(kind);
      }
      return next;
    });
  }, []);

  // --- search and filters ---

  const needle = query.trim().toLowerCase();
  const found = useMemo(() => {
    // For each app, the tools a search finds (null: no search, or the app's own name matched).
    const result = new Map<string, Set<string> | null>();
    for (const app of apps) {
      if (needle === "") {
        result.set(app.kind, null);
        continue;
      }
      const named = app.title.toLowerCase().includes(needle) || app.kind.includes(needle);
      const tools = new Set(
        app.tools
          .filter(
            (tool) =>
              tool.name.toLowerCase().includes(needle) ||
              tool.title.toLowerCase().includes(needle) ||
              tool.description.toLowerCase().includes(needle),
          )
          .map((tool) => tool.name),
      );
      const values = app.values.some(
        (value) =>
          value.title.toLowerCase().includes(needle) || value.covers.toLowerCase().includes(needle),
      );
      if (named) {
        result.set(app.kind, null);
      } else if (tools.size > 0) {
        result.set(app.kind, tools);
      } else if (values) {
        result.set(app.kind, new Set());
      }
    }
    return result;
  }, [apps, needle]);

  const visible = useMemo(
    () =>
      apps.filter((app) => {
        if (!found.has(app.kind)) {
          return false;
        }
        if ((editsByApp.get(app.kind) ?? 0) > 0 || filter === "all") {
          return true;
        }
        if (filter === "set-up") {
          return app.instances > 0 || app.kind === SHARED_KIND;
        }
        return differs(app, savedDefault);
      }),
    [apps, found, filter, editsByApp, savedDefault],
  );

  // A search opens what it finds, once per search: closing a drawer afterwards sticks.
  const lastNeedle = useRef("");
  useEffect(() => {
    if (needle !== "" && needle !== lastNeedle.current) {
      setOpen((current) => new Set([...current, ...visible.map((app) => app.kind)]));
    }
    lastNeedle.current = needle;
  }, [needle, visible]);

  const dropNames = view?.unknown_overrides ?? [];
  const configRevision = view?.config_revision;
  const differing = apps.filter((app) => differs(app, savedDefault)).length;

  return (
    <>
      <PageToolbar title="Tools and Masking">
        <span className="unsaved-count" role="status">
          {unsaved > 0
            ? plural(unsaved, "unsaved change")
            : saved
              ? "Saved"
              : ""}
        </span>
        <button
          type="button"
          className="primary"
          disabled={revision === null || busy || !(unsaved > 0 || settles)}
          onClick={() => void alone(save)}
        >
          <Save size={16} aria-hidden />
          Save
        </button>
        <button type="button" disabled={busy} onClick={refresh}>
          <RefreshCw size={16} aria-hidden />
          Refresh
        </button>
      </PageToolbar>
      <ErrorNote message={error} />
      <NotAppliedNote shown={notApplied} />
      {dropNames.length > 0 && configRevision !== undefined && (
        <section className="card" aria-label="Unknown tools">
          <p className="measure">
            config.yaml switches tools this version of MCParr does not have:{" "}
            {dropNames.map((name, index) => (
              <span key={name}>
                {index > 0 && ", "}
                <code>{name}</code>
              </span>
            ))}
            . Removing those switches changes no tool that is served. config.yaml is written again
            without its comments, and the file as it was is kept as config.yaml.bak.
          </p>
          <div className="form-actions">
            {confirmDrop ? (
              <>
                <span className="confirm-text">
                  Remove {dropNames.length === 1 ? "it" : "them"}?
                </span>
                <button
                  type="button"
                  className="danger"
                  disabled={busy}
                  onClick={() => void alone(() => drop(dropNames, configRevision))}
                >
                  Yes, remove
                </button>
                <button type="button" disabled={busy} onClick={() => setConfirmDrop(false)}>
                  Keep them
                </button>
              </>
            ) : (
              <button type="button" disabled={busy} onClick={() => setConfirmDrop(true)}>
                Remove the unknown tools&apos; switches
              </button>
            )}
          </div>
        </section>
      )}
      <p className="apps-intro">
        For each app, choose which tools the assistant may use and which kinds of value it sees.
      </p>
      <HowThisWorks />
      <div className="basics">
      <CredentialNote />
      <div className="new-tools">
        <span className="new-tools-label">New tools</span>
        <Choice
          name="new-tools"
          label="New tools"
          value={view?.default == null ? "" : defaultSwitch}
          options={[
            ["enabled", "On"],
            ["disabled", "Off"],
          ]}
          disabled={locked || view?.default == null}
          describedBy="new-tools-help"
          onChange={(value) => {
            setSaved(false);
            setDefaultSwitch(value as Switch);
          }}
        />
        <span id="new-tools-help" className="hint">
          What a tool does when you have not set it yourself, including tools a later release adds.
        </span>
      </div>
      </div>
      <div className="controls" role="search">
        <label className="search">
          <span className="visually-hidden">Find an app or a tool</span>
          <Search size={16} aria-hidden />
          <input
            type="search"
            value={query}
            placeholder="Find an app or a tool"
            onChange={(event) => setQuery(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Escape") {
                setQuery("");
              }
            }}
          />
        </label>
        <label className="inline filter">
          Show
          <select value={filter} onChange={(event) => setFilter(event.target.value as Filter)}>
            <option value="all">All apps</option>
            <option value="set-up">Apps with an instance</option>
            <option value="differs">Apps that differ from the defaults ({differing})</option>
          </select>
        </label>
        <button
          type="button"
          onClick={() => setOpen((current) => new Set([...current, ...visible.map((a) => a.kind)]))}
        >
          <ChevronsUpDown size={16} aria-hidden />
          Open all
        </button>
        <button
          type="button"
          onClick={() => setOpen(new Set())}
        >
          <ChevronsDownUp size={16} aria-hidden />
          Close all
        </button>
        <span className="count" role="status">
          {namedApps(visible) === namedApps(apps)
            ? plural(namedApps(apps), "app")
            : `${namedApps(visible)} of ${plural(namedApps(apps), "app")}`}
        </span>
      </div>
      {view !== null && apps.length === 0 && revision !== null && (
        <p className="hint measure">No apps to show.</p>
      )}
      {apps.length > 0 && visible.length === 0 && (
        <p className="hint measure empty">
          No app or tool matches this search and filter.{" "}
          <button
            type="button"
            className="link-button"
            onClick={() => {
              setQuery("");
              setFilter("all");
            }}
          >
            <X size={14} aria-hidden />
            Clear them
          </button>
        </p>
      )}
      <div className="drawers">
        {visible.map((app) => (
          <AppDrawer
            key={app.kind}
            app={app}
            open={open.has(app.kind)}
            edits={editsByApp.get(app.kind) ?? 0}
            toolDraft={toolDrafts[app.kind] ?? NO_TOOLS}
            maskDraft={maskDrafts[app.kind] ?? NO_MASKS}
            matches={found.get(app.kind) ?? null}
            defaultSwitch={defaultSwitch}
            disabled={locked}
            onToggle={onToggle}
            onTool={onTool}
            onAllTools={onAllTools}
            onMask={onMask}
          />
        ))}
      </div>
      <div id="masking" className="masking-section">
        <Problems problems={view?.problems ?? []} />
        <ChangeLog changes={changes} busy={busy} onOlder={() => void alone(older)} />
      </div>
    </>
  );
}

// The explanations, folded: open the first time a person sees the page, closed after that.
const HELP_SEEN_KEY = "mcparr.toolsAndMasking.helpSeen";

function HowThisWorks(): ReactNode {
  const [first] = useState(() => readStored(HELP_SEEN_KEY) === null);
  useEffect(() => {
    writeStored(HELP_SEEN_KEY, "1");
  }, []);
  return (
    <details className="how" open={first}>
      <summary>How this works</summary>
      <ul className="measure">
        <li>
          A tool that is switched on is offered while an enabled instance of its app exists, and it
          sends only the requests listed for it.
        </li>
        <li>
          A masked value is replaced in the text by a marker such as <code>[REDACTED-IP]</code>.
        </li>
        <li>One Save writes the tools and the masking choices together, and a change applies when it is saved.</li>
      </ul>
    </details>
  );
}

const NO_TOOLS: Overrides = {};
const NO_MASKS: Draft = {};

interface DrawerProps {
  app: AppView;
  open: boolean;
  edits: number;
  toolDraft: Overrides;
  maskDraft: Draft;
  // The tools a search found in this app (an empty set: only its masking matched), or null.
  matches: ReadonlySet<string> | null;
  defaultSwitch: Switch;
  disabled: boolean;
  onToggle: (kind: string, open: boolean) => void;
  onTool: (kind: string, tool: ToolView, on: boolean, current: Switch) => void;
  onAllTools: (kind: string, tools: ToolView[], on: boolean, current: Switch) => void;
  onMask: (kind: string, value: string, state: MaskState) => void;
}

function instances(app: AppView): string {
  if (app.kind === SHARED_KIND) {
    return "";
  }
  return app.instances === 0 ? "no instance" : plural(app.instances, "instance");
}

function AppDrawerView(props: DrawerProps): ReactNode {
  const { app, open, edits, toolDraft, maskDraft, matches, defaultSwitch, disabled } = props;
  const states = app.tools.map((tool) =>
    isOn(effective(toolDraft[tool.name] ?? null, tool.override, defaultSwitch), defaultSwitch),
  );
  const on = states.filter(Boolean).length;
  const allOn: boolean | "mixed" = on === states.length ? true : on === 0 ? false : "mixed";
  const wider = widenedKinds(app.values, maskDraft);
  const shown = app.tools.filter((tool) => matches === null || matches.has(tool.name));
  const names = wider.map((value) => value.title.toLowerCase());
  const shows = names.length <= 2 ? names.join(", ") : `${names.slice(0, 2).join(", ")} +${names.length - 2}`;
  const hidden = narrowedKinds(app.values, maskDraft).map((value) => value.title.toLowerCase());
  const hides =
    hidden.length <= 2 ? hidden.join(", ") : `${hidden.slice(0, 2).join(", ")} +${hidden.length - 2}`;
  const headingId = `drawer-${app.kind}`;
  // The masking part follows the tools, except for the tools that read several apps.
  const maskingShown = app.kind !== SHARED_KIND && (matches === null || matches.size === 0);
  return (
    <details
      className={app.kind !== SHARED_KIND && app.instances === 0 ? "drawer idle" : "drawer"}
      open={open}
      onToggle={(event) => props.onToggle(app.kind, event.currentTarget.open)}
    >
      <summary className="drawer-summary">
        <ChevronRight className="chevron" size={16} aria-hidden />
        <span className="app-name" id={headingId}>
          <span className="app-icon" aria-hidden>
            {appIcon(app.kind)}
          </span>
          {app.title}
        </span>
        <span className="app-instances">{instances(app)}</span>
        <span className="app-tools">
          {app.tools.length === 0 ? "" : `${on} of ${plural(app.tools.length, "tool")} on`}
        </span>
        <span className="app-shows">
          {wider.length > 0 && <span className="pill pill-warning">shows {shows}</span>}
          {hidden.length > 0 && <span className="hides">hides {hides}</span>}
        </span>
        <span className="app-unsaved">
          {edits > 0 && <span className="pill pill-warning">{edits} unsaved</span>}
        </span>
      </summary>
      <div className="drawer-body" role="group" aria-labelledby={headingId}>
        {app.kind === SHARED_KIND && (
          <p className="hint measure">
            These tools read several apps at once and never show more than the defaults, whatever an
            app shows in its own tools. The warnings of an app in stack_health are also hidden where
            that app&apos;s setting hides them.
          </p>
        )}
        {matches !== null && shown.length < app.tools.length && (
          <p className="hint">
            Showing {shown.length} of {plural(app.tools.length, "tool")}, the ones this search
            finds.
          </p>
        )}
        {shown.length > 0 && (
          <ToolsPart
            appTitle={app.title}
            maskingBelow={maskingShown}
            tools={shown}
            total={app.tools.length}
            draft={toolDraft}
            defaultSwitch={defaultSwitch}
            disabled={disabled}
            allOn={allOn}
            onTool={(tool, value) => props.onTool(app.kind, tool, value, defaultSwitch)}
            onAll={(value) => props.onAllTools(app.kind, app.tools, value, defaultSwitch)}
          />
        )}
        {maskingShown && (
          <MaskingPart
            service={app}
            draft={maskDraft}
            disabled={disabled}
            onChange={(value, state) => props.onMask(app.kind, value, state)}
          />
        )}
      </div>
    </details>
  );
}

const AppDrawer = memo(AppDrawerView);

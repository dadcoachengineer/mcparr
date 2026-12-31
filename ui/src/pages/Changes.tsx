import { RefreshCw, Save } from "lucide-react";
import { type ReactNode, useCallback, useEffect, useId, useRef, useState } from "react";

import {
  ApiError,
  type ChangeAction,
  type ChangeChoice,
  type ChangeInstance,
  type ChangeLimit,
  type ChangePatch,
  type ChangeSettings,
  changeSettings,
  describeError,
  saveChangeSettings,
} from "../api";
import { InstanceName } from "../components/InstanceName";
import { ErrorNote, PageToolbar } from "../components/Layout";
import { formatTime, useLeaveGuard } from "../hooks";
import {
  ContainerLists,
  listChanged,
  listName,
  namesOf,
  savedLists,
  TagLists,
} from "./ChangeLists";
import { ToolSwitch } from "./Tools";

// Settings, Changes: what an assistant may change. Everything is off until it is switched on here,
// and a change is offered only with the main switch, the switch of its kind on the instance and
// its own switch all on. A change applies when it is saved. Beside a switch that lets more be
// changed, a warning stands from the moment it is turned on.

// What was changed on the page and is not saved: switches by key, numbers and lists as typed.
interface Draft {
  switches: Record<string, boolean>;
  numbers: Record<string, string>;
  lists: Record<string, string>;
}

const EMPTY: Draft = { switches: {}, numbers: {}, lists: {} };
const MAIN = "enabled";
// How often a shown pause is asked for again.
const ASK_PAUSE_MS = 30_000;
// How long one such question may take. Less than a turn, so that the next one can ask.
const ASK_LIMIT_MS = 20_000;
const classKey = (instance: string, cls: string): string => `class ${instance} ${cls}`;
const actionKey = (instance: string, action: string): string => `action ${instance} ${action}`;
// On means that the assistant confirms.
const delegateKey = (action: string): string => `delegate ${action}`;

const CLASS_WORDS: Record<string, readonly [string, string]> = {
  local: ["Local changes", "Changes to the app's own records."],
  external: ["External changes", "Changes that reach a service outside your stack."],
  indexer: ["Indexer changes", "Changes that can make an app search your indexers."],
  destructive: ["Destructive changes", "Changes that can remove things, which may not come back."],
};

export function classWords(cls: string): readonly [string, string] {
  // An own entry only: "constructor" is no kind of change.
  return (Object.hasOwn(CLASS_WORDS, cls) ? CLASS_WORDS[cls] : undefined) ?? [`${cls} changes`, ""];
}

interface LimitWords {
  label: string;
  unit: string;
  // Which way a new number lets more happen, and what that means.
  wider: "higher" | "lower";
  warning: string;
}

const LIMIT_WORDS: Record<string, LimitWords> = {
  preview_per_hour: {
    label: "Previews per hour",
    unit: "for each token",
    wider: "higher",
    warning: "An assistant will be able to ask for more previews, which read from your apps.",
  },
  cooldown_minutes: {
    label: "Wait before the same item changes again",
    unit: "minutes",
    wider: "lower",
    warning: "The same item will be open to another change sooner.",
  },
  pause_minutes: {
    label: "Pause after repeated failures",
    unit: "minutes",
    wider: "lower",
    warning: "A change that keeps failing will be offered again sooner.",
  },
  preview_minutes: {
    label: "A preview stays good for",
    unit: "minutes",
    wider: "higher",
    warning: "A preview can be acted on for longer, when what it showed may be out of date.",
  },
  journal_retention_days: {
    label: "Keep journal entries for",
    unit: "days",
    wider: "lower",
    warning:
      "Older entries will be removed for good. If there are very many, MCParr asks you first, " +
      "on the Journal page.",
  },
};

export function limitWords(key: string): LimitWords {
  const [cls, span] = key.split(".");
  if (span !== undefined) {
    const every = span === "per_hour" ? "hour" : "day";
    return {
      label: `${classWords(cls ?? "")[0]} per ${every}`,
      unit: "for each token",
      wider: "higher",
      warning: `An assistant will be able to make more changes in one ${every}.`,
    };
  }
  const known = Object.hasOwn(LIMIT_WORDS, key) ? LIMIT_WORDS[key] : undefined;
  return known ?? { label: key, unit: "", wider: "higher", warning: "" };
}

// The number as typed, or null where it is not a whole number inside its bounds.
function typed(limit: ChangeLimit, text: string): number | null {
  if (!/^\s*\d+\s*$/.test(text)) {
    return null;
  }
  const value = Number(text);
  return value >= limit.min && value <= limit.max ? value : null;
}

const shownNumber = (limit: ChangeLimit): string =>
  limit.value === null ? "" : String(limit.value);

// The switches as config.yaml has them.
function savedSwitches(settings: ChangeSettings): Record<string, boolean> {
  const found: Record<string, boolean> = { [MAIN]: settings.enabled };
  for (const instance of settings.instances) {
    for (const [cls, on] of Object.entries(instance.classes)) {
      found[classKey(instance.name, cls)] = on;
    }
    for (const action of instance.actions) {
      found[actionKey(instance.name, action.name)] = action.on;
    }
  }
  // Where a person confirms everything, no choice is taken, so none can be an edit.
  for (const choice of settings.all_person ? [] : settings.confirmers) {
    found[delegateKey(choice.name)] = choice.confirmer === "model";
  }
  return found;
}

function editedKeys(settings: ChangeSettings, draft: Draft): string[] {
  const saved = savedSwitches(settings);
  // A switch the page no longer offers is no edit: nothing could send it or take it back.
  const switches = Object.entries(draft.switches)
    .filter(([key, on]) => key in saved && saved[key] !== on)
    .map(([key]) => key);
  const numbers = settings.limits
    .filter((limit) => {
      const text = draft.numbers[limit.key];
      return text !== undefined && text.trim() !== shownNumber(limit);
    })
    .map((limit) => limit.key);
  const offered = savedLists(settings);
  const lists = Object.entries(draft.lists)
    .filter(([key, text]) => listChanged(offered[key] ?? [], text) && key in offered)
    .map(([key]) => key);
  return [...switches, ...numbers, ...lists];
}

// A value equal to the saved one is no change: it leaves the draft, so that it cannot come back as
// one after the page has been read again.
function pruned(settings: ChangeSettings, draft: Draft): Draft {
  const edited = new Set(editedKeys(settings, draft));
  const only = <T,>(values: Record<string, T>): Record<string, T> =>
    Object.fromEntries(Object.entries(values).filter(([key]) => edited.has(key)));
  return {
    switches: only(draft.switches),
    numbers: only(draft.numbers),
    lists: only(draft.lists),
  };
}

// Only what differs from what is saved is sent.
function patchOf(settings: ChangeSettings, draft: Draft): ChangePatch {
  const edited = new Set(editedKeys(settings, draft));
  const patch: ChangePatch = {};
  if (edited.has(MAIN)) {
    patch.enabled = draft.switches[MAIN] === true;
  }
  for (const instance of settings.instances) {
    const classes: Record<string, boolean> = {};
    const actions: Record<string, boolean> = {};
    for (const cls of Object.keys(instance.classes)) {
      const key = classKey(instance.name, cls);
      if (edited.has(key)) {
        classes[cls] = draft.switches[key] === true;
      }
    }
    for (const action of instance.actions) {
      const key = actionKey(instance.name, action.name);
      if (edited.has(key)) {
        actions[action.name] = draft.switches[key] === true;
      }
    }
    if (Object.keys(classes).length + Object.keys(actions).length > 0) {
      patch.instances = { ...patch.instances, [instance.name]: { classes, actions } };
    }
  }
  for (const choice of settings.confirmers) {
    const key = delegateKey(choice.name);
    if (edited.has(key)) {
      const who = draft.switches[key] === true ? "model" : "person";
      patch.confirmers = { ...patch.confirmers, [choice.name]: who };
    }
  }
  for (const limit of settings.limits) {
    const value = typed(limit, draft.numbers[limit.key] ?? "");
    if (edited.has(limit.key) && value !== null) {
      patch.limits = { ...patch.limits, [limit.key]: value };
    }
  }
  if (settings.tags !== undefined) {
    for (const list of ["allowed", "protected"] as const) {
      if (edited.has(`tags.${list}`)) {
        patch.tags = { ...patch.tags, [list]: namesOf(draft.lists[`tags.${list}`] ?? "") };
      }
    }
  }
  for (const one of settings.containers ?? []) {
    for (const list of ["restartable", "safe_to_bounce", "essential"] as const) {
      const key = `containers.${one.name}.${list}`;
      if (edited.has(key)) {
        patch.containers = {
          ...patch.containers,
          [one.name]: {
            ...patch.containers?.[one.name],
            [list]: namesOf(draft.lists[key] ?? ""),
          },
        };
      }
    }
  }
  return patch;
}

// The lists that differ between two reads of the page.
function movedLists(before: ChangeSettings, after: ChangeSettings): string[] {
  const was = savedLists(before);
  return Object.entries(savedLists(after))
    .filter(([key, names]) => key in was && JSON.stringify(was[key]) !== JSON.stringify(names))
    .map(([key]) => key);
}

export function ChangesPage(): ReactNode {
  const [settings, setSettings] = useState<ChangeSettings | null>(null);
  const [draft, setDraft] = useState<Draft>(EMPTY);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [saved, setSaved] = useState(false);
  const [advanced, setAdvanced] = useState(false);
  // Only the latest read may set the page. It counts again when a read or a save sets it, so
  // that an answer asked for before then is dropped.
  const latest = useRef(0);
  // Where focus goes after a save: the button that was pressed is then disabled.
  const status = useRef<HTMLSpanElement>(null);
  const [landed, setLanded] = useState(false);
  const [refused, setRefused] = useState<{ field: string; message: string } | null>(null);
  // The lists that other saves changed under this page, until it is read or saved afresh.
  const [moved, setMoved] = useState<string[]>([]);

  // To the list the server refused, once it can be typed in again.
  useEffect(() => {
    if (refused !== null && !busy) {
      document.querySelector<HTMLElement>(`[data-field="${refused.field}"]`)?.focus();
    }
  }, [refused, busy]);

  useEffect(() => {
    if (landed) {
      status.current?.focus();
      setLanded(false);
    }
  }, [landed]);

  const load = useCallback(async (): Promise<void> => {
    const id = ++latest.current;
    try {
      const read = await changeSettings();
      if (id === latest.current) {
        latest.current += 1;
        setSettings(read);
        setDraft(EMPTY);
        setError(null);
        setRefused(null);
        setMoved([]);
        setSaved(false);
      }
    } catch (caught) {
      if (id === latest.current) {
        setError(describeError(caught));
      }
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  // The settings are read once, so while a pause is shown they are asked for again: every
  // ASK_PAUSE_MS, and when the page is seen again. The server alone says when the pause is over,
  // so the browser's clock has no part. Only the pause is taken: what is edited here stays.
  const paused = (settings?.paused_until ?? null) !== null;
  useEffect(() => {
    if (!paused) {
      return undefined;
    }
    let asking = false;
    let left = false;
    async function ask(): Promise<void> {
      if (asking) {
        return;
      }
      asking = true;
      const id = latest.current;
      const limit = new AbortController();
      const timer = window.setTimeout(() => limit.abort(), ASK_LIMIT_MS);
      try {
        const { paused_until } = await changeSettings(limit.signal);
        if (!left && id === latest.current) {
          setSettings((old) => old && { ...old, paused_until });
        }
      } catch {
        // The next turn asks again.
      } finally {
        window.clearTimeout(timer);
        asking = false;
      }
    }
    const seen = (): void => {
      if (document.visibilityState === "visible") {
        void ask();
      }
    };
    const timer = window.setInterval(() => void ask(), ASK_PAUSE_MS);
    document.addEventListener("visibilitychange", seen);
    return () => {
      left = true;
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", seen);
    };
  }, [paused]);

  const usable = settings !== null && settings.revision !== null;
  const edited = usable ? editedKeys(settings, draft) : [];
  useLeaveGuard(edited.length > 0, (route) => route === "/settings/changes");

  async function save(): Promise<void> {
    if (settings === null || settings.revision === null || edited.length === 0) {
      return;
    }
    const wrong = settings.limits.some(
      (limit) =>
        edited.includes(limit.key) && typed(limit, draft.numbers[limit.key] ?? "") === null,
    );
    if (wrong) {
      setAdvanced(true);
      setError("Correct the numbers marked under Advanced, then save.");
      return;
    }
    setBusy(true);
    setError(null);
    setRefused(null);
    const id = ++latest.current;
    try {
      const written = await saveChangeSettings(settings.revision, patchOf(settings, draft));
      latest.current += 1;
      setSettings(written);
      setDraft(EMPTY);
      setMoved([]);
      setSaved(true);
      setLanded(true);
    } catch (caught) {
      let message = describeError(caught);
      if (caught instanceof ApiError && caught.field !== null) {
        setRefused({ field: caught.field, message });
      }
      // What is there now is read again, and what was changed here is kept beside it.
      try {
        const read = await changeSettings();
        if (id === latest.current) {
          latest.current += 1;
          setSettings(read);
          // What was typed in a list that is no longer offered goes, and that is said.
          let dropped: string[] = [];
          if (read.revision !== null) {
            const offered = savedLists(read);
            const typedLists = Object.keys(pruned(settings, draft).lists);
            dropped = typedLists.filter((key) => !(key in offered));
            // First against what the page had: what said no change then, such as a list typed
            // back or a blank line more, must not come to be one against what is there now.
            setDraft((old) => pruned(read, pruned(settings, old)));
          }
          if (caught instanceof ApiError && caught.status === 409) {
            message = `${message}. The page has been read again: check it, then save.`;
            const changed = movedLists(settings, read);
            if (changed.length > 0) {
              setMoved((old) => [...new Set([...old, ...changed])]);
              const containers = read.containers ?? [];
              const named = changed.map((field) => listName(field, containers)).join("; ");
              message = `${message} Another save changed these lists: ${named}.`;
            }
          }
          if (dropped.length > 0) {
            const containers = settings.containers ?? [];
            const named = dropped.map((field) => listName(field, containers)).join("; ");
            const why = "as they can't be edited here now";
            message = `${message.replace(/\.$/, "")}. What you typed was dropped, ${why}: ${named}.`;
          }
        }
      } catch {
        // The first failure is the one to say.
      }
      setError(message);
    } finally {
      setBusy(false);
    }
  }

  function refresh(): void {
    if (edited.length > 0 && !window.confirm("Refreshing drops your unsaved changes. Continue?")) {
      return;
    }
    // No switch is taken while the answer that would replace it is on its way.
    setBusy(true);
    void load().finally(() => setBusy(false));
  }

  // As pruned, but for the lists: what is typed in one stays as typed while another field is used.
  const beside = (settings: ChangeSettings, old: Draft, next: Draft): Draft => ({
    ...pruned(settings, next),
    lists: old.lists,
  });

  const current = usable ? { ...savedSwitches(settings), ...draft.switches } : {};
  const flip = (key: string): void => {
    if (!usable) {
      return;
    }
    setSaved(false);
    setDraft((old) =>
      beside(settings, old, {
        ...old,
        switches: { ...old.switches, [key]: current[key] !== true },
      }),
    );
  };

  // Not pruned: what is typed stays as typed, also where it comes to say what is saved.
  const change = (field: string, text: string): void => {
    setSaved(false);
    setError(null);
    setRefused((old) => (old?.field === field ? null : old));
    setDraft((old) => ({ ...old, lists: { ...old.lists, [field]: text } }));
  };
  const lists = { drafts: draft.lists, edited, moved, refused, disabled: busy, change };
  const switchedOn = (actions: string[], instance?: string): boolean =>
    current[MAIN] === true &&
    (settings?.instances ?? []).some(
      (one) =>
        one.enabled &&
        (instance === undefined || one.name === instance) &&
        one.actions.some(
          (action) =>
            actions.includes(action.name) &&
            current[classKey(one.name, action.class)] === true &&
            current[actionKey(one.name, action.name)] === true,
        ),
    );
  const delegated = (actions: string[]): { saved: boolean; form: boolean } => {
    const saved = usable ? savedSwitches(settings) : {};
    return {
      saved: actions.some((action) => saved[delegateKey(action)] === true),
      form: actions.some((action) => current[delegateKey(action)] === true),
    };
  };

  return (
    <>
      <PageToolbar title="Changes">
        {usable && settings.has_actions && (
          <>
            <span ref={status} tabIndex={-1} className="unsaved-count" role="status">
              {edited.length > 0
                ? `${edited.length} unsaved ${edited.length === 1 ? "change" : "changes"}`
                : saved
                  ? "Saved"
                  : ""}
            </span>
            <button
              type="button"
              className="primary"
              disabled={busy || edited.length === 0}
              onClick={() => void save()}
            >
              <Save size={16} aria-hidden />
              Save
            </button>
          </>
        )}
        <button type="button" disabled={busy} onClick={refresh}>
          <RefreshCw size={16} aria-hidden />
          Refresh
        </button>
      </PageToolbar>
      <ErrorNote message={error} />
      {settings !== null && settings.revision === null && (
        <>
          <ErrorNote message={settings.error ?? "config.yaml cannot be used"} />
          <p className="measure">
            The last good settings stay in force until config.yaml can be used.
          </p>
        </>
      )}
      {settings !== null && <Running settings={settings} />}
      {usable && !settings.has_actions && (
        <>
          <section className="card">
            <h2>Nothing to switch on</h2>
            <p className="measure">
              This version of MCParr has no change an assistant can make: its tools only read.
            </p>
          </section>
          <ConfigProblems problems={settings.problems} />
        </>
      )}
      {usable && settings.has_actions && (
        <>
          <Standing settings={settings} />
          <ConfigProblems problems={settings.problems} />
          <section className="card" aria-labelledby="all-changes">
            <h2 id="all-changes">All changes</h2>
            <ul className="opt-list">
              <SwitchRow
                label="Allow changes"
                title="Allow changes"
                on={current[MAIN] === true}
                unsaved={edited.includes(MAIN)}
                disabled={busy}
                onFlip={() => flip(MAIN)}
                sentence="The main switch. A change also needs its own switches below, and is offered only with all of them on."
                warning="Once saved, an assistant whose token allows it can change your apps, wherever the switches below are on."
              />
            </ul>
          </section>
          {settings.instances.length === 0 && (
            <p className="measure">
              No instance of an app that has a change is set up. Add one under{" "}
              <a href="#/instances">Instances</a>.
            </p>
          )}
          {settings.instances.map((instance) => (
            <InstanceSwitches
              key={instance.name}
              instance={instance}
              current={current}
              edited={edited}
              disabled={busy}
              flip={flip}
            />
          ))}
          <WhoConfirms
            settings={settings}
            current={current}
            edited={edited}
            disabled={busy}
            flip={flip}
          />
          <TagLists settings={settings} edit={lists} on={switchedOn} />
          <ContainerLists
            settings={settings}
            edit={lists}
            delegated={delegated}
            on={switchedOn}
          />
          <details
            className="advanced"
            open={advanced}
            onToggle={(event) => setAdvanced(event.currentTarget.open)}
          >
            <summary>Advanced: limits and times</summary>
            <form
              className="form settings"
              aria-label="Limits and times"
              onSubmit={(event) => {
                event.preventDefault();
                void save();
              }}
            >
              {settings.limits.map((limit) => (
                <LimitField
                  key={limit.key}
                  limit={limit}
                  text={draft.numbers[limit.key]}
                  disabled={busy}
                  onChange={(text) => {
                    setSaved(false);
                    setError(null);
                    setDraft((old) =>
                      beside(settings, old, {
                        ...old,
                        numbers: { ...old.numbers, [limit.key]: text },
                      }),
                    );
                  }}
                />
              ))}
              {/* Enter in a field saves, as on the other pages. */}
              <button type="submit" hidden />
            </form>
          </details>
          <p className="hint">
            Changes to these settings are written to the <a href="#/journal">Journal</a>. For
            changes made on this page it also says who made them.
          </p>
        </>
      )}
    </>
  );
}

// What the running server offers, which the switches below do not say: they show the file.
function Running({ settings }: { settings: ChangeSettings }): ReactNode {
  const offered = settings.offered;
  if (!settings.has_actions && (offered === null || offered.length === 0)) {
    return null;
  }
  if (offered === null) {
    return <p className="measure">This process runs no server, so it offers no change.</p>;
  }
  const list = offered.map((one) => (
    <li key={one.title}>
      {one.title} on {one.instances.join(", ")}
    </li>
  ));
  // A file that cannot be used has its own words above.
  const apart = settings.revision !== null && !settings.file_in_force;
  return (
    <>
      <section className={apart ? "notice" : "card"} aria-label="What the server offers now">
        {apart && (
          <>
            <h2>The server is not running what config.yaml holds</h2>
            <p className="measure">
              The switches below show the file. The server has not taken the file. If it refused it,{" "}
              <a href="#/system/logs">System, Logs</a> says why.
            </p>
          </>
        )}
        {offered.length === 0 ? (
          <p className="measure">No changes are offered right now.</p>
        ) : (
          <>
            <p className="measure">
              <strong>
                {apart ? "The running server still offers" : "The running server offers"}
              </strong>
              , to a token whose level allows it:
            </p>
            <ul className="problems">{list}</ul>
          </>
        )}
      </section>
      {settings.journal_locked && (
        <p className="warn measure" role="status">
          The journal takes no entry now, so no change can be made. The{" "}
          <a href="#/journal">Journal</a> page says what is wrong and what to do.
        </p>
      )}
      {!settings.journal_locked && settings.record_waiting && (
        <p className="warn measure" role="status">
          A change of these settings is not in the journal yet
          {offered.length === 0 && ", so no change is offered"}. MCParr tries again by itself.
        </p>
      )}
      {settings.paused_until !== null && (
        <p className="warn measure" role="status">
          Changes are paused after a restored backup, until {formatTime(settings.paused_until)}.
          Until then every change is refused. The pause ends by itself.
        </p>
      )}
      {settings.no_lease && (
        <p className="warn measure" role="status">
          This server does not hold the right to make changes yet, so it offers none. It asks for
          it every few seconds, and only one server of a data folder can hold it. Refresh the page
          to see.
        </p>
      )}
    </>
  );
}

// How a change comes to be offered, and whether any token may use it.
function Standing({ settings }: { settings: ChangeSettings }): ReactNode {
  const tokens = settings.tokens_allowed;
  let who = "MCParr can't read the tokens, so it can't say whether one may make changes.";
  if (tokens === 0) {
    who = "No token may make changes yet: a new token is read-only.";
  } else if (tokens !== null) {
    who = `${tokens} ${tokens === 1 ? "token has" : "tokens have"} a level that allows changes.`;
  }
  return (
    <section className="card">
      <p className="measure">
        An assistant can make a change only where the main switch, the switch for that kind of
        change and the change&apos;s own switch are all on. Its token must also have a level that
        allows it, set under <a href="#/settings/access">Access</a>.
      </p>
      <p className="hint">{who}</p>
    </section>
  );
}

function ConfigProblems({ problems }: { problems: string[] }): ReactNode {
  if (problems.length === 0) {
    return null;
  }
  return (
    <section className="card" aria-labelledby="config-problems">
      <h2 id="config-problems">In config.yaml</h2>
      <p className="hint measure">
        This is in the writes section of config.yaml and cannot be used. What cannot be read never
        switches anything on.
      </p>
      <ul className="problems">
        {problems.map((problem, index) => (
          <li key={index}>
            <code>{problem}</code>
          </li>
        ))}
      </ul>
    </section>
  );
}

function SwitchRow(props: {
  label: string;
  title: ReactNode;
  on: boolean;
  unsaved: boolean;
  disabled: boolean;
  onFlip: () => void;
  sentence: string;
  // Said while the switch is turned on and not saved.
  warning: string;
  note?: ReactNode;
  nested?: boolean;
}): ReactNode {
  const id = useId();
  const pill = `${id}-pill`;
  const note = `${id}-note`;
  const warning = `${id}-warning`;
  const described = [
    ...(props.unsaved ? [pill] : []),
    ...(props.note === undefined || props.note === null ? [] : [note]),
    ...(props.unsaved && props.on ? [warning] : []),
  ];
  return (
    <li className={props.nested === true ? "opt-row nested" : "opt-row"}>
      <ToolSwitch
        describedBy={described.length > 0 ? described.join(" ") : undefined}
        label={props.label}
        checked={props.on}
        disabled={props.disabled}
        onClick={props.onFlip}
      />
      <div className="opt-main">
        <span className="opt-title">{props.title}</span>
        {props.unsaved && (
          <span id={pill} className="pill pill-warning">
            unsaved
          </span>
        )}
        <span className="opt-sentence">{props.sentence}</span>
        {props.note !== undefined && props.note !== null && (
          <span id={note} className="opt-state">
            {props.note}
          </span>
        )}
        <div id={warning} aria-live="polite">
          {props.unsaved && props.on && <p className="warn">{props.warning}</p>}
        </div>
      </div>
    </li>
  );
}

function InstanceSwitches(props: {
  instance: ChangeInstance;
  current: Record<string, boolean>;
  edited: string[];
  disabled: boolean;
  flip: (key: string) => void;
}): ReactNode {
  const { instance, current, edited, disabled, flip } = props;
  const heading = useId();
  const friendly = instance.label === instance.name ? null : instance.label;
  return (
    <section className="card" aria-labelledby={heading}>
      <h2 id={heading} className="opt-heading">
        <InstanceName id={instance.name} label={friendly} app={instance.app} />
      </h2>
      {!instance.enabled && (
        <p className="hint">This instance is disabled, so none of its changes is offered.</p>
      )}
      <ul className="opt-list">
        {Object.keys(instance.classes).map((cls) => {
          const key = classKey(instance.name, cls);
          const [title, sentence] = classWords(cls);
          return [
            <SwitchRow
              key={key}
              label={`${instance.label}: ${title.toLowerCase()}`}
              title={title}
              on={current[key] === true}
              unsaved={edited.includes(key)}
              disabled={disabled}
              onFlip={() => flip(key)}
              sentence={`${sentence} Each one below still has its own switch.`}
              warning={`Once saved, the changes below that are switched on can be offered for ${instance.label}.`}
            />,
            ...instance.actions
              .filter((action) => action.class === cls)
              .map((action) => {
                const own = actionKey(instance.name, action.name);
                return (
                  <ActionRow
                    key={own}
                    instance={instance}
                    action={action}
                    on={current[own] === true}
                    unsaved={edited.includes(own)}
                    asksAPerson={
                      current[delegateKey(action.name)] === undefined
                        ? action.asks_a_person
                        : current[delegateKey(action.name)] !== true
                    }
                    state={actionState(props, action)}
                    disabled={disabled}
                    onFlip={() => flip(own)}
                  />
                );
              }),
          ];
        })}
      </ul>
    </section>
  );
}

// What stands between an action switched on here and its being offered; null while it is off or
// a switch it hangs on is not saved.
function actionState(
  props: { instance: ChangeInstance; current: Record<string, boolean>; edited: string[] },
  action: ChangeAction,
): string | null {
  const { instance, current, edited } = props;
  const byClass = classKey(instance.name, action.class);
  const own = actionKey(instance.name, action.name);
  if ([MAIN, byClass, own].some((key) => edited.includes(key))) {
    return null;
  }
  if (action.in_force) {
    return [MAIN, byClass, own].every((key) => current[key] === true)
      ? "Offered to a token whose level allows it."
      : "Off in config.yaml, but the running server still offers it.";
  }
  if (current[own] !== true) {
    return null;
  }
  if (current[MAIN] !== true) {
    return "Not offered: the main switch is off.";
  }
  if (current[byClass] !== true) {
    return `Not offered: ${classWords(action.class)[0].toLowerCase()} are off here.`;
  }
  if (!instance.enabled) {
    return "Not offered: the instance is disabled.";
  }
  return "Not offered by the running server.";
}

function ActionRow(props: {
  instance: ChangeInstance;
  action: ChangeAction;
  on: boolean;
  unsaved: boolean;
  asksAPerson: boolean;
  state: string | null;
  disabled: boolean;
  onFlip: () => void;
}): ReactNode {
  const { instance, action } = props;
  return (
    <SwitchRow
      nested
      label={`${instance.label}: ${action.title}`}
      title={
        <>
          {action.title} <code>{action.name}</code>
        </>
      }
      on={props.on}
      unsaved={props.unsaved}
      disabled={props.disabled}
      onFlip={props.onFlip}
      sentence={action.sentence}
      warning={
        props.asksAPerson
          ? `Once saved, an assistant can ask to do this to ${instance.label}. A person is asked before it is sent.`
          : action.asks_anyway === null
            ? `Once saved, an assistant can do this to ${instance.label} without MCParr asking you: it previews, then sends the same call with the preview's code. Keep your client asking before it runs a tool.`
            : `Once saved, an assistant can do this to ${instance.label}: it previews, then sends the same call with the preview's code. MCParr does not ask you, except ${action.asks_anyway}. Keep your client asking before it runs a tool.`
      }
      note={props.state}
    />
  );
}

// One choice for each change that may be delegated, which covers every instance of its app.
function WhoConfirms(props: {
  settings: ChangeSettings;
  current: Record<string, boolean>;
  edited: string[];
  disabled: boolean;
  flip: (key: string) => void;
}): ReactNode {
  const { settings, current, edited } = props;
  const heading = useId();
  if (settings.confirmers.length === 0) {
    return null;
  }
  return (
    <section className="card" aria-labelledby={heading}>
      <h2 id={heading}>Who confirms</h2>
      <p className="measure">
        A change is previewed, then confirmed, before it is sent. Each choice here covers every
        instance of the app.
      </p>
      {settings.all_person && (
        <p className="warn measure">
          config.yaml holds a confirmer that cannot be read, so a person confirms every change.
          Correct that file to choose here.
        </p>
      )}
      <ul className="opt-list">
        {settings.confirmers.map((choice) => {
          const key = delegateKey(choice.name);
          return (
            <ConfirmerRow
              key={choice.name}
              choice={choice}
              delegated={current[key] === true}
              unsaved={edited.includes(key)}
              disabled={props.disabled || settings.all_person}
              onFlip={() => props.flip(key)}
            />
          );
        })}
      </ul>
    </section>
  );
}

function ConfirmerRow(props: {
  choice: ChangeChoice;
  delegated: boolean;
  unsaved: boolean;
  disabled: boolean;
  onFlip: () => void;
}): ReactNode {
  const { choice, delegated } = props;
  const about = useId();
  return (
    <li className="opt-row choice">
      <div className="opt-main">
        <span className="opt-title">
          {choice.title} <code>{choice.name}</code>
        </span>
        {props.unsaved && <span className="pill pill-warning">unsaved</span>}
        <select
          aria-label={`Who confirms: ${choice.title} (${choice.app})`}
          aria-describedby={about}
          value={delegated ? "model" : "person"}
          disabled={props.disabled}
          onChange={(event) => {
            if ((event.target.value === "model") !== delegated) {
              props.onFlip();
            }
          }}
        >
          <option value="person">A person</option>
          <option value="model">The assistant</option>
        </select>
        <div id={about} aria-live="polite">
          {delegated ? (
            <p className="warn">
              The assistant can make this change without showing the preview to anybody. MCParr
              does not ask you
              {choice.asks_anyway === null ? "" : `, except ${choice.asks_anyway}`}. Keep your client
              asking before it runs a tool.
            </p>
          ) : (
            <span className="opt-sentence">
              MCParr asks you in a program that can show the question, and sends the change only on
              a yes. MCParr takes that from an older one only if its name is in
              writes.person_clients in config.yaml; a current one needs no setting. Where the
              question can&apos;t be shown, the change is not made. A program can also answer by
              itself.
            </span>
          )}
        </div>
      </div>
    </li>
  );
}

function LimitField(props: {
  limit: ChangeLimit;
  text: string | undefined;
  disabled: boolean;
  onChange: (text: string) => void;
}): ReactNode {
  const { limit, text } = props;
  const words = limitWords(limit.key);
  const label = useId();
  const hint = useId();
  const changed = text !== undefined && text.trim() !== shownNumber(limit);
  const value = changed ? typed(limit, text) : null;
  const wrong = changed && value === null;
  // What is in force now. No limit is the widest there is: beyond every number where more is
  // wider, and below every number where less is, a wait of no minutes.
  const from = limit.in_force ?? (words.wider === "higher" ? Number.POSITIVE_INFINITY : 0);
  const widens = value !== null && (words.wider === "higher" ? value > from : value < from);
  return (
    <div className="limit">
      <label>
        <span id={label} className="limit-name">
          {words.label}
        </span>
        <span className="with-unit">
          <input
            inputMode="numeric"
            value={text ?? shownNumber(limit)}
            placeholder={limit.state === "off" ? "off" : ""}
            disabled={props.disabled}
            onChange={(event) => props.onChange(event.target.value)}
            aria-labelledby={label}
            aria-invalid={wrong}
            aria-describedby={hint}
          />
          <span className="unit">{words.unit}</span>
        </span>
        <span className="hint" id={hint}>
          {wrong
            ? `A whole number from ${limit.min} to ${limit.max}.`
            : `Default ${limit.default}. From ${limit.min} to ${limit.max}.`}
          {limit.state === "off" && " Switched off in config.yaml: there is no limit."}
          {limit.state === "unreadable" &&
            " config.yaml holds a value here that cannot be read, so it is not used as written."}
        </span>
      </label>
      <div aria-live="polite">{widens && <p className="warn">{words.warning}</p>}</div>
    </div>
  );
}

import { ChevronRight, RefreshCw, Save } from "lucide-react";
import { type ReactNode, useCallback, useEffect, useId, useRef, useState } from "react";

import {
  ApiError,
  type ChangeAction,
  type ChangeChoice,
  type ChangeContainers,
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
import { formatEnd, formatTime, useLeaveGuard } from "../hooks";
import {
  ContainerLists,
  type Delegated,
  type ListEdit,
  listChanged,
  listName,
  namesOf,
  savedLists,
  type SwitchedOn,
  TagList,
} from "./ChangeLists";
import { anythingOn, everythingOff, instancePatch, switchedOn } from "./changeSwitches";
import { ToolSwitch } from "./Tools";

// Settings, Changes: what an assistant may change. Everything is off until it is switched on here,
// and a change is offered only with Allow changes and its own switch on (and the switch of its
// kind, which the page writes with it: changeSwitches.ts). A change applies when it is saved; "Turn
// everything off" saves at once. A change that is switched on says what it can do until it is
// saved; a warning stands where the assistant confirms and by a limit that is made wider.
//
// What is typed or switched and not saved was made against one revision of config.yaml. Another
// revision is never taken over it without a word: the next save would undo what someone else saved.

// What was changed on the page and is not saved: switches by key, numbers and lists as typed, and
// how long Allow changes is to be on for, in seconds or null for no limit.
interface Draft {
  switches: Record<string, boolean>;
  numbers: Record<string, string>;
  lists: Record<string, string>;
  duration?: number | null;
}

const EMPTY: Draft = { switches: {}, numbers: {}, lists: {} };
const MAIN = "enabled";
const DURATION = "duration";
const DURATIONS: readonly (readonly [number | null, string])[] = [
  [3600, "For 1 hour"],
  [14400, "For 4 hours"],
  [86400, "For 24 hours"],
  [null, "Until I turn it off"],
];
// How often a shown pause is asked for again, and a failed look at the time limit.
const ASK_PAUSE_MS = 30_000;
// How long one such question may take. Less than a turn, so that the next one can ask.
const ASK_LIMIT_MS = 20_000;
// The longest a timer is set for: a limit written by hand can be further off than a timer takes.
const LONGEST_WAIT_SECONDS = 3600;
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
    // The first kind is the everyday one, a change to an app's own records: just "Changes".
    const counted = cls === "local" ? "Changes" : classWords(cls ?? "")[0];
    return {
      label: `${counted} per ${every}`,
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

// The switches as the page shows what config.yaml holds.
function savedSwitches(settings: ChangeSettings): Record<string, boolean> {
  const found: Record<string, boolean> = { [MAIN]: settings.enabled };
  for (const instance of settings.instances) {
    for (const action of instance.actions) {
      found[actionKey(instance.name, action.name)] = switchedOn(instance, action);
    }
  }
  // Where a person confirms everything, no choice is taken, so none can be an edit.
  for (const choice of settings.all_person ? [] : settings.confirmers) {
    found[delegateKey(choice.name)] = choice.confirmer === "model";
  }
  return found;
}

// A new time for Allow changes that is on already. Turning it on is the switch's own edit.
function durationEdited(settings: ChangeSettings, draft: Draft): boolean {
  return (
    settings.enabled &&
    draft.switches[MAIN] !== false &&
    draft.duration !== undefined &&
    !(draft.duration === null && settings.enabled_until === null)
  );
}

function editedKeys(settings: ChangeSettings, draft: Draft): string[] {
  const saved = savedSwitches(settings);
  // A switch the page no longer offers is no edit: nothing could send it or take it back.
  const switches = Object.entries(draft.switches)
    .filter(([key, on]) => key in saved && saved[key] !== on)
    .map(([key]) => key);
  const duration = durationEdited(settings, draft) ? [DURATION] : [];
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
  return [...switches, ...duration, ...numbers, ...lists];
}

// A value equal to the saved one is no change: it leaves the draft, so that it cannot come back as
// one after the page has been read again.
function pruned(settings: ChangeSettings, draft: Draft): Draft {
  const edited = new Set(editedKeys(settings, draft));
  const only = <T,>(values: Record<string, T>): Record<string, T> =>
    Object.fromEntries(Object.entries(values).filter(([key]) => edited.has(key)));
  // A time goes with Allow changes turned on here, or with a new time for it while it is on.
  const timed = edited.has(MAIN) ? draft.switches[MAIN] === true : edited.has(DURATION);
  return {
    switches: only(draft.switches),
    numbers: only(draft.numbers),
    lists: only(draft.lists),
    ...(timed && draft.duration !== undefined ? { duration: draft.duration } : {}),
  };
}

// Only what differs from what is saved is sent.
function patchOf(settings: ChangeSettings, draft: Draft): ChangePatch {
  const edited = new Set(editedKeys(settings, draft));
  const patch: ChangePatch = {};
  if (edited.has(MAIN)) {
    patch.enabled = draft.switches[MAIN] === true;
  }
  if (patch.enabled === true || edited.has(DURATION)) {
    patch.enabled = true;
    // For 1 hour unless another time was chosen: the first choice the page shows.
    patch.duration = draft.duration === undefined ? 3600 : draft.duration;
  }
  for (const instance of settings.instances) {
    const touched = instance.actions.flatMap((action) => {
      const key = actionKey(instance.name, action.name);
      return edited.has(key) ? [[action.name, draft.switches[key] === true] as const] : [];
    });
    const one = instancePatch(instance, Object.fromEntries(touched));
    if (one !== null) {
      patch.instances = { ...patch.instances, [instance.name]: one };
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

// The lists and numbers that differ between two reads of the page.
function movedFields(before: ChangeSettings, after: ChangeSettings): string[] {
  const was = savedLists(before);
  const lists = Object.entries(savedLists(after))
    .filter(([key, names]) => key in was && JSON.stringify(was[key]) !== JSON.stringify(names))
    .map(([key]) => key);
  const numbers = (after.limits ?? [])
    .filter((limit) => {
      const old = (before.limits ?? []).find((one) => one.key === limit.key);
      return old !== undefined && (old.value !== limit.value || old.state !== limit.state);
    })
    .map((limit) => limit.key);
  return [...lists, ...numbers];
}

// Which of them another save changed, in words; nothing where it changed none.
function movedWords(fields: string[], containers: ChangeContainers[]): string {
  const isList = (field: string): boolean => /^(tags|containers)\./.test(field);
  const lists = fields.filter(isList).map((field) => listName(field, containers));
  const limits = fields.filter((field) => !isList(field)).map((field) => limitWords(field).label);
  const said = (what: string, names: string[]): string =>
    names.length === 0 ? "" : ` Another save changed these ${what}: ${names.join("; ")}.`;
  return said("lists", lists) + said("limits", limits);
}

// The page as it was, with what the clock and the running server change, and nothing else of
// the file: the revision stays the one that what is not saved was made against.
function timeOnly(old: ChangeSettings, read: ChangeSettings): ChangeSettings {
  const { offered, file_in_force, journal_locked, record_waiting, no_lease, paused_until } = read;
  const running = {
    offered,
    file_in_force,
    journal_locked,
    record_waiting,
    no_lease,
    paused_until,
  };
  // A file that cannot be used says nothing of the switch.
  if (read.revision === null) {
    return { ...old, ...running };
  }
  const { enabled, enabled_until, seconds_left, time_limit_ended } = read;
  return { ...old, ...running, enabled, enabled_until, seconds_left, time_limit_ended };
}

export function ChangesPage(): ReactNode {
  const [settings, setSettings] = useState<ChangeSettings | null>(null);
  const [draft, setDraft] = useState<Draft>(EMPTY);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  // True while a save or a refresh is on its way, at once: no other read may land meanwhile.
  const held = useRef(false);
  const hold = (is: boolean): void => {
    held.current = is;
    setBusy(is);
  };
  const [saved, setSaved] = useState(false);
  const [advanced, setAdvanced] = useState(false);
  // The apps that stand open.
  const [open, setOpen] = useState<Record<string, boolean>>({});
  // What "Turn everything off" came to.
  const [offSaid, setOffSaid] = useState("");
  const [offError, setOffError] = useState<string | null>(null);
  // Only the latest read may set the page. It counts again when a read or a save sets it, so
  // that an answer asked for before then is dropped.
  const latest = useRef(0);
  // Where focus goes after a save: the button that was pressed may then be disabled.
  const status = useRef<HTMLSpanElement>(null);
  const offStatus = useRef<HTMLParagraphElement>(null);
  const [landed, setLanded] = useState<"save" | "off" | null>(null);
  const [refused, setRefused] = useState<{ field: string; message: string } | null>(null);
  // The lists and numbers that other saves changed under this page, until it is read or saved
  // afresh.
  const [moved, setMoved] = useState<string[]>([]);

  // To the list the server refused, once it can be typed in again: the one that stands open.
  useEffect(() => {
    if (refused !== null && !busy) {
      document.querySelector<HTMLElement>(`details[open] [data-field="${refused.field}"]`)?.focus();
    }
  }, [refused, busy]);

  useEffect(() => {
    if (landed !== null) {
      (landed === "save" ? status : offStatus).current?.focus();
      setLanded(null);
    }
  }, [landed]);

  const forget = (): void => {
    setSaved(false);
    setOffSaid("");
    setOffError(null);
  };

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
        setOffSaid("");
        setOffError(null);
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

  // Where Allow changes has a time limit, the page is read again when it is up, and when it is
  // seen again. The wait is the server's own count of seconds, so the browser's clock has no part.
  const current_ = useRef<ChangeSettings | null>(null);
  current_.current = settings;
  const drafted = useRef(draft);
  drafted.current = draft;
  const until = settings?.enabled === true ? settings.enabled_until : null;
  const secondsLeft = settings?.seconds_left ?? null;
  useEffect(() => {
    if (until === null || secondsLeft === null) {
      return undefined;
    }
    let asking = false;
    let left = false;
    let timer = 0;
    const wait = (seconds: number): void => {
      window.clearTimeout(timer);
      timer = window.setTimeout(
        () => void ask(),
        Math.min(seconds, LONGEST_WAIT_SECONDS) * 1000,
      );
    };
    async function ask(): Promise<void> {
      if (asking) {
        return;
      }
      // A save reads for itself, and says what it found: asked after it.
      if (held.current) {
        wait(1);
        return;
      }
      asking = true;
      const id = latest.current;
      const limit = new AbortController();
      const giveUp = window.setTimeout(() => limit.abort(), ASK_LIMIT_MS);
      let next = ASK_PAUSE_MS / 1000;
      try {
        const read = await changeSettings(limit.signal);
        const before = current_.current;
        // A save begun since this was asked counts latest up, so its answer is dropped here.
        if (!left && id === latest.current && before !== null) {
          latest.current += 1;
          const same = read.revision === before.revision;
          const kept = same ? read : timeOnly(before, read);
          const unsaved =
            before.revision !== null && editedKeys(kept, drafted.current).length > 0;
          if (same || unsaved) {
            setSettings(kept);
            if (kept.revision !== null) {
              setDraft((old) => ({ ...pruned(kept, old), lists: old.lists }));
            }
          } else {
            // Nothing is unsaved: the page is what the file now holds.
            setSettings(read);
            setDraft(EMPTY);
            setMoved([]);
          }
          next = (read.seconds_left ?? next - 1) + 1;
        }
      } catch {
        // Asked again after a while.
      } finally {
        window.clearTimeout(giveUp);
        asking = false;
        if (!left) {
          wait(next);
        }
      }
    }
    const seen = (): void => {
      if (document.visibilityState === "visible") {
        void ask();
      }
    };
    wait(secondsLeft + 1);
    document.addEventListener("visibilitychange", seen);
    return () => {
      left = true;
      window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", seen);
    };
  }, [until, secondsLeft]);

  const usable = settings !== null && settings.revision !== null;
  const edited = usable ? editedKeys(settings, draft) : [];
  useLeaveGuard(edited.length > 0, (route) => route === "/settings/changes");

  // Where the list that the server refused stands: it is opened.
  function reveal(before: ChangeSettings, field: string): void {
    const [section, name] = field.split(".");
    if (field === "tags.protected") {
      setAdvanced(true);
      return;
    }
    const tagged = before.instances.filter((one) => before.tags?.apps.includes(one.app));
    const at =
      section === "containers"
        ? name
        : section === "tags"
          ? (tagged.find((one) => open[one.name] === true) ?? tagged[0])?.name
          : undefined;
    if (at !== undefined) {
      setOpen((old) => ({ ...old, [at]: true }));
    }
  }

  // After a refused save: what is there now is read again, and what was changed here is kept
  // beside it. Gives the words to say.
  async function readAgain(
    before: ChangeSettings,
    id: number,
    caught: unknown,
  ): Promise<string> {
    let message = describeError(caught);
    try {
      const read = await changeSettings();
      if (id === latest.current) {
        latest.current += 1;
        setSettings(read);
        // What was typed in a list that is no longer offered goes, and that is said.
        let dropped: string[] = [];
        if (read.revision !== null) {
          const offered = savedLists(read);
          const typedLists = Object.keys(pruned(before, draft).lists);
          dropped = typedLists.filter((key) => !(key in offered));
          // First against what the page had: what said no change then, such as a list typed
          // back or a blank line more, must not come to be one against what is there now.
          setDraft((old) => pruned(read, pruned(before, old)));
        }
        // Another save, whatever the failure was: said, since the page now shows its file.
        const refusedAsOld = caught instanceof ApiError && caught.status === 409;
        if (refusedAsOld || read.revision !== before.revision) {
          const why = refusedAsOld ? "" : " Another save came first.";
          message = `${message.replace(/\.$/, "")}.${why} The page has been read again: check it, then save.`;
          if (read.revision !== null) {
            const changed = movedFields(before, read);
            setMoved((old) => [...new Set([...old, ...changed])]);
            message += movedWords(changed, read.containers ?? []);
          }
        }
        if (dropped.length > 0) {
          const containers = before.containers ?? [];
          const named = dropped.map((field) => listName(field, containers)).join("; ");
          const why = "as they can't be edited here now";
          message = `${message.replace(/\.$/, "")}. What you typed was dropped, ${why}: ${named}.`;
        }
      }
    } catch {
      // The first failure is the one to say.
    }
    return message;
  }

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
    hold(true);
    setError(null);
    setRefused(null);
    forget();
    const id = ++latest.current;
    try {
      const written = await saveChangeSettings(settings.revision, patchOf(settings, draft));
      latest.current += 1;
      setSettings(written);
      setDraft(EMPTY);
      setMoved([]);
      setSaved(true);
      setLanded("save");
    } catch (caught) {
      if (caught instanceof ApiError && caught.field !== null) {
        setRefused({ field: caught.field, message: describeError(caught) });
        reveal(settings, caught.field);
      }
      setError(await readAgain(settings, id, caught));
    } finally {
      hold(false);
    }
  }

  // Saved at once, from what is saved: nothing typed or switched here goes with it. Once it is
  // saved, an unsaved switch of a change, or of Allow changes, is dropped, since saving it later
  // would turn something on again; every other unsaved edit stays. Where it fails, all stay.
  async function allOff(): Promise<void> {
    if (settings === null || settings.revision === null) {
      return;
    }
    hold(true);
    setError(null);
    setRefused(null);
    forget();
    const dropSwitches = (old: Draft): Draft => ({
      numbers: old.numbers,
      lists: old.lists,
      switches: Object.fromEntries(
        Object.entries(old.switches).filter(([key]) => key.startsWith("delegate ")),
      ),
    });
    const id = ++latest.current;
    try {
      let written: ChangeSettings;
      let after = false;
      try {
        written = await saveChangeSettings(settings.revision, everythingOff(settings));
      } catch (caught) {
        if (!(caught instanceof ApiError && caught.status === 409)) {
          throw caught;
        }
        // Another save came first. Off is off: it is written again over what is there now.
        const read = await changeSettings();
        if (read.revision === null) {
          throw caught;
        }
        after = true;
        written = await saveChangeSettings(read.revision, everythingOff(read));
      }
      latest.current += 1;
      setSettings(written);
      const kept = pruned(written, pruned(settings, dropSwitches(draft)));
      setDraft(kept);
      const changed = after ? movedFields(settings, written) : [];
      setMoved((old) => [...new Set([...old, ...changed])]);
      const still = (written.offered?.length ?? 0) > 0;
      let said = still
        ? "Saved, but the server still offers what is listed here."
        : "Changes are off.";
      const unsaved = editedKeys(written, kept).length > 0;
      if (unsaved) {
        said += " Your other edits are not saved.";
      }
      if (after) {
        const named = movedWords(changed, written.containers ?? []);
        said += named || (unsaved ? " Another save came first: check them." : "");
      }
      setOffSaid(said);
      setLanded("off");
    } catch (caught) {
      // Against what the edits were made on, not what a second try read.
      setOffError(`Not turned off. ${await readAgain(settings, id, caught)}`);
    } finally {
      hold(false);
    }
  }

  function refresh(): void {
    if (edited.length > 0 && !window.confirm("Refreshing drops your unsaved changes. Continue?")) {
      return;
    }
    // No switch is taken while the answer that would replace it is on its way.
    hold(true);
    void load().finally(() => hold(false));
  }

  // As pruned, but for the lists: what is typed in one stays as typed while another field is used.
  const beside = (settings: ChangeSettings, old: Draft, next: Draft): Draft => ({
    ...pruned(settings, next),
    lists: old.lists,
  });

  const now = usable ? { ...savedSwitches(settings), ...draft.switches } : {};
  const flip = (key: string): void => {
    if (!usable) {
      return;
    }
    forget();
    setDraft((old) =>
      beside(settings, old, {
        ...old,
        switches: { ...old.switches, [key]: now[key] !== true },
      }),
    );
  };
  const choose = (duration: number | null | undefined): void => {
    if (!usable) {
      return;
    }
    forget();
    setDraft((old) => {
      const { duration: _, ...rest } = old;
      return beside(settings, old, duration === undefined ? rest : { ...rest, duration });
    });
  };

  // Not pruned: what is typed stays as typed, also where it comes to say what is saved.
  const change = (field: string, text: string): void => {
    forget();
    setError(null);
    setRefused((old) => (old?.field === field ? null : old));
    setDraft((old) => ({ ...old, lists: { ...old.lists, [field]: text } }));
  };
  const lists: ListEdit = {
    drafts: draft.lists,
    edited,
    moved,
    refused,
    disabled: busy,
    change,
  };
  const on: SwitchedOn = (actions, instance) =>
    now[MAIN] === true &&
    (settings?.instances ?? []).some(
      (one) =>
        one.enabled &&
        (instance === undefined || one.name === instance) &&
        one.actions.some(
          (action) =>
            actions.includes(action.name) && now[actionKey(one.name, action.name)] === true,
        ),
    );
  const delegated: Delegated = (actions) => {
    const saved = usable ? savedSwitches(settings) : {};
    return {
      saved: actions.some((action) => saved[delegateKey(action)] === true),
      form: actions.some((action) => now[delegateKey(action)] === true),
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
          <p className="measure">The last good settings stay in force.</p>
          <OnNow settings={settings} />
          <Warnings settings={settings} />
        </>
      )}
      {usable && !settings.has_actions && (
        <>
          {(settings.offered?.length ?? 0) > 0 && <OnNow settings={settings} />}
          <section className="card">
            <h2>Nothing to switch on</h2>
            <p className="measure">This version of MCParr only reads.</p>
          </section>
          <ConfigProblems problems={settings.problems} />
        </>
      )}
      {usable && settings.has_actions && (
        <>
          <TopBox
            settings={settings}
            on={now[MAIN] === true}
            turningOn={settings.instances.some((instance) =>
              instance.actions.some((action) => {
                const key = actionKey(instance.name, action.name);
                return edited.includes(key) && now[key] === true;
              }),
            )}
            unsaved={edited.includes(MAIN) || edited.includes(DURATION)}
            duration={draft.duration}
            disabled={busy}
            onFlip={() => flip(MAIN)}
            onDuration={choose}
            onAllOff={() => void allOff()}
          >
            <p ref={offStatus} tabIndex={-1} className="off-said" role="status">
              {offSaid}
            </p>
            <ErrorNote message={offError} />
          </TopBox>
          <ConfigProblems problems={settings.problems} />
          <section className="card" aria-labelledby="change-apps">
            <h2 id="change-apps">Apps</h2>
            {settings.instances.length === 0 && (
              <p className="measure">
                No app with a change is set up. Add one under <a href="#/instances">Instances</a>.
              </p>
            )}
            {settings.all_person && settings.confirmers.length > 0 && (
              <p className="warn">
                config.yaml holds a confirmer that cannot be read, so every change asks you. Correct
                the file to choose here.
              </p>
            )}
            <div className="drawers change-apps">
              {settings.instances.map((instance) => (
                <AppRow
                  key={instance.name}
                  settings={settings}
                  instance={instance}
                  now={now}
                  edited={edited}
                  disabled={busy}
                  open={open[instance.name] === true}
                  onOpen={(is) => setOpen((old) => ({ ...old, [instance.name]: is }))}
                  flip={flip}
                  lists={lists}
                  on={on}
                  delegated={delegated}
                />
              ))}
            </div>
          </section>
          <details
            className="advanced"
            open={advanced}
            onToggle={(event) => setAdvanced(event.currentTarget.open)}
          >
            <summary>
              Advanced
              {edited.some(
                (key) => key === "tags.protected" || settings.limits.some((one) => one.key === key),
              ) && <span className="pill pill-warning">unsaved</span>}
              <span className="flag flag-moved">changed elsewhere</span>
              <span className="flag flag-warning">warning</span>
              <span className="flag flag-error">error</span>
            </summary>
            <TagList settings={settings} list="protected" edit={lists} on={on} />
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
                  moved={moved.includes(limit.key)}
                  disabled={busy}
                  onChange={(text) => {
                    forget();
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
        </>
      )}
    </>
  );
}

// Whether an instance goes by its app's name alone: no friendly name, and an id that is the app's
// name but for case ("sonarr", Sonarr). Then this page says the name once, as the app's.
function namedAsApp(instance: ChangeInstance): boolean {
  return (
    instance.label === instance.name && instance.name.toLowerCase() === instance.app.toLowerCase()
  );
}

// The list of what is on holds labels. A friendly name that is the app's name stays apart from
// another instance's id.
function onName(instances: ChangeInstance[], label: string): string {
  const found = instances.find((one) => one.label === label && namedAsApp(one));
  return found === undefined || instances.some((one) => one.label === found.app) ? label : found.app;
}

// What the running server offers, which the switches do not say: they show the file.
function OnNow({
  settings,
  on = false,
  turningOn = false,
}: {
  settings: ChangeSettings;
  // The switch of Allow changes as the page shows it, and whether a change is being switched on.
  on?: boolean;
  turningOn?: boolean;
}): ReactNode {
  const offered = settings.offered;
  // A file that cannot be used has its own words above.
  const apart = offered !== null && settings.revision !== null && !settings.file_in_force;
  // With nothing offered, a line that the switches below do not contradict, or none: none while
  // something is switched on and not saved yet.
  let nothing: string | null = "No change is offered.";
  if (!settings.enabled && settings.revision !== null) {
    nothing = on ? null : "Off. No change can be made.";
  } else if (turningOn) {
    nothing = null;
  }
  if (!apart && offered?.length === 0 && nothing === null) {
    return null;
  }
  return (
    <section className={apart ? "on-now notice" : "on-now"} aria-label="On now">
      {apart && (
        <p>
          The server is not running what config.yaml holds. If it refused the file,{" "}
          <a href="#/system/logs">System, Logs</a> says why.
        </p>
      )}
      {offered === null ? (
        <p>This process runs no server, so it offers no change.</p>
      ) : offered.length === 0 ? (
        nothing !== null && <p>{nothing}</p>
      ) : (
        <>
          {(apart || settings.revision === null) && <p>The server still offers:</p>}
          <ul>
            {offered.flatMap((one) =>
              one.instances.map((instance) => (
                <li key={`${instance} ${one.title}`}>
                  {onName(settings.instances ?? [], instance)}: {one.title.charAt(0).toLowerCase() + one.title.slice(1)}
                </li>
              )),
            )}
          </ul>
        </>
      )}
    </section>
  );
}

// What keeps changes off, or will.
function Warnings({ settings }: { settings: ChangeSettings }): ReactNode {
  return (
    <>
      {settings.journal_locked && (
        <p className="warn" role="status">
          The journal takes no entry, so nothing can be changed. See{" "}
          <a href="#/journal">Journal</a>.
        </p>
      )}
      {!settings.journal_locked && settings.record_waiting && (
        <p className="warn" role="status">
          A change of these settings is not in the journal yet
          {settings.offered?.length === 0 && ", so no change is offered"}. MCParr tries again by
          itself.
        </p>
      )}
      {settings.paused_until !== null && (
        <p className="warn" role="status">
          Changes are paused after a restored backup, until {formatTime(settings.paused_until)}.
        </p>
      )}
      {settings.no_lease && (
        <p className="warn" role="status">
          This server does not hold the right to make changes yet, so it offers none. Only one server
          of a data folder can. Refresh to check.
        </p>
      )}
    </>
  );
}

function TopBox(props: {
  settings: ChangeSettings;
  // The switch as the page now has it.
  on: boolean;
  unsaved: boolean;
  duration: number | null | undefined;
  disabled: boolean;
  onFlip: () => void;
  onDuration: (duration: number | null | undefined) => void;
  onAllOff: () => void;
  turningOn: boolean;
  children: ReactNode;
}): ReactNode {
  const { settings, on, unsaved, duration } = props;
  const id = useId();
  const pill = `${id}-pill`;
  const ends = `${id}-ends`;
  // On as saved: the time that runs is said, and a new one can be chosen.
  const running = settings.enabled && on;
  const starting = !settings.enabled && on;
  const chosen = duration === undefined ? (starting ? "3600" : "") : String(duration);
  const described = [...(unsaved ? [pill] : []), ...(running ? [ends] : [])];
  return (
    <section className={settings.enabled ? "top-box is-on" : "top-box"} aria-label="Changes now">
      <div className="top-line">
        <ToolSwitch
          describedBy={described.length > 0 ? described.join(" ") : undefined}
          label="Allow changes"
          checked={on}
          disabled={props.disabled}
          onClick={props.onFlip}
        />
        <span className="top-title">Allow changes</span>
        {running && (
          <span id={ends}>
            {settings.enabled_until === null
              ? "No time limit"
              : `Turns off ${formatEnd(new Date(settings.enabled_until))}`}
          </span>
        )}
        {(running || starting) && (
          <select
            aria-label={starting ? "How long" : "Change when it turns off"}
            value={chosen}
            disabled={props.disabled}
            onChange={(event) => {
              const value = event.target.value;
              props.onDuration(
                value === "" ? undefined : value === "null" ? null : Number(value),
              );
            }}
          >
            {running && <option value="">Change time</option>}
            {DURATIONS.map(([seconds, words]) => (
              <option key={words} value={String(seconds)}>
                {words}
              </option>
            ))}
          </select>
        )}
        {unsaved && (
          <span id={pill} className="pill pill-warning">
            unsaved
          </span>
        )}
        <button
          type="button"
          className="all-off"
          disabled={props.disabled || !anythingOn(settings)}
          onClick={props.onAllOff}
        >
          Turn everything off
        </button>
      </div>
      <p className="ended" role="status">
        {settings.time_limit_ended && !on ? "Turned off at its time limit." : ""}
      </p>
      {props.children}
      <OnNow settings={settings} on={on} turningOn={props.turningOn} />
      <Warnings settings={settings} />
      {settings.tokens_allowed === null && (
        <p className="hint">
          MCParr can&apos;t read the tokens, so it can&apos;t say whether one may make changes.
        </p>
      )}
      {settings.tokens_allowed === 0 && (
        <p className="hint">
          No token may make changes yet. Set one under <a href="#/settings/access">Access</a>.
        </p>
      )}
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
      <p className="hint measure">These cannot be used, and switch nothing on.</p>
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

// One instance: closed, its name and how many of its changes are on; open, the changes.
function AppRow(props: {
  settings: ChangeSettings;
  instance: ChangeInstance;
  now: Record<string, boolean>;
  edited: string[];
  disabled: boolean;
  open: boolean;
  onOpen: (open: boolean) => void;
  flip: (key: string) => void;
  lists: ListEdit;
  on: SwitchedOn;
  delegated: Delegated;
}): ReactNode {
  const { settings, instance, now, edited } = props;
  const heading = useId();
  const friendly = instance.label === instance.name ? null : instance.label;
  const tagged = (one: ChangeInstance): boolean => settings.tags?.apps.includes(one.app) === true;
  const tags = tagged(instance);
  const containers = settings.containers?.find((one) => one.name === instance.name);
  const on = instance.actions.filter((one) => now[actionKey(instance.name, one.name)] === true);
  // Said wherever the warning stands inside: a choice of the assistant counts while its change is
  // off too.
  const assistant = instance.actions.some(
    (one) =>
      unasked(settings, one, now) &&
      (on.includes(one) || settings.confirmers.some((choice) => choice.name === one.name)),
  );
  // The unsaved edits that stand in this row.
  const mine = new Set([
    ...instance.actions.flatMap((one) => [
      actionKey(instance.name, one.name),
      delegateKey(one.name),
    ]),
    ...(tags ? ["tags.allowed"] : []),
    ...(containers === undefined
      ? []
      : ["restartable", "safe_to_bounce", "essential"].map(
          (list) => `containers.${instance.name}.${list}`,
        )),
  ]);
  const unsaved = edited.filter((key) => mine.has(key)).length;
  return (
    <details
      className={on.length === 0 ? "drawer change-app idle" : "drawer change-app"}
      aria-labelledby={heading}
      open={props.open}
      onToggle={(event) => props.onOpen(event.currentTarget.open)}
    >
      <summary className="drawer-summary change-summary">
        <ChevronRight className="chevron" size={16} aria-hidden />
        <span id={heading} className="app-name">
          {namedAsApp(instance) ? (
            <span className="iname">{instance.app}</span>
          ) : (
            <InstanceName id={instance.name} label={friendly} app={instance.app} />
          )}
        </span>
        <span className="flags">
          {!instance.enabled && <span className="flag">disabled</span>}
          {assistant && <span className="flag">assistant confirms</span>}
          {unsaved > 0 && <span className="pill pill-warning">{unsaved} unsaved</span>}
          <span className="flag flag-moved">changed elsewhere</span>
          <span className="flag flag-warning">warning</span>
          <span className="flag flag-error">error</span>
        </span>
        <span className="app-tools">{on.length === 0 ? "Off" : `${on.length} on`}</span>
      </summary>
      <div className="drawer-body">
        {!instance.enabled && (
          <p className="hint">This app is disabled, so none of its changes is offered.</p>
        )}
        <ul className="change-list">
          {instance.actions.map((action) => {
            const key = actionKey(instance.name, action.name);
            const choice = settings.confirmers.find((one) => one.name === action.name);
            return (
              <ActionRow
                key={action.name}
                instance={instance}
                action={action}
                choice={choice}
                several={settings.instances.filter((one) => one.app === instance.app).length > 1}
                on={now[key] === true}
                unsaved={edited.includes(key)}
                delegated={unasked(settings, action, now)}
                choiceUnsaved={edited.includes(delegateKey(action.name))}
                allPerson={settings.all_person}
                state={actionState(instance, action, now, edited)}
                disabled={props.disabled}
                onFlip={() => props.flip(key)}
                onDelegate={() => props.flip(delegateKey(action.name))}
              />
            );
          })}
        </ul>
        {tags && (
          <TagList
            settings={settings}
            list="allowed"
            edit={props.lists}
            on={props.on}
            of={instance.label}
            note={
              settings.instances.filter(tagged).length > 1 ? "Same list for every app." : undefined
            }
          />
        )}
        {containers !== undefined && (
          <ContainerLists
            settings={settings}
            one={containers}
            edit={props.lists}
            delegated={props.delegated}
            on={props.on}
          />
        )}
      </div>
    </details>
  );
}

// Whether the assistant confirms a change as the page now has it: by the owner's choice where
// there is one, else as the server says.
function unasked(
  settings: ChangeSettings,
  action: ChangeAction,
  now: Record<string, boolean>,
): boolean {
  return settings.confirmers.some((one) => one.name === action.name)
    ? now[delegateKey(action.name)] === true
    : !action.asks_a_person;
}

// What the running server does with a change that its switches do not say; null where they do, or
// while one of them is not saved.
function actionState(
  instance: ChangeInstance,
  action: ChangeAction,
  now: Record<string, boolean>,
  edited: string[],
): string | null {
  const key = actionKey(instance.name, action.name);
  if (edited.includes(MAIN) || edited.includes(key)) {
    return null;
  }
  const wanted = now[MAIN] === true && now[key] === true;
  if (action.in_force) {
    return wanted ? null : "Off in config.yaml, but the running server still offers it.";
  }
  return wanted && instance.enabled ? "Not offered by the running server." : null;
}

function ActionRow(props: {
  instance: ChangeInstance;
  action: ChangeAction;
  // Who confirms it, for every instance of its app; undefined where that cannot be chosen.
  choice: ChangeChoice | undefined;
  several: boolean;
  on: boolean;
  unsaved: boolean;
  delegated: boolean;
  choiceUnsaved: boolean;
  allPerson: boolean;
  state: string | null;
  disabled: boolean;
  onFlip: () => void;
  onDelegate: () => void;
}): ReactNode {
  const { instance, action, choice, delegated } = props;
  const id = useId();
  const pill = `${id}-pill`;
  const note = `${id}-note`;
  const warning = `${id}-warning`;
  const about = `${id}-about`;
  const turnedOn = props.unsaved && props.on;
  const described = [
    ...(props.unsaved ? [pill] : []),
    ...(props.state === null ? [] : [note]),
    ...(turnedOn ? [warning] : []),
  ];
  // A choice of the assistant stays in view while its change is off: turning it on would use it.
  const chooses = choice !== undefined && (props.on || delegated || props.choiceUnsaved);
  // The assistant confirms: said wherever that can come to be used.
  const warns = delegated && (chooses || props.on);
  const except = choice === undefined ? action.asks_anyway : choice.asks_anyway;
  return (
    <li className="change-row">
      <ToolSwitch
        describedBy={described.length > 0 ? described.join(" ") : undefined}
        label={`${instance.label}: ${action.title}`}
        checked={props.on}
        disabled={props.disabled}
        onClick={props.onFlip}
      />
      <div className="change-title">
        <span className="opt-title">{action.title}</span>
        {props.unsaved && (
          <span id={pill} className="pill pill-warning">
            unsaved
          </span>
        )}
      </div>
      {chooses && (
        <div className="change-who">
          <label className="inline">
            Who confirms
            <select
              aria-label={`Who confirms: ${choice.title} (${choice.app})`}
              aria-describedby={warns ? about : undefined}
              value={delegated ? "model" : "person"}
              disabled={props.disabled || props.allPerson}
              onChange={(event) => {
                if ((event.target.value === "model") !== delegated) {
                  props.onDelegate();
                }
              }}
            >
              <option value="person">Me</option>
              <option value="model">The assistant</option>
            </select>
          </label>
          {props.choiceUnsaved && <span className="pill pill-warning">unsaved</span>}
          {props.several && <span className="hint">For every {choice.app}.</span>}
        </div>
      )}
      {choice === undefined && props.on && action.asks_a_person && (
        <span className="change-who hint">Always asks me</span>
      )}
      <div className="change-notes">
        {props.state !== null && (
          <span id={note} className="opt-state app-note">
            {props.state}
          </span>
        )}
        <div id={warning} aria-live="polite">
          {turnedOn && <p className="warn">{action.sentence}</p>}
        </div>
        <div id={about} aria-live="polite">
          {warns && (
            <p className="warn confirms">
              MCParr won&apos;t ask you{except === null ? "" : `, except ${except}`}. The assistant
              can do this without showing anybody. Keep your client asking before it runs a tool.
            </p>
          )}
        </div>
      </div>
    </li>
  );
}

function LimitField(props: {
  limit: ChangeLimit;
  text: string | undefined;
  // Another save changed it under this page.
  moved: boolean;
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
        <span className={wrong ? "hint field-error" : "hint"} id={hint}>
          {wrong
            ? `A whole number from ${limit.min} to ${limit.max}.`
            : `Default ${limit.default}. From ${limit.min} to ${limit.max}.`}
          {limit.state === "off" && " Switched off in config.yaml: there is no limit."}
          {limit.state === "unreadable" &&
            " config.yaml holds a value here that cannot be read, so it is not used as written."}
        </span>
      </label>
      {props.moved && (
        <p className="opt-state moved">
          Changed by another save. Now saved: {shownNumber(limit) || "no limit"}.
        </p>
      )}
      <div aria-live="polite">{widens && <p className="warn">{words.warning}</p>}</div>
    </div>
  );
}

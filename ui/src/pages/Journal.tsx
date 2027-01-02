import { ChevronRight, ListChecks, RefreshCw } from "lucide-react";
import { type ReactNode, useCallback, useEffect, useRef, useState } from "react";

import {
  acknowledgeRestore,
  checkJournal,
  describeError,
  journal,
  type JournalCheck,
  type JournalEntry,
  type JournalPage as Read,
  type JournalProblem,
  type JournalStep,
  removeOldEntries,
  reviewChange,
} from "../api";
import { Ago } from "../components/Ago";
import { InstanceName } from "../components/InstanceName";
import { ErrorNote, PageToolbar } from "../components/Layout";
import { TIER_NAMES, TIERS } from "../token";
import { CONTAINER_WORDS, TAG_WORDS } from "./ChangeLists";
import { classWords, limitWords } from "./Changes";
import { changeWords, isLateAnswer, noteWords } from "./journalWords";

// The journal: every change sent to an app, refused or asked about, and every change of what may
// be changed, newest first. A change is one entry that opens to its steps. Its texts were masked
// when they were written, and are shown as stored. The page is here whatever is switched on: it is
// where a restored backup is accepted.

const EVENT_NAMES: Record<string, string> = {
  asked: "Person asked",
  sending: "Sent",
  settled: "Outcome",
  reconciled: "Looked at later",
  declined: "Declined",
  cancelled: "Canceled",
  timed_out: "No answer",
  refused: "Refused",
  config: "Settings changed",
  start: "Server started",
  prune: "Old entries removed",
  clock: "Clock went back",
  head_repaired: "Record repaired",
  restore_ack: "Restored backup accepted",
  lease: "MCParr took over changes",
};

// What an event means, where its name and its facts do not say it.
const EVENT_NOTES: Record<string, string> = {
  lease:
    "This is normal if MCParr was restarted or upgraded before this entry. If it wasn't, a " +
    "second MCParr may be using the same data folder. Only one of them makes changes at a time.",
};

const OUTCOMES: Record<string, string> = {
  applied: "applied",
  failed: "failed",
  drift: "not as planned",
  unknown: "unknown",
  applied_unverified: "applied, not checked",
};

const CONFIRMED: Record<string, string> = {
  "model-token": "the assistant, with the preview's code",
  "not-asked": "no one: you let it run",
  "person-elicitation": "a person, asked by the client",
  "person-page": "a person, in this interface",
};

const PROBLEMS: Record<JournalProblem, readonly [string, string]> = {
  restored: [
    "The journal and its record of the newest entry do not match",
    "This happens when the database was restored from a backup, or when entries or the file " +
      "journal.head were removed or changed. No change is made while it is like this.",
  ],
  broken: [
    "The journal fails its check",
    "An entry was altered, removed or added outside MCParr, or the file is damaged. No change can " +
      "be made, and this version has no way to repair it: restore a backup of the data folder " +
      "from before this happened. Reading your apps is not affected.",
  ],
  no_key: [
    "The journal's key is missing or cannot be read",
    "Without the file journal.key the entries cannot be checked. No change can be made until the " +
      "file is back as it was. MCParr does not make a new one over existing entries.",
  ],
  clock: [
    "The newest entry is dated later than this machine's clock",
    "No change can be made until the clock has passed it. Check the time on the machine MCParr " +
      "runs on.",
  ],
  unreadable: [
    "The journal cannot be read or written",
    "No change can be made. System, Logs says more.",
  ],
};

// Beside the settings, the journal keeps which app and address an instance's name stood for, to
// tell when a name comes to mean another. That is not a setting: only such a change is said.
const BEHIND = "writes.instance_is.";
const CLASS_KEY = /^writes\.instances\.(.+)\.(local|external|indexer|destructive)$/;
const ACTION_KEY = /^writes\.instances\.(.+)\.actions\.([a-z0-9_]+)$/;
const CONFIRMER_KEY = /^writes\.confirmers\.([a-z0-9_]+)$/;
const TAGS_KEY = /^writes\.tags\.(allowed|protected)$/;
const CONTAINERS_KEY = /^writes\.docker\.(.+)\.([a-z_]+)$/;
const MEDIA_KEY = /^writes\.docker\.([^.]+)\.media_servers\.(.+)$/;
const LIMIT_KEY =
  /^writes\.(?:limits\.((?:local|external|indexer|destructive)\.per_(?:hour|day)|[a-z_]+)|(journal_retention_days))$/;

// The limits that only config.yaml sets, which the Changes page has no field for.
const FILE_LIMITS: Record<string, string> = {
  prompt_per_hour: "Questions to you per hour",
  bulk_max: "Most items in one change",
  elicit_seconds: "Seconds to answer a question",
  min_person_ms: "Quickest yes that counts, in milliseconds",
};

const WHO: Record<string, string> = { person: "Me", model: "The assistant" };

// An object's own entry, so that a name such as "constructor" finds nothing inherited.
function own<T>(of: Record<string, T>, key: string): T | undefined {
  return Object.hasOwn(of, key) ? of[key] : undefined;
}

// What a setting's name is said with: the instances' friendly names, what the Changes page calls
// each instance, and its changes.
type Said = Pick<Read, "labels" | "names" | "actions">;

// An instance's friendly name, else its own name.
const labelOf = (labels: Record<string, string>, name: string): string =>
  own(labels, name) || name;

// A setting's name in the words of the Changes page, and what it is where the journal says it
// is not set: only what differs from the default is stored, so a switch that is "not set" is off
// and a number that is "not set" is the default. A key this page has no words for stays.
function settingWords(key: string, said: Said): readonly [string, string | null] {
  const { labels } = said;
  if (key === "writes.enabled") {
    return ["Allow changes", "off"];
  }
  if (key === "writes.enabled_until") {
    return ["Time limit of Allow changes", "none"];
  }
  const action = ACTION_KEY.exec(key);
  if (action !== null) {
    const [, instance = "", name = ""] = action;
    return [`${labelOf(said.names, instance)}, ${own(said.actions, name)?.title ?? name}`, "off"];
  }
  const cls = CLASS_KEY.exec(key);
  if (cls !== null) {
    const [, instance = "", kind = ""] = cls;
    return [`${labelOf(said.names, instance)}, ${classWords(kind)[0].toLowerCase()}`, "off"];
  }
  const confirmer = CONFIRMER_KEY.exec(key);
  if (confirmer !== null) {
    const name = confirmer[1] ?? "";
    const action = own(said.actions, name);
    const what = action === undefined ? name : `${action.title} (${action.app})`;
    return [`Who confirms, ${what}`, WHO["person"] ?? null];
  }
  const tags = TAGS_KEY.exec(key);
  if (tags !== null) {
    return [TAG_WORDS[tags[1] as keyof typeof TAG_WORDS].label, null];
  }
  // Before the lists: a container's name may end like one.
  const media = MEDIA_KEY.exec(key);
  if (media !== null) {
    const [, instance = "", container = ""] = media;
    return [`Media server of ${container} on ${labelOf(labels, instance)}`, "none"];
  }
  // The name is put beside the words, never into a key that is taken apart again: it may hold
  // anything, a dot included.
  const containers = CONTAINERS_KEY.exec(key);
  if (containers !== null) {
    const [, instance = "", which = ""] = containers;
    const words = own<{ label: string }>(CONTAINER_WORDS, which);
    return words === undefined
      ? [key, null]
      : [`${words.label} on ${labelOf(labels, instance)}`, null];
  }
  const limit = LIMIT_KEY.exec(key);
  if (limit !== null) {
    const name = limit[1] ?? limit[2] ?? "";
    const label = own(FILE_LIMITS, name) ?? limitWords(name).label;
    if (label !== name) {
      return [label, "default"];
    }
  }
  return [key, null];
}

const levelName = (id: string): string => {
  const tier = TIERS.find((known) => known === id);
  return tier === undefined ? id : TIER_NAMES[tier];
};

// A change of a token's level: "level read -> local (token desk)".
const LEVEL = /^(.*\blevel )(.+?) -> (\S+)( was not made)?( \(token [^)]+\))$/;

// Where a setting went, with "not set" as the off it is for a switch.
const wentTo = (part: string): string =>
  (part.split(" -> ")[1] ?? "").replace("not set", "off");

// The Changes page writes a kind's switch along with a change's own (changeSwitches.ts): such a
// row says nothing more. One written alone, or by hand in config.yaml, is shown.
function alongside(part: string, parts: string[], said: Said): boolean {
  const cls = CLASS_KEY.exec(part.slice(0, part.indexOf(": ")));
  if (cls === null) {
    return false;
  }
  const [, instance, kind] = cls;
  return parts.some((other) => {
    const action = ACTION_KEY.exec(other.slice(0, other.indexOf(": ")));
    return (
      action !== null &&
      action[1] === instance &&
      own(said.actions, action[2] ?? "")?.class === kind &&
      wentTo(other) === wentTo(part)
    );
  });
}

// A change of settings, one setting a line.
function settingLines(plan: string, saved: boolean, said: Said): string[] {
  const parts = plan.split("; ");
  return parts.flatMap((part) => {
    if (saved && alongside(part, parts, said)) {
      return [];
    }
    const level = LEVEL.exec(part);
    if (level !== null) {
      const [, lead = "", from = "", to = "", undone = "", token = ""] = level;
      return [`${lead}${levelName(from)} -> ${levelName(to)}${undone}${token}`];
    }
    const at = part.indexOf(": ");
    if (at < 0) {
      return [part];
    }
    const key = part.slice(0, at);
    const values = part.slice(at + 2).split(" -> ");
    if (key.startsWith(BEHIND)) {
      const name = key.slice(BEHIND.length);
      return values.includes("not set")
        ? []
        : [`the name ${name} now stands for another app or address`];
    }
    // The end of a time limit, which nobody saved.
    if (key === "writes.enabled" && values[1] === "off at its time limit") {
      return ["Allow changes turned off at its time limit"];
    }
    const [words, unset] = settingWords(key, said);
    const who = CONFIRMER_KEY.exec(key);
    const atOnce = who !== null && own(said.actions, who[1] ?? "")?.at_once === true;
    const shown = values.map((value) => {
      if (value === "not set") {
        return unset ?? value;
      }
      if (who === null) {
        return value;
      }
      // Where the change can run without a question, the stored "model" means nobody.
      return atOnce && value === "model" ? "No one" : (own(WHO, value) ?? value);
    });
    return [`${words}: ${shown.join(" -> ")}`];
  });
}

const planLines = (step: JournalStep, said: Said): string[] =>
  step.plan === null
    ? []
    : step.event === "config"
      ? settingLines(step.plan, step.detail?.startsWith("source: web") === true, said)
      : [changeWords(step.plan)];

const eventName = (event: string): string => EVENT_NAMES[event] ?? event;

// How the entry ended, in a word or two, and how it is marked.
function ending(entry: JournalEntry): { text: string; tone: string } | null {
  const ends = entry.steps.filter((s) => s.event === "settled" || s.event === "reconciled");
  const last = ends[ends.length - 1];
  if (last !== undefined) {
    if (last.outcome === null) {
      // A review, or a later read: the outcome before it stands.
      return { text: "unknown, looked at", tone: "pill" };
    }
    const text = OUTCOMES[last.outcome] ?? last.outcome;
    const tone = last.outcome.startsWith("applied") ? "outcome outcome-ok" : "outcome outcome-bad";
    return { text, tone };
  }
  // A late answer is no end: the entry still ended as its question did.
  const event = entry.steps.filter((s) => !isLateAnswer(s.detail)).pop()?.event ?? "";
  if (event === "sending") {
    return { text: "sent, no outcome yet", tone: "pill pill-warning" };
  }
  if (["declined", "cancelled", "timed_out", "refused"].includes(event)) {
    return { text: eventName(event).toLowerCase(), tone: "pill" };
  }
  return null;
}

function checked(found: JournalCheck): string {
  if (found.problem !== null) {
    const row = found.bad_row === null ? "" : ` The first bad record is number ${found.bad_row}.`;
    return `The check failed: ${PROBLEMS[found.problem][0].toLowerCase()}.${row}`;
  }
  if (found.rows === 0 && found.removed === 0) {
    return "There is nothing to check: the journal is empty.";
  }
  const records = `${found.rows} ${found.rows === 1 ? "record" : "records"}`;
  const removed = found.removed === 0 ? "" : ` ${found.removed} older ones were removed by age.`;
  return `The journal checks out: ${records}.${removed}`;
}

const queryEvent = (): string =>
  new URLSearchParams(window.location.hash.split("?")[1] ?? "").get("event") ?? "";

export function JournalPage(): ReactNode {
  const [event, setEvent] = useState(queryEvent);
  const [attention, setAttention] = useState(false);
  const [page, setPage] = useState<Read | null>(null);
  const [entries, setEntries] = useState<JournalEntry[]>([]);
  const [next, setNext] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [said, setSaid] = useState<{ text: string; bad: boolean } | null>(null);
  const [busy, setBusy] = useState(false);
  // Whether the list is an answer for the filters shown: only then can it be said to be empty.
  const [loaded, setLoaded] = useState(false);
  // How many entries are shown, which a reading after an act keeps.
  const shown = useRef(0);
  shown.current = entries.length;
  // Only the latest request may change the list.
  const latest = useRef(0);
  // Where focus goes when the button that was pressed may be gone.
  const status = useRef<HTMLDivElement>(null);

  const load = useCallback(
    async (before: number | null, keep = 0): Promise<void> => {
      const id = ++latest.current;
      try {
        let read = await journal(event, attention, before);
        const found = [...read.entries];
        // The older entries that were on the page are read again, page by page.
        while (id === latest.current && found.length < keep && read.next_before !== null) {
          read = await journal(event, attention, read.next_before);
          found.push(...read.entries);
        }
        if (id !== latest.current) {
          return;
        }
        setPage(read);
        setEntries((old) => (before === null ? found : [...old, ...found]));
        setNext(read.next_before);
        setLoaded(true);
        setError(null);
      } catch (caught) {
        if (id === latest.current) {
          setError(describeError(caught));
        }
      }
    },
    [event, attention],
  );
  // The filters may change while an act is under way: it reads with those of the moment.
  const reload = useRef(load);
  reload.current = load;

  useEffect(() => {
    void load(null);
  }, [load]);

  function filter(apply: () => void): void {
    setEntries([]);
    setNext(null);
    setLoaded(false);
    setError(null);
    apply();
  }

  // One act of the owner's, then the page is read again.
  async function act(run: () => Promise<string>, bad = (): boolean => false): Promise<void> {
    setBusy(true);
    setSaid(null);
    setError(null);
    let failed: string | null = null;
    try {
      const text = await run();
      setSaid({ text, bad: bad() });
    } catch (caught) {
      failed = describeError(caught);
    }
    await reload.current(null, shown.current);
    if (failed !== null) {
      setError(failed);
    }
    setBusy(false);
    status.current?.focus();
  }

  function check(): void {
    let failed = false;
    void act(
      async () => {
        const found = await checkJournal();
        failed = found.problem !== null;
        return checked(found);
      },
      () => failed,
    );
  }

  const problem = page?.state ?? null;
  const filtered = event !== "" || attention;
  const present = page?.events ?? [];
  const events = event !== "" && !present.includes(event) ? [event, ...present] : present;
  return (
    <>
      <PageToolbar title="Journal">
        <label className="inline">
          Event
          <select
            value={event}
            onChange={(change) => filter(() => setEvent(change.target.value))}
          >
            <option value="">all</option>
            {events.map((name) => (
              <option key={name} value={name}>
                {eventName(name)}
              </option>
            ))}
          </select>
        </label>
        <label className="inline">
          <input
            type="checkbox"
            checked={attention}
            onChange={(change) => filter(() => setAttention(change.target.checked))}
          />
          Needs a look
        </label>
        <button type="button" disabled={busy} onClick={check}>
          <ListChecks size={16} aria-hidden />
          Check the journal
        </button>
        <button type="button" onClick={() => void load(null)}>
          <RefreshCw size={16} aria-hidden />
          Refresh
        </button>
      </PageToolbar>
      <ErrorNote message={error} />
      <div ref={status} tabIndex={-1} role="status" className="journal-said">
        {said !== null && <p className={said.bad ? "error" : "ok"}>{said.text}</p>}
      </div>
      {problem !== null && (
        <section className="notice" aria-label="No change can be made">
          <h2>{PROBLEMS[problem.kind][0]}</h2>
          <p>{PROBLEMS[problem.kind][1]}</p>
          {problem.kind === "restored" && (
            <>
              <p>
                If you restored a backup on purpose, say so. What was changed after that backup is
                not known, so MCParr counts its limits as used up: changes stay limited for an hour.
              </p>
              <button
                type="button"
                disabled={busy}
                onClick={() =>
                  void act(async () => {
                    await acknowledgeRestore(problem.revision ?? "");
                    return "Noted. Changes stay limited for an hour.";
                  })
                }
              >
                I restored a backup on purpose
              </button>
            </>
          )}
        </section>
      )}
      {page !== null && page.prune_held !== null && (
        <section className="notice" aria-label="Old entries are waiting">
          <h2>Old entries are waiting for you</h2>
          <p>
            There are entries past the time the journal keeps them, and so many that MCParr does not
            remove them without you. A removed entry cannot be brought back.
          </p>
          <button
            type="button"
            className="danger"
            disabled={busy}
            onClick={() =>
              void act(async () => {
                const done = await removeOldEntries();
                return `Removed ${done.removed} old records.`;
              })
            }
          >
            Remove them
          </button>
        </section>
      )}
      <section className="card">
        {!loaded && error === null && <p className="hint">Reading the journal.</p>}
        {loaded && entries.length === 0 && (
          <p className="measure">
            {filtered
              ? "No entry matches these filters."
              : "The journal is empty. MCParr writes here before it sends a change to an app, and when the settings for changes are changed or a token's level is changed in this interface."}
          </p>
        )}
        {entries.length > 0 && (
          <div className="drawers">
            {entries.map((entry) => (
              <Entry
                key={entry.id}
                entry={entry}
                said={page ?? { labels: {}, names: {}, actions: {} }}
                busy={busy}
                onReview={(attempt) =>
                  void act(async () => {
                    await reviewChange(attempt);
                    return "Marked as looked at.";
                  })
                }
              />
            ))}
          </div>
        )}
        {next !== null && (
          <button type="button" className="more" onClick={() => void load(next)}>
            Load older entries
          </button>
        )}
      </section>
    </>
  );
}

function Entry(props: {
  entry: JournalEntry;
  said: Said;
  busy: boolean;
  onReview: (attempt: string) => void;
}): ReactNode {
  const { entry, said } = props;
  const first = entry.steps[0] as JournalStep;
  const config = first.event === "config";
  const end = ending(entry);
  const subject = [first.target ?? "", planLines(first, said).join("; ")].filter((part) => part !== "");
  return (
    <details className="drawer">
      <summary className="drawer-summary entry-summary">
        <ChevronRight size={14} className="chevron" aria-hidden />
        <span className="entry-time">{first.time !== null && <Ago time={first.time} />}</span>
        <span className="entry-what">
          {config || first.tool === null
            ? eventName(first.event)
            : (first.title ?? <code>{first.tool}</code>)}
        </span>
        <span className="entry-subject">{subject.join(", ")}</span>
        {/* A change of settings has a token only where it is that token's level. */}
        <span className="entry-who">{config ? first.client : (first.token ?? first.client)}</span>
        <span className="entry-end">
          {entry.needs_look && <span className="pill pill-warning">needs a look</span>}
          {end !== null && !entry.needs_look && <span className={end.tone}>{end.text}</span>}
        </span>
      </summary>
      <div className="drawer-body">
        {entry.needs_look && entry.attempt !== null && (
          <div className="notice entry-look">
            <p>
              MCParr could not tell whether the app made this change. Look in the app, then mark it
              here. Marking it changes nothing in the app.
            </p>
            <button
              type="button"
              disabled={props.busy}
              onClick={() => props.onReview(entry.attempt as string)}
            >
              I&apos;ve looked at it
            </button>
          </div>
        )}
        <ol className="steps">
          {entry.steps.map((step, index) => (
            <Step
              key={index}
              step={step}
              before={index === 0 ? null : first}
              label={own(said.labels, step.instance ?? "")}
              said={said}
            />
          ))}
        </ol>
      </div>
    </details>
  );
}

// The facts a later step repeats from the first are said once, on the first.
const REPEATED = [
  "tool",
  "instance",
  "target",
  "plan",
  "token",
  "token_id",
  "tier",
  "client",
  "address",
  "confirmed_by",
] as const;

function Step(props: {
  step: JournalStep;
  before: JournalStep | null;
  label: string | undefined;
  said: Said;
}): ReactNode {
  const { before, label, said } = props;
  const step = { ...props.step };
  for (const key of REPEATED) {
    if (before !== null && step[key] === before[key]) {
      step[key] = null;
    }
  }
  const note = EVENT_NOTES[step.event];
  const tier = TIERS.find((known) => known === step.tier);
  const ours = step.event === "config" || step.event === "restore_ack";
  const facts: [string, ReactNode][] = [
    ["Tool", step.tool === null ? null : <code>{step.tool}</code>],
    [
      "Instance",
      step.instance === null ? null : <InstanceName id={step.instance} label={label} />,
    ],
    ["Target", step.target],
    [
      step.event === "config" ? "Changed" : "Change",
      step.plan === null
        ? null
        : planLines(step, said).map((line, index) => <div key={index}>{line}</div>),
    ],
    ["Token", step.token ?? step.token_id],
    ["Level", tier === undefined ? step.tier : TIER_NAMES[tier]],
    [ours ? "By" : "Client", step.client],
    ["Address", step.address],
    [
      "Confirmed by",
      step.confirmed_by === null ? null : (CONFIRMED[step.confirmed_by] ?? step.confirmed_by),
    ],
    ["Outcome", step.outcome === null ? null : (OUTCOMES[step.outcome] ?? step.outcome)],
    ["App's answer", step.status === null ? null : `HTTP ${step.status}`],
    ["Took", step.latency_ms === null ? null : `${step.latency_ms} ms`],
    // A save here has who saved it, so "from the interface" says nothing new.
    [
      "Note",
      step.event === "config" && step.detail === "source: web" && props.step.client !== null
        ? null
        : step.detail === null
          ? null
          : noteWords(step.detail),
    ],
  ];
  return (
    <li>
      <h3>
        {isLateAnswer(props.step.detail) ? "Late answer" : eventName(step.event)}
        {step.time !== null && (
          <span className="hint">
            {" "}
            <Ago time={step.time} />
          </span>
        )}
      </h3>
      {note !== undefined && <p className="measure">{note}</p>}
      <dl className="facts">
        {facts
          .filter(([, value]) => value !== null && value !== "")
          .map(([name, value]) => (
            <div key={name}>
              <dt>{name}</dt>
              <dd>{value}</dd>
            </div>
          ))}
      </dl>
    </li>
  );
}

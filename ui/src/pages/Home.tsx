import { ArrowRight, KeyRound, Plug, Plus, RefreshCw } from "lucide-react";
import { type ReactNode, type Ref, useEffect, useId, useMemo, useRef, useState } from "react";

import {
  type AppWarning,
  describeError,
  home as loadHome,
  type HomeData,
  type SetupNote,
  type StateRow,
  type SystemStatus,
} from "../api";
import { Ago } from "../components/Ago";
import { AppIcon } from "../components/AppIcon";
import { InstanceName } from "../components/InstanceName";
import { ErrorNote, PageToolbar } from "../components/Layout";
import { noAnswer, StateLabel, stateWord } from "../components/StateLabel";
import { ClientPicker } from "../components/ClientPicker";
import { CopyButton } from "../components/CopyButton";
import { Instructions, TokenDialog } from "../components/Token";
import { formatTime, useStates } from "../hooks";
import { problemSentence } from "../problem";
import { TOKEN_UNKNOWN, TOKENS_UNKNOWN, tokenCountLine, tokenState } from "../token";

// Home (#460): is it working, what may the assistant see, and how do I connect it. Everything but
// the apps' states comes from MCParr's own data, so the page is there at once and the states fill
// in. Nothing is loaded from outside: the two links at the foot of the sidebar are plain links.

interface HomeProps {
  status: SystemStatus | null;
  statusError: string | null;
  onRefreshStatus: () => void;
}

// A row of "Needs attention": a health message of MCParr's, a state an app is in, or a warning an
// app gives of itself (#450).
interface Concern {
  key: string;
  // "info" is listed after the warnings and counted as none.
  severity: "info" | "warning" | "error";
  app: string;
  check: string;
  message: string;
  fix: { href: string; label: string };
  // The line for the rest of an app's reports: no severity of its own, muted, last of its app.
  more?: boolean;
  // A setup note (#479): no severity, a label of its own, after every error and warning.
  setup?: boolean;
}

const INSTANCES = { href: "#/instances", label: "Instances" };

// The page where each of MCParr's own messages is fixed, from the start of its key.
function fixFor(key: string): { href: string; label: string } {
  if (key === "writes:restored") {
    return { href: "#/settings/changes", label: "Changes" };
  }
  const start = key.split(":")[0] ?? key;
  switch (start) {
    case "binding":
    case "short-credential":
    case "short-unsaved-credential":
      return INSTANCES;
    case "tool":
      return { href: "#/tools", label: "Tools and Masking" };
    case "http":
      return { href: "#/settings/general", label: "General" };
    case "export":
      return { href: "#/settings/logging", label: "Logging" };
    case "user-name-found":
    case "numbered-markers":
    case "numbers-kept":
      return { href: "#/settings/masking", label: "Tools and Masking" };
    default:
      return { href: "#/system/logs", label: "Logs" };
  }
}

// The instance a health message names, where its key does (binding:sonarr-main).
function appOf(key: string): string {
  const [start, rest] = key.split(":");
  return ["binding", "short-credential", "short-unsaved-credential"].includes(start ?? "") &&
    rest !== undefined
    ? rest
    : "MCParr";
}

// The states that need attention for want of a probe's answer; problemSentence() words the rest.
const SENTENCE: Partial<Record<StateRow["state"], string>> = {
  not_confirmed: "Nothing is sent to it until its address is confirmed.",
  late: "MCParr asked and got no answer in time. Refresh asks again.",
};

function sentenceOf(row: StateRow): string | undefined {
  if (row.state === "unreachable" || row.state === "refused" || row.state === "error") {
    return problemSentence(row.state, row.detail);
  }
  const sentence = SENTENCE[row.state];
  if (sentence === undefined || row.detail === null) {
    return sentence;
  }
  return `${sentence} ${row.detail}`;
}

// Each app shows its first few warnings, then one line for the rest, so one noisy app (40 of them)
// does not push everything else off the page. The apps' own texts are shown as text.
const PER_APP = 3;

function appWarnings(warnings: AppWarning[]): Concern[] {
  const byApp = new Map<string, AppWarning[]>();
  for (const warning of warnings) {
    const key = warning.instance ?? "MCParr";
    byApp.set(key, [...(byApp.get(key) ?? []), warning]);
  }
  const found: Concern[] = [];
  for (const [app, list] of byApp) {
    const listed = list.filter((w) => w.check !== "more");
    const shown = listed.slice(0, PER_APP);
    const hidden =
      listed.length -
      shown.length +
      list.reduce((sum, w) => sum + (w.check === "more" ? Number(w.more ?? 0) : 0), 0);
    const fix = app !== "MCParr" ? INSTANCES : { href: "#/system/logs", label: "Logs" };
    shown.forEach((warning, index) => {
      found.push({
        key: `warning:${app}:${index}`,
        severity: warning.severity,
        app,
        check: warning.check,
        message: warning.message,
        fix,
      });
    });
    if (hidden > 0) {
      const see = list.find((w) => w.see !== undefined)?.see;
      found.push({
        key: `warning:${app}:more`,
        severity: "warning",
        more: true,
        app,
        check: "more",
        message: `and ${hidden} more${see !== undefined ? `. The tool ${see} shows all of them.` : "."}`,
        fix,
      });
    }
  }
  return found;
}

const RANK = { error: 0, warning: 1, info: 2 };

// An app's rows stay together: apps with an error first, then those with warnings, then those with
// information alone, by name. Inside an app errors come first and the line for the rest last.
function arranged(found: Concern[]): Concern[] {
  const worst = new Map<string, number>();
  for (const c of found) {
    if (c.more !== true) {
      worst.set(c.app, Math.min(worst.get(c.app) ?? RANK.info, RANK[c.severity]));
    }
  }
  const rank = (c: Concern): number => worst.get(c.app) ?? RANK.info;
  return found.sort(
    (a, b) =>
      rank(a) - rank(b) ||
      a.app.localeCompare(b.app, undefined, { numeric: true, sensitivity: "base" }) ||
      Number(a.more === true) - Number(b.more === true) ||
      RANK[a.severity] - RANK[b.severity],
  );
}

// The setup notes, in the words the server gives them, each with a link to its instance. They are
// no errors and no warnings, so they come after both and are not counted with them.
function setupNotes(setup: SetupNote[]): Concern[] {
  return setup.map((note) => ({
    key: `setup:${note.instance}:${note.tool}`,
    severity: "warning",
    setup: true,
    app: note.instance,
    check: note.tool,
    message: note.message,
    fix: { href: `#/instances?edit=${encodeURIComponent(note.instance)}`, label: "Instance" },
  }));
}

function plural(n: number, one: string, many: string): string {
  return `${n} ${n === 1 ? one : many}`;
}

function concerns(
  status: SystemStatus | null,
  rows: StateRow[],
  warnings: AppWarning[],
  setup: SetupNote[],
): Concern[] {
  const found: Concern[] = [];
  for (const message of status?.health ?? []) {
    found.push({
      key: `health:${message.key}`,
      severity: message.severity,
      app: appOf(message.key),
      check: message.key.split(":")[0] ?? message.key,
      message:
        message.key !== "writes:restored" || message.until === undefined
          ? message.message
          : `${message.message}. The pause ends ${formatTime(message.until)}`,
      fix: fixFor(message.key),
    });
  }
  for (const row of rows) {
    const sentence = sentenceOf(row);
    if (sentence !== undefined) {
      found.push({
        key: `state:${row.instance}`,
        severity: row.state === "not_confirmed" || row.state === "late" ? "warning" : "error",
        app: row.instance,
        // What was asked, as the other rows name it; the sentence says what came of it.
        check:
          row.state === "late" || noAnswer(row.state, row.detail)
            ? "status"
            : stateWord(row.state).toLowerCase(),
        message: sentence,
        fix: INSTANCES,
      });
    }
  }
  found.push(...appWarnings(warnings));
  return [...arranged(found), ...setupNotes(setup)];
}

export function HomePage({ status, statusError, onRefreshStatus }: HomeProps): ReactNode {
  const states = useStates();
  const [data, setData] = useState<HomeData | null>(null);
  const [error, setError] = useState<string | null>(null);
  const attention = useRef<HTMLElement>(null);

  // Only the answer to the newest request counts: a late one from before a token was made must not
  // put "No token is set." back (#569).
  const newest = useRef(0);
  async function load(): Promise<void> {
    newest.current += 1;
    const mine = newest.current;
    try {
      const answer = await loadHome();
      if (mine === newest.current) {
        setData(answer);
        setError(null);
      }
    } catch (caught) {
      if (mine === newest.current) {
        setError(describeError(caught));
      }
    }
  }

  useEffect(() => {
    void load();
  }, []);

  // Home's own data is missing while config.yaml cannot be read, and after a failed request. It is
  // asked for again on the status poll the page already has, as "Needs attention" is, until it
  // comes: no timer of its own, and nothing asked while it is whole (#569).
  const incomplete = data === null ? error !== null : data.mcp === undefined;
  useEffect(() => {
    if (incomplete && status !== null) {
      void load();
    }
    // Only a new status answer asks again.
  }, [status]);

  const rows = useMemo(() => states.answer?.instances ?? [], [states.answer]);
  const warnings = states.answer?.warnings ?? [];
  const setup = states.answer?.setup ?? [];
  const list = concerns(status, rows, warnings, setup);
  // The friendly names by id, from the states and from Home's own data, for every place that names
  // an instance: the attention list, the failures (#468).
  const labels = useMemo(() => {
    // A Map: an instance may be called "constructor" or "__proto__".
    const found = new Map<string, string>(Object.entries(data?.labels ?? {}));
    for (const row of rows) {
      if (row.label !== undefined && row.label !== null) {
        found.set(row.instance, row.label);
      }
    }
    return found;
  }, [data, rows]);
  const appOf = useMemo(() => new Map(rows.map((row) => [row.instance, row.app])), [rows]);
  const asked = states.answer !== null;
  const configured = asked ? rows.length : null;
  const first = asked && rows.length === 0;

  return (
    <>
      <PageToolbar title="Home">
        <button
          type="button"
          disabled={states.busy}
          onClick={() => {
            states.refresh();
            onRefreshStatus();
            void load();
          }}
        >
          <RefreshCw size={16} aria-hidden />
          Refresh
        </button>
      </PageToolbar>
      <ErrorNote message={error ?? statusError ?? states.error} />
      {data?.error !== undefined && (
        <ErrorNote message={`config.yaml cannot be used: ${data.error}`} />
      )}
      <div className="home">
        <div className="home-main">
          {first ? (
            <FirstSteps data={data} />
          ) : (
            <>
              <Figures
                rows={rows}
                asked={asked}
                data={data}
                concerns={list}
                onAttention={() => attention.current?.focus()}
                status={status}
                statusError={statusError}
              />
              {list.length > 0 && <Attention ref={attention} list={list} labels={labels} appOf={appOf} />}
              <AppsTable rows={rows} asked={asked} busy={states.busy} checkedAt={states.answer?.checked_at ?? null} />
            </>
          )}
          {/* A place for the disk space of the apps that report it: filled when their tools exist. */}
          <div className="home-slot" data-slot="disk-space" />
          <Lately data={data} configured={configured} labels={labels} appOf={appOf} />
        </div>
        <div className="home-side">
          <Connect data={data} onMade={() => void load()} />
          <Sees data={data} />
          <System status={status} data={data} />
        </div>
      </div>
    </>
  );
}

// --- the row of figures ----------------------------------------------------------------------

interface Figure {
  id: string;
  label: string;
  value: string;
  line: string;
  attention: boolean;
  href?: string;
  onClick?: (() => void) | undefined;
}

function Figures({
  rows,
  asked,
  data,
  concerns: list,
  onAttention,
  status,
  statusError,
}: {
  rows: StateRow[];
  asked: boolean;
  data: HomeData | null;
  concerns: Concern[];
  onAttention: () => void;
  status: SystemStatus | null;
  statusError: string | null;
}): ReactNode {
  const probed = rows.filter((row) => row.state !== "disabled");
  const answering = probed.filter((row) => row.state === "ok" || row.state === "files");
  const checking = rows.some((row) => row.state === "checking");
  const silent = probed.length - answering.length;
  const late = rows.filter((row) => row.state === "late").length;
  // Nothing is "fine" while it is not known: the warnings of the apps are not all in, or MCParr's
  // own messages (the system status) have not come.
  const waiting = !asked || checking || status === null;
  // What the apps report about themselves, counted in full (not the rows listed), and MCParr's own
  // messages. An app that cannot be reached is in the first tile already, so not here.
  let errors = 0;
  let warnings = 0;
  let unread = 0;
  for (const row of rows) {
    if (row.reports?.read === true) {
      errors += row.reports.errors;
      warnings += row.reports.warnings;
    } else if (row.reports?.read === false) {
      unread += 1;
    }
  }
  for (const c of list) {
    if (c.key.startsWith("health:")) {
      if (c.severity === "error") {
        errors += 1;
      } else if (c.severity === "warning") {
        warnings += 1;
      }
    }
  }
  const reported = errors + warnings;
  const warningParts = [
    ...(errors > 0 ? [plural(errors, "error", "errors")] : []),
    ...(warnings > 0 ? [plural(warnings, "warning", "warnings")] : []),
    ...(unread > 0 ? [`${unread} not fully checked`] : []),
    // An app that did not answer in time has not said what it reports: that is not "nothing".
    ...(late > 0 ? [`not known for ${late}`] : []),
  ];
  const figures: Figure[] = [
    {
      id: "apps",
      label: "Apps that answer",
      value: asked ? `${answering.length} of ${probed.length}` : "…",
      line:
        !asked || checking
          ? "Checking"
          : silent === 0
            ? "All of them"
            : `${silent} ${silent === 1 ? "doesn't" : "don't"} answer`,
      attention: asked && !checking && silent > 0,
      href: "#/instances",
    },
    {
      id: "warnings",
      label: "Warnings",
      value: waiting ? "…" : String(reported),
      line: waiting
        ? status === null && statusError !== null && asked && !checking
          ? "MCParr's own messages could not be read"
          : "Checking"
        : warningParts.length === 0
          ? "Nothing to look at"
          : warningParts.join(", "),
      attention: !waiting && (reported > 0 || unread > 0 || late > 0),
      onClick: list.some((c) => c.setup !== true) ? onAttention : undefined,
    },
    {
      id: "calls",
      label: "Calls in 24 hours",
      value: data === null ? "…" : String(data.activity.calls_24h),
      line:
        data === null
          ? ""
          : data.activity.failed_24h === 0
            ? "None failed"
            : `${data.activity.failed_24h} failed`,
      attention: (data?.activity.failed_24h ?? 0) > 0,
      href: "#/activity",
    },
    {
      id: "tools",
      label: "Tools that are on",
      value: data?.tools === undefined ? "…" : `${data.tools.on} of ${data.tools.total}`,
      line: "What your assistant can use",
      attention: false,
      href: "#/tools",
    },
  ];
  return (
    <ul className="figures" aria-label="Summary">
      {figures.map((figure) => {
        const body = (
          <>
            <span className="figure-label">{figure.label}</span>
            <span className="figure-value">{figure.value}</span>
            <span className="figure-line">{figure.line}</span>
          </>
        );
        const cls = figure.attention ? "figure figure-attention" : "figure";
        return (
          <li key={figure.id}>
            {figure.href !== undefined ? (
              <a className={cls} href={figure.href}>
                {body}
              </a>
            ) : figure.onClick !== undefined ? (
              <button type="button" className={cls} onClick={figure.onClick}>
                {body}
              </button>
            ) : (
              <div className={cls}>{body}</div>
            )}
          </li>
        );
      })}
    </ul>
  );
}

// --- needs attention -------------------------------------------------------------------------

function headingFor(list: Concern[]): string {
  const notes = list.filter((c) => c.setup !== true);
  if (notes.length === 0) {
    return "What is missing";
  }
  return notes.some((c) => c.severity !== "info") ? "Needs attention" : "Good to know";
}

function Attention({
  list,
  labels,
  appOf,
  ref,
}: {
  list: Concern[];
  labels: ReadonlyMap<string, string>;
  appOf: ReadonlyMap<string, string>;
  ref: Ref<HTMLElement>;
}): ReactNode {
  const heading = useId();
  const title = headingFor(list);
  // Where all of it is information, nothing is said to be wrong or in need of a fix.
  const calm = title === "Good to know";
  const column = calm ? "What to know" : "What is wrong";
  return (
    <section className="card attention" aria-labelledby={heading} ref={ref} tabIndex={-1}>
      <h2 id={heading}>{title}</h2>
      <div className="attention-scroll" tabIndex={0} role="group" aria-label={calm ? "The list of what is good to know" : "The list of what needs attention"}>
      <table className="table concerns">
        <thead>
          <tr>
            <th scope="col">Severity</th>
            <th scope="col">App</th>
            <th scope="col">Check</th>
            <th scope="col">{column}</th>
            <th scope="col">
              <span className="visually-hidden">{calm ? "Where to see more" : "Where to fix it"}</span>
            </th>
          </tr>
        </thead>
        <tbody>
          {list.map((c) => (
            <tr key={c.key} className={c.more === true ? "more-row" : c.setup === true ? "setup-row" : undefined}>
              <td data-label="Severity">
                {c.setup === true ? (
                  <span className="level level-setup">Setup</span>
                ) : (
                  c.more !== true && <span className={`level level-${c.severity}`}>{c.severity}</span>
                )}
              </td>
              <td data-label="App">
                <InstanceName
                  id={c.app}
                  label={labels.get(c.app)}
                  app={labels.has(c.app) ? appOf.get(c.app) : undefined}
                />
              </td>
              <td data-label="Check">
                <code>{c.check}</code>
              </td>
              <td className="message" data-label={column}>
                {c.message}
              </td>
              <td className="nowrap">
                <a href={c.fix.href}>
                  {c.fix.label}
                  <ArrowRight size={13} aria-hidden />
                  <span className="visually-hidden">
                    {c.severity === "info" ? " about " : " to fix "}
                    {labels.get(c.app) ?? c.app}
                  </span>
                </a>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      </div>
    </section>
  );
}

// --- the apps ----------------------------------------------------------------------------------

function AppsTable({
  rows,
  asked,
  busy,
  checkedAt,
}: {
  rows: StateRow[];
  asked: boolean;
  busy: boolean;
  checkedAt: number | null;
}): ReactNode {
  const groups = useMemo(() => {
    const by = new Map<string, StateRow[]>();
    for (const row of rows) {
      by.set(row.group, [...(by.get(row.group) ?? []), row]);
    }
    return [...by.entries()]
      .map(([name, members]) => ({
        name,
        rank: members[0]?.group_rank ?? 0,
        members: [...members].sort((a, b) =>
          (a.label ?? a.instance).localeCompare(b.label ?? b.instance, undefined, {
            numeric: true,
            sensitivity: "base",
          }),
        ),
      }))
      .sort((a, b) => a.rank - b.rank);
  }, [rows]);
  const heading = useId();
  return (
    <section className="card" aria-labelledby={heading} aria-busy={busy}>
      <h2 id={heading}>
        Apps
        {checkedAt !== null && (
          <span className="sub">
            checked <Ago time={checkedAt} />
          </span>
        )}
      </h2>
      {!asked && <p className="hint">Asking each app for its state…</p>}
      {asked && (
      <table className="table apps">
        <thead>
          <tr>
            <th scope="col">App</th>
            <th scope="col">Version</th>
            <th scope="col">Answered in</th>
            <th scope="col">State</th>
          </tr>
        </thead>
        {groups.map((group) => (
          <tbody key={group.name}>
            <tr className="group-row">
              <th scope="rowgroup" colSpan={4}>
                {group.name}
              </th>
            </tr>
            {group.members.map((row) => (
              <tr key={row.instance}>
                <th scope="row" data-label="App" className="app-cell">
                  <AppIcon name={row.icon} />
                  <a href="#/instances">
                    <InstanceName
                      id={row.instance}
                      label={row.label}
                      app={
                        row.label || !row.instance.toLowerCase().includes(row.app.toLowerCase())
                          ? row.app
                          : undefined
                      }
                    />
                  </a>
                </th>
                <td data-label="Version">{row.version ?? ""}</td>
                <td data-label="Answered in" className="nowrap">
                  {row.ms !== null ? <span className={row.ms >= 2000 ? "slow" : ""}>{row.ms} ms</span> : ""}
                </td>
                <td data-label="State">
                  <StateLabel state={row.state} detail={row.detail} reports={row.reports} before={row.before} />
                </td>
              </tr>
            ))}
          </tbody>
        ))}
      </table>
      )}
    </section>
  );
}

// --- the first steps, on an install with no app ---------------------------------------------------

function FirstSteps({ data }: { data: HomeData | null }): ReactNode {
  const heading = useId();
  const token = tokenState(data?.mcp?.token_set);
  return (
    <section className="card first-steps" aria-labelledby={heading}>
      <h2 id={heading}>Welcome to MCParr</h2>
      <p>
        MCParr lets your AI assistant read the state of your media stack, and hides your passwords
        and addresses from it. Three steps, then it is working:
      </p>
      <ol className="steps">
        <li>
          <strong>Add an app.</strong> Give MCParr the address of Sonarr, Radarr, qBittorrent or
          any app it reads, and its API key.
          <a className="step-link" href="#/instances">
            <Plus size={14} aria-hidden />
            Add an app
          </a>
        </li>
        <li className={token === "set" ? "done" : ""}>
          <strong>Make a token.</strong>{" "}
          {token === "set"
            ? "A token is set."
            : token === "none"
              ? "Your assistant needs one to reach MCParr over HTTP."
              : "Whether one is set is not known yet."}{" "}
          {token === "unknown" ? "" : "It is on the right."}
        </li>
        <li>
          <strong>Connect your assistant.</strong> Copy the command for it from the right, then ask:
          <em> Is anything in my media stack unhealthy?</em>
        </li>
      </ol>
    </section>
  );
}

// --- lately -------------------------------------------------------------------------------------

function Lately({
  data,
  configured,
  labels,
  appOf,
}: {
  data: HomeData | null;
  configured: number | null;
  labels: ReadonlyMap<string, string>;
  appOf: ReadonlyMap<string, string>;
}): ReactNode {
  const heading = useId();
  const activity = data?.activity;
  return (
    <section className="card" aria-labelledby={heading}>
      <h2 id={heading}>What was it asked lately?</h2>
      {activity === undefined && <p className="hint">Loading…</p>}
      {activity !== undefined && activity.calls_24h === 0 && activity.clients.length === 0 && (
        <p>
          No calls yet.{" "}
          {configured === 0
            ? "Add an app first, then connect your assistant."
            : "When your assistant calls a tool, the calls and the clients are listed here."}
        </p>
      )}
      {activity !== undefined && (activity.calls_24h > 0 || activity.clients.length > 0) && (
        <>
          <p>
            <strong>{activity.calls_24h}</strong> {activity.calls_24h === 1 ? "call" : "calls"} in
            the last 24 hours,{" "}
            <strong className={activity.failed_24h > 0 ? "bad" : ""}>{activity.failed_24h}</strong>{" "}
            failed. <a href="#/activity">All calls</a>
          </p>
          {activity.clients.length > 0 && (
            <p className="hint">
              Clients seen last:{" "}
              {activity.clients.map((client, index) => (
                <span key={client.client}>
                  {index > 0 && ", "}
                  {client.client} (<Ago time={client.last} />)
                </span>
              ))}
            </p>
          )}
          {activity.failures.length > 0 && (
            <table className="table failures">
              <caption className="visually-hidden">Latest failed calls</caption>
              <thead>
                <tr>
                  <th scope="col">When</th>
                  <th scope="col">Tool</th>
                  <th scope="col">Instance</th>
                  <th scope="col">Why</th>
                </tr>
              </thead>
              <tbody>
                {activity.failures.map((failure) => (
                  <tr key={failure.id}>
                    <td data-label="When" className="nowrap">
                      <Ago time={failure.time} />
                    </td>
                    <td data-label="Tool">
                      <code>{failure.tool}</code>
                    </td>
                    <td data-label="Instance">
                      {failure.instance !== null && failure.instance !== undefined && (
                        <InstanceName
                          id={failure.instance}
                          label={labels.get(failure.instance)}
                          app={labels.has(failure.instance) ? appOf.get(failure.instance) : undefined}
                        />
                      )}
                    </td>
                    <td data-label="Why">
                      <span className="outcome outcome-bad">{failure.outcome}</span>
                      {failure.reason !== null && (
                        <span className="reason hint">
                          <span className="visually-hidden">, reason: </span>
                          {failure.reason}
                        </span>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </>
      )}
    </section>
  );
}

// --- what may the assistant see ----------------------------------------------------------------------

function Sees({ data }: { data: HomeData | null }): ReactNode {
  const heading = useId();
  return (
    <section className="card side-card" aria-labelledby={heading}>
      <h2 id={heading}>What may it see?</h2>
      {data?.tools === undefined || data.masking === undefined ? (
        <p className="hint">Loading…</p>
      ) : (
        <>
          <p>
            <a href="#/tools">
              {data.tools.on} of {data.tools.total} tools
            </a>{" "}
            are on.
          </p>
          {data.masking.length === 0 ? (
            <p>
              Every app shows what it shows by default.{" "}
              <a href="#/settings/masking">Tools and Masking</a>
            </p>
          ) : (
            <>
              <p>
                {data.masking.length === 1 ? "One app shows" : `${data.masking.length} apps show`}{" "}
                more than the defaults (<a href="#/settings/masking">Tools and Masking</a>):
              </p>
              <ul className="plain">
                {data.masking.map((app) => (
                  <li key={app.kind}>
                    {app.title} shows {app.shown.join(", ").toLowerCase()}
                  </li>
                ))}
              </ul>
            </>
          )}
        </>
      )}
    </section>
  );
}

// --- system ---------------------------------------------------------------------------------------------

function System({
  status,
  data,
}: {
  status: SystemStatus | null;
  data: HomeData | null;
}): ReactNode {
  const heading = useId();
  const exp = data?.log_export;
  return (
    <section className="card side-card" aria-labelledby={heading}>
      <h2 id={heading}>System</h2>
      {status === null ? (
        <p className="hint">Loading…</p>
      ) : (
        <dl className="about">
          <dt>Version</dt>
          <dd>{status.version}</dd>
          <dt>Running since</dt>
          <dd>
            <Ago time={status.started_at} />
          </dd>
          <dt>Log export</dt>
          <dd>
            {exp === undefined ? (
              ""
            ) : exp.destinations === 0 ? (
              <>
                Not set up. <a href="#/settings/logging">Logging</a>
              </>
            ) : (
              <>
                {exp.enabled} of {exp.destinations} on. <a href="#/settings/logging">Logging</a>
              </>
            )}
          </dd>
          <dt>Data directory</dt>
          <dd>
            <code>{status.data_directory}</code>
          </dd>
          <dt>Platform</dt>
          <dd title={formatTime(status.started_at)}>
            Python {status.python}, {status.platform}
          </dd>
        </dl>
      )}
    </section>
  );
}

// --- connect an assistant ------------------------------------------------------------------------------

function Connect({
  data,
  onMade,
}: {
  data: HomeData | null;
  onMade: () => void;
}): ReactNode {
  const heading = useId();
  const [making, setMaking] = useState(false);
  // The address the browser uses, so it works under a URL base and from another machine.
  const address = new URL("mcp", document.baseURI).href;
  const token = tokenState(data?.mcp?.token_set);
  // Counts only. Undefined while loading or from an older server, null where the token file
  // cannot be read: neither is "none".
  const tokens = data?.mcp?.tokens;
  // The sentence is for the one case it is true in: the server answered that config.yaml cannot
  // be used. While loading, or after a failed request (the error line above says that), nothing.
  const unreadable = data !== null && data.mcp === undefined;
  return (
    <section className="card side-card" aria-labelledby={heading}>
      <h2 id={heading}>
        <Plug size={18} aria-hidden /> Connect an assistant
      </h2>
      <p className="label">Address</p>
      <div className="copy-line">
        <code>{address}</code>
        <CopyButton text={address} label="Copy the address" />
      </div>
      {data?.mcp?.enabled === false && (
        <p className="warn-line" role="status">
          The HTTP transport is off, so this address does not answer yet. Switch it on in{" "}
          <a href="#/settings/general">General</a>.
        </p>
      )}
      {token === "unknown" ? (
        unreadable ? (
          <p className="hint" role="status">
            {TOKEN_UNKNOWN}
          </p>
        ) : null
      ) : tokens === null ? (
        <p className="hint" role="status">
          {TOKENS_UNKNOWN}
        </p>
      ) : (
        <div className="token-row">
          <p>
            {tokens === undefined
              ? token === "set"
                ? "A token is set."
                : "No token is set."
              : tokens.count === 0
                ? "No token is set."
                : tokenCountLine(tokens.count, tokens.expiring, tokens.expired)}{" "}
            <a href="#/settings/access">Manage tokens</a>
          </p>
          <button type="button" onClick={() => setMaking(true)}>
            <KeyRound size={16} aria-hidden />
            Make a token
          </button>
        </div>
      )}
      <ClientPicker address={address} token={null} />
      {data?.instructions !== undefined && <Instructions text={data.instructions} />}
      {making && (
        <TokenDialog
          address={address}
          instructions={data?.instructions}
          onMade={onMade}
          onClose={() => setMaking(false)}
        />
      )}
    </section>
  );
}

import { type ReactNode, useEffect, useId, useRef, useState } from "react";

import { checkLog, describeError, type LogCheckResult } from "../api";
import { parseNames } from "./NameChoices";

// A check of one container's log for the administrator (#480): MCParr reads its recent lines now
// and says how many values of each kind it would hide. Only counts come back from the server, so
// only counts can be shown: never a line, a value or a piece of one. The result lives in this
// state and is gone when the form closes.

type Phase =
  | { state: "idle" }
  | { state: "running"; container: string }
  | { state: "done"; container: string; result: LogCheckResult; at: string }
  | { state: "failed"; container: string; why: string };

const LINES = 500;
// What the server stops at; said while it runs.
const SECONDS = 15;

interface Props {
  instance: string;
  // The option's JSON text, as the form keeps it: the containers ticked now.
  ticked: string;
  // The containers the app has, as the list above read them; null while not known or not readable.
  names: string[] | null;
  // The address in the form is not the saved one: the check reads the saved one.
  addressChanged: boolean;
}

function plural(count: number, one: string, many: string): string {
  return `${count.toLocaleString("en-US")} ${count === 1 ? one : many}`;
}

export function LogCheck({
  instance,
  ticked,
  names,
  addressChanged,
}: Props): ReactNode {
  const [chosen, setChosen] = useState("");
  const [phase, setPhase] = useState<Phase>({ state: "idle" });
  const open = useRef(true);
  const selectId = useId();
  const noteId = useId();
  const ticks = parseNames(ticked) ?? [];

  useEffect(() => {
    open.current = true;
    return () => {
      open.current = false;
    };
  }, []);
  const choices = names ?? [];
  const picked = choices.includes(chosen) ? chosen : (choices[0] ?? "");

  async function run(): Promise<void> {
    const container = picked;
    setPhase({ state: "running", container });
    try {
      const result = await checkLog(instance, container);
      if (open.current) {
        setPhase({
          state: "done",
          container,
          result,
          at: new Date().toLocaleTimeString([], {
            hour: "2-digit",
            minute: "2-digit",
          }),
        });
      }
    } catch (caught) {
      if (open.current) {
        setPhase({ state: "failed", container, why: describeError(caught) });
      }
    }
  }

  const running = phase.state === "running";
  return (
    <section
      className="log-check confirm-address"
      aria-labelledby={`${selectId}-h`}
    >
      <h4 id={`${selectId}-h`}>Check a log</h4>
      <p className="hint" id={noteId}>
        Reads the last {LINES} lines of one container&apos;s log, now, and
        counts what MCParr would hide. No line and no value is shown, saved or
        written to MCParr&apos;s log. The counts are a help, not a promise: a
        value in a form MCParr doesn&apos;t know is not counted. Any container
        works, ticked above or not.
      </p>
      {addressChanged && (
        <p className="hint" role="note">
          The check reads the saved address. Save first to check the new
          host&apos;s containers.
        </p>
      )}
      <div className="name-choices-add">
        <label htmlFor={selectId} className="inline">
          Container{" "}
          <select
            id={selectId}
            value={picked}
            disabled={running}
            onChange={(event) => {
              setChosen(event.target.value);
              setPhase({ state: "idle" });
            }}
          >
            {choices.map((name) => (
              <option key={name} value={name}>
                {name}
              </option>
            ))}
          </select>
        </label>
        <button
          type="button"
          aria-disabled={running || picked === ""}
          aria-describedby={noteId}
          onClick={() => {
            if (!running && picked !== "") {
              void run();
            }
          }}
        >
          {running ? "Checking…" : "Check log"}
        </button>
      </div>
      {picked === "" && (
        <p className="hint" id={`${noteId}-none`} role="note">
          {names === null
            ? "There is no container to pick: the list above has not been read, or can't be."
            : "There is no container to pick: the app lists none."}
        </p>
      )}
      <div role="status" aria-live="polite">
        {phase.state === "running" && (
          <p className="hint">
            Reading the last {LINES} lines of {phase.container}. This takes a
            few seconds, and stops after {SECONDS}.
          </p>
        )}
        {phase.state === "failed" && (
          <p className="test-result test-error">
            The log of {phase.container} can&apos;t be read: {phase.why}.
            Nothing was counted.
          </p>
        )}
        {phase.state === "done" && (
          <Result phase={phase} listed={ticks.includes(phase.container)} />
        )}
      </div>
    </section>
  );
}

function Result({
  phase,
  listed,
}: {
  phase: Extract<Phase, { state: "done" }>;
  listed: boolean;
}): ReactNode {
  const r = phase.result;
  const total =
    r.tracker_links +
    r.links_with_login +
    r.emails +
    r.addresses +
    r.other_values;
  const rows: [string, number][] = [
    ["Tracker links", r.tracker_links],
    ["Links with a login", r.links_with_login],
    ["Email addresses", r.emails],
    ["IP addresses", r.addresses],
    [
      "Other values hidden (keys, tokens, passwords, cookies and the like)",
      r.other_values,
    ],
  ];
  const where = `${plural(r.lines_read, "line", "lines")} of ${phase.container}`;
  return (
    <>
      {r.stopped !== null && (
        <p className="warn-line">
          Checked the newest {r.lines_checked.toLocaleString("en-US")} of{" "}
          {r.lines_available.toLocaleString("en-US")} lines, then{" "}
          {r.stopped === "time"
            ? "the time was up"
            : "the limit on how much it reads was reached"}
          . What is older was not counted.
        </p>
      )}
      {total === 0 ? (
        <p>Found nothing to hide in {where}.</p>
      ) : (
        <p>
          {plural(total, "value", "values")} MCParr would hide in {where}.
        </p>
      )}
      <table className="table">
        <thead>
          <tr>
            <th>What</th>
            <th>Found</th>
          </tr>
        </thead>
        <tbody>
          {rows.map(([label, count]) => (
            <tr key={label}>
              <td>{label}</td>
              <td>{count.toLocaleString("en-US")}</td>
            </tr>
          ))}
        </tbody>
      </table>
      {r.already_hidden > 0 && (
        <p className="hint">
          The log itself already says [REDACTED] in{" "}
          {plural(r.already_hidden, "place", "places")}: the app hid something
          before MCParr saw it. That is not in the table.
        </p>
      )}
      <p className="hint">
        {total === 0
          ? "That is what MCParr's checks found, not proof that the log holds nothing sensitive. "
          : "A count is what MCParr's checks found, not everything the log may hold. "}
        {listed
          ? `An assistant can read ${phase.container}'s log.`
          : `${phase.container} is not ticked above, so an assistant cannot read its log.`}
      </p>
      <p className="hint">
        Checked at {phase.at}. This result is gone when the form closes.
      </p>
    </>
  );
}

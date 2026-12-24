import { RefreshCw } from "lucide-react";
import { type ReactNode, useCallback, useEffect, useRef, useState } from "react";

import { type LogLevel, type LogRecord, systemLogs } from "../api";
import { Ago } from "../components/Ago";
import { ErrorNote, PageToolbar } from "../components/Layout";

const LEVELS: readonly LogLevel[] = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"];

// The class for each level the server sends; anything else is shown plainly (#17).
const LEVEL_CLASSES: ReadonlyMap<string, string> = new Map([
  ["DEBUG", "level-debug"],
  ["INFO", "level-info"],
  ["WARNING", "level-warning"],
  ["ERROR", "level-error"],
  ["CRITICAL", "level-critical"],
]);

function levelClass(level: string): string {
  return LEVEL_CLASSES.get(level) ?? "";
}

export function LogsPage(): ReactNode {
  const [level, setLevel] = useState<LogLevel>("INFO");
  const [records, setRecords] = useState<LogRecord[]>([]);
  const [next, setNext] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  // Only the latest request's answer is shown: an earlier one that is slower (for the level shown
  // before) would otherwise add its records to the new level's (#17).
  const latest = useRef(0);

  const load = useCallback(
    async (before: number | null): Promise<void> => {
      const ticket = ++latest.current;
      try {
        const page = await systemLogs(level, before);
        if (ticket !== latest.current) {
          return;
        }
        setRecords((shown) => (before === null ? page.records : [...shown, ...page.records]));
        setNext(page.next_before);
        setError(null);
      } catch {
        if (ticket === latest.current) {
          setError("the log could not be loaded");
        }
      }
    },
    [level],
  );

  useEffect(() => {
    void load(null);
  }, [load]);

  return (
    <>
      <PageToolbar title="Logs">
        <label className="inline">
          Level
          <select
            name="level"
            value={level}
            onChange={(event) => setLevel(event.target.value as LogLevel)}
          >
            {LEVELS.map((value) => (
              <option key={value} value={value}>
                {value.toLowerCase()} and above
              </option>
            ))}
          </select>
        </label>
        <button type="button" onClick={() => void load(null)}>
          <RefreshCw size={16} aria-hidden />
          Refresh
        </button>
      </PageToolbar>
      <ErrorNote message={error} />
      <section className="card">
        {records.length === 0 && error === null && <p>No log records at this level. MCParr writes its own log here as it runs; lower the level to see more of it.</p>}
        {records.length > 0 && (
          <table className="table logs">
            <thead>
              <tr>
                <th scope="col">Time</th>
                <th scope="col">Level</th>
                <th scope="col">Component</th>
                <th scope="col">Process</th>
                <th scope="col">Message</th>
              </tr>
            </thead>
            <tbody>
              {records.map((record) => (
                <tr key={record.id}>
                  <td className="nowrap"><Ago time={record.time} /></td>
                  <td>
                    <span className={`level ${levelClass(record.level)}`}>
                      {record.level.toLowerCase()}
                    </span>
                  </td>
                  <td>{record.logger}</td>
                  <td>{record.process}</td>
                  <td className="message">{record.message}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
        {next !== null && (
          <button type="button" className="more" onClick={() => void load(next)}>
            Load older records
          </button>
        )}
      </section>
    </>
  );
}

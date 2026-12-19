import { RefreshCw } from "lucide-react";
import { type ReactNode, useCallback, useEffect, useRef, useState } from "react";

import { type LogLevel, type LogRecord, type SystemStatus, systemLogs } from "../api";
import { ErrorNote, PageToolbar } from "../components/Layout";
import { formatTime } from "../hooks";

interface StatusProps {
  status: SystemStatus | null;
  error: string | null;
  onRefresh: () => void;
}

export function StatusPage({ status, error, onRefresh }: StatusProps): ReactNode {
  return (
    <>
      <PageToolbar title="Status">
        <button type="button" onClick={onRefresh}>
          <RefreshCw size={16} aria-hidden />
          Refresh
        </button>
      </PageToolbar>
      <ErrorNote message={error} />
      <section className="card">
        <h2>Health</h2>
        {status !== null && status.health.length === 0 && (
          <p className="ok">No issues with your configuration.</p>
        )}
        {status !== null && status.health.length > 0 && (
          <table className="table">
            <thead>
              <tr>
                <th scope="col">Severity</th>
                <th scope="col">Message</th>
              </tr>
            </thead>
            <tbody>
              {status.health.map((message) => (
                <tr key={message.key}>
                  <td>
                    <span className={`level level-${message.severity}`}>{message.severity}</span>
                  </td>
                  <td>{message.message}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>
      {status !== null && (
        <section className="card">
          <h2>About</h2>
          <dl className="about">
            <dt>Version</dt>
            <dd>{status.version}</dd>
            <dt>Python</dt>
            <dd>{status.python}</dd>
            <dt>Platform</dt>
            <dd>{status.platform}</dd>
            <dt>Data directory</dt>
            <dd>
              <code>{status.data_directory}</code>
            </dd>
            <dt>Started</dt>
            <dd>{formatTime(status.started_at)}</dd>
          </dl>
        </section>
      )}
    </>
  );
}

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
        {records.length === 0 && error === null && <p>No log records at this level.</p>}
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
                  <td className="nowrap">{formatTime(record.time)}</td>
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

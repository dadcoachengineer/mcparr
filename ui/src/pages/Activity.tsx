import { RefreshCw } from "lucide-react";
import { type ReactNode, useCallback, useEffect, useRef, useState } from "react";

import { type ActivityEntry, type ActivityFilter, activity, describeError } from "../api";
import { Ago } from "../components/Ago";
import { InstanceName, instanceText } from "../components/InstanceName";
import { ErrorNote, PageToolbar } from "../components/Layout";
import { MARKER } from "../markers";

// The Activity page (PRD section 7): every tool call, newest first. Results are not kept; the
// arguments are redacted by the server and shown as text.

const FILTERS: readonly [ActivityFilter, string][] = [
  ["tool", "Tool"],
  ["instance", "Instance"],
  ["outcome", "Outcome"],
  ["reason", "Reason"],
  ["token", "Token"],
];

function size(bytes: number): string {
  if (bytes < 1024) {
    return `${bytes} B`;
  }
  const kib = bytes / 1024;
  return kib < 1024 ? `${kib.toFixed(1)} KiB` : `${(kib / 1024).toFixed(1)} MiB`;
}

// How the call came (#324): "stdio", or "http" and the client's address after the trusted
// proxies. Nothing for a call recorded before MCParr kept it.
function Via({ entry }: { entry: ActivityEntry }): ReactNode {
  if (entry.transport === null) {
    return null;
  }
  const text = entry.address === null ? entry.transport : `${entry.transport} ${entry.address}`;
  return <span className="via hint">{text}</span>;
}

// A token's entry in the filter. Two tokens with one label (a name used again, where the token
// file could not be read to say which one is revoked) are told apart by the start of their ids.
function tokenOption(
  id: string,
  ids: readonly string[],
  labels: ReadonlyMap<string, string>,
): string {
  const label = labels.get(id) ?? id;
  const same = ids.filter((other) => (labels.get(other) ?? other) === label).length;
  return same > 1 ? `${label} (${id.slice(0, 4)})` : label;
}

export function ActivityPage(): ReactNode {
  const [filters, setFilters] = useState<Partial<Record<ActivityFilter, string>>>({});
  const [entries, setEntries] = useState<ActivityEntry[]>([]);
  const [values, setValues] = useState<Record<ActivityFilter, string[]>>({
    tool: [],
    instance: [],
    outcome: [],
    reason: [],
    token: [],
  });
  const [labels, setLabels] = useState<ReadonlyMap<string, string>>(new Map());
  // What each token id is called now, or its last name and "(revoked)" (#464).
  const [tokenLabels, setTokenLabels] = useState<ReadonlyMap<string, string>>(new Map());
  const [next, setNext] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  // Only the latest request may change the list: a slower answer to an earlier filter or page is
  // dropped, so rows are never shown under a filter they do not match, nor added twice.
  const latest = useRef(0);

  const load = useCallback(
    async (before: number | null): Promise<void> => {
      const id = ++latest.current;
      setLoading(true);
      if (before === null) {
        setNext(null);
      }
      try {
        const page = await activity(filters, before);
        if (id !== latest.current) {
          return;
        }
        setEntries((shown) => (before === null ? page.entries : [...shown, ...page.entries]));
        setValues(page.values);
        setLabels(new Map(Object.entries(page.labels ?? {})));
        setTokenLabels(new Map(Object.entries(page.token_labels ?? {})));
        setNext(page.next_before);
        setError(null);
      } catch (caught) {
        if (id === latest.current) {
          setError(describeError(caught));
        }
      } finally {
        if (id === latest.current) {
          setLoading(false);
        }
      }
    },
    [filters],
  );

  useEffect(() => {
    void load(null);
  }, [load]);

  return (
    <>
      <PageToolbar title="Activity">
        {FILTERS.map(([name, label]) => (
          <label key={name} className="inline">
            {label}
            <select
              name={name}
              value={filters[name] ?? ""}
              onChange={(event) => {
                setEntries([]);
                setFilters((current) => ({ ...current, [name]: event.target.value }));
              }}
            >
              <option value="">all</option>
              {(values[name] ?? []).map((value) => (
                <option key={value} value={value}>
                  {name === "instance"
                    ? instanceText(value, labels.get(value))
                    : name === "token"
                      ? tokenOption(value, values.token, tokenLabels)
                      : value}
                </option>
              ))}
            </select>
          </label>
        ))}
        <button type="button" onClick={() => void load(null)}>
          <RefreshCw size={16} aria-hidden />
          Refresh
        </button>
      </PageToolbar>
      <ErrorNote message={error} />
      <section className="card">
        {entries.length === 0 && error === null && !loading && (
          <p>
            {Object.keys(filters).some((key) => (filters[key as ActivityFilter] ?? "") !== "")
              ? "No call matches these filters."
              : "No tool calls yet. Every call your assistant makes is listed here, newest first, with its arguments and how it ended. To make the first one, connect an assistant from Home."}
          </p>
        )}
        {entries.length > 0 && (
          <table className="table activity">
            <thead>
              <tr>
                <th scope="col">Time</th>
                <th scope="col">Tool</th>
                <th scope="col">Instance</th>
                <th scope="col">Token</th>
                <th scope="col">Client</th>
                <th scope="col">Arguments</th>
                <th scope="col">Outcome</th>
                <th scope="col">Duration</th>
                <th scope="col">Result</th>
                <th scope="col">Shown</th>
              </tr>
            </thead>
            <tbody>
              {entries.map((entry) => (
                <tr key={entry.id}>
                  <td className="nowrap" data-label="Time"><Ago time={entry.time} /></td>
                  <td data-label="Tool">
                    <code>{entry.tool}</code>
                  </td>
                  <td data-label="Instance">
                    {entry.instance !== null && (
                      <InstanceName id={entry.instance} label={labels.get(entry.instance)} />
                    )}
                  </td>
                  <td data-label="Token">
                    {entry.token ? (
                      <code>{tokenLabels.get(entry.token) ?? entry.token_name ?? entry.token}</code>
                    ) : entry.transport === "stdio" ? (
                      <span className="hint">none (stdio)</span>
                    ) : null}
                  </td>
                  <td data-label="Client">
                    {entry.client}
                    <Via entry={entry} />
                  </td>
                  <td className="message" data-label="Arguments">
                    <code>
                      <Linked text={entry.arguments} />
                    </code>
                  </td>
                  <td data-label="Outcome">
                    <span className={`outcome outcome-${entry.outcome === "ok" ? "ok" : "bad"}`}>
                      {entry.outcome}
                    </span>
                    {entry.reason !== null && (
                      <span className="reason hint">
                        <span className="visually-hidden">, reason: </span>
                        {entry.reason}
                      </span>
                    )}
                  </td>
                  <td className="nowrap" data-label="Duration">
                    {entry.duration_ms} ms
                  </td>
                  <td className="nowrap" data-label="Result">
                    {size(entry.result_bytes)}
                  </td>
                  <td data-label="Shown">
                    {entry.masking_shown
                      ? entry.masking_shown.split(",").map((kind) => (
                          <span
                            key={kind}
                            className="pill pill-warning"
                            title="Shown to the assistant, beyond this service's default"
                          >
                            {kind}
                          </span>
                        ))
                      : null}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
        {next !== null && (
          <button
            type="button"
            className="more"
            disabled={loading}
            onClick={() => void load(next)}
          >
            Load older calls
          </button>
        )}
      </section>
    </>
  );
}

// A numbered marker in a text links to the Lookup page (#333, 4h). Activity masks every kind
// without a number, so this is a marker the assistant itself wrote into an argument.
// The kinds are in markers.ts.

function Linked({ text }: { text: string }): ReactNode {
  const parts: ReactNode[] = [];
  let done = 0;
  for (const match of text.matchAll(MARKER)) {
    parts.push(text.slice(done, match.index));
    parts.push(
      <a key={match.index} href={`#/lookup?m=${encodeURIComponent(match[0])}`}>
        {match[0]}
      </a>,
    );
    done = match.index + match[0].length;
  }
  parts.push(text.slice(done));
  return <>{parts}</>;
}

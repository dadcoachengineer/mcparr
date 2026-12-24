import { ChevronDown, ChevronRight, RefreshCw, Save } from "lucide-react";
import { Fragment, type ReactNode, useCallback, useEffect, useMemo, useState } from "react";

import {
  ApiError,
  describeError,
  dropUnknownOverrides,
  type RequestView,
  type Switch,
  saveTools,
  type ToolList,
  type ToolView,
  tools as loadTools,
} from "../api";
import { ErrorNote, NotAppliedNote, PageToolbar } from "../components/Layout";

// The Tools page (PRD section 7): every tool, the requests it may send (the R1 list its client
// holds, read-only), and a switch per tool, which is the allowlist.

// Each tool either follows the default (null) or has its own override, as config.yaml has it. The
// default moves only the tools that follow it; an override is kept as stored until the
// administrator flips that tool.
type Overrides = Record<string, Switch | null>;

function overridesOf(list: ToolList): Overrides {
  return Object.fromEntries(list.tools.map((tool) => [tool.name, tool.override]));
}

function stored(overrides: Overrides): Record<string, Switch> {
  return Object.fromEntries(
    Object.entries(overrides).filter((entry): entry is [string, Switch] => entry[1] !== null),
  );
}

// Flipping a tool: back to its stored override if that is what it now shows, else following the
// default if that is what it now shows, else its own override.
function flipped(tool: ToolView, on: boolean, defaultSwitch: Switch): Switch | null {
  const chosen: Switch = on ? "enabled" : "disabled";
  if (tool.override === chosen) {
    return chosen;
  }
  return chosen === defaultSwitch ? null : chosen;
}

// The overrides as they would be saved: a tool flipped here whose override now equals the default
// follows the default instead, as flipping it now would make it (#29). A stored override is kept.
function effective(overrides: Overrides, saved: Overrides, defaultSwitch: Switch): Overrides {
  return Object.fromEntries(
    Object.entries(overrides).map(([name, value]) => [
      name,
      value !== saved[name] && value === defaultSwitch ? null : value,
    ]),
  );
}

export function ToolsPage(): ReactNode {
  const [list, setList] = useState<ToolList | null>(null);
  const [defaultSwitch, setDefaultSwitch] = useState<Switch>("enabled");
  const [overrides, setOverrides] = useState<Overrides>({});
  const [open, setOpen] = useState<ReadonlySet<string>>(() => new Set());
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [confirmDrop, setConfirmDrop] = useState(false);
  const [notApplied, setNotApplied] = useState(false);

  const show = useCallback((loaded: ToolList): void => {
    setList(loaded);
    setConfirmDrop(false);
    setDefaultSwitch(loaded.default ?? "enabled");
    setOverrides(overridesOf(loaded));
    setError(loaded.error ?? null);
  }, []);

  const load = useCallback(async (): Promise<void> => {
    setNotApplied(false);
    try {
      show(await loadTools());
    } catch (caught) {
      setError(describeError(caught));
    }
  }, [show]);

  useEffect(() => {
    void load();
  }, [load]);

  const saved = useMemo(() => (list === null ? {} : overridesOf(list)), [list]);
  const shown = useMemo(
    () => effective(overrides, saved, defaultSwitch),
    [overrides, saved, defaultSwitch],
  );

  const dirty = useMemo(
    () =>
      list !== null &&
      (defaultSwitch !== (list.default ?? "enabled") ||
        Object.entries(shown).some(([name, value]) => saved[name] !== value)),
    [list, defaultSwitch, shown, saved],
  );

  async function save(): Promise<void> {
    if (list === null || list.revision === null) {
      return;
    }
    setBusy(true);
    setNotApplied(false);
    try {
      const answer = await saveTools(list.revision, {
        default: defaultSwitch,
        overrides: stored(shown),
      });
      show(answer);
      setNotApplied(answer.applied === false);
    } catch (caught) {
      const message = describeError(caught);
      setError(
        caught instanceof ApiError && caught.status === 409
          ? `${message}. Refresh the page.`
          : message,
      );
    } finally {
      setBusy(false);
    }
  }

  async function drop(names: string[], revision: string): Promise<void> {
    setBusy(true);
    try {
      show(await dropUnknownOverrides(revision, names));
    } catch (caught) {
      const message = describeError(caught);
      setConfirmDrop(false);
      setError(
        caught instanceof ApiError && caught.status === 409
          ? `${message}. Refresh the page.`
          : message,
      );
    } finally {
      setBusy(false);
    }
  }

  const unknown = list?.unknown_overrides ?? [];
  const unknownRevision = list?.config_revision;

  const services = useMemo(() => {
    const groups = new Map<string, ToolView[]>();
    for (const tool of list?.tools ?? []) {
      groups.set(tool.service, [...(groups.get(tool.service) ?? []), tool]);
    }
    return [...groups.entries()];
  }, [list]);

  return (
    <>
      <PageToolbar title="Tools">
        <label className="inline">
          New tools
          {/* While config.yaml cannot be used, its default is not known: show none (#225). */}
          <select
            name="default"
            value={list?.default == null ? "" : defaultSwitch}
            disabled={list?.revision == null || busy}
            onChange={(event) => setDefaultSwitch(event.target.value as Switch)}
          >
            {list?.default == null && <option value="">unknown</option>}
            <option value="enabled">on</option>
            <option value="disabled">off</option>
          </select>
        </label>
        <button
          type="button"
          className="primary"
          disabled={!dirty || busy || list?.revision == null}
          onClick={() => void save()}
        >
          <Save size={16} aria-hidden />
          Save
        </button>
        <button type="button" disabled={busy} onClick={() => void load()}>
          <RefreshCw size={16} aria-hidden />
          Refresh
        </button>
      </PageToolbar>
      <ErrorNote message={error} />
      <NotAppliedNote shown={notApplied} />
      {unknown.length > 0 && unknownRevision !== undefined && (
        <section className="card" aria-label="Unknown tools">
          <p>
            config.yaml switches tools this version of MCParr does not have:{" "}
            {unknown.map((name, index) => (
              <Fragment key={name}>
                {index > 0 && ", "}
                <code>{name}</code>
              </Fragment>
            ))}
            . Removing those switches changes no tool that is served. config.yaml is written again
            without its comments, and the file as it was is kept as config.yaml.bak.
          </p>
          <div className="form-actions">
            {confirmDrop ? (
              <>
                <span className="confirm-text">Remove {unknown.length === 1 ? "it" : "them"}?</span>
                <button
                  type="button"
                  className="danger"
                  disabled={busy}
                  onClick={() => void drop(unknown, unknownRevision)}
                >
                  Yes, remove
                </button>
                <button type="button" disabled={busy} onClick={() => setConfirmDrop(false)}>
                  Keep them
                </button>
              </>
            ) : (
              <button type="button" disabled={busy} onClick={() => setConfirmDrop(true)}>
                Remove the unknown tools' switches
              </button>
            )}
          </div>
        </section>
      )}
      <p className="hint page-hint">
        A tool switched on is offered to assistants while an enabled instance of its service exists.
        The requests listed are the only ones its client can send.
      </p>
      {services.map(([service, group]) => (
        <section key={service} className="card">
          <h2>{service}</h2>
          <table className="table tools">
            <thead>
              <tr>
                <th scope="col">On</th>
                <th scope="col">Tool</th>
                <th scope="col">Description</th>
                <th scope="col">Requests</th>
              </tr>
            </thead>
            <tbody>
              {group.map((tool) => {
                const expanded = open.has(tool.name);
                const override = shown[tool.name] ?? null;
                const on = (override ?? defaultSwitch) === "enabled";
                return (
                  <Fragment key={tool.name}>
                    <tr>
                      <td>
                        <input
                          type="checkbox"
                          aria-label={`Offer ${tool.name}`}
                          checked={on}
                          disabled={list?.revision == null || busy}
                          onChange={(event) => {
                            const value = flipped(tool, event.target.checked, defaultSwitch);
                            setOverrides((current) => ({ ...current, [tool.name]: value }));
                          }}
                        />
                      </td>
                      <td>
                        <code>{tool.name}</code>
                        {override !== null && <span className="pill">own setting</span>}
                        {on && !tool.has_instance && (
                          <span className="pill pill-warning">no enabled instance</span>
                        )}
                      </td>
                      <td>{tool.description}</td>
                      <td>
                        <button
                          type="button"
                          className="link-button"
                          aria-expanded={expanded}
                          onClick={() =>
                            setOpen((current) => {
                              const next = new Set(current);
                              if (!next.delete(tool.name)) {
                                next.add(tool.name);
                              }
                              return next;
                            })
                          }
                        >
                          {expanded ? (
                            <ChevronDown size={14} aria-hidden />
                          ) : (
                            <ChevronRight size={14} aria-hidden />
                          )}
                          {tool.requests.length === 1
                            ? "1 request"
                            : `${tool.requests.length} requests`}
                        </button>
                      </td>
                    </tr>
                    {expanded && (
                      <tr className="detail">
                        <td />
                        <td colSpan={3}>
                          <RequestList requests={tool.requests} />
                        </td>
                      </tr>
                    )}
                  </Fragment>
                );
              })}
            </tbody>
          </table>
        </section>
      ))}
    </>
  );
}

function params(fixed: Record<string, unknown>, free: string[]): string {
  const parts = [
    ...Object.entries(fixed).map(([key, value]) => `${key}=${JSON.stringify(value)}`),
    ...free.map((key) => `${key}=…`),
  ];
  return parts.length === 0 ? "" : parts.join(", ");
}

function query(request: RequestView): string {
  const parts = [
    params(request.fixed_query, request.free_query),
    ...request.auth_query.map((key) => `${key}=(credential)`),
  ].filter((part) => part !== "");
  return parts.join(", ");
}

const BODY_KINDS: Record<RequestView["body"], string> = { none: "", json: "JSON", form: "form" };

function body(request: RequestView): string {
  if (request.body === "none") {
    return "";
  }
  const parts = [
    params(request.fixed_body, request.free_body),
    ...Object.entries(request.fixed_arrays).map(([key, value]) => `${key}=${JSON.stringify(value)}`),
    ...request.empty_arrays.map((key) => `${key}=[]`),
    ...(request.json_body === null ? [] : [JSON.stringify(request.json_body)]),
    ...request.auth_body.map((key) => `${key}=(credential)`),
  ].filter((part) => part !== "");
  const kind = BODY_KINDS[request.body];
  return parts.length === 0 ? kind : `${kind}: ${parts.join(", ")}`;
}

function RequestList({ requests }: { requests: RequestView[] }): ReactNode {
  if (requests.length === 0) {
    return <p className="hint">This tool sends no request.</p>;
  }
  return (
    <table className="table requests">
      <thead>
        <tr>
          <th scope="col">Service</th>
          <th scope="col">Method</th>
          <th scope="col">Path</th>
          <th scope="col">Query</th>
          <th scope="col">Body</th>
        </tr>
      </thead>
      <tbody>
        {requests.map((request) => (
          <tr key={`${request.kind}:${request.name}`}>
            <td>{request.kind}</td>
            <td>
              <code>{request.method}</code>
            </td>
            <td>
              <code>{request.path}</code>
            </td>
            <td>
              <code>{query(request)}</code>
            </td>
            <td>
              <code>{body(request)}</code>
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

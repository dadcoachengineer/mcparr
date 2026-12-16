import { ChevronDown, ChevronRight, RefreshCw, Save } from "lucide-react";
import { Fragment, type ReactNode, useCallback, useEffect, useMemo, useState } from "react";

import {
  ApiError,
  describeError,
  type RequestView,
  type Switch,
  saveTools,
  type ToolList,
  type ToolView,
  tools as loadTools,
} from "../api";
import { ErrorNote, PageToolbar } from "../components/Layout";

// The Tools page (PRD section 7): every tool, the requests it may send (the R1 list its client
// holds, read-only), and a switch per tool, which is the allowlist.

function overridesFor(
  defaultSwitch: Switch,
  switches: Record<string, boolean>,
): Record<string, Switch> {
  const byDefault = defaultSwitch === "enabled";
  return Object.fromEntries(
    Object.entries(switches)
      .filter(([, on]) => on !== byDefault)
      .map(([name, on]): [string, Switch] => [name, on ? "enabled" : "disabled"]),
  );
}

function switchesOf(list: ToolList): Record<string, boolean> {
  return Object.fromEntries(list.tools.map((tool) => [tool.name, tool.enabled]));
}

export function ToolsPage(): ReactNode {
  const [list, setList] = useState<ToolList | null>(null);
  const [defaultSwitch, setDefaultSwitch] = useState<Switch>("enabled");
  const [switches, setSwitches] = useState<Record<string, boolean>>({});
  const [open, setOpen] = useState<ReadonlySet<string>>(() => new Set());
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const show = useCallback((loaded: ToolList): void => {
    setList(loaded);
    setDefaultSwitch(loaded.default ?? "enabled");
    setSwitches(switchesOf(loaded));
    setError(loaded.error ?? null);
  }, []);

  const load = useCallback(async (): Promise<void> => {
    try {
      show(await loadTools());
    } catch (caught) {
      setError(describeError(caught));
    }
  }, [show]);

  useEffect(() => {
    void load();
  }, [load]);

  const dirty = useMemo(() => {
    if (list === null) {
      return false;
    }
    const saved = switchesOf(list);
    return (
      defaultSwitch !== (list.default ?? "enabled") ||
      Object.entries(switches).some(([name, on]) => saved[name] !== on)
    );
  }, [list, defaultSwitch, switches]);

  async function save(): Promise<void> {
    if (list === null || list.revision === null) {
      return;
    }
    setBusy(true);
    try {
      show(
        await saveTools(list.revision, {
          default: defaultSwitch,
          overrides: overridesFor(defaultSwitch, switches),
        }),
      );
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

  // A new default moves every tool that was following it.
  function chooseDefault(next: Switch): void {
    const was = defaultSwitch === "enabled";
    setSwitches((current) =>
      Object.fromEntries(
        Object.entries(current).map(([name, on]) => [name, on === was ? next === "enabled" : on]),
      ),
    );
    setDefaultSwitch(next);
  }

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
          <select
            name="default"
            value={defaultSwitch}
            disabled={list?.revision == null}
            onChange={(event) => chooseDefault(event.target.value as Switch)}
          >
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
        <button type="button" onClick={() => void load()}>
          <RefreshCw size={16} aria-hidden />
          Refresh
        </button>
      </PageToolbar>
      <ErrorNote message={error} />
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
                const on = switches[tool.name] ?? tool.enabled;
                return (
                  <Fragment key={tool.name}>
                    <tr>
                      <td>
                        <input
                          type="checkbox"
                          aria-label={`Offer ${tool.name}`}
                          checked={on}
                          disabled={list?.revision == null}
                          onChange={(event) =>
                            setSwitches((current) => ({
                              ...current,
                              [tool.name]: event.target.checked,
                            }))
                          }
                        />
                      </td>
                      <td>
                        <code>{tool.name}</code>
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
              <code>{params(request.fixed_query, request.free_query)}</code>
            </td>
            <td>
              <code>{params(request.fixed_body, request.free_body)}</code>
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

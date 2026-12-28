import { ChevronDown, ChevronRight, FileText } from "lucide-react";
import { memo, type ReactNode, useState } from "react";

import type { RequestView, Switch, ToolView } from "../api";
import { useAppNames } from "../names";

// The tools half of an app's drawer on the Tools and Masking page (PRD section 7): each tool with
// its switch, what it does, and the exact requests it may send (the R1 list its client holds,
// read-only).

// Each tool either follows the default (null) or has its own override, as config.yaml has it. The
// default moves only the tools that follow it; an override is kept as stored until the
// administrator flips that tool.
export type Overrides = Record<string, Switch | null>;

// Flipping a tool: back to its stored override if that is what it now shows, else following the
// default if that is what it now shows, else its own override.
export function flipped(tool: ToolView, on: boolean, defaultSwitch: Switch): Switch | null {
  const chosen: Switch = on ? "enabled" : "disabled";
  if (tool.override === chosen) {
    return chosen;
  }
  return chosen === defaultSwitch ? null : chosen;
}

// What would be saved for one tool: a tool flipped here whose override now equals the default
// follows the default instead, as flipping it now would make it (#29). A stored override is kept.
export function effective(
  value: Switch | null,
  stored: Switch | null,
  defaultSwitch: Switch,
): Switch | null {
  return value !== stored && value === defaultSwitch ? null : value;
}

export function isOn(value: Switch | null, defaultSwitch: Switch): boolean {
  return (value ?? defaultSwitch) === "enabled";
}

interface PartProps {
  appTitle: string;
  // Whether the masking part of the app follows, for the sentence that points to it.
  maskingBelow: boolean;
  tools: ToolView[];
  // Every tool of the app, whatever a search shows: what the switch for all of them moves.
  total: number;
  // The app's overrides as the page holds them now (unsaved ones included).
  draft: Overrides;
  defaultSwitch: Switch;
  disabled: boolean;
  onTool: (tool: ToolView, on: boolean) => void;
  onAll: (on: boolean) => void;
  allOn: boolean | "mixed";
}

export function ToolSwitch(props: {
  label: string;
  checked: boolean | "mixed";
  disabled: boolean;
  onClick: () => void;
  // What else is said of this switch.
  describedBy?: string | undefined;
}): ReactNode {
  return (
    <button
      type="button"
      role="switch"
      className="switch"
      aria-checked={props.checked}
      aria-label={props.label}
      aria-describedby={props.describedBy}
      disabled={props.disabled}
      onClick={props.onClick}
    >
      <span className="knob" aria-hidden />
    </button>
  );
}

function ToolsPartView(props: PartProps): ReactNode {
  const { appTitle, maskingBelow, tools, total, draft, defaultSwitch, disabled, onTool, onAll, allOn } = props;
  const [expanded, setExpanded] = useState<ReadonlySet<string>>(() => new Set());
  const toggle = (name: string): void =>
    setExpanded((current) => {
      const next = new Set(current);
      if (!next.delete(name)) {
        next.add(name);
      }
      return next;
    });
  return (
    <section className="part" aria-label={`${appTitle} tools`}>
      <div className="part-head">
        <h3>Tools</h3>
        {total > 1 && (
          <span className="all-switch">
            <ToolSwitch
              label={`All tools of ${appTitle}`}
              checked={allOn}
              disabled={disabled}
              onClick={() => onAll(allOn !== true)}
            />
            <span aria-hidden>All tools of this app</span>
          </span>
        )}
      </div>
      {total > 1 && maskingBelow && (
        <p className="hint part-note">
          This switch changes tools only. What {appTitle} shows to the assistant is set below.
        </p>
      )}
      <ul className="tool-list">
        {tools.map((tool) => {
          const open = expanded.has(tool.name);
          const own = draft[tool.name] ?? null;
          const on = isOn(own, defaultSwitch);
          const pinned = own !== null && own === defaultSwitch && tool.override === own;
          return (
            <li key={tool.name} className="tool-row">
              <ToolSwitch
                label={`Offer ${tool.name}`}
                checked={on}
                disabled={disabled}
                onClick={() => onTool(tool, !on)}
              />
              <div className="tool-main">
                <code>{tool.name}</code>
                {pinned && (
                  <span
                    className="pill"
                    title="This tool keeps its own setting when New tools changes."
                  >
                    kept as set
                  </span>
                )}
                {on && !tool.has_instance && (
                  <span className="pill pill-warning">no enabled instance</span>
                )}
                <span className="tool-description">{tool.description}</span>
              </div>
              <div className="tool-requests">
                {tool.reads_file ? (
                  <span className="reads-file">
                    <FileText size={14} aria-hidden />
                    reads a file
                  </span>
                ) : (
                  <button
                    type="button"
                    className="link-button"
                    aria-expanded={open}
                    onClick={() => toggle(tool.name)}
                  >
                    {open ? (
                      <ChevronDown size={14} aria-hidden />
                    ) : (
                      <ChevronRight size={14} aria-hidden />
                    )}
                    {tool.requests.length === 1 ? "1 request" : `${tool.requests.length} requests`}
                  </button>
                )}
              </div>
              {open && (
                <div className="tool-detail">
                  <RequestList requests={tool.requests} />
                </div>
              )}
            </li>
          );
        })}
      </ul>
    </section>
  );
}

export const ToolsPart = memo(ToolsPartView);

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
  const appName = useAppNames();
  if (requests.length === 0) {
    return <p className="hint">This tool sends no request.</p>;
  }
  return (
    <div className="requests-scroll">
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
              <td>{appName(request.kind)}</td>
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
    </div>
  );
}

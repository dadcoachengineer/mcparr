import type { ReactNode } from "react";

// An instance's name for a person (#468). With a friendly name: it first, in the page's own
// color, and in gray beside it (below it where the room is short) the app and the id, which is
// what an assistant passes to a tool ("Radarr · movies-uhd"). Without one: the id alone, as before,
// and the app after it where one is given. Text, never markup.
export function InstanceName({
  id,
  label,
  app,
}: {
  id: string;
  label?: string | null | undefined;
  app?: string | undefined;
}): ReactNode {
  if (label === undefined || label === null || label === "") {
    return (
      <span className="iname">
        {id}
        {app !== undefined && <span className="hint"> {app}</span>}
      </span>
    );
  }
  return (
    <span className="iname iname-friendly">
      <span className="iname-main">{label}</span>
      <small className="iname-sub">{app === undefined ? id : `${app} · ${id}`}</small>
    </span>
  );
}

// The same as one line of plain text, for an option or a label that cannot hold markup.
export function instanceText(id: string, label?: string | null): string {
  return label === undefined || label === null || label === "" ? id : `${label} (${id})`;
}

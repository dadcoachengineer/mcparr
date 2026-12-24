import type { ReactNode } from "react";

// An instance's name for a person (#468): the friendly name first, where there is one, and the
// id small beside it, which is what an assistant passes to a tool. Without a friendly name the
// page shows the id alone. Text, never markup.
export function InstanceName({
  id,
  label,
}: {
  id: string;
  label?: string | null | undefined;
}): ReactNode {
  if (label === undefined || label === null || label === "") {
    return <span className="iname">{id}</span>;
  }
  return (
    <span className="iname">
      {label} <small className="iname-id">{id}</small>
    </span>
  );
}

// The same as one line of plain text, for an option or a label that cannot hold markup.
export function instanceText(id: string, label?: string | null): string {
  return label === undefined || label === null || label === "" ? id : `${label} (${id})`;
}

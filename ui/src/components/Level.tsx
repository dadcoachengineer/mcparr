import { type ReactNode, useId } from "react";

import type { Tier, TierLevel } from "../api";
import { DEFAULT_STAYS, TIER_NAMES, TIERS } from "../token";

// The Level of a token, for the dialog that makes one and the dialog that edits one: the choices
// this version can use, and what the chosen one allows.
export function LevelField({
  value,
  levels,
  held = "read",
  first = false,
  disabled,
  onChange,
}: {
  value: Tier;
  // Empty while the list of tokens has not been read.
  levels: TierLevel[];
  // The level the token has now; a token that is being made has none but read-only.
  held?: Tier;
  // The token named default, which stays read-only.
  first?: boolean;
  disabled: boolean;
  onChange: (level: Tier) => void;
}): ReactNode {
  const hint = useId();
  // Read-only, the token's own level and, but for default, the levels this version can use.
  const offered = TIERS.filter(
    (level) =>
      level === "read" ||
      level === held ||
      (!first && levels.some((known) => known.tier === level)),
  );
  const actions = levels.find((level) => level.tier === value)?.actions ?? [];
  const usable = levels.some((level) => level.actions.length > 0);

  // The level for searches and approvals is listed only where this version has one.
  const search = levels.some((level) => level.tier === "indexer");
  let about = "Can't change anything.";
  if (value !== "read" && search) {
    about =
      TIERS.indexOf(value) < TIERS.indexOf("indexer")
        ? value === "local"
          ? "Can make the changes you've switched on, but not search or approve."
          : "Can't search or approve."
        : "Can make the changes you've switched on, including search and approve.";
  } else if (value !== "read") {
    about =
      actions.length > 0
        ? "Can make the changes you've switched on under Changes."
        : "No change needs this level.";
  }
  if (levels.length > 0 && !usable) {
    const none = "This version of MCParr has no change an assistant can make.";
    about = value === "read" ? `${about} ${none}` : none;
  }

  return (
    <label>
      Level
      <select
        value={value}
        disabled={disabled || offered.length < 2}
        onChange={(event) => onChange(event.target.value as Tier)}
        aria-describedby={hint}
      >
        {offered.map((level) => (
          <option key={level} value={level}>
            {TIER_NAMES[level]}
          </option>
        ))}
      </select>
      <span className="hint" id={hint}>
        {about}
        {usable && first && ` ${DEFAULT_STAYS}`}
      </span>
    </label>
  );
}

// Said before a token is given more than read-only.
export function RaiseWarning(): ReactNode {
  return (
    <p className="warn" role="status">
      For changes the assistant confirms, keep your program asking before it runs a tool.
    </p>
  );
}

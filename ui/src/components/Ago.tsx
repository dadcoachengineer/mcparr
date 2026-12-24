import type { ReactNode } from "react";

import { ago, formatTime } from "../hooks";

// How long ago something was, with the exact time on hover and, for assistive technology, in the
// text (#463). The exact time follows the formats chosen on the UI page.
export function Ago({ time }: { time: number }): ReactNode {
  const exact = formatTime(time);
  return (
    <time dateTime={new Date(time * 1000).toISOString()} title={exact}>
      {ago(time)}
      <span className="visually-hidden"> ({exact})</span>
    </time>
  );
}

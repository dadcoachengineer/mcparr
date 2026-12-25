import {
  CircleCheck,
  CircleQuestionMark,
  CircleX,
  FileText,
  Hourglass,
  PowerOff,
  ShieldAlert,
  TriangleExclamationPoint,
} from "lucide-react";
import type { ReactNode } from "react";

import type { StateName, StateRow } from "../api";
import { ago } from "../hooks";

interface Look {
  word: string;
  icon: ReactNode;
  // ok, bad and warn have a color; the rest are plain.
  tone: "ok" | "bad" | "warn" | "calm";
}

const LOOKS: Readonly<Record<StateName, Look>> = {
  ok: { word: "Working", icon: <CircleCheck size={13} aria-hidden />, tone: "ok" },
  unreachable: { word: "Can't be reached", icon: <CircleX size={13} aria-hidden />, tone: "bad" },
  refused: { word: "Login refused", icon: <CircleX size={13} aria-hidden />, tone: "bad" },
  error: {
    word: "Problem",
    icon: <TriangleExclamationPoint size={13} aria-hidden />,
    tone: "bad",
  },
  not_confirmed: {
    word: "Address not confirmed",
    icon: <ShieldAlert size={13} aria-hidden />,
    tone: "warn",
  },
  disabled: { word: "Switched off", icon: <PowerOff size={13} aria-hidden />, tone: "calm" },
  files: { word: "Reads files", icon: <FileText size={13} aria-hidden />, tone: "calm" },
  late: {
    word: "Didn't answer in time",
    icon: <TriangleExclamationPoint size={13} aria-hidden />,
    tone: "warn",
  },
  checking: { word: "Checking", icon: <Hourglass size={13} aria-hidden />, tone: "calm" },
};

// An app that accepted the connection and never answered is unreachable to the server, with
// "timed out" as its detail. "Can't be reached" says that wrongly (#530).
const TIMED_OUT = "timed out";

export function noAnswer(state: StateName, detail: string | null | undefined): boolean {
  return state === "unreachable" && detail === TIMED_OUT;
}

const NO_ANSWER: Look = {
  word: "Didn't answer in time",
  icon: <TriangleExclamationPoint size={13} aria-hidden />,
  tone: "bad",
};

export function stateWord(state: StateName): string {
  return LOOKS[state].word;
}

// A state is always a word with a color and an icon, never a color alone.
// A working app that reports errors or warnings of its own says how many, as stack_health does.
export function reportsWord(reports: StateRow["reports"] | undefined): string | null {
  if (reports === null || reports === undefined) {
    return null;
  }
  if (!reports.read) {
    return "not fully checked";
  }
  const n = reports.errors + reports.warnings;
  return n === 0 ? null : `${n} ${n === 1 ? "report" : "reports"}`;
}

export function StateLabel({
  state,
  detail,
  reports,
  before,
}: {
  state: StateName;
  detail?: string | null | undefined;
  reports?: StateRow["reports"] | undefined;
  before?: StateRow["before"] | undefined;
}): ReactNode {
  const look = noAnswer(state, detail) ? NO_ANSWER : LOOKS[state] ?? { word: state, icon: <CircleQuestionMark size={13} aria-hidden />, tone: "calm" };
  return (
    <span className={`state state-${look.tone}`}>
      {look.icon}
      <span>
        {look.word}
        {state === "ok" && reportsWord(reports) !== null && (
          <span className="state-reports">, {reportsWord(reports)}</span>
        )}
        {before !== undefined && (state === "checking" || state === "late") && (
          <span className="state-old">
            {" "}
            (was {LOOKS[before.state].word.toLowerCase()}
            {before.at !== null && `, ${ago(before.at)}`})
          </span>
        )}
      </span>
    </span>
  );
}

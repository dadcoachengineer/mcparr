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

import type { StateName } from "../api";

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
  checking: { word: "Checking", icon: <Hourglass size={13} aria-hidden />, tone: "calm" },
};

export function stateWord(state: StateName): string {
  return LOOKS[state].word;
}

// A state is always a word with a color and an icon, never a color alone.
export function StateLabel({ state }: { state: StateName }): ReactNode {
  const look = LOOKS[state] ?? { word: state, icon: <CircleQuestionMark size={13} aria-hidden />, tone: "calm" };
  return (
    <span className={`state state-${look.tone}`}>
      {look.icon}
      {look.word}
    </span>
  );
}

import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from "react";

import { type States, states as loadStates } from "./api";

// --- hash routing: the page itself never changes, so relative asset paths and the URL base hold.

export type Route =
  | "/home"
  | "/activity"
  | "/instances"
  | "/tools"
  | "/lookup"
  | "/journal"
  | "/settings/general"
  | "/settings/access"
  | "/settings/changes"
  | "/settings/logging"
  | "/settings/masking"
  | "/settings/ui"
  | "/system/logs";
// Home is the page after signing in. The address of the old Status page, which Home took in,
// still opens it.
export const DEFAULT_ROUTE: Route = "/home";
const ROUTES: readonly Route[] = [
  "/home",
  "/activity",
  "/instances",
  "/tools",
  "/lookup",
  "/journal",
  "/settings/general",
  "/settings/access",
  "/settings/changes",
  "/settings/logging",
  "/settings/masking",
  "/settings/ui",
  "/system/logs",
];

function readRoute(): Route {
  // A route may carry a query (`#/lookup?m=[REDACTED-IP-3]`), which a page reads for itself.
  const path = window.location.hash.replace(/^#/, "").split("?")[0] ?? "";
  return ROUTES.find((route) => route === path) ?? DEFAULT_ROUTE;
}

function subscribeHash(onChange: () => void): () => void {
  window.addEventListener("hashchange", onChange);
  return () => window.removeEventListener("hashchange", onChange);
}

export function useRoute(): Route {
  return useSyncExternalStore(subscribeHash, readRoute);
}

// --- this browser's storage: blocked (a privacy setting) or full storage throws, even on read.
// A choice still applies to this page; it is only not kept (#17, #31).

export function readStored(key: string): string | null {
  try {
    return window.localStorage.getItem(key);
  } catch {
    return null;
  }
}

export function writeStored(key: string, value: string): void {
  try {
    window.localStorage.setItem(key, value);
  } catch {
    // Not kept: the choice applies to this page only.
  }
}

// --- themes: dark by default, light, or the system's choice; kept in this browser.

export type Theme = "dark" | "light" | "system";
const THEME_KEY = "mcparr.theme";
const darkQuery = (): MediaQueryList => window.matchMedia("(prefers-color-scheme: dark)");

function storedTheme(): Theme {
  const value = readStored(THEME_KEY);
  return value === "light" || value === "system" ? value : "dark";
}

function applyTheme(theme: Theme): void {
  const effective = theme === "system" ? (darkQuery().matches ? "dark" : "light") : theme;
  document.documentElement.dataset["theme"] = effective;
}

export function useTheme(): [Theme, (theme: Theme) => void] {
  const [theme, setTheme] = useState<Theme>(storedTheme);
  useEffect(() => {
    applyTheme(theme);
    if (theme !== "system") {
      return undefined;
    }
    const query = darkQuery();
    const follow = (): void => applyTheme("system");
    query.addEventListener("change", follow);
    return () => query.removeEventListener("change", follow);
  }, [theme]);
  const choose = useCallback((next: Theme) => {
    writeStored(THEME_KEY, next);
    setTheme(next);
  }, []);
  return [theme, choose];
}

// --- dates and times: the browser's own formats by default, or ISO dates and a 24- or 12-hour
// clock, kept in this browser (Settings, UI).

export type DateFormat = "locale" | "iso";
export type TimeFormat = "locale" | "24h" | "12h";
export interface Formats {
  date: DateFormat;
  time: TimeFormat;
}
const FORMATS_KEY = "mcparr.formats";
const DEFAULT_FORMATS: Formats = { date: "locale", time: "locale" };

function storedFormats(): Formats {
  try {
    const value: unknown = JSON.parse(readStored(FORMATS_KEY) ?? "null");
    if (value !== null && typeof value === "object") {
      const { date, time } = value as Record<string, unknown>;
      return {
        date: date === "iso" ? "iso" : "locale",
        time: time === "24h" || time === "12h" ? time : "locale",
      };
    }
  } catch {
    // A value this browser cannot read falls back to the defaults.
  }
  return DEFAULT_FORMATS;
}

let formats: Formats = storedFormats();

// Made once each (#31). With both formats the locale's own, one formatter gives the date and time
// as the locale joins them; the others join them with ", ".
const localeDateTime = new Intl.DateTimeFormat(undefined, {
  dateStyle: "medium",
  timeStyle: "medium",
});
const localeDate = new Intl.DateTimeFormat(undefined, { dateStyle: "medium" });
const TIME_FORMATTERS: Record<TimeFormat, Intl.DateTimeFormat> = {
  locale: new Intl.DateTimeFormat(undefined, { timeStyle: "medium" }),
  "24h": new Intl.DateTimeFormat(undefined, {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hourCycle: "h23",
  }),
  "12h": new Intl.DateTimeFormat(undefined, {
    hour: "numeric",
    minute: "2-digit",
    second: "2-digit",
    hour12: true,
  }),
};

function pad(value: number): string {
  return String(value).padStart(2, "0");
}

export function formatTime(epochSeconds: number, chosen: Formats = formats): string {
  const when = new Date(epochSeconds * 1000);
  if (chosen.date === "locale" && chosen.time === "locale") {
    return localeDateTime.format(when);
  }
  const date =
    chosen.date === "iso"
      ? `${when.getFullYear()}-${pad(when.getMonth() + 1)}-${pad(when.getDate())}`
      : localeDate.format(when);
  const time = TIME_FORMATTERS[chosen.time].format(when);
  return `${date}, ${time}`;
}

// A time of day to the minute, with its date where that is not today: when Allow changes turns off.
export function formatEnd(when: Date, chosen: Formats = formats): string {
  const hourCycle = chosen.time === "24h" ? { hourCycle: "h23" as const } : {};
  const hour12 = chosen.time === "12h" ? { hour12: true } : {};
  const time = new Intl.DateTimeFormat(undefined, {
    hour: chosen.time === "24h" ? "2-digit" : "numeric",
    minute: "2-digit",
    ...hourCycle,
    ...hour12,
  }).format(when);
  if (when.toDateString() === new Date().toDateString()) {
    return `at ${time}`;
  }
  const date =
    chosen.date === "iso"
      ? `${when.getFullYear()}-${pad(when.getMonth() + 1)}-${pad(when.getDate())}`
      : localeDate.format(when);
  return `${date} at ${time}`;
}

// ``formatEnd`` to read after "until": today the time alone, and "tomorrow" for the next day of
// the calendar, which a count of hours does not give.
export function formatUntil(when: Date, chosen: Formats = formats): string {
  const said = formatEnd(when, chosen);
  const time = said.slice(said.lastIndexOf("at ") + 3);
  if (said.startsWith("at ")) {
    return time;
  }
  const tomorrow = new Date();
  tomorrow.setDate(tomorrow.getDate() + 1);
  const next = when.toDateString() === tomorrow.toDateString();
  return next ? `${time} tomorrow` : said.replace(" at ", " ");
}

export function useFormats(): [Formats, (next: Formats) => void] {
  const [current, setCurrent] = useState<Formats>(formats);
  const choose = useCallback((next: Formats) => {
    writeStored(FORMATS_KEY, JSON.stringify(next));
    formats = next;
    setCurrent(next);
  }, []);
  return [current, choose];
}

// --- the instance form: Basic (each credential part a labelled field, stored by MCParr) by
// default, or Advanced (every credential source: environment variables and files too); kept in
// this browser.

export const ADVANCED_KEY = "mcparr.instances.advanced";

export function useAdvanced(): [boolean, (next: boolean) => void] {
  const [advanced, setAdvanced] = useState(
    () => readStored(ADVANCED_KEY) === "true",
  );
  const choose = useCallback((next: boolean) => {
    writeStored(ADVANCED_KEY, String(next));
    setAdvanced(next);
  }, []);
  return [advanced, choose];
}

// --- leaving a page with unsaved changes (#463): the browser asks before the tab or window closes
// or reloads, and a move to another page of the interface asks first too. A move is already done
// when the hash changes, so a refusal puts the old address back before the page has drawn the new
// route, and the unsaved changes stay where they are. The listener is added when this file loads,
// ahead of the router's own, so it runs first (the router would otherwise draw the new page and
// drop the old one with its changes before a refusal could be heard).
interface Guard {
  active: boolean;
  // Which routes are the same page as the guarded one.
  stays: (route: string) => boolean;
  // What is asked before leaving; the page that guards says what would be lost.
  question: string;
}

const NO_GUARD: Guard = { active: false, stays: () => false, question: "" };
let guard: Guard = NO_GUARD;
const LEAVE_QUESTION = "You have unsaved changes. Leave this page and lose them?";
// A link click that was answered "leave" is let through; its hash change is not asked again.
let leaveAllowedUntil = 0;
let knownLength = typeof window === "undefined" ? 0 : window.history.length;

function routeOf(url: string): string {
  return (url.split("#")[1] ?? "").split("?")[0] ?? "";
}

export function hasUnsavedChanges(): boolean {
  return guard.active;
}

// For a move that is not a link to another page of the interface, such as logging out.
export function confirmLeave(): boolean {
  return !guard.active || window.confirm(guard.question);
}

if (typeof window !== "undefined") {
  window.addEventListener("beforeunload", (event) => {
    if (guard.active) {
      event.preventDefault();
    }
  });
  // A click on a link to another page is asked before the address changes, so that a refusal
  // leaves the history as it was and Back goes where it went before.
  document.addEventListener(
    "click",
    (event) => {
      const plain = event.button === 0 && !(event.ctrlKey || event.metaKey || event.shiftKey);
      const link = (event.target as Element | null)?.closest?.('a[href^="#/"]');
      if (!guard.active || !plain || !link) {
        return;
      }
      if (guard.stays(routeOf(link.getAttribute("href") ?? ""))) {
        return;
      }
      if (window.confirm(guard.question)) {
        leaveAllowedUntil = Date.now() + 1000;
      } else {
        event.preventDefault();
        event.stopPropagation();
      }
    },
    true,
  );
  window.addEventListener("hashchange", (event) => {
    const pushed = window.history.length > knownLength;
    knownLength = window.history.length;
    if (!guard.active || guard.stays(routeOf(event.newURL))) {
      return;
    }
    if (Date.now() < leaveAllowedUntil) {
      leaveAllowedUntil = 0;
      return;
    }
    if (window.confirm(guard.question)) {
      return;
    }
    if (pushed) {
      // A new entry came in (an address typed or set): put the old address in it, and step back
      // over it, so the history reads as it did.
      window.history.replaceState(window.history.state, "", event.oldURL);
      window.history.back();
    } else {
      // Back or Forward moved to an entry the page cannot stay away from: a new entry for the
      // page it was on, so that the entry moved to is not overwritten.
      window.history.pushState(window.history.state, "", event.oldURL);
      knownLength = window.history.length;
    }
  });
}

export function useLeaveGuard(
  active: boolean,
  stays: (route: string) => boolean,
  question: string = LEAVE_QUESTION,
): void {
  const staysRef = useRef(stays);
  staysRef.current = stays;
  useEffect(() => {
    guard = { active, stays: (route) => staysRef.current(route), question };
    return () => {
      guard = NO_GUARD;
    };
  }, [active, question]);
}

// --- the state of each instance (#460, #462): one kept answer on the server, so a page asks once
// and again, shortly, while some apps have not answered. Refresh asks anew.

const POLL_MS = 1500;
const MAX_POLLS = 20;

export interface StatesView {
  answer: States | null;
  error: string | null;
  // True from a Refresh until every app has answered.
  busy: boolean;
  refresh: () => void;
}

// The rows of a run still under way. A row that has not answered keeps, as `before`, the last
// result the page had for that app and when it was checked.
export function settled(next: States, before: States | null, giveUp: boolean): States {
  if (next.complete) {
    return next;
  }
  const known = new Map((before?.instances ?? []).map((row) => [row.instance, row]));
  return {
    ...next,
    instances: next.instances.map((row) => {
      if (row.state !== "checking") {
        return row;
      }
      const old = known.get(row.instance);
      const last =
        old === undefined
          ? undefined
          : old.state === "checking" || old.state === "late"
            ? old.before
            : { state: old.state, at: before?.checked_at ?? null };
      const state = giveUp ? "late" : "checking";
      return last === undefined ? { ...row, state } : { ...row, state, before: last };
    }),
  };
}

export function useStates(): StatesView {
  const [answer, setAnswer] = useState<States | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(true);
  const generation = useRef(0);
  const timer = useRef<number | null>(null);

  const ask = useCallback(async (refresh: boolean, polls: number): Promise<void> => {
    const mine = ++generation.current;
    if (timer.current !== null) {
      window.clearTimeout(timer.current);
    }
    setBusy(true);
    try {
      const next = await loadStates(refresh);
      if (mine !== generation.current) {
        return;
      }
      // An app that has not answered this run is never shown as answering: its row says it is
      // being checked (or, after the last try, that it did not answer in time), with what the
      // last run said kept beside it as old.
      const giveUp = !next.complete && polls >= MAX_POLLS;
      setAnswer((before) => settled(next, before, giveUp));
      setError(null);
      if (!next.complete && polls < MAX_POLLS) {
        timer.current = window.setTimeout(() => void ask(false, polls + 1), POLL_MS);
      } else {
        setBusy(false);
      }
    } catch {
      if (mine === generation.current) {
        setError("the states of the apps could not be loaded");
        setBusy(false);
      }
    }
  }, []);

  useEffect(() => {
    void ask(false, 0);
    return () => {
      generation.current += 1;
      if (timer.current !== null) {
        window.clearTimeout(timer.current);
      }
    };
  }, [ask]);

  return { answer, error, busy, refresh: () => void ask(true, 0) };
}

// --- times: how long ago, and the exact time for hover and for assistive technology (#463).

export function ago(epochSeconds: number, now: number = Date.now() / 1000): string {
  const seconds = Math.max(0, Math.round(now - epochSeconds));
  if (seconds < 45) {
    return "just now";
  }
  const units: [number, string][] = [
    [365 * 86400, "year"],
    [30 * 86400, "month"],
    [86400, "day"],
    [3600, "hour"],
    [60, "minute"],
  ];
  for (const [size, name] of units) {
    if (seconds >= size) {
      const count = Math.floor(seconds / size);
      return `${count} ${name}${count === 1 ? "" : "s"} ago`;
    }
  }
  return "just now";
}

import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from "react";

// --- hash routing: the page itself never changes, so relative asset paths and the URL base hold.

export type Route =
  | "/activity"
  | "/instances"
  | "/tools"
  | "/lookup"
  | "/settings/general"
  | "/settings/logging"
  | "/settings/masking"
  | "/settings/ui"
  | "/system/status"
  | "/system/logs";
export const DEFAULT_ROUTE: Route = "/system/status";
const ROUTES: readonly Route[] = [
  "/activity",
  "/instances",
  "/tools",
  "/lookup",
  "/settings/general",
  "/settings/logging",
  "/settings/masking",
  "/settings/ui",
  "/system/status",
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
}

let guard: Guard = { active: false, stays: () => false };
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
  return !guard.active || window.confirm(LEAVE_QUESTION);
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
      if (window.confirm(LEAVE_QUESTION)) {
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
    if (window.confirm(LEAVE_QUESTION)) {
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

export function useLeaveGuard(active: boolean, stays: (route: string) => boolean): void {
  const staysRef = useRef(stays);
  staysRef.current = stays;
  useEffect(() => {
    guard = { active, stays: (route) => staysRef.current(route) };
    return () => {
      guard = { active: false, stays: () => false };
    };
  }, [active]);
}

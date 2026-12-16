import { useCallback, useEffect, useState, useSyncExternalStore } from "react";

// --- hash routing: the page itself never changes, so relative asset paths and the URL base hold.

export type Route = "/activity" | "/instances" | "/tools" | "/system/status" | "/system/logs";
export const DEFAULT_ROUTE: Route = "/system/status";
const ROUTES: readonly Route[] = [
  "/activity",
  "/instances",
  "/tools",
  "/system/status",
  "/system/logs",
];

function readRoute(): Route {
  const path = window.location.hash.replace(/^#/, "");
  return ROUTES.find((route) => route === path) ?? DEFAULT_ROUTE;
}

function subscribeHash(onChange: () => void): () => void {
  window.addEventListener("hashchange", onChange);
  return () => window.removeEventListener("hashchange", onChange);
}

export function useRoute(): Route {
  return useSyncExternalStore(subscribeHash, readRoute);
}

// --- themes: dark by default, light, or the system's choice; kept in this browser.

export type Theme = "dark" | "light" | "system";
const THEME_KEY = "mcparr.theme";
const darkQuery = (): MediaQueryList => window.matchMedia("(prefers-color-scheme: dark)");

function storedTheme(): Theme {
  const value = window.localStorage.getItem(THEME_KEY);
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
    window.localStorage.setItem(THEME_KEY, next);
    setTheme(next);
  }, []);
  return [theme, choose];
}

// --- dates

const dateTime = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "medium" });

export function formatTime(epochSeconds: number): string {
  return dateTime.format(new Date(epochSeconds * 1000));
}

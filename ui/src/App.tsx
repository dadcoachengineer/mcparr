import { type ReactNode, useCallback, useEffect, useRef, useState } from "react";

import {
  ApiError,
  currentSession,
  logout,
  type Session,
  type SystemStatus,
  setupRequired,
  systemStatus,
  whenSaved,
  whenSignedOut,
} from "./api";
import { Layout } from "./components/Layout";
import { confirmLeave, hasUnsavedChanges, useRoute, useTheme } from "./hooks";
import { LoginPage, SetupPage } from "./pages/Auth";
import { ActivityPage } from "./pages/Activity";
import { AccessPage } from "./pages/Access";
import { AppsPage } from "./pages/Apps";
import { ChangesPage } from "./pages/Changes";
import { InstancesPage } from "./pages/Instances";
import { JournalPage } from "./pages/Journal";
import { LoggingSettingsPage } from "./pages/Logging";
import { LookupPage } from "./pages/Lookup";
import { GeneralSettingsPage, UiSettingsPage } from "./pages/Settings";
import { HomePage } from "./pages/Home";
import { LogsPage } from "./pages/System";

type Gate =
  | { kind: "loading" }
  | { kind: "unreachable" }
  | { kind: "setup" }
  | { kind: "login" }
  | { kind: "in"; session: Session };

const STATUS_REFRESH_MS = 30_000;
// How often a page that could not reach MCParr at load tries again, as after a restart.
const RETRY_MS = 10_000;
// While a reading of the status takes this long, it isn't known whether changes are on.
const STATUS_SLOW_MS = 20_000;
// A longer wait is left to the readings: a browser's timer holds some 24 days.
const LONGEST_TIMER_SECONDS = 86_400 * 7;

export function App(): ReactNode {
  const [gate, setGate] = useState<Gate>({ kind: "loading" });
  const [status, setStatus] = useState<SystemStatus | null>(null);
  const [statusError, setStatusError] = useState<string | null>(null);
  // What the line "Changes are on" goes by: from the latest reading alone, null where it can't
  // be told.
  const [changes, setChanges] = useState<SystemStatus["changes"]>(null);
  // The server's version when this page first read it: a later status with another version means
  // MCParr was upgraded while the page stayed open, still running the old interface (#184). The
  // first read comes after login, so an upgrade while the page waits at the login is not noticed.
  const [loadedVersion, setLoadedVersion] = useState<string | null>(null);
  // Set when the session ended while a page held changes that were not saved.
  const [dropped, setDropped] = useState(false);
  const [theme, setTheme] = useTheme();
  const route = useRoute();

  // The readings of the status: how many were asked, and the newest that was answered, failed or
  // was let go at a sign-out. An answer to that one or an older one says nothing any more.
  const asked = useRef(0);
  const settled = useRef(0);
  const signOuts = useRef(0);
  // Whether someone is logged in here: known at once, not only when the page is drawn again.
  const inside = useRef(false);

  const decide = useCallback(async (): Promise<void> => {
    // An answer to a question asked before a sign-out must not log the page back in.
    const before = signOuts.current;
    try {
      const session = await currentSession();
      const gate: Gate =
        session !== null
          ? { kind: "in", session }
          : { kind: (await setupRequired()) ? "setup" : "login" };
      if (before === signOuts.current) {
        inside.current = session !== null;
        setGate(gate);
      }
    } catch {
      if (before !== signOuts.current) {
        return;
      }
      // A failure that is not a 401 (a 503, or no answer during a restart) keeps a logged-in page
      // as it is: the status poll goes on, and Home shows the error (#17).
      setGate((current) => (current.kind === "in" ? current : { kind: "unreachable" }));
    }
  }, []);

  // Health and the version come from each answer, however late, the newest one standing.
  const refreshStatus = useCallback(async (): Promise<void> => {
    const id = ++asked.current;
    const slow = window.setTimeout(() => {
      if (id > settled.current) {
        setChanges(null);
      }
    }, STATUS_SLOW_MS);
    try {
      const next = await systemStatus();
      if (id <= settled.current) {
        return;
      }
      settled.current = id;
      setStatus(next);
      setLoadedVersion((loaded) => loaded ?? next.version);
      setStatusError(null);
      if (id === asked.current) {
        setChanges(next.changes ?? null);
      }
    } catch (caught) {
      if (id <= settled.current) {
        return;
      }
      settled.current = id;
      setChanges(null);
      // A 401 has already gone back to the login; it is no status error to show after it.
      if (caught instanceof ApiError && caught.status === 401) {
        return;
      }
      setStatusError("the status could not be loaded");
      await decide();
    } finally {
      window.clearTimeout(slow);
    }
  }, [decide]);

  // At a sign-out, whichever way: nothing under way counts.
  const forget = useCallback((): void => {
    signOuts.current += 1;
    settled.current = asked.current;
    inside.current = false;
    setStatus(null);
    setChanges(null);
    setGate({ kind: "login" });
  }, []);

  useEffect(() => {
    void decide();
  }, [decide]);

  useEffect(() => {
    whenSignedOut(() => {
      // Only the first refusal finds the page as it was left. Others can follow it, of requests
      // sent before or after, and say nothing new.
      if (!inside.current) {
        return;
      }
      // The session ended under a page with unsaved changes: they go, and the login says so.
      setDropped(hasUnsavedChanges());
      forget();
    });
    return () => whenSignedOut(null);
  }, [forget]);

  useEffect(() => {
    if (gate.kind !== "unreachable") {
      return undefined;
    }
    const timer = window.setInterval(() => void decide(), RETRY_MS);
    return () => window.clearInterval(timer);
  }, [gate.kind, decide]);

  useEffect(() => {
    if (gate.kind !== "in") {
      return undefined;
    }
    void refreshStatus();
    const timer = window.setInterval(() => void refreshStatus(), STATUS_REFRESH_MS);
    // Also when the page is seen again, and after a save here.
    const seen = (): void => {
      if (document.visibilityState === "visible") {
        void refreshStatus();
      }
    };
    document.addEventListener("visibilitychange", seen);
    whenSaved(() => void refreshStatus());
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", seen);
      whenSaved(null);
    };
  }, [gate.kind, refreshStatus]);

  // At the end of the time the line goes, whatever the next reading says.
  useEffect(() => {
    const secondsLeft = changes?.seconds_left ?? null;
    if (secondsLeft === null || secondsLeft > LONGEST_TIMER_SECONDS) {
      return undefined;
    }
    const timer = window.setTimeout(
      () => {
        setChanges(null);
        void refreshStatus();
      },
      (secondsLeft + 1) * 1000,
    );
    return () => window.clearTimeout(timer);
  }, [changes, refreshStatus]);

  const onSession = (session: Session): void => {
    inside.current = true;
    setGate({ kind: "in", session });
  };
  const signedOut = (): void => {
    setDropped(false);
    forget();
  };

  switch (gate.kind) {
    case "loading":
      return null;
    case "unreachable":
      return (
        <div className="auth">
          <p className="error" role="alert">
            MCParr cannot be reached. Trying again every {RETRY_MS / 1000} seconds.
          </p>
          <button type="button" onClick={() => void decide()}>
            Try again
          </button>
        </div>
      );
    case "setup":
      return <SetupPage onSession={onSession} />;
    case "login":
      return (
        <LoginPage
          onSession={onSession}
          notice={
            dropped
              ? "Your session ended, and the changes you had not saved were dropped."
              : null
          }
        />
      );
    case "in":
      return (
        <Layout
          route={route}
          username={gate.session.username}
          healthCount={status?.health.filter((m) => m.severity !== "info").length ?? 0}
          changes={changes}
          updatedTo={
            status !== null && loadedVersion !== null && status.version !== loadedVersion
              ? status.version
              : null
          }
          theme={theme}
          onTheme={setTheme}
          onLogout={() => {
            if (confirmLeave()) {
              void logout().finally(signedOut);
            }
          }}
        >
          {route === "/settings/general" ? (
            <GeneralSettingsPage onLoginChanged={onSession} />
          ) : route === "/settings/access" ? (
            <AccessPage />
          ) : route === "/settings/changes" ? (
            <ChangesPage />
          ) : route === "/journal" ? (
            <JournalPage />
          ) : route === "/settings/logging" ? (
            <LoggingSettingsPage />
          ) : route === "/settings/masking" ? (
            <AppsPage focus="masking" />
          ) : route === "/settings/ui" ? (
            <UiSettingsPage theme={theme} onTheme={setTheme} />
          ) : route === "/activity" ? (
            <ActivityPage />
          ) : route === "/tools" ? (
            <AppsPage />
          ) : route === "/lookup" ? (
            <LookupPage />
          ) : route === "/instances" ? (
            <InstancesPage />
          ) : route === "/system/logs" ? (
            <LogsPage />
          ) : (
            <HomePage
              status={status}
              statusError={statusError}
              onRefreshStatus={() => void refreshStatus()}
            />
          )}
        </Layout>
      );
  }
}

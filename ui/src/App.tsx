import { type ReactNode, useCallback, useEffect, useState } from "react";

import {
  ApiError,
  currentSession,
  logout,
  type Session,
  type SystemStatus,
  setupRequired,
  systemStatus,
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

export function App(): ReactNode {
  const [gate, setGate] = useState<Gate>({ kind: "loading" });
  const [status, setStatus] = useState<SystemStatus | null>(null);
  const [statusError, setStatusError] = useState<string | null>(null);
  // The server's version when this page first read it: a later status with another version means
  // MCParr was upgraded while the page stayed open, still running the old interface (#184). The
  // first read comes after login, so an upgrade while the page waits at the login is not noticed.
  const [loadedVersion, setLoadedVersion] = useState<string | null>(null);
  // Set when the session ended while a page held changes that were not saved.
  const [dropped, setDropped] = useState(false);
  const [theme, setTheme] = useTheme();
  const route = useRoute();

  const decide = useCallback(async (): Promise<void> => {
    try {
      const session = await currentSession();
      if (session !== null) {
        setGate({ kind: "in", session });
      } else {
        setGate({ kind: (await setupRequired()) ? "setup" : "login" });
      }
    } catch {
      // A failure that is not a 401 (a 503, or no answer during a restart) keeps a logged-in page
      // as it is: the status poll goes on, and Home shows the error (#17).
      setGate((current) => (current.kind === "in" ? current : { kind: "unreachable" }));
    }
  }, []);

  const refreshStatus = useCallback(async (): Promise<void> => {
    try {
      const next = await systemStatus();
      setStatus(next);
      setLoadedVersion((loaded) => loaded ?? next.version);
      setStatusError(null);
    } catch (caught) {
      // A 401 has already gone back to the login; it is no status error to show after it.
      if (caught instanceof ApiError && caught.status === 401) {
        return;
      }
      setStatusError("the status could not be loaded");
      await decide();
    }
  }, [decide]);

  useEffect(() => {
    void decide();
  }, [decide]);

  useEffect(() => {
    whenSignedOut(() => {
      // The session ended under a page with unsaved changes: they go, and the login says so.
      setDropped(hasUnsavedChanges());
      setStatus(null);
      setGate({ kind: "login" });
    });
    return () => whenSignedOut(null);
  }, []);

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
    return () => window.clearInterval(timer);
  }, [gate.kind, refreshStatus]);

  const onSession = (session: Session): void => setGate({ kind: "in", session });
  const signedOut = (): void => {
    setDropped(false);
    setStatus(null);
    setGate({ kind: "login" });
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

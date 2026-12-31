import {
  Boxes,
  ExternalLink,
  History,
  House,
  Laptop,
  LogOut,
  Moon,
  NotebookText,
  Palette,
  PencilLine,
  Search,
  ScrollText,
  Send,
  Server,
  KeyRound,
  Settings,
  SlidersHorizontal,
  Sun,
  Wrench,
} from "lucide-react";
import { type ReactNode, useSyncExternalStore } from "react";

import { notAppliedNow, type SystemStatus, watchNotApplied } from "../api";
import { formatUntil, type Route, type Theme } from "../hooks";
import { Brand } from "./Brand";

interface NavItem {
  route: Route;
  label: string;
  icon: ReactNode;
}

const TOP: readonly NavItem[] = [
  { route: "/home", label: "Home", icon: <House size={16} aria-hidden /> },
  { route: "/activity", label: "Activity", icon: <History size={16} aria-hidden /> },
  { route: "/journal", label: "Journal", icon: <NotebookText size={16} aria-hidden /> },
  { route: "/instances", label: "Instances", icon: <Boxes size={16} aria-hidden /> },
  { route: "/tools", label: "Tools and Masking", icon: <Wrench size={16} aria-hidden /> },
  { route: "/lookup", label: "Lookup", icon: <Search size={16} aria-hidden /> },
];

const SETTINGS: readonly NavItem[] = [
  {
    route: "/settings/general",
    label: "General",
    icon: <SlidersHorizontal size={16} aria-hidden />,
  },
  { route: "/settings/access", label: "Access", icon: <KeyRound size={16} aria-hidden /> },
  { route: "/settings/changes", label: "Changes", icon: <PencilLine size={16} aria-hidden /> },
  { route: "/settings/logging", label: "Logging", icon: <Send size={16} aria-hidden /> },
  { route: "/settings/ui", label: "UI", icon: <Palette size={16} aria-hidden /> },
];

const SYSTEM: readonly NavItem[] = [
  { route: "/system/logs", label: "Logs", icon: <ScrollText size={16} aria-hidden /> },
];

// Plain links that open in a new tab: nothing is loaded from there.
const PROJECT_URL = "https://github.com/dadcoachengineer/mcparr";

// The old address of the Masking page leads to the same page as /tools.
function here(item: NavItem, route: Route): boolean {
  return item.route === route || (item.route === "/tools" && route === "/settings/masking");
}

const NEXT_THEME: Record<Theme, Theme> = { dark: "light", light: "system", system: "dark" };
const THEME_ICON: Record<Theme, ReactNode> = {
  dark: <Moon size={18} aria-hidden />,
  light: <Sun size={18} aria-hidden />,
  system: <Laptop size={18} aria-hidden />,
};

interface LayoutProps {
  route: Route;
  username: string;
  healthCount: number;
  changes: SystemStatus["changes"];
  // The server's version when it differs from the one this page loaded with, else null.
  updatedTo: string | null;
  theme: Theme;
  onTheme: (theme: Theme) => void;
  onLogout: () => void;
  children: ReactNode;
}

export function Layout(props: LayoutProps): ReactNode {
  const { route, username, healthCount, changes, updatedTo, theme, onTheme, onLogout, children } = props;
  return (
    <div className="app">
      <header className="header">
        <a className="brand" href="#/home">
          <Brand />
        </a>
        <div className="header-actions">
          <button
            type="button"
            className="icon-button"
            title={`Theme: ${theme} (change)`}
            aria-label={`Theme: ${theme}. Change theme`}
            onClick={() => onTheme(NEXT_THEME[theme])}
          >
            {THEME_ICON[theme]}
          </button>
          <span className="user">{username}</span>
          <button
            type="button"
            className="icon-button"
            title="Log out"
            aria-label="Log out"
            onClick={onLogout}
          >
            <LogOut size={18} aria-hidden />
          </button>
        </div>
      </header>
      <nav className="sidebar" aria-label="Sections">
        <div className="nav-section">
          {TOP.map((item) => (
            <a
              key={item.route}
              href={`#${item.route}`}
              className={here(item, route) ? "nav-link nav-top active" : "nav-link nav-top"}
              aria-current={here(item, route) ? "page" : undefined}
            >
              {item.icon}
              {item.label}
              {item.route === "/home" && healthCount > 0 && (
                <span className="badge" title={`${healthCount} health messages`}>
                  {healthCount}
                  <span className="visually-hidden"> health messages</span>
                </span>
              )}
            </a>
          ))}
        </div>
        <div className="nav-section">
          <span className="nav-heading">
            <Settings size={16} aria-hidden />
            Settings
          </span>
          {SETTINGS.map((item) => (
            <a
              key={item.route}
              href={`#${item.route}`}
              className={item.route === route ? "nav-link active" : "nav-link"}
              aria-current={item.route === route ? "page" : undefined}
            >
              {item.icon}
              {item.label}
            </a>
          ))}
        </div>
        <div className="nav-section">
          <span className="nav-heading">
            <Server size={16} aria-hidden />
            System
          </span>
          {SYSTEM.map((item) => (
            <a
              key={item.route}
              href={`#${item.route}`}
              className={item.route === route ? "nav-link active" : "nav-link"}
              aria-current={item.route === route ? "page" : undefined}
            >
              {item.icon}
              {item.label}
            </a>
          ))}
        </div>
        <div className="nav-foot">
          <a href={PROJECT_URL} target="_blank" rel="noopener noreferrer">
            MCParr on GitHub
            <ExternalLink size={12} aria-hidden />
            <span className="visually-hidden"> (opens in a new tab)</span>
          </a>
          <a href={`${PROJECT_URL}/issues/new/choose`} target="_blank" rel="noopener noreferrer">
            Report a problem
            <ExternalLink size={12} aria-hidden />
            <span className="visually-hidden"> (opens in a new tab)</span>
          </a>
        </div>
      </nav>
      <main className="content">
        {/* Settings, Changes says it at its top. Not a live region: it is read in its place. */}
        {changes !== null && route !== "/settings/changes" && (
          <p className="changes-on">
            <a href="#/settings/changes">
              {changes.until === null
                ? "Changes are on"
                : `Changes are on until ${formatUntil(new Date(changes.until * 1000))}`}
            </a>
          </p>
        )}
        {updatedTo !== null && (
          <div className="update-banner" role="status">
            <span>MCParr was updated to {updatedTo}. Reload to use the new version.</span>
            <button type="button" className="primary" onClick={() => window.location.reload()}>
              Reload
            </button>
          </div>
        )}
        <NotApplied />
        {children}
      </main>
    </div>
  );
}

interface ToolbarProps {
  title: string;
  children?: ReactNode;
}

export function PageToolbar({ title, children }: ToolbarProps): ReactNode {
  return (
    <div className="toolbar">
      <h1>{title}</h1>
      <div className="toolbar-actions">{children}</div>
    </div>
  );
}

// The one note for a save that is written and not yet applied by the server (#408, #530), kept
// by ``request`` for every page: it is in the shell, so a page cannot forget it.
// It speaks of the moment of the save and says what comes next, since a change that was only slow
// is applied by itself later, and the page is not told: so the note is never untrue.
export function NotApplied(): ReactNode {
  const shown = useSyncExternalStore(watchNotApplied, notAppliedNow);
  return shown ? (
    <p className="not-applied" role="status">
      Saved, but it was not applied right away: the old setting held a little longer. MCParr applies
      it by itself, usually within a few seconds. If it can't, the reason is on Home, under Needs
      attention, and the old setting stays.
    </p>
  ) : null;
}

export function ErrorNote({ message }: { message: string | null }): ReactNode {
  return message === null ? null : (
    <p className="error" role="alert">
      {message}
    </p>
  );
}

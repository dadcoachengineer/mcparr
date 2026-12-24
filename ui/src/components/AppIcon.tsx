import {
  Activity,
  ArrowDownToLine,
  BookOpen,
  Bookmark,
  Box,
  BrushCleaning,
  Captions,
  ChartNoAxesCombined,
  CirclePlay,
  Clapperboard,
  Container,
  Film,
  Headphones,
  LayoutGrid,
  Library,
  ListChecks,
  MonitorPlay,
  Music,
  Network,
  Newspaper,
  Radar,
  RadioTower,
  Recycle,
  Repeat,
  Rss,
  ShieldCheck,
  Ticket,
  Tv,
  Waypoints,
  Zap,
} from "lucide-react";
import type { ReactNode } from "react";

// A neutral icon for each app, saying what it does and never showing a brand's logo. The server's
// one list of apps names the icon (web/instances.py, KIND_LABELS); a name this list does not know
// shows a plain box.
const ICONS: Readonly<Record<string, typeof Box>> = {
  tv: Tv,
  film: Film,
  captions: Captions,
  rss: Rss,
  recycle: Recycle,
  "arrow-down-to-line": ArrowDownToLine,
  "list-checks": ListChecks,
  zap: Zap,
  "shield-check": ShieldCheck,
  waypoints: Waypoints,
  "radio-tower": RadioTower,
  "circle-play": CirclePlay,
  "chart-no-axes-combined": ChartNoAxesCombined,
  ticket: Ticket,
  "brush-cleaning": BrushCleaning,
  "layout-grid": LayoutGrid,
  repeat: Repeat,
  "book-open": BookOpen,
  library: Library,
  bookmark: Bookmark,
  headphones: Headphones,
  container: Container,
  activity: Activity,
  network: Network,
  clapperboard: Clapperboard,
  "monitor-play": MonitorPlay,
  radar: Radar,
  music: Music,
  newspaper: Newspaper,
};

export function AppIcon({
  name,
  size = 18,
}: {
  name: string | undefined;
  size?: number;
}): ReactNode {
  const Icon = (name !== undefined ? ICONS[name] : undefined) ?? Box;
  return <Icon className="app-icon" size={size} aria-hidden />;
}

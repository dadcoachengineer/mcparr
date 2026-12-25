// The website's screenshots of MCParr's interface, taken against a real MCParr started on a fresh,
// temporary data directory (screenshots.config.ts). Every instance, state, activity row and
// container shown is fake, routed in the browser; no request leaves 127.0.0.1.
//
// Re-run from ui/ after `npm ci` and `npm run build` (NODE_PATH lets this file find Playwright):
//   NODE_PATH="$PWD/node_modules" npx playwright test --config ../site/scripts/screenshots.config.ts
// The PNGs are written to site/assets/screenshots/.

import { readFileSync } from "node:fs";
import { join } from "node:path";

import { expect, type Page, test } from "@playwright/test";

test.describe.configure({ mode: "serial" });

const dataDir = process.env["MCPARR_SHOTS_DIR"] ?? "";
const OUT = join(__dirname, "..", "assets", "screenshots");
const USER = "admin";
const PASSWORD = "fake-password-0000";

type Json = Record<string, unknown>;

const stored: Json = { source: "stored", set: true };

// A fixed moment, so the pictures do not change with the day they are taken, or its timezone.
const NOW = Date.UTC(2026, 11, 24, 12, 0, 0) / 1000;

// The made-up stack of tests/scenarios: its instance names and what is in it. [kind, name, friendly
// name, address, enabled, credential parts].
type Row = [string, string, string | null, string | null, boolean, string[]];
const STACK: Row[] = [
  ["sonarr", "tv", null, "http://sonarr.example:8989", true, ["api_key"]],
  ["radarr", "hd", "Radarr HD", "http://radarr.example:7878", true, ["api_key"]],
  ["radarr", "uhd", "Radarr 4K", "http://192.0.2.22:7878", false, ["api_key"]],
  ["lidarr", "music", null, "http://lidarr.example:8686", true, ["api_key"]],
  ["bazarr", "subtitles", null, "http://bazarr.example:6767", true, ["api_key"]],
  ["prowlarr", "indexers", null, "http://prowlarr.example:9696", true, ["api_key"]],
  ["autobrr", "announce", null, "http://autobrr.example:7474", true, ["api_key"]],
  ["qbittorrent", "qbit", "qBittorrent", "http://qbittorrent.example:8080", true, ["username", "password"]],
  ["transmission", "trans", null, "http://transmission.example:9091", true, ["username", "password"]],
  ["deluge", "deluge", null, "http://deluge.example:8112", true, ["password"]],
  ["sabnzbd", "usenet", null, "http://sabnzbd.example:8085", true, ["api_key"]],
  ["nzbget", "news", null, "http://nzbget.example:6789", true, ["username", "password"]],
  ["plex", "plex", null, "http://plex.example:32400", true, ["token"]],
  ["jellyfin", "jellyfin", null, "http://jellyfin.example:8096", true, ["api_key"]],
  ["emby", "emby", null, "http://emby.example:8097", true, ["api_key"]],
  ["tautulli", "tautulli", null, "http://tautulli.example:8181", true, ["api_key"]],
  ["tracearr", "tracearr", null, "http://tracearr.example:3000", true, ["api_key"]],
  ["seerr", "seerr", null, "http://seerr.example:5055", true, ["api_key"]],
  ["tdarr", "tdarr", null, "http://tdarr.example:8265", true, ["api_key"]],
  ["kuma", "kuma", "Uptime Kuma", "http://kuma.example:3001", true, ["api_key"]],
  ["docker", "docker", "Docker host", "http://socket-proxy.example:2375", true, []],
];

const KINDS_WITH_INSTANCES = new Set(STACK.map((row) => row[0]));

// What is wrong: qBittorrent does not answer, and Radarr HD reports a warning of its own.
const BROKEN = "qbit";
const WARNING = {
  instance: "hd",
  check: "IndexerStatusCheck",
  severity: "warning",
  message: "Indexers unavailable due to failures: Other Indexer",
};

const LABELS: Record<string, string> = Object.fromEntries(
  STACK.filter((row) => row[2] !== null).map((row) => [row[1], row[2] as string]),
);

interface KindInfo {
  name: string;
  title: string;
  icon: string;
  group: string;
  group_rank: number;
}

// The server's own list of apps (titles, icons, groups), read once after signing in.
let kinds: Record<string, KindInfo> = {};

// The browser knows the page by a name; a request MCParr makes for itself goes to the address.
function loopback(url: string): string {
  return url.replace("//mcparr.example:", "//127.0.0.1:");
}

function instances(): Json[] {
  return STACK.map(([kind, name, friendly, url, enabled, parts]) => ({
    kind,
    app: kinds[kind]?.title ?? kind,
    name,
    friendly_name: friendly,
    label: friendly,
    url,
    enabled,
    credential: Object.fromEntries(parts.map((part) => [part, stored])),
    options:
      kind === "docker" ? { log_containers: ["sonarr", "radarr", "qbittorrent"] } : {},
    confirmed: true,
  }));
}

// Each app's version as that app writes it. Made up, and not the newest ones.
const VERSIONS: Record<string, string> = {
  sonarr: "4.0.9.2244",
  radarr: "5.8.3.8933",
  lidarr: "2.4.3.4248",
  bazarr: "1.4.3",
  prowlarr: "1.21.2.4649",
  autobrr: "v1.45.1",
  qbittorrent: "v5.0.1",
  transmission: "4.0.5 (a6fe2de)",
  deluge: "2.1.1",
  sabnzbd: "4.3.2",
  nzbget: "24.2",
  plex: "1.40.3.8555-fef15d30c",
  jellyfin: "10.9.6",
  emby: "4.8.3.0",
  tautulli: "v2.14.2",
  tracearr: "1.2.0",
  seerr: "2.5.1",
  tdarr: "2.24.01",
  kuma: "1.23.13",
  docker: "26.1.4",
};

function states(): Json {
  const rows = STACK.map(([kind, name, friendly, , enabled]) => {
    const info = kinds[kind];
    const broken = name === BROKEN;
    return {
      instance: name,
      label: friendly,
      kind,
      app: info?.title ?? kind,
      icon: info?.icon ?? "box",
      group: info?.group ?? "Other",
      group_rank: info?.group_rank ?? 5,
      state: !enabled ? "disabled" : broken ? "unreachable" : "ok",
      version: !enabled || broken ? null : (VERSIONS[kind] ?? "1.0.0"),
      detail: null,
      ms: !enabled ? null : broken ? 10_000 : 20 + ((name.length * 37) % 180),
      reports: enabled && !broken ? { read: true, errors: 0, warnings: name === "hd" ? 1 : 0 } : null,
    };
  });
  return {
    complete: true,
    checked_at: NOW - 20,
    instances: rows,
    warnings: [WARNING],
    setup: [],
  };
}

function call(
  id: number,
  ago: number,
  tool: string,
  instanceName: string | null,
  args: Json,
  outcome: string,
  ms: number,
  bytes: number,
  reason: string | null = null,
): Json {
  return {
    id,
    time: NOW - ago,
    client: "example-assistant",
    tool,
    instance: instanceName,
    arguments: JSON.stringify(args, Object.keys(args).sort()),
    outcome,
    duration_ms: ms,
    result_bytes: bytes,
    transport: "http",
    address: null,
    masking_shown: null,
    reason,
  };
}

const ACTIVITY: Json[] = [
  call(14, 40, "stack_health", null, {}, "ok", 412, 3_912),
  call(13, 95, "qbittorrent_torrents", BROKEN, { filter: "stalled", limit: 50 }, "error", 10_004, 0, "unreachable"),
  call(12, 130, "sonarr_queue", "tv", { instance: "tv", limit: 20 }, "ok", 88, 6_204),
  call(11, 210, "radarr_history", "hd", { instance: "hd", limit: 10 }, "ok", 143, 4_455),
  call(10, 260, "stack_find", null, { title: "Copper Tide" }, "ok", 690, 1_288),
  call(9, 400, "tdarr_file", "tdarr", { file_name: "Copper Tide (2025) WEBDL-1080p.mp4" }, "ok", 204, 2_877),
  call(8, 520, "sabnzbd_queue", "usenet", {}, "ok", 57, 941),
  call(7, 610, "seerr_requests", "seerr", { media_type: "movie", limit: 20 }, "ok", 112, 3_030),
  call(6, 900, "tracearr_history", "tracearr", { limit: 20 }, "ok", 139, 2_730),
  call(5, 1_250, "docker_logs", "docker", { container: "qbittorrent", lines: 200 }, "error", 31, 0, "refused"),
  call(4, 1_600, "jellyfin_item", "jellyfin", { item_id: "silent-orchard" }, "ok", 226, 612),
  call(3, 2_400, "sonarr_item", "tv", { title: "Paper Lanterns", episodes: true, season: 2 }, "ok", 175, 7_390),
  call(2, 3_100, "radarr_queue", null, { instance: "radarr-9k" }, "invalid", 3, 0),
  call(1, 3_700, "qbittorrent_categories", "qbit", {}, "ok", 44, 988),
];

const CONTAINERS = [
  { name: "sonarr", media: true, stopped: false },
  { name: "radarr", media: true, stopped: false },
  { name: "qbittorrent", media: true, stopped: true },
  { name: "plex", media: true, stopped: false },
  { name: "jellyfin", media: true, stopped: false },
  { name: "tdarr", media: true, stopped: false },
  { name: "db-1", media: false, stopped: false },
  { name: "reverse-proxy", media: false, stopped: false },
];

async function fakeStack(page: Page): Promise<void> {
  const readKinds = async (): Promise<void> => {
    if (Object.keys(kinds).length > 0) {
      return;
    }
    const answer = (await page.evaluate(async () => (await fetch("api/v1/kinds")).json())) as {
      kinds: KindInfo[];
    };
    kinds = Object.fromEntries(answer.kinds.map((kind) => [kind.name, kind]));
  };
  await page.route(/\/api\/v1\/instances$/, async (route) => {
    await readKinds();
    await route.fulfill({ json: { revision: "r1", instances: instances() } });
  });
  await page.route(/\/api\/v1\/instances\/docker\/choices\/log_containers$/, async (route) => {
    await route.fulfill({ json: { names: CONTAINERS.map((c) => c.name), items: CONTAINERS } });
  });
  await page.route(/\/api\/v1\/states(\?.*)?$/, async (route) => {
    await readKinds();
    await route.fulfill({ json: states() });
  });
  // The real answer, with this stack's calls, clients and counts in place of this machine's.
  await page.route(/\/api\/v1\/home$/, async (route) => {
    const real = (await (await route.fetch({ url: loopback(route.request().url()) })).json()) as Json;
    await route.fulfill({
      json: {
        ...real,
        labels: LABELS,
        mcp: { path: "/mcp", enabled: true, token_set: true, token_tag: "a1b2" },
        tools: { on: 112, total: 114 },
        activity: {
          calls_24h: 38,
          failed_24h: 2,
          clients: [{ client: "example-assistant", last: NOW - 40 }],
          failures: [
            {
              id: 13,
              time: NOW - 95,
              client: "example-assistant",
              tool: "qbittorrent_torrents",
              instance: BROKEN,
              outcome: "error",
              reason: "unreachable",
            },
            {
              id: 5,
              time: NOW - 1_250,
              client: "example-assistant",
              tool: "docker_logs",
              instance: "docker",
              outcome: "error",
              reason: "refused",
            },
          ],
        },
      },
    });
  });
  // The real tools and kinds of value, with an instance for each app this stack has.
  await page.route(/\/api\/v1\/apps$/, async (route) => {
    const real = (await (await route.fetch({ url: loopback(route.request().url()) })).json()) as { apps: Json[] };
    const apps = real.apps.map((app) => {
      const here = KINDS_WITH_INSTANCES.has(app["kind"] as string);
      const count = STACK.filter((row) => row[0] === app["kind"]).length;
      return {
        ...app,
        instances: count,
        tools: (app["tools"] as Json[]).map((tool) => ({ ...tool, has_instance: here })),
      };
    });
    await route.fulfill({ json: { ...real, apps } });
  });
  await page.route(/\/api\/v1\/activity\?/, async (route) => {
    const values = {
      tool: [...new Set(ACTIVITY.map((a) => a["tool"] as string))].sort(),
      instance: [...new Set(ACTIVITY.map((a) => a["instance"]).filter((i) => i !== null))].sort(),
      outcome: ["error", "invalid", "ok"],
      reason: ["refused", "unreachable"],
    };
    await route.fulfill({ json: { entries: ACTIVITY, next_before: null, values, labels: LABELS } });
  });
}

async function open(page: Page, theme: "dark" | "light", hash: string, heading: string): Promise<void> {
  await page.addInitScript((value) => window.localStorage.setItem("mcparr.theme", value), theme);
  await page.clock.setFixedTime(NOW * 1000);
  await fakeStack(page);
  await page.goto("./");
  await page.getByLabel("Username").fill(USER);
  await page.getByLabel("Password", { exact: true }).fill(PASSWORD);
  await page.getByRole("button", { name: "Log in" }).click();
  await page.getByRole("heading", { name: "Home", exact: true }).waitFor();
  if (hash !== "") {
    await page.goto(`./${hash}`);
  }
  await expect(page.getByRole("heading", { name: heading, exact: true })).toBeVisible();
}

async function shoot(page: Page, file: string): Promise<void> {
  await page.mouse.move(0, 0);
  await page.screenshot({ path: join(OUT, file) });
}

test("set up the administrator", async ({ page }) => {
  await page.goto("./");
  const token = readFileSync(join(dataDir, "setup-token"), "utf8").trim();
  await page.getByLabel("Setup token").fill(token);
  await page.getByLabel("Username").fill(USER);
  await page.getByLabel("Password (12 characters or more)").fill(PASSWORD);
  await page.getByLabel("Repeat the password").fill(PASSWORD);
  await page.getByRole("button", { name: "Create administrator" }).click();
  await expect(page.getByRole("heading", { name: "Home", exact: true })).toBeVisible();
});

test("home", async ({ page }) => {
  await open(page, "dark", "", "Home");
  await expect(page.getByRole("region", { name: "Needs attention" })).toBeVisible();
  await expect(page.locator("table.apps").getByText("Working").first()).toBeVisible();
  await shoot(page, "home-dark.png");
});

test("home, light theme", async ({ page }) => {
  await open(page, "light", "", "Home");
  await expect(page.getByRole("region", { name: "Needs attention" })).toBeVisible();
  await expect(page.locator("table.apps").getByText("Working").first()).toBeVisible();
  await shoot(page, "home-light.png");
});

test("instances, with their states and a friendly name", async ({ page }) => {
  await open(page, "dark", "#/instances", "Instances");
  await expect(page.getByText("Radarr HD").first()).toBeVisible();
  await expect(page.getByText("Working").first()).toBeVisible();
  await shoot(page, "instances-dark.png");
});

test("instances, light theme", async ({ page }) => {
  await open(page, "light", "#/instances", "Instances");
  await expect(page.getByText("Radarr HD").first()).toBeVisible();
  await expect(page.getByText("Working").first()).toBeVisible();
  await shoot(page, "instances-light.png");
});

test("the containers whose logs may be read", async ({ page }) => {
  await open(page, "dark", "#/instances", "Instances");
  await page.getByRole("button", { name: /Docker host/ }).first().click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByRole("group", { name: /Containers whose logs may be read/ })).toBeVisible();
  await expect(dialog.getByRole("checkbox", { name: "sonarr" })).toBeChecked();
  await shoot(page, "containers-dark.png");
});

test("tools and masking, with one app's drawer open", async ({ page }) => {
  await open(page, "dark", "#/tools", "Tools and Masking");
  await page.getByPlaceholder("Find an app or a tool").fill("Sonarr");
  const drawer = page.locator("details.drawer").filter({ has: page.locator(".app-name", { hasText: /^Sonarr$/ }) });
  await drawer.locator("summary").click();
  await expect(drawer.getByText("sonarr_queue", { exact: true })).toBeVisible();
  const how = page.locator("details", { hasText: "How this works" }).first();
  if ((await how.getAttribute("open")) !== null) {
    await how.locator("summary").first().click();
  }
  await page.evaluate(() => window.scrollTo(0, 0));
  await shoot(page, "tools-dark.png");
});

test("activity, with the reason a call failed", async ({ page }) => {
  await open(page, "dark", "#/activity", "Activity");
  await expect(page.getByRole("cell", { name: "sonarr_queue" })).toBeVisible();
  await shoot(page, "activity-dark.png");
});

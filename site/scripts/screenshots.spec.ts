// The website's screenshots of MCParr's interface, taken against a real MCParr started on a fresh,
// temporary data directory (screenshots.config.ts). Every instance, activity row, health message
// and log destination shown is fake, routed in the browser; no request leaves 127.0.0.1.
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

const env = (name: string): Json => ({ source: "env", env: name });
const stored: Json = { source: "stored", set: true };

function instance(
  kind: string,
  name: string,
  url: string | null,
  credential: Json,
  extra: Json = {},
): Json {
  return { kind, name, url, enabled: true, credential, options: {}, confirmed: true, ...extra };
}

const INSTANCES: Json[] = [
  instance("sonarr", "sonarr-main", "http://sonarr.example:8989", {
    api_key: env("SONARR_API_KEY"),
  }),
  instance("sonarr", "sonarr-anime", "http://192.0.2.21:8989", { api_key: stored }),
  instance("radarr", "radarr-main", "http://radarr.example:7878", {
    api_key: env("RADARR_API_KEY"),
  }),
  instance(
    "radarr",
    "radarr-4k",
    "http://192.0.2.22:7878",
    { api_key: stored },
    { enabled: false },
  ),
  instance("bazarr", "bazarr", "http://bazarr.example:6767", { api_key: stored }),
  instance("prowlarr", "prowlarr", "http://prowlarr.example:9696", { api_key: stored }),
  instance("autobrr", "autobrr", "http://autobrr.example:7474", { api_key: stored }),
  instance("qbittorrent", "qbittorrent", "http://qbittorrent.example:8080", {
    username: { source: "env", env: "QBT_USER" },
    password: { source: "file", file: "/run/secrets/qbt", format: "raw", key: null },
  }),
  instance("qbitmanage", "qbit-manage", null, {}, {
    options: { log_file: "/logs/qbit_manage/qbit_manage.log" },
  }),
  instance("plex", "plex", "http://plex.example:32400", { token: stored }),
  instance("tautulli", "tautulli", "http://tautulli.example:8181", { api_key: stored }),
  instance("seerr", "seerr", "http://seerr.example:5055", { api_key: stored }, {
    confirmed: false,
  }),
  instance("tdarr", "tdarr", "http://tdarr.example:8265", { api_key: stored }),
  instance("calibreweb", "calibre-web", "http://books.example:8083", {
    username: env("CWA_USER"),
    password: env("CWA_PASSWORD"),
  }),
  instance("docker", "docker", "http://socket-proxy.example:2375", {}),
  instance("kuma", "uptime-kuma", "http://kuma.example:3001", { api_key: stored }),
];

const SERVICES_WITH_INSTANCES = new Set(INSTANCES.map((i) => i["kind"] as string));

// The tool whose requests the Tools screenshot shows open.
const TOOL_SHOWN = "autobrr_filters";

// A fixed moment, so the pictures do not change with the day they are taken, or its timezone.
const NOW = Date.UTC(2026, 11, 18, 23, 50, 0) / 1000;

function call(
  id: number,
  ago: number,
  tool: string,
  instanceName: string | null,
  args: Json,
  outcome: string,
  ms: number,
  bytes: number,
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
  };
}

const ACTIVITY: Json[] = [
  call(14, 40, "stack_health", null, {}, "ok", 412, 3_912),
  call(13, 95, "sonarr_queue", "sonarr-main", { instance: "sonarr-main", limit: 20 }, "ok", 88, 6_204),
  call(12, 130, "qbittorrent_torrents", "qbittorrent", { filter: "stalled", limit: 50 }, "ok", 61, 2_810),
  call(11, 210, "radarr_history", "radarr-main", { event: "downloadFailed", limit: 10 }, "ok", 143, 4_455),
  call(10, 260, "stack_find", null, { title: "Example Show" }, "ok", 690, 1_288),
  call(9, 400, "tdarr_failed", "tdarr", { check: "health_check", limit: 25 }, "ok", 1_204, 9_877),
  call(8, 520, "plex_sessions", "plex", {}, "ok", 57, 941),
  call(7, 610, "seerr_requests", null, { filter: "pending", limit: 20 }, "error", 12, 0),
  call(6, 900, "prowlarr_indexers", "prowlarr", {}, "ok", 39, 1_730),
  call(5, 1_250, "docker_logs", "docker", { container: "sonarr", lines: 200 }, "ok", 311, 18_204),
  call(4, 1_600, "kuma_status", "uptime-kuma", { status: "down" }, "ok", 26, 612),
  call(3, 2_400, "sonarr_missing", "sonarr-anime", { instance: "sonarr-anime", limit: 50 }, "ok", 175, 7_390),
  call(2, 3_100, "radarr_queue", null, { instance: "radarr-9k" }, "invalid", 3, 0),
  call(1, 3_700, "qbittorrent_transfer", "qbittorrent", {}, "ok", 44, 388),
];

const HEALTH: Json[] = [
  {
    key: "binding:seerr",
    severity: "warning",
    message: "instance seerr: its credential is not confirmed for its URL, so nothing is sent to it",
  },
  {
    key: "export:collector",
    severity: "error",
    message: "log export to collector (logs.example port 6514) fails: ConnectionRefusedError; retrying",
  },
];

const DESTINATIONS: Json[] = [
  {
    name: "collector",
    enabled: true,
    host: "logs.example",
    port: null,
    transport: "tls",
    framing: "octet-counting",
    format: "rfc5424",
    message: "json",
    facility: "local0",
    hostname: "mcparr",
    app_log: true,
    activity: true,
    max_bytes: 8192,
    tls_verify: true,
    tls_ca_file: null,
  },
  {
    name: "lan-syslog",
    enabled: false,
    host: "198.51.100.7",
    port: 514,
    transport: "udp",
    framing: "newline",
    format: "rfc3164",
    message: "text",
    facility: "user",
    hostname: null,
    app_log: true,
    activity: false,
    max_bytes: 2048,
    tls_verify: true,
    tls_ca_file: null,
  },
];

async function fakeStack(page: Page): Promise<void> {
  await page.route(/\/api\/v1\/instances$/, async (route) => {
    await route.fulfill({ json: { revision: "r1", instances: INSTANCES } });
  });
  // The real tool list, with each tool marked as served when its service has a fake instance.
  await page.route(/\/api\/v1\/tools$/, async (route) => {
    const real = (await (await route.fetch()).json()) as { tools: Json[] };
    const tools = real.tools.map((tool) => ({
      ...tool,
      has_instance: tool["service"] === "stack" || SERVICES_WITH_INSTANCES.has(tool["service"] as string),
    }));
    await route.fulfill({ json: { ...real, tools } });
  });
  await page.route(/\/api\/v1\/activity\?/, async (route) => {
    const values = {
      tool: [...new Set(ACTIVITY.map((a) => a["tool"] as string))].sort(),
      instance: [...new Set(ACTIVITY.map((a) => a["instance"]).filter((i) => i !== null))].sort(),
      outcome: ["error", "invalid", "ok"],
    };
    await route.fulfill({ json: { entries: ACTIVITY, next_before: null, values } });
  });
  // The real status, with a container's Python, platform, data directory and start time in place
  // of this machine's.
  await page.route(/\/api\/v1\/system\/status$/, async (route) => {
    const real = (await (await route.fetch()).json()) as Json;
    await route.fulfill({
      json: {
        ...real,
        python: "3.13",
        platform: "Linux x86_64",
        data_directory: "/config",
        started_at: NOW - 3 * 86_400 - 4 * 3_600,
        health: HEALTH,
      },
    });
  });
  await page.route(/\/api\/v1\/settings\/logging$/, async (route) => {
    await route.fulfill({
      json: {
        revision: "r1",
        destinations: DESTINATIONS,
        health: [
          {
            destination: "collector",
            severity: "error",
            message: "fails: ConnectionRefusedError; retrying",
          },
        ],
      },
    });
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
  await page.getByRole("heading", { name: "Status" }).waitFor();
  await page.goto(`./${hash}`);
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
  await expect(page.getByRole("heading", { name: "Status" })).toBeVisible();
});

test("instances", async ({ page }) => {
  await open(page, "dark", "#/instances", "Instances");
  await expect(page.getByText("sonarr-main")).toBeVisible();
  await shoot(page, "instances-dark.png");
});

test("instances, light theme", async ({ page }) => {
  await open(page, "light", "#/instances", "Instances");
  await expect(page.getByText("sonarr-main")).toBeVisible();
  await shoot(page, "instances-light.png");
});

test("tools, with one tool's requests open", async ({ page }) => {
  await open(page, "dark", "#/tools", "Tools");
  // The first service's tools, with one tool's request list open.
  const row = page.getByRole("row", { name: new RegExp(TOOL_SHOWN) });
  await row.getByRole("button", { name: /requests?$/ }).click();
  await expect(page.locator("table.requests")).toBeVisible();
  await shoot(page, "tools-dark.png");
});

test("activity", async ({ page }) => {
  await open(page, "dark", "#/activity", "Activity");
  await expect(page.getByRole("cell", { name: "sonarr_queue" })).toBeVisible();
  await shoot(page, "activity-dark.png");
});

test("system status", async ({ page }) => {
  await open(page, "dark", "#/system/status", "Status");
  await expect(page.getByText("ConnectionRefusedError").first()).toBeVisible();
  await shoot(page, "status-dark.png");
});

test("logging settings", async ({ page }) => {
  await open(page, "dark", "#/settings/logging", "Logging");
  await expect(page.getByText("logs.example").first()).toBeVisible();
  await shoot(page, "logging-dark.png");
});

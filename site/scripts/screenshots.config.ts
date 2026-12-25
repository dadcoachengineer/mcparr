import { mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import { defineConfig } from "@playwright/test";

// Takes the website's screenshots of the interface. It starts MCParr as ui/playwright.config.ts
// does, on a fresh data directory under the system's temporary directory and on another port
// (9819), so it can run beside the end-to-end tests. See site/README.md for how to run it.
const PORT = 9819;
const ORIGIN = `http://127.0.0.1:${PORT}`;
// The browser reaches the page by a name, as in a home, so the pictures show an address like a real
// one. Chromium maps the name to 127.0.0.1; the server allows both.
const NAME = "mcparr.example";
const NAMED = `http://${NAME}:${PORT}`;
if (process.env["MCPARR_SHOTS_DIR"] === undefined) {
  const dir = mkdtempSync(join(tmpdir(), "mcparr-shots-"));
  writeFileSync(
    join(dir, "config.yaml"),
    [
      "server:",
      "  bind: 127.0.0.1",
      `  port: ${PORT}`,
      `  allowed_hosts: [127.0.0.1, ${NAME}]`,
      `  allowed_origins: ["${ORIGIN}", "${NAMED}"]`,
      "",
    ].join("\n"),
  );
  process.env["MCPARR_SHOTS_DIR"] = dir;
}
const dataDir = process.env["MCPARR_SHOTS_DIR"];

export default defineConfig({
  testDir: ".",
  testMatch: "screenshots.spec.ts",
  workers: 1,
  fullyParallel: false,
  reporter: "list",
  // ui/test-results is ignored by git; the run's own record goes there.
  outputDir: "../../ui/test-results/screenshots",
  globalTeardown: "./screenshots.teardown.ts",
  use: {
    baseURL: `${NAMED}/`,
    launchOptions: { args: [`--host-resolver-rules=MAP ${NAME} 127.0.0.1`] },
    browserName: "chromium",
    viewport: { width: 1440, height: 900 },
    deviceScaleFactor: 1,
    timezoneId: "UTC",
    locale: "en-US",
  },
  webServer: {
    command: `uv run mcparr --data-dir "${dataDir}"`,
    cwd: "../..",
    url: `${ORIGIN}/`,
    reuseExistingServer: false,
    timeout: 60_000,
    stdout: "ignore",
    stderr: "pipe",
  },
});

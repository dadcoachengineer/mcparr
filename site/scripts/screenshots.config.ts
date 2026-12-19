import { mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import { defineConfig } from "@playwright/test";

// Takes the website's screenshots of the interface. It starts MCParr as ui/playwright.config.ts
// does, on a fresh data directory under the system's temporary directory and on another port
// (9819), so it can run beside the end-to-end tests. See site/README.md for how to run it.
const PORT = 9819;
const ORIGIN = `http://127.0.0.1:${PORT}`;
if (process.env["MCPARR_SHOTS_DIR"] === undefined) {
  const dir = mkdtempSync(join(tmpdir(), "mcparr-shots-"));
  writeFileSync(
    join(dir, "config.yaml"),
    [
      "server:",
      "  bind: 127.0.0.1",
      `  port: ${PORT}`,
      "  allowed_hosts: [127.0.0.1]",
      `  allowed_origins: ["${ORIGIN}"]`,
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
    baseURL: `${ORIGIN}/`,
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

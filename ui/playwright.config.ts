import { mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import { defineConfig } from "@playwright/test";

// End-to-end tests run a real MCParr server (the Python package, with the interface built into it)
// on a fresh data directory. Workers re-read this file, so the directory is chosen once and passed
// on through the environment.
const PORT = 9799;
const ORIGIN = `http://127.0.0.1:${PORT}`;
if (process.env["MCPARR_E2E_DIR"] === undefined) {
  const dir = mkdtempSync(join(tmpdir(), "mcparr-e2e-"));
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
  process.env["MCPARR_E2E_DIR"] = dir;
}
const dataDir = process.env["MCPARR_E2E_DIR"];

export default defineConfig({
  testDir: "e2e",
  workers: 1,
  fullyParallel: false,
  forbidOnly: process.env["CI"] !== undefined,
  reporter: process.env["CI"] !== undefined ? "github" : "list",
  use: { baseURL: `${ORIGIN}/`, trace: "retain-on-failure" },
  // The shell project creates the administrator; the page projects log in as it.
  projects: [
    { name: "shell", testMatch: "shell.spec.ts", use: { browserName: "chromium" } },
    {
      name: "pages",
      testIgnore: "shell.spec.ts",
      dependencies: ["shell"],
      use: { browserName: "chromium" },
    },
  ],
  webServer: {
    command: `uv run mcparr --data-dir "${dataDir}"`,
    cwd: "..",
    url: `${ORIGIN}/`,
    reuseExistingServer: false,
    timeout: 60_000,
    stdout: "ignore",
    stderr: "pipe",
  },
});

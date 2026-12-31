import { readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";

import type { Page } from "@playwright/test";

import { openAll } from "./changes-fixture";
import { PASSWORD } from "./fake-api";
import { expect, test } from "./test";

// Settings, Changes against the real server, with saves. They put rows in the journal, so this
// file is named to run after the ones that expect it empty. The app's address answers nothing.

const config = join(process.env["MCPARR_E2E_DIR"] ?? "", "config.yaml");
let original = "";

test.beforeEach(() => {
  writeFileSync(key, "fake-api-key-0000\n", { mode: 0o600 });
  original = readFileSync(config, "utf8");
  expect(original).not.toContain("instances:");
});
test.afterEach(() => {
  writeFileSync(config, original);
});

// A made-up key in a file of the data folder: the server takes no config that names a credential
// it cannot read.
const key = join(process.env["MCPARR_E2E_DIR"] ?? "", "made-up-sonarr-key");
const SONARR = [
  "instances:",
  "  - name: sonarr",
  "    kind: sonarr",
  "    url: http://127.0.0.1:9",
  "    credential:",
  `      api_key: {file: ${key}}`,
];

const written = (): string => readFileSync(config, "utf8");

// The writes section given, and the page open once the server runs it.
async function setUp(page: Page, writes: string[]): Promise<void> {
  writeFileSync(config, `${original}${[...SONARR, "writes:", ...writes].join("\n")}\n`);
  await page.goto("./");
  await page.getByLabel("Username").fill("admin");
  await page.getByLabel("Password", { exact: true }).fill(PASSWORD);
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page.getByRole("heading", { name: "Home" })).toBeVisible();
  await page.goto("./#/settings/changes");
  await expect(async () => {
    await page.getByRole("button", { name: "Refresh" }).click();
    await expect(page.getByRole("group", { name: /^sonarr/i })).toBeVisible({ timeout: 1000 });
    await expect(page.getByText("not running what config.yaml holds")).toHaveCount(0, {
      timeout: 1000,
    });
  }).toPass();
}

const main = (page: Page) => page.getByRole("switch", { name: "Allow changes" });
const change = (page: Page, title: string) =>
  page.getByRole("switch", { name: `sonarr: ${title}` });
const save = (page: Page) => page.getByRole("button", { name: "Save" });
const onNow = (page: Page) => page.getByRole("region", { name: "On now" }).getByRole("listitem");
const A_SERIES = "Monitor or unmonitor a series";
const EPISODES = "Monitor or unmonitor episodes";

test("a change left on under a kind that is off stays off through saves", async ({ page }) => {
  await setUp(page, [
    "  enabled: true",
    "  instances:",
    "    sonarr:",
    "      local: false",
    "      actions: {sonarr_set_monitored: true}",
  ]);
  await openAll(page);
  await expect(change(page, A_SERIES)).toHaveAttribute("aria-checked", "false");
  await expect(page.getByText("No change is offered.")).toBeVisible();
  // An unrelated save.
  await page.getByLabel("Previews per hour").fill("20");
  await save(page).click();
  await expect(page.getByText("Saved", { exact: true })).toBeVisible();
  expect(written()).toMatch(/local: false\s+actions:\s+sonarr_set_monitored: true/);
  // Another change of the same kind.
  await change(page, EPISODES).click();
  await save(page).click();
  await expect(page.getByText("Saved", { exact: true })).toBeVisible();
  expect(written()).toContain("local: true");
  expect(written()).toContain("sonarr_set_monitored: false");
  expect(written()).toContain("sonarr_set_episodes_monitored: true");
  await expect(change(page, A_SERIES)).toHaveAttribute("aria-checked", "false");
  await expect(async () => {
    await page.getByRole("button", { name: "Refresh" }).click();
    await expect(onNow(page)).toHaveText(["Sonarr: monitor or unmonitor episodes"], {
      timeout: 1000,
    });
  }).toPass();
});

test("on for an hour, then everything off, keeps who confirms and the tags", async ({ page }) => {
  await setUp(page, [
    "  confirmers: {sonarr_set_monitored: model}",
    "  tags: {allowed: [made-up-tag]}",
  ]);
  await openAll(page);
  await main(page).click();
  await change(page, A_SERIES).click();
  const before = Date.now();
  await save(page).click();
  await expect(page.getByText("Saved", { exact: true })).toBeVisible();
  const end = Date.parse(/enabled_until: '?"?([0-9TZ:-]+)/.exec(written())?.[1] ?? "");
  expect(end - before).toBeGreaterThan(3590_000);
  expect(end - before).toBeLessThan(3620_000);
  await expect(page.getByRole("region", { name: "Changes now" })).toContainText("Turns off");
  await page.getByRole("button", { name: "Turn everything off" }).click();
  await expect(page.getByRole("status").filter({ hasText: "Changes are off." })).toBeVisible();
  const after = written();
  expect(after).not.toContain("enabled_until");
  expect(after).toMatch(/^ {2}enabled: false$/m);
  expect(after).toContain("local: false");
  expect(after).toContain("sonarr_set_monitored: false");
  expect(after).toContain("sonarr_set_monitored: model");
  expect(after).toContain("made-up-tag");
  await expect(page.getByText("Off. No change can be made.")).toBeVisible();
});

test("at a real time limit the page turns itself off, and the journal says so", async ({
  page,
}) => {
  const end = `${new Date(Date.now() + 12_000).toISOString().slice(0, 19)}Z`;
  await setUp(page, [
    "  enabled: true",
    `  enabled_until: "${end}"`,
    "  instances:",
    "    sonarr:",
    "      local: true",
    "      actions: {sonarr_set_monitored: true}",
  ]);
  await expect(main(page)).toHaveAttribute("aria-checked", "true");
  // The line on every other page, from what this server really offers, goes at the end by itself.
  await expect(async () => {
    await page.goto("./#/activity");
    await page.goto("./#/home");
    await page.reload();
    await expect(page.locator(".changes-on")).toContainText("Changes are on until", {
      timeout: 1000,
    });
  }).toPass({ timeout: 8000 });
  await expect(page.locator(".changes-on")).toHaveCount(0, { timeout: 20_000 });
  await page.goto("./#/settings/changes");
  await expect(main(page)).toHaveAttribute("aria-checked", "false", { timeout: 20_000 });
  await expect(page.getByText("Turned off at its time limit.")).toBeVisible();
  // The end leaves config.yaml as it is. "Turn everything off" takes the old time away.
  expect(written()).toContain("enabled_until");
  await page.getByRole("button", { name: "Turn everything off" }).click();
  await expect(page.getByRole("status").filter({ hasText: "Changes are off." })).toBeVisible();
  expect(written()).not.toContain("enabled_until");
  await page.goto("./#/journal");
  await expect(async () => {
    await page.reload();
    await expect(page.getByText("Allow changes turned off at its time limit").first()).toBeVisible({
      timeout: 1000,
    });
  }).toPass();
});

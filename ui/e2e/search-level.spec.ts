import type { Page } from "@playwright/test";

import { CHANGES } from "./changes-fixture";
import { logIn, tokenName } from "./fake-api";
import { expect, test } from "./test";

// The token level "Read, write and search". No shipped action needs it, so the levels and the
// page's answer are made up here: what the server offers and says is tested in Python
// (tests/writes/test_search_level.py).

const NAMES = ["Read only", "Read and write", "Read, write and search"];
const CANNOT = "Can't search or approve.";
const NOT_SEARCH = "Can make the changes you've switched on, but not search or approve.";
const CAN = "Can make the changes you've switched on, including search and approve.";
const NO_TOKEN = "No token can search or approve yet. Set one under Access.";
const NO_CHANGE_TOKEN = "No token may make changes yet. Set one under Access.";
const WIDTHS = [
  ["wide", 1280],
  ["phone", 390],
] as const;

// Access with a search among the actions, and one token whose level was written by hand.
async function access(page: Page, held = "external"): Promise<void> {
  await page.route(/\/api\/v1\/settings\/tokens$/, async (route) => {
    if (route.request().method() !== "GET") {
      await route.fallback();
      return;
    }
    const real = await route.fetch();
    const body = (await real.json()) as { tokens: unknown[]; levels: unknown[] };
    body.levels = [
      { tier: "read", actions: [] },
      { tier: "local", actions: ["Monitor or unmonitor a movie"] },
      { tier: "indexer", actions: ["Monitor or unmonitor a movie", "Search for a movie"] },
    ];
    body.tokens = [
      {
        id: "k3m9q2xa", name: "living-room", made: 1_780_000_000, expires: null, last_used: null,
        last_used_known: true, state: "active", last_client: null, last_address: null,
        open_sessions: null, tier: held, tier_fault: false,
      },
    ];
    await route.fulfill({ response: real, json: body });
  });
  await logIn(page);
  await page.getByRole("navigation", { name: "Sections" }).getByRole("link", { name: "Access" }).click();
  await expect(page.getByRole("heading", { name: "Access" })).toBeVisible();
}

const fits = (page: Page): Promise<boolean> =>
  page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth);

for (const [size, width] of WIDTHS) {
  test(`the levels and what each allows, ${size}`, async ({ page }) => {
    await page.setViewportSize({ width, height: 800 });
    await access(page, "read");
    await page.getByRole("button", { name: "Make a token" }).first().click();
    const dialog = page.getByRole("dialog");
    await dialog.getByLabel("Name").fill(tokenName("search"));
    const level = dialog.getByRole("combobox", { name: /^Level/ });
    await expect(level.locator("option")).toHaveText(NAMES);
    await level.selectOption("local");
    await expect(level).toHaveAccessibleDescription(NOT_SEARCH);
    await level.selectOption("indexer");
    await expect(level).toHaveAccessibleDescription(CAN);
    expect(await fits(page)).toBe(true);
    const shot = process.env["MCPARR_SHOT"];
    if (shot !== undefined) {
      await level.scrollIntoViewIfNeeded();
      await page.screenshot({ path: `${shot}-${size}.png` });
    }
  });

  test(`a level set by hand is shown and kept, ${size}`, async ({ page }) => {
    await page.setViewportSize({ width, height: 800 });
    await access(page);
    await page.getByRole("button", { name: "Edit living-room" }).click();
    const dialog = page.getByRole("dialog");
    const level = dialog.getByRole("combobox", { name: /^Level/ });
    await expect(level).toHaveValue("external");
    await expect(level).toHaveAccessibleDescription(CANNOT);
    await expect(level.locator("option")).toHaveText([
      "Read only",
      "Read and write",
      "External changes",
      "Read, write and search",
    ]);
    await expect(dialog.getByRole("button", { name: "Save" })).toBeDisabled();
    expect(await fits(page)).toBe(true);
  });

  test(`the Changes page says when no token can search, ${size}`, async ({ page }) => {
    await page.setViewportSize({ width, height: 800 });
    const state = { now: { ...CHANGES, tokens_allowed: 1, search_token_missing: true } };
    await page.route("**/api/v1/settings/writes", (route) => route.fulfill({ json: state.now }));
    await logIn(page);
    await page.goto("./#/settings/changes");
    const box = page.getByRole("region", { name: "Changes now" });
    await expect(box.getByText(NO_TOKEN)).toBeVisible();
    await expect(box.getByText(NO_CHANGE_TOKEN)).toHaveCount(0);
    expect(await fits(page)).toBe(true);
    // Where no token is raised at all, that is what is said, and once.
    state.now = { ...CHANGES, tokens_allowed: 0, search_token_missing: true };
    await page.reload();
    await expect(box.getByText(NO_CHANGE_TOKEN)).toBeVisible();
    await expect(box.getByText(NO_TOKEN)).toHaveCount(0);
    state.now = { ...CHANGES, tokens_allowed: 0, search_token_missing: false };
    await page.reload();
    await expect(box.getByText(NO_CHANGE_TOKEN)).toBeVisible();
    await expect(box.getByText(NO_TOKEN)).toHaveCount(0);
  });
}

test("with no search among the actions, the level choice is as it was", async ({ page }) => {
  // The shipped actions hold searches, so a server without one is made up too.
  await page.route(/\/api\/v1\/settings\/tokens$/, async (route) => {
    if (route.request().method() !== "GET") {
      await route.fallback();
      return;
    }
    const real = await route.fetch();
    const body = (await real.json()) as { levels: { tier: string }[] };
    body.levels = body.levels.filter((one) => one.tier === "read" || one.tier === "local");
    await route.fulfill({ response: real, json: body });
  });
  await logIn(page);
  await page.getByRole("navigation", { name: "Sections" }).getByRole("link", { name: "Access" }).click();
  await page.getByRole("button", { name: "Make a token" }).first().click();
  const level = page.getByRole("dialog").getByRole("combobox", { name: /^Level/ });
  await expect(level.locator("option")).toHaveText(["Read only", "Read and write"]);
  await level.selectOption("local");
  await expect(level).toHaveAccessibleDescription(
    "Can make the changes you've switched on under Changes.",
  );
});

test("the limits of searches and approvals are named so", async ({ page }) => {
  const limit = (key: string, value: number) => ({
    key, value, state: "default", in_force: value, default: value, min: 0, max: 100_000,
  });
  const now = {
    ...CHANGES,
    limits: [...CHANGES.limits, limit("indexer.per_hour", 20), limit("indexer.per_day", 100)],
  };
  await page.route("**/api/v1/settings/writes", (route) => route.fulfill({ json: now }));
  await logIn(page);
  await page.goto("./#/settings/changes");
  await page.getByText("Advanced").click();
  await expect(page.getByLabel("Searches and approvals per hour")).toHaveValue("20");
  await expect(page.getByLabel("Searches and approvals per day")).toHaveValue("100");
});

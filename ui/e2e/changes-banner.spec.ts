import type { Page, Route } from "@playwright/test";

import { PASSWORD } from "./fake-api";
import { expect, test } from "./test";

// The quiet line on every page while changes are on. Against a status with made-up answers; what
// the server says there is in tests/writes/test_web_changes.py.

type Changes = { until: number | null; seconds_left: number | null } | null;

const ON: Changes = { until: null, seconds_left: null };

interface Fake {
  changes: Changes;
  reads: number;
  // Takes the next reading instead of the usual answer.
  next: ((route: Route) => Promise<void>) | null;
}

async function start(page: Page, changes: Changes, where = "journal"): Promise<Fake> {
  const state: Fake = { changes, reads: 0, next: null };
  await page.route("**/api/v1/system/status", async (route) => {
    state.reads += 1;
    const next = state.next;
    state.next = null;
    if (next !== null) {
      await next(route);
      return;
    }
    await route.fulfill({
      json: {
        version: "0.0.0",
        python: "3.12",
        platform: "made up",
        data_directory: "/data",
        started_at: 1_700_000_000,
        health: [],
        changes: state.changes,
      },
    });
  });
  await page.goto("./");
  await page.getByLabel("Username").fill("admin");
  await page.getByLabel("Password", { exact: true }).fill(PASSWORD);
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page.getByRole("heading", { name: "Home" })).toBeVisible();
  await page.goto(`./#/${where}`);
  await expect.poll(() => state.reads).toBeGreaterThan(0);
  return state;
}

const line = (page: Page) => page.locator(".changes-on");
const seenAgain = (page: Page): Promise<boolean> =>
  page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));

const PAGES = [
  "home",
  "activity",
  "journal",
  "instances",
  "tools",
  "lookup",
  "settings/general",
  "settings/access",
  "settings/logging",
  "settings/ui",
  "system/logs",
];

test("every page says that changes are on, but Changes, which says it itself", async ({ page }) => {
  await start(page, ON);
  for (const where of PAGES) {
    await page.goto(`./#/${where}`);
    await expect(line(page), where).toHaveText("Changes are on");
  }
  await expect(line(page).getByRole("link")).toHaveAttribute("href", "#/settings/changes");
  // Not read out again at each reading, and nothing to press.
  await expect(line(page)).not.toHaveAttribute("role");
  await expect(line(page)).not.toHaveAttribute("aria-live");
  await expect(line(page).getByRole("button")).toHaveCount(0);
  await line(page).getByRole("link").click();
  await expect(page.getByRole("switch", { name: "Allow changes" })).toBeVisible();
  await expect(line(page)).toHaveCount(0);
});

test("with no change on offer there is no line", async ({ page }) => {
  await start(page, null);
  await expect(page.getByRole("heading", { name: "Journal" })).toBeAttached();
  await expect(line(page)).toHaveCount(0);
});

test("the end of the time is said, with the day where it is not today", async ({ page }) => {
  await page.clock.install({ time: new Date(2031, 2, 4, 12, 0) });
  const until = new Date(2031, 2, 4, 15, 40).getTime() / 1000;
  const state = await start(page, { until, seconds_left: 13_200 });
  await expect(line(page)).toHaveText(/^Changes are on until 0?3:40.PM$|until 15:40$/);
  state.changes = { until: until + 18 * 3600, seconds_left: 77_000 };
  await seenAgain(page);
  await expect(line(page)).toHaveText(/until 0?9:40.(AM) tomorrow$|until 09:40 tomorrow$/);
  state.changes = { until: until + 30 * 86_400, seconds_left: 30 * 86_400 };
  await seenAgain(page);
  await expect(line(page)).toContainText("Apr 3, 2031");
  await expect(line(page)).not.toContainText(" at ");
});

test("at the end of the time the line goes, also when no reading answers", async ({ page }) => {
  await page.clock.install({ time: Date.now() });
  const state = await start(page, { until: Date.now() / 1000 + 10, seconds_left: 10 });
  await expect(line(page)).toBeVisible();
  await page.route("**/api/v1/system/status", () => {});
  await page.clock.runFor(12_000);
  await expect(line(page)).toHaveCount(0);
  expect(state.reads).toBeGreaterThan(0);
});

for (const how of ["on the timer", "on coming back"]) {
  test(`a change made elsewhere is taken ${how}`, async ({ page }) => {
    await page.clock.install({ time: Date.now() });
    const state = await start(page, ON);
    await expect(line(page)).toBeVisible();
    state.changes = null;
    if (how === "on the timer") {
      await page.clock.runFor(31_000);
    } else {
      await seenAgain(page);
    }
    await expect(line(page)).toHaveCount(0);
  });
}

test("a save in this tab reads the status again", async ({ page }) => {
  await page.clock.install({ time: Date.now() });
  const state = await start(page, ON);
  await expect(line(page)).toBeVisible();
  state.changes = null;
  // Any act that is not a reading.
  await page.getByRole("button", { name: "Check the journal" }).click();
  await expect(line(page)).toHaveCount(0);
});

test("a status that cannot be read leaves no line and no error", async ({ page }) => {
  const state = await start(page, ON);
  await expect(line(page)).toBeVisible();
  state.next = (route) => route.fulfill({ status: 500, json: { error: "made up" } });
  await seenAgain(page);
  await expect(line(page)).toHaveCount(0);
  await expect(page.getByRole("alert")).toHaveCount(0);
  await seenAgain(page);
  await expect(line(page)).toBeVisible();
});

test("a status that does not answer takes the line away", async ({ page }) => {
  await page.clock.install({ time: Date.now() });
  const state = await start(page, ON);
  await expect(line(page)).toBeVisible();
  state.next = () => new Promise<void>(() => {});
  await seenAgain(page);
  await page.clock.runFor(21_000);
  await expect(line(page)).toHaveCount(0);
});

test("an older answer does not bring the line back", async ({ page }) => {
  const state = await start(page, ON);
  await expect(line(page)).toBeVisible();
  let release: () => Promise<void> = async () => {};
  state.next = async (route) => {
    await new Promise<void>((done) => {
      release = async () => {
        await route.fulfill({
          json: { version: "0.0.0", health: [], changes: ON },
        });
        done();
      };
    });
  };
  await seenAgain(page);
  await expect.poll(() => state.next).toBeNull();
  state.changes = null;
  await seenAgain(page);
  await expect(line(page)).toHaveCount(0);
  await release();
  await page.waitForTimeout(300);
  await expect(line(page)).toHaveCount(0);
});

for (const theme of ["dark", "light"]) {
  test(`at 320 px it is one line, ${theme}`, async ({ page }) => {
    await page.addInitScript((kept) => window.localStorage.setItem("mcparr.theme", kept), theme);
    await page.setViewportSize({ width: 320, height: 640 });
    const soon = new Date();
    soon.setHours(23, 59, 0, 0);
    await start(page, { until: soon.getTime() / 1000 + 3600, seconds_left: 80_000 });
    const box = (await line(page).boundingBox())!;
    expect(box.height).toBeLessThan(32);
    const over = await line(page).evaluate((el) => el.scrollWidth - el.clientWidth);
    expect(over).toBe(0);
  });
}

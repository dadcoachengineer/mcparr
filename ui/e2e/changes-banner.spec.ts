import type { Page, Route } from "@playwright/test";

import { CHANGES } from "./changes-fixture";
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

// A whole status.
const status = (changes: Changes, more: Record<string, unknown> = {}) => ({
  version: "0.0.0",
  python: "3.12",
  platform: "made up",
  data_directory: "/data",
  started_at: 1_700_000_000,
  health: [] as unknown[],
  changes,
  ...more,
});

interface Held {
  route: () => Route | null;
  answer: (json: object) => Promise<void>;
}

// Holds the next reading until the test answers it.
function hold(state: Fake): Held {
  let taken: Route | null = null;
  state.next = async (route) => {
    taken = route;
  };
  return {
    route: () => taken,
    answer: async (json) => {
      await expect.poll(() => taken).not.toBeNull();
      await taken!.fulfill(json);
    },
  };
}

async function logIn(page: Page): Promise<void> {
  await page.getByLabel("Username").fill("admin");
  await page.getByLabel("Password", { exact: true }).fill(PASSWORD);
  await page.getByRole("button", { name: "Log in" }).click();
}

async function start(
  page: Page,
  changes: Changes,
  where = "journal",
  first: Fake["next"] = null,
): Promise<Fake> {
  const state: Fake = { changes, reads: 0, next: first };
  await page.route("**/api/v1/system/status", async (route) => {
    state.reads += 1;
    const next = state.next;
    state.next = null;
    if (next !== null) {
      await next(route);
      return;
    }
    await route.fulfill({ json: status(state.changes) });
  });
  await page.goto("./");
  await logIn(page);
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

test.describe("in a zone that sets its clocks forward", () => {
  test.use({ timezoneId: "America/New_York" });

  test("tomorrow is the next day of the calendar, not the next 24 hours", async ({ page }) => {
    // The night of 2031-03-08 to 03-09 loses an hour.
    await page.clock.install({ time: new Date("2031-03-08T23:30:00-05:00") });
    const at = (when: string) => ({ until: Date.parse(when) / 1000, seconds_left: 80_000 });
    const state = await start(page, at("2031-03-10T00:10:00-04:00"));
    await expect(line(page)).toContainText("Mar 10, 2031");
    await expect(line(page)).not.toContainText("tomorrow");
    state.changes = at("2031-03-09T23:50:00-04:00");
    await seenAgain(page);
    await expect(line(page)).toContainText("tomorrow");
    // A time that has passed, as a stale answer can name.
    state.changes = at("2031-03-07T15:00:00-05:00");
    await seenAgain(page);
    await expect(line(page)).toContainText("Mar 7, 2031");
    await expect(line(page)).not.toContainText("tomorrow");
  });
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

test("a slow reading that a later one has passed leaves the line", async ({ page }) => {
  await page.clock.install({ time: Date.now() });
  const state = await start(page, ON);
  await expect(line(page)).toBeVisible();
  const held = hold(state);
  await seenAgain(page);
  await expect.poll(held.route).not.toBeNull();
  const before = state.reads;
  await seenAgain(page);
  await expect.poll(() => state.reads).toBeGreaterThan(before);
  await page.clock.runFor(21_000);
  await expect(line(page)).toBeVisible({ timeout: 1000 });
});

// Every request for the session: what a failed reading asks, and a slow one must not.
function sessionReads(page: Page): { count: number } {
  const seen = { count: 0 };
  page.on("request", (request) => {
    if (request.url().endsWith("/api/v1/session")) {
      seen.count += 1;
    }
  });
  return seen;
}

test("a reading that takes long takes the line away, and its answer brings it back", async ({
  page,
}) => {
  await page.clock.install({ time: Date.now() });
  const state = await start(page, ON);
  await expect(line(page)).toBeVisible();
  const sessions = sessionReads(page);
  const held = hold(state);
  await seenAgain(page);
  await page.clock.runFor(19_000);
  await expect(line(page)).toBeVisible();
  await page.clock.runFor(2_000);
  await expect(line(page)).toHaveCount(0);
  await expect(page.getByRole("alert")).toHaveCount(0);
  expect(sessions.count).toBe(0);
  await held.answer({ json: status(ON) });
  await expect(line(page)).toBeVisible();
});

test("a clock jump while a reading is under way leaves the page whole", async ({ page }) => {
  await page.clock.install({ time: Date.now() });
  const state = await start(page, ON, "home");
  await expect(line(page)).toBeVisible();
  const held = hold(state);
  await seenAgain(page);
  await expect.poll(held.route).not.toBeNull();
  await page.clock.fastForward("05:00");
  await expect(page.getByRole("heading", { name: "Home" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Refresh" }).first()).toBeVisible();
  await expect(page.getByText("the status could not be loaded")).toHaveCount(0);
});

const NOT_A_STATUS = ['{"vers', "null", "{}", JSON.stringify(status(ON, { health: "none" }))];

for (const body of NOT_A_STATUS) {
  test(`an answer that is no whole status is a failed reading: ${body.slice(0, 20)}`, async ({
    page,
  }) => {
    const errors: string[] = [];
    page.on("pageerror", (error) => errors.push(error.message));
    const broken = (route: Route) => route.fulfill({ contentType: "application/json", body });
    // The first reading of the page, then a later one.
    const state = await start(page, ON, "home", broken);
    await expect(page.getByRole("heading", { name: "Home" })).toBeVisible();
    await seenAgain(page);
    await expect(line(page)).toBeVisible();
    state.next = broken;
    await seenAgain(page);
    await expect(line(page)).toHaveCount(0);
    await expect(page.getByText("the status could not be loaded").first()).toBeVisible();
    await seenAgain(page);
    await expect(line(page)).toBeVisible();
    expect(errors).toEqual([]);
  });
}

test("a status from a server without the line is still a status", async ({ page }) => {
  const state = await start(page, ON);
  await expect(line(page)).toBeVisible();
  const old = status(null, { version: "9.9.9" }) as Record<string, unknown>;
  delete old["changes"];
  state.next = (route) => route.fulfill({ json: old });
  await seenAgain(page);
  await expect(page.getByText("MCParr was updated to 9.9.9.")).toBeVisible();
  await expect(line(page)).toHaveCount(0);
});

test("when every answer comes after the next reading, health and the version still arrive", async ({
  page,
}) => {
  await page.clock.install({ time: Date.now() });
  const state = await start(page, ON);
  await expect(line(page)).toBeVisible();
  const first = hold(state);
  await seenAgain(page);
  await expect.poll(first.route).not.toBeNull();
  const second = hold(state);
  await page.clock.runFor(31_000);
  await expect.poll(second.route).not.toBeNull();
  const health = [{ severity: "warning", source: "made up", message: "made up" }];
  await first.answer({ json: status(ON, { version: "9.9.9", health }) });
  await expect(page.getByText("MCParr was updated to 9.9.9.")).toBeVisible();
  await expect(page.locator(".badge")).toContainText("1");
  // Only a reading with none asked after it says whether changes are on.
  await expect(line(page)).toHaveCount(0);
  await second.answer({ json: status(ON) });
  await expect(line(page)).toBeVisible();
});

test("an older answer does not replace a newer one", async ({ page }) => {
  const state = await start(page, ON);
  await expect(line(page)).toBeVisible();
  const held = hold(state);
  await seenAgain(page);
  await expect.poll(held.route).not.toBeNull();
  state.changes = null;
  await seenAgain(page);
  await expect(line(page)).toHaveCount(0);
  await held.answer({ json: status(ON, { version: "9.9.9" }) });
  await page.waitForTimeout(300);
  await expect(line(page)).toHaveCount(0);
  await expect(page.getByText("MCParr was updated")).toHaveCount(0);
});

// Stands in for the server's sign-out, so that the session the other tests use stays.
async function fakeLogout(page: Page): Promise<void> {
  await page.route("**/api/v1/logout", (route) => route.fulfill({ status: 204 }));
}

for (const answer of [
  { json: status(ON, { version: "9.9.9" }) },
  { status: 500, json: { error: "made up" } },
]) {
  test(`after Log out a reading under way counts for nothing: ${answer.status ?? 200}`, async ({
    page,
  }) => {
    const state = await start(page, ON);
    await expect(line(page)).toBeVisible();
    await fakeLogout(page);
    const held = hold(state);
    await seenAgain(page);
    await expect.poll(held.route).not.toBeNull();
    await page.getByRole("button", { name: "Log out" }).click();
    await expect(page.getByLabel("Username")).toBeVisible();
    await held.answer(answer);
    await page.waitForTimeout(300);
    await expect(page.getByLabel("Username")).toBeVisible();
    // Nothing of it is there after the next login, while that one's readings are not answered.
    await page.route("**/api/v1/system/status", () => {});
    await logIn(page);
    await expect(page.getByRole("heading", { name: "Journal" })).toBeAttached();
    await expect(line(page)).toHaveCount(0);
    await expect(page.getByText("MCParr was updated")).toHaveCount(0);
  });
}

test("a refusal of a reading from before the login leaves the new session", async ({ page }) => {
  const state = await start(page, ON);
  await expect(line(page)).toBeVisible();
  await fakeLogout(page);
  const held = hold(state);
  await seenAgain(page);
  await expect.poll(held.route).not.toBeNull();
  await page.getByRole("button", { name: "Log out" }).click();
  await logIn(page);
  await expect(line(page)).toBeVisible();
  await held.answer({ status: 401, json: { error: "made up" } });
  await page.waitForTimeout(300);
  await expect(page.getByLabel("Username")).toHaveCount(0);
  await expect(line(page)).toBeVisible();
});

// Two readings go out when the tab is seen again, and an ended session refuses both.
for (const [name, first, second] of [
  ["the status first", 50, 300],
  ["the settings first", 300, 50],
] as const) {
  test(`an ended session still says that unsaved changes were dropped: ${name}`, async ({
    page,
  }) => {
    const state = await start(page, ON);
    let ended = false;
    let refused = 0;
    const refuse = async (route: Route, after: number): Promise<void> => {
      await new Promise((done) => setTimeout(done, after));
      await route.fulfill({ status: 401, json: { error: "made up" } });
      refused += 1;
    };
    await page.route("**/api/v1/settings/writes", (route) =>
      ended
        ? refuse(route, second)
        : route.fulfill({
            json: {
              ...CHANGES,
              enabled: true,
              enabled_until: new Date(Date.now() + 3_600_000).toISOString(),
              seconds_left: 3600,
            },
          }),
    );
    await page.goto("./#/settings/changes");
    await page.getByRole("switch", { name: "Allow changes" }).click();
    await expect(page.getByText(/unsaved change/)).toBeVisible();
    ended = true;
    state.next = (route) => refuse(route, first);
    await seenAgain(page);
    await expect.poll(() => refused).toBe(2);
    await expect(page.getByLabel("Username")).toBeVisible();
    await expect(page.getByText("changes you had not saved were dropped")).toBeVisible();
  });
}

// A refused save reads the settings again, which is refused too.
for (const button of ["Save", "Turn everything off"]) {
  test(`an ended session found by ${button} says that unsaved changes were dropped`, async ({
    page,
  }) => {
    await start(page, ON);
    let ended = false;
    const refused: string[] = [];
    await page.route("**/api/v1/settings/writes", async (route) => {
      if (!ended) {
        await route.fulfill({ json: { ...CHANGES, enabled: true } });
        return;
      }
      refused.push(route.request().method());
      await route.fulfill({ status: 401, json: { error: "made up" } });
    });
    await page.goto("./#/settings/changes");
    await page.getByRole("switch", { name: "Allow changes" }).click();
    await expect(page.getByText(/unsaved change/)).toBeVisible();
    ended = true;
    await page.getByRole("button", { name: button, exact: true }).click();
    await expect.poll(() => refused).toEqual(["PUT", "GET"]);
    await page.waitForTimeout(300);
    await expect(page.getByLabel("Username")).toBeVisible();
    await expect(page.getByText("changes you had not saved were dropped")).toBeVisible();
  });
}

test("a refusal of a reading from before a new password leaves the session", async ({ page }) => {
  const state = await start(page, ON);
  await page.route("**/api/v1/settings/login", (route) =>
    route.fulfill({ json: { username: "admin", csrf_token: "made-up" } }),
  );
  await page.goto("./#/settings/general");
  const form = page.getByRole("form", { name: "Login" });
  await form.getByLabel("Username").fill("admin2");
  await form.getByLabel("Your password").fill(PASSWORD);
  const held = hold(state);
  await seenAgain(page);
  await expect.poll(held.route).not.toBeNull();
  await form.getByRole("button", { name: "Change the login" }).click();
  await expect(form.getByRole("status")).toContainText("The login is changed.");
  await held.answer({ status: 401, json: { error: "made up" } });
  await page.waitForTimeout(300);
  await expect(form.getByRole("status")).toContainText("The login is changed.");
});

test("a session asked for before a sign-out does not log the page back in", async ({ page }) => {
  const state = await start(page, ON);
  await expect(line(page)).toBeVisible();
  await fakeLogout(page);
  let asked: Route | null = null;
  await page.route("**/api/v1/session", (route) => {
    asked = route;
  });
  // A failed reading asks who is logged in, and the answer comes after the sign-out.
  state.next = (route) => route.fulfill({ status: 500, json: { error: "made up" } });
  await seenAgain(page);
  await expect.poll(() => asked).not.toBeNull();
  await page.getByRole("button", { name: "Log out" }).click();
  await expect(page.getByLabel("Username")).toBeVisible();
  await (asked as Route | null)!.fulfill({ json: { username: "admin", csrf_token: "made-up" } });
  await page.waitForTimeout(300);
  await expect(page.getByLabel("Username")).toBeVisible();
});

test("a time longer than a timer can hold keeps the line, with no run of readings", async ({
  page,
}) => {
  await page.clock.install({ time: Date.now() });
  const state = await start(page, { until: Date.now() / 1000 + 1e9, seconds_left: 1e9 });
  await expect(line(page)).toBeVisible();
  const before = state.reads;
  await page.clock.runFor(5_000);
  await expect(line(page)).toBeVisible();
  expect(state.reads).toBe(before);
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

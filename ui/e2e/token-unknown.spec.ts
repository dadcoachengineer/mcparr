import type { Page } from "@playwright/test";

import { logIn } from "./fake-api";
import { expect, test } from "./test";

// Unknown is not no (#569): while config.yaml cannot be read, Home's answer has no word on the
// token, and a page must not turn that into "No token is set." or offer to make one.

const ACTIVITY = { calls_24h: 0, failed_24h: 0, clients: [], failures: [] };
const WHOLE = (tokenSet: boolean): Record<string, unknown> => ({
  mcp: { path: "/mcp", enabled: true, token_set: tokenSet, token_tag: tokenSet ? "aaaaaaaa" : null },
  instructions: "Read-only.",
  activity: ACTIVITY,
  tools: { on: 3, total: 4 },
  masking: [],
  labels: {},
});
const BROKEN = { error: "config.yaml: while parsing a flow sequence", activity: ACTIVITY };
const SENTENCE = "MCParr can't tell whether a token is set until config.yaml can be read.";

async function home(page: Page, answer: () => unknown, status = 200): Promise<void> {
  await page.route(/\/api\/v1\/home$/, (route) => route.fulfill({ status, json: answer() }));
}

const NO_TOKEN = (page: Page) => page.getByText("No token is set.");
const MAKE = (page: Page) => page.getByRole("button", { name: /^Make a (new )?token$/ });

test("a broken config.yaml at load says it cannot tell, and offers no token", async ({ page }) => {
  await home(page, () => BROKEN);
  await logIn(page);
  await expect(page.getByText(SENTENCE)).toBeVisible();
  await expect(NO_TOKEN(page)).toHaveCount(0);
  await expect(MAKE(page)).toHaveCount(0);
  await expect(page.getByText("config.yaml cannot be used")).toBeVisible();
});

test("a page that is still loading says nothing of the token", async ({ page }) => {
  let release: () => void = () => undefined;
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  await page.route(/\/api\/v1\/home$/, async (route) => {
    await held;
    await route.fulfill({ json: WHOLE(true) });
  });
  await logIn(page);
  await expect(page.getByRole("heading", { name: "Connect an assistant" })).toBeVisible();
  await expect(NO_TOKEN(page)).toHaveCount(0);
  await expect(page.getByText(SENTENCE)).toHaveCount(0);
  await expect(MAKE(page)).toHaveCount(0);
  release();
  await expect(page.locator(".token-row")).toContainText("A token is set.");
  await expect(MAKE(page)).toHaveText("Make a new token");
});

test("a request that failed says nothing of config.yaml or of the token, and offers none", async ({
  page,
}) => {
  await home(page, () => ({ error: "boom" }), 500);
  await logIn(page);
  await expect(page.getByRole("alert").first()).toBeVisible();
  await expect(page.getByText(SENTENCE)).toHaveCount(0);
  await expect(page.getByText("config.yaml can be read")).toHaveCount(0);
  await expect(NO_TOKEN(page)).toHaveCount(0);
  await expect(MAKE(page)).toHaveCount(0);
});

test("a repaired config.yaml is read again without Refresh, on the status poll", async ({
  page,
}) => {
  let repaired = false;
  let asked = 0;
  await page.route(/\/api\/v1\/home$/, async (route) => {
    asked += 1;
    await route.fulfill({ json: repaired ? WHOLE(true) : BROKEN });
  });
  await page.clock.install();
  await logIn(page);
  await expect(page.getByText(SENTENCE)).toBeVisible();
  const before = asked;
  repaired = true;
  await page.clock.runFor(31_000);
  await expect(page.locator(".token-row")).toContainText("A token is set.");
  await expect(page.getByText(SENTENCE)).toHaveCount(0);
  await expect(MAKE(page)).toHaveText("Make a new token");
  // Whole, it asks no more on the poll: only what is missing is asked for.
  const whole = asked;
  expect(whole).toBeGreaterThan(before);
  await page.clock.runFor(31_000);
  await page.waitForTimeout(200);
  expect(asked).toBe(whole);
});

test("the first steps do not count an unknown token as open or done", async ({ page }) => {
  await home(page, () => BROKEN);
  await page.route(/\/api\/v1\/states(\?.*)?$/, (route) =>
    route.fulfill({
      json: { complete: true, checked_at: Date.now() / 1000, instances: [], warnings: [], setup: [] },
    }),
  );
  await logIn(page);
  const step = page.locator(".steps li").nth(1);
  await expect(step).toContainText("Whether one is set is not known yet.");
  await expect(step).not.toHaveClass(/done/);
  await expect(step).not.toContainText("needs one");
});

test("a token set by another session before the press is warned of, and nothing is sent", async ({
  page,
}) => {
  let tokenSet = false;
  await home(page, () => WHOLE(tokenSet));
  let made = 0;
  await page.route(/\/api\/v1\/settings\/token$/, async (route) => {
    made += 1;
    await route.fulfill({ json: { token: "t".repeat(40), tag: "bbbbbbbb", applied: true } });
  });
  await logIn(page);
  await MAKE(page).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByRole("note")).toHaveCount(0);
  tokenSet = true;
  await dialog.getByRole("button", { name: "Make the token" }).click();
  await expect(dialog.getByRole("note")).toContainText("A token is set already.");
  await expect(dialog.getByRole("button", { name: "Replace the token" })).toBeVisible();
  expect(made).toBe(0);
  // The focus is on the warning itself, not on the button: a second Enter right away sends nothing.
  await expect(dialog.getByRole("note")).toBeFocused();
  await page.keyboard.press("Enter");
  await page.waitForTimeout(150);
  expect(made).toBe(0);
  await expect(dialog.getByRole("button", { name: "Replace the token" })).toHaveAccessibleDescription(
    /A token is set already\./,
  );
  // Tab from there reaches the button (after Cancel), and a press on it then sends.
  await page.keyboard.press("Tab");
  await expect(dialog.getByRole("button", { name: "Cancel" })).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(dialog.getByRole("button", { name: "Replace the token" })).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(dialog.getByLabel("New bearer token")).toBeVisible();
  expect(made).toBe(1);
});

test("a state that cannot be read at the press is warned of as a token that may be set", async ({
  page,
}) => {
  let fail = false;
  await page.route(/\/api\/v1\/home$/, (route) =>
    fail ? route.fulfill({ status: 500, json: { error: "boom" } }) : route.fulfill({ json: WHOLE(false) }),
  );
  let made = 0;
  await page.route(/\/api\/v1\/settings\/token$/, async (route) => {
    made += 1;
    await route.fulfill({ json: { token: "t".repeat(40), applied: true } });
  });
  await logIn(page);
  await MAKE(page).click();
  const dialog = page.getByRole("dialog");
  fail = true;
  await dialog.getByRole("button", { name: "Make the token" }).click();
  await expect(dialog.getByRole("note")).toContainText("A token may be set already.");
  expect(made).toBe(0);
  await dialog.getByRole("button", { name: "Replace the token" }).click();
  await expect(dialog.getByLabel("New bearer token")).toBeVisible();
  expect(made).toBe(1);
});

test("a token already set warns at the opening, and a press then sends at once", async ({ page }) => {
  await home(page, () => WHOLE(true));
  let made = 0;
  await page.route(/\/api\/v1\/settings\/token$/, async (route) => {
    made += 1;
    await route.fulfill({ json: { token: "t".repeat(40), applied: true } });
  });
  await logIn(page);
  await MAKE(page).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByRole("note")).toContainText("A token is set already.");
  await dialog.getByRole("button", { name: "Replace the token" }).click();
  await expect(dialog.getByLabel("New bearer token")).toBeVisible();
  expect(made).toBe(1);
});

test("General does not say no token while the answer has no word on it", async ({ page }) => {
  await logIn(page);
  await page.route(/\/api\/v1\/settings\/general$/, async (route) => {
    const real = await route.fetch();
    const body = (await real.json()) as Record<string, unknown>;
    delete body["token_set"];
    await route.fulfill({ response: real, json: body });
  });
  await page.goto("./#/settings/general");
  await expect(page.getByRole("heading", { name: "Bearer token" })).toBeVisible();
  await expect(page.getByText(SENTENCE)).toBeVisible();
  await expect(NO_TOKEN(page)).toHaveCount(0);
});

// #570: the two notes for a save that is not in force send the reader to Home, under "Needs
// attention". A reload that was refused is one of the server's health messages, and Home lists
// each of them there.
test("a refused reload is on Home under Needs attention, where the notes say it is", async ({
  page,
}) => {
  await home(page, () => WHOLE(true));
  // One app, so that Home is not the first steps.
  await page.route(/\/api\/v1\/states(\?.*)?$/, (route) =>
    route.fulfill({
      json: {
        complete: true,
        checked_at: Date.now() / 1000,
        instances: [
          {
            instance: "tv",
            kind: "sonarr",
            app: "Sonarr",
            icon: "tv",
            group: "Arr apps",
            group_rank: 0,
            state: "ok",
            version: "4.0.1",
            detail: null,
            ms: 42,
            reports: null,
          },
        ],
        warnings: [],
        setup: [],
      },
    }),
  );
  await page.route(/\/api\/v1\/system\/status$/, async (route) => {
    const real = await route.fetch();
    const body = (await real.json()) as { health: unknown[] };
    body.health = [
      {
        key: "config",
        severity: "error",
        message: "configuration not reloaded, the running one is kept: a fake reason",
      },
    ];
    await route.fulfill({ response: real, json: body });
  });
  await logIn(page);
  const attention = page.getByRole("region", { name: "Needs attention" });
  await expect(attention).toContainText("configuration not reloaded, the running one is kept");
});

// A late answer from before a token was made must not put "No token is set." back.
test("only the answer to the newest request counts on Home", async ({ page }) => {
  let asked = 0;
  let releaseFirst: () => void = () => undefined;
  const first = new Promise<void>((resolve) => {
    releaseFirst = resolve;
  });
  let tokenSet = false;
  await page.route(/\/api\/v1\/home$/, async (route) => {
    asked += 1;
    // The first answer is the old one (no token), held until the newer one has come.
    if (asked === 1) {
      const old = WHOLE(false);
      await first;
      await route.fulfill({ json: old });
      return;
    }
    await route.fulfill({ json: WHOLE(tokenSet) });
  });
  await page.route(/\/api\/v1\/settings\/token$/, (route) =>
    route.fulfill({ json: { token: "t".repeat(40), tag: "aaaaaaaa", applied: true } }),
  );
  await logIn(page);
  // The page has the first request in flight. A Refresh is a newer request, answered at once.
  tokenSet = true;
  await page.getByRole("button", { name: "Refresh" }).click();
  await expect(page.locator(".token-row")).toContainText("A token is set.");
  // The old answer comes late, in the wrong order, and changes nothing.
  releaseFirst();
  await page.waitForTimeout(300);
  await expect(page.locator(".token-row")).toContainText("A token is set.");
  await expect(NO_TOKEN(page)).toHaveCount(0);
});

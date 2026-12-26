import type { Page } from "@playwright/test";

import { logIn, makeToken, tokenName } from "./fake-api";
import { expect, test } from "./test";

// Settings, Access (#464): the list of bearer tokens, and the dialogs that make, rename and revoke
// them. Against the real server unless a test says it routes an answer. No password is asked.

const SIDEBAR = (page: Page) => page.getByRole("navigation", { name: "Sections" });

async function openAccess(page: Page): Promise<void> {
  await logIn(page);
  await SIDEBAR(page).getByRole("link", { name: "Access" }).click();
  await expect(page.getByRole("heading", { name: "Access" })).toBeVisible();
}

// Makes a token from the Access page and closes the dialog.
async function makeOnAccess(page: Page, name: string, expiry = "never"): Promise<string> {
  await page.getByRole("button", { name: "Make a token" }).first().click();
  const dialog = page.getByRole("dialog");
  await dialog.getByLabel("Name").fill(name);
  await dialog.getByLabel("Expires").selectOption(expiry);
  await dialog.getByRole("button", { name: "Make the token" }).click();
  const shown = dialog.getByLabel("New bearer token");
  await expect(shown).toBeVisible();
  const token = (await shown.textContent()) ?? "";
  await dialog.getByLabel("I have saved the token").check();
  await dialog.getByRole("button", { name: "Done" }).click();
  await expect(dialog).toBeHidden();
  return token;
}

const ROW = (page: Page, name: string) =>
  page
    .locator("table.tokens tbody tr")
    .filter({ has: page.locator("code", { hasText: new RegExp(`^${name}$`) }) });

test("Access is under Settings, and lists a token made there with its dates", async ({ page }) => {
  await openAccess(page);
  await expect(page).toHaveURL(/#\/settings\/access$/);
  await expect(SIDEBAR(page).getByRole("link", { name: "Access" })).toHaveAttribute(
    "aria-current",
    "page",
  );
  const name = tokenName("list");
  await makeOnAccess(page, name, "30d");
  const row = ROW(page, name);
  await expect(row).toHaveCount(1);
  await expect(row.locator('[data-label="Expires"]')).not.toContainText("never");
  await expect(row.getByText("never used")).toBeVisible();
  await expect(page.getByText(/\d+ tokens? of 32/)).toBeVisible();
  // The token's value is nowhere on the page.
  await expect(page.locator("main")).not.toContainText("mcparr_");
});

test("a name already in use is refused in the dialog, and nothing is sent", async ({ page }) => {
  await openAccess(page);
  const name = tokenName("dup");
  await makeOnAccess(page, name);
  const posts: string[] = [];
  page.on("request", (request) => {
    if (request.method() === "POST" && request.url().endsWith("/settings/tokens")) {
      posts.push(request.url());
    }
  });
  await page.getByRole("button", { name: "Make a token" }).first().click();
  const dialog = page.getByRole("dialog");
  await dialog.getByLabel("Name").fill(name);
  await expect(dialog.getByText("A token has that name already.")).toBeVisible();
  await expect(dialog.getByRole("button", { name: "Make the token" })).toBeDisabled();
  await expect(dialog.getByLabel("Name")).toHaveAccessibleDescription(
    "A token has that name already.",
  );
  expect(posts).toEqual([]);
});

test("a name the server refuses is shown in the dialog, and the typed name stays", async ({
  page,
}) => {
  await openAccess(page);
  await page.getByRole("button", { name: "Make a token" }).first().click();
  const dialog = page.getByRole("dialog");
  await dialog.getByLabel("Name").fill("Bad Name");
  await dialog.getByRole("button", { name: "Make the token" }).click();
  await expect(dialog.getByRole("alert")).toBeVisible();
  await expect(dialog.getByLabel("Name")).toHaveValue("Bad Name");
  await expect(dialog.getByLabel("New bearer token")).toHaveCount(0);
});

test("a list that went stale says so, loads again, and keeps the typed name", async ({ page }) => {
  await openAccess(page);
  let gets = 0;
  let refused = false;
  await page.route(/\/api\/v1\/settings\/tokens$/, async (route) => {
    const method = route.request().method();
    if (method === "GET") {
      gets += 1;
    }
    if (method === "POST" && !refused) {
      refused = true;
      await route.fulfill({
        status: 409,
        json: { error: "the tokens changed since this page loaded", code: "stale" },
      });
      return;
    }
    await route.fallback();
  });
  await page.getByRole("button", { name: "Make a token" }).first().click();
  const dialog = page.getByRole("dialog");
  const name = tokenName("stale");
  await dialog.getByLabel("Name").fill(name);
  await expect.poll(() => gets).toBeGreaterThan(0);
  const before = gets;
  await dialog.getByRole("button", { name: "Make the token" }).click();
  await expect(dialog.getByRole("alert")).toContainText("The tokens changed since this page loaded");
  await expect.poll(() => gets).toBeGreaterThan(before);
  await expect(dialog.getByLabel("Name")).toHaveValue(name);
  // Trying again, with the list as it is now, makes the token.
  await dialog.getByRole("button", { name: "Make the token" }).click();
  await expect(dialog.getByLabel("New bearer token")).toBeVisible();
});

test("a made token is shown even when the list could not be read after", async ({ page }) => {
  await openAccess(page);
  await page.route(/\/api\/v1\/settings\/tokens$/, async (route) => {
    if (route.request().method() !== "POST") {
      await route.fallback();
      return;
    }
    const real = await route.fetch();
    const body = (await real.json()) as Record<string, unknown>;
    delete body["tokens"];
    delete body["revision"];
    await route.fulfill({ response: real, json: { ...body, list_unavailable: true } });
  });
  const name = tokenName("nolist");
  await page.getByRole("button", { name: "Make a token" }).first().click();
  const dialog = page.getByRole("dialog");
  await dialog.getByLabel("Name").fill(name);
  await dialog.getByRole("button", { name: "Make the token" }).click();
  await expect(dialog.getByLabel("New bearer token")).toBeVisible();
  await dialog.getByLabel("I have saved the token").check();
  await dialog.getByRole("button", { name: "Done" }).click();
  await page.unroute(/\/api\/v1\/settings\/tokens$/);
  // The page loads the list again, and the token stands in it.
  await expect(ROW(page, name)).toHaveCount(1);
});

test("a token made on Home stands in Access at once, and Home counts it", async ({ page }) => {
  await logIn(page);
  const name = tokenName("home");
  await makeToken(page, name);
  const dialog = page.getByRole("dialog");
  await dialog.getByLabel("I have saved the token").check();
  await dialog.getByRole("button", { name: "Done" }).click();
  await expect(dialog).toBeHidden();
  await expect(page.locator(".token-row")).toContainText(/\d+ tokens?/);
  await page.locator(".token-row").getByRole("link", { name: "Manage tokens" }).click();
  await expect(page).toHaveURL(/#\/settings\/access$/);
  await expect(ROW(page, name)).toHaveCount(1);
});

test("a rename keeps the token, and a name in use is refused", async ({ page }) => {
  await openAccess(page);
  const one = tokenName("ren");
  const two = tokenName("ren");
  await makeOnAccess(page, one);
  await makeOnAccess(page, two);
  await page.getByRole("button", { name: `Rename ${one}` }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByLabel("New name")).toBeFocused();
  await dialog.getByLabel("New name").fill(two);
  await dialog.getByRole("button", { name: "Rename", exact: true }).click();
  await expect(dialog.getByRole("alert")).toBeVisible();
  const fresh = tokenName("ren");
  await dialog.getByLabel("New name").fill(fresh);
  await dialog.getByRole("button", { name: "Rename", exact: true }).click();
  await expect(dialog).toBeHidden();
  await expect(ROW(page, fresh)).toHaveCount(1);
  await expect(ROW(page, one)).toHaveCount(0);
});

test("revoking names what is cut off, asks no password, and ends the token", async ({ page }) => {
  await openAccess(page);
  const name = tokenName("rev");
  await makeOnAccess(page, name);
  const other = tokenName("keep");
  await makeOnAccess(page, other);
  const opener = page.getByRole("button", { name: `Revoke ${name}` });
  await opener.click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByRole("heading", { name: `Revoke ${name}?` })).toBeVisible();
  await expect(dialog.getByRole("alert")).toContainText(`every client that uses ${name}`);
  await expect(dialog).toContainText("It has never been used.");
  // Not known is not none: the count of open sessions is said not to be known.
  await expect(dialog).toContainText("Open sessions with it end within seconds, at the next message.");
  await expect(dialog).toContainText("Other tokens keep working.");
  await expect(dialog).not.toContainText("No password is needed");
  await expect(dialog.locator("input")).toHaveCount(0);
  // Keep it: Escape leaves, and focus returns to the opener.
  await page.keyboard.press("Escape");
  await expect(dialog).toBeHidden();
  await expect(opener).toBeFocused();
  await expect(ROW(page, name)).toHaveCount(1);

  await opener.click();
  await dialog.getByRole("button", { name: `Revoke ${name}` }).click();
  await expect(dialog).toBeHidden();
  await expect(ROW(page, name)).toHaveCount(0);
  await expect(ROW(page, other)).toHaveCount(1);
});

test("a revoke from a list gone stale says so and loads again", async ({ page }) => {
  await openAccess(page);
  const name = tokenName("rst");
  await makeOnAccess(page, name);
  let refused = false;
  await page.route(/\/api\/v1\/settings\/tokens\/[^/]+$/, async (route) => {
    if (route.request().method() === "DELETE" && !refused) {
      refused = true;
      await route.fulfill({ status: 409, json: { error: "stale", code: "stale" } });
      return;
    }
    await route.fallback();
  });
  await page.getByRole("button", { name: `Revoke ${name}` }).click();
  const dialog = page.getByRole("dialog");
  await dialog.getByRole("button", { name: `Revoke ${name}` }).click();
  await expect(dialog.getByRole("alert").last()).toContainText(
    "The tokens changed since this page loaded",
  );
  await expect(ROW(page, name)).toHaveCount(1);
  await dialog.getByRole("button", { name: `Revoke ${name}` }).click();
  await expect(dialog).toBeHidden();
  await expect(ROW(page, name)).toHaveCount(0);
});

test("the revoke dialog says who used a token last where it is known, and a use not known", async ({
  page,
}) => {
  await logIn(page);
  const now = Date.now() / 1000;
  await page.route(/\/api\/v1\/settings\/tokens$/, async (route) => {
    if (route.request().method() !== "GET") {
      await route.fallback();
      return;
    }
    await route.fulfill({
      json: {
        revision: "r1",
        max: 32,
        tokens: [
          {
            id: "k3m9q2xa",
            name: "laptop",
            made: now - 86400,
            expires: null,
            last_used: now - 240,
            last_used_known: true,
            state: "active",
            last_client: "claude-code",
            last_address: "192.0.2.15",
            open_sessions: 2,
          },
          {
            id: "p7t4w8nc",
            name: "phone",
            made: now - 86400,
            expires: null,
            last_used: null,
            last_used_known: false,
            state: "active",
            last_client: null,
            last_address: null,
            open_sessions: null,
          },
        ],
      },
    });
  });
  await SIDEBAR(page).getByRole("link", { name: "Access" }).click();
  // A use that cannot be read is not shown as a token nobody used.
  await expect(ROW(page, "phone").getByText("never used")).toHaveCount(0);
  await expect(ROW(page, "phone").getByText("not known")).toBeVisible();
  await page.getByRole("button", { name: "Revoke laptop" }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toContainText("by claude-code from 192.0.2.15");
  await expect(dialog).toContainText("2 sessions are open with it now.");
  await dialog.getByRole("button", { name: "Keep it" }).click();
  await page.getByRole("button", { name: "Revoke phone" }).click();
  await expect(page.getByRole("dialog")).toContainText("It is not known when it was last used.");
});

test("the Access page and its dialog hold on a phone", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await openAccess(page);
  await makeOnAccess(page, tokenName("phone"));
  const wide = await page.evaluate(
    () => document.documentElement.scrollWidth > document.documentElement.clientWidth,
  );
  expect(wide).toBe(false);
  await page.getByRole("button", { name: "Make a token" }).first().click();
  const dialog = page.getByRole("dialog");
  expect(await dialog.evaluate((el) => el.scrollWidth > el.clientWidth)).toBe(false);
});

test("the Access page works with the keyboard alone", async ({ page }) => {
  await openAccess(page);
  const make = page.getByRole("button", { name: "Make a token" }).first();
  await make.focus();
  await page.keyboard.press("Enter");
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByLabel("Name")).toBeFocused();
  await page.keyboard.type(tokenName("kbd"));
  await page.keyboard.press("Enter");
  await expect(dialog.getByRole("button", { name: "Copy the token" })).toBeFocused();
  // The dialog names itself, and Tab stays inside it.
  await expect(dialog).toHaveAccessibleName("Connect an assistant");
  for (let i = 0; i < 40; i += 1) {
    await page.keyboard.press("Tab");
    expect(await dialog.evaluate((el) => el.contains(document.activeElement))).toBe(true);
  }
});

test("Activity names the token of each call, and filters by it", async ({ page }) => {
  const queries: URLSearchParams[] = [];
  const entry = (
    id: number,
    token: string | null,
    token_name: string | null,
    transport: string | null,
  ) => ({
    id,
    time: 1_700_000_000 - id,
    client: "fake-client",
    tool: "stack_health",
    instance: null,
    arguments: "{}",
    outcome: "ok",
    duration_ms: 12,
    result_bytes: 2048,
    transport,
    address: transport === "http" ? "192.0.2.40" : null,
    masking_shown: null,
    reason: null,
    token,
    token_name,
  });
  await page.route(/\/api\/v1\/activity\?/, async (route) => {
    queries.push(new URL(route.request().url()).searchParams);
    await route.fulfill({
      json: {
        entries: [
          entry(5, "k3m9q2xa", "laptop", "http"),
          entry(4, "gone0000", "laptop-2", "http"),
          entry(3, null, null, "stdio"),
          entry(2, null, null, null),
        ],
        next_before: null,
        values: {
          tool: ["stack_health"],
          instance: [],
          outcome: ["ok"],
          reason: [],
          token: ["k3m9q2xa", "gone0000"],
        },
        token_labels: { k3m9q2xa: "laptop-renamed", gone0000: "laptop-2 (revoked)" },
      },
    });
  });
  await logIn(page);
  await SIDEBAR(page).getByRole("link", { name: "Activity" }).click();
  const rows = page.locator("table.activity tbody tr");
  await expect(rows).toHaveCount(4);
  const cell = (n: number) => rows.nth(n).locator('[data-label="Token"]');
  await expect(cell(0)).toHaveText("laptop-renamed");
  await expect(cell(1)).toHaveText("laptop-2 (revoked)");
  await expect(cell(2)).toHaveText("none (stdio)");
  // A call recorded before tokens were kept says nothing, which is not "none".
  await expect(cell(3)).toHaveText("");
  const filter = page.locator('select[name="token"]');
  await expect(filter.locator("option")).toHaveText(["all", "laptop-renamed", "laptop-2 (revoked)"]);
  await filter.selectOption({ label: "laptop-renamed" });
  await expect.poll(() => queries.some((q) => q.get("token") === "k3m9q2xa")).toBe(true);
});

test("Rename is off for default, with the reason for the mouse and a screen reader", async ({ page }) => {
  await logIn(page);
  await makeToken(page);
  await page.getByRole("dialog").getByLabel("I have saved the token").check();
  await page.getByRole("dialog").getByRole("button", { name: "Done" }).click();
  await page.route(/\/api\/v1\/settings\/tokens$/, async (route) => {
    const real = await route.fetch();
    const body = (await real.json()) as { tokens: Record<string, unknown>[] };
    body.tokens.push({
      id: "default", name: "default", made: null, expires: null, last_used: null,
      last_used_known: true, state: "active", last_client: null, last_address: null, open_sessions: null,
    });
    await route.fulfill({ response: real, json: body });
  });
  await SIDEBAR(page).getByRole("link", { name: "Access" }).click();
  const rename = page.getByRole("button", { name: "Rename default" });
  await expect(rename).toBeDisabled();
  await expect(rename).toHaveAttribute("title", "default keeps its name, so that going back works");
  await expect(rename).toHaveAccessibleDescription("default keeps its name, so that going back works");
});

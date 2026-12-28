import { readdirSync, readFileSync, statSync } from "node:fs";
import { join } from "node:path";

import type { Locator, Page } from "@playwright/test";
import { expect, test } from "./test";

import { logIn, makeToken as makeNamedToken, PASSWORD } from "./fake-api";

const dataDir = process.env["MCPARR_E2E_DIR"] ?? "";

function configText(): string {
  return readFileSync(join(dataDir, "config.yaml"), "utf8");
}

function everyFile(dir: string): string[] {
  return readdirSync(dir).flatMap((name) => {
    const path = join(dir, name);
    const found = statSync(path, { throwIfNoEntry: false });
    if (found === undefined) return [];
    return found.isDirectory() ? everyFile(path) : [path];
  });
}

// What a file holds, or null where it has gone since it was listed: SQLite removes its -shm and
// -wal files when it likes. Any other error fails the test.
function contents(path: string): Buffer | null {
  try {
    return readFileSync(path);
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === "ENOENT") return null;
    throw error;
  }
}

async function general(page: Page): Promise<Locator> {
  await logIn(page);
  await page.getByRole("navigation", { name: "Sections" }).getByRole("link", { name: "General" }).click();
  await expect(page.getByRole("heading", { name: "General" })).toBeVisible();
  return page.getByRole("form", { name: "Server" });
}

async function saveServer(form: Locator): Promise<void> {
  await form.getByRole("button", { name: "Save" }).click();
}

test("a server setting asks for no password, and is written to config.yaml", async ({ page }) => {
  const form = await general(page);
  await expect(form.getByText("In force (set here): 127.0.0.1")).toBeVisible();
  const save = form.getByRole("button", { name: "Save" });
  await expect(save).toBeDisabled();

  await form.getByLabel("Log level").selectOption("debug");
  await expect(form.getByLabel("Your password")).toHaveCount(0);
  await saveServer(form);
  await expect.poll(configText).toMatch(/log_level: debug/);
  // The file is written before the answer arrives: wait for the save to finish.
  await expect(page.getByRole("form", { name: "Server" })).toHaveAttribute("aria-busy", "false");

  const again = page.getByRole("form", { name: "Server" });
  await again.getByLabel("Log level").selectOption("info");
  await saveServer(again);
  await expect.poll(configText).not.toMatch(/log_level/);
  await expect(page.getByRole("form", { name: "Server" })).toHaveAttribute("aria-busy", "false");
});

test("a change that would refuse this page is refused", async ({ page }) => {
  const form = await general(page);
  await form.getByLabel("Allowed hosts, one per line").fill("mcparr.example.com");
  await saveServer(form);
  await expect(form.getByRole("alert")).toHaveText(
    "Allowed hosts must include 127.0.0.1, which you are using now",
  );
  expect(configText()).toMatch(/127\.0\.0\.1/);
});

test("a new port is saved for the next restart, and says so", async ({ page }) => {
  const form = await general(page);
  await form.getByLabel("Port").fill("9800");
  await saveServer(form);
  await expect(page.getByRole("status")).toContainText("applies when MCParr restarts");
  await expect.poll(configText).toMatch(/port: 9800/);
  await expect(page.getByRole("form", { name: "Server" })).toHaveAttribute("aria-busy", "false");
  // A login change reloads the page's settings, but the restart is still pending (#218 review).
  const login = page.getByRole("form", { name: "Login" });
  for (const name of ["admin2", "admin"]) {
    await login.getByLabel("Username").fill(name);
    await login.getByLabel("Your password").fill(PASSWORD);
    await login.getByRole("button", { name: "Change the login" }).click();
    await expect(login.getByRole("status")).toBeVisible();
    await expect(login.getByLabel("Username")).toHaveValue(name);
  }
  await expect(page.getByText("applies when MCParr restarts")).toBeVisible();
  // A fresh read ends the notice that confirmed the save (#31).
  await page.getByRole("button", { name: "Refresh" }).click();
  await expect(page.getByText("applies when MCParr restarts")).toBeHidden();
  // Still served where it started; put it back.
  const again = page.getByRole("form", { name: "Server" });
  await again.getByLabel("Port").fill("9799");
  await saveServer(again);
  await expect.poll(configText).toMatch(/port: 9799/);
  await expect(page.getByRole("form", { name: "Server" })).toHaveAttribute("aria-busy", "false");
});

test("a space added to the bind address is no change that needs a restart", async ({ page }) => {
  // #31: the notice compared the text, so a space alone said a restart was needed.
  const form = await general(page);
  const bind = form.getByLabel("Bind address");
  await bind.fill(`${await bind.inputValue()} `);
  await form.getByLabel("Keep activity (days)").fill("31");
  const saved = page.waitForResponse(
    (response) => response.request().method() === "PUT" && response.ok(),
  );
  await saveServer(form);
  await saved;
  await expect(page.getByRole("form", { name: "Server" })).toHaveAttribute("aria-busy", "false");
  await expect(page.getByText("applies when MCParr restarts")).toBeHidden();
});

test("spaces around a value, or blank lines in a list, are no change to save", async ({ page }) => {
  // #225: Save compared the text, so spaces alone offered a save that would change nothing.
  const form = await general(page);
  const save = form.getByRole("button", { name: "Save" });
  const port = form.getByLabel("Port");
  await port.fill(` ${await port.inputValue()}  `);
  const hosts = form.getByLabel("Allowed hosts");
  await hosts.fill(`\n${await hosts.inputValue()}\n\n`);
  await expect(save).toBeDisabled();
  await port.fill("9798");
  await expect(save).toBeEnabled();
});

test("Refresh sets the form back to the settings as stored", async ({ page }) => {
  // #225: an unsaved edit outlived Refresh, as the form was kept for the same revision.
  const form = await general(page);
  const level = form.getByLabel("Log level");
  const stored = await level.inputValue();
  await level.selectOption(stored === "debug" ? "info" : "debug");
  await expect(form.getByRole("button", { name: "Save" })).toBeEnabled();
  await page.getByRole("button", { name: "Refresh" }).click();
  await expect(level).toHaveValue(stored);
  await expect(form.getByRole("button", { name: "Save" })).toBeDisabled();
});

test("a bad number is refused in the form, and nothing is sent", async ({ page }) => {
  const form = await general(page);
  const puts: string[] = [];
  page.on("request", (request) => {
    if (request.method() === "PUT") {
      puts.push(request.url());
    }
  });
  await form.getByLabel("Keep activity (days)").fill("thirty");
  await saveServer(form);
  await expect(form.getByRole("alert")).toHaveText(
    "Keep activity (days) must be a whole number, in digits only",
  );
  expect(puts).toEqual([]);
});

test("every wrong number is named as the page labels it, marked, and the focus goes to the first", async ({
  page,
}) => {
  const form = await general(page);
  const puts: string[] = [];
  page.on("request", (request) => {
    if (request.method() === "PUT") {
      puts.push(request.url());
    }
  });
  await form.getByLabel("Keep activity (days)").fill("abc");
  await form.getByLabel("Keep log records (days)").fill("-5");
  await saveServer(form);
  const activity = form.getByLabel("Keep activity (days)");
  const log = form.getByLabel("Keep log records (days)");
  await expect(activity).toHaveAttribute("aria-invalid", "true");
  await expect(log).toHaveAttribute("aria-invalid", "true");
  await expect(activity).toBeFocused();
  await expect(form.getByText("Keep activity (days) must be a whole number, in digits only")).toBeVisible();
  await expect(form.getByText("Keep log records (days) must be a whole number, in digits only")).toBeVisible();
  await expect(form.getByRole("alert")).toHaveText("2 fields need a change.");
  // A mark goes when its field is changed; the other stays.
  await activity.fill("30");
  await expect(activity).toHaveAttribute("aria-invalid", "false");
  await expect(log).toHaveAttribute("aria-invalid", "true");
  expect(puts).toEqual([]);
});

test("numbers the server refuses for their size are named by the page's labels too", async ({
  page,
}) => {
  const form = await general(page);
  await form.getByLabel("Keep activity (days)").fill("0");
  await form.getByLabel("Hide changed credentials (days)").fill("999999");
  await saveServer(form);
  await expect(form.getByLabel("Keep activity (days)")).toHaveAttribute("aria-invalid", "true");
  await expect(form.getByText("Keep activity (days) must be at least 1")).toBeVisible();
  await expect(form.getByLabel("Hide changed credentials (days)")).toHaveAttribute(
    "aria-invalid",
    "true",
  );
  await expect(form.getByLabel("Keep activity (days)")).toBeFocused();
  await expect(form.getByRole("alert")).toHaveText("2 fields need a change.");
});

const MAKE = /^Make a token$/;

// Opens the token dialog from Home and makes a token beside the others.
async function makeToken(page: Page): Promise<string> {
  return makeNamedToken(page);
}

test("General points to Access for the tokens, which are made there and on Home", async ({ page }) => {
  await general(page);
  await expect(page.getByRole("button", { name: MAKE })).toHaveCount(0);
  await page.getByRole("main").getByRole("link", { name: "Access" }).click();
  await expect(page).toHaveURL(/#\/settings\/access$/);
  await expect(page.getByRole("button", { name: MAKE })).toBeVisible();
});

test("a new bearer token is shown once and only its hash is kept", async ({ page }) => {
  await logIn(page);
  const token = await makeToken(page);
  expect(token.length).toBeGreaterThan(20);
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByText("It is not shown again")).toBeVisible();
  // The setup text carries the token, the address the browser uses, and a placeholder nowhere.
  await expect(dialog.getByLabel("Setup for Claude Code")).toContainText(`Bearer ${token}`);
  const searched: string[] = [];
  for (const file of everyFile(dataDir)) {
    const held = contents(file);
    if (held === null) continue;
    searched.push(file);
    expect(held.includes(token), file).toBe(false);
  }
  // The files a token could end up in were among those searched.
  const needed = ["tokens.json", "config.yaml", "mcparr.db"].map((name) => join(dataDir, name));
  expect(searched).toEqual(expect.arrayContaining(needed));
  // Never in the address or the browser's storage.
  expect(page.url()).not.toContain(token);
  const stored = await page.evaluate(() => JSON.stringify([{ ...localStorage }, { ...sessionStorage }]));
  expect(stored).not.toContain(token);
  await dialog.getByLabel("I have saved the token").check();
  await dialog.getByRole("button", { name: "Done" }).click();
  await expect(dialog).toBeHidden();
  await expect(page.getByText(token)).toHaveCount(0);
  await page.reload();
  await expect(page.getByText(token)).toHaveCount(0);
});

test("making a token adds one beside the others: nothing is replaced, and a cancel sends nothing", async ({
  page,
}) => {
  await logIn(page);
  const posts: string[] = [];
  page.on("request", (request) => {
    if (request.method() === "POST" && request.url().endsWith("/settings/tokens")) {
      posts.push(request.url());
    }
  });
  await makeToken(page);
  await page.getByRole("dialog").getByLabel("I have saved the token").check();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("dialog")).toBeHidden();
  const before = posts.length;

  // Another is made the same way: there is no warning of a replacement, and no other wording.
  const open = page.getByRole("button", { name: "Make a token" });
  await open.click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByRole("note")).toHaveCount(0);
  await expect(dialog.getByText(/Replace|replac|old one|every client/)).toHaveCount(0);
  await dialog.getByRole("button", { name: "Cancel" }).click();
  await expect(dialog).toBeHidden();
  // Focus comes back to the button that opened it, and nothing was sent.
  await expect(open).toBeFocused();
  expect(posts.length).toBe(before);
});

test("closing the dialog asks first while the token is neither copied nor marked as saved", async ({
  page,
  context,
}) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  await logIn(page);
  await makeToken(page);
  const dialog = page.getByRole("dialog");
  // Focus is on the token's copy button, and Tab stays inside the dialog.
  await expect(dialog.getByRole("button", { name: "Copy the token" })).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(dialog.getByRole("alert")).toContainText("not copied or marked as saved");
  // Stay: the dialog is still there.
  await dialog.getByRole("button", { name: "Go back" }).click();
  await expect(dialog).toBeVisible();
  // Copying the token ends the question.
  await dialog.getByRole("button", { name: "Copy the token" }).click();
  await expect(dialog.getByRole("button", { name: "Copy the token" })).toContainText("Copied");
  await page.keyboard.press("Escape");
  await expect(dialog).toBeHidden();
  // Focus is back on the button that opened it.
  await expect(page.getByRole("button", { name: "Make a token" })).toBeFocused();
});

test("changing the login keeps this session and ends every other", async ({ page, browser }) => {
  await general(page);
  // Another browser, signed in before the change.
  const other = await browser.newPage();
  await logIn(other);

  let form = page.getByRole("form", { name: "Login" });
  await form.getByLabel("New password (leave empty to keep it)").fill("another-password-0000");
  await form.getByLabel("New password again").fill("different-password-0000");
  await form.getByLabel("Your password").fill(PASSWORD);
  await form.getByRole("button", { name: "Change the login" }).click();
  await expect(form.getByRole("alert")).toHaveText("The new passwords do not match");

  await form.getByLabel("New password (leave empty to keep it)").fill("");
  await form.getByLabel("New password again").fill("");
  await form.getByLabel("Username").fill("admin2");
  await form.getByLabel("Your password").fill(PASSWORD);
  await form.getByRole("button", { name: "Change the login" }).click();
  await expect(form.getByRole("status")).toHaveText(
    "The login is changed. Every other session was signed out.",
  );
  await expect(form.getByLabel("Username")).toHaveValue("admin2");
  await expect(form.getByLabel("Your password")).toHaveValue("");

  // The other browser is signed out at its next request.
  await other.reload();
  await expect(other.getByRole("button", { name: "Log in" })).toBeVisible();
  await other.close();

  // This one still works, with its new CSRF token: change the name back.
  await form.getByLabel("Username").fill("admin");
  await form.getByLabel("Your password").fill(PASSWORD);
  await form.getByRole("button", { name: "Change the login" }).click();
  await expect(form.getByRole("status")).toBeVisible();
  await page.reload();
  form = page.getByRole("form", { name: "Login" });
  await expect(form.getByLabel("Username")).toHaveValue("admin");
});

test("an untouched field is sent back as loaded, and an environment list is read-only", async ({
  page,
}) => {
  const server = {
    bind: "0.0.0.0",
    port: 9799,
    url_base: "",
    allowed_hosts: null,
    allowed_origins: ["http://127.0.0.1:9799"],
    trusted_proxies: ["192.0.2.0/24"],
    http_transport: { enabled: true },
    log_level: "info",
    activity_retention_days: 30,
    log_retention_days: 14,
    changed_credentials_held_days: 30,
    keep_snapshots: true,
  };
  const sent: unknown[] = [];
  await page.route(/\/api\/v1\/settings\/general$/, async (route) => {
    if (route.request().method() === "PUT") {
      sent.push(route.request().postDataJSON());
    }
    await route.fulfill({
      contentType: "application/json",
      body: JSON.stringify({
        revision: "r1",
        server,
        effective: {
          allowed_hosts: { values: ["mcparr.example.com"], source: "environment" },
          allowed_origins: { values: ["http://127.0.0.1:9799"], source: "config" },
          bind: { value: "::", source: "environment" },
        },
        restart_fields: ["bind", "port", "url_base"],
        token_set: false,
        username: "admin",
      }),
    });
  });
  const form = await general(page);
  const hosts = form.getByLabel("Allowed hosts, one per line");
  await expect(hosts).toBeDisabled();
  await expect(hosts).toHaveValue("mcparr.example.com");
  await expect(form.getByText("Set by MCPARR_ALLOWED_HOSTS; change it there.")).toBeVisible();
  const bind = form.getByLabel("Bind address");
  await expect(bind).toBeDisabled();
  await expect(bind).toHaveValue("::");
  await expect(form.getByText("Set by MCPARR_BIND; change it there.")).toBeVisible();

  await form.getByLabel("Keep log records (days)").fill("21");
  await form.getByLabel("Hide changed credentials (days)").fill("7");
  // #157: the hint says an old value can go before its time.
  await expect(form.getByText(/At most 16 are kept for an\s+instance/)).toBeVisible();
  await saveServer(form);
  await expect.poll(() => sent.length).toBe(1);
  expect(sent[0]).toEqual({
    revision: "r1",
    server: { ...server, log_retention_days: 21, changed_credentials_held_days: 7 },
  });
});

function serverWith(keep: boolean) {
  return {
    bind: "0.0.0.0",
    port: 9799,
    url_base: "",
    allowed_hosts: null,
    allowed_origins: ["http://127.0.0.1:9799"],
    trusted_proxies: [],
    http_transport: { enabled: true },
    log_level: "info",
    activity_retention_days: 30,
    log_retention_days: 14,
    changed_credentials_held_days: 30,
    keep_snapshots: keep,
  };
}

async function serveGeneral(page: Page, server: object): Promise<unknown[]> {
  const sent: unknown[] = [];
  await page.route(/\/api\/v1\/settings\/general$/, async (route) => {
    if (route.request().method() === "PUT") {
      sent.push(route.request().postDataJSON());
    }
    await route.fulfill({
      contentType: "application/json",
      body: JSON.stringify({
        revision: "r1",
        server,
        effective: {},
        restart_fields: ["bind", "port", "url_base"],
        token_set: false,
        username: "admin",
      }),
    });
  });
  return sent;
}

test("snapshots that are off stay off when another field is saved", async ({ page }) => {
  const server = serverWith(false);
  const sent = await serveGeneral(page, server);
  const form = await general(page);
  await expect(form.getByLabel("Keep small snapshots, for 30 days")).not.toBeChecked();
  await form.getByLabel("Keep log records (days)").fill("21");
  await saveServer(form);
  await expect.poll(() => sent.length).toBe(1);
  expect(sent[0]).toEqual({
    revision: "r1",
    server: { ...server, log_retention_days: 21, keep_snapshots: false },
  });
});

test("switching snapshots off warns, saves false, and ticking again takes the warning away", async ({
  page,
}) => {
  const server = serverWith(true);
  const sent = await serveGeneral(page, server);
  const form = await general(page);
  const box = form.getByLabel("Keep small snapshots, for 30 days");
  const warning = form.getByText(/Saving deletes every snapshot kept so far/);
  await expect(box).toBeChecked();
  await expect(warning).toHaveCount(0);
  await box.uncheck();
  await expect(warning).toBeVisible();
  await expect(form.getByRole("button", { name: "Save" })).toBeEnabled();
  // Ticking again is no change: no warning, nothing to save.
  await box.check();
  await expect(warning).toHaveCount(0);
  await expect(form.getByRole("button", { name: "Save" })).toBeDisabled();
  await box.uncheck();
  await saveServer(form);
  await expect.poll(() => sent.length).toBe(1);
  expect(sent[0]).toEqual({ revision: "r1", server: { ...server, keep_snapshots: false } });
});

test("a copy the browser refuses says so", async ({ page }) => {
  // #31: a refused clipboard write was an unhandled rejection, and the button said nothing.
  await page.addInitScript(() => {
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText: () => Promise.reject(new Error("denied")) },
    });
  });
  await logIn(page);
  await makeToken(page);
  const dialog = page.getByRole("dialog");
  await dialog.getByRole("button", { name: "Copy the token" }).click();
  await expect(dialog.getByRole("button", { name: "Copy the token" })).toContainText("Copy failed");
  // The text is selected, so a person can copy it by hand.
  const token = (await dialog.getByLabel("New bearer token").textContent()) ?? "";
  expect(await page.evaluate(() => window.getSelection()?.toString())).toBe(token);
  await expect(dialog.getByText(/The text is selected: press Ctrl\+C/)).toBeVisible();
});

test("a token that is made and not yet in force says so, and that the others still work", async ({
  page,
}) => {
  await page.route(/\/api\/v1\/settings\/tokens$/, async (route) => {
    if (route.request().method() !== "POST") {
      await route.fallback();
      return;
    }
    const real = await route.fetch();
    await route.fulfill({ response: real, json: { ...(await real.json()), applied: false } });
  });
  await logIn(page);
  await makeToken(page);
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByRole("alert")).toContainText("not in force yet");
  await expect(dialog.getByRole("alert")).toContainText("Other tokens keep working");
  await expect(dialog.getByRole("alert")).toContainText(
    "The reason is on Home, under Needs attention",
  );
});

test("a token that is in force says nothing of it", async ({ page }) => {
  await logIn(page);
  await makeToken(page);
  await expect(page.getByRole("dialog").getByText(/not in force yet/)).toHaveCount(0);
});

test.describe("in a locale that joins the date and time its own way", () => {
  test.use({ locale: "ja-JP", timezoneId: "UTC" });

  test("the default formats show them as the locale does", async ({ page }) => {
    // #31: the date and time were joined with ", ", which ja-JP does not use.
    await logIn(page);
    await page.getByRole("navigation", { name: "Sections" }).getByRole("link", { name: "UI" }).click();
    await expect(page.getByLabel("Example time")).toHaveText(
      /^\d{4}\/\d{1,2}\/\d{1,2} \d{1,2}:\d{2}:\d{2}$/,
    );
    await page.getByLabel("Time format").selectOption("24h");
    await expect(page.getByLabel("Example time")).toHaveText(
      /^\d{4}\/\d{1,2}\/\d{1,2}, \d{2}:\d{2}:\d{2}$/,
    );
  });
});

test("the theme and the date and time formats are kept in this browser", async ({ page }) => {
  await logIn(page);
  await page.getByRole("navigation", { name: "Sections" }).getByRole("link", { name: "UI" }).click();
  await page.getByRole("combobox", { name: "Theme" }).selectOption("light");
  await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
  await page.getByLabel("Date format").selectOption("iso");
  await page.getByLabel("Time format").selectOption("24h");
  const iso = /^\d{4}-\d{2}-\d{2}, \d{2}:\d{2}:\d{2}$/;
  await expect(page.getByLabel("Example time")).toHaveText(iso);
  await page.reload();
  await expect(page.getByLabel("Date format")).toHaveValue("iso");
  await expect(page.getByLabel("Time format")).toHaveValue("24h");
  await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
  await page.getByRole("combobox", { name: "Theme" }).selectOption("dark");
});

// #530: over plain http a page has no clipboard API. The older way, a selected field and the
// browser's copy command, is used there, and the page says "Copied" only if it worked.
async function noClipboard(page: Page, copy: "works" | "refuses" | "throws"): Promise<void> {
  await page.addInitScript((how) => {
    Object.defineProperty(navigator, "clipboard", { value: undefined, configurable: true });
    const seen: { text: string; focusInDialog: boolean; fields: number }[] = [];
    (window as unknown as { copies: typeof seen }).copies = seen;
    document.execCommand = (command: string): boolean => {
      if (command !== "copy") {
        return false;
      }
      const field = document.activeElement;
      seen.push({
        text:
          field instanceof HTMLTextAreaElement
            ? field.value.slice(field.selectionStart, field.selectionEnd)
            : "",
        focusInDialog: field?.closest("[role=dialog]") !== null,
        fields: document.querySelectorAll("textarea[aria-hidden=true]").length,
      });
      if (how === "throws") {
        throw new Error("not allowed");
      }
      return how === "works";
    };
  }, copy);
}

test("over plain http the token is copied with a selected field, which does not stay", async ({ page }) => {
  await noClipboard(page, "works");
  await logIn(page);
  await makeToken(page);
  const dialog = page.getByRole("dialog");
  const token = (await dialog.getByLabel("New bearer token").textContent()) ?? "";
  expect(token.length).toBeGreaterThan(20);
  const copy = dialog.getByRole("button", { name: "Copy the token" });
  await copy.click();
  await expect(copy).toContainText("Copied");
  const seen = await page.evaluate(() => (window as unknown as { copies: unknown[] }).copies);
  // The whole token was selected, inside the dialog, so its focus trap kept the focus there.
  expect(seen).toEqual([{ text: token, focusInDialog: true, fields: 1 }]);
  await expect(page.locator("textarea[aria-hidden=true]")).toHaveCount(0);
  await expect(copy).toBeFocused();
  // That counts as copied: closing does not ask.
  await page.keyboard.press("Escape");
  await expect(dialog).toBeHidden();
});

for (const how of ["refuses", "throws"] as const) {
  test(`over plain http, a copy the browser ${how} is not called copied, and the text is selected`, async ({
    page,
  }) => {
    await noClipboard(page, how);
    await logIn(page);
    await makeToken(page);
    const dialog = page.getByRole("dialog");
    const token = (await dialog.getByLabel("New bearer token").textContent()) ?? "";
    await dialog.getByRole("button", { name: "Copy the token" }).click();
    await expect(dialog.getByRole("button", { name: "Copy the token" })).not.toContainText("Copied");
    await expect(dialog.getByText(/The text is selected: press Ctrl\+C/)).toBeVisible();
    expect(await page.evaluate(() => window.getSelection()?.toString())).toBe(token);
    await expect(page.locator("textarea[aria-hidden=true]")).toHaveCount(0);
    // Not copied: closing still asks.
    await page.keyboard.press("Escape");
    await expect(dialog.getByRole("alert")).toContainText("not copied or marked as saved");
  });
}

test("one click on the token selects all of it", async ({ page }) => {
  await logIn(page);
  await makeToken(page);
  const dialog = page.getByRole("dialog");
  const token = (await dialog.getByLabel("New bearer token").textContent()) ?? "";
  await dialog.getByLabel("New bearer token").click();
  expect(await page.evaluate(() => window.getSelection()?.toString())).toBe(token);
});

test("the address on Home has a Copy button over plain http, too", async ({ page }) => {
  await noClipboard(page, "works");
  await logIn(page);
  await page.getByRole("button", { name: "Copy the address" }).click();
  await expect(page.getByRole("button", { name: "Copy the address" })).toContainText("Copied");
});

test("the endpoint and the hosts saved and not yet in force say so, across pages", async ({ page }) => {
  await page.route(/\/api\/v1\/settings\/general$/, async (route) => {
    if (route.request().method() !== "PUT") {
      await route.fallback();
      return;
    }
    const real = await route.fetch();
    await route.fulfill({ response: real, json: { ...(await real.json()), applied: false } });
  });
  const form = await general(page);
  await form.getByLabel("Log level").selectOption("debug");
  await saveServer(form);
  await expect(page.getByText("Saved, but it was not applied right away")).toHaveCount(1);
  // It stays across pages until a save says it is in force: nothing changed what is in force.
  await page.getByRole("navigation", { name: "Sections" }).getByRole("link", { name: "Home" }).click();
  await expect(page.getByText("Saved, but it was not applied right away")).toHaveCount(1);
  await page.getByRole("navigation", { name: "Sections" }).getByRole("link", { name: "Instances" }).click();
  await expect(page.getByText("Saved, but it was not applied right away")).toHaveCount(1);
});

test("a wrong bind address, URL base and port are each marked with their own sentence", async ({
  page,
}) => {
  const form = await general(page);
  await form.getByLabel("Bind address").fill("localhost");
  await form.getByLabel("Port").fill("0");
  await form.getByLabel("URL base").fill("a b");
  await saveServer(form);
  for (const [label, sentence] of [
    ["Bind address", "Bind address must be an IP address, such as 127.0.0.1 or 0.0.0.0"],
    ["Port", "Port must be at least 1"],
    ["URL base", "URL base must be empty or a path such as /mcparr"],
  ] as const) {
    const field = form.getByLabel(label);
    await expect(field).toHaveAttribute("aria-invalid", "true");
    await expect(field).toHaveAccessibleDescription(sentence);
    await expect(field).not.toHaveAccessibleName(/must/);
  }
  await expect(form.getByLabel("Bind address")).toBeFocused();
  await expect(form.getByRole("alert")).toHaveText("3 fields need a change.");
});

// Every field of the form, as the server names it and as the page labels it.
const FIELDS = [
  ["bind", "Bind address", "Bind address"],
  ["port", "Port", "Port"],
  ["url_base", "URL base", "URL base"],
  ["allowed_hosts", "Allowed hosts, one per line", "Allowed hosts"],
  ["allowed_origins", "Allowed origins, one per line", "Allowed origins"],
  ["trusted_proxies", "Trusted proxies, one address or network per line", "Trusted proxies"],
  ["http_transport", "Serve MCP over HTTP at /mcp", "Serve MCP over HTTP"],
  ["log_level", "Log level", "Log level"],
  ["activity_retention_days", "Keep activity (days)", "Keep activity (days)"],
  ["log_retention_days", "Keep log records (days)", "Keep log records (days)"],
  ["changed_credentials_held_days", "Hide changed credentials (days)", "Hide changed credentials (days)"],
  ["keep_snapshots", "Keep small snapshots, for 30 days", "Snapshots of the apps"],
] as const;

test("every field the server can refuse is marked, named once, with the label outside its name", async ({
  page,
}) => {
  const form = await general(page);
  await page.route(/\/api\/v1\/settings\/general$/, (route) =>
    route.request().method() !== "PUT"
      ? route.fallback()
      : route.fulfill({
          status: 400,
          json: {
            error: "Bind address is refused",
            problems: FIELDS.map(([key]) => ({ field: "server", key, message: "must be right" })),
          },
        }),
  );
  // Any change, so that Save can be pressed, whatever the tests before have stored.
  const level = form.getByLabel("Log level");
  await level.selectOption((await level.inputValue()) === "debug" ? "info" : "debug");
  await saveServer(form);
  for (const [, label, name] of FIELDS) {
    const field = form.getByLabel(label);
    await expect(field).toHaveAttribute("aria-invalid", "true");
    await expect(field).toHaveAccessibleDescription(`${name} must be right`);
    await expect(field).not.toHaveAccessibleName(/must be right/);
  }
  await expect(form.getByText("must be right")).toHaveCount(FIELDS.length);
  await expect(form.getByRole("alert")).toHaveText(`${FIELDS.length} fields need a change.`);
  await expect(form.getByLabel("Bind address")).toBeFocused();
});

test("a wrong address and URL base are marked with a number that is not one, by one Save", async ({
  page,
}) => {
  // #619: the number was refused by the page before anything was sent, so the others waited.
  const form = await general(page);
  const puts: string[] = [];
  page.on("request", (request) => {
    if (request.method() === "PUT") {
      puts.push(request.url());
    }
  });
  const bind = form.getByLabel("Bind address");
  const stored = await bind.inputValue();
  await bind.fill("nowhere");
  await form.getByLabel("URL base").fill("a b");
  await form.getByLabel("Port", { exact: true }).fill("abc");
  await saveServer(form);
  for (const [field, words] of [
    [bind, "Bind address must be an IP address, such as 127.0.0.1 or 0.0.0.0"],
    [form.getByLabel("Port", { exact: true }), "Port must be a whole number, in digits only"],
    [form.getByLabel("URL base"), "URL base must be empty or a path such as /mcparr"],
  ] as const) {
    await expect(field).toHaveAttribute("aria-invalid", "true");
    await expect(form.getByText(words)).toBeVisible();
  }
  await expect(bind).toBeFocused();
  await expect(form.getByRole("alert")).toHaveText("3 fields need a change.");
  expect(puts).toEqual([]);
  await page.reload();
  await expect(form.getByLabel("Bind address")).toHaveValue(stored);
});

test("a check that fails shows its sentence beside the page's mark", async ({ page }) => {
  await page.route("**/api/v1/settings/general/check", (route) =>
    route.fulfill({
      status: 500,
      contentType: "application/json",
      body: JSON.stringify({ error: "the check failed" }),
    }),
  );
  const form = await general(page);
  await form.getByLabel("Port", { exact: true }).fill("abc");
  await saveServer(form);
  await expect(form.getByLabel("Port", { exact: true })).toHaveAttribute("aria-invalid", "true");
  await expect(page.getByText("the check failed")).toBeVisible();
});

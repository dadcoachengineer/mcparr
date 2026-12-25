import type { Page } from "@playwright/test";
import { expect, test } from "./test";

import { FakeInstances, logIn } from "./fake-api";

// A friendly name beside the id (#468): first where there is one, the id small beside it, and the
// id alone where there is none. Every page shows it as text.

const TRICKY = `Film <b>room</b> "4K"`;

function state(instance: string, label: string | null): Record<string, unknown> {
  return {
    instance,
    label,
    kind: "fakearr",
    app: "Fakearr",
    icon: "film",
    group: "Arr apps",
    group_rank: 0,
    state: instance === "tv" ? "unreachable" : "ok",
    version: "4.0.1",
    detail: null,
    ms: 42,
    reports: null,
  };
}

async function routes(page: Page): Promise<void> {
  const rows = [state("movies-uhd", "Movies UHD"), state("tv", TRICKY), state("plain", null)];
  await page.route(/\/api\/v1\/states(\?.*)?$/, (route) =>
    route.fulfill({
      json: { complete: true, checked_at: Date.now() / 1000 - 5, instances: rows, warnings: [], setup: [] },
    }),
  );
  await page.route(/\/api\/v1\/home$/, (route) =>
    route.fulfill({
      json: {
        mcp: { path: "/mcp", enabled: true, token_set: false },
        instructions: "x",
        labels: { "movies-uhd": "Movies UHD", tv: TRICKY },
        activity: {
          calls_24h: 3,
          failed_24h: 1,
          clients: [],
          failures: [
            {
              id: 7,
              time: Date.now() / 1000 - 600,
              client: "example-assistant",
              tool: "sonarr_queue",
              instance: "movies-uhd",
              outcome: "error",
              reason: "unreachable",
            },
          ],
        },
        tools: { on: 1, total: 2 },
        masking: [],
        log_export: { destinations: 0, enabled: 0 },
      },
    }),
  );
  await page.route(/\/api\/v1\/activity\?/, (route) =>
    route.fulfill({
      json: {
        entries: [
          {
            id: 1,
            time: 1_700_000_000,
            client: "fake-client",
            tool: "sonarr_queue",
            instance: "movies-uhd",
            arguments: "{}",
            outcome: "ok",
            duration_ms: 12,
            result_bytes: 10,
            transport: null,
            address: null,
            masking_shown: null,
            reason: null,
          },
          {
            id: 2,
            time: 1_700_000_100,
            client: "fake-client",
            tool: "sonarr_queue",
            instance: "plain",
            arguments: "{}",
            outcome: "ok",
            duration_ms: 12,
            result_bytes: 10,
            transport: null,
            address: null,
            masking_shown: null,
            reason: null,
          },
        ],
        next_before: null,
        values: { tool: ["sonarr_queue"], instance: ["movies-uhd", "plain"], outcome: ["ok"], reason: [] },
        labels: { "movies-uhd": "Movies UHD" },
      },
    }),
  );
}

test("Home, the attention list and the failures show the friendly name first, as text", async ({ page }) => {
  await routes(page);
  await logIn(page);
  const apps = page.locator("table.apps");
  const first = apps.locator("th[scope=row]").filter({ hasText: "Movies UHD" });
  await expect(first.locator(".iname-main")).toHaveText("Movies UHD");
  await expect(first.locator(".iname-sub")).toHaveText("Fakearr · movies-uhd");
  // The text is shown as written, never as markup.
  await expect(apps.getByText(TRICKY)).toBeVisible();
  await expect(page.locator("main b")).toHaveCount(0);
  // Without a friendly name, the id alone.
  await expect(apps.locator("th[scope=row]").filter({ hasText: "plain" }).locator(".iname-sub")).toHaveCount(0);
  // Sorted by what is shown: Film..., Movies UHD, plain.
  const names = await apps.locator("th[scope=row] .iname").allTextContents();
  expect(names.map((n) => n.trim().split(" ")[0])).toEqual(["Film", "Movies", "plain"]);
  const attention = page.getByRole("region", { name: "Needs attention" });
  await expect(attention.getByRole("row").nth(1).locator(".iname-sub")).toHaveText("Fakearr · tv");
  const failures = page.getByRole("row").filter({ hasText: "sonarr_queue" });
  await expect(failures.locator(".iname-main")).toHaveText("Movies UHD");
  await expect(failures.locator(".iname-sub")).toHaveText("Fakearr · movies-uhd");
});

test("Activity and its filter show the friendly name with the id", async ({ page }) => {
  await routes(page);
  await logIn(page);
  await page.goto("./#/activity");
  const rows = page.locator("table.activity tbody tr");
  await expect(rows.nth(0).locator(".iname-main")).toHaveText("Movies UHD");
  await expect(rows.nth(0).locator(".iname-sub")).toHaveText("movies-uhd");
  await expect(rows.nth(1).locator(".iname")).toHaveText("plain");
  const filter = page.locator("select[name=instance]");
  await expect(filter.locator("option")).toHaveText(["all", "Movies UHD (movies-uhd)", "plain"]);
  await expect(filter.locator("option").nth(1)).toHaveAttribute("value", "movies-uhd");
});

test("Instances cards show it, and a card with none shows the id alone", async ({ page }) => {
  await routes(page);
  const fake = new FakeInstances();
  fake.instances = [
    { kind: "fakearr", name: "movies-uhd", friendly_name: "Movies UHD", label: "Movies UHD", url: "http://192.0.2.10:1", enabled: true, credential: {}, options: {}, confirmed: true },
    { kind: "fakearr", name: "plain", friendly_name: null, label: null, url: "http://192.0.2.10:2", enabled: true, credential: {}, options: {}, confirmed: true },
  ];
  await fake.install(page);
  await logIn(page);
  await page.goto("./#/instances");
  const cards = page.locator(".instance-card .instance-name");
  await expect(cards).toHaveText(["Movies UHD", "plain"]);
  await expect(page.locator(".instance-card .instance-kind")).toHaveText(["fakearr · movies-uhd", "fakearr"]);
  await page.getByRole("button", { name: /Movies UHD/ }).click();
  const dialog = page.getByRole("dialog", { name: "Edit Movies UHD" });
  await expect(dialog.getByLabel("Friendly name")).toHaveValue("Movies UHD");
  await expect(dialog.getByLabel("Id", { exact: true })).toHaveValue("movies-uhd");
});

test("the dialog asks for the friendly name first and suggests the id from it", async ({ page }) => {
  const fake = new FakeInstances();
  await fake.install(page);
  await routes(page);
  await logIn(page);
  await page.evaluate(() => window.localStorage.setItem("mcparr.instances.advanced", "true"));
  await page.goto("./#/instances");
  await page.reload();
  await page.getByRole("button", { name: "Add instance" }).click();
  await page.getByRole("button", { name: "fakearr" }).click();
  const dialog = page.getByRole("dialog", { name: "Add fakearr" });
  const fields = dialog.locator("input[name=friendly_name], input[name=name]");
  expect(await fields.evaluateAll((all) => all.map((i) => i.getAttribute("name")))).toEqual([
    "friendly_name",
    "name",
  ]);
  await dialog.getByLabel("Friendly name").fill("Radarr UHD");
  await expect(dialog.getByLabel("Id", { exact: true })).toHaveValue("radarr-uhd");
  // A name typed by hand is left alone from then on.
  await dialog.getByLabel("Id", { exact: true }).fill("uhd");
  await dialog.getByLabel("Friendly name").fill("Radarr 4K");
  await expect(dialog.getByLabel("Id", { exact: true })).toHaveValue("uhd");
  await dialog.getByLabel("URL").fill("http://192.0.2.10:7878");
  await dialog.getByLabel("Value").fill("fake-api-key-0000");
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog).toBeHidden();
  const sent = fake.writes()[0]?.body?.["instance"] as Record<string, unknown>;
  expect(sent["friendly_name"]).toBe("Radarr 4K");
  expect(sent["name"]).toBe("uhd");
  await expect(page.locator(".instance-card .instance-name")).toHaveText(["Radarr 4K"]);
});

test("the server's refusal of a friendly name shows at its field", async ({ page }) => {
  const fake = new FakeInstances();
  await fake.install(page);
  await page.route(/\/api\/v1\/instances$/, async (route) => {
    if (route.request().method() === "POST") {
      await route.fulfill({
        status: 400,
        json: { error: "Another instance has this friendly name.", field: "friendly_name" },
      });
    } else {
      await route.fallback();
    }
  });
  await routes(page);
  await logIn(page);
  await page.evaluate(() => window.localStorage.setItem("mcparr.instances.advanced", "true"));
  await page.goto("./#/instances");
  await page.reload();
  await page.getByRole("button", { name: "Add instance" }).click();
  await page.getByRole("button", { name: "fakearr" }).click();
  const dialog = page.getByRole("dialog", { name: "Add fakearr" });
  await dialog.getByLabel("Friendly name").fill("Movies UHD");
  await dialog.getByLabel("URL").fill("http://192.0.2.10:7878");
  await dialog.getByLabel("Value").fill("fake-api-key-0000");
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog.getByRole("alert")).toHaveText("Another instance has this friendly name.");
  await expect(dialog.getByLabel("Friendly name")).toHaveAttribute("aria-invalid", "true");
});

test("a 60-character friendly name without a space fits at 320 pixels everywhere", async ({
  page,
}) => {
  const long = "W".repeat(60);
  await page.setViewportSize({ width: 320, height: 700 });
  const rows = [
    { ...state("movies-uhd", long), state: "unreachable" },
    state("tv", null),
  ];
  await page.route(/\/api\/v1\/states(\?.*)?$/, (route) =>
    route.fulfill({
      json: { complete: true, checked_at: Date.now() / 1000 - 5, instances: rows, warnings: [], setup: [] },
    }),
  );
  await page.route(/\/api\/v1\/home$/, (route) =>
    route.fulfill({
      json: {
        mcp: { path: "/mcp", enabled: true, token_set: false },
        instructions: "x",
        labels: { "movies-uhd": long },
        activity: {
          calls_24h: 1,
          failed_24h: 1,
          clients: [],
          failures: [
            {
              id: 7,
              time: Date.now() / 1000 - 600,
              client: "example-assistant",
              tool: "sonarr_queue",
              instance: "movies-uhd",
              outcome: "error",
              reason: "unreachable",
            },
          ],
        },
        tools: { on: 1, total: 2 },
        masking: [],
        log_export: { destinations: 0, enabled: 0 },
      },
    }),
  );
  await page.route(/\/api\/v1\/activity\?/, (route) =>
    route.fulfill({
      json: {
        entries: [
          {
            id: 1,
            time: 1_700_000_000,
            client: "fake-client",
            tool: "sonarr_queue",
            instance: "movies-uhd",
            arguments: "{}",
            outcome: "ok",
            duration_ms: 12,
            result_bytes: 10,
            transport: null,
            address: null,
            masking_shown: null,
            reason: null,
          },
        ],
        next_before: null,
        values: { tool: ["sonarr_queue"], instance: ["movies-uhd"], outcome: ["ok"], reason: [] },
        labels: { "movies-uhd": long },
      },
    }),
  );
  const fake = new FakeInstances();
  fake.instances = [
    { kind: "fakearr", name: "movies-uhd", friendly_name: long, label: long, url: "http://192.0.2.10:1", enabled: true, credential: {}, options: {}, confirmed: true },
  ];
  await fake.install(page);
  await logIn(page);

  const fits = async (where: string): Promise<void> => {
    await expect
      .poll(
        () =>
          page.evaluate(
            () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
          ),
        { message: where },
      )
      .toBeLessThanOrEqual(0);
  };
  await expect(page.locator(".iname-main").first()).toHaveText(long);
  await fits("Home");
  await page.goto("./#/activity");
  await expect(page.locator("table.activity .iname-main")).toHaveText(long);
  await fits("Activity");
  await page.goto("./#/instances");
  await expect(page.locator(".instance-card .instance-name")).toHaveText(long);
  await fits("Instances");
  await page.getByRole("button", { name: new RegExp(long.slice(0, 10)) }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByLabel("Friendly name")).toHaveValue(long);
  await fits("the dialog");
  const box = await dialog.boundingBox();
  expect(box !== null && box.x >= 0 && box.x + box.width <= 320).toBe(true);
});

function card(name: string, friendly: string | null): Record<string, unknown> {
  return {
    kind: "fakearr",
    name,
    friendly_name: friendly,
    label: friendly,
    url: "http://192.0.2.10:1",
    enabled: true,
    credential: {},
    options: {},
    confirmed: true,
  };
}

test("the cards sort by the friendly name, and by the id where there is none", async ({ page }) => {
  await routes(page);
  const fake = new FakeInstances();
  // By the names shown: Alpha, beta, Zulu, mid (the id of the one with none), in that order, not
  // by the ids (a-last, b-first, c-mid, mid).
  fake.instances = [
    card("b-first", "Zulu"),
    card("a-last", "beta"),
    card("mid", null),
    card("c-mid", "Alpha"),
  ];
  await fake.install(page);
  await logIn(page);
  await page.goto("./#/instances");
  await expect(page.locator(".instance-card .instance-name")).toHaveText(["Alpha", "beta", "mid", "Zulu"]);
});

test("the search box finds an instance by its friendly name, from 12 instances on", async ({ page }) => {
  await routes(page);
  const fake = new FakeInstances();
  fake.instances = [
    card("movies-uhd", "Kids' shows"),
    ...Array.from({ length: 11 }, (_, i) => card(`app-${i}`, null)),
  ];
  await fake.install(page);
  await logIn(page);
  await page.goto("./#/instances");
  const find = page.getByLabel("Find an instance");
  await expect(find).toBeVisible();
  await find.fill("kids");
  await expect(page.locator(".instance-card")).toHaveCount(1);
  await expect(page.locator(".instance-card .instance-name")).toHaveText(["Kids' shows"]);
  // A search finds the id too.
  await find.fill("movies-uhd");
  await expect(page.locator(".instance-card")).toHaveCount(1);
});

test("an instance called constructor shows its own name, with no function as its label", async ({
  page,
}) => {
  await routes(page);
  await page.route(/\/api\/v1\/states(\?.*)?$/, (route) =>
    route.fulfill({
      json: {
        complete: true,
        checked_at: Date.now() / 1000 - 5,
        instances: [{ ...state("constructor", null), state: "unreachable" }, state("__proto__", null)],
        warnings: [],
        setup: [],
      },
    }),
  );
  const errors: string[] = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await new FakeInstances().install(page);
  await logIn(page);
  // The attention row's whole text: the id alone in the App cell, and the fix link names the id.
  const row = page.locator("tr", { has: page.locator('td[data-label="App"]') }).filter({ hasText: "constructor" });
  await expect(row.locator('td[data-label="App"]')).toHaveText("constructor");
  await expect(row.getByRole("link")).toContainText("to fix constructor");
  await expect(page.getByText("function Object()")).toHaveCount(0);
  expect(errors).toEqual([]);
});

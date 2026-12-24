import { readFileSync } from "node:fs";
import { join } from "node:path";

import { expect, type Page, test } from "@playwright/test";

import { logIn } from "./fake-api";

const dataDir = process.env["MCPARR_E2E_DIR"] ?? "";

function configText(): string {
  return readFileSync(join(dataDir, "config.yaml"), "utf8");
}

async function toolsPage(page: Page): Promise<void> {
  await logIn(page);
  await page.goto("./#/tools");
  await expect(page.getByRole("heading", { name: "Tools" })).toBeVisible();
}

test("a tool switch is saved to config.yaml, and survives a reload", async ({ page }) => {
  await toolsPage(page);
  const offer = page.getByLabel("Offer stack_health");
  const save = page.getByRole("button", { name: "Save" });
  await expect(offer).toBeChecked();
  await expect(save).toBeDisabled();

  await offer.uncheck();
  await save.click();
  await expect.poll(configText).toMatch(/stack_health: disabled/);
  await page.reload();
  await expect(page.getByLabel("Offer stack_health")).not.toBeChecked();

  // Back to how it was: an override equal to the default is not written.
  await page.getByLabel("Offer stack_health").check();
  await page.getByRole("button", { name: "Save" }).click();
  await expect.poll(configText).not.toMatch(/stack_health/);
});

test("a tool switch the server could not apply yet says it is saved and not applied", async ({
  page,
}) => {
  await toolsPage(page);
  await page.route("**/api/v1/tools", async (route) => {
    if (route.request().method() !== "PUT") {
      await route.fallback();
      return;
    }
    const real = await route.fetch();
    await route.fulfill({ response: real, json: { ...(await real.json()), applied: false } });
  });
  const notice = page.getByText("Saved, but not applied yet");
  await page.getByLabel("Offer stack_health").uncheck();
  await page.getByRole("button", { name: "Save" }).click();
  await expect(notice).toBeVisible();
  await expect.poll(configText).toMatch(/stack_health: disabled/);
  await page.unroute("**/api/v1/tools");
  await page.getByLabel("Offer stack_health").check();
  await page.getByRole("button", { name: "Save" }).click();
  await expect(notice).toHaveCount(0);
  await expect.poll(configText).not.toMatch(/stack_health/);
});

test("the default for new tools moves every tool that follows it", async ({ page }) => {
  await toolsPage(page);
  await page.getByLabel("New tools").selectOption("disabled");
  await expect(page.getByLabel("Offer stack_health")).not.toBeChecked();
  await page.getByRole("button", { name: "Save" }).click();
  await expect.poll(configText).toMatch(/default: disabled/);
  // The file is written before the answer arrives: wait for the save to finish.
  await expect(page.getByLabel("New tools")).toBeEnabled();

  await page.getByLabel("New tools").selectOption("enabled");
  await page.getByRole("button", { name: "Save" }).click();
  await expect.poll(configText).not.toMatch(/default: disabled/);
});

test("nothing can be changed while a save is in flight, so no edit is lost", async ({ page }) => {
  // The server writes config.yaml at once; its answer reaches the page only later.
  let release: () => void = () => undefined;
  const answered = new Promise<void>((resolve) => {
    release = resolve;
  });
  await page.route(/\/api\/v1\/tools$/, async (route) => {
    if (route.request().method() !== "PUT") {
      await route.continue();
      return;
    }
    const response = await route.fetch();
    await answered;
    await route.fulfill({ response });
  });
  await toolsPage(page);
  await page.getByLabel("Offer stack_health").uncheck();
  await page.getByRole("button", { name: "Save" }).click();
  await expect.poll(configText).toMatch(/stack_health: disabled/);
  await expect(page.getByLabel("New tools")).toBeDisabled();
  await expect(page.getByLabel("Offer stack_health")).toBeDisabled();
  // A Refresh's answer could otherwise land before the save's, or after it (#29).
  await expect(page.getByRole("button", { name: "Refresh" })).toBeDisabled();
  release();
  await expect(page.getByRole("button", { name: "Refresh" })).toBeEnabled();
  await expect(page.getByLabel("Offer stack_health")).toBeEnabled();
  await expect(page.getByLabel("Offer stack_health")).not.toBeChecked();
  await page.getByLabel("Offer stack_health").check();
  await page.getByRole("button", { name: "Save" }).click();
  await expect.poll(configText).not.toMatch(/stack_health/);
  await expect(page.getByLabel("Offer stack_health")).toBeEnabled();
});

test("each tool's requests are listed as the R1 list holds them", async ({ page }) => {
  await page.route(/\/api\/v1\/tools$/, async (route) => {
    await route.fulfill({
      contentType: "application/json",
      body: JSON.stringify({
        revision: "r1",
        default: "enabled",
        tools: [
          {
            name: "fakearr_queue",
            title: "Queue",
            description: "The download queue.",
            service: "fakearr",
            enabled: true,
            override: null,
            has_instance: false,
            requests: [
              {
                kind: "fakearr",
                name: "queue",
                method: "GET",
                path: "/api/v3/queue",
                fixed_query: { includeUnknown: "false" },
                free_query: ["page"],
                auth_query: [],
                body: "none",
                fixed_body: {},
                free_body: [],
                empty_arrays: [],
                fixed_arrays: {},
                json_body: null,
                auth_body: [],
              },
              {
                kind: "fakearr",
                name: "table",
                method: "POST",
                path: "/api/v2/table",
                fixed_query: {},
                free_query: [],
                auth_query: ["apikey"],
                body: "json",
                fixed_body: { "data.mode": "getAll" },
                free_body: ["data.start"],
                empty_arrays: ["data.filters"],
                fixed_arrays: { "data.sorts": [{ id: "date", desc: true }] },
                json_body: null,
                auth_body: [],
              },
              {
                kind: "fakearr",
                name: "log",
                method: "POST",
                path: "/jsonrpc",
                fixed_query: {},
                free_query: [],
                auth_query: [],
                body: "json",
                fixed_body: {},
                free_body: [],
                empty_arrays: [],
                fixed_arrays: {},
                json_body: {
                  method: "log",
                  params: [
                    0,
                    { free: "count", type: "integer", minimum: 1, maximum: 500 },
                    { free: "path", type: "string", pattern: "[a-z/]+", max_length: 64 },
                  ],
                },
                auth_body: [],
              },
              {
                kind: "fakearr",
                name: "history",
                method: "POST",
                path: "/api",
                fixed_query: {},
                free_query: [],
                auth_query: [],
                body: "form",
                fixed_body: { mode: "history" },
                free_body: ["limit"],
                empty_arrays: [],
                fixed_arrays: {},
                json_body: null,
                auth_body: ["apikey"],
              },
            ],
          },
        ],
      }),
    });
  });
  await toolsPage(page);
  await expect(page.getByText("no enabled instance")).toBeVisible();
  await page.getByRole("button", { name: "4 requests" }).click();
  const row = page.locator("table.requests").getByRole("row", { name: /\/api\/v3\/queue/ });
  await expect(row).toContainText("GET");
  await expect(row).toContainText('includeUnknown="false", page=…');
  // #23: the credential parameter, the body's kind and its pinned arrays are shown too.
  const table = page.locator("table.requests").getByRole("row", { name: /\/api\/v2\/table/ });
  await expect(table).toContainText("apikey=(credential)");
  await expect(table).toContainText(
    'JSON: data.mode="getAll", data.start=…, data.sorts=[{"id":"date","desc":true}], data.filters=[]',
  );
  // A JSON-RPC rule pins its whole body: each free place shows what it takes.
  const pinned = page.locator("table.requests").getByRole("row", { name: /\/jsonrpc/ });
  await expect(pinned).toContainText(
    'JSON: {"method":"log","params":[0,{"free":"count","type":"integer","minimum":1,"maximum":500},' +
      '{"free":"path","type":"string","pattern":"[a-z/]+","max_length":64}]}',
  );
  // A credential in a form body is shown as one, never by value.
  const keyed = page.locator("table.requests").getByRole("row", { name: /form: mode/ });
  await expect(keyed).toContainText('form: mode="history", limit=…, apikey=(credential)');
  // The service table's column widths stay on its own columns, not the nested request table's.
  const method = page.locator("table.requests th").nth(1);
  expect((await method.boundingBox())?.width ?? 0).toBeLessThan(200);
  // On a phone the description keeps room to be read.
  await page.setViewportSize({ width: 375, height: 800 });
  const description = page.locator("table.tools > thead th").nth(2);
  expect((await description.boundingBox())?.width ?? 0).toBeGreaterThan(80);
});

test("activity is listed as text, filtered and paged", async ({ page }) => {
  const queries: URLSearchParams[] = [];
  await page.route(/\/api\/v1\/activity\?/, async (route) => {
    const query = new URL(route.request().url()).searchParams;
    queries.push(query);
    const older = query.get("before") !== null;
    await route.fulfill({
      contentType: "application/json",
      body: JSON.stringify({
        entries: [
          {
            id: older ? 1 : 2,
            time: 1_700_000_000,
            client: "fake-client",
            tool: "stack_health",
            instance: null,
            arguments: older ? "{}" : '{"q": "<img src=x onerror=\\"document.title=1\\">"}',
            outcome: older ? "ok" : "error",
            duration_ms: 12,
            result_bytes: 2048,
            transport: older ? null : "http",
            address: older ? null : "192.0.2.40",
            masking_shown: older ? null : "address,email",
            reason: older ? null : "timed out",
          },
        ],
        next_before: older ? null : 2,
        values: {
          tool: ["stack_health"],
          instance: [],
          outcome: ["error", "ok"],
          reason: ["timed out"],
        },
      }),
    });
  });
  await logIn(page);
  await page.getByRole("link", { name: "Activity" }).click();
  await expect(page.getByRole("heading", { name: "Activity" })).toBeVisible();
  await expect(page.getByText("<img src=x onerror=", { exact: false })).toBeVisible();
  await expect(page.locator("main img")).toHaveCount(0);
  await expect(page.getByRole("cell", { name: "2.0 KiB" })).toBeVisible();
  // #324: the transport and the client's address, under the client's name.
  const newest = page.locator("table.activity tbody tr").first();
  await expect(newest.locator(".via")).toHaveText("http 192.0.2.40");
  // #333: the kinds of value the call showed beyond its service's defaults, and none for a call
  // that showed none.
  await expect(newest.locator(".pill")).toHaveText(["address", "email"]);
  // #421: why a failed call failed, beside its outcome; a screen reader hears it named, and a call
  // recorded before it was kept shows none.
  await expect(newest.locator(".reason")).toHaveText(", reason: timed out");
  await expect(newest.locator(".reason .visually-hidden")).toHaveText(", reason: ");
  await expect(newest.getByRole("cell", { name: /error.*timed out/ })).toBeVisible();

  await page.getByRole("button", { name: "Load older calls" }).click();
  await expect(page.getByRole("cell", { name: "{}" })).toBeVisible();
  // A call recorded before the transport was kept shows only the client's name.
  const older = page.locator("table.activity tbody tr").nth(1);
  await expect(older.getByRole("cell", { name: "fake-client", exact: true })).toBeVisible();
  await expect(older.locator(".via")).toHaveCount(0);
  await expect(older.locator(".reason")).toHaveCount(0);
  expect(queries.at(-1)?.get("before")).toBe("2");

  await page.getByLabel("Outcome").selectOption("error");
  await expect.poll(() => queries.at(-1)?.get("outcome")).toBe("error");
  expect(queries.at(-1)?.get("before")).toBeNull();
  await page.getByLabel("Reason").selectOption("timed out");
  await expect.poll(() => queries.at(-1)?.get("reason")).toBe("timed out");

  // On a phone the page does not scroll sideways, and the filter is still reachable.
  for (const width of [320, 390]) {
    await page.setViewportSize({ width, height: 800 });
    await expect(page.getByLabel("Reason")).toBeVisible();
    const wide = await page.evaluate(
      () => document.documentElement.scrollWidth > document.documentElement.clientWidth,
    );
    expect(wide).toBe(false);
  }
});

function stubTool(name: string, override: "enabled" | "disabled" | null): Record<string, unknown> {
  return {
    name,
    title: name,
    description: `The ${name} tool.`,
    service: "fakearr",
    enabled: (override ?? "enabled") === "enabled",
    override,
    has_instance: true,
    requests: [],
  };
}

test("a tool's own setting is kept when the default moves", async ({ page }) => {
  const saved: unknown[] = [];
  await page.route(/\/api\/v1\/tools$/, async (route) => {
    if (route.request().method() === "PUT") {
      saved.push(route.request().postDataJSON());
    }
    await route.fulfill({
      contentType: "application/json",
      body: JSON.stringify({
        revision: "r1",
        default: "enabled",
        tools: [
          stubTool("pinned_off", "disabled"),
          stubTool("pinned_on", "enabled"),
          stubTool("follower", null),
        ],
      }),
    });
  });
  await toolsPage(page);
  await expect(page.getByLabel("Offer pinned_off")).not.toBeChecked();

  await page.getByLabel("New tools").selectOption("disabled");
  await expect(page.getByLabel("Offer follower")).not.toBeChecked();
  await expect(page.getByLabel("Offer pinned_on")).toBeChecked();
  await page.getByLabel("New tools").selectOption("enabled");
  await expect(page.getByLabel("Offer pinned_off")).not.toBeChecked();
  await expect(page.getByLabel("Offer follower")).toBeChecked();
  await expect(page.getByRole("button", { name: "Save" })).toBeDisabled();

  await page.getByLabel("New tools").selectOption("disabled");
  await page.getByRole("button", { name: "Save" }).click();
  await expect.poll(() => saved.length).toBe(1);
  expect(saved[0]).toEqual({
    revision: "r1",
    tools: { default: "disabled", overrides: { pinned_off: "disabled", pinned_on: "enabled" } },
  });
});

test("a flip the default then matches leaves nothing to save", async ({ page }) => {
  // #29: the tool showed what was saved, yet Save was enabled, to store an override equal to the
  // default.
  const saved: unknown[] = [];
  await page.route(/\/api\/v1\/tools$/, async (route) => {
    if (route.request().method() === "PUT") {
      saved.push(route.request().postDataJSON());
    }
    await route.fulfill({
      contentType: "application/json",
      body: JSON.stringify({
        revision: "r1",
        default: "enabled",
        tools: [stubTool("follower", null), stubTool("pinned_on", "enabled")],
      }),
    });
  });
  await toolsPage(page);
  const save = page.getByRole("button", { name: "Save" });
  const follower = page.getByRole("row", { name: /follower/ });

  await page.getByLabel("New tools").selectOption("disabled");
  await page.getByLabel("Offer follower").check();
  await expect(follower.getByText("own setting")).toBeVisible();
  await page.getByLabel("New tools").selectOption("enabled");
  await expect(page.getByLabel("Offer follower")).toBeChecked();
  await expect(follower.getByText("own setting")).toBeHidden();
  await expect(save).toBeDisabled();

  // The flip is still there if the default moves away again.
  await page.getByLabel("New tools").selectOption("disabled");
  await expect(page.getByLabel("Offer follower")).toBeChecked();
  await save.click();
  await expect.poll(() => saved.length).toBe(1);
  expect(saved[0]).toEqual({
    revision: "r1",
    tools: { default: "disabled", overrides: { follower: "enabled", pinned_on: "enabled" } },
  });
});

test("a slow answer to an earlier filter never replaces the current one", async ({ page }) => {
  let releaseSlow: () => void = () => undefined;
  const slow = new Promise<void>((resolve) => {
    releaseSlow = resolve;
  });
  let first = true;
  await page.route(/\/api\/v1\/activity\?/, async (route) => {
    const outcome = new URL(route.request().url()).searchParams.get("outcome");
    const isFirst = first;
    first = false;
    if (isFirst) {
      await slow;
    }
    await route.fulfill({
      contentType: "application/json",
      body: JSON.stringify({
        entries: [
          {
            id: isFirst ? 9 : 5,
            time: 1_700_000_000,
            client: isFirst ? "stale-client" : "fresh-client",
            tool: "stack_health",
            instance: null,
            arguments: "{}",
            outcome: outcome ?? "ok",
            duration_ms: 1,
            result_bytes: 1,
          },
        ],
        next_before: null,
        values: {
          tool: ["stack_health"],
          instance: [],
          outcome: ["error", "ok"],
          reason: [],
        },
      }),
    });
  });
  // The page's own outcome list is empty until the first answer: offer the filter by hand.
  await logIn(page);
  await page.goto("./#/activity");
  await page.getByLabel("Outcome").evaluate((select: HTMLSelectElement) => {
    select.add(new Option("error", "error"));
  });
  await page.getByLabel("Outcome").selectOption("error");
  await expect(page.getByRole("cell", { name: "fresh-client" })).toBeVisible();
  releaseSlow();
  await page.waitForTimeout(300);
  await expect(page.getByRole("cell", { name: "stale-client" })).toHaveCount(0);
  await expect(page.getByRole("cell", { name: "fresh-client" })).toBeVisible();
});

test("switches for tools MCParr does not have are removed after a confirmation", async ({
  page,
}) => {
  // #23: such a switch refused the whole config, and the page could not fix it. The broken
  // config.yaml is played by the browser; the server's own checks are tested in Python.
  const sent: unknown[] = [];
  let fixed = false;
  await page.route("**/api/v1/tools", async (route) => {
    if (fixed || route.request().method() !== "GET") {
      await route.continue();
      return;
    }
    await route.fulfill({
      json: {
        revision: null,
        error: "fix config.yaml first: config.yaml: tools.overrides names unknown tools",
        unknown_overrides: ["gone_tool", "old_tool"],
        config_revision: "rev-1",
        tools: [],
      },
    });
  });
  await page.route("**/api/v1/tools/drop-unknown", async (route) => {
    sent.push(route.request().postDataJSON());
    fixed = true;
    const url = route.request().url().replace("/drop-unknown", "");
    await route.fulfill({ response: await route.fetch({ method: "GET", url }) });
  });
  await toolsPage(page);
  const card = page.getByRole("region", { name: "Unknown tools" });
  await expect(card).toContainText("gone_tool, old_tool");
  // #225: while config.yaml is refused its default is not known, so none is shown.
  await expect(page.getByLabel("New tools")).toHaveValue("");
  await expect(page.getByLabel("New tools")).toBeDisabled();
  const remove = card.getByRole("button", { name: "Remove the unknown tools' switches" });
  await remove.click();
  await card.getByRole("button", { name: "Keep them" }).click();
  expect(sent).toEqual([]);
  await remove.click();
  await card.getByRole("button", { name: "Yes, remove" }).click();
  await expect(card).toBeHidden();
  await expect(page.getByLabel("Offer stack_health")).toBeVisible();
  await expect(page.getByLabel("New tools")).toHaveValue("enabled");
  expect(sent).toEqual([{ revision: "rev-1", names: ["gone_tool", "old_tool"] }]);
});

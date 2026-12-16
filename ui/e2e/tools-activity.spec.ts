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

test("the default for new tools moves every tool that follows it", async ({ page }) => {
  await toolsPage(page);
  await page.getByLabel("New tools").selectOption("disabled");
  await expect(page.getByLabel("Offer stack_health")).not.toBeChecked();
  await page.getByRole("button", { name: "Save" }).click();
  await expect.poll(configText).toMatch(/default: disabled/);

  await page.getByLabel("New tools").selectOption("enabled");
  await page.getByRole("button", { name: "Save" }).click();
  await expect.poll(configText).not.toMatch(/default: disabled/);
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
                fixed_body: {},
                free_body: [],
              },
            ],
          },
        ],
      }),
    });
  });
  await toolsPage(page);
  await expect(page.getByText("no enabled instance")).toBeVisible();
  await page.getByRole("button", { name: "1 request" }).click();
  const row = page.locator("table.requests").getByRole("row", { name: /\/api\/v3\/queue/ });
  await expect(row).toContainText("GET");
  await expect(row).toContainText('includeUnknown="false", page=…');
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
          },
        ],
        next_before: older ? null : 2,
        values: { tool: ["stack_health"], instance: [], outcome: ["error", "ok"] },
      }),
    });
  });
  await logIn(page);
  await page.getByRole("link", { name: "Activity" }).click();
  await expect(page.getByRole("heading", { name: "Activity" })).toBeVisible();
  await expect(page.getByText("<img src=x onerror=", { exact: false })).toBeVisible();
  await expect(page.locator("main img")).toHaveCount(0);
  await expect(page.getByRole("cell", { name: "2.0 KiB" })).toBeVisible();

  await page.getByRole("button", { name: "Load older calls" }).click();
  await expect(page.getByRole("cell", { name: "{}" })).toBeVisible();
  expect(queries.at(-1)?.get("before")).toBe("2");

  await page.getByLabel("Outcome").selectOption("error");
  await expect.poll(() => queries.at(-1)?.get("outcome")).toBe("error");
  expect(queries.at(-1)?.get("before")).toBeNull();
});

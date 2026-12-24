import { expect, test } from "@playwright/test";

import { logIn } from "./fake-api";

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
  await page.getByRole("navigation", { name: "Sections" }).getByRole("link", { name: "Activity" }).click();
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


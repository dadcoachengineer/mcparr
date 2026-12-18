import { expect, test } from "@playwright/test";

import { logIn } from "./fake-api";

// An open page whose server is upgraded under it offers a reload (#184). The server's version is
// changed in the status answer the page polls, the way an upgrade would change it.
test("a changed server version offers a reload", async ({ page }) => {
  await page.clock.install();
  await logIn(page);
  // The About section shows once the first status is read, and so the version this page loaded
  // with: a routed answer before then would become that version.
  await expect(page.getByRole("heading", { name: "About" })).toBeVisible();
  const banner = page.getByRole("status").filter({ hasText: "MCParr was updated" });
  await expect(banner).toHaveCount(0);

  await page.route("**/api/v1/system/status", async (route) => {
    const response = await route.fetch();
    const body = (await response.json()) as Record<string, unknown>;
    await route.fulfill({ response, json: { ...body, version: "9.9.9" } });
  });
  await page.clock.runFor(31_000);
  await expect(banner).toHaveText(/MCParr was updated to 9\.9\.9\. Reload to use the new version\./);

  await page.unroute("**/api/v1/system/status");
  await banner.getByRole("button", { name: "Reload" }).click();
  await expect(page.getByRole("heading", { name: "Status" })).toBeVisible();
  await expect(banner).toHaveCount(0);
});

test("an unchanged version or a failed poll offers no reload", async ({ page }) => {
  await page.clock.install();
  await logIn(page);
  const banner = page.getByRole("status").filter({ hasText: "MCParr was updated" });

  // A poll that fails, as during a restart, then one with the same version as before.
  await page.route("**/api/v1/system/status", (route) => route.abort());
  await page.clock.runFor(31_000);
  await page.unroute("**/api/v1/system/status");
  const polled = page.waitForResponse("**/api/v1/system/status");
  await page.clock.runFor(31_000);
  await polled;
  await expect(page.getByRole("heading", { name: "Status" })).toBeVisible();
  await expect(banner).toHaveCount(0);
});

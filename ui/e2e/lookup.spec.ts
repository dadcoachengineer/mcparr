import { expect, test } from "@playwright/test";

import { logIn } from "./fake-api";

// Lookup (#333, 4h) against the real server, which has given no numbers: the page explains itself,
// finds a marker in a pasted sentence at once, says why a number is not known, and works from the
// keyboard. The values themselves are tested in Python, with a real server process and two sessions.

test.describe("lookup", () => {
  test("a pasted sentence is looked up at once and an unknown number says why", async ({
    page,
  }) => {
    await logIn(page);
    await page.getByRole("link", { name: "Lookup" }).click();
    await expect(page.getByRole("heading", { name: "Lookup" })).toBeAttached();
    await expect(page.getByText("The assistant never gets the value.")).toBeVisible();
    const box = page.getByLabel("Marker, or a sentence that holds one");
    await box.fill("The assistant said [REDACTED-IP-3] refuses connections");
    await expect(page.getByRole("heading", { name: /\[REDACTED-IP-3\]/ })).toBeVisible();
    await expect(page.getByText("not given", { exact: true })).toBeVisible();
    await expect(page.getByText("probably ran against another MCParr server")).toBeVisible();
    await box.fill("ip 4");
    await expect(page.getByRole("heading", { name: /\[REDACTED-IP-4\]/ })).toBeVisible();
    await box.fill("hello");
    await expect(page.getByText("No marker with a number was found")).toBeVisible();
    await box.fill("[REDACTED-IP]");
    await expect(page.getByText("A marker with no number")).toBeVisible();
  });

  test("it works from the keyboard and Activity-style links fill the box", async ({ page }) => {
    await logIn(page);
    await page.goto("./#/lookup?m=%5BREDACTED-HOST-2%5D");
    const box = page.getByLabel("Marker, or a sentence that holds one");
    await expect(box).toHaveValue("[REDACTED-HOST-2]");
    await expect(page.getByRole("heading", { name: /\[REDACTED-HOST-2\]/ })).toBeVisible();
    await box.fill("");
    await box.focus();
    await page.keyboard.type("user 7");
    await page.keyboard.press("Enter");
    await expect(page.getByRole("heading", { name: /\[REDACTED-USER-7\]/ })).toBeVisible();
    await page.keyboard.press("Tab");
    await expect(page.getByRole("button", { name: "Look up" })).toBeFocused();
    await page.getByText("How the numbers work").click();
    await expect(page.getByText("opens nothing here")).toBeVisible();
  });
});

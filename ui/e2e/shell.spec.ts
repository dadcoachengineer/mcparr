import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";

import { expect, test } from "@playwright/test";

// One server, one data directory: the tests run in order, from first-run setup onwards.
test.describe.configure({ mode: "serial" });

const dataDir = process.env["MCPARR_E2E_DIR"] ?? "";
const tokenFile = join(dataDir, "setup-token");
const PASSWORD = "e2e-fake-password-0000";

test("first-run setup needs the token from the data directory", async ({ page }) => {
  await page.goto("./");
  await expect(page.getByRole("heading", { name: "Set up MCParr" })).toBeVisible();
  await page.getByLabel("Setup token").fill("not-the-token");
  await page.getByLabel("Username").fill("admin");
  await page.getByLabel("Password (12 characters or more)").fill(PASSWORD);
  await page.getByLabel("Repeat the password").fill(PASSWORD);
  await page.getByRole("button", { name: "Create administrator" }).click();
  await expect(page.getByRole("alert")).toHaveText("the setup token is wrong");

  const token = readFileSync(tokenFile, "utf8").trim();
  await page.getByLabel("Setup token").fill(token);
  await page.getByRole("button", { name: "Create administrator" }).click();
  await expect(page.getByRole("heading", { name: "Home" })).toBeVisible();
  await expect(page.getByText("Version")).toBeVisible();
  expect(existsSync(tokenFile)).toBe(false);
});

test("the setup page is gone once an administrator exists", async ({ request }) => {
  const response = await request.get("api/v1/setup");
  expect(response.status()).toBe(404);
});

test("login, the log, and logout", async ({ page }) => {
  await page.goto("./");
  await page.getByLabel("Username").fill("admin");
  await page.getByLabel("Password", { exact: true }).fill("wrong-password-000");
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page.getByRole("alert")).toHaveText("the username or password is wrong");

  await page.getByLabel("Password", { exact: true }).fill(PASSWORD);
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page.getByRole("heading", { name: "Home" })).toBeVisible();

  await page.getByRole("navigation", { name: "Sections" }).getByRole("link", { name: "Logs" }).click();
  await expect(page.getByRole("heading", { name: "Logs" })).toBeVisible();
  await expect(page.getByRole("cell", { name: "administrator logged in" }).first()).toBeVisible();
  await page.getByLabel("Level").selectOption("ERROR");
  await expect(page.getByRole("cell", { name: "administrator logged in" })).toHaveCount(0);

  await page.getByRole("button", { name: "Log out" }).click();
  await expect(page.getByRole("button", { name: "Log in" })).toBeVisible();
  await page.goto("./#/system/logs");
  await expect(page.getByRole("button", { name: "Log in" })).toBeVisible();
});

test("the theme switch cycles and is kept", async ({ page }) => {
  await page.goto("./");
  await page.getByLabel("Username").fill("admin");
  await page.getByLabel("Password", { exact: true }).fill(PASSWORD);
  await page.getByRole("button", { name: "Log in" }).click();
  const html = page.locator("html");
  await expect(html).toHaveAttribute("data-theme", "dark");
  await page.getByRole("button", { name: /Change theme/ }).click();
  await expect(html).toHaveAttribute("data-theme", "light");
  await page.reload();
  await expect(html).toHaveAttribute("data-theme", "light");
  // The mark keeps its teal; text on the light theme's dark sidebar takes a lighter shade to stay legible.
  await expect(page.locator(".brand .brand-mark")).toHaveCSS("color", "rgb(20, 184, 166)");
  await expect(page.locator(".nav-link.active")).toHaveCSS("color", "rgb(94, 234, 212)");
});

test("the page loads with no content security policy violation", async ({ page }) => {
  const violations: string[] = [];
  page.on("console", (message) => {
    if (message.type() === "error" && /Content Security Policy/i.test(message.text())) {
      violations.push(message.text());
    }
  });
  await page.goto("./");
  await expect(page.getByRole("button", { name: "Log in" })).toBeVisible();
  // Past the login too, on the pages every session sees first (#17).
  await page.getByLabel("Username").fill("admin");
  await page.getByLabel("Password", { exact: true }).fill(PASSWORD);
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page.getByRole("heading", { name: "System" })).toBeVisible();
  await page.getByRole("navigation", { name: "Sections" }).getByRole("link", { name: "Home" }).click();
  await expect(page.getByRole("heading", { name: "Home" })).toBeVisible();
  await page.getByRole("navigation", { name: "Sections" }).getByRole("link", { name: "Logs" }).click();
  await expect(page.getByRole("cell", { name: "administrator logged in" }).first()).toBeVisible();
  expect(violations).toEqual([]);
});

test("a kept light theme applies before the interface's own script runs", async ({ page }) => {
  // #17: the theme was applied after the first paint, so a light theme showed dark for a moment.
  // With the interface's script held back, only the early theme script can have set it.
  await page.addInitScript(() => window.localStorage.setItem("mcparr.theme", "light"));
  await page.route("**/assets/*.js", (route) => route.abort());
  await page.goto("./");
  await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
});

test("the page names MCParr's own icon, and the server sends it as SVG", async ({ page, request }) => {
  await page.goto("./");
  await expect(page.locator('link[rel="icon"]')).toHaveAttribute("href", "./favicon.svg");
  await expect(page.locator(".auth-panel .brand-mark")).toBeVisible();
  const response = await request.get("favicon.svg");
  expect(response.status()).toBe(200);
  expect(response.headers()["content-type"]).toContain("image/svg+xml");
  expect(await response.text()).toContain("<title>MCParr</title>");
});

test("blocked storage leaves the interface working, without keeping a choice", async ({
  page,
}) => {
  // A browser that blocks site storage throws on any use of localStorage, even a read (#17, #31).
  await page.addInitScript(() => {
    Object.defineProperty(window, "localStorage", {
      get() {
        throw new DOMException("storage is blocked", "SecurityError");
      },
    });
  });
  await page.goto("./");
  await page.getByLabel("Username").fill("admin");
  await page.getByLabel("Password", { exact: true }).fill(PASSWORD);
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page.getByRole("heading", { name: "Home" })).toBeVisible();
  const html = page.locator("html");
  await expect(html).toHaveAttribute("data-theme", "dark");
  await page.getByRole("button", { name: /Change theme/ }).click();
  await expect(html).toHaveAttribute("data-theme", "light");
  await page.getByRole("navigation", { name: "Sections" }).getByRole("link", { name: "Instances" }).click();
  await page.getByRole("button", { name: "Show advanced" }).click();
  await expect(page.getByRole("button", { name: "Show advanced" })).toHaveAttribute(
    "aria-pressed",
    "true",
  );
  await page.reload();
  await expect(html).toHaveAttribute("data-theme", "dark");
});

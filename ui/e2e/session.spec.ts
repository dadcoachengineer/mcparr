import { expect, test } from "./test";

import { logIn, PASSWORD } from "./fake-api";

// How the logged-in page meets a server that fails or a session that ends (#17). Failures are
// routed in the browser; the server itself stays up.

test("a failed status poll keeps the page and shows the error until the next poll", async ({
  page,
}) => {
  await page.clock.install();
  await logIn(page);
  // Shown once the first status is read. The heading above it shows before then, and a first
  // answer that came after the failed poll's would take the error away again.
  await expect(page.getByText("Running since")).toBeVisible();

  // During a restart, the status and the session check both fail without a 401.
  await page.route("**/api/v1/system/status", (route) =>
    route.fulfill({ status: 503, json: { error: "unavailable" } }),
  );
  await page.route("**/api/v1/session", (route) => route.abort());
  await page.clock.runFor(31_000);
  await expect(page.getByText("the status could not be loaded")).toBeVisible();
  await expect(page.getByRole("heading", { name: "Home" })).toBeVisible();
  await expect(page.getByText("MCParr cannot be reached")).toHaveCount(0);

  await page.unroute("**/api/v1/system/status");
  await page.unroute("**/api/v1/session");
  await page.clock.runFor(31_000);
  await expect(page.getByText("the status could not be loaded")).toHaveCount(0);
  await expect(page.getByRole("heading", { name: "System" })).toBeVisible();
});

test("a 401 while the page is in use goes back to the login", async ({ page }) => {
  await logIn(page);
  await page.getByRole("navigation", { name: "Sections" }).getByRole("link", { name: "Logs" }).click();
  await expect(page.getByRole("heading", { name: "Logs" })).toBeVisible();

  // The session ended elsewhere: the next request is refused for want of a login.
  await page.route("**/api/v1/system/logs?**", (route) =>
    route.fulfill({ status: 401, json: { error: "login required" } }),
  );
  await page.getByLabel("Level").selectOption("ERROR");
  await expect(page.getByRole("button", { name: "Log in" })).toBeVisible();
});

test("a page that cannot reach MCParr at load tries again, and on request", async ({ page }) => {
  await page.clock.install();
  await page.route("**/api/v1/session", (route) => route.abort());
  await page.goto("./");
  await expect(page.getByRole("alert")).toHaveText(/MCParr cannot be reached/);

  // A click tries again at once; while the server is still away, the page says so again.
  await page.getByRole("button", { name: "Try again" }).click();
  await expect(page.getByRole("alert")).toHaveText(/MCParr cannot be reached/);

  // Back again: the next timed try finds the login.
  await page.unroute("**/api/v1/session");
  await page.clock.runFor(11_000);
  await expect(page.getByRole("button", { name: "Log in" })).toBeVisible();
});

test("a slower answer for the level shown before is not added to the new level's", async ({
  page,
}) => {
  await logIn(page);
  // Hold the first answer for "info and above", which lists the administrator's login.
  let release = (): void => undefined;
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  let first = true;
  await page.route("**/api/v1/system/logs?**", async (route) => {
    const info = new URL(route.request().url()).searchParams.get("level") === "INFO";
    if (info && first) {
      first = false;
      await held;
    }
    await route.continue();
  });
  await page.getByRole("navigation", { name: "Sections" }).getByRole("link", { name: "Logs" }).click();
  await expect(page.getByRole("heading", { name: "Logs" })).toBeVisible();
  await page.getByLabel("Level").selectOption("CRITICAL");
  await expect(page.getByText("No log records at this level.")).toBeVisible();

  const late = page.waitForResponse(
    (response) => response.url().includes("level=INFO") && response.status() === 200,
  );
  release();
  await late;
  await expect(page.getByRole("cell", { name: "administrator logged in" })).toHaveCount(0);
  await expect(page.getByText("No log records at this level.")).toBeVisible();
});

test("a level the page does not know is shown plainly, with no class of its own", async ({
  page,
}) => {
  // #17: the level went into a class name as sent; only the five known levels have a class.
  await logIn(page);
  await page.route("**/api/v1/system/logs?**", async (route) => {
    const response = await route.fetch();
    const body = (await response.json()) as { records: { level: string }[] };
    for (const record of body.records) {
      record.level = "BOGUS error";
    }
    await route.fulfill({ response, json: body });
  });
  await page.getByRole("navigation", { name: "Sections" }).getByRole("link", { name: "Logs" }).click();
  const shown = page.locator(".level").first();
  await expect(shown).toHaveText("bogus error");
  await expect(shown).toHaveAttribute("class", "level ");
});

test("a status poll refused for want of a login leaves no error for the next login", async ({
  page,
}) => {
  // #217 review: the 401 also set the status error, which showed again after logging back in.
  await page.clock.install();
  await logIn(page);
  await page.route("**/api/v1/system/status", (route) =>
    route.fulfill({ status: 401, json: { error: "login required" } }),
  );
  await page.clock.runFor(31_000);
  await expect(page.getByRole("button", { name: "Log in" })).toBeVisible();

  // Logged in again, with the first status answer held back.
  await page.unroute("**/api/v1/system/status");
  let release = (): void => undefined;
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  await page.route("**/api/v1/system/status", async (route) => {
    await held;
    await route.continue();
  });
  try {
    await page.getByLabel("Username").fill("admin");
    await page.getByLabel("Password", { exact: true }).fill(PASSWORD);
    await page.getByRole("button", { name: "Log in" }).click();
    await expect(page.getByRole("heading", { name: "Home" })).toBeVisible();
    await expect(page.getByText("the status could not be loaded")).toHaveCount(0);
  } finally {
    release();
  }
});

test("a session found at a reload, then ended, goes back to the login", async ({ page }) => {
  await logIn(page);
  await page.goto("./#/system/logs");
  await page.reload();
  await expect(page.getByRole("heading", { name: "Logs" })).toBeAttached();
  await page.route("**/api/v1/system/logs?**", (route) =>
    route.fulfill({ status: 401, json: { error: "login required" } }),
  );
  await page.getByLabel("Level").selectOption("ERROR");
  await expect(page.getByRole("button", { name: "Log in" })).toBeVisible();
});

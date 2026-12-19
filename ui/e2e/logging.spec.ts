import { readFileSync } from "node:fs";
import { createServer, type Server } from "node:net";
import { join } from "node:path";

import { expect, type Locator, type Page, test } from "@playwright/test";

import { logIn, PASSWORD } from "./fake-api";

// Settings, Logging against the real server, with a local TCP syslog collector for the Test button.

const dataDir = process.env["MCPARR_E2E_DIR"] ?? "";

function configText(): string {
  return readFileSync(join(dataDir, "config.yaml"), "utf8");
}

interface Collector {
  port: number;
  received: () => string;
  close: () => Promise<void>;
}

async function collector(): Promise<Collector> {
  let text = "";
  const server: Server = createServer((socket) => {
    socket.on("data", (chunk: Buffer) => {
      text += chunk.toString("utf8");
    });
    socket.on("error", () => socket.destroy());
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const address = server.address();
  const port = typeof address === "object" && address !== null ? address.port : 0;
  return {
    port,
    received: () => text,
    close: () =>
      new Promise<void>((resolve) => {
        server.close(() => resolve());
        server.unref();
      }),
  };
}

async function logging(page: Page): Promise<void> {
  await logIn(page);
  await page.getByRole("link", { name: "Logging" }).click();
  await expect(page.getByRole("heading", { name: "Logging" })).toBeVisible();
}

function editor(page: Page): Locator {
  return page.getByRole("dialog");
}

async function settle(page: Page): Promise<void> {
  await expect(page.locator("#destination-form")).toHaveAttribute("aria-busy", "false");
}

test("a destination is added with the password, tested, switched off and removed", async ({
  page,
}) => {
  const collected = await collector();
  try {
    await logging(page);
    await expect(page.getByText("No log export destinations")).toBeVisible();

    await page.getByRole("button", { name: "Add destination" }).click();
    const form = editor(page);
    await form.getByLabel("Name", { exact: true }).fill("collector");
    await form.getByLabel("Host", { exact: true }).fill("127.0.0.1");
    await form.getByLabel("Transport").selectOption("tcp");
    await form.getByLabel("Port", { exact: true }).fill(String(collected.port));

    // A Test of a destination not yet saved asks for the password; Enter in it repeats the Test.
    await form.getByRole("button", { name: "Test" }).click();
    await expect(form.getByText("sending logs to a new destination needs your")).toBeVisible();
    await form.getByLabel("Your password").fill(PASSWORD);
    await form.getByLabel("Your password").press("Enter");
    await expect(editor(page).getByRole("status")).toHaveText("Test message sent");
    await expect.poll(collected.received).toContain("MCParr log export test message");
    expect(configText()).not.toMatch(/log_export/);

    // A Test asks for the password again; a click on Save then saves, and tests nothing.
    await form.getByRole("button", { name: "Test" }).click();
    await expect(form.getByLabel("Your password")).toBeVisible();
    await form.getByLabel("Your password").fill("not-the-password-0000");
    await form.getByRole("button", { name: "Save" }).click();
    // A wrong password asks again, with nothing written.
    await expect(form.getByText("the password is wrong")).toBeVisible();
    expect(configText()).not.toMatch(/log_export/);
    await form.getByLabel("Your password").fill(PASSWORD);
    await form.getByRole("button", { name: "Save" }).click();
    await expect(editor(page)).toBeHidden();
    await expect.poll(configText).toMatch(/log_export:/);
    expect(configText()).toMatch(`port: ${collected.port}`);
    expect(collected.received().match(/MCParr log export test message/g)).toHaveLength(1);
    const card = page.getByRole("button", { name: /collector/ });
    await expect(card).toContainText(`tcp://127.0.0.1:${collected.port}`);

    // Switching it off needs no password.
    await card.click();
    await editor(page).getByLabel("Enabled").uncheck();
    await editor(page).getByRole("button", { name: "Save" }).click();
    await expect(editor(page)).toBeHidden();
    await expect.poll(configText).toMatch(/enabled: false/);
    await expect(card).toContainText("disabled");

    // Nor does removing it.
    await card.click();
    await editor(page).getByRole("button", { name: "Delete" }).click();
    await editor(page).getByRole("button", { name: "Yes, delete" }).click();
    await expect(editor(page)).toBeHidden();
    await expect.poll(configText).not.toMatch(/log_export/);
    await expect(page.getByText("No log export destinations")).toBeVisible();
  } finally {
    await collected.close();
  }
});

async function newDestination(page: Page, port: number): Promise<Locator> {
  await logging(page);
  await page.getByRole("button", { name: "Add destination" }).click();
  const form = editor(page);
  await form.getByLabel("Name", { exact: true }).fill("collector");
  await form.getByLabel("Host", { exact: true }).fill("127.0.0.1");
  await form.getByLabel("Transport").selectOption("tcp");
  await form.getByLabel("Port", { exact: true }).fill(String(port));
  return form;
}

test("a Save after a Test the password confirmed asks for it no second time", async ({ page }) => {
  // #38: the password was asked for the Test, then again for the Save.
  const collected = await collector();
  try {
    const form = await newDestination(page, collected.port);
    await form.getByRole("button", { name: "Test" }).click();
    await form.getByLabel("Your password").fill(PASSWORD);
    await form.getByLabel("Your password").press("Enter");
    await expect(form.getByRole("status")).toHaveText("Test message sent");
    await expect(form.getByLabel("Your password")).toBeHidden();
    await form.getByRole("button", { name: "Save" }).click();
    await expect(editor(page)).toBeHidden();
    await expect.poll(configText).toMatch(`port: ${collected.port}`);
    // Put it back as the other tests expect it: no destination.
    await page.getByRole("button", { name: /collector/ }).click();
    await editor(page).getByRole("button", { name: "Delete" }).click();
    await editor(page).getByRole("button", { name: "Yes, delete" }).click();
    await expect.poll(configText).not.toMatch(/log_export/);
  } finally {
    await collected.close();
  }
});

test("Escape asks before it discards a destination being added", async ({ page }) => {
  const form = await newDestination(page, 9);
  await page.keyboard.press("Escape");
  await expect(form.getByRole("alert")).toContainText("Discard your changes?");
  await form.getByRole("button", { name: "Keep editing" }).click();
  await expect(form.getByLabel("Name", { exact: true })).toHaveValue("collector");
  await page.keyboard.press("Escape");
  await form.getByRole("button", { name: "Discard" }).click();
  await expect(form).toBeHidden();
  await expect(page.getByRole("button", { name: "Add destination" })).toBeFocused();
});

test("a held Enter sends one Test while one is under way", async ({ page }) => {
  // #38: each repeated Enter in the password field sent another Test.
  let tests = 0;
  let release: () => void = () => undefined;
  const answered = new Promise<void>((resolve) => {
    release = resolve;
  });
  await page.route(/\/api\/v1\/settings\/logging\/test$/, async (route) => {
    tests += 1;
    if (tests === 1) {
      await route.fulfill({
        status: 403,
        contentType: "application/json",
        body: JSON.stringify({ error: "needs your password", password_required: true }),
      });
      return;
    }
    await answered;
    await route.fulfill({ contentType: "application/json", body: JSON.stringify({ ok: true }) });
  });
  const form = await newDestination(page, 1514);
  await form.getByRole("button", { name: "Test" }).click();
  const password = form.getByLabel("Your password");
  await password.fill(PASSWORD);
  for (let i = 0; i < 5; i += 1) {
    await password.press("Enter");
  }
  await expect.poll(() => tests).toBe(2);
  release();
  await expect(form.getByRole("status")).toHaveText("Test message sent");
  expect(tests).toBe(2);
});

test("Enter repeats the last action tried, even one refused in the form", async ({ page }) => {
  // #38: after a Test asked for the password, a Save refused for a field left Enter on Test.
  let tests = 0;
  await page.route(/\/api\/v1\/settings\/logging\/test$/, async (route) => {
    tests += 1;
    await route.fulfill({
      status: 403,
      contentType: "application/json",
      body: JSON.stringify({ error: "a new destination needs your password", password_required: true }),
    });
  });
  const form = await newDestination(page, 1514);
  await form.getByRole("button", { name: "Test" }).click();
  await expect(form.getByLabel("Your password")).toBeVisible();
  await form.getByLabel("Port", { exact: true }).fill("99999");
  await form.getByLabel("Your password").fill(PASSWORD);
  await form.getByRole("button", { name: "Save" }).click();
  await expect(form.getByRole("alert")).toContainText("Port");
  await form.getByLabel("Port", { exact: true }).fill("1514");
  await form.getByLabel("Your password").fill(PASSWORD);
  await form.getByLabel("Your password").press("Enter");
  await expect(editor(page)).toBeHidden();
  await expect.poll(configText).toMatch(/port: 1514/);
  expect(tests).toBe(1);
  await page.getByRole("button", { name: /collector/ }).click();
  await editor(page).getByRole("button", { name: "Delete" }).click();
  await editor(page).getByRole("button", { name: "Yes, delete" }).click();
  await expect.poll(configText).not.toMatch(/log_export/);
});

test("a bad value is refused, with the field named", async ({ page }) => {
  await logging(page);
  await page.getByRole("button", { name: "Add destination" }).click();
  const form = editor(page);
  await form.getByLabel("Name", { exact: true }).fill("collector");
  await form.getByLabel("Host", { exact: true }).fill("127.0.0.1");
  await form.getByLabel("Port", { exact: true }).fill("70000");
  await form.getByRole("button", { name: "Save" }).click();
  await expect(editor(page).getByRole("alert")).toHaveText(
    "Port must be a whole number from 1 to 65535",
  );

  await form.getByLabel("Port", { exact: true }).fill("");
  await form.getByLabel("Host", { exact: true }).fill("http://192.0.2.20");
  await form.getByRole("button", { name: "Save" }).click();
  await settle(page);
  await expect(editor(page).getByRole("alert")).toContainText("host");
  expect(configText()).not.toMatch(/log_export/);
});

test("TLS always uses octet counting and offers the certificate settings", async ({ page }) => {
  await logging(page);
  await page.getByRole("button", { name: "Add destination" }).click();
  const form = editor(page);
  await expect(form.getByLabel("Framing")).toBeHidden();
  await form.getByLabel("Transport").selectOption("tls");
  await expect(form.getByLabel("Framing")).toBeDisabled();
  await expect(form.getByLabel("Framing")).toHaveValue("octet-counting");
  const port = form.getByLabel("Port", { exact: true });
  await expect(port).toHaveAttribute("placeholder", "default (6514)");
  await expect(form.getByLabel("Check the collector's certificate and name")).toBeChecked();
  await form.getByRole("button", { name: "Cancel" }).click();
  await expect(editor(page)).toBeHidden();
});

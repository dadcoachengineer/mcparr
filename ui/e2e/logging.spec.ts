import { readFileSync } from "node:fs";
import { createServer, type Server, type Socket } from "node:net";
import { join } from "node:path";

import type { Locator, Page } from "@playwright/test";
import { expect, test } from "./test";

import { logIn } from "./fake-api";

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
  // MCParr keeps its connection to a saved destination open, and a server waits for its
  // connections to end before it closes: they are ended with it, or a test that leaves a
  // destination saved waits for its timeout.
  const open = new Set<Socket>();
  const server: Server = createServer((socket) => {
    open.add(socket);
    socket.on("close", () => open.delete(socket));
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
        open.forEach((socket) => socket.destroy());
      }),
  };
}

async function logging(page: Page): Promise<void> {
  await logIn(page);
  await page.getByRole("navigation", { name: "Sections" }).getByRole("link", { name: "Logging" }).click();
  await expect(page.getByRole("heading", { name: "Logging" })).toBeVisible();
}

function editor(page: Page): Locator {
  return page.getByRole("dialog");
}

async function settle(page: Page): Promise<void> {
  await expect(page.locator("#destination-form")).toHaveAttribute("aria-busy", "false");
}

test("a destination is tested, added, switched off and removed with no password", async ({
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

    // A Test of a destination not yet saved sends at once, and writes nothing.
    await form.getByRole("button", { name: "Test" }).click();
    await expect(editor(page).getByRole("status")).toHaveText("Test message sent");
    await expect.poll(collected.received).toContain("MCParr log export test message");
    expect(configText()).not.toMatch(/log_export/);
    await expect(form.getByLabel("Your password")).toHaveCount(0);

    await form.getByRole("button", { name: "Save" }).click();
    await expect(editor(page)).toBeHidden();
    await expect.poll(configText).toMatch(/log_export:/);
    expect(configText()).toMatch(`port: ${collected.port}`);
    expect(collected.received().match(/MCParr log export test message/g)).toHaveLength(1);
    const card = page.getByRole("button", { name: /collector/ });
    await expect(card).toContainText(`tcp://127.0.0.1:${collected.port}`);

    // Switching it off applies when it is saved.
    await card.click();
    await editor(page).getByLabel("Enabled").uncheck();
    await editor(page).getByRole("button", { name: "Save" }).click();
    await expect(editor(page)).toBeHidden();
    await expect.poll(configText).toMatch(/enabled: false/);
    await expect(card).toContainText("disabled");

    // So does removing it.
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

test("a double click on Test sends one Test while one is under way", async ({ page }) => {
  // #38: a Test repeated while one is under way sent another.
  let tests = 0;
  let release: () => void = () => undefined;
  const answered = new Promise<void>((resolve) => {
    release = resolve;
  });
  await page.route(/\/api\/v1\/settings\/logging\/test$/, async (route) => {
    tests += 1;
    await answered;
    await route.fulfill({ contentType: "application/json", body: JSON.stringify({ ok: true }) });
  });
  const form = await newDestination(page, 1514);
  await form.getByRole("button", { name: "Test" }).dblclick();
  await expect.poll(() => tests).toBe(1);
  release();
  await expect(form.getByRole("status")).toHaveText("Test message sent");
  expect(tests).toBe(1);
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

test("a destination saved and not yet in force says so, and a Test keeps the note", async ({
  page,
}) => {
  // #530: the answer of the save says it is written and not in force.
  await page.route(/\/api\/v1\/settings\/logging$/, async (route) => {
    if (route.request().method() !== "PUT") {
      await route.fallback();
      return;
    }
    const real = await route.fetch();
    await route.fulfill({ response: real, json: { ...(await real.json()), applied: false } });
  });
  const collected = await collector();
  try {
    await logging(page);
    await page.getByRole("button", { name: "Add destination" }).click();
    const form = editor(page);
    await form.getByLabel("Name", { exact: true }).fill("collector");
    await form.getByLabel("Host", { exact: true }).fill("127.0.0.1");
    await form.getByLabel("Transport").selectOption("tcp");
    await form.getByLabel("Port", { exact: true }).fill(String(collected.port));
    await form.getByRole("button", { name: "Save" }).click();
    await expect(editor(page)).toBeHidden();
    await expect(page.getByText("Saved, but it was not applied right away")).toHaveCount(1);
    await page.getByRole("button", { name: /collector/ }).click();
    await editor(page).getByRole("button", { name: "Test" }).click();
    await expect(editor(page).getByRole("status")).toHaveText("Test message sent");
    await expect(page.getByText("Saved, but it was not applied right away")).toHaveCount(1);
    // The destination is removed again, so that the next test starts as this one did.
    await editor(page).getByRole("button", { name: "Delete" }).click();
    await editor(page).getByRole("button", { name: "Yes, delete" }).click();
    await expect(page.getByText("No log export destinations")).toBeVisible();
  } finally {
    await collected.close();
  }
});

test("a form with typed changes asks before the page is left, and one with none does not", async ({
  page,
}) => {
  // #463: the question is the one every page with a Save asks.
  const asked: string[] = [];
  page.on("dialog", (dialog) => {
    asked.push(dialog.message());
    void dialog.dismiss();
  });
  await logging(page);
  await page.getByRole("button", { name: "Add destination" }).click();
  const form = editor(page);
  await page.evaluate(() => {
    window.location.hash = "#/home";
  });
  await expect(page).toHaveURL(/#\/home$/);
  expect(asked).toEqual([]);

  await page.goto("./#/settings/logging");
  await page.getByRole("button", { name: "Add destination" }).click();
  await form.getByLabel("Name", { exact: true }).fill("collector");
  await page.evaluate(() => {
    window.location.hash = "#/home";
  });
  await expect.poll(() => asked).toEqual(["You have unsaved changes. Leave this page and lose them?"]);
  await expect(page).toHaveURL(/#\/settings\/logging$/);
  await expect(form.getByLabel("Name", { exact: true })).toHaveValue("collector");
});

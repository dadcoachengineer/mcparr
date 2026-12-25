import { readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";

import type { Locator, Page } from "@playwright/test";
import { expect, test } from "./test";

import { FakeInstances, logIn } from "./fake-api";

// #385: on a screen 320 pixels wide a dialog's footer buttons ran past the dialog's edge and Save
// was cut off. Each button is measured against the dialog's own box, in every state a footer takes,
// at the narrowest width the interface supports and again at 390, where two of the four cases
// that fail without the change are.

const dataDir = process.env["MCPARR_E2E_DIR"] ?? "";
const WIDTHS = [320, 390];
const CONFIG = join(dataDir, "config.yaml");

// Every visible button of `scope` that lies, in whole or in part, outside `frame` or the window.
async function strays(scope: Locator, frame: Locator): Promise<string[]> {
  const box = await frame.boundingBox();
  expect(box).not.toBeNull();
  const edge = box as { x: number; width: number };
  return scope.getByRole("button").evaluateAll(
    (buttons, [left, right]) =>
      buttons
        .map((button) => ({
          name: (button.textContent ?? "").trim(),
          rect: button.getBoundingClientRect(),
        }))
        .filter(
          ({ rect }) =>
            rect.width > 0 &&
            (rect.left < (left as number) - 0.5 ||
              rect.right > (right as number) + 0.5 ||
              rect.right > window.innerWidth + 0.5),
        )
        .map(({ name, rect }) => `${name}: ${rect.left.toFixed(0)}..${rect.right.toFixed(0)}`),
    [edge.x, edge.x + edge.width],
  );
}

async function fits(dialog: Locator): Promise<void> {
  await expect(dialog.locator(".modal-footer")).toBeVisible();
  expect(await strays(dialog.locator(".modal-footer"), dialog)).toEqual([]);
}

async function noSidewaysScroll(page: Page): Promise<void> {
  const wide = await page.evaluate(
    () => document.documentElement.scrollWidth > document.documentElement.clientWidth,
  );
  expect(wide).toBe(false);
}

for (const width of WIDTHS) {
  test.describe(`at ${width} pixels`, () => {
    test.use({ viewport: { width, height: 700 } });
    // The destination test writes config.yaml; whatever it leaves is put back.
    let original = "";
    test.beforeEach(() => {
      original = readFileSync(CONFIG, "utf8");
    });
    test.afterEach(() => {
      writeFileSync(CONFIG, original);
    });

    test("an instance's footer stays inside its dialog, asking too", async ({ page }) => {
      const fake = new FakeInstances();
      fake.instances = [
        {
          kind: "fakearr",
          name: "main",
          url: "http://192.0.2.10:8989",
          enabled: true,
          credential: { api_key: { source: "stored", set: true } },
          options: { timeout: 30, mode: "fast", verbose: false },
          confirmed: true,
        },
      ];
      await fake.install(page);
      await logIn(page);
      await page.goto("./#/instances");
      await page.getByRole("button", { name: /main/ }).click();
      const dialog = page.getByRole("dialog", { name: "Edit main" });
      await fits(dialog);

      await dialog.getByRole("button", { name: "Delete" }).click();
      await expect(dialog.getByText("Delete main?")).toBeVisible();
      await fits(dialog);
      await dialog.getByRole("button", { name: "Keep it" }).click();

      await dialog.getByLabel("Timeout (optional)").fill("31");
      await page.keyboard.press("Escape");
      await expect(dialog.getByText("Discard your changes?")).toBeVisible();
      await fits(dialog);
    });

    test("a log destination's footer stays inside its dialog", async ({ page }) => {
      await logIn(page);
      await page.getByRole("navigation", { name: "Sections" }).getByRole("link", { name: "Logging" }).click();
      await page.getByRole("button", { name: "Add destination" }).click();
      const form = page.getByRole("dialog");
      await form.getByLabel("Name", { exact: true }).fill("narrow");
      await form.getByLabel("Host", { exact: true }).fill("192.0.2.20");
      await fits(form);
      await form.getByRole("button", { name: "Save" }).click();
      await expect(form).toBeHidden();
      await page.getByRole("button", { name: /narrow/ }).click();
      await fits(form);
      await form.getByRole("button", { name: "Delete" }).click();
      await expect(form.getByText("Delete narrow?")).toBeVisible();
      await fits(form);
      await form.getByRole("button", { name: "Yes, delete" }).click();
      await expect(form).toBeHidden();
      expect(readFileSync(CONFIG, "utf8")).not.toMatch(/narrow/);
    });

    test("Tools and Masking and Lookup keep their buttons on the screen", async ({ page }) => {
      await logIn(page);
      for (const name of ["Tools and Masking", "Lookup"]) {
        await page.getByRole("navigation", { name: "Sections" }).getByRole("link", { name }).click();
        await expect(page.getByRole("heading", { name })).toBeAttached();
        await page.getByRole("navigation", { name: "Sections" }).getByRole("link", { name }).waitFor();
        expect(await strays(page.locator("main"), page.locator("body"))).toEqual([]);
        await noSidewaysScroll(page);
      }
    });
  });
}

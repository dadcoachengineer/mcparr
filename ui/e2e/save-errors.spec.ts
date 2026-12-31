import type { Locator, Page } from "@playwright/test";

import { FakeInstances, logIn } from "./fake-api";
import { expect, test } from "./test";

// Every way a Save can fail says why beside the Save button, in view with no scrolling, once, and
// as the dialog's one alert. The same footer holds the line about a login a Save would remove.

const SAVED = {
  kind: "fakearr",
  name: "main",
  url: "http://192.0.2.10:8989",
  enabled: true,
  credential: { api_key: { source: "stored", set: true } },
  options: {},
  confirmed: true,
};

const SIZES = [
  { width: 1280, height: 720 },
  { width: 390, height: 844 },
];

interface Failure {
  name: string;
  // Makes the next Save fail, and says what the footer then reads.
  arrange: (page: Page, fake: FakeInstances, dialog: Locator) => Promise<string>;
}

type Problem = [field: string, key: string | null, message: string];

function refused(status: number, error: string, problems: Problem[] = []) {
  const named = problems.map(([field, key, message]) => ({ field, key, message }));
  const about = named[0] === undefined ? {} : { field: named[0].field, problems: named };
  return { status, body: { error, ...about } };
}

function server(name: string, status: number, problems: Problem[], says: string): Failure {
  return {
    name,
    arrange: async (_page, fake) => {
      fake.refuse = refused(status, problems[0]?.[2] ?? says, problems);
      return says;
    },
  };
}

const FAILURES: Failure[] = [
  server("one field", 400, [["url", null, "The URL is not right."]], "The URL is not right."),
  server(
    "two fields",
    400,
    [
      ["url", null, "The URL is not right."],
      ["options", "timeout", "Timeout: too long"],
    ],
    "2 fields need a change.",
  ),
  server(
    "the credential as a whole",
    400,
    [["credential", null, "Give one credential."]],
    "Give one credential.",
  ),
  server("the id", 400, [["name", null, "Instance name used twice"]], "Instance name used twice"),
  server(
    "the friendly name",
    400,
    [["friendly_name", null, "Another instance has this friendly name."]],
    "Another instance has this friendly name.",
  ),
  server("a refusal of no field", 422, [], "the credential file would be too large"),
  {
    name: "a stale page",
    arrange: async (_page, fake) => {
      fake.revision = "r9";
      return "config.yaml changed since this page loaded. Close this form and refresh the page.";
    },
  },
  {
    name: "a server error",
    arrange: async (page) => {
      await page.route(/\/api\/v1\/instances\/main$/, (route) =>
        route.fulfill({ status: 500, contentType: "text/plain", body: "boom" }),
      );
      return "request failed (500)";
    },
  },
  {
    name: "no connection",
    arrange: async (page) => {
      await page.route(/\/api\/v1\/instances\/main$/, (route) => route.abort());
      return "MCParr cannot be reached";
    },
  },
  {
    name: "a field the page refuses itself",
    arrange: async (_page, _fake, dialog) => {
      await dialog.getByLabel("URL").fill("");
      return "A URL is required for this app.";
    },
  },
];

async function openEditor(page: Page, fake: FakeInstances): Promise<Locator> {
  await fake.install(page);
  await logIn(page);
  await page.evaluate(() => window.localStorage.setItem("mcparr.instances.advanced", "true"));
  await page.goto("./#/instances");
  await page.reload();
  await page.getByRole("button", { name: /main/ }).click();
  return page.getByRole("dialog", { name: "Edit main" });
}

// In the window where the dialog is scrolled to its top, so with no scrolling.
async function inViewBesideSave(page: Page, dialog: Locator, said: Locator): Promise<void> {
  await page.locator(".modal-backdrop").evaluate((backdrop) => backdrop.scrollTo(0, 0));
  const save = dialog.getByRole("button", { name: "Save" });
  await expect(said).toBeInViewport({ ratio: 1 });
  await expect(save).toBeInViewport({ ratio: 1 });
  const above = (await said.boundingBox())!;
  const button = (await save.boundingBox())!;
  expect(above.y + above.height).toBeLessThanOrEqual(button.y);
}

for (const size of SIZES) {
  for (const failure of FAILURES) {
    test(`${failure.name}: said beside Save at ${size.width}x${size.height}`, async ({ page }) => {
      await page.setViewportSize(size);
      const fake = new FakeInstances();
      fake.instances = [SAVED];
      const dialog = await openEditor(page, fake);
      const says = await failure.arrange(page, fake, dialog);
      await dialog.getByRole("button", { name: "Save" }).click();

      const footer = dialog.locator(".modal-footer");
      const alert = dialog.getByRole("alert");
      await expect(alert).toHaveCount(1);
      await expect(footer.getByRole("alert")).toHaveText(says);
      await inViewBesideSave(page, dialog, alert);
      // The dialog's body keeps the field's own sentence, and no second copy of another.
      const body = dialog.locator(".modal-body");
      await expect(body.locator(".error")).toHaveCount(0);
    });
  }

  test(`a refusal of fields since changed: said beside Save at ${size.width}x${size.height}`, async ({
    page,
  }) => {
    await page.setViewportSize(size);
    const fake = new FakeInstances();
    fake.instances = [SAVED];
    const dialog = await openEditor(page, fake);
    fake.refuse = refused(400, "The URL is not right.", [["url", null, "The URL is not right."]]);
    let answer = (): void => {};
    fake.refuseGate = new Promise((resolve) => (answer = resolve));
    await dialog.getByRole("button", { name: "Save" }).click();
    await dialog.getByLabel("URL").fill("http://192.0.2.11:8989");
    answer();
    const alert = dialog.getByRole("alert");
    await expect(alert).toHaveText("The form has changed since: save again.");
    await inViewBesideSave(page, dialog, alert);
  });

  test(`a marked field under the footer is scrolled clear of it at ${size.width}x${size.height}`, async ({
    page,
  }) => {
    await page.setViewportSize(size);
    const fake = new FakeInstances();
    fake.instances = [SAVED];
    const dialog = await openEditor(page, fake);
    const field = dialog.getByLabel("Timeout (optional)");
    const footer = dialog.locator(".modal-footer");
    // Scrolled so that the field is inside the window, behind the footer.
    const under = (await footer.boundingBox())!.y + 10;
    const top = (await field.boundingBox())!.y;
    await page.locator(".modal-backdrop").evaluate((el, by) => el.scrollBy(0, by), top - under);
    expect((await field.boundingBox())!.y).toBeGreaterThan((await footer.boundingBox())!.y);
    fake.refuse = refused(400, "Too long", [["options", "timeout", "Too long"]]);
    await dialog.getByRole("button", { name: "Save" }).click();
    await expect(field).toBeFocused();
    const box = (await field.boundingBox())!;
    expect(box.y + box.height).toBeLessThanOrEqual((await footer.boundingBox())!.y);
  });

  test(`a removal is said before Save, in view, at ${size.width}x${size.height}`, async ({
    page,
  }) => {
    await page.setViewportSize(size);
    const fake = new FakeInstances();
    fake.instances = [SAVED];
    const dialog = await openEditor(page, fake);
    await dialog.getByRole("group", { name: "API key" }).getByLabel("Source").selectOption("env");
    const line = dialog.getByText("Saving removes the stored API key.");
    await inViewBesideSave(page, dialog, line);
    expect(fake.writes()).toEqual([]);
  });
}

test("the error beside Save goes when the save is tried again and when the fault is fixed", async ({
  page,
}) => {
  const fake = new FakeInstances();
  fake.instances = [SAVED];
  const dialog = await openEditor(page, fake);
  const alert = dialog.getByRole("alert");
  const url = dialog.getByLabel("URL");

  // Fixed: each mark that goes takes its part of the line with it.
  fake.refuse = refused(400, "The URL is not right.", [
    ["url", null, "The URL is not right."],
    ["options", "timeout", "Timeout: too long"],
  ]);
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(alert).toHaveText("2 fields need a change.");
  await url.fill("http://192.0.2.11:8989");
  await expect(alert).toHaveText("Timeout: too long");
  await dialog.getByLabel("Timeout (optional)").fill("9");
  await expect(alert).toHaveCount(0);

  // Tried again.
  fake.refuse = refused(422, "the credential file would be too large");
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(alert).toHaveText("the credential file would be too large");
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog).toBeHidden();
});

import type { Locator, Page } from "@playwright/test";
import { expect, test } from "./test";

import { FakeInstances, KIND, logIn } from "./fake-api";

// An option that is a list of small records (#611): which person a local Seerr account is. The
// schema is the one the server gives; its rules, and which box a refusal names, are tested in
// Python.

const SEERR = {
  ...KIND,
  name: "seerr",
  title: "Seerr",
  credential_parts: [{ name: "api_key", label: "API key", required: true, secret: true }],
  choices: [],
  options: {
    $defs: {
      LocalAccount: {
        type: "object",
        title: "LocalAccount",
        properties: {
          seerr_user_id: { type: "integer", title: "Seerr user ID" },
          person: { type: "string", title: "Person code" },
        },
        required: ["seerr_user_id", "person"],
      },
    },
    type: "object",
    title: "Options",
    properties: {
      local_accounts: {
        type: "array",
        items: { $ref: "#/$defs/LocalAccount" },
        maxItems: 100,
        title: "Local accounts",
        description:
          "Links a local Seerr account to a person. The ID is the number at the end of the user's page in Seerr (/users/12). The code is the `person` value in `tautulli_history`.",
        "x-advanced": true,
        "x-add": "Add account",
      },
    },
  },
};

const ROWS = [
  { seerr_user_id: 12, person: "pn-k3m9x2pq7" },
  { seerr_user_id: 15, person: "pn-h7w4d9ma2" },
];

function saved(options: Record<string, unknown> = { local_accounts: ROWS }) {
  return {
    kind: "seerr",
    name: "requests",
    app: "Seerr",
    url: "http://192.0.2.10:5055",
    enabled: true,
    credential: { api_key: { source: "stored", set: true } },
    options,
    confirmed: true,
  };
}

async function open(page: Page, advanced: boolean, options?: Record<string, unknown>) {
  const fake = new FakeInstances();
  fake.kind = SEERR;
  fake.instances = [saved(options)];
  await fake.install(page);
  await logIn(page);
  await page.evaluate(
    (on) => window.localStorage.setItem("mcparr.instances.advanced", String(on)),
    advanced,
  );
  await page.goto("./#/instances");
  await page.reload();
  await page.getByRole("button", { name: /requests/ }).click();
  return { fake, dialog: page.getByRole("dialog", { name: "Edit requests" }) };
}

function sentOptions(fake: FakeInstances, index = 0): unknown {
  return (fake.writes()[index]?.body?.["instance"] as Record<string, unknown>)["options"];
}

const list = (dialog: Locator) => dialog.getByRole("group", { name: "Local accounts (optional)" });
const id = (dialog: Locator, row: number) => dialog.getByLabel(`Seerr user ID, row ${row}`);
const code = (dialog: Locator, row: number) => dialog.getByLabel(`Person code, row ${row}`);

test("the basic view has no list and no Options heading, and keeps the rows", async ({ page }) => {
  const { fake, dialog } = await open(page, false);
  await expect(dialog.getByLabel("URL")).toBeVisible();
  await expect(dialog.getByText("Local accounts")).toHaveCount(0);
  await expect(dialog.getByText("Options")).toHaveCount(0);
  await expect(dialog.locator("textarea")).toHaveCount(0);
  await dialog.getByRole("button", { name: "Test" }).click();
  await expect(dialog.getByText("Test: Can't reach it.")).toBeVisible();
  expect(sentOptions(fake, 0)).toEqual({ local_accounts: ROWS });
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog).toBeHidden();
  expect(sentOptions(fake, 1)).toEqual({ local_accounts: ROWS });
});

test("the advanced view lists the rows, adds and removes them, and drops an empty one", async ({
  page,
}) => {
  const { fake, dialog } = await open(page, true);
  await expect(list(dialog)).toBeVisible();
  await expect(dialog.locator("textarea")).toHaveCount(0);
  await expect(list(dialog).locator("code")).toHaveText(["person", "tautulli_history"]);
  await expect(list(dialog).locator(".hint")).toHaveText(
    "Links a local Seerr account to a person. The ID is the number at the end of the user's page in Seerr (/users/12). The code is the person value in tautulli_history.",
  );
  await expect(id(dialog, 1)).toHaveValue("12");
  await expect(code(dialog, 2)).toHaveValue("pn-h7w4d9ma2");
  await dialog.getByRole("button", { name: "Remove row 1" }).click();
  await expect(id(dialog, 1)).toHaveValue("15");
  await dialog.getByRole("button", { name: "Add account" }).click();
  await expect(id(dialog, 2)).toBeFocused();
  await id(dialog, 2).fill("21");
  await code(dialog, 2).fill(" pn-abcdefghj ");
  await dialog.getByRole("button", { name: "Add account" }).click();
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog).toBeHidden();
  expect(sentOptions(fake)).toEqual({
    local_accounts: [ROWS[1], { seerr_user_id: 21, person: "pn-abcdefghj" }],
  });
});

test("removing every row leaves the option out, and Escape asks before it is lost", async ({
  page,
}) => {
  const { fake, dialog } = await open(page, true);
  await dialog.getByRole("button", { name: "Remove row 2" }).click();
  await dialog.getByRole("button", { name: "Remove row 1" }).click();
  await page.keyboard.press("Escape");
  await expect(dialog.getByText("Discard your changes?")).toBeVisible();
  await dialog.getByRole("button", { name: "Keep editing" }).click();
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog).toBeHidden();
  expect(sentOptions(fake)).toEqual({});
});

test("a removed row is not lost to Back or a reload without a question", async ({ page }) => {
  const { dialog } = await open(page, true);
  const asked: string[] = [];
  page.on("dialog", (confirm) => {
    asked.push(confirm.message());
    void confirm.dismiss();
  });
  const leaving = () =>
    page.evaluate(() => {
      const event = new Event("beforeunload", { cancelable: true });
      window.dispatchEvent(event);
      return event.defaultPrevented;
    });
  expect(await leaving()).toBe(false);
  await dialog.getByRole("button", { name: "Remove row 1" }).click();
  expect(await leaving()).toBe(true);
  await page.goBack();
  await expect.poll(() => asked.length).toBe(1);
  await expect(dialog).toBeVisible();
  await expect(id(dialog, 1)).toHaveValue("15");
});

test("an empty row that was added and not filled in is no change", async ({ page }) => {
  const { dialog } = await open(page, true);
  await dialog.getByRole("button", { name: "Add account" }).click();
  await dialog.getByRole("button", { name: "Test" }).click();
  await expect(dialog.getByText("Test: Can't reach it.")).toBeVisible();
  await expect(id(dialog, 3)).toHaveCount(0);
  await dialog.getByRole("button", { name: "Add account" }).click();
  await page.keyboard.press("Escape");
  await expect(dialog).toBeHidden();
});

test("removing a row takes the marks of the rows with it", async ({ page }) => {
  const { fake, dialog } = await open(page, true, {
    local_accounts: [...ROWS, { seerr_user_id: 21, person: "pn-abcdefghj" }],
  });
  const message = "Local accounts, row 2, Person code: not a person code";
  fake.refuse = {
    status: 400,
    body: { error: message, field: "options", problems: [BAD("local_accounts.1.person", message)] },
  };
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(code(dialog, 2)).toHaveAttribute("aria-invalid", "true");
  await dialog.getByRole("button", { name: "Remove row 1" }).click();
  await expect(dialog.getByText(message)).toHaveCount(0);
  await expect(code(dialog, 2)).toHaveAttribute("aria-invalid", "false");
});

const BAD = (key: string, message: string) => ({ field: "options", key, message });

test("a half-empty row and a wrong one are marked at their boxes with the other fields", async ({
  page,
}) => {
  const { fake, dialog } = await open(page, true);
  await dialog.getByRole("button", { name: "Add account" }).click();
  await dialog.getByRole("button", { name: "Add account" }).click();
  await id(dialog, 4).fill("x1");
  await code(dialog, 4).fill("Ann");
  const problems = [
    { field: "url", key: null, message: "Wrong address." },
    BAD("local_accounts.2.person", "Local accounts, row 3, Person code: is required"),
    BAD("local_accounts.2.seerr_user_id", "Local accounts, row 3, Seerr user ID: not a number"),
  ];
  // Row 3 is left wholly empty, so the row typed in is the third one sent.
  fake.refuse = { status: 400, body: { error: "Wrong address.", field: "url", problems } };
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog.getByText("3 fields need a change.")).toBeVisible();
  await expect(id(dialog, 4)).toHaveCount(0);
  await expect(id(dialog, 3)).toHaveValue("x1");
  expect((sentOptions(fake) as { local_accounts: unknown[] }).local_accounts[2]).toEqual({
    seerr_user_id: "x1",
    person: "Ann",
  });
  await expect(code(dialog, 3)).toHaveAttribute("aria-invalid", "true");
  await expect(id(dialog, 3)).toHaveAttribute("aria-invalid", "true");
  await expect(code(dialog, 1)).toHaveAttribute("aria-invalid", "false");
  await expect(code(dialog, 3)).toHaveAccessibleDescription(
    "Local accounts, row 3, Person code: is required",
  );
  await expect(dialog.getByLabel("URL")).toBeFocused();
  // Typing in a box takes its mark, and leaves the others.
  await code(dialog, 3).fill("pn-abcdefghj");
  await expect(code(dialog, 3)).toHaveAttribute("aria-invalid", "false");
  await expect(id(dialog, 3)).toHaveAttribute("aria-invalid", "true");

  // One box alone is sent without the other, for the server to refuse.
  await id(dialog, 3).fill("");
  fake.refuse = {
    status: 400,
    body: {
      error: "x",
      field: "options",
      problems: [BAD("local_accounts.2.seerr_user_id", "Row 3, Seerr user ID: is required")],
    },
  };
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog.getByRole("alert")).toHaveText("Row 3, Seerr user ID: is required");
  await expect(id(dialog, 3)).toBeFocused();
  expect((sentOptions(fake, 1) as { local_accounts: unknown[] }).local_accounts[2]).toEqual({
    person: "pn-abcdefghj",
  });
});

test("a refused row that the basic view hides is said, and marked once it is shown", async ({
  page,
}) => {
  const { fake, dialog } = await open(page, false);
  const message = "Local accounts, row 2, Person code: not a person code";
  fake.refuse = {
    status: 400,
    body: { error: message, field: "options", problems: [BAD("local_accounts.1.person", message)] },
  };
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog.getByRole("alert")).toContainText(message);
  await expect(list(dialog)).toHaveCount(0);
  await dialog.locator(".modal-body").getByRole("button", { name: "Show advanced" }).click();
  await expect(code(dialog, 2)).toBeFocused();
  await expect(code(dialog, 2)).toHaveAttribute("aria-invalid", "true");
  await expect(code(dialog, 2)).toHaveAccessibleDescription(message);
});

test("the rows are added, filled and removed by the keyboard", async ({ page }) => {
  const { fake, dialog } = await open(page, true, {});
  const add = dialog.getByRole("button", { name: "Add account" });
  await add.focus();
  await page.keyboard.press("Enter");
  await expect(id(dialog, 1)).toBeFocused();
  await page.keyboard.type("12");
  await page.keyboard.press("Tab");
  await expect(code(dialog, 1)).toBeFocused();
  await page.keyboard.type("pn-k3m9x2pq7");
  await page.keyboard.press("Tab");
  await expect(dialog.getByRole("button", { name: "Remove row 1" })).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(add).toBeFocused();
  await expect(id(dialog, 1)).toHaveCount(0);
  await page.keyboard.press("Enter");
  await page.keyboard.type("15");
  await page.keyboard.press("Tab");
  await page.keyboard.type("pn-h7w4d9ma2");
  await page.keyboard.press("Enter");
  await expect(dialog).toBeHidden();
  expect(sentOptions(fake)).toEqual({ local_accounts: [ROWS[1]] });
});

test("the list fits a phone", async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 800 });
  const { dialog } = await open(page, true);
  const box = await dialog.boundingBox();
  for (const part of [id(dialog, 1), code(dialog, 1), dialog.getByRole("button", { name: "Remove row 1" })]) {
    const found = await part.boundingBox();
    expect(found && box && found.x >= box.x && found.x + found.width <= box.x + box.width).toBe(true);
  }
  expect((await code(dialog, 1).boundingBox())?.width).toBeGreaterThan(120);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(375);
});

// A refusal names a row by its number, so it must not mark one once the rows are not those sent.
for (const [what, change] of [
  ["removed", (dialog: Locator) => dialog.getByRole("button", { name: "Remove row 1" }).click()],
  ["edited", (dialog: Locator) => code(dialog, 1).fill("pn-abcdefghj")],
] as const) {
  test(`a refused Save that comes back after the row was ${what} marks no row`, async ({ page }) => {
    const { fake, dialog } = await open(page, true);
    const message = "Local accounts, row 1, Person code: not a person code";
    fake.refuse = {
      status: 400,
      body: { error: message, field: "options", problems: [BAD("local_accounts.0.person", message)] },
    };
    let release: () => void = () => undefined;
    fake.refuseGate = new Promise((resolve) => {
      release = resolve;
    });
    await dialog.getByRole("button", { name: "Save" }).click();
    await change(dialog);
    release();
    await expect(dialog.getByText("The form has changed since: save again.")).toBeVisible();
    await expect(dialog.getByText(message)).toHaveCount(0);
    await expect(list(dialog).locator('[aria-invalid="true"]')).toHaveCount(0);
  });
}

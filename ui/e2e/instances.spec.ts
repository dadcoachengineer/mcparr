import type { Page } from "@playwright/test";
import { expect, test } from "./test";

import { FakeInstances, KIND, logIn } from "./fake-api";

const SECRET = "fake-api-key-0000";
const URL = "http://192.0.2.10:8989";
const SAVED = {
  kind: "fakearr",
  name: "main",
  url: URL,
  enabled: true,
  credential: { api_key: { source: "stored", set: true } },
  options: { timeout: 30, mode: "fast", verbose: false },
  confirmed: true,
};

// Most of these tests are about credential sources, so they open the form in Advanced mode; the
// default, Basic, is tested on its own below.
async function open(
  page: Page,
  fake: FakeInstances,
  mode: "basic" | "advanced" = "advanced",
): Promise<void> {
  await fake.install(page);
  await logIn(page);
  await page.evaluate((advanced) => {
    window.localStorage.setItem("mcparr.instances.advanced", String(advanced));
  }, mode === "advanced");
  await page.goto("./#/instances");
  await page.reload();
}

async function edit(page: Page, name = "main") {
  await page.getByRole("button", { name: new RegExp(name) }).click();
  return page.getByRole("dialog", { name: `Edit ${name}` });
}

function sent(fake: FakeInstances, index: number): Record<string, unknown> {
  return fake.writes()[index]?.body?.["instance"] as Record<string, unknown>;
}

test("adding an instance names the address, saves with no password, and follows the kind", async ({
  page,
}) => {
  const violations: string[] = [];
  page.on("console", (message) => {
    if (message.type() === "error" && /Content Security Policy/i.test(message.text())) {
      violations.push(message.text());
    }
  });
  const fake = new FakeInstances();
  await open(page, fake);
  await expect(page.getByText("No instances yet")).toBeVisible();

  await page.getByRole("button", { name: "Add instance" }).click();
  await page.getByRole("button", { name: "fakearr" }).click();
  const dialog = page.getByRole("dialog", { name: "Add fakearr" });
  // An optional credential part starts not set, and is left out.
  await expect(
    dialog.getByRole("group", { name: "User name (optional)" }).getByLabel("Source"),
  ).toHaveValue("none");
  await dialog.getByLabel("Id", { exact: true }).fill("main");
  await dialog.getByLabel("URL").fill(URL);
  await dialog.getByLabel("Value").fill(SECRET);
  await dialog.getByLabel("Timeout (optional)").fill("45");
  await dialog.getByLabel("Mode (optional)").selectOption("slow");
  // Where the credential goes is named before either button is pressed.
  await expect(dialog.getByRole("note")).toHaveText(
    `Test sends the credential to ${URL}. Save confirms that address for it.`,
  );
  await expect(dialog.getByLabel("Your password")).toHaveCount(0);
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog).toBeHidden();
  await expect(page.getByRole("button", { name: /main/ })).toBeVisible();

  expect(fake.writes()).toHaveLength(1);
  expect(fake.writes()[0]?.body).toEqual({
    revision: "r1",
    instance: {
      kind: "fakearr",
      name: "main",
      // Blank: none, and a blank one clears a friendly name that was set (#468).
      friendly_name: "",
      url: URL,
      enabled: true,
      credential: { api_key: { source: "stored", value: SECRET } },
      // Only what was set: verbose keeps its default by being left out.
      options: { timeout: 45, mode: "slow" },
    },
  });
  expect(violations).toEqual([]);
});

test("editing keeps a stored value it never shows, and Test results are text", async ({
  page,
}) => {
  const fake = new FakeInstances();
  fake.instances = [SAVED];
  fake.testDetail = '<img src=x onerror="document.title=1">';
  await open(page, fake);
  const dialog = await edit(page);
  // The address is confirmed and unchanged, so there is nothing new to name.
  await expect(dialog.getByRole("note")).toHaveCount(0);
  await expect(dialog.getByRole("button", { name: /Confirm address/ })).toHaveCount(0);
  const value = dialog.getByLabel("Value");
  await expect(value).toHaveValue("");
  await expect(value).toHaveAttribute("placeholder", "set; type to replace it");

  await dialog.getByRole("button", { name: "Test" }).click();
  await expect(dialog.getByRole("status")).toHaveText(`Test: ${fake.testDetail}`);
  await expect(dialog.locator("img")).toHaveCount(0);

  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog).toBeHidden();
  const [tested, saved] = fake.writes();
  expect(tested?.path).toBe("instances/test");
  expect(tested?.body?.["original"]).toBe("main");
  expect(tested?.body?.["password"]).toBeUndefined();
  expect(saved?.method).toBe("PUT");
  expect(saved?.path).toBe("instances/main");
  // Unchanged: the same options, and the stored value is not sent back.
  expect(saved?.body).toEqual({
    revision: "r1",
    instance: {
      kind: "fakearr",
      name: "main",
      friendly_name: "",
      url: URL,
      enabled: true,
      credential: { api_key: { source: "stored" } },
      options: SAVED.options,
    },
  });
});

test("an instance saved unchanged keeps options it never set", async ({ page }) => {
  const fake = new FakeInstances();
  fake.instances = [{ ...SAVED, options: {} }];
  await open(page, fake);
  const dialog = await edit(page);
  await expect(dialog.getByLabel("Timeout (optional)")).toHaveAttribute(
    "placeholder",
    "default: 30",
  );
  await expect(dialog.getByLabel("Verbose (optional)")).toHaveValue("");
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog).toBeHidden();
  expect(sent(fake, 0)["options"]).toEqual({});
});

test("options left alone are sent back exactly, an empty string included", async ({ page }) => {
  const fake = new FakeInstances();
  const options = { label: "", timeout: 30, from_a_newer_version: 7 };
  fake.instances = [{ ...SAVED, options }];
  await open(page, fake);
  let dialog = await edit(page);
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog).toBeHidden();
  expect(sent(fake, 0)["options"]).toEqual(options);

  dialog = await edit(page);
  await dialog.getByLabel("Timeout (optional)").fill("60");
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog).toBeHidden();
  expect(sent(fake, 1)["options"]).toEqual({ ...options, timeout: 60 });
});

test("a credential can name an environment variable or a file instead", async ({ page }) => {
  const fake = new FakeInstances();
  fake.instances = [SAVED];
  await open(page, fake);
  async function saveIt(): Promise<void> {
    await dialog.getByRole("button", { name: "Save" }).click();
    await expect(dialog).toBeHidden();
  }
  let dialog = await edit(page);
  const apiKey = dialog.getByRole("group", { name: "API key" });
  await apiKey.getByLabel("Source").selectOption("env");
  await apiKey.getByLabel("Variable name").fill("ARR_KEY");
  await saveIt();

  dialog = await edit(page);
  await apiKey.getByLabel("Source").selectOption("file");
  await apiKey.getByLabel("File path").fill("/run/secrets/arr.env");
  await apiKey.getByLabel("Format").selectOption("dotenv");
  await apiKey.getByLabel("Key", { exact: true }).fill("ARR_KEY");
  await saveIt();

  // A key typed for a dotenv file is not sent once the whole file is chosen instead.
  dialog = await edit(page);
  await apiKey.getByLabel("File path").fill("/run/secrets/arr.key");
  await apiKey.getByLabel("Format").selectOption("raw");
  await saveIt();

  const credentials = fake.writes().map(
    (call) => (call.body?.["instance"] as Record<string, unknown>)["credential"],
  );
  expect(credentials).toEqual([
    { api_key: { source: "env", env: "ARR_KEY" } },
    { api_key: { source: "file", file: "/run/secrets/arr.env", format: "dotenv", key: "ARR_KEY" } },
    { api_key: { source: "file", file: "/run/secrets/arr.key", format: "raw" } },
  ]);
});

test("a new URL is named beside the buttons; a stale page is explained", async ({ page }) => {
  const fake = new FakeInstances();
  fake.instances = [SAVED];
  await open(page, fake);
  const dialog = await edit(page);
  await dialog.getByLabel("URL").fill("http://198.51.100.9:8989");
  await expect(dialog.getByRole("note")).toHaveText(
    "Test sends the credential to http://198.51.100.9:8989. Save confirms that address for it.",
  );
  // Back to the saved address, the line goes.
  await dialog.getByLabel("URL").fill(URL);
  await expect(dialog.getByRole("note")).toHaveCount(0);
  await dialog.getByLabel("URL").fill("http://198.51.100.9:8989");
  fake.revision = "r9";
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog.getByRole("alert")).toHaveText(
    "config.yaml changed since this page loaded. Close this form and refresh the page.",
  );
  expect(fake.instances).toEqual([SAVED]);
});

test("a withheld login is tried again only by its own button, and once", async ({ page }) => {
  const fake = new FakeInstances();
  fake.instances = [SAVED];
  fake.loginWithheld = true;
  fake.retryDelayMs = 500;
  fake.testDetail = "a login with this credential was rejected";
  await open(page, fake);
  const dialog = await edit(page);
  const retry = dialog.getByRole("button", { name: "Send one login again" });
  await expect(retry).toHaveCount(0);
  // A plain Test, pressed again, never asks for a retry.
  await dialog.getByRole("button", { name: "Test" }).click();
  await expect(dialog.getByText("MCParr sends it no more")).toBeVisible();
  await dialog.getByRole("button", { name: "Test" }).click();
  await expect(retry).toBeVisible();
  await retry.dblclick();
  await expect(dialog.getByRole("status")).toHaveText("Test: ok, version 1.0");
  await expect(retry).toHaveCount(0);
  expect(fake.writes().map((call) => call.body?.["retry_login"])).toEqual([
    undefined,
    undefined,
    true,
  ]);
});

test("a Test of a changed address names it first, and confirms nothing", async ({ page }) => {
  const fake = new FakeInstances();
  fake.instances = [SAVED];
  await open(page, fake);
  const dialog = await edit(page);
  await dialog.getByLabel("URL").fill("http://198.51.100.9:8989");
  await expect(dialog.getByRole("note")).toContainText("http://198.51.100.9:8989");
  await dialog.getByRole("button", { name: "Test" }).click();
  await expect(dialog.getByRole("status")).toHaveText("Test: Can't reach it. Check the address and that it's running.");
  expect(fake.writes().map((call) => [call.method, call.path])).toEqual([
    ["POST", "instances/test"],
  ]);
  expect(fake.instances).toEqual([SAVED]);
});

test("renaming an instance whose address is not confirmed says it confirms the address", async ({
  page,
}) => {
  const fake = new FakeInstances();
  fake.instances = [{ ...SAVED, confirmed: false }];
  await open(page, fake);
  const dialog = await edit(page);
  await dialog.getByLabel("Id", { exact: true }).fill("renamed");
  await expect(dialog.getByRole("note")).toHaveText(
    `${URL} is not confirmed yet. Saving these changes, a rename included, confirms it for the credential. Test sends the credential there without confirming it.`,
  );
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog).toBeHidden();
  expect(fake.instances[0]?.["confirmed"]).toBe(true);
});

test("an address changed by hand is confirmed by its own button, never by a Save", async ({
  page,
}) => {
  const fake = new FakeInstances();
  fake.instances = [{ ...SAVED, confirmed: false }];
  await open(page, fake);
  const card = page.getByRole("button", { name: /main/ });
  await expect(card.getByText("not confirmed")).toBeVisible();
  let dialog = await edit(page);
  await expect(dialog.getByRole("note")).toHaveText(
    `Test sends the credential to ${URL}, which is not confirmed. Save does not confirm it.`,
  );
  // Changing something else and saving leaves it unconfirmed.
  await dialog.getByLabel("Timeout (optional)").fill("60");
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog).toBeHidden();
  await expect(card.getByText("not confirmed")).toBeVisible();
  expect(fake.writes().map((call) => call.path)).toEqual(["instances/main"]);

  dialog = await edit(page);
  const confirm = dialog.getByRole("button", { name: `Confirm address ${URL}` });
  await expect(confirm).toBeVisible();
  await expect(dialog.getByText("Confirming closes this form, so save any edits first.")).toBeVisible();
  await expect(dialog.getByLabel("Your password")).toHaveCount(0);
  await confirm.click();
  await expect(dialog).toBeHidden();
  await expect(card.getByText("not confirmed")).toHaveCount(0);
  expect(fake.writes().map((call) => [call.method, call.path, call.body])).toEqual([
    ["PUT", "instances/main", expect.anything()],
    ["POST", "instances/main/confirm", { revision: "r2" }],
  ]);
});

test("a kind given one of two credentials says so in its form", async ({ page }) => {
  const fake = new FakeInstances();
  fake.kind = {
    ...KIND,
    credential_parts: [
      { name: "username", label: "User name", required: false, secret: false },
      { name: "api_key", label: "API key", required: false, secret: true },
    ],
    alternatives: [["api_key"], ["username"]],
  };
  await open(page, fake);
  await page.getByRole("button", { name: "Add instance" }).click();
  await page.getByRole("button", { name: "fakearr" }).click();
  const dialog = page.getByRole("dialog", { name: "Add fakearr" });
  await expect(dialog.getByText("Give one credential: API key, or User name.")).toBeVisible();
});

test("a kind that sends no alternatives still opens its form", async ({ page }) => {
  const fake = new FakeInstances();
  const bare: Record<string, unknown> = { ...KIND };
  delete bare["alternatives"];
  fake.kind = bare;
  await open(page, fake);
  await page.getByRole("button", { name: "Add instance" }).click();
  await page.getByRole("button", { name: "fakearr" }).click();
  const dialog = page.getByRole("dialog", { name: "Add fakearr" });
  await expect(dialog.getByLabel("Id", { exact: true })).toBeVisible();
  await expect(dialog.getByText("Give one credential")).toHaveCount(0);
});

test("a kind with one credential shows no choice", async ({ page }) => {
  const fake = new FakeInstances();
  await open(page, fake);
  await page.getByRole("button", { name: "Add instance" }).click();
  await page.getByRole("button", { name: "fakearr" }).click();
  const dialog = page.getByRole("dialog", { name: "Add fakearr" });
  await expect(dialog.getByLabel("Id", { exact: true })).toBeVisible();
  await expect(dialog.getByText("Give one credential")).toHaveCount(0);
});

test("a nullable option keeps an explicit none apart from its default", async ({ page }) => {
  const fake = new FakeInstances();
  fake.instances = [{ ...SAVED, options: { retries: null } }];
  await open(page, fake);
  let dialog = await edit(page);
  const none = dialog.getByRole("checkbox", { name: "None" });
  await expect(none).toBeChecked();
  await expect(dialog.getByLabel("Retries (optional)")).toBeDisabled();
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog).toBeHidden();
  expect(sent(fake, 0)["options"]).toEqual({ retries: null });

  dialog = await edit(page);
  await none.uncheck();
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog).toBeHidden();
  expect(sent(fake, 1)["options"]).toEqual({});
});

test("a number is read only as decimal text, and a whole number only when exact", async ({
  page,
}) => {
  // #27: Number() read "0x10" as 16, and rounded a whole number past 2^53.
  const fake = new FakeInstances();
  fake.instances = [SAVED];
  await open(page, fake);
  const dialog = await edit(page);
  const save = dialog.getByRole("button", { name: "Save" });
  for (const [label, text, said] of [
    ["Timeout (optional)", "0x10", "Timeout must be a whole number"],
    ["Timeout (optional)", "1e3", "Timeout must be a whole number"],
    ["Timeout (optional)", "9007199254740993", "Timeout is too large to send exactly"],
    ["Ratio (optional)", "0x10", "Ratio must be a number"],
    ["Ratio (optional)", "Infinity", "Ratio must be a number"],
  ] as const) {
    await dialog.getByLabel(label).fill(text);
    await save.click();
    await expect(dialog.getByRole("alert")).toHaveText(said);
    await dialog.getByLabel(label).fill("");
  }
  expect(fake.writes()).toEqual([]);
  await dialog.getByLabel("Timeout (optional)").fill(" 45 ");
  await dialog.getByLabel("Ratio (optional)").fill("-1.5e2");
  await save.click();
  await expect(dialog).toBeHidden();
  expect(sent(fake, 0)["options"]).toMatchObject({ timeout: 45, ratio: -150 });
});

test("the editor keeps Tab inside it, and gives focus back to its card", async ({ page }) => {
  // #27: Tab left the dialog for the page behind it, and focus was lost when it closed.
  const fake = new FakeInstances();
  fake.instances = [SAVED];
  await open(page, fake);
  const card = page.getByRole("button", { name: /main/ });
  const dialog = await edit(page);
  for (let i = 0; i < 40; i += 1) {
    await page.keyboard.press("Tab");
    expect(await dialog.evaluate((root) => root.contains(document.activeElement))).toBe(true);
  }
  for (let i = 0; i < 40; i += 1) {
    await page.keyboard.press("Shift+Tab");
    expect(await dialog.evaluate((root) => root.contains(document.activeElement))).toBe(true);
  }
  await dialog.getByRole("button", { name: "Cancel" }).click();
  await expect(dialog).toBeHidden();
  await expect(card).toBeFocused();
});

test("Escape asks before it discards an edit", async ({ page }) => {
  // #27: Escape closed the editor and lost what was typed.
  const fake = new FakeInstances();
  fake.instances = [SAVED];
  await open(page, fake);
  let dialog = await edit(page);
  // Nothing changed: Escape closes at once.
  await page.keyboard.press("Escape");
  await expect(dialog).toBeHidden();

  dialog = await edit(page);
  await dialog.getByLabel("Timeout (optional)").fill("45");
  await page.keyboard.press("Escape");
  await expect(dialog.getByRole("alert")).toContainText("Discard your changes?");
  await dialog.getByRole("button", { name: "Keep editing" }).click();
  await expect(dialog.getByLabel("Timeout (optional)")).toHaveValue("45");
  await page.keyboard.press("Escape");
  await dialog.getByRole("button", { name: "Discard" }).click();
  await expect(dialog).toBeHidden();
  expect(fake.writes()).toEqual([]);
});

test("an editor opened from the kind picker gives focus back to Add instance", async ({
  page,
}) => {
  // #219 review: the picker's button that opened the editor is gone once the editor shows.
  const fake = new FakeInstances();
  await open(page, fake);
  const add = page.getByRole("button", { name: "Add instance" });
  await add.click();
  await page.getByRole("button", { name: "fakearr" }).click();
  const dialog = page.getByRole("dialog", { name: "Add fakearr" });
  await dialog.getByRole("button", { name: "Cancel" }).click();
  await expect(dialog).toBeHidden();
  await expect(add).toBeFocused();
});

test("a bad option is refused in the form, and delete asks first", async ({ page }) => {
  const fake = new FakeInstances();
  fake.instances = [SAVED];
  await open(page, fake);
  const dialog = await edit(page);
  await dialog.getByLabel("Timeout (optional)").fill("4.5");
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog.getByRole("alert")).toHaveText("Timeout must be a whole number");
  expect(fake.writes()).toEqual([]);

  await dialog.getByRole("button", { name: "Delete" }).click();
  await expect(dialog.getByText("Delete main?")).toBeVisible();
  await dialog.getByRole("button", { name: "Yes, delete" }).click();
  await expect(dialog).toBeHidden();
  expect(fake.writes()).toEqual([
    { method: "DELETE", path: "instances/main", body: { revision: "r1" } },
  ]);
  await expect(page.getByText("No instances yet")).toBeVisible();
});

test("a dialog's close button stays legible on hover in the light theme", async ({ page }) => {
  await open(page, new FakeInstances());
  await page.getByRole("button", { name: /Change theme/ }).click();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
  await page.getByRole("button", { name: "Add instance" }).click();
  const close = page.getByRole("dialog").getByRole("button", { name: "Close" });
  await close.hover();
  await expect(close).toHaveCSS("color", "rgb(13, 148, 136)");
});

test("a user name is shown as typed and listed before the key", async ({ page }) => {
  await open(page, new FakeInstances());
  await page.getByRole("button", { name: "Add instance" }).click();
  await page.getByRole("button", { name: "fakearr" }).click();
  const dialog = page.getByRole("dialog", { name: "Add fakearr" });
  await expect(dialog.locator("fieldset legend")).toHaveText([/^User name/, /^API key/, "Options"]);
  const user = dialog.getByRole("group", { name: "User name (optional)" });
  await user.getByLabel("Source").selectOption("stored");
  await expect(user.getByLabel("Value")).toHaveAttribute("type", "text");
  const key = dialog.getByRole("group", { name: "API key" });
  await expect(key.getByLabel("Value")).toHaveAttribute("type", "password");
});

// --- Basic and Advanced (#108) -------------------------------------------------------------------

test("Basic mode shows each credential as a labelled field and stores what is typed", async ({
  page,
}) => {
  const fake = new FakeInstances();
  await open(page, fake, "basic");
  await expect(page.getByRole("button", { name: "Show advanced" })).toHaveAttribute(
    "aria-pressed",
    "false",
  );
  await page.getByRole("button", { name: "Add instance" }).click();
  await page.getByRole("button", { name: "fakearr" }).click();
  const dialog = page.getByRole("dialog", { name: "Add fakearr" });
  await expect(dialog.getByLabel("Source")).toHaveCount(0);
  await expect(dialog.getByLabel("User name (optional)")).toHaveAttribute("type", "text");
  await dialog.getByLabel("Id", { exact: true }).fill("main");
  await dialog.getByLabel("URL").fill(URL);
  await dialog.getByLabel("API key").fill(SECRET);
  // Typed and cleared, an optional part never set stays not set.
  await dialog.getByLabel("User name (optional)").fill("someone");
  await dialog.getByLabel("User name (optional)").fill("");
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog).toBeHidden();
  const saved = fake.writes().at(-1)?.body?.["instance"] as Record<string, unknown>;
  expect(saved["credential"]).toEqual({ api_key: { source: "stored", value: SECRET } });
});

test("Basic mode keeps a stored value already set when its field is left empty", async ({
  page,
}) => {
  const fake = new FakeInstances();
  fake.instances = [SAVED];
  await open(page, fake, "basic");
  const dialog = await edit(page);
  await expect(dialog.getByLabel("API key")).toHaveAttribute(
    "placeholder",
    "set; type to replace it",
  );
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog).toBeHidden();
  expect(sent(fake, 0)["credential"]).toEqual({ api_key: { source: "stored" } });
});

test("Basic mode shows an environment reference, and a Save keeps it", async ({ page }) => {
  const fake = new FakeInstances();
  fake.instances = [
    { ...SAVED, credential: { api_key: { source: "env", env: "ARR_API_KEY" } } },
  ];
  await open(page, fake, "basic");
  const dialog = await edit(page);
  await expect(
    dialog.getByText("API key: from the environment variable ARR_API_KEY. Show advanced to change it."),
  ).toBeVisible();
  await expect(dialog.getByLabel("API key")).toHaveCount(0);
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog).toBeHidden();
  expect(sent(fake, 0)["credential"]).toEqual({ api_key: { source: "env", env: "ARR_API_KEY" } });
});

test("the Advanced switch offers every source, and is kept in this browser", async ({ page }) => {
  const fake = new FakeInstances();
  await open(page, fake, "basic");
  const toggle = page.getByRole("button", { name: "Show advanced" });
  await toggle.click();
  await expect(toggle).toHaveAttribute("aria-pressed", "true");
  await page.reload();
  await expect(toggle).toHaveAttribute("aria-pressed", "true");
  await page.getByRole("button", { name: "Add instance" }).click();
  await page.getByRole("button", { name: "fakearr" }).click();
  const dialog = page.getByRole("dialog", { name: "Add fakearr" });
  const source = dialog.getByRole("group", { name: "API key" }).getByLabel("Source");
  await expect(source.locator("option")).toHaveText([
    "Stored by MCParr",
    "Environment variable",
    "File",
  ]);
});

test("Basic is the default when this browser has no choice stored", async ({ page }) => {
  const fake = new FakeInstances();
  await fake.install(page);
  await logIn(page);
  await page.evaluate(() => window.localStorage.removeItem("mcparr.instances.advanced"));
  await page.goto("./#/instances");
  await page.reload();
  await expect(page.getByRole("button", { name: "Show advanced" })).toHaveAttribute(
    "aria-pressed",
    "false",
  );
  await page.getByRole("button", { name: "Add instance" }).click();
  await page.getByRole("button", { name: "fakearr" }).click();
  const dialog = page.getByRole("dialog", { name: "Add fakearr" });
  await expect(dialog.getByLabel("API key")).toBeVisible();
  await expect(dialog.getByLabel("Source")).toHaveCount(0);
});

test("Basic mode shows a file reference, and a Save keeps it", async ({ page }) => {
  const fake = new FakeInstances();
  const file = { source: "file", file: "/run/secrets/arr.env", format: "dotenv", key: "API_KEY" };
  fake.instances = [{ ...SAVED, credential: { api_key: file } }];
  await open(page, fake, "basic");
  const dialog = await edit(page);
  await expect(
    dialog.getByText("API key: from the file /run/secrets/arr.env. Show advanced to change it."),
  ).toBeVisible();
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog).toBeHidden();
  expect(sent(fake, 0)["credential"]).toEqual({ api_key: file });
});

test("Basic mode says how to remove an optional part already set", async ({ page }) => {
  const fake = new FakeInstances();
  fake.instances = [
    {
      ...SAVED,
      credential: {
        username: { source: "stored", set: true },
        api_key: { source: "stored", set: true },
      },
    },
  ];
  await open(page, fake, "basic");
  const dialog = await edit(page);
  await expect(dialog.getByText("User name is set. To remove it, use Show advanced.")).toBeVisible();
  // A required part cannot be removed, so it gets no such hint.
  await expect(dialog.getByText("API key is set.")).toHaveCount(0);
});

for (const mode of ["basic", "advanced"] as const) {
  test(`a Save keeps an optional part already stored, in ${mode} mode`, async ({ page }) => {
    const fake = new FakeInstances();
    const credential = {
      username: { source: "stored", set: true },
      api_key: { source: "stored", set: true },
    };
    fake.instances = [{ ...SAVED, credential }];
    await open(page, fake, mode);
    const dialog = await edit(page);
    await dialog.getByLabel("Friendly name").fill("Renamed");
    await dialog.getByRole("button", { name: "Save" }).click();
    await expect(dialog).toBeHidden();
    expect(sent(fake, 0)["credential"]).toEqual({
      username: { source: "stored" },
      api_key: { source: "stored" },
    });
  });
}

// --- the warning before a stored login is removed (#682) ------------------------------------------

const STORED = { source: "stored", set: true };

function withStored(credential: Record<string, unknown>): FakeInstances {
  const fake = new FakeInstances();
  fake.instances = [{ ...SAVED, credential }];
  return fake;
}

test("leaving a stored login out of a Save is said first, until it is undone", async ({ page }) => {
  const fake = withStored({ username: STORED, api_key: STORED });
  await open(page, fake);
  const dialog = await edit(page);
  // The live region is there before it says anything, or a screen reader may not hear it.
  const region = dialog.locator(".removal-warning");
  await expect(region).toHaveAttribute("aria-live", "polite");
  await expect(region).toBeEmpty();
  const save = dialog.getByRole("button", { name: "Save" });
  await expect(save).not.toHaveAttribute("aria-describedby");

  const source = dialog.getByRole("group", { name: "User name (optional)" }).getByLabel("Source");
  await source.selectOption("none");
  await expect(region).toHaveText("Saving removes the stored user name.");
  await expect(save).toHaveAccessibleDescription("Saving removes the stored user name.");
  await source.selectOption("stored");
  await expect(region).toBeEmpty();
  expect(fake.writes()).toEqual([]);

  // No confirmation: the Save sends what was chosen.
  await source.selectOption("none");
  await save.click();
  await expect(dialog).toBeHidden();
  expect(sent(fake, 0)["credential"]).toEqual({ api_key: { source: "stored" } });
});

for (const source of ["env", "file"] as const) {
  test(`a stored login changed to ${source} is said to be removed`, async ({ page }) => {
    await open(page, withStored({ username: STORED, api_key: STORED }));
    const dialog = await edit(page);
    const region = dialog.locator(".removal-warning");
    const key = dialog.getByRole("group", { name: "API key" }).getByLabel("Source");
    await key.selectOption(source);
    await expect(region).toHaveText("Saving removes the stored API key.");
    await dialog
      .getByRole("group", { name: "User name (optional)" })
      .getByLabel("Source")
      .selectOption(source);
    await expect(region).toHaveText("Saving removes the stored user name and API key.");
  });
}

test("a login that is not stored by MCParr is removed with no such warning", async ({ page }) => {
  await open(page, withStored({ username: { source: "env", env: "FAKE_USER" }, api_key: STORED }));
  const dialog = await edit(page);
  await dialog
    .getByRole("group", { name: "User name (optional)" })
    .getByLabel("Source")
    .selectOption("none");
  await expect(dialog.locator(".removal-warning")).toBeEmpty();
});

for (const theme of ["dark", "light"] as const) {
  test(`the removal warning is readable at 390 pixels, ${theme}`, async ({ page }, testInfo) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await open(page, withStored({ api_key: STORED }));
    await page.evaluate((name) => (document.documentElement.dataset["theme"] = name), theme);
    const dialog = await edit(page);
    await dialog.getByRole("group", { name: "API key" }).getByLabel("Source").selectOption("env");
    const warning = dialog.getByText("Saving removes the stored API key.");
    await warning.scrollIntoViewIfNeeded();
    await expect(warning).toBeInViewport({ ratio: 1 });
    // On its own line, above the Save button.
    const box = await warning.boundingBox();
    const save = await dialog.getByRole("button", { name: "Save" }).boundingBox();
    expect(box!.y + box!.height).toBeLessThanOrEqual(save!.y);
    await page.screenshot({ path: testInfo.outputPath(`removal-${theme}.png`) });
  });
}

// --- typing the other login replaces the stored one (#682) ----------------------------------------

const EITHER = {
  ...KIND,
  credential_parts: [
    { name: "username", label: "User name", required: false, secret: false },
    { name: "password", label: "Password", required: false, secret: true },
    { name: "api_key", label: "API key", required: false, secret: true },
  ],
  alternatives: [["username", "password"], ["api_key"]],
};

const PAIR_GONE = "Saving removes the stored user name and password.";
const typed = (value: string) => ({ source: "stored", value });

async function openEither(
  page: Page,
  credential: Record<string, unknown>,
  mode: "basic" | "advanced" = "basic",
) {
  const fake = withStored(credential);
  fake.kind = EITHER;
  await open(page, fake, mode);
  const dialog = await edit(page);
  return { fake, dialog, line: dialog.locator(".removal-warning") };
}

test("a typed key replaces the stored user name and password, for Test and Save", async ({
  page,
}) => {
  const { fake, dialog, line } = await openEither(page, { username: STORED, password: STORED });
  const key = dialog.getByLabel("API key (optional)");
  await key.fill(SECRET);
  await expect(line).toHaveText(PAIR_GONE);
  await key.fill("");
  await expect(line).toBeEmpty();
  await key.fill(SECRET);
  await dialog.getByRole("button", { name: "Test" }).click();
  await expect(dialog.getByRole("status")).toContainText("Test:");
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog).toBeHidden();
  const only = { api_key: typed(SECRET) };
  expect([sent(fake, 0)["credential"], sent(fake, 1)["credential"]]).toEqual([only, only]);
});

test("what was typed is always sent, also when it fits neither login", async ({ page }) => {
  const { fake, dialog, line } = await openEither(page, { username: STORED, password: STORED });
  await dialog.getByLabel("API key (optional)").fill(SECRET);
  await dialog.getByLabel("User name (optional)").fill("fake-user");
  await dialog.getByRole("button", { name: "Test" }).click();
  await expect(dialog.getByRole("status")).toContainText("Test:");
  await dialog.getByLabel("Password (optional)").fill("fake-password-0000");
  // Both logins typed whole: neither replaces the other, and the server says which it takes.
  await expect(line).toBeEmpty();
  await dialog.getByRole("button", { name: "Test" }).click();
  await expect.poll(() => fake.writes().length).toBe(2);
  expect(sent(fake, 0)["credential"]).toEqual({
    username: typed("fake-user"),
    api_key: typed(SECRET),
  });
  expect(sent(fake, 1)["credential"]).toEqual({
    username: typed("fake-user"),
    password: typed("fake-password-0000"),
    api_key: typed(SECRET),
  });
});

test("a typed user name and password replace the stored key, and one of the two does not", async ({
  page,
}) => {
  const { fake, dialog, line } = await openEither(page, { api_key: STORED });
  await dialog.getByLabel("User name (optional)").fill("fake-user");
  await expect(line).toBeEmpty();
  await dialog.getByRole("button", { name: "Test" }).click();
  await expect(dialog.getByRole("status")).toContainText("Test:");
  await dialog.getByLabel("Password (optional)").fill("fake-password-0000");
  await expect(line).toHaveText("Saving removes the stored API key.");
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog).toBeHidden();
  expect(sent(fake, 0)["credential"]).toEqual({
    username: typed("fake-user"),
    api_key: { source: "stored" },
  });
  expect(sent(fake, 1)["credential"]).toEqual({
    username: typed("fake-user"),
    password: typed("fake-password-0000"),
  });
});

test("typing drops no login that is read from a variable or a file", async ({ page }) => {
  const env = { source: "env", env: "FAKE_KEY" };
  const { fake, dialog, line } = await openEither(page, { api_key: env });
  await dialog.getByLabel("User name (optional)").fill("fake-user");
  await dialog.getByLabel("Password (optional)").fill("fake-password-0000");
  await expect(line).toBeEmpty();
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog).toBeHidden();
  expect((sent(fake, 0)["credential"] as Record<string, unknown>)["api_key"]).toEqual(env);
});

test("Show advanced keeps what the line said would be sent", async ({ page }) => {
  const { fake, dialog, line } = await openEither(page, { username: STORED, password: STORED });
  await dialog.getByLabel("API key (optional)").fill(SECRET);
  const message = "Something about the login.";
  const problem = { field: "credential", key: null, message };
  fake.refuse = { status: 400, body: { error: message, field: "credential", problems: [problem] } };
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog.locator(".field-error").filter({ hasText: message })).toBeFocused();
  await dialog.getByRole("button", { name: "Show advanced" }).click();
  for (const name of ["User name (optional)", "Password (optional)"]) {
    await expect(dialog.getByRole("group", { name }).getByLabel("Source")).toHaveValue("none");
  }
  await expect(line).toHaveText(PAIR_GONE);
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog).toBeHidden();
  expect(sent(fake, 1)["credential"]).toEqual({ api_key: typed(SECRET) });
});

test("in the advanced view a typed key replaces nothing by itself", async ({ page }) => {
  const stored = { username: STORED, password: STORED };
  const { fake, dialog, line } = await openEither(page, stored, "advanced");
  const key = dialog.getByRole("group", { name: "API key (optional)" });
  await key.getByLabel("Source").selectOption("stored");
  await key.getByLabel("Value").fill(SECRET);
  await expect(line).toBeEmpty();
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog).toBeHidden();
  expect(sent(fake, 0)["credential"]).toEqual({
    username: { source: "stored" },
    password: { source: "stored" },
    api_key: typed(SECRET),
  });
});

// The kind and the refusal are the real server's; its check writes and sends nothing.
for (const [name, width, height] of [
  ["qbittorrent", 1280, 720],
  ["qbittorrent", 390, 844],
  ["transmission", 1280, 720],
  ["transmission", 390, 844],
] as const) {
  test(`${name}: a refused login is marked and in view at ${width}x${height}`, async ({ page }) => {
    await page.setViewportSize({ width, height });
    const fake = withStored(
      name === "qbittorrent" ? { username: STORED, password: STORED } : {},
    );
    await logIn(page);
    const listed = (await (await page.request.get("api/v1/kinds")).json()) as {
      kinds: { name: string }[];
    };
    const kind = listed.kinds.find((found) => found.name === name)!;
    fake.kind = kind;
    fake.instances = [{ ...fake.instances[0], kind: name, options: {} }];
    const session = (await (await page.request.get("api/v1/session")).json()) as {
      csrf_token: string;
    };
    const parts = name === "qbittorrent" ? ["username", "api_key"] : ["username"];
    const answer = await page.request.post("api/v1/instances/check", {
      headers: {
        origin: new globalThis.URL(page.url()).origin,
        "x-csrf-token": session.csrf_token,
      },
      data: {
        saving: true,
        instance: {
          kind: name,
          name: "probe",
          url: URL,
          options: {},
          credential: Object.fromEntries(parts.map((part) => [part, typed("fake-value-0000")])),
        },
      },
    });
    const body = (await answer.json()) as Record<string, unknown>;
    await fake.install(page);
    await page.goto("./#/instances");
    await page.reload();
    const dialog = await edit(page);
    await dialog.getByLabel("User name (optional)").fill("fake-user");
    if (name === "qbittorrent") {
      await dialog.getByLabel("API key (optional)").fill(SECRET);
    }
    fake.refuse = { status: answer.status(), body };
    await dialog.getByRole("button", { name: "Save" }).click();
    const message = String(body["error"]);
    const note = dialog.locator(".field-error").filter({ hasText: message });
    await expect(note).toBeFocused();
    await expect(note).toBeInViewport({ ratio: 1 });
    // Not under the footer that stays in the window.
    const noteBox = (await note.boundingBox())!;
    const footer = (await dialog.locator(".modal-footer").boundingBox())!;
    expect(noteBox.y + noteBox.height).toBeLessThanOrEqual(footer.y);
    await expect(dialog.getByRole("alert")).toContainText(message);
    await expect(dialog.getByRole("alert")).toBeInViewport({ ratio: 1 });
  });
}

// --- the kind picker (#102) ----------------------------------------------------------------------

// Groups whose order (the server's group_rank) is not their alphabetical order.
function pickerKinds(fake: FakeInstances): void {
  fake.moreKinds = [
    { ...KIND, name: "fakeplex", title: "Fake Plex", group: "Media", group_rank: 2 },
    {
      ...KIND,
      name: "fakeseerr",
      title: "Fakeseerr",
      group: "Media",
      group_rank: 2,
      also: ["Overfake"],
    },
    { ...KIND, name: "fakebook", title: "Fake Books", group: "Books", group_rank: 3 },
    { ...KIND, name: "fakeqbit", title: "Fake qBit", group: "Downloads", group_rank: 1 },
  ];
}

test("the kind picker groups the apps by role and shows their own names", async ({ page }) => {
  const fake = new FakeInstances();
  pickerKinds(fake);
  await open(page, fake);
  await page.getByRole("button", { name: "Add instance" }).click();
  const picker = page.getByRole("dialog", { name: "Add instance" });
  await expect(picker.getByRole("heading", { level: 3 })).toHaveText([
    "Downloads",
    "Media",
    "Books",
    "Other",
  ]);
  const media = picker.getByRole("group", { name: "Media" }).getByRole("button");
  await expect(media).toHaveText(["Fake Plex", "Fakeseerr also Overfake"]);
  await expect(media.nth(1)).toHaveAccessibleName("Fakeseerr also Overfake");
  await picker.getByRole("button", { name: "Fake qBit" }).click();
  await expect(page.getByRole("dialog", { name: "Add Fake qBit" })).toBeVisible();
});

test("the kind picker filters as you type, and Enter picks the only match", async ({ page }) => {
  const fake = new FakeInstances();
  pickerKinds(fake);
  await open(page, fake);
  await page.getByRole("button", { name: "Add instance" }).click();
  const picker = page.getByRole("dialog", { name: "Add instance" });
  const find = picker.getByLabel("Find an app");
  await expect(find).toBeFocused();
  // Case, spaces and punctuation are ignored, and another name the app covers is found.
  await find.fill("over-FAKE");
  await expect(picker.getByRole("button", { name: /Fake/ })).toHaveText([
    "Fakeseerr also Overfake",
  ]);
  // Enter picks nothing while more than one app, or none, is shown.
  await find.fill("fake");
  await find.press("Enter");
  await expect(picker).toBeVisible();
  await find.fill("zzz");
  await expect(picker.getByText("No app matches.")).toBeVisible();
  await find.press("Enter");
  await expect(picker).toBeVisible();
  // A filter of only punctuation and spaces hides nothing.
  await find.fill(" - ");
  await expect(picker.getByRole("button", { name: /fake/i })).toHaveCount(5);
  await find.fill("plex");
  await find.press("Enter");
  await expect(page.getByRole("dialog", { name: "Add Fake Plex" })).toBeVisible();
});

test("a kind's note about its address shows under the URL field", async ({ page }) => {
  const fake = new FakeInstances();
  const note = "Use the address your media server uses for this app";
  fake.moreKinds = [
    { ...KIND, name: "fakeplex", title: "Fake Plex", group: "Media", group_rank: 2, url_note: note },
    { ...KIND, name: "fakebook", title: "Fake Books", group: "Books", group_rank: 3 },
  ];
  await open(page, fake);
  await page.getByRole("button", { name: "Add instance" }).click();
  await page.getByRole("dialog", { name: "Add instance" }).getByRole("button", { name: "Fake Plex" }).click();
  const editor = page.getByRole("dialog", { name: "Add Fake Plex" });
  await expect(editor.getByText(note)).toBeVisible();
  // It is inside the URL field's label, so the field is read with it.
  await expect(editor.locator("label", { hasText: "URL" }).getByText(note)).toBeVisible();
  await editor.getByRole("button", { name: "Cancel" }).click();
  await page.getByRole("button", { name: "Add instance" }).click();
  await page.getByRole("dialog", { name: "Add instance" }).getByRole("button", { name: "Fake Books" }).click();
  await expect(page.getByRole("dialog", { name: "Add Fake Books" })).toBeVisible();
  await expect(page.getByText(note)).toHaveCount(0);
});

test("a saved name that holds a stored password leaves the field empty and says why", async ({ page }) => {
  const fake = new FakeInstances();
  fake.instances = [
    {
      kind: "fakearr",
      name: "main",
      friendly_name: null,
      friendly_name_hidden: true,
      label: "Sonarr [REDACTED]",
      url: "http://192.0.2.10:1",
      enabled: true,
      credential: {},
      options: {},
      confirmed: true,
    },
  ];
  await fake.install(page);
  await logIn(page);
  await page.goto("./#/instances");
  await page.getByRole("button", { name: /main/ }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByLabel("Friendly name")).toHaveValue("");
  await expect(dialog.getByText(/contains a stored password or key, so pages show it hidden/)).toBeVisible();
  await dialog.getByLabel("Friendly name").fill("Main");
  await expect(dialog.getByText(/contains a stored password or key/)).toHaveCount(0);
});

// #530: every save that is written and not yet in force says so, on every page, from one place.
test("an instance saved and not yet in force says so, and the next save in force clears it", async ({
  page,
}) => {
  const fake = new FakeInstances();
  fake.instances = [SAVED];
  fake.applied = false;
  await open(page, fake);
  const dialog = await edit(page);
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog).toBeHidden();
  await expect(page.getByText("Saved, but it was not applied right away")).toHaveCount(1);
  // The reason is where the note says it is (#570); see token-unknown.spec.ts.
  await expect(page.getByText("Saved, but it was not applied right away")).toContainText(
    "the reason is on Home, under Needs attention",
  );
  // A Test changes nothing that is in force, so the note stays.
  const again = await edit(page);
  await again.getByRole("button", { name: "Test" }).click();
  await expect(again.getByRole("status")).toContainText("Test:");
  await expect(page.getByText("Saved, but it was not applied right away")).toHaveCount(1);
  fake.applied = true;
  await again.getByRole("button", { name: "Save" }).click();
  await expect(page.getByText("Saved, but it was not applied right away")).toHaveCount(0);
});

test("a delete and a confirm not yet in force say so too", async ({ page }) => {
  const fake = new FakeInstances();
  fake.instances = [{ ...SAVED, confirmed: false }];
  fake.applied = false;
  await open(page, fake);
  const dialog = await edit(page);
  await dialog.getByRole("button", { name: /Confirm address/ }).click();
  await expect(page.getByText("Saved, but it was not applied right away")).toHaveCount(1);
});

import { expect, type Page, test } from "@playwright/test";

import { FakeInstances, KIND, logIn, PASSWORD } from "./fake-api";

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

test("adding an instance asks for the password, and the form follows the kind", async ({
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
  await dialog.getByLabel("Name").fill("main");
  await dialog.getByLabel("URL").fill(URL);
  await dialog.getByLabel("Value").fill(SECRET);
  await dialog.getByLabel("Timeout (optional)").fill("45");
  await dialog.getByLabel("Mode (optional)").selectOption("slow");
  await dialog.getByRole("button", { name: "Save" }).click();

  await expect(dialog.getByText("needs your password")).toBeVisible();
  await dialog.getByLabel("Your password").fill("e2e-wrong-password-00");
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog.getByText("the password is wrong")).toBeVisible();
  await dialog.getByLabel("Your password").fill(PASSWORD);
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog).toBeHidden();
  await expect(page.getByRole("button", { name: /main/ })).toBeVisible();

  const [first, wrong, saved] = fake.writes();
  expect(first?.body).toEqual({
    revision: "r1",
    instance: {
      kind: "fakearr",
      name: "main",
      url: URL,
      enabled: true,
      credential: { api_key: { source: "stored", value: SECRET } },
      // Only what was set: verbose keeps its default by being left out.
      options: { timeout: 45, mode: "slow" },
    },
  });
  expect(wrong?.body?.["password"]).toBe("e2e-wrong-password-00");
  expect(saved?.body?.["password"]).toBe(PASSWORD);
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
  const value = dialog.getByLabel("Value");
  await expect(value).toHaveValue("");
  await expect(value).toHaveAttribute("placeholder", "set; type to replace it");

  await dialog.getByRole("button", { name: "Test" }).click();
  await expect(dialog.getByRole("status")).toHaveText(`Test: error: ${fake.testDetail}`);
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
  // A new source is a credential not yet confirmed for this address, so each asks again.
  async function saveWithPassword(): Promise<void> {
    await dialog.getByRole("button", { name: "Save" }).click();
    await dialog.getByLabel("Your password").fill(PASSWORD);
    await dialog.getByRole("button", { name: "Save" }).click();
    await expect(dialog).toBeHidden();
  }
  let dialog = await edit(page);
  const apiKey = dialog.getByRole("group", { name: "API key" });
  await apiKey.getByLabel("Source").selectOption("env");
  await apiKey.getByLabel("Variable name").fill("ARR_KEY");
  await saveWithPassword();

  dialog = await edit(page);
  await apiKey.getByLabel("Source").selectOption("file");
  await apiKey.getByLabel("File path").fill("/run/secrets/arr.env");
  await apiKey.getByLabel("Format").selectOption("dotenv");
  await apiKey.getByLabel("Key", { exact: true }).fill("ARR_KEY");
  await saveWithPassword();

  // A key typed for a dotenv file is not sent once the whole file is chosen instead.
  dialog = await edit(page);
  await apiKey.getByLabel("File path").fill("/run/secrets/arr.key");
  await apiKey.getByLabel("Format").selectOption("raw");
  await saveWithPassword();

  const saves = fake.writes().filter((call) => call.body?.["password"] === PASSWORD);
  const credentials = saves.map(
    (call) => (call.body?.["instance"] as Record<string, unknown>)["credential"],
  );
  expect(credentials).toEqual([
    { api_key: { source: "env", env: "ARR_KEY" } },
    { api_key: { source: "file", file: "/run/secrets/arr.env", format: "dotenv", key: "ARR_KEY" } },
    { api_key: { source: "file", file: "/run/secrets/arr.key", format: "raw" } },
  ]);
});

test("a new URL needs the password; a rate limit and a stale page are explained", async ({
  page,
}) => {
  const fake = new FakeInstances();
  fake.instances = [SAVED];
  await open(page, fake);
  const dialog = await edit(page);
  await dialog.getByLabel("URL").fill("http://198.51.100.9:8989");
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog.getByText("needs your password")).toBeVisible();

  fake.rateLimited = true;
  await dialog.getByLabel("Your password").fill(PASSWORD);
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog.getByRole("alert")).toHaveText(
    "too many failed logins; try again later (in 2 min)",
  );

  fake.rateLimited = false;
  fake.revision = "r9";
  await dialog.getByLabel("Your password").fill(PASSWORD);
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog.getByRole("alert")).toHaveText(
    "config.yaml changed since this page loaded. Close this form and refresh the page.",
  );
  expect(fake.instances).toEqual([SAVED]);
});

test("a withheld login is tried again only with the password, and once", async ({ page }) => {
  const fake = new FakeInstances();
  fake.instances = [SAVED];
  fake.loginWithheld = true;
  fake.testDetail = "a login with this credential was rejected";
  await open(page, fake);
  const dialog = await edit(page);
  const retry = dialog.getByRole("button", { name: "Send one login again" });
  await expect(retry).toHaveCount(0);
  await dialog.getByRole("button", { name: "Test" }).click();
  await expect(dialog.getByText("MCParr sends it no more")).toBeVisible();
  await retry.click();
  await expect(dialog.getByText("trying a rejected login again needs your password")).toBeVisible();
  await dialog.getByLabel("Your password").fill(PASSWORD);
  // Enter repeats the retry, not a plain Test.
  await dialog.getByLabel("Your password").press("Enter");
  await expect(dialog.getByRole("status")).toHaveText("Test: ok, version 1.0");
  await expect(retry).toHaveCount(0);
  expect(
    fake.writes().map((call) => [call.body?.["retry_login"], call.body?.["password"]]),
  ).toEqual([
    [undefined, undefined],
    [true, undefined],
    [true, PASSWORD],
  ]);
});

test("Enter pressed twice or held sends one retry", async ({ page }) => {
  const fake = new FakeInstances();
  fake.instances = [SAVED];
  fake.loginWithheld = true;
  fake.retryDelayMs = 500;
  await open(page, fake);
  const dialog = await edit(page);
  await dialog.getByRole("button", { name: "Test" }).click();
  await dialog.getByRole("button", { name: "Send one login again" }).click();
  const input = dialog.getByLabel("Your password");
  await input.fill(PASSWORD);
  await input.press("Enter");
  await page.keyboard.press("Enter");
  await page.keyboard.down("Enter");
  await page.keyboard.down("Enter");
  await page.keyboard.up("Enter");
  await expect(dialog.getByRole("status")).toHaveText("Test: ok, version 1.0");
  const retries = fake.writes().filter((call) => call.body?.["password"] === PASSWORD);
  expect(retries).toHaveLength(1);
  expect(retries[0]?.body?.["retry_login"]).toBe(true);
});

test("Enter in the password prompt repeats Test, and never saves", async ({ page }) => {
  const fake = new FakeInstances();
  fake.instances = [{ ...SAVED, confirmed: false }];
  await open(page, fake);
  const dialog = await edit(page);
  await dialog.getByRole("button", { name: "Test" }).click();
  await expect(dialog.getByText("needs your password")).toBeVisible();
  await dialog.getByLabel("Your password").fill(PASSWORD);
  await dialog.getByLabel("Your password").press("Enter");
  await expect(dialog.getByRole("status")).toHaveText("Test: error: unreachable");
  expect(fake.writes().map((call) => [call.path, call.body?.["password"]])).toEqual([
    ["instances/test", undefined],
    ["instances/test", PASSWORD],
  ]);
});

test("a click on Save after a Test's password prompt saves, and tests nothing more", async ({
  page,
}) => {
  const fake = new FakeInstances();
  fake.instances = [{ ...SAVED, confirmed: false }];
  await open(page, fake);
  const dialog = await edit(page);
  await dialog.getByRole("button", { name: "Test" }).click();
  await expect(dialog.getByText("needs your password")).toBeVisible();
  await dialog.getByLabel("Your password").fill(PASSWORD);
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog).toBeHidden();
  expect(fake.writes().map((call) => [call.method, call.path, call.body?.["password"]])).toEqual([
    ["POST", "instances/test", undefined],
    ["PUT", "instances/main", PASSWORD],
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
  await expect(dialog.getByLabel("Name")).toBeVisible();
  await expect(dialog.getByText("Give one credential")).toHaveCount(0);
});

test("a kind with one credential shows no choice", async ({ page }) => {
  const fake = new FakeInstances();
  await open(page, fake);
  await page.getByRole("button", { name: "Add instance" }).click();
  await page.getByRole("button", { name: "fakearr" }).click();
  const dialog = page.getByRole("dialog", { name: "Add fakearr" });
  await expect(dialog.getByLabel("Name")).toBeVisible();
  await expect(dialog.getByText("Give one credential")).toHaveCount(0);
});

test("an empty password is never sent", async ({ page }) => {
  const fake = new FakeInstances();
  fake.instances = [{ ...SAVED, confirmed: false }];
  await open(page, fake);
  const dialog = await edit(page);
  await dialog.getByRole("button", { name: "Test" }).click();
  await expect(dialog.getByText("needs your password")).toBeVisible();
  await dialog.getByRole("button", { name: "Test" }).click();
  await expect(dialog.getByRole("alert")).toHaveText("Enter your password");
  expect(fake.writes()).toHaveLength(1);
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

test("the password a Test asks for is not an edit, so Escape closes at once", async ({ page }) => {
  const fake = new FakeInstances();
  fake.instances = [{ ...SAVED, confirmed: false }];
  await open(page, fake);
  const dialog = await edit(page);
  await dialog.getByRole("button", { name: "Test" }).click();
  await dialog.getByLabel("Your password").fill("half-typed");
  await page.keyboard.press("Escape");
  await expect(dialog).toBeHidden();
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

test("a Save after a Test the password confirmed, with the same values, asks no more", async ({
  page,
}) => {
  const fake = new FakeInstances();
  fake.instances = [{ ...SAVED, confirmed: false }];
  await open(page, fake);
  const dialog = await edit(page);
  await dialog.getByRole("button", { name: "Test" }).click();
  await dialog.getByLabel("Your password").fill(PASSWORD);
  await dialog.getByRole("button", { name: "Test" }).click();
  await expect(dialog.getByRole("status")).toHaveText("Test: error: unreachable");
  await expect(dialog.getByLabel("Your password")).toBeHidden();
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog).toBeHidden();
  expect(fake.writes().map((call) => [call.method, call.path, call.body?.["password"]])).toEqual([
    ["POST", "instances/test", undefined],
    ["POST", "instances/test", PASSWORD],
    ["PUT", "instances/main", undefined],
  ]);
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
  await dialog.getByLabel("Name", { exact: true }).fill("main");
  await dialog.getByLabel("URL").fill(URL);
  await dialog.getByLabel("API key").fill(SECRET);
  // Typed and cleared, an optional part never set stays not set.
  await dialog.getByLabel("User name (optional)").fill("someone");
  await dialog.getByLabel("User name (optional)").fill("");
  await dialog.getByRole("button", { name: "Save" }).click();
  await dialog.getByLabel("Your password").fill(PASSWORD);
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

import { expect, test } from "@playwright/test";

import { FakeInstances, logIn, PASSWORD } from "./fake-api";

const SECRET = "fake-api-key-0000";
const SAVED = {
  kind: "fakearr",
  name: "main",
  url: "http://192.0.2.10:8989",
  enabled: true,
  credential: { api_key: { source: "stored", set: true } },
  options: { timeout: 30, mode: "fast", verbose: false },
  confirmed: true,
};

test("adding an instance asks for the password, and the form follows the kind", async ({
  page,
}) => {
  const fake = new FakeInstances();
  await fake.install(page);
  await logIn(page);
  await page.getByRole("link", { name: "Instances" }).click();
  await expect(page.getByText("No instances yet")).toBeVisible();

  await page.getByRole("button", { name: "Add instance" }).click();
  await page.getByRole("button", { name: "fakearr" }).click();
  const dialog = page.getByRole("dialog", { name: "Add fakearr" });
  await dialog.getByLabel("Name").fill("main");
  await dialog.getByLabel("URL").fill("http://192.0.2.10:8989");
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
      url: "http://192.0.2.10:8989",
      enabled: true,
      credential: { api_key: { source: "stored", value: SECRET } },
      options: { timeout: 45, mode: "slow", verbose: false },
    },
  });
  expect(wrong?.body?.["password"]).toBe("e2e-wrong-password-00");
  expect(saved?.body?.["password"]).toBe(PASSWORD);
});

test("editing keeps a stored value it never shows, and Test results are text", async ({
  page,
}) => {
  const fake = new FakeInstances();
  fake.instances = [SAVED];
  fake.testDetail = '<img src=x onerror="document.title=1">';
  await fake.install(page);
  await logIn(page);
  await page.goto("./#/instances");
  await page.getByRole("button", { name: /main/ }).click();
  const dialog = page.getByRole("dialog", { name: "Edit main" });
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
  expect(saved?.method).toBe("PUT");
  expect(saved?.path).toBe("instances/main");
  expect(saved?.body).toEqual({
    revision: "r1",
    instance: {
      kind: "fakearr",
      name: "main",
      url: SAVED.url,
      enabled: true,
      credential: { api_key: { source: "stored" } },
      options: SAVED.options,
    },
  });
});

test("a credential can name an environment variable or a file instead", async ({ page }) => {
  const fake = new FakeInstances();
  fake.instances = [SAVED];
  await fake.install(page);
  await logIn(page);
  await page.goto("./#/instances");
  await page.getByRole("button", { name: /main/ }).click();
  const dialog = page.getByRole("dialog", { name: "Edit main" });
  await dialog.getByLabel("Source").selectOption("env");
  await dialog.getByLabel("Variable name").fill("ARR_KEY");
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog).toBeHidden();

  await page.getByRole("button", { name: /main/ }).click();
  await dialog.getByLabel("Source").selectOption("file");
  await dialog.getByLabel("File path").fill("/run/secrets/arr.env");
  await dialog.getByLabel("Format").selectOption("dotenv");
  await dialog.getByLabel("Key", { exact: true }).fill("ARR_KEY");
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog).toBeHidden();

  const credentials = fake.writes().map((call) => {
    const instance = call.body?.["instance"] as Record<string, unknown>;
    return instance["credential"];
  });
  expect(credentials).toEqual([
    { api_key: { source: "env", env: "ARR_KEY" } },
    { api_key: { source: "file", file: "/run/secrets/arr.env", format: "dotenv", key: "ARR_KEY" } },
  ]);
});

test("a bad option is refused in the form, and delete asks first", async ({ page }) => {
  const fake = new FakeInstances();
  fake.instances = [SAVED];
  await fake.install(page);
  await logIn(page);
  await page.goto("./#/instances");
  await page.getByRole("button", { name: /main/ }).click();
  const dialog = page.getByRole("dialog", { name: "Edit main" });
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

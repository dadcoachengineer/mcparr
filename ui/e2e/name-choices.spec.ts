import { expect, type Page, test } from "@playwright/test";

import { FakeInstances, KIND, logIn } from "./fake-api";

// An option that is a list of names, chosen with checkboxes (#503). The app's names are routed in
// the browser, so no app is asked; the route and its rules are tested in Python.

const DOCKER = {
  ...KIND,
  name: "docker",
  title: "Docker",
  credential_parts: [],
  url_required: true,
  choices: ["log_containers"],
  options: {
    type: "object",
    title: "Options",
    properties: {
      log_containers: {
        type: "array",
        items: { type: "string" },
        title: "Containers whose logs may be read",
        description: 'The names of the containers docker_logs may read, as a list such as ["sonarr"].',
        default: [],
      },
    },
  },
};

const NAMES = ["sonarr", "radarr", "plex", "nginx", "db-1"];

function saved(extra: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    kind: "docker",
    name: "box",
    app: "Docker",
    url: "http://192.0.2.20:2375",
    enabled: true,
    credential: {},
    options: {},
    confirmed: true,
    ...extra,
  };
}

async function open(
  page: Page,
  fake: FakeInstances,
  advanced = false,
): Promise<void> {
  fake.kind = DOCKER;
  await fake.install(page);
  await logIn(page);
  await page.evaluate((on) => window.localStorage.setItem("mcparr.instances.advanced", String(on)), advanced);
  await page.goto("./#/instances");
  await page.reload();
}

function group(page: Page) {
  return page.getByRole("dialog").getByRole("group", { name: /Containers whose logs may be read/ });
}

async function edit(page: Page) {
  await page.getByRole("button", { name: /box/ }).click();
  return page.getByRole("dialog", { name: "Edit box" });
}

test("the containers are checkboxes by name, none checked, no select all, a count and a search", async ({
  page,
}) => {
  const fake = new FakeInstances();
  fake.instances = [saved()];
  fake.choices["box"] = { names: NAMES };
  await open(page, fake);
  await edit(page);
  const choices = group(page);
  await expect(choices.getByRole("checkbox")).toHaveCount(NAMES.length);
  await expect(choices.getByRole("checkbox", { checked: true })).toHaveCount(0);
  await expect(choices.getByText("0 checked.")).toBeVisible();
  await expect(choices.getByRole("button", { name: /all/i })).toHaveCount(0);
  // In order of name, numbers in their natural order.
  await expect(choices.locator("input[data-choice]")).toHaveCount(NAMES.length);
  expect(await choices.locator("input[data-choice]").evaluateAll((all) => all.map((i) => i.getAttribute("data-choice")))).toEqual(
    ["db-1", "nginx", "plex", "radarr", "sonarr"],
  );
  await choices.getByLabel("Search the containers").fill("ra");
  await expect(choices.getByRole("checkbox")).toHaveCount(1);
  await choices.getByRole("checkbox", { name: "radarr" }).check();
  await expect(choices.getByText("1 checked.")).toBeVisible();
  // The checked come first, and a search does not hide them.
  await choices.getByLabel("Search the containers").fill("zzz");
  await expect(choices.getByText("No container matches.")).toBeVisible();
  await expect(choices.getByRole("checkbox", { name: "radarr" })).toBeChecked();
  await choices.getByLabel("Search the containers").fill("");
  expect(await choices.locator("input[data-choice]").first().getAttribute("data-choice")).toBe("radarr");
  await page.getByRole("dialog").getByRole("button", { name: "Save" }).click();
  await expect(page.getByRole("dialog")).toBeHidden();
  const sent = fake.writes()[0]?.body?.["instance"] as { options: Record<string, unknown> };
  expect(sent.options).toEqual({ log_containers: ["radarr"] });
});

test("a checked name the app no longer has stays, marked, until it is unchecked", async ({ page }) => {
  const fake = new FakeInstances();
  fake.instances = [saved({ options: { log_containers: ["gone", "sonarr"] } })];
  fake.choices["box"] = { names: NAMES };
  await open(page, fake);
  await edit(page);
  const choices = group(page);
  await expect(choices.getByText("2 checked.")).toBeVisible();
  const gone = choices.locator("li", { hasText: "gone" });
  await expect(gone.getByText("not found")).toBeVisible();
  await expect(choices.locator("li", { hasText: "sonarr" }).getByText("not found")).toHaveCount(0);
  // Checking another does not drop it, and a save sends it.
  await choices.getByRole("checkbox", { name: "plex" }).check();
  await page.getByRole("dialog").getByRole("button", { name: "Save" }).click();
  await expect(page.getByRole("dialog")).toBeHidden();
  const sent = fake.writes()[0]?.body?.["instance"] as { options: Record<string, unknown> };
  expect(sent.options).toEqual({ log_containers: ["gone", "sonarr", "plex"] });
});

test("unchecking the last name sends an empty list, and an untouched save sends what was there", async ({
  page,
}) => {
  const fake = new FakeInstances();
  fake.instances = [saved({ options: { log_containers: ["sonarr"] } })];
  fake.choices["box"] = { names: NAMES };
  await open(page, fake);
  let dialog = await edit(page);
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog).toBeHidden();
  expect((fake.writes()[0]?.body?.["instance"] as { options: unknown }).options).toEqual({
    log_containers: ["sonarr"],
  });
  dialog = await edit(page);
  await group(page).getByRole("checkbox", { name: "sonarr" }).uncheck();
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog).toBeHidden();
  expect((fake.writes()[1]?.body?.["instance"] as { options: unknown }).options).toEqual({
    log_containers: [],
  });
});

test("names that cannot be read say so, and can be typed one at a time", async ({ page }) => {
  const fake = new FakeInstances();
  fake.instances = [saved()];
  fake.choices["box"] = { error: "the proxy did not answer" };
  await open(page, fake);
  await edit(page);
  const choices = group(page);
  await expect(choices.getByText("The containers can't be read: the proxy did not answer.")).toBeVisible();
  await expect(choices.getByRole("checkbox")).toHaveCount(0);
  await choices.getByLabel("Container name").fill("sonarr");
  await choices.getByRole("button", { name: "Add", exact: true }).click();
  await choices.getByLabel("Container name").fill("sonarr");
  await choices.getByRole("button", { name: "Add", exact: true }).click();
  await expect(choices.getByText("sonarr is checked already.")).toBeVisible();
  await choices.getByLabel("Container name").fill("radarr");
  await choices.getByLabel("Container name").press("Enter");
  await expect(choices.getByText("2 checked.")).toBeVisible();
  // Nothing says "not found" where the names could not be read: they are not known.
  await expect(choices.getByText("not found")).toHaveCount(0);
  await page.getByRole("dialog").getByRole("button", { name: "Save" }).click();
  await expect(page.getByRole("dialog")).toBeHidden();
  const sent = fake.writes()[0]?.body?.["instance"] as { options: Record<string, unknown> };
  expect(sent.options).toEqual({ log_containers: ["sonarr", "radarr"] });
});

test("a new instance cannot be read yet, and says so", async ({ page }) => {
  const fake = new FakeInstances();
  await open(page, fake);
  await page.getByRole("button", { name: "Add instance" }).click();
  await page.getByRole("dialog").getByRole("button", { name: "Docker" }).click();
  const choices = group(page);
  await expect(choices.getByText(/can be listed once the instance is saved/)).toBeVisible();
  expect(fake.calls.filter((call) => call.path.includes("choices"))).toHaveLength(0);
  await choices.getByLabel("Container name").fill("sonarr");
  await choices.getByRole("button", { name: "Add", exact: true }).click();
  await expect(choices.getByRole("checkbox", { name: "sonarr" })).toBeChecked();
});

test("the JSON field is there with the advanced setting, and follows the boxes", async ({ page }) => {
  const fake = new FakeInstances();
  fake.instances = [saved({ options: { log_containers: ["sonarr"] } })];
  fake.choices["box"] = { names: NAMES };
  await open(page, fake, true);
  await edit(page);
  const choices = group(page);
  const json = choices.getByLabel("Containers whose logs may be read (JSON)");
  await expect(json).toHaveValue(/sonarr/);
  await choices.getByRole("checkbox", { name: "plex" }).check();
  await expect(json).toHaveValue(/plex/);
  await json.fill('["nginx"]');
  await expect(choices.getByRole("checkbox", { name: "nginx" })).toBeChecked();
  await expect(choices.getByText("1 checked.")).toBeVisible();
  await json.fill("[1, 2");
  await expect(choices.getByRole("alert").first()).toContainText("not a list of names");
  await expect(choices.getByRole("checkbox", { name: "plex" })).toBeDisabled();
});

test("without the advanced setting there is no JSON field", async ({ page }) => {
  const fake = new FakeInstances();
  fake.instances = [saved()];
  fake.choices["box"] = { names: NAMES };
  await open(page, fake);
  await edit(page);
  await expect(group(page).getByLabel(/\(JSON\)/)).toHaveCount(0);
});

test("the keyboard checks a name and keeps its place, and the list is read out", async ({ page }) => {
  const fake = new FakeInstances();
  fake.instances = [saved()];
  fake.choices["box"] = { names: NAMES };
  await open(page, fake);
  await edit(page);
  const choices = group(page);
  const radarr = choices.getByRole("checkbox", { name: "radarr" });
  await radarr.focus();
  await page.keyboard.press("Space");
  await expect(radarr).toBeChecked();
  await expect(radarr).toBeFocused();
  await page.keyboard.press("Space");
  await expect(radarr).not.toBeChecked();
  await expect(radarr).toBeFocused();
  await expect(choices.getByRole("status").filter({ hasText: "checked." })).toHaveAttribute(
    "aria-live",
    "polite",
  );
  await expect(choices.getByRole("list", { name: "Other containers" })).toBeVisible();
});

test("a long name fits at 320 pixels", async ({ page }) => {
  const long = "x".repeat(80);
  const fake = new FakeInstances();
  fake.instances = [saved({ options: { log_containers: [long] } })];
  fake.choices["box"] = { names: [...NAMES, long, "y".repeat(90)] };
  await page.setViewportSize({ width: 320, height: 700 });
  await open(page, fake);
  await edit(page);
  await expect(group(page).getByText("1 checked.")).toBeVisible();
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth),
  ).toBeLessThanOrEqual(0);
  const box = await page.getByRole("dialog").boundingBox();
  expect(box !== null && box.x >= 0 && box.x + box.width <= 320).toBe(true);
  const inner = await group(page).evaluate((el) => el.scrollWidth <= el.clientWidth + 1);
  expect(inner).toBe(true);
});

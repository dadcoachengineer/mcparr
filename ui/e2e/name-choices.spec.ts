import type { Page } from "@playwright/test";
import { expect, test } from "./test";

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
  await expect(choices.getByText("No other container matches.")).toBeVisible();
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

const MEDIA = ["sonarr", "radarr", "plex"];

function host(others: number): { name: string; media: boolean; stopped: boolean }[] {
  return [
    ...MEDIA.map((name) => ({ name, media: true, stopped: name === "plex" })),
    ...Array.from({ length: others }, (_, i) => ({ name: `svc-${String(i).padStart(2, "0")}`, media: false, stopped: false })),
  ];
}

test("the text says all containers are listed, and the groups show with their counts", async ({ page }) => {
  const fake = new FakeInstances();
  fake.instances = [saved({ options: { log_containers: ["sonarr", "gone"] } })];
  fake.choices["box"] = { names: [], items: host(4) };
  await open(page, fake);
  await edit(page);
  const choices = group(page);
  await expect(
    choices.getByText(
      "All containers on this Docker host are listed below, not only media services. Check only the ones whose logs MCParr may read. A log can hold more than you expect.",
    ),
  ).toBeVisible();
  await expect(choices.getByRole("heading", { name: "Checked (2)" })).toBeVisible();
  await expect(choices.getByRole("heading", { name: "Media services (2)" })).toBeVisible();
  await expect(choices.getByRole("heading", { name: "Other containers (4)" })).toBeVisible();
  // A stopped one is marked, and nothing is checked in advance in any group.
  await expect(choices.locator("li", { hasText: "plex" }).getByText("stopped")).toBeVisible();
  await expect(choices.getByRole("checkbox", { checked: true })).toHaveCount(2);
  await expect(choices.getByRole("button", { name: /all/i })).toHaveCount(0);
  // The typed-name field is for names that can't be read.
  await expect(choices.getByLabel("Container name")).toHaveCount(0);
});

test("a group with no entries doesn't show", async ({ page }) => {
  const fake = new FakeInstances();
  fake.instances = [saved()];
  fake.choices["box"] = { names: [], items: host(0).filter((i) => i.media) };
  await open(page, fake);
  await edit(page);
  const choices = group(page);
  await expect(choices.getByRole("heading", { name: "Media services (3)" })).toBeVisible();
  await expect(choices.getByRole("heading", { name: /Checked/ })).toHaveCount(0);
  await expect(choices.getByRole("heading", { name: /Other containers/ })).toHaveCount(0);
});

test("many other containers are folded with their count, and a search opens them", async ({ page }) => {
  const fake = new FakeInstances();
  fake.instances = [saved()];
  fake.choices["box"] = { names: [], items: host(60) };
  await open(page, fake);
  await edit(page);
  const choices = group(page);
  await expect(choices.getByRole("heading", { name: "Other containers (60)" })).toBeVisible();
  await expect(choices.getByRole("checkbox", { name: "svc-07" })).toBeHidden();
  await expect(choices.getByRole("checkbox", { name: "sonarr" })).toBeVisible();
  // The search goes over every group, and opens the folded one where it finds something.
  await choices.getByLabel("Search the containers").fill("svc-07");
  await expect(choices.getByRole("checkbox", { name: "svc-07" })).toBeVisible();
  await expect(choices.getByRole("heading", { name: "Other containers (1)" })).toBeVisible();
  await choices.getByLabel("Search the containers").fill("sonarr");
  await expect(choices.getByRole("heading", { name: /Other containers/ })).toHaveCount(0);
  await expect(choices.getByRole("checkbox", { name: "sonarr" })).toBeVisible();
  // Open by hand, it stays open.
  await choices.getByLabel("Search the containers").fill("");
  await choices.getByText("Other containers (60)").click();
  await expect(choices.getByRole("checkbox", { name: "svc-07" })).toBeVisible();
  await choices.getByRole("checkbox", { name: "svc-07" }).check();
  await expect(choices.getByRole("heading", { name: "Checked (1)" })).toBeVisible();
  await expect(choices.getByRole("checkbox", { name: "svc-07" })).toBeFocused();
});

test("a host of only media services lists them under one heading", async ({ page }) => {
  const fake = new FakeInstances();
  fake.instances = [saved()];
  fake.choices["box"] = { names: [], items: host(0).filter((i) => i.media) };
  await page.setViewportSize({ width: 320, height: 700 });
  await open(page, fake);
  await edit(page);
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth),
  ).toBeLessThanOrEqual(0);
});

// The page has no way to change `instance` or `option` of a mounted list (the dialog is modal and the
// button ignores clicks while it reads), so the `current` guard in NameChoices cannot be reached
// here: closing the dialog unmounts the list, and this test holds that a late answer of the first
// instance never shows in the second one's dialog.
test("an answer that comes after the dialog moved to another instance is not shown", async ({
  page,
}) => {
  const fake = new FakeInstances();
  fake.instances = [saved(), saved({ name: "other" })];
  await open(page, fake);
  const held: (() => Promise<void>)[] = [];
  const item = (name: string): { name: string; media: boolean; stopped: boolean } => ({
    name,
    media: false,
    stopped: false,
  });
  await page.route(/\/instances\/box\/choices\/log_containers$/, (route) => {
    // The first instance's read hangs, and is answered after the second one's.
    held.push(() => route.fulfill({ json: { names: ["old-name"], items: [item("old-name")] } }));
    return Promise.resolve();
  });
  await page.route(/\/instances\/other\/choices\/log_containers$/, (route) =>
    route.fulfill({ json: { names: ["new-name"], items: [item("new-name")] } }),
  );
  await edit(page);
  await expect(group(page).getByText("Reading the containers from the app.")).toBeVisible();
  await page.getByRole("dialog").getByRole("button", { name: "Cancel" }).click();
  await page.getByRole("button", { name: /other/ }).click();
  await expect(group(page).getByRole("checkbox", { name: "new-name" })).toBeVisible();
  for (const answer of held) {
    await answer();
  }
  await page.waitForTimeout(300);
  await expect(group(page).getByRole("checkbox", { name: "old-name" })).toHaveCount(0);
  await expect(group(page).getByRole("checkbox", { name: "new-name" })).toBeVisible();
});

test("quick clicks on Read again while it reads send one request, and the focus stays", async ({
  page,
}) => {
  const fake = new FakeInstances();
  fake.instances = [saved()];
  await open(page, fake);
  const held: (() => Promise<void>)[] = [];
  let reads = 0;
  const item = (name: string): { name: string; media: boolean; stopped: boolean } => ({
    name,
    media: false,
    stopped: false,
  });
  await page.route(/\/instances\/box\/choices\/log_containers$/, (route) => {
    reads += 1;
    if (reads === 1) {
      held.push(() => route.fulfill({ json: { names: ["first"], items: [item("first")] } }));
      return Promise.resolve();
    }
    return route.fulfill({ json: { names: ["second"], items: [item("second")] } });
  });
  await edit(page);
  const choices = group(page);
  await expect(choices.getByText("Reading the containers from the app.")).toBeVisible();
  const again = choices.getByRole("button", { name: "Read the containers again" });
  await again.focus();
  // Playwright waits for a button that is aria-disabled, as a person's click would not; force it.
  await again.click({ force: true });
  await again.click({ force: true });
  await expect(again).toHaveAttribute("aria-disabled", "true");
  await expect(again).toBeFocused();
  expect(reads).toBe(1);
  for (const answer of held) {
    await answer();
  }
  await expect(choices.getByRole("checkbox", { name: "first" })).toBeVisible();
  await expect(again).not.toHaveAttribute("aria-disabled", "true");
  await again.click();
  await expect(choices.getByRole("checkbox", { name: "second" })).toBeVisible();
  expect(reads).toBe(2);
});

test("Read the containers again reads again, and keeps what was checked and not saved", async ({
  page,
}) => {
  const fake = new FakeInstances();
  fake.instances = [saved()];
  fake.choices["box"] = { names: ["one", "two"] };
  await open(page, fake);
  await edit(page);
  const choices = group(page);
  await choices.getByRole("checkbox", { name: "one" }).check();
  const before = fake.calls.filter((call) => call.path.includes("choices")).length;
  fake.choices["box"] = { names: ["one", "two", "three"] };
  await choices.getByRole("button", { name: "Read the containers again" }).click();
  await expect(choices.getByRole("checkbox", { name: "three" })).toBeVisible();
  expect(fake.calls.filter((call) => call.path.includes("choices")).length).toBe(before + 1);
  await expect(choices.getByRole("checkbox", { name: "one" })).toBeChecked();
  await expect(choices.getByText("1 checked.")).toBeAttached();
  // A name that is gone on the second read stays, marked, until it is unchecked.
  fake.choices["box"] = { names: ["two", "three"] };
  await choices.getByRole("button", { name: "Read the containers again" }).click();
  await expect(choices.locator("li", { hasText: "one" }).getByText("not found")).toBeVisible();
});

test("an address edited and not saved says the names are from the saved one", async ({ page }) => {
  const fake = new FakeInstances();
  fake.instances = [saved()];
  fake.choices["box"] = { names: NAMES };
  await open(page, fake);
  const dialog = await edit(page);
  const note = "These are the containers at the saved address. Save first to see the new host's.";
  await expect(dialog.getByText(note)).toHaveCount(0);
  await dialog.getByLabel("URL").fill("http://192.0.2.99:2375");
  await expect(dialog.getByText(note)).toBeVisible();
  await dialog.getByLabel("URL").fill("http://192.0.2.20:2375");
  await expect(dialog.getByText(note)).toHaveCount(0);
});

test("the count is for a screen reader only, and the search field lines up with the fields above", async ({
  page,
}) => {
  const fake = new FakeInstances();
  fake.instances = [saved({ options: { log_containers: ["sonarr"] } })];
  fake.choices["box"] = { names: NAMES };
  await open(page, fake);
  const dialog = await edit(page);
  const choices = group(page);
  const count = choices.getByRole("status").filter({ hasText: "1 checked." });
  await expect(count).toHaveClass(/visually-hidden/);
  await expect(choices.getByRole("heading", { name: "Checked (1)" })).toBeVisible();
  const search = await choices.getByLabel("Search the containers").boundingBox();
  const url = await dialog.getByLabel("URL").boundingBox();
  expect(search !== null && url !== null && Math.abs(search.x - url.x) <= 1).toBe(true);
});

test("a search is not an edit: closing asks only after something was changed (#463)", async ({
  page,
}) => {
  const fake = new FakeInstances();
  fake.instances = [saved()];
  fake.choices["box"] = { names: NAMES };
  await open(page, fake);
  const asked: string[] = [];
  page.on("dialog", (dialog) => {
    asked.push(dialog.message());
    void dialog.dismiss();
  });
  await edit(page);
  await group(page).getByLabel("Search the containers").fill("ra");
  await page.keyboard.press("Escape");
  await expect(page.getByRole("dialog")).toBeHidden();
  // Nor does a search arm the question for leaving the page.
  await edit(page);
  await group(page).getByLabel("Search the containers").fill("ra");
  await page.evaluate(() => {
    window.location.hash = "#/home";
  });
  await expect(page).toHaveURL(/#\/home$/);
  expect(asked).toEqual([]);

  await page.goto("./#/instances");
  await edit(page);
  await group(page).getByLabel("Search the containers").fill("ra");
  await group(page).getByRole("checkbox", { name: "radarr" }).check();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("dialog").getByText("Discard your changes?")).toBeVisible();
});

test("Enter in the search saves nothing, and Enter in the typed name only adds (#570)", async ({
  page,
}) => {
  const fake = new FakeInstances();
  fake.instances = [saved()];
  fake.choices["box"] = { names: NAMES };
  await open(page, fake);
  await edit(page);
  const choices = group(page);
  await choices.getByRole("checkbox", { name: "radarr" }).check();
  const search = choices.getByLabel("Search the containers");
  await search.fill("pl");
  await search.press("Enter");
  // Half chosen: the form is still open, nothing was sent, and the choice stands.
  await expect(page.getByRole("dialog")).toBeVisible();
  expect(fake.writes()).toEqual([]);
  await expect(choices.getByRole("checkbox", { name: "radarr" })).toBeChecked();
  await expect(search).toHaveValue("pl");
});

test("Enter in the typed name does not save the form, and an input method's Enter adds nothing (#570)", async ({
  page,
}) => {
  const fake = new FakeInstances();
  fake.instances = [saved()];
  fake.choices["box"] = { error: "no answer" };
  await open(page, fake);
  await edit(page);
  const typed = page.getByRole("dialog").getByLabel(/name$/i).last();
  await typed.fill("nginx");
  await typed.dispatchEvent("keydown", { key: "Enter", isComposing: true });
  await expect(page.getByRole("dialog").getByText(/Checked \(/)).toHaveCount(0);
  await typed.press("Enter");
  await expect(page.getByRole("dialog")).toBeVisible();
  expect(fake.writes()).toEqual([]);
  await expect(page.getByRole("dialog").getByRole("checkbox", { name: "nginx" })).toBeChecked();
});

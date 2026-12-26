import type { Page } from "@playwright/test";
import { expect, test } from "./test";

import { FakeInstances, KIND, logIn } from "./fake-api";

// The log check on a saved Docker instance's form (#480): a container, a button, and only counts.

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
        description: null,
        default: [],
      },
    },
  },
};
const NAMES = ["bazarr", "radarr", "sonarr", "db"];
const SAVED = {
  kind: "docker",
  name: "box",
  app: "Docker",
  url: "http://192.0.2.20:2375",
  enabled: true,
  credential: {},
  options: { log_containers: ["sonarr"] },
  confirmed: true,
};
const FOUND = {
  lines_read: 480,
  lines_asked: 500,
  lines_checked: 500,
  lines_available: 500,
  stopped: null,
  tracker_links: 3,
  links_with_login: 1,
  emails: 2,
  addresses: 11,
  other_values: 9,
  already_hidden: 0,
};
const NOTHING = {
  ...FOUND,
  tracker_links: 0,
  links_with_login: 0,
  emails: 0,
  addresses: 0,
  other_values: 0,
};

async function open(page: Page, fake: FakeInstances) {
  fake.kind = DOCKER;
  fake.instances = [SAVED];
  fake.choices = { box: { names: NAMES } };
  await fake.install(page);
  await logIn(page);
  await page.goto("./#/instances");
  await page.reload();
  await page.getByRole("button", { name: /box/ }).click();
  return page.getByRole("dialog", { name: "Edit box" });
}

test("the check offers every container, ticked or not, and says what it will and will not do", async ({
  page,
}) => {
  const dialog = await open(page, new FakeInstances());
  const box = dialog.getByRole("region", { name: "Check a log" });
  await expect(box).toContainText("Any container works, ticked above or not.");
  await expect(box).toContainText("The counts are a help, not a promise");
  await expect(
    box.getByRole("combobox", { name: "Container" }).locator("option"),
  ).toHaveText(NAMES);
  await expect(box.getByRole("table")).toHaveCount(0);
});

test("while it runs the button is busy and the page says what is read; then the counts come", async ({
  page,
}) => {
  const fake = new FakeInstances();
  fake.logChecks = { radarr: FOUND };
  let release: () => void = () => undefined;
  fake.logCheckGate = new Promise((resolve) => {
    release = resolve;
  });
  const dialog = await open(page, fake);
  const box = dialog.getByRole("region", { name: "Check a log" });
  await box.getByRole("combobox", { name: "Container" }).selectOption("radarr");
  await box.getByRole("button", { name: "Check log" }).click();
  await expect(box.getByRole("button", { name: "Checking…" })).toHaveAttribute(
    "aria-disabled",
    "true",
  );
  await expect(box.getByRole("status")).toContainText(
    "Reading the last 500 lines of radarr.",
  );
  release();

  await expect(box).toContainText(
    "26 values MCParr would hide in 480 lines of radarr.",
  );
  const rows = await box.getByRole("row").allTextContents();
  expect(rows).toEqual([
    "WhatFound",
    "Tracker links3",
    "Links with a login1",
    "Email addresses2",
    "IP addresses11",
    "Other values hidden (keys, tokens, passwords, cookies and the like)9",
  ]);
  await expect(box).toContainText(
    "radarr is not ticked above, so an assistant cannot read its log.",
  );
  expect(fake.writes().map((c) => [c.path, c.body])).toEqual([
    ["instances/box/log-check", { container: "radarr" }],
  ]);
});

test("a log with nothing to hide is not shown as safe", async ({ page }) => {
  const fake = new FakeInstances();
  fake.logChecks = { sonarr: NOTHING };
  const dialog = await open(page, fake);
  const box = dialog.getByRole("region", { name: "Check a log" });
  await box.getByRole("combobox", { name: "Container" }).selectOption("sonarr");
  await box.getByRole("button", { name: "Check log" }).click();
  await expect(box).toContainText(
    "Found nothing to hide in 480 lines of sonarr.",
  );
  await expect(box).toContainText(
    "not proof that the log holds nothing sensitive",
  );
  await expect(box).toContainText("An assistant can read sonarr's log.");
  await expect(box.locator(".test-ok")).toHaveCount(0);
});

test("a log that cannot be read says why and counts nothing", async ({
  page,
}) => {
  const fake = new FakeInstances();
  fake.logChecks = {
    db: { fail: 502, error: "the Docker proxy refused the request (HTTP 403)" },
  };
  const dialog = await open(page, fake);
  const box = dialog.getByRole("region", { name: "Check a log" });
  await box.getByRole("combobox", { name: "Container" }).selectOption("db");
  await box.getByRole("button", { name: "Check log" }).click();
  await expect(box).toContainText(
    "The log of db can't be read: the Docker proxy refused the request (HTTP 403). Nothing was counted.",
  );
  await expect(box.getByRole("table")).toHaveCount(0);
});

test("a check that ran out of time says how far it got, and a log that already hides says so", async ({
  page,
}) => {
  const fake = new FakeInstances();
  fake.logChecks = {
    radarr: {
      ...FOUND,
      stopped: "time",
      lines_checked: 180,
      already_hidden: 4,
    },
  };
  const dialog = await open(page, fake);
  const box = dialog.getByRole("region", { name: "Check a log" });
  await box.getByRole("combobox", { name: "Container" }).selectOption("radarr");
  await box.getByRole("button", { name: "Check log" }).click();
  await expect(box).toContainText(
    "Checked the newest 180 of 500 lines, then the time was up. What is older was not counted.",
  );
  await expect(box).toContainText(
    "The log itself already says [REDACTED] in 4 places: the app hid something before MCParr saw it. That is not in the table.",
  );
});

test("a changed address is said to be unread", async ({ page }) => {
  const dialog = await open(page, new FakeInstances());
  await dialog.getByLabel("URL").fill("http://192.0.2.21:2375");
  await expect(
    dialog.getByRole("region", { name: "Check a log" }),
  ).toContainText("The check reads the saved address.");
});

test("the result is gone when the form closes", async ({ page }) => {
  const fake = new FakeInstances();
  fake.logChecks = { radarr: FOUND };
  const dialog = await open(page, fake);
  await dialog
    .getByRole("combobox", { name: "Container" })
    .selectOption("radarr");
  await dialog.getByRole("button", { name: "Check log" }).click();
  await expect(dialog.getByRole("table")).toBeVisible();
  await dialog.getByRole("button", { name: "Cancel" }).click();
  await expect(dialog).toBeHidden();
  await page.getByRole("button", { name: /box/ }).click();
  await expect(
    page.getByRole("dialog", { name: "Edit box" }).getByRole("table"),
  ).toHaveCount(0);
});

test("the box fits a phone", async ({ page }) => {
  const fake = new FakeInstances();
  fake.logChecks = { radarr: FOUND };
  await page.setViewportSize({ width: 390, height: 900 });
  const dialog = await open(page, fake);
  await dialog
    .getByRole("combobox", { name: "Container" })
    .selectOption("radarr");
  await dialog.getByRole("button", { name: "Check log" }).click();
  await expect(dialog.getByRole("table")).toBeVisible();
  const overflow = await dialog.evaluate(
    (node) => node.scrollWidth - node.clientWidth,
  );
  expect(overflow).toBeLessThanOrEqual(0);
});

test("only a Docker instance has the check", async ({ page }) => {
  const fake = new FakeInstances();
  fake.instances = [{ ...SAVED, kind: "fakearr", name: "main", options: {} }];
  await fake.install(page);
  await logIn(page);
  await page.goto("./#/instances");
  await page.reload();
  await page.getByRole("button", { name: /main/ }).click();
  await expect(
    page.getByRole("dialog", { name: "Edit main" }).getByText("Check a log"),
  ).toHaveCount(0);
});

test("pressing Check log without choosing checks the container shown, by keyboard", async ({
  page,
}) => {
  const fake = new FakeInstances();
  fake.logChecks = { bazarr: FOUND };
  const dialog = await open(page, fake);
  const box = dialog.getByRole("region", { name: "Check a log" });
  await expect(box.getByRole("combobox", { name: "Container" })).toHaveValue("bazarr");
  await box.getByRole("button", { name: "Check log" }).focus();
  await page.keyboard.press("Enter");
  await expect(box).toContainText("26 values MCParr would hide in 480 lines of bazarr.");
  expect(fake.writes().map((c) => c.body)).toEqual([{ container: "bazarr" }]);
});

test("where the containers cannot be read the box says why it has nothing to pick", async ({
  page,
}) => {
  const fake = new FakeInstances();
  fake.kind = DOCKER;
  fake.instances = [SAVED];
  fake.choices = { box: { error: "the Docker proxy did not answer" } };
  await fake.install(page);
  await logIn(page);
  await page.goto("./#/instances");
  await page.reload();
  await page.getByRole("button", { name: /box/ }).click();
  const box = page
    .getByRole("dialog", { name: "Edit box" })
    .getByRole("region", { name: "Check a log" });
  await expect(box).toContainText("There is no container to pick");
  await expect(box.getByRole("button", { name: "Check log" })).toHaveAttribute(
    "aria-disabled",
    "true",
  );
});

test("a list that is not valid JSON, in Advanced, is marked at its field and holds the focus", async ({
  page,
}) => {
  const fake = new FakeInstances();
  fake.kind = DOCKER;
  fake.instances = [SAVED];
  fake.choices = { box: { names: NAMES } };
  await fake.install(page);
  await logIn(page);
  await page.evaluate(() =>
    window.localStorage.setItem("mcparr.instances.advanced", "true"),
  );
  await page.goto("./#/instances");
  await page.reload();
  await page.getByRole("button", { name: /box/ }).click();
  const dialog = page.getByRole("dialog", { name: "Edit box" });
  const json = dialog.getByRole("textbox", { name: /\(JSON\)/ });
  await json.fill("[sonarr");
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(json).toHaveAttribute("aria-invalid", "true");
  await expect(json).toBeFocused();
  expect(fake.writes()).toHaveLength(0);
});

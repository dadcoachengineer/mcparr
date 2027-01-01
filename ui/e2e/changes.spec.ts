import type { Page } from "@playwright/test";

import {
  CHANGES,
  ENTRIES,
  JOURNAL,
  LONG,
  openAll,
  PRUNE_HELD,
} from "./changes-fixture";
import { PASSWORD, tokenName } from "./fake-api";
import { expect, test } from "./test";

// Settings, Changes, the Journal and the token levels: against the real server on a default
// install, and against made-up answers.

async function logIn(page: Page, hash: string): Promise<void> {
  await page.goto("./");
  await page.getByLabel("Username").fill("admin");
  await page.getByLabel("Password", { exact: true }).fill(PASSWORD);
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page.getByRole("heading", { name: "Home" })).toBeVisible();
  await page.goto(`./#${hash}`);
}

async function overflow(page: Page): Promise<number> {
  return page.evaluate(
    () =>
      document.documentElement.scrollWidth -
      document.documentElement.clientWidth,
  );
}

interface Put {
  revision: string;
  changes: unknown;
}

async function fakeChanges(
  page: Page,
  answer: unknown = CHANGES,
): Promise<Put[]> {
  const saves: Put[] = [];
  await page.route("**/api/v1/settings/writes", async (route) => {
    if (route.request().method() === "PUT") {
      saves.push(route.request().postDataJSON() as Put);
    }
    await route.fulfill({ json: answer });
  });
  return saves;
}

async function fakeJournal(
  page: Page,
  answer: unknown = JOURNAL,
): Promise<string[]> {
  const posts: string[] = [];
  await page.route(/\/api\/v1\/journal(\/[a-z-]+)?(\?.*)?$/, async (route) => {
    const url = new URL(route.request().url());
    if (route.request().method() === "POST") {
      posts.push(
        `${url.pathname.split("/").pop()} ${route.request().postData() ?? ""}`,
      );
      await route.fulfill({
        json: { rows: 12, removed: 0, problem: null, bad_row: null },
      });
      return;
    }
    await route.fulfill({ json: answer });
  });
  return posts;
}

test("on a default install every switch is off and nothing is offered", async ({
  page,
}) => {
  await logIn(page, "/settings/changes");
  const main = page.getByRole("switch", { name: "Allow changes" });
  await expect(main).toHaveAttribute("aria-checked", "false");
  await expect(
    page.locator('[role="switch"][aria-checked="true"]'),
  ).toHaveCount(0);
  await expect(page.getByText("Off. No change can be made.")).toBeVisible();
  await expect(page.getByRole("button", { name: "Save" })).toBeDisabled();
  await expect(
    page.getByRole("button", { name: "Turn everything off" }),
  ).toBeDisabled();
  await expect(page.locator(".warn")).toHaveCount(0);
});

test("with no action in the build the page says so and offers no switch", async ({
  page,
}) => {
  await fakeChanges(page, {
    ...CHANGES,
    has_actions: false,
    offered: [],
    instances: [],
  });
  await logIn(page, "/settings/changes");
  await expect(
    page.getByRole("heading", { name: "Nothing to switch on" }),
  ).toBeVisible();
  await expect(page.getByRole("switch")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Save" })).toHaveCount(0);
  await expect(page.getByText("Advanced")).toHaveCount(0);
  await expect(page.locator(".warn")).toHaveCount(0);
});

test("a fresh install has an empty journal and says when one is written", async ({
  page,
}) => {
  await logIn(page, "/journal");
  await expect(
    page.getByRole("heading", { name: "Journal", exact: true }),
  ).toBeVisible();
  await expect(page.getByText(/The journal is empty/)).toBeVisible();
  await expect(page.locator(".notice")).toHaveCount(0);
  await page.getByRole("button", { name: "Check the journal" }).click();
  await expect(
    page.getByRole("status").filter({ hasText: "nothing to check" }),
  ).toBeVisible();
});

test("a token can be made with its level, and read only is the default", async ({
  page,
}) => {
  await logIn(page, "/settings/access");
  await page.getByRole("button", { name: "Make a token" }).first().click();
  const dialog = page.getByRole("dialog");
  const row = (name: string) =>
    page
      .locator("table.tokens tbody tr")
      .filter({
        has: page.locator("code", { hasText: new RegExp(`^${name}$`) }),
      });
  const level = dialog.getByLabel("Level");
  await expect(level).toBeEnabled();
  await expect(level).toHaveValue("read");
  // The levels above these two are the searches' own, and tested with them.
  const searchLevels = /External|Indexer|search/;
  await expect(
    level.locator("option").filter({ hasNotText: searchLevels }),
  ).toHaveText(["Read only", "Read and write"]);
  await expect(level).toHaveAccessibleDescription("Can't change anything.");
  await expect(dialog.locator(".warn")).toHaveCount(0);
  await level.selectOption({ label: "Read and write" });
  await expect(level).toHaveAccessibleDescription(
    "Can make the changes you've switched on under Changes.",
  );
  await expect(dialog.locator(".warn")).toHaveText(
    "For changes the assistant confirms, keep your program asking before it runs a tool.",
  );
  const name = tokenName("rw");
  await dialog.getByLabel("Name").fill(name);
  const posted = page.waitForRequest((request) => request.method() === "POST");
  await dialog.getByRole("button", { name: "Make the token" }).click();
  expect((await posted).postDataJSON()).toMatchObject({ name, tier: "local" });
  await dialog.getByLabel("I have saved the token").check();
  await dialog.getByRole("button", { name: "Done" }).click();
  await expect(row(name).locator('[data-label="Level"]')).toHaveText(
    "Read and write",
  );

  await page.goto("./#/journal");
  await expect(page.locator(".drawer .entry-subject").first()).toHaveText(
    `made, level Read only -> Read and write (token ${name})`,
  );

  await page.goto("./#/settings/access");
  const plain = tokenName("ro");
  await page.getByRole("button", { name: "Make a token" }).first().click();
  await dialog.getByLabel("Name").fill(plain);
  await dialog.getByRole("button", { name: "Make the token" }).click();
  await dialog.getByLabel("I have saved the token").check();
  await dialog.getByRole("button", { name: "Done" }).click();
  await expect(row(plain).locator('[data-label="Level"]')).toHaveText(
    "Read only",
  );
});

test("Journal follows Activity and Changes follows Access", async ({
  page,
}) => {
  await logIn(page, "/");
  const links = page
    .getByRole("navigation", { name: "Sections" })
    .getByRole("link");
  const names = (await links.allInnerTexts()).map((text) => text.trim());
  expect(names.indexOf("Journal")).toBe(names.indexOf("Activity") + 1);
  expect(names.indexOf("Changes")).toBe(names.indexOf("Access") + 1);
});

test("a switch warns while unsaved, and only what was changed is sent", async ({
  page,
}) => {
  const saves = await fakeChanges(page);
  await logIn(page, "/settings/changes");
  await openAll(page);
  const main = page.getByRole("switch", { name: "Allow changes" });
  await expect(main).toHaveAttribute("aria-checked", "false");
  const own = page.getByRole("switch", {
    name: "sonarr: Monitor or unmonitor a series",
  });
  const warnings = app(page, /^sonarr/i).locator(".change-notes .warn");
  await expect(warnings).toHaveCount(0);
  // By keyboard.
  await main.focus();
  await page.keyboard.press("Space");
  await expect(main).toHaveAttribute("aria-checked", "true");
  await own.focus();
  await page.keyboard.press("Enter");
  // What the change can do, and that nobody is asked.
  await expect(warnings).toHaveCount(2);
  await expect(warnings.first()).toContainText(
    "Sonarr's automatic checks can then download",
  );
  await expect(warnings.last()).toContainText("MCParr won't ask you.");
  await expect(page.getByText("2 unsaved changes")).toBeVisible();
  await page.getByRole("button", { name: "Save" }).click();
  await expect(page.getByText("Saved", { exact: true })).toBeVisible();
  expect(saves).toEqual([
    {
      revision: "r1",
      changes: {
        enabled: true,
        duration: 3600,
        instances: {
          sonarr: {
            classes: { local: true },
            actions: { sonarr_set_monitored: true },
          },
        },
      },
    },
  ]);
});

// The same build with a change that the owner may give to the assistant.
const choiceOf = (confirmer: string) => ({
  ...CHANGES,
  confirmers: [
    {
      name: "sonarr_set_monitored",
      title: "Monitor or unmonitor a series",
      app: "Sonarr",
      confirmer,
      asks_anyway: null as string | null,
      at_once: null,
    },
  ],
});
const PERSON = choiceOf("person");

const WHO = "Who confirms: Monitor or unmonitor a series (Sonarr)";
const app = (page: Page, name: RegExp) => page.getByRole("group", { name });

test("one choice for every instance says who confirms, and warns of the assistant", async ({
  page,
}) => {
  const saves = await fakeChanges(page, PERSON);
  await logIn(page, "/settings/changes");
  await openAll(page);
  const first = app(page, /^sonarr/i);
  const second = app(page, /second copy/);
  // Shown where the change is on: in one app of the two so far, and said to be for both.
  await expect(page.getByRole("combobox", { name: WHO })).toHaveCount(1);
  await expect(second.locator(".change-who")).toContainText(
    "For every Sonarr.",
  );
  const choice = second.getByRole("combobox", { name: WHO });
  await expect(choice).toHaveValue("person");
  await expect(choice.locator("option")).toHaveText(["Me", "The assistant"]);
  await expect(second.locator(".change-notes .warn")).toHaveCount(0);
  await choice.selectOption("model");
  await expect(second.locator(".change-notes .warn")).toContainText(
    "The assistant can do this without showing anybody.",
  );
  await expect(page.getByText("1 unsaved change")).toBeVisible();
  // It covers the other instance too, which shows it although its change is off.
  const other = first.getByRole("combobox", { name: WHO });
  await expect(other).toHaveValue("model");
  await expect(first.locator(".change-notes .warn")).toContainText(
    "MCParr won't ask you.",
  );
  await first
    .getByRole("switch", { name: "sonarr: Monitor or unmonitor a series" })
    .click();
  await other.selectOption("person");
  await expect(choice).toHaveValue("person");
  await expect(page.locator(".change-notes .warn")).toHaveText(
    /Sonarr's automatic checks/,
  );
  await other.selectOption("model");
  await page.getByRole("button", { name: "Save" }).click();
  expect(saves.map((save) => save.changes)).toEqual([
    {
      instances: {
        sonarr: {
          classes: { local: true },
          actions: { sonarr_set_monitored: true },
        },
      },
      confirmers: { sonarr_set_monitored: "model" },
    },
  ]);
});

test("a saved choice of the assistant stays warned of, and can be taken back", async ({
  page,
}) => {
  const saves = await fakeChanges(page, choiceOf("model"));
  await logIn(page, "/settings/changes");
  // Said while the app is closed.
  await expect(
    app(page, /second copy/).locator(":scope > summary"),
  ).toContainText("assistant confirms");
  await openAll(page);
  const row = app(page, /second copy/);
  await expect(row.locator(".change-notes .warn")).toContainText(
    "without showing anybody",
  );
  await row.getByRole("combobox", { name: WHO }).selectOption("person");
  await expect(row.locator(":scope > summary")).not.toContainText(
    "assistant confirms",
  );
  await page.getByRole("button", { name: "Save" }).click();
  expect(saves.map((save) => save.changes)).toEqual([
    { confirmers: { sonarr_set_monitored: "person" } },
  ]);
});

// A made-up change that can run without a question. No build has one yet.
const SEARCH = "Search for an episode";
const searching = (confirmer: string, line: string, asks = false) => ({
  ...CHANGES,
  instances: CHANGES.instances.map((instance) => ({
    ...instance,
    actions: instance.actions.map((action) =>
      action.name === "sonarr_set_monitored"
        ? { ...action, title: SEARCH, at_once: true }
        : action,
    ),
  })),
  confirmers: [
    {
      ...PERSON.confirmers[0]!,
      title: SEARCH,
      confirmer,
      at_once: { asks, line },
    },
  ],
});
const LINE =
  "No question, up to 20 an hour, 100 a day. Asks me for more than one.";

for (const [size, width, height] of [
  ["wide", 1280, 900],
  ["phone", 390, 844],
] as const) {
  test(`a change that can run unasked offers No one, and says its numbers, ${size}`, async ({
    page,
  }) => {
    const saves = await fakeChanges(page, searching("person", LINE));
    await page.setViewportSize({ width, height });
    await logIn(page, "/settings/changes");
    await openAll(page);
    const row = app(page, /second copy/);
    const choice = row.getByRole("combobox", {
      name: `Who confirms: ${SEARCH} (Sonarr)`,
    });
    await expect(choice.locator("option")).toHaveText(["Me", "No one"]);
    await expect(row.locator(".change-notes .warn")).toHaveCount(0);
    await choice.selectOption("model");
    await expect(row.locator(".change-notes .warn")).toHaveText(LINE);
    await expect(row.locator(":scope > summary")).toContainText(
      "runs without asking",
    );
    await expect(row.locator(":scope > summary")).not.toContainText(
      "assistant confirms",
    );
    expect(await overflow(page)).toBe(0);
    const shot = process.env["MCPARR_E2E_SHOTS"];
    if (shot !== undefined) {
      await page.screenshot({
        path: `${shot}/confirm-${size}.png`,
        fullPage: true,
      });
    }
    await page.getByRole("button", { name: "Save" }).click();
    expect(saves.map((save) => save.changes)).toEqual([
      { confirmers: { sonarr_set_monitored: "model" } },
    ]);
  });
}

test("the row that approves says it asks for shows and for more than one", async ({
  page,
}) => {
  const line =
    "No question for one movie, up to 20 an hour, 100 a day. Asks me for shows, or more than one.";
  const found = searching("model", line);
  await fakeChanges(page, {
    ...found,
    confirmers: [{ ...found.confirmers[0]!, title: "Approve a request" }],
  });
  await logIn(page, "/settings/changes");
  await openAll(page);
  const row = app(page, /second copy/);
  await expect(
    row.getByRole("combobox", { name: /Who confirms: Approve a request/ }),
  ).toHaveValue("model");
  await expect(row.locator(".change-notes .warn")).toHaveText(line);
});

test("where the limits make it ask, the row says so and claims nothing else", async ({
  page,
}) => {
  await fakeChanges(
    page,
    searching("model", "No hourly limit, so it asks me.", true),
  );
  await logIn(page, "/settings/changes");
  await openAll(page);
  const row = app(page, /second copy/);
  await expect(row.locator(".change-notes .warn")).toHaveText(
    "No hourly limit, so it asks me.",
  );
  await expect(row.locator(":scope > summary")).not.toContainText(
    "runs without asking",
  );
  await expect(row.locator(":scope > summary")).not.toContainText(
    "assistant confirms",
  );
});

test("the journal says that nobody was asked, and who No one is", async ({
  page,
}) => {
  const config = ENTRIES[2]!;
  const plan = "writes.confirmers.sonarr_set_monitored: not set -> model";
  const saved = { ...config, steps: [{ ...config.steps[0]!, plan }] };
  const ran = ENTRIES[1]!;
  const unasked = {
    ...ran,
    steps: ran.steps.map((one) => ({ ...one, confirmed_by: "not-asked" })),
  };
  await fakeJournal(page, {
    ...JOURNAL,
    entries: [saved, unasked],
    actions: {
      ...JOURNAL.actions,
      sonarr_set_monitored: {
        ...JOURNAL.actions.sonarr_set_monitored,
        at_once: true,
      },
    },
  });
  await logIn(page, "/journal");
  const rows = page.locator(".drawer");
  await rows.first().locator("summary").click();
  await expect(rows.first().locator(".drawer-body dd > div")).toHaveText([
    "Who confirms, Monitor or unmonitor a series (Sonarr): Me -> No one",
  ]);
  await rows.nth(1).locator("summary").click();
  await expect(rows.nth(1).getByText("no one: you let it run")).toBeVisible();
});

// The longest there is: an action whose plan can give every reason.
const WHEN =
  "when the change makes a new name in the app, such as a tag, or when the torrent is on a " +
  "private tracker, or when MCParr can't tell whether the torrent's tracker is private, or " +
  "when the owner has not marked this container as safe to restart";

// Where the owner chooses who confirms, and where the assistant does and there is no choice.
const ASSISTANT = {
  "a choice": {
    ...choiceOf("model"),
    confirmers: choiceOf("model").confirmers.map((choice) => ({
      ...choice,
      asks_anyway: WHEN,
    })),
  },
  "no choice": {
    ...CHANGES,
    instances: CHANGES.instances.map((instance) => ({
      ...instance,
      actions: instance.actions.map((action) => ({
        ...action,
        asks_anyway: WHEN,
      })),
    })),
  },
};

for (const [how, answer] of Object.entries(ASSISTANT)) {
  for (const width of [320, 1280]) {
    test(`the warning says when a person is still asked, uncut, ${how}, ${width}`, async ({
      page,
    }) => {
      await fakeChanges(page, answer);
      await page.setViewportSize({ width, height: 900 });
      await logIn(page, "/settings/changes");
      await openAll(page);
      const warning = app(page, /second copy/).locator(".change-notes .warn");
      await expect(warning).toContainText(
        `MCParr won't ask you, except ${WHEN}.`,
      );
      await expect(warning).toContainText(
        "Keep your client asking before it runs a tool.",
      );
      const cut = await warning.evaluate((box) => [
        box.scrollWidth - box.clientWidth,
        box.scrollHeight - box.clientHeight,
      ]);
      expect(cut).toEqual([0, 0]);
      // The text has the row's width, not the column of the switch.
      expect((await warning.boundingBox())?.width).toBeGreaterThan(200);
      expect(await overflow(page)).toBe(0);
    });
  }
}

test("with no reason to ask a person the warning reads in full", async ({
  page,
}) => {
  await fakeChanges(page, choiceOf("model"));
  await logIn(page, "/settings/changes");
  await openAll(page);
  await expect(
    app(page, /second copy/).locator(".change-notes .warn"),
  ).toHaveText(
    "MCParr won't ask you. The assistant can do this without showing anybody. Keep your client " +
      "asking before it runs a tool.",
  );
});

test("a change that cannot be delegated shows no choice", async ({ page }) => {
  const always = {
    ...CHANGES,
    instances: CHANGES.instances.map((instance) => ({
      ...instance,
      actions: instance.actions.map((action) => ({
        ...action,
        asks_a_person: true,
      })),
    })),
  };
  await fakeChanges(page, always);
  await logIn(page, "/settings/changes");
  await openAll(page);
  await expect(page.getByRole("combobox")).toHaveCount(0);
  await expect(page.getByText("Who confirms")).toHaveCount(0);
  await expect(
    app(page, /second copy/).getByText("Always asks me"),
  ).toBeVisible();
  // Said where the change is on, not where it is off.
  await expect(page.getByText("Always asks me")).toHaveCount(1);
});

test("no choice is taken while a person confirms everything", async ({
  page,
}) => {
  await fakeChanges(page, { ...PERSON, all_person: true });
  await logIn(page, "/settings/changes");
  await openAll(page);
  await expect(page.getByText("so every change asks you")).toBeVisible();
  await expect(page.getByRole("combobox", { name: WHO })).toBeDisabled();
});

test("a choice not yet saved is dropped where a person comes to confirm everything", async ({
  page,
}) => {
  const on = { ...PERSON, enabled: true };
  let now = on;
  const saves: Put[] = [];
  await page.route("**/api/v1/settings/writes", async (route) => {
    if (route.request().method() === "PUT") {
      saves.push(route.request().postDataJSON() as Put);
      if (saves.length === 1) {
        // The file has come to hold a confirmer that cannot be read.
        now = { ...on, revision: "r2", all_person: true };
        await route.fulfill({
          status: 409,
          json: { error: "the file changed", code: "stale" },
        });
        return;
      }
    }
    await route.fulfill({ json: now });
  });
  await logIn(page, "/settings/changes");
  await openAll(page);
  const card = app(page, /second copy/);
  const choice = card.getByRole("combobox", { name: WHO });
  const save = page.getByRole("button", { name: "Save" });
  await choice.selectOption("model");
  await save.click();
  await expect(page.getByRole("alert")).toContainText("has been read again");
  await expect(page.getByText("so every change asks you")).toBeVisible();
  await expect(choice).toBeDisabled();
  await expect(choice).toHaveValue("person");
  await expect(card.getByText("unsaved")).toHaveCount(0);
  await expect(card).not.toContainText("without showing anybody");
  await expect(page.getByText(/unsaved change/)).toHaveCount(0);
  await expect(save).toBeDisabled();
  await page.getByRole("switch", { name: "Allow changes" }).click();
  await expect(page.getByText("1 unsaved change")).toBeVisible();
  await save.click();
  await expect.poll(() => saves.length).toBe(2);
  expect(saves[1]).toEqual({ revision: "r2", changes: { enabled: false } });
});

test("a switch of an instance that is gone is no longer counted as unsaved", async ({
  page,
}) => {
  await alwaysStale(page, CHANGES, {
    ...CHANGES,
    revision: "r2",
    instances: [],
  });
  await logIn(page, "/settings/changes");
  await openAll(page);
  await page
    .getByRole("switch", { name: "sonarr: Monitor or unmonitor a series" })
    .click();
  await page.getByRole("button", { name: "Save" }).click();
  await expect(page.getByRole("alert")).toContainText("has been read again");
  await expect(page.getByText(/unsaved change/)).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Save" })).toBeDisabled();
});

test("switching off warns of nothing", async ({ page }) => {
  await fakeChanges(page);
  await logIn(page, "/settings/changes");
  await openAll(page);
  await page
    .getByRole("switch", { name: `${LONG}: Monitor or unmonitor a series` })
    .click();
  await expect(page.getByText("1 unsaved change")).toBeVisible();
  await expect(page.locator(".change-notes .warn")).toHaveCount(0);
});

test("a switched-on change says why it is not offered", async ({ page }) => {
  await fakeChanges(page);
  await logIn(page, "/settings/changes");
  // Allow changes is off: the switch says it, and nothing is on.
  await expect(
    app(page, /second copy/).locator(":scope > summary"),
  ).toContainText("1 on");
  await expect(page.getByText("Off. No change can be made.")).toBeVisible();
  await expect(page.getByText(/No token may make changes yet/)).toBeVisible();
});

for (const [why, answer, said] of [
  [
    "the server",
    { ...CHANGES, enabled: true },
    "Not offered by the running server.",
  ],
  [
    "a disabled app",
    {
      ...CHANGES,
      enabled: true,
      instances: CHANGES.instances.map((one) => ({ ...one, enabled: false })),
    },
    "This app is disabled, so none of its changes is offered.",
  ],
] as const) {
  test(`a change that is on and not offered is said, for ${why}`, async ({
    page,
  }) => {
    await fakeChanges(page, answer);
    await logIn(page, "/settings/changes");
    const summary = app(page, /second copy/).locator(":scope > summary");
    // The closed line shows that there is something inside.
    await expect(summary).toContainText(
      why === "a disabled app" ? "disabled" : "warning",
      {
        useInnerText: true,
      },
    );
    // Disabled says enough: "warning" beside it is kept for a real one.
    if (why === "a disabled app") {
      await expect(summary.locator(".flag-warning")).toBeHidden();
    }
    await openAll(page);
    await expect(app(page, /second copy/).getByText(said)).toBeVisible();
  });
}

const OFFERED = [{ title: "Monitor or unmonitor a series", instances: [LONG] }];

// The file has the action off while the running server still offers it.
const STILL_OFFERED = {
  ...CHANGES,
  offered: OFFERED,
  file_in_force: false,
  instances: CHANGES.instances.map((instance) => ({
    ...instance,
    classes: { local: false },
    actions: instance.actions.map((action) => ({
      ...action,
      on: false,
      in_force: instance.name === "sonarr-archive",
    })),
  })),
};

test("what the running server still offers is said above a file that says off", async ({
  page,
}) => {
  await fakeChanges(page, STILL_OFFERED);
  await logIn(page, "/settings/changes");
  const now = page.getByRole("region", { name: "On now" });
  await expect(now).toHaveClass("on-now notice");
  await expect(now).toContainText(
    "The server is not running what config.yaml holds",
  );
  await expect(now).toContainText("The server still offers:");
  await expect(now.getByRole("listitem")).toHaveText([
    `${LONG}: monitor or unmonitor a series`,
  ]);
  await expect(
    app(page, /second copy/).locator(":scope > summary .flag-warning"),
  ).toBeVisible();
  await openAll(page);
  await expect(
    page.getByText("Off in config.yaml, but the running server"),
  ).toBeVisible();
  await expect(page.getByText(/no change is offered/)).toHaveCount(0);
});

test("a locked journal is said, with nothing about trying again", async ({
  page,
}) => {
  await fakeChanges(page, {
    ...CHANGES,
    journal_locked: true,
    record_waiting: true,
  });
  await logIn(page, "/settings/changes");
  await expect(page.getByText("The journal takes no entry")).toBeVisible();
  await expect(page.getByText(/tries again/)).toHaveCount(0);
  await expect(page.getByText("Off. No change can be made.")).toBeVisible();
});

test("a record that waits and a right held elsewhere are each said", async ({
  page,
}) => {
  await fakeChanges(page, { ...CHANGES, record_waiting: true, no_lease: true });
  await logIn(page, "/settings/changes");
  await expect(
    page.getByText(/so no change is offered\. MCParr tries again/),
  ).toBeVisible();
  await expect(
    page.getByText(/does not hold the right to make changes/),
  ).toBeVisible();
});

test("a config.yaml that cannot be used says what stays in force", async ({
  page,
}) => {
  await fakeChanges(page, {
    revision: null,
    error: "config.yaml cannot be read",
    has_actions: true,
    offered: OFFERED,
    file_in_force: false,
    journal_locked: false,
    record_waiting: false,
    no_lease: false,
    paused_until: null,
  });
  await logIn(page, "/settings/changes");
  await expect(
    page.getByText("The last good settings stay in force"),
  ).toBeVisible();
  await expect(page.getByText("The server still offers:")).toBeVisible();
  await expect(page.getByRole("switch")).toHaveCount(0);
});

test("limits are under a closed fold, with units, bounds and a warning when wider", async ({
  page,
}) => {
  const saves = await fakeChanges(page);
  await logIn(page, "/settings/changes");
  const perHour = page.getByLabel("Changes per hour");
  await expect(perHour).toBeHidden();
  await page.locator(".advanced > summary").click();
  await expect(perHour).toHaveValue("60");
  await expect(perHour).toHaveAccessibleDescription(
    "Default 60. From 0 to 10000.",
  );
  await perHour.fill("20");
  await expect(page.locator(".limit .warn")).toHaveCount(0);
  await perHour.fill("90");
  await expect(page.locator(".limit .warn")).toContainText(
    "more changes in one hour",
  );
  const keep = page.getByLabel("Keep journal entries for");
  await keep.fill("12");
  await expect(keep).toHaveAttribute("aria-invalid", "true");
  await page.getByRole("button", { name: "Save" }).click();
  await expect(page.getByRole("alert")).toContainText("Correct the numbers");
  expect(saves).toEqual([]);
  await keep.fill("120");
  await keep.press("Enter");
  await expect
    .poll(() => saves.map((s) => s.changes))
    .toEqual([
      { limits: { "local.per_hour": 90, journal_retention_days: 120 } },
    ]);
});

// The numbers as the server gives them where the file switches one off or cannot be read.
function limitsAs(
  changed: Record<string, { state: string; in_force: number | null }>,
) {
  return {
    ...CHANGES,
    limits: CHANGES.limits.map((limit) =>
      String(limit.key) in changed
        ? { ...limit, value: null, ...changed[String(limit.key)] }
        : limit,
    ),
  };
}

test("no limit is the widest there is, whichever way a number widens", async ({
  page,
}) => {
  await fakeChanges(
    page,
    limitsAs({
      cooldown_minutes: { state: "off", in_force: null },
      "local.per_hour": { state: "off", in_force: null },
    }),
  );
  await logIn(page, "/settings/changes");
  await page.locator(".advanced > summary").click();
  await page.getByLabel("Wait before the same item changes again").fill("5");
  await page.getByLabel("Changes per hour").fill("9000");
  await expect(page.getByText("2 unsaved changes")).toBeVisible();
  await expect(page.locator(".limit .warn")).toHaveCount(0);
});

test("a number that cannot be read counts as the strictest, so writing one can warn", async ({
  page,
}) => {
  await fakeChanges(
    page,
    limitsAs({
      journal_retention_days: { state: "unreadable", in_force: 3650 },
      "local.per_hour": { state: "unreadable", in_force: 0 },
      pause_minutes: { state: "unreadable", in_force: 1440 },
    }),
  );
  await logIn(page, "/settings/changes");
  await page.locator(".advanced > summary").click();
  await page.getByLabel("Keep journal entries for").fill("365");
  await page.getByLabel("Changes per hour").fill("1");
  await page.getByLabel("Pause after repeated failures").fill("60");
  await expect(page.locator(".limit .warn")).toHaveCount(3);
});

// A save or a read that waits until the test lets it go.
function gate(): { wait: Promise<void>; open: () => void } {
  let open = (): void => undefined;
  const wait = new Promise<void>((done) => {
    open = done;
  });
  return { wait, open };
}

test("while a save or a reading is under way nothing is taken", async ({
  page,
}) => {
  const save = gate();
  const read = gate();
  let puts = 0;
  let reads = 0;
  await page.route("**/api/v1/settings/writes", async (route) => {
    if (route.request().method() === "PUT") {
      puts += 1;
      await save.wait;
    } else if (++reads === 2) {
      await read.wait;
    }
    await route.fulfill({ json: CHANGES });
  });
  await logIn(page, "/settings/changes");
  const main = page.getByRole("switch", { name: "Allow changes" });
  await main.click();
  const button = page.getByRole("button", { name: "Save" });
  await button.click();
  await expect(button).toBeDisabled();
  await expect(main).toBeDisabled();
  save.open();
  await expect(
    page.getByRole("status").filter({ hasText: "Saved" }),
  ).toBeFocused();
  expect(puts).toBe(1);
  await page.getByRole("button", { name: "Refresh" }).click();
  await expect(main).toBeDisabled();
  read.open();
  await expect(main).toBeEnabled();
});

test("unsaved switches are kept unless leaving or refreshing is confirmed", async ({
  page,
}) => {
  await fakeChanges(page);
  await logIn(page, "/settings/changes");
  const main = page.getByRole("switch", { name: "Allow changes" });
  await main.click();
  const asked: string[] = [];
  page.on("dialog", (question) => {
    asked.push(question.message());
    void question.dismiss();
  });
  await page.getByRole("button", { name: "Refresh" }).click();
  await expect.poll(() => asked.length).toBe(1);
  await expect(main).toHaveAttribute("aria-checked", "true");
  await page
    .getByRole("navigation", { name: "Sections" })
    .getByRole("link", { name: "Home" })
    .click();
  await expect.poll(() => asked.length).toBe(2);
  await expect(page.getByText("1 unsaved change")).toBeVisible();
});

test("a stale page is read again and keeps what was typed", async ({
  page,
}) => {
  const revisions: string[] = [];
  let now = CHANGES;
  await page.route("**/api/v1/settings/writes", async (route) => {
    if (route.request().method() === "PUT") {
      revisions.push((route.request().postDataJSON() as Put).revision);
      now = { ...CHANGES, revision: "r2", no_lease: true };
      await route.fulfill({
        status: 409,
        json: { error: "the file changed", code: "stale" },
      });
      return;
    }
    await route.fulfill({ json: now });
  });
  await logIn(page, "/settings/changes");
  await page.getByRole("switch", { name: "Allow changes" }).click();
  await page.getByRole("button", { name: "Save" }).click();
  await expect(page.getByRole("alert")).toContainText("has been read again");
  await expect(
    page.getByText(/does not hold the right to make changes/),
  ).toBeVisible();
  await expect(page.getByText("1 unsaved change")).toBeVisible();
  await page.getByRole("button", { name: "Save" }).click();
  await expect.poll(() => revisions).toEqual(["r1", "r2"]);
});

// The server answers each save with 409 and holds the next of these readings afterwards.
async function alwaysStale(
  page: Page,
  first: unknown,
  ...later: unknown[]
): Promise<Put[]> {
  let now = first;
  const saves: Put[] = [];
  await page.route("**/api/v1/settings/writes", async (route) => {
    if (route.request().method() === "PUT") {
      saves.push(route.request().postDataJSON() as Put);
      now = later.shift() ?? now;
      await route.fulfill({
        status: 409,
        json: { error: "the file changed", code: "stale" },
      });
      return;
    }
    await route.fulfill({ json: now });
  });
  return saves;
}

for (const what of ["switch", "number"] as const) {
  test(`a ${what} put back is no change, also after the page is read again`, async ({
    page,
  }) => {
    const previewsAt = (value: number) =>
      CHANGES.limits.map((limit) =>
        limit.key === "preview_per_hour"
          ? { ...limit, value, in_force: value }
          : limit,
      );
    const on = { ...CHANGES, enabled: true };
    const off = {
      ...on,
      revision: "r2",
      enabled: false,
      limits: previewsAt(30),
    };
    const saves = await alwaysStale(page, on, off);
    await logIn(page, "/settings/changes");
    const main = page.getByRole("switch", { name: "Allow changes" });
    await page.locator(".advanced > summary").click();
    const previews = page.getByLabel("Previews per hour");
    await page.getByLabel("Changes per day").fill("200");
    // Put back last: a later edit would tidy what is unsaved by itself.
    if (what === "switch") {
      await main.click();
      await main.click();
    } else {
      await previews.fill("400");
      await previews.fill("300");
    }
    await expect(page.getByText("1 unsaved change")).toBeVisible();
    await page.getByRole("button", { name: "Save" }).click();
    await expect(page.getByText("The page has been read again")).toBeVisible();
    await expect(main).toHaveAttribute("aria-checked", "false");
    await expect(previews).toHaveValue("30");
    await expect(page.getByText("1 unsaved change")).toBeVisible();
    expect(saves[0]?.changes).toEqual({ limits: { "local.per_day": 200 } });
  });
}

test("a value that the page read again holds already leaves what is unsaved", async ({
  page,
}) => {
  const on = { ...CHANGES, revision: "r2", enabled: true };
  await alwaysStale(page, CHANGES, on, { ...CHANGES, revision: "r3" });
  await logIn(page, "/settings/changes");
  const main = page.getByRole("switch", { name: "Allow changes" });
  await page.locator(".advanced > summary").click();
  await page.getByLabel("Changes per day").fill("200");
  await main.click();
  const save = page.getByRole("button", { name: "Save" });
  await save.click();
  await expect(page.getByText("1 unsaved change")).toBeVisible();
  await expect(main).toHaveAttribute("aria-checked", "true");
  // Switched off elsewhere afterwards: the next stale save does not bring the "on" back.
  await save.click();
  await expect(main).toHaveAttribute("aria-checked", "false");
  await expect(page.getByText("1 unsaved change")).toBeVisible();
});

test("a switch is described by its pill, its state and its warning", async ({
  page,
}) => {
  await fakeChanges(page);
  await logIn(page, "/settings/changes");
  await openAll(page);
  const main = page.getByRole("switch", { name: "Allow changes" });
  await expect(main).not.toHaveAttribute("aria-describedby", /./);
  await main.click();
  await expect(main).toHaveAccessibleDescription("unsaved");
  await main.click();
  const own = page.getByRole("switch", {
    name: "sonarr: Monitor or unmonitor a series",
  });
  await own.click();
  await expect(own).toHaveAccessibleDescription(
    /^unsaved Monitors or unmonitors one series/,
  );
});

test("a row names the action, and a change of a level who made it", async ({
  page,
}) => {
  const config = ENTRIES[2]!;
  const level = {
    ...config,
    steps: [
      {
        ...config.steps[0]!,
        token_id: "k3m9q2xa",
        token: "desk",
        tier: "local",
        plan: "level read -> local (token desk)",
      },
    ],
  };
  await fakeJournal(page, { ...JOURNAL, entries: [level, ENTRIES[1]] });
  await logIn(page, "/journal");
  const rows = page.locator(".drawer");
  await expect(rows.first().locator(".entry-who")).toHaveText("admin");
  await expect(rows.first().locator(".entry-subject")).toHaveText(
    "level Read only -> Read and write (token desk)",
  );
  const sent = rows.nth(1);
  await expect(sent.locator(".entry-what")).toHaveText(
    "Monitor or unmonitor a series",
  );
  await expect(sent.locator(".entry-who")).toHaveText("living-room");
  await sent.locator("summary").click();
  await expect(sent.locator(".drawer-body code")).toHaveText(
    "sonarr_set_monitored",
  );
});

test("a change of settings is in the Changes page's words", async ({
  page,
}) => {
  const config = ENTRIES[2]!;
  const plan = [
    "writes.instances.sonarr.local: not set -> on",
    "writes.confirmers.sonarr_set_monitored: not set -> model",
    "writes.tags.allowed: added kids",
    "writes.tags.protected: every tag -> listed names",
    "writes.docker.box.restartable: added web",
    "writes.acting_user.seerr: not set -> 3",
    "writes.enabled_until: not set -> 2027-01-31 18:00:00 UTC",
    "writes.limits.local.per_day: not set -> 500",
    "writes.limits.prompt_per_hour: not set -> 3",
    "writes.limits.bulk_max: not set -> 5",
    "writes.limits.elicit_seconds: not set -> 30",
    "writes.limits.min_person_ms: not set -> 2000",
  ].join("; ");
  const saved = { ...config, steps: [{ ...config.steps[0]!, plan }] };
  const edited = {
    ...config,
    id: 9,
    steps: [
      {
        ...config.steps[0]!,
        client: null,
        plan: "writes.enabled: not set -> on",
      },
    ],
  };
  await fakeJournal(page, {
    ...JOURNAL,
    entries: [saved, edited],
    labels: { sonarr: "Shows", box: "Server" },
    names: { sonarr: "Shows", box: "Server" },
  });
  await logIn(page, "/journal");
  const entries = page.locator(".drawer");
  await entries.first().locator("summary").click();
  await expect(entries.first().locator(".drawer-body dd > div")).toHaveText([
    "Shows, local changes: off -> on",
    "Who confirms, Monitor or unmonitor a series (Sonarr): Me -> The assistant",
    "Tags it may use: added kids",
    "Protected tags: every tag -> listed names",
    "May be restarted on Server: added web",
    // The page has no words for this one.
    "writes.acting_user.seerr: not set -> 3",
    "Time limit of Allow changes: none -> 2027-01-31 18:00:00 UTC",
    "Changes per day: default -> 500",
    "Questions to you per hour: default -> 3",
    "Most items in one change: default -> 5",
    "Seconds to answer a question: default -> 30",
    "Quickest yes that counts, in milliseconds: default -> 2000",
  ]);
  // Who saved it is there, so where from says nothing new; without that it stays.
  await expect(entries.first()).not.toContainText("Saved in this interface.");
  await entries.nth(1).locator("summary").click();
  await expect(entries.nth(1)).toContainText("Saved in this interface.");
});

test("a tie to a media server, and a restart that one held up, are said in words", async ({
  page,
}) => {
  const config = ENTRIES[2]!;
  const plan = [
    "writes.docker.box.media_servers.player: not set -> shows",
    "writes.docker.box.media_servers.films: shows -> not set",
  ].join("; ");
  const saved = { ...config, steps: [{ ...config.steps[0]!, plan }] };
  const held = {
    ...ENTRIES[3]!,
    steps: [{ ...ENTRIES[3]!.steps[0]!, detail: "voided; playing" }],
  };
  await fakeJournal(page, {
    ...JOURNAL,
    entries: [saved, held],
    labels: { box: "Server" },
  });
  await logIn(page, "/journal");
  const entries = page.locator(".drawer");
  await entries.first().locator("summary").click();
  await expect(entries.first().locator(".drawer-body dd > div")).toHaveText([
    "Media server of player on Server: none -> shows",
    "Media server of films on Server: shows -> none",
  ]);
  await entries.nth(1).locator("summary").click();
  await expect(entries.nth(1)).toContainText(
    "Not sent: its media server was playing.",
  );
});

test("a change's switch is in its title, and a kind's row saved with it is left out", async ({
  page,
}) => {
  const config = ENTRIES[2]!;
  const saved = (id: number, detail: string, ...lines: string[]) => ({
    ...config,
    id,
    steps: [{ ...config.steps[0]!, plan: lines.join("; "), detail }],
  });
  const radarr = "writes.instances.radarr";
  await fakeJournal(page, {
    ...JOURNAL,
    names: { radarr: "Radarr" },
    entries: [
      saved(
        6,
        "source: web",
        `${radarr}.actions.radarr_change_tags: on -> not set`,
        `${radarr}.local: on -> not set`,
      ),
      // A kind's switch alone, and one beside an own switch that went the other way.
      saved(5, "source: web", `${radarr}.local: not set -> on`),
      saved(
        4,
        "source: web",
        `${radarr}.actions.radarr_change_tags: on -> not set`,
        `${radarr}.local: not set -> on`,
      ),
      // By hand, both are shown; so is a change this build no longer has.
      saved(
        3,
        "source: file",
        `${radarr}.actions.radarr_change_tags: not set -> on`,
        `${radarr}.local: not set -> on`,
      ),
      saved(
        2,
        "source: web",
        `${radarr}.actions.radarr_gone: on -> not set`,
        `${radarr}.local: on -> not set`,
        "writes.confirmers.radarr_gone: model -> not set",
      ),
    ],
  });
  await logIn(page, "/journal");
  const entries = page.locator(".drawer .entry-subject");
  await expect(entries).toHaveText([
    "Radarr, Change a movie's tags: on -> off",
    "Radarr, local changes: off -> on",
    "Radarr, Change a movie's tags: on -> off; Radarr, local changes: off -> on",
    "Radarr, Change a movie's tags: off -> on; Radarr, local changes: off -> on",
    "Radarr, radarr_gone: on -> off; Radarr, local changes: on -> off; " +
      "Who confirms, radarr_gone: The assistant -> Me",
  ]);
});

test("a kind's row of another instance is not left out", async ({ page }) => {
  const config = ENTRIES[2]!;
  const saved = {
    ...config,
    steps: [
      {
        ...config.steps[0]!,
        plan:
          "writes.instances.radarr.actions.radarr_change_tags: on -> not set; " +
          "writes.instances.other.local: on -> not set",
        detail: "source: web",
      },
    ],
  };
  await fakeJournal(page, {
    ...JOURNAL,
    names: { radarr: "Radarr" },
    entries: [saved],
  });
  await logIn(page, "/journal");
  await expect(page.locator(".drawer .entry-subject")).toHaveText([
    "Radarr, Change a movie's tags: on -> off; other, local changes: on -> off",
  ]);
});

test("a limit with no name does not read the removed-value mark as one", async ({
  page,
}) => {
  const refused = ENTRIES[3]!;
  const entry = {
    ...refused,
    steps: [{ ...refused.steps[0]!, detail: "limit; held_value_removed" }],
  };
  await fakeJournal(page, { ...JOURNAL, entries: [entry] });
  await logIn(page, "/journal");
  const drawer = page.locator(".drawer");
  await drawer.locator("summary").click();
  const body = drawer.locator(".drawer-body");
  await expect(body).toContainText(
    "A stored password or key was removed from this entry.",
  );
  await expect(body).not.toContainText("held_value_removed");
});

test("a refusal says which limit, and a late answer is no new end", async ({
  page,
}) => {
  const refused = ENTRIES[3]!;
  const first = refused.steps[0]!;
  const limit = {
    ...refused,
    steps: [
      {
        ...first,
        detail:
          "limit; a pause for this target; a change to it was tried 3 minutes ago; " +
          "held_value_removed",
      },
    ],
  };
  const late = {
    ...refused,
    id: 3,
    steps: [
      { ...first, event: "asked", detail: null },
      { ...first, event: "timed_out", detail: null },
      { ...first, detail: "gate; late answer" },
    ],
  };
  await fakeJournal(page, { ...JOURNAL, entries: [limit, late] });
  await logIn(page, "/journal");
  const entries = page.locator(".drawer");
  await entries.first().locator("summary").click();
  await expect(entries.first().locator(".drawer-body")).toContainText(
    "Refused by a limit: a pause for this target. A change to it was tried 3 minutes ago. " +
      "A stored password or key was removed from this entry.",
  );
  await expect(entries.nth(1).locator("summary")).toContainText("no answer");
  await entries.nth(1).locator("summary").click();
  await expect(entries.nth(1).locator(".steps h3")).toHaveText([
    /^Person asked/,
    /^No answer/,
    /^Late answer/,
  ]);
  await expect(entries.nth(1)).toContainText(
    "It came after the question had closed.",
  );
});

test("the end of a time limit is said in words", async ({ page }) => {
  const config = ENTRIES[2]!;
  const ended = {
    ...config,
    steps: [
      {
        ...config.steps[0]!,
        client: null,
        plan: "writes.enabled: on -> off at its time limit",
        detail: "source: time limit",
      },
    ],
  };
  await fakeJournal(page, { ...JOURNAL, entries: [ended] });
  await logIn(page, "/journal");
  await expect(page.locator(".drawer summary")).toContainText(
    "Allow changes turned off at its time limit",
  );
  await expect(page.locator(".drawer summary")).not.toContainText("->");
});

test("a name or a key the page doesn't expect never blanks the Journal", async ({
  page,
}) => {
  const config = ENTRIES[2]!;
  const keys = [
    "writes.docker.box.restartable",
    "writes.docker.nas.lan.essential",
    "writes.docker.box.constructor",
    "writes.docker.box.paused",
    "writes.instances.constructor.local",
    "writes.instances.__proto__.local",
    "writes.instances.blank.local",
    "writes.instances.box.local.extra",
    "writes.limits.constructor",
    "writes.limits.constructor.per_hour",
    "writes.limits.local.per_week",
    "writes.confirmers.constructor",
    "constructor",
    "__proto__",
  ];
  const plan = [
    ...keys.map((key) => `${key}: not set -> on`),
    "writes.enabled",
    "",
  ].join("; ");
  const odd = {
    ...config,
    steps: [{ ...config.steps[0]!, instance: "toString", plan }],
  };
  const empty = {
    ...config,
    id: 9,
    steps: [{ ...config.steps[0]!, plan: null, detail: null }],
  };
  await fakeJournal(page, {
    ...JOURNAL,
    entries: [odd, empty],
    labels: { box: "Server v2.1", "nas.lan": "a.b.c", blank: "" },
  });
  await logIn(page, "/journal");
  const entries = page.locator(".drawer");
  await expect(entries).toHaveCount(2);
  await entries.first().locator("summary").click();
  await expect(entries.first().locator(".drawer-body dd > div")).toHaveText([
    "May be restarted on Server v2.1: not set -> on",
    "Never restart on a.b.c: not set -> on",
    "writes.docker.box.constructor: not set -> on",
    "writes.docker.box.paused: not set -> on",
    "constructor, local changes: off -> on",
    "__proto__, local changes: off -> on",
    "blank, local changes: off -> on",
    "writes.instances.box.local.extra: not set -> on",
    "writes.limits.constructor: not set -> on",
    "writes.limits.constructor.per_hour: not set -> on",
    "writes.limits.local.per_week: not set -> on",
    "Who confirms, constructor: Me -> on",
    "constructor: not set -> on",
    "__proto__: not set -> on",
    "writes.enabled",
    "",
  ]);
});

test("one entry for each change opens to its steps, by keyboard", async ({
  page,
}) => {
  await fakeJournal(page);
  await logIn(page, "/journal");
  const entries = page.locator(".drawer");
  await expect(entries).toHaveCount(4);
  await expect(entries.nth(0).locator("summary")).toContainText("needs a look");
  await expect(entries.nth(1).locator("summary")).toContainText("applied");
  // A switch that is "not set" is off, and a number that is "not set" is the default.
  await expect(entries.nth(2).locator("summary")).toContainText(
    "Allow changes: on -> off; Changes per hour: default -> 20",
  );
  await expect(entries.nth(2).locator("summary")).not.toContainText(
    "instance_is",
  );
  await expect(entries.nth(3).locator("summary")).toContainText("refused");
  await entries.nth(1).locator("summary").focus();
  await page.keyboard.press("Enter");
  await expect(entries.nth(1).locator(".steps h3")).toHaveText([
    /^Sent/,
    /^Outcome/,
  ]);
  await expect(entries.nth(1)).toContainText(
    "the assistant, with the preview's code",
  );
  await expect(entries.nth(1)).toContainText("HTTP 202");
});

test("a change that a limit refused shows what was asked, and an older row none", async ({
  page,
}) => {
  const refused = ENTRIES[3]!;
  const older = {
    ...refused,
    id: 3,
    attempt: "a0",
    steps: [
      {
        ...refused.steps[0]!,
        plan: null,
        target: "An Older Made Up Show (2018)",
      },
    ],
  };
  await fakeJournal(page, { ...JOURNAL, entries: [refused, older] });
  await logIn(page, "/journal");
  const rows = page.locator(".entry-subject");
  await expect(rows).toHaveText([
    "A Made Up Show (2019), monitored: yes -> no",
    "An Older Made Up Show (2018)",
  ]);
  await rows.first().click();
  await expect(page.locator(".drawer[open] .facts")).toContainText(
    "monitored: yes -> no",
  );
});

test("a takeover says that a restart is the usual reason", async ({ page }) => {
  const config = ENTRIES[2]!;
  const takeover = {
    ...config,
    attempt: "a4",
    steps: [
      {
        ...config.steps[0]!,
        event: "lease",
        client: null,
        plan: null,
        detail: "taken over at 2026-01-02 03:04:05 UTC",
      },
    ],
  };
  await fakeJournal(page, {
    ...JOURNAL,
    entries: [takeover, ENTRIES[1]],
    events: [...JOURNAL.events, "lease"],
  });
  await logIn(page, "/journal");
  const entries = page.locator(".drawer");
  const name = entries.first().locator(".entry-what");
  await expect(name).toHaveText("MCParr took over changes");
  // The list cuts off a name that is too long, and the text read above would not show it.
  for (const width of [320, 1280]) {
    await page.setViewportSize({ width, height: 800 });
    expect(
      await name.evaluate((cell) => cell.scrollWidth - cell.clientWidth),
    ).toBe(0);
  }
  await expect(
    page.getByLabel("Event").locator("option[value=lease]"),
  ).toHaveText("MCParr took over changes");
  await entries.first().locator("summary").click();
  const opened = entries.first().locator(".drawer-body");
  await expect(opened).toContainText(
    "normal if MCParr was restarted or upgraded",
  );
  await expect(opened).toContainText(
    "a second MCParr may be using the same data folder",
  );
  await expect(opened).toContainText(
    "Changes were taken over at 2026-01-02 03:04:05 UTC.",
  );
  // Another kind of entry has no such note.
  await entries.nth(1).locator("summary").click();
  await expect(entries.nth(1).locator(".steps")).toBeVisible();
  await expect(entries.nth(1)).not.toContainText("restarted or upgraded");
});

test("an unknown outcome is marked as looked at", async ({ page }) => {
  const posts = await fakeJournal(page);
  await logIn(page, "/journal");
  await page.locator(".drawer summary").first().click();
  await page.getByRole("button", { name: "I've looked at it" }).click();
  await expect(
    page.getByRole("status").filter({ hasText: "Marked as looked at" }),
  ).toBeFocused();
  expect(posts).toEqual(['review {"attempt":"a3"}']);
});

test("the filters ask the server and the check says what it found", async ({
  page,
}) => {
  await fakeJournal(page);
  const asked: string[] = [];
  page.on("request", (request) => {
    const url = new URL(request.url());
    if (url.pathname.endsWith("/journal")) {
      asked.push(url.search);
    }
  });
  await logIn(page, "/journal");
  await page.getByLabel("Event").selectOption("refused");
  await page.getByLabel("Needs a look").check();
  await expect.poll(() => asked.at(-1)).toBe("?event=refused&attention=1");
  await page.getByRole("button", { name: "Check the journal" }).click();
  await expect(
    page.getByText("The journal checks out: 12 records."),
  ).toBeVisible();
});

test("a restored backup is explained and accepted with its revision", async ({
  page,
}) => {
  const posts = await fakeJournal(page, {
    ...JOURNAL,
    state: { kind: "restored", revision: "abc" },
  });
  await logIn(page, "/journal");
  await expect(
    page.getByText(/changes stay limited for an hour/),
  ).toBeVisible();
  await page
    .getByRole("button", { name: "I restored a backup on purpose" })
    .click();
  await expect.poll(() => posts).toEqual(['restored {"revision":"abc"}']);
});

for (const kind of ["broken", "no_key", "clock", "unreadable"]) {
  test(`damage with no way out is explained without a button: ${kind}`, async ({
    page,
  }) => {
    await fakeJournal(page, { ...JOURNAL, state: { kind } });
    await logIn(page, "/journal");
    await expect(page.locator(".notice").first()).toContainText(
      "No change can be made",
    );
    await expect(
      page.locator(".notice").first().getByRole("button"),
    ).toHaveCount(0);
  });
}

test("old entries are removed only where the journal held them back", async ({
  page,
}) => {
  const posts = await fakeJournal(page, { ...JOURNAL, prune_held: PRUNE_HELD });
  await logIn(page, "/journal");
  const notice = page.getByRole("region", { name: "Old entries are waiting" });
  await expect(notice).not.toContainText("..");
  await expect(notice).not.toContainText("Journal page");
  await page.getByRole("button", { name: "Remove them" }).click();
  await expect.poll(() => posts).toEqual(["remove-old {}"]);
});

test("Remove them is not taken twice", async ({ page }) => {
  const done = gate();
  let posts = 0;
  await page.route(/\/api\/v1\/journal(\/[a-z-]+)?(\?.*)?$/, async (route) => {
    if (route.request().method() === "POST") {
      posts += 1;
      await done.wait;
      await route.fulfill({ json: { removed: 3 } });
      return;
    }
    await route.fulfill({ json: { ...JOURNAL, prune_held: PRUNE_HELD } });
  });
  await logIn(page, "/journal");
  const button = page.getByRole("button", { name: "Remove them" });
  await button.click();
  await expect(button).toBeDisabled();
  done.open();
  await expect(page.getByText("Removed 3 old records.")).toBeVisible();
  expect(posts).toBe(1);
});

const NOTHING = { ...JOURNAL, entries: [] };

test("nothing is said to be empty until a reading for those filters says so", async ({
  page,
}) => {
  const slow = gate();
  await page.route(/\/api\/v1\/journal(\?.*)?$/, async (route) => {
    const event = new URL(route.request().url()).searchParams.get("event");
    if (event === "refused") {
      await slow.wait;
      await route.fulfill({ json: NOTHING });
    } else if (event === "config") {
      await route.fulfill({
        status: 503,
        json: { error: "the journal cannot be read" },
      });
    } else {
      await route.fulfill({ json: { ...JOURNAL, next_before: 4 } });
    }
  });
  await logIn(page, "/journal");
  const older = page.getByRole("button", { name: "Load older entries" });
  await expect(older).toBeVisible();
  await page.getByLabel("Event").selectOption("refused");
  await expect(page.getByText("Reading the journal.")).toBeVisible();
  await expect(older).toHaveCount(0);
  await expect(page.getByText(/No entry matches|journal is empty/)).toHaveCount(
    0,
  );
  slow.open();
  await expect(page.getByText("No entry matches these filters.")).toBeVisible();
  await page.getByLabel("Event").selectOption("config");
  await expect(page.getByRole("alert")).toContainText("cannot be read");
  await expect(page.getByText(/No entry matches|journal is empty/)).toHaveCount(
    0,
  );
  await expect(older).toHaveCount(0);
});

test("a reading that arrives late does not replace a newer one", async ({
  page,
}) => {
  const slow = gate();
  await page.route(/\/api\/v1\/journal(\?.*)?$/, async (route) => {
    if (
      new URL(route.request().url()).searchParams.get("event") === "refused"
    ) {
      await slow.wait;
      await route.fulfill({ json: NOTHING });
      return;
    }
    await route.fulfill({ json: JOURNAL });
  });
  await logIn(page, "/journal");
  await page.getByLabel("Event").selectOption("refused");
  await page.getByLabel("Event").selectOption("config");
  await expect(page.locator(".drawer")).toHaveCount(4);
  const arrived = page.waitForResponse((response) =>
    response.url().includes("event=refused"),
  );
  slow.open();
  await (await arrived).finished();
  // The page has had the answer once two frames are drawn after it, and still takes a click.
  await page.evaluate(
    () =>
      new Promise((done) =>
        requestAnimationFrame(() => requestAnimationFrame(done)),
      ),
  );
  const first = page.locator(".drawer").first();
  await first.locator("summary").click();
  await expect(first).toHaveAttribute("open", "");
  await expect(page.locator(".drawer")).toHaveCount(4);
});

test("a filter changed while the journal is checked is the one read", async ({
  page,
}) => {
  const check = gate();
  const asked: string[] = [];
  await page.route(/\/api\/v1\/journal(\/[a-z-]+)?(\?.*)?$/, async (route) => {
    if (route.request().method() === "POST") {
      await check.wait;
      await route.fulfill({
        json: { rows: 12, removed: 0, problem: null, bad_row: null },
      });
      return;
    }
    asked.push(new URL(route.request().url()).search);
    await route.fulfill({ json: JOURNAL });
  });
  await logIn(page, "/journal");
  await page.getByRole("button", { name: "Check the journal" }).click();
  await page.getByLabel("Event").selectOption("refused");
  await expect.poll(() => asked.at(-1)).toBe("?event=refused");
  const before = asked.length;
  check.open();
  await expect(page.getByText("The journal checks out")).toBeVisible();
  await expect.poll(() => asked.length).toBeGreaterThan(before);
  expect(asked.slice(before)).toEqual(["?event=refused"]);
});

test("reviewing an older entry keeps what was loaded", async ({ page }) => {
  const asked: string[] = [];
  await page.route(/\/api\/v1\/journal(\/[a-z-]+)?(\?.*)?$/, async (route) => {
    if (route.request().method() === "POST") {
      await route.fulfill({ json: {} });
      return;
    }
    const before = new URL(route.request().url()).searchParams.get("before");
    asked.push(before ?? "first");
    const older = before !== null;
    await route.fulfill({
      json: {
        ...JOURNAL,
        entries: older ? ENTRIES.slice(0, 2) : ENTRIES.slice(2),
        next_before: older ? null : 4,
      },
    });
  });
  await logIn(page, "/journal");
  await page.getByRole("button", { name: "Load older entries" }).click();
  await expect(page.locator(".drawer")).toHaveCount(4);
  await page.locator(".drawer summary").nth(2).click();
  await page.getByRole("button", { name: "I've looked at it" }).click();
  await expect(page.getByText("Marked as looked at.")).toBeVisible();
  await expect.poll(() => asked).toEqual(["first", "4", "first", "4"]);
  await expect(page.locator(".drawer")).toHaveCount(4);
});

test("a list that changed while the dialog was open is what the dialog shows", async ({
  page,
}) => {
  const puts: unknown[] = [];
  await fakeTokens(page, puts);
  let level = "local";
  let listed = true;
  let revision = "r1";
  await page.route(/\/api\/v1\/settings\/tokens(\/.*)?$/, async (route) => {
    if (route.request().method() === "PUT") {
      puts.push(route.request().postDataJSON());
      await route.fulfill({
        status: 409,
        json: { error: "stale", code: "stale" },
      });
      return;
    }
    const response = { revision, max: 20, levels: LEVELS };
    const tokens = listed ? [aToken("desk", level)] : [];
    await route.fulfill({ json: { ...response, tokens } });
  });
  await logIn(page, "/settings/access");
  const dialog = page.getByRole("dialog");
  await page.getByRole("button", { name: "Edit desk" }).click();
  // Elsewhere the token is set back to read-only; a rename here meets the newer list.
  await dialog.getByLabel("Name").fill("study");
  level = "read";
  revision = "r2";
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog.getByRole("alert")).toContainText(
    "The list is loaded again",
  );
  await expect(dialog.getByLabel("Name")).toHaveValue("study");
  // With the name put back, the level is the one the token has now.
  await dialog.getByLabel("Name").fill("desk");
  await expect(dialog.getByLabel("Level")).toHaveValue("read");
  await expect(dialog.getByRole("button", { name: "Save" })).toBeDisabled();
  await dialog.getByLabel("Level").selectOption("local");
  await expect(dialog.locator(".warn")).toContainText("before it runs a tool");
  // And then it is gone.
  listed = false;
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog).toBeHidden();
  await expect(
    page.getByText("That token is no longer in the list."),
  ).toBeVisible();
});

test("a level that cannot be read can be written over as shown", async ({
  page,
}) => {
  const puts: unknown[] = [];
  await fakeTokens(page, puts, { ...aToken("desk", "read"), tier_fault: true });
  await logIn(page, "/settings/access");
  await expect(page.locator(".level-notes li")).toContainText(
    "pick a level and Save",
  );
  await page.getByRole("button", { name: "Edit desk" }).click();
  await page.getByRole("dialog").getByRole("button", { name: "Save" }).click();
  await expect(page.getByRole("dialog")).toBeHidden();
  expect(puts).toEqual([{ tier: "read", revision: "r1" }]);
});

const LEVELS = [
  { tier: "read", actions: [] },
  { tier: "local", actions: ["Monitor or unmonitor a series"] },
];

function aToken(name: string, tier: string): Record<string, unknown> {
  return {
    id: name,
    name,
    made: 1_780_000_000,
    expires: null,
    last_used: null,
    last_used_known: true,
    state: "active",
    last_client: null,
    last_address: null,
    open_sessions: 0,
    tier,
  };
}

async function fakeTokens(
  page: Page,
  puts: unknown[],
  ...only: unknown[]
): Promise<void> {
  const list = {
    revision: "r1",
    max: 20,
    levels: LEVELS,
    tokens: only.length
      ? only
      : [
          aToken("default", "read"),
          aToken("laptop", "read"),
          aToken("desk", "local"),
        ],
  };
  await page.route(/\/api\/v1\/settings\/tokens(\/.*)?$/, async (route) => {
    if (route.request().method() === "PUT") {
      puts.push(route.request().postDataJSON());
    }
    await route.fulfill({ json: list });
  });
}

test("raising a level warns, lowering does not, and default stays read-only", async ({
  page,
}) => {
  const puts: unknown[] = [];
  await fakeTokens(page, puts);
  await logIn(page, "/settings/access");
  await expect(page.locator('td[data-label="Level"]')).toHaveText([
    "Read only",
    "Read only",
    "Read and write",
  ]);
  await expect(page.locator(".level-notes li")).toHaveText([
    "desk: Read and write. To make it read-only again, choose Edit and set Read only.",
  ]);
  const dialog = page.getByRole("dialog");
  await page.getByRole("button", { name: "Edit desk" }).click();
  await dialog.getByLabel("Level").selectOption("read");
  await expect(dialog.locator(".warn")).toHaveCount(0);
  await dialog.getByLabel("Level").selectOption("local");
  await dialog.getByLabel("Name").fill("study");
  await expect(
    dialog.getByText(/A rename sets the level back to Read only/),
  ).toBeVisible();
  await expect(dialog.getByLabel("Level")).toHaveValue("read");
  await expect(dialog.getByLabel("Level")).toBeDisabled();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("button", { name: "Edit desk" })).toBeFocused();

  await page.getByRole("button", { name: "Edit default" }).click();
  await expect(dialog.getByLabel("Level")).toBeDisabled();
  await expect(dialog.getByText(/default stays read-only/)).toBeVisible();
  await page.keyboard.press("Escape");

  await page.getByRole("button", { name: "Edit laptop" }).click();
  await dialog.getByLabel("Level").selectOption("local");
  await expect(dialog.locator(".warn")).toContainText("before it runs a tool");
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog).toBeHidden();
  expect(puts).toEqual([{ tier: "local", revision: "r1" }]);
});

for (const scheme of ["light", "dark"] as const) {
  for (const width of [320, 390, 1280]) {
    test(`long names fit, ${scheme} at ${width}`, async ({ page }) => {
      await page.addInitScript(
        (kept) => window.localStorage.setItem("mcparr.theme", kept),
        scheme,
      );
      await page.setViewportSize({ width, height: 900 });
      await fakeChanges(page, STILL_OFFERED);
      await fakeJournal(page, {
        ...JOURNAL,
        state: { kind: "restored", revision: "abc" },
        prune_held: PRUNE_HELD,
        labels: { sonarr: LONG },
      });
      await fakeTokens(page, []);
      await logIn(page, "/settings/changes");
      const drawn = await page.locator("html").getAttribute("data-theme");
      expect(drawn === "light").toBe(scheme === "light");
      expect(await overflow(page)).toBeLessThanOrEqual(0);
      await openAll(page);
      await page.getByLabel("Changes per hour").fill("90");
      await page.getByRole("switch", { name: "Allow changes" }).click();
      expect(await overflow(page)).toBeLessThanOrEqual(0);
      page.on("dialog", (confirm) => void confirm.accept());
      await page.goto("./#/journal");
      await expect(page.locator(".drawer")).toHaveCount(4);
      for (const summary of await page.locator(".drawer summary").all()) {
        await summary.click();
      }
      expect(await overflow(page)).toBeLessThanOrEqual(0);
      await page.goto("./#/settings/access");
      await page.getByRole("button", { name: "Edit laptop" }).click();
      await page.getByRole("dialog").getByLabel("Level").selectOption("local");
      expect(await overflow(page)).toBeLessThanOrEqual(0);
    });
  }
}

test("the pause after a restored backup is said with when it ends", async ({
  page,
}) => {
  await fakeChanges(page, { ...CHANGES, paused_until: 1_780_003_600 });
  await logIn(page, "/settings/changes");
  await expect(
    page.getByText(/paused after a restored backup, until .*2026/),
  ).toBeVisible();
});

test("no pause is said where there is none", async ({ page }) => {
  await fakeChanges(page);
  await logIn(page, "/settings/changes");
  await expect(page.getByRole("switch").first()).toBeVisible();
  await expect(page.getByText(/paused after a restored backup/)).toHaveCount(0);
});

for (const [clock, ahead] of [
  ["40 days behind", -40 * 24 * 3600_000],
  ["an hour ahead", 3600_000],
] as const) {
  test(`a pause is asked for calmly with the browser's clock ${clock}`, async ({
    page,
  }) => {
    await page.clock.install({ time: Date.now() + ahead });
    await fakeChanges(page);
    let asked = 0;
    let answer: "paused" | "fails" | "over" | "waits" = "paused";
    let release = (): void => undefined;
    const end = Date.now() / 1000 + 600;
    await page.route("**/api/v1/settings/writes", async (route) => {
      asked += 1;
      if (answer === "fails") {
        await route.abort();
        return;
      }
      if (answer === "waits") {
        await new Promise<void>((resolve) => {
          release = resolve;
        });
      }
      // A later end each time, so that the note shows that the answer was taken.
      const paused_until = answer === "over" ? null : end + asked * 3600;
      await route.fulfill({ json: { ...CHANGES, paused_until } });
    });
    await logIn(page, "/settings/changes");
    const note = page.getByText(/paused after a restored backup/);
    await expect(note).toBeVisible();
    await page.locator(".advanced > summary").click();
    const perHour = page.getByLabel("Changes per hour");
    await perHour.fill("12");
    const first = asked;

    let shown = await note.innerText();
    for (const turn of [1, 2, 3]) {
      await page.clock.runFor(30_000);
      await expect(note).not.toHaveText(shown);
      expect(asked).toBe(first + turn);
      shown = await note.innerText();
    }
    // Seen again: at once, without waiting for the turn.
    await page.evaluate(() =>
      document.dispatchEvent(new Event("visibilitychange")),
    );
    await expect(note).not.toHaveText(shown);
    expect(asked).toBe(first + 4);

    // One at a time: while one is out, neither a turn nor being seen again asks.
    answer = "waits";
    shown = await note.innerText();
    const seen = () => document.dispatchEvent(new Event("visibilitychange"));
    await page.evaluate(seen);
    await expect.poll(() => asked).toBe(first + 5);
    await page.evaluate(seen);
    await page.clock.runFor(10_000);
    answer = "paused";
    release();
    await expect(note).not.toHaveText(shown);
    expect(asked).toBe(first + 5);

    // A failed one waits for the next turn.
    answer = "fails";
    await page.clock.runFor(30_000);
    await expect.poll(() => asked).toBe(first + 6);
    answer = "over";
    await expect(note).toBeVisible();
    await expect(async () => {
      await page.clock.runFor(30_000);
      await expect(note).toHaveCount(0, { timeout: 500 });
    }).toPass();
    await expect(perHour).toHaveValue("12");
    const last = asked;
    await page.clock.runFor(300_000);
    await page.evaluate(() =>
      document.dispatchEvent(new Event("visibilitychange")),
    );
    expect(asked).toBe(last);
  });
}

// A page whose pause is asked for, where a test can hold an answer and give it later.
async function heldPause(page: Page) {
  await page.clock.install({ time: Date.now() });
  await fakeChanges(page);
  const end = Date.now() / 1000 + 600;
  const held: ((hours: number) => void)[] = [];
  const state = { asked: 0, hold: false, refuse: false, hours: 1 };
  await page.route("**/api/v1/settings/writes", async (route) => {
    if (route.request().method() === "PUT" && state.refuse) {
      await route.fulfill({
        status: 409,
        json: { error: "config.yaml changed" },
      });
      return;
    }
    state.asked += 1;
    let hours = state.hours;
    if (state.hold) {
      hours = await new Promise<number>((resolve) => held.push(resolve));
    }
    // The page may have given up on it by now.
    await route
      .fulfill({ json: { ...CHANGES, paused_until: end + hours * 3600 } })
      .catch(() => undefined);
  });
  await logIn(page, "/settings/changes");
  const note = page.getByText(/paused after a restored backup/);
  await expect(note).toBeVisible();
  return { state, held, note };
}

// What sets the page: a Refresh, a Save, and the reading that follows a refused Save.
for (const [how, button] of [
  ["read again", "Refresh"],
  ["saved", "Save"],
  ["read again after a refused save", "Save"],
] as const) {
  test(`a pause asked for while the page is ${how} does not overwrite it`, async ({
    page,
  }) => {
    const { state, held, note } = await heldPause(page);
    await page.getByRole("switch", { name: "Allow changes" }).click();
    page.on("dialog", (dialog) => void dialog.accept());
    const first = state.asked;
    const old = await note.innerText();
    state.hold = true;
    state.refuse = how === "read again after a refused save";
    await page.getByRole("button", { name: button }).click();
    await expect.poll(() => state.asked).toBe(first + 1);
    await page.clock.runFor(30_000);
    await expect.poll(() => state.asked).toBe(first + 2);
    held.shift()?.(3);
    await expect(note).not.toHaveText(old);
    const newer = await note.innerText();
    // The answer to the question of the pause comes last, and holds what was so before.
    const late = page.waitForResponse("**/api/v1/settings/writes");
    held.shift()?.(2);
    await (await late).finished();
    await page.waitForTimeout(200);
    await expect(note).toHaveText(newer);
  });
}

test("a pause asked for before the page is read again does not overwrite it", async ({
  page,
}) => {
  const { state, held, note } = await heldPause(page);
  const first = state.asked;
  const old = await note.innerText();
  state.hold = true;
  await page.clock.runFor(30_000);
  await expect.poll(() => state.asked).toBe(first + 1);
  state.hold = false;
  state.hours = 3;
  await page.getByRole("button", { name: "Refresh" }).click();
  await expect(note).not.toHaveText(old);
  const newer = await note.innerText();
  const late = page.waitForResponse("**/api/v1/settings/writes");
  held.shift()?.(2);
  await (await late).finished();
  await page.waitForTimeout(200);
  await expect(note).toHaveText(newer);
});

test("a question of the pause that never ends is given up, and asked again", async ({
  page,
}) => {
  const { state, held, note } = await heldPause(page);
  const first = state.asked;
  const old = await note.innerText();
  state.hold = true;
  await page.clock.runFor(30_000);
  await expect.poll(() => state.asked).toBe(first + 1);
  state.hold = false;
  state.hours = 2;
  await expect(async () => {
    await page.clock.runFor(30_000);
    await expect(note).not.toHaveText(old, { timeout: 500 });
  }).toPass();
  expect(state.asked).toBeGreaterThan(first + 1);
  held.shift()?.(3);
});

test("a page that was left asks for no pause", async ({ page }) => {
  await page.clock.install({ time: Date.now() });
  await fakeChanges(page);
  let asked = 0;
  await page.route("**/api/v1/settings/writes", async (route) => {
    asked += 1;
    await route.fulfill({
      json: { ...CHANGES, paused_until: Date.now() / 1000 + 600 },
    });
  });
  await logIn(page, "/settings/changes");
  await expect(page.getByText(/paused after a restored backup/)).toBeVisible();
  const before = asked;
  await page
    .getByRole("navigation", { name: "Sections" })
    .getByRole("link", { name: "Home" })
    .click();
  await expect(
    page.getByRole("heading", { name: "Home", level: 1 }),
  ).toBeVisible();
  await page.clock.runFor(120_000);
  await page.evaluate(() =>
    document.dispatchEvent(new Event("visibilitychange")),
  );
  expect(asked).toBe(before);
});

test("the journal says its short words as sentences, and keeps one it does not know", async ({
  page,
}) => {
  const [first] = JOURNAL.entries;
  const base = first!.steps[0]!;
  const refused = (id: number, plan: string | null, detail: string) => ({
    ...first!,
    id,
    attempt: `w${id}`,
    steps: [
      { ...base, event: "refused", outcome: null, plan, target: null, detail },
    ],
  });
  await fakeJournal(page, {
    ...JOURNAL,
    entries: [
      refused(11, "guard: the argument label", "gate"),
      refused(12, "guard: the request body", "voided; held_value_removed"),
      refused(13, null, "not sent: unreachable"),
      refused(14, "guard: a new place", "a_new_word"),
      refused(
        15,
        null,
        "the head was row 5 abc; the database ends at row 3 def",
      ),
      refused(16, null, "not sent: a new reason"),
      refused(17, null, "the head was none; the database ends at row 3 def"),
      refused(18, null, "the head was one row behind, at row 9"),
      refused(19, null, "removed 12 rows through row 40"),
      refused(20, null, "removed 1 rows through row 41"),
      refused(
        21,
        null,
        "after_token; too_fast; elicit_error; limit; source: file",
      ),
      refused(22, null, "not sent: the row was not read; the read back failed"),
      refused(23, null, "voided; not sent"),
    ],
  });
  await logIn(page, "/journal");
  for (const summary of await page.locator(".drawer summary").all()) {
    await summary.click();
  }
  const said = page.locator(".drawer-body");
  await expect(said.nth(0)).toContainText(
    "The safety check refused it in the argument “label”.",
  );
  await expect(said.nth(0)).toContainText(
    "Refused before anyone was asked or anything was sent.",
  );
  await expect(said.nth(0)).not.toContainText("guard:");
  await expect(said.nth(1)).toContainText(
    "The safety check refused it in the body of the request.",
  );
  await expect(said.nth(1)).toContainText(
    "No longer valid: the settings or the token's level changed, or the time limit was reached. A stored",
  );
  await expect(said.nth(2)).toContainText(
    "Not sent. The app could not be reached.",
  );
  await expect(said.nth(3)).toContainText("guard: a new place");
  await expect(said.nth(3)).toContainText("a_new_word");
  await expect(said.nth(4)).toContainText(
    "Accepted: the journal ended at entry 3. The head file named entry 5.",
  );
  await expect(said.nth(6)).toContainText(
    "Accepted: the journal ended at entry 3. The head file could not be read.",
  );
  await expect(said.nth(7)).toContainText(
    "The head file was one entry behind. The journal ended at entry 9.",
  );
  await expect(said.nth(8)).toContainText(
    "Removed 12 old entries, up to entry 40.",
  );
  await expect(said.nth(9)).toContainText(
    "Removed 1 old entry, up to entry 41.",
  );
  await expect(said.nth(10)).toContainText(
    "Refused after its preview was used. The answer came too fast to be a person's. " +
      "The question to a person failed. Refused by a limit. Read from the configuration.",
  );
  await expect(said.nth(12)).toContainText(
    "Not sent: an earlier one of the same question stopped it.",
  );
  await expect(said.nth(12)).not.toContainText("No longer valid");
  await expect(said.nth(11)).toContainText(
    "Not sent. The journal failed while this was being recorded. The check after it failed.",
  );
  await expect(said.nth(5)).toContainText("not sent: a new reason");
});

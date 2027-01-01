import { readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";

import type { Page, Route } from "@playwright/test";

import { LISTS, LONG, manyNames, ODD, openAll, TIED } from "./changes-fixture";
import { PASSWORD } from "./fake-api";
import { expect, test } from "./test";

// Settings, Changes: the lists of tags and containers. A default install has none, since no app is
// set up whose change reads them; a qBittorrent or an arr has the tag lists and a Docker instance the
// container lists; the rest is against made-up answers. What the server refuses is tested in
// Python (tests/writes/test_web_lists.py).

async function logIn(page: Page): Promise<void> {
  await page.goto("./");
  await page.getByLabel("Username").fill("admin");
  await page.getByLabel("Password", { exact: true }).fill(PASSWORD);
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page.getByRole("heading", { name: "Home" })).toBeVisible();
  await page.goto("./#/settings/changes");
}

async function fake(
  page: Page,
  answer: () => unknown = () => LISTS,
  put?: (route: Route) => Promise<void>,
): Promise<unknown[]> {
  const saves: unknown[] = [];
  await page.route("**/api/v1/settings/writes", async (route) => {
    if (route.request().method() === "PUT") {
      saves.push((route.request().postDataJSON() as { changes: unknown }).changes);
      if (put !== undefined) {
        await put(route);
        return;
      }
    }
    await route.fulfill({ json: answer() });
  });
  await logIn(page);
  await openAll(page);
  return saves;
}

const tags = (page: Page) => page.getByRole("group", { name: /^sonarr/i });
const boxes = (page: Page) => page.getByRole("group", { name: /Docker/ });
// A list of tags that may be used stands with an app, and is named for it.
const box = (page: Page, name: string) =>
  page.getByRole("textbox", {
    name: name === "Tags it may use" ? `${name} on sonarr` : name,
    exact: true,
  });
const save = (page: Page) => page.getByRole("button", { name: "Save" });

test("a default install has no list", async ({ page }) => {
  await logIn(page);
  await expect(page.getByRole("heading", { name: "Apps" })).toBeVisible();
  await expect(page.getByText("No app with a change is set up.")).toBeVisible();
  await expect(page.locator("textarea")).toHaveCount(0);
});

// The server as it runs, with the changes it ships: an app of its own, added by hand to
// config.yaml. Nothing is saved, so that the journal of the tests stays as it was.
test.describe("with the changes that ship", () => {
  const config = join(process.env["MCPARR_E2E_DIR"] ?? "", "config.yaml");
  let original = "";
  test.beforeEach(() => {
    original = readFileSync(config, "utf8");
    expect(original).not.toContain("instances:");
  });
  test.afterEach(() => {
    writeFileSync(config, original);
  });

  // An address nothing answers on: no app is asked anything.
  async function setUp(page: Page, instance: string[], name: string): Promise<void> {
    writeFileSync(config, `${original}instances:\n${instance.join("\n")}\n`);
    await logIn(page);
    await expect(async () => {
      await page.getByRole("button", { name: "Refresh" }).click();
      await expect(page.getByRole("group", { name: new RegExp(`^${name}`, "i") })).toBeVisible({
        timeout: 1000,
      });
    }).toPass();
    await openAll(page);
  }

  test("the shipped change of tags puts the tag lists on the page", async ({ page }) => {
    const qbit = [
      "  - name: qbit",
      "    kind: qbittorrent",
      "    url: http://127.0.0.1:9",
      "    credential:",
      "      api_key: {env: MCPARR_E2E_UNSET}",
    ];
    await setUp(page, qbit, "qbit");
    const may = page.getByRole("textbox", { name: "Tags it may use on qbit" });
    await expect(may).toBeVisible();
    await expect(page.getByRole("textbox", { name: "Protected tags" })).toBeVisible();
    await expect(page.getByRole("textbox", { name: /^May be restarted/ })).toHaveCount(0);
    await expect(page.locator("textarea")).toHaveCount(2);
    // No change is on, so nothing is promised for a save.
    await may.fill("reviewed");
    await expect(page.locator(".name-list .warn")).toHaveText([
      "Once its changes are on, MCParr can also change: reviewed.",
    ]);
  });

  for (const kind of ["sonarr", "radarr", "lidarr"]) {
    test(`the shipped tag changes of ${kind} alone put the tag lists on the page`, async ({
      page,
    }) => {
      const arr = [
        `  - name: ${kind}`,
        `    kind: ${kind}`,
        "    url: http://127.0.0.1:9",
        "    credential:",
        "      api_key: {env: MCPARR_E2E_UNSET}",
      ];
      await setUp(page, arr, kind);
      await expect(
        page.getByRole("textbox", { name: `Tags it may use on ${kind}` }),
      ).toBeVisible();
      await expect(page.getByRole("textbox", { name: /^May be restarted/ })).toHaveCount(0);
      await expect(page.locator("textarea")).toHaveCount(2);
    });
  }

  test("the shipped restart puts the container lists on the page", async ({ page }) => {
    const docker = ["  - name: dock", "    kind: docker", "    url: http://127.0.0.1:9"];
    await setUp(page, docker, "dock");
    await expect(page.getByRole("textbox", { name: /^Tags|^Protected/ })).toHaveCount(0);
    await expect(page.locator("textarea")).toHaveCount(3);
    await box(page, "May be restarted on dock").fill("player");
    await expect(page.locator(".name-list .warn")).toHaveText([
      "Once its changes are on, MCParr may also restart: player.",
    ]);
    await expect(box(page, "Never restart on dock")).toHaveAccessibleDescription(
      /such as itself, a proxy it recognizes and databases it knows by name\./,
    );
    // The choice of who confirms a restart is with the change, once it is on.
    await page.getByRole("switch", { name: "dock: Restart a container" }).click();
    await expect(
      page.getByRole("combobox", { name: /^Who confirms: Restart a container/ }),
    ).toBeVisible();
  });
});

test("the lists are shown a name a line, each saying what empty means", async ({ page }) => {
  await fake(page);
  await expect(box(page, "Tags it may use")).toHaveValue("keep\nextra");
  await expect(box(page, "Tags it may use")).toHaveAccessibleDescription(
    /Empty: no tag changes\./,
  );
  await expect(box(page, "Protected tags")).toHaveValue("pinned");
  await expect(box(page, "May be restarted on docker")).toHaveValue("player\nindexer");
  await expect(box(page, "May be restarted on docker")).toHaveAccessibleDescription(
    /Empty: nothing is restarted\./,
  );
  const safe = box(page, "Safe to restart without asking you on docker");
  await expect(safe).toHaveAccessibleDescription(
    /Used only when the assistant confirms\. All others ask you\./,
  );
  await expect(box(page, "Never restart on docker")).toHaveValue("database");
  await expect(page.locator(".name-list .warn")).toHaveCount(0);
  await expect(save(page)).toBeDisabled();
});

test("what is typed stays, and only the changed lists are sent, a name once", async ({ page }) => {
  const saves = await fake(page);
  const allowed = box(page, "Tags it may use");
  await allowed.click();
  await allowed.press("ControlOrMeta+a");
  // A line break at the end stays while the next name is still to come.
  await allowed.pressSequentially("keep\nextra\n");
  await expect(allowed).toHaveValue("keep\nextra\n");
  await expect(page.getByText(/unsaved change/)).toHaveCount(0);
  await allowed.pressSequentially("  new one \nnew one\n\n");
  await expect(page.getByText("1 unsaved change")).toBeVisible();
  await box(page, "Never restart on docker").fill("");
  await save(page).click();
  await expect(page.getByText("Saved", { exact: true })).toBeVisible();
  expect(saves).toEqual([
    {
      tags: { allowed: ["keep", "extra", "new one"] },
      containers: { docker: { essential: [] } },
    },
  ]);
});

test("a list typed back to what is saved is no change", async ({ page }) => {
  await fake(page);
  const own = box(page, "Protected tags");
  await own.fill("other");
  await expect(page.getByText("1 unsaved change")).toBeVisible();
  await own.fill("pinned");
  await expect(page.getByText(/unsaved change/)).toHaveCount(0);
  await expect(save(page)).toBeDisabled();
});

// The same page with restarts already given to the assistant.
const DELEGATED = {
  ...LISTS,
  confirmers: LISTS.confirmers.map((choice) => ({ ...choice, confirmer: "model" })),
};
const ALSO_CHANGE = "Once saved, MCParr can also change:";
const ALSO_RESTART = "Once saved, MCParr may also restart:";
const UNASKED = "Once saved, the assistant can restart these without asking you:";
const SAFE = "Safe to restart without asking you on docker";

const WIDER = [
  ["Tags it may use", "keep\nextra\nmore", `${ALSO_CHANGE} more.`],
  ["May be restarted on docker", "player\nindexer\nmore", `${ALSO_RESTART} more.`],
  [SAFE, "player\nindexer", `${UNASKED} indexer.`],
] as const;

const NARROWER = [
  ["Tags it may use", "keep"],
  ["Protected tags", "pinned\nmore"],
  ["May be restarted on docker", "player"],
  [SAFE, ""],
  ["Never restart on docker", "database\nmore"],
] as const;

const warnings = (page: Page) => page.locator(".name-list .warn");

test("a list that lets more happen warns while unsaved, and a narrower one does not", async ({
  page,
}) => {
  await fake(page, () => DELEGATED);
  await expect(warnings(page)).toHaveCount(0);
  for (const [name, text, warning] of WIDER) {
    const own = box(page, name);
    const before = await own.inputValue();
    await own.fill(text);
    await expect(warnings(page)).toHaveText([warning]);
    await expect(own).toHaveAccessibleDescription(new RegExp(warning.replace(".", "\\.")));
    await own.fill(before);
    await expect(warnings(page)).toHaveCount(0);
  }
  for (const [name, text] of NARROWER) {
    await box(page, name).fill(text);
  }
  await expect(page.getByText("5 unsaved changes")).toBeVisible();
  await expect(warnings(page)).toHaveCount(0);
});

test("a warning of a restart names only what every list together will let happen", async ({
  page,
}) => {
  await fake(page, () => DELEGATED);
  // Never restarted, the instance's own proxy in any case, and one that will be restarted.
  await box(page, "May be restarted on docker").fill(
    "player\nindexer\nDatabase\nFront-Proxy\nrequests",
  );
  await expect(warnings(page)).toHaveText([`${ALSO_RESTART} requests.`]);
  await expect(boxes(page)).toContainText("Never restarted (listed below): Database.");
  await expect(boxes(page)).toContainText(
    "Never restarted (this instance's own proxy): Front-Proxy.",
  );
});

test("a name taken off Never restart is warned of only where it may be restarted", async ({
  page,
}) => {
  await fake(page, () => ({
    ...LISTS,
    containers: LISTS.containers.map((one) => ({
      ...one,
      restartable: ["player", "database"],
      essential: ["database", "vault"],
    })),
  }));
  await box(page, "Never restart on docker").fill("");
  // vault is under no other list, so nothing about it changes.
  await expect(warnings(page)).toHaveText([`${ALSO_RESTART} database.`]);
  await expect(box(page, "Never restart on docker")).toHaveAccessibleDescription(
    new RegExp(`${ALSO_RESTART} database\\.`),
  );
  await box(page, "May be restarted on docker").fill("player");
  await expect(warnings(page)).toHaveCount(0);
});

test("a safe name counts only where it may be restarted", async ({ page }) => {
  await fake(page, () => DELEGATED);
  await box(page, SAFE).fill("player\nother\ndatabase");
  await expect(warnings(page)).toHaveCount(0);
  await expect(boxes(page)).toContainText(
    "No effect (not under May be restarted): other, database.",
  );
  await box(page, "May be restarted on docker").fill("player\nindexer\nother\ndatabase");
  await expect(warnings(page)).toHaveText([`${ALSO_RESTART} other.`, `${UNASKED} other.`]);
});

test("nothing is said to go unasked unless the assistant confirms restarts", async ({ page }) => {
  await fake(page);
  const later = "No effect until you let the assistant confirm restarts.";
  await box(page, SAFE).fill("player\nindexer");
  await expect(warnings(page)).toHaveCount(0);
  await expect(boxes(page)).toContainText(later);
  // Given to the assistant on the page, not saved yet: now every safe name is new.
  const choice = page.getByRole("combobox", { name: /^Who confirms: Restart a container/ });
  await choice.selectOption("model");
  await expect(warnings(page)).toHaveText([`${UNASKED} player, indexer.`]);
  await expect(boxes(page)).not.toContainText(later);
  await choice.selectOption("person");
  await expect(warnings(page)).toHaveCount(0);
});

test("a restart taken back from the assistant says nothing of going unasked", async ({ page }) => {
  await fake(page, () => DELEGATED);
  await box(page, SAFE).fill("player\nindexer");
  await page.getByRole("combobox", { name: /^Who confirms: Restart/ }).selectOption("person");
  await expect(warnings(page)).toHaveCount(0);
});

test("a warning of tags names only what no list protects", async ({ page }) => {
  await fake(page);
  const allowed = box(page, "Tags it may use");
  await allowed.fill("keep\nextra\nPinned\nmore");
  await expect(warnings(page)).toHaveText([`${ALSO_CHANGE} more.`]);
  await expect(tags(page)).toContainText("Never changed (protected): Pinned.");
  // Protected no longer: said for the one that may be changed, under the list that lets it go.
  await allowed.fill("keep\nextra\npinned");
  await expect(warnings(page)).toHaveCount(0);
  await box(page, "Protected tags").fill("");
  await expect(warnings(page)).toHaveText([`${ALSO_CHANGE} pinned.`]);
  await allowed.fill("keep\nextra");
  await expect(warnings(page)).toHaveCount(0);
});

test("a refusal stands beside its list, which takes the focus", async ({ page }) => {
  const why = "writes.docker.docker.restartable: 'a b' is not a container name";
  await fake(
    page,
    () => LISTS,
    (route) =>
      route.fulfill({
        status: 400,
        json: { error: why, field: "containers.docker.restartable" },
      }),
  );
  const own = box(page, "May be restarted on docker");
  await own.fill("a b");
  await save(page).click();
  // Beside the field, without the place in the file.
  await expect(page.locator(".name-list .field-error")).toHaveText(
    "'a b' is not a container name",
  );
  await expect(page.getByRole("alert")).toContainText(why);
  await expect(own).toBeFocused();
  await expect(own).toHaveValue("a b");
  await expect(own).toHaveAttribute("aria-invalid", "true");
  await expect(own).toHaveAccessibleDescription(/is not a container name/);
  await own.fill("a");
  await expect(page.locator(".name-list .field-error")).toHaveCount(0);
  await expect(own).not.toHaveAttribute("aria-invalid", "true");
});

test("after another save the page is read again and what was typed is kept", async ({ page }) => {
  let now = LISTS;
  await fake(
    page,
    () => now,
    async (route) => {
      const theirs = { ...LISTS.tags, allowed: ["keep", "theirs"], protected: ["theirs"] };
      now = { ...LISTS, revision: "r2", tags: theirs };
      await route.fulfill({ status: 409, json: { error: "the file changed", code: "stale" } });
    },
  );
  await box(page, "Protected tags").fill("mine");
  await save(page).click();
  await expect(page.getByRole("alert")).toContainText("has been read again");
  await expect(box(page, "Protected tags")).toHaveValue("mine");
  await expect(page.getByText("1 unsaved change")).toBeVisible();
  // What the other save protected would be let go by this one, which is said.
  await expect(page.locator(".name-list .warn")).toContainText("can also change: theirs.");
  // And which lists it changed, with what they hold now, beside what was typed.
  await expect(page.getByRole("alert")).toContainText(
    "These lists changed: Tags it may use; Protected tags.",
  );
  await expect(box(page, "Protected tags")).toHaveAccessibleDescription(
    /Changed\. Now saved: theirs\./,
  );
  await expect(box(page, "Tags it may use")).toHaveAccessibleDescription(
    /Now saved: keep, theirs\./,
  );
  await expect(box(page, "May be restarted on docker")).not.toHaveAccessibleDescription(
    /another save/,
  );
});

// A list typed in that the next read no longer offers: what was typed goes, and is said.
const NO_LONGER_OFFERED: [string, Partial<typeof LISTS>, string][] = [
  [
    "made unreadable",
    { tags: { ...LISTS.tags, readable: false, allowed: [], protected: [] } },
    "Protected tags",
  ],
  ["of a removed instance", { containers: [] }, "Never restart on docker"],
];
for (const [how, after, name] of NO_LONGER_OFFERED) {
  test(`after another save, what was typed in a list ${how} is said`, async ({ page }) => {
    let now = LISTS;
    await fake(
      page,
      () => now,
      async (route) => {
        now = { ...LISTS, revision: "r2", ...after };
        await route.fulfill({ status: 409, json: { error: "the file changed", code: "stale" } });
      },
    );
    await box(page, name).fill("mine");
    await save(page).click();
    await expect(page.getByRole("alert")).toContainText(
      `check it. What you typed was dropped, as they can't be edited here now: ${name}.`,
    );
    await expect(page.getByText(/unsaved change/)).toHaveCount(0);
  });
}

test("a switch or a number leaves what is typed in a list as it is", async ({ page }) => {
  await fake(page);
  const own = box(page, "Protected tags");
  await own.fill("pinned\n");
  await page.getByRole("switch", { name: "Allow changes" }).click();
  await expect(own).toHaveValue("pinned\n");
  await openAll(page);
  await page.locator(".limit input").first().fill("7");
  await expect(own).toHaveValue("pinned\n");
});

// What the page had typed and undone, or a blank line more, is no change. It stays none after
// another save, so the next save does not write the old list over that one.
for (const [how, typedOver] of [
  ["a blank line more", "pinned\n"],
  ["typed and undone", "pinned"],
] as const) {
  test(`after another save, ${how} writes nothing over it`, async ({ page }) => {
    let now = LISTS;
    let other = true;
    const saves = await fake(
      page,
      () => now,
      async (route) => {
        if (!other) {
          await route.fulfill({ json: now });
          return;
        }
        other = false;
        const theirs = { ...LISTS.tags, protected: ["pinned", "extra"] };
        now = { ...LISTS, revision: "r2", tags: theirs };
        await route.fulfill({ status: 409, json: { error: "the file changed", code: "stale" } });
      },
    );
    const own = box(page, "Protected tags");
    await own.fill("other");
    await own.fill(typedOver);
    await box(page, "Tags it may use").fill("keep\nextra\nmore");
    await expect(page.getByText("1 unsaved change")).toBeVisible();
    await save(page).click();
    await expect(page.getByRole("alert")).toContainText("has been read again");
    await expect(own).toHaveValue("pinned\nextra");
    await expect(page.getByText("1 unsaved change")).toBeVisible();
    await save(page).click();
    await expect(page.getByText("Saved", { exact: true })).toBeVisible();
    expect(saves[1]).toEqual({ tags: { allowed: ["keep", "extra", "more"] } });
  });
}

// The same holds for a number typed back to what is saved.
test("after another save a number typed back writes nothing over it", async ({ page }) => {
  let now = LISTS;
  let other = true;
  const saves = await fake(
    page,
    () => now,
    async (route) => {
      if (!other) {
        await route.fulfill({ json: now });
        return;
      }
      other = false;
      const limits = LISTS.limits.map((limit) =>
        limit.key === "local.per_hour" ? { ...limit, value: 5, in_force: 5 } : limit,
      );
      now = { ...LISTS, revision: "r2", limits };
      await route.fulfill({ status: 409, json: { error: "the file changed", code: "stale" } });
    },
  );
  await openAll(page);
  const hourly = page.locator(".limit input").first();
  await hourly.fill("7");
  await hourly.fill("60");
  await box(page, "Tags it may use").fill("keep");
  await save(page).click();
  await expect(page.getByRole("alert")).toContainText("has been read again");
  await expect(hourly).toHaveValue("5");
  await save(page).click();
  await expect(page.getByText("Saved", { exact: true })).toBeVisible();
  expect(saves[1]).toEqual({ tags: { allowed: ["keep"] } });
});

test("a list of containers that another save emptied is said to hold nothing", async ({
  page,
}) => {
  let now = LISTS;
  await fake(
    page,
    () => now,
    async (route) => {
      const containers = LISTS.containers.map((one) => ({ ...one, essential: [] }));
      now = {
        ...LISTS,
        revision: "r2",
        containers: containers.map((one) => ({ ...one, label: "The Docker box" })),
      };
      await route.fulfill({ status: 409, json: { error: "the file changed", code: "stale" } });
    },
  );
  await box(page, "May be restarted on docker").fill("player");
  await save(page).click();
  await expect(page.getByRole("alert")).toContainText(
    "These lists changed: Never restart on The Docker box.",
  );
  await expect(box(page, "Never restart on The Docker box")).toHaveAccessibleDescription(
    /Now saved: nothing\./,
  );
  await page.on("dialog", (dialog) => void dialog.accept());
  await page.getByRole("button", { name: "Refresh" }).click();
  await expect(page.locator(".name-list")).not.toContainText(["another save"]);
  await expect(page.getByText("Changed by another save")).toHaveCount(0);
});

const later = (words: string) => words.replace("Once saved", "Once its changes are on");
const offs: [string, (answer: typeof LISTS) => typeof LISTS][] = [
  ["the main switch", (answer) => ({ ...answer, enabled: false })],
  [
    "the instance",
    (answer) => ({
      ...answer,
      instances: answer.instances.map((one) => ({ ...one, enabled: false })),
    }),
  ],
  [
    "each action",
    (answer) => ({
      ...answer,
      instances: answer.instances.map((one) => ({
        ...one,
        actions: one.actions.map((action) => ({ ...action, on: false })),
      })),
    }),
  ],
  [
    "each class",
    (answer) => ({
      ...answer,
      instances: answer.instances.map((one) => ({ ...one, classes: { local: false } })),
    }),
  ],
];

for (const [off, without] of offs) {
  test(`with ${off} off nothing is promised for the save`, async ({ page }) => {
    await fake(page, () => without(DELEGATED));
    for (const [name, text, warning] of WIDER) {
      const own = box(page, name);
      const before = await own.inputValue();
      await own.fill(text);
      await expect(warnings(page)).toHaveText([later(warning)]);
      await own.fill(before);
    }
  });
}

test("switching the main switch on, not saved yet, makes the save the moment", async ({
  page,
}) => {
  await fake(page, () => ({ ...LISTS, enabled: false }));
  await box(page, "Tags it may use").fill("keep\nextra\nmore");
  await expect(warnings(page)).toHaveText([later(`${ALSO_CHANGE} more.`)]);
  await page.getByRole("switch", { name: "Allow changes" }).click();
  await expect(warnings(page).filter({ hasText: "also change" })).toHaveText([
    `${ALSO_CHANGE} more.`,
  ]);
});

test("a typed name is sent as typed, but for plain spaces and tabs around it", async ({
  page,
}) => {
  const saves = await fake(page);
  const allowed = box(page, "Tags it may use");
  for (const [at, one] of ODD.names.entries()) {
    await allowed.fill(one.line);
    await save(page).click();
    await expect(page.getByText("Saved", { exact: true })).toBeVisible();
    expect(saves[at]).toEqual({ tags: { allowed: [one.sent] } });
  }
});

for (const [field, held] of [
  ["Tags it may use", "allowed"],
  ["Protected tags", "protected"],
] as const) {
  test(`a comma under ${field} is said to make one tag, typed and saved`, async ({ page }) => {
    const note = '"reviewed, keep" counts as one tag: put one tag per line.';
    let now = LISTS;
    const saves = await fake(
      page,
      () => now,
      async (route) => {
        const saved = { ...LISTS.tags, [held]: ["reviewed, keep"] };
        now = { ...LISTS, revision: "r2", tags: saved };
        await route.fulfill({ json: now });
      },
    );
    const own = box(page, field);
    await expect(page.getByText(/counts as one tag/)).toHaveCount(0);
    await own.fill("reviewed, keep");
    await expect(page.getByText(/counts as one tag/)).toHaveText([note]);
    await expect(own).toHaveAccessibleDescription(new RegExp(note));
    // Not refused: it is saved as typed, and said still.
    await save(page).click();
    await expect(page.getByText("Saved", { exact: true })).toBeVisible();
    expect(saves).toEqual([{ tags: { [held]: ["reviewed, keep"] } }]);
    await expect(own).toHaveAccessibleDescription(new RegExp(note));
    await own.fill("reviewed\nkeep");
    await expect(page.getByText(/counts as one tag/)).toHaveCount(0);
  });
}

test("a tag is said to be protected exactly where the server would compare it so", async ({
  page,
}) => {
  await fake(page);
  for (const pair of ODD.pairs) {
    await box(page, "Tags it may use").fill(pair.allowed);
    await box(page, "Protected tags").fill(pair.protected);
    const note = `Never changed (protected): ${pair.allowed}.`;
    await expect(tags(page).getByText(note, { exact: true }), pair.allowed).toHaveCount(
      pair.same ? 1 : 0,
    );
  }
});

test("a saved name with a stored user name is warned of until it is taken out", async ({
  page,
}) => {
  await fake(page, () => ({
    ...LISTS,
    tags: { ...LISTS.tags, refused: ["extra", "keep"] },
    containers: LISTS.containers.map((one) => ({ ...one, refused: ["indexer"] })),
  }));
  const said = "May be refused, since it contains a user name MCParr stores";
  const several = "May be refused, since each contains a user name MCParr stores: keep, extra.";
  await expect(warnings(page)).toHaveText([several, `${said}: indexer.`]);
  await expect(box(page, "Tags it may use")).toHaveAccessibleDescription(
    new RegExp(several.replace(".", "\\.")),
  );
  await box(page, "Tags it may use").fill("keep");
  await expect(warnings(page)).toHaveText([`${said}: keep.`, `${said}: indexer.`]);
});

test("lists that cannot be read are said and not offered to type over", async ({ page }) => {
  await fake(page, () => ({
    ...LISTS,
    tags: { ...LISTS.tags, readable: false, allowed: [], protected: [] },
    containers: LISTS.containers.map((one) => ({ ...one, readable: false })),
  }));
  await expect(tags(page)).toContainText("so it changes no tags. See In config.yaml, above.");
  await expect(boxes(page)).toContainText("so it restarts nothing here.");
  await expect(page.locator("textarea")).toHaveCount(0);
});

// How far each element's content reaches past it, sideways.
async function cut(page: Page, selector: string): Promise<number[]> {
  return page
    .locator(selector)
    .evaluateAll((found) => found.map((one) => one.scrollWidth - one.clientWidth));
}

for (const width of [320, 1280]) {
  for (const colorScheme of ["light", "dark"] as const) {
    for (const count of [0, 1, 60]) {
      test(`${count} names are not cut off at ${width}, ${colorScheme}`, async ({ page }) => {
        const names = manyNames(count);
        await page.addInitScript(
          (kept) => window.localStorage.setItem("mcparr.theme", kept),
          colorScheme,
        );
        await page.setViewportSize({ width, height: 900 });
        await fake(page, () => ({
          ...DELEGATED,
          tags: { ...LISTS.tags, allowed: names, protected: names },
          containers: [
            {
              ...LISTS.containers[0],
              label: LONG,
              proxy: names,
              restartable: names,
              safe_to_bounce: [...names, "alone"],
              essential: names,
            },
          ],
        }));
        await expect(page.locator("textarea")).toHaveCount(5);
        const drawn = await page.locator("html").getAttribute("data-theme");
        expect(drawn === "light").toBe(colorScheme === "light");
        // Every warning there is, with every name in it.
        for (const own of await page.locator("textarea").all()) {
          const text = await own.inputValue();
          const added = [text, ...manyNames(61).slice(60), "new"].join("\n");
          await own.fill(added);
        }
        await box(page, "Protected tags").fill("");
        await box(page, `Never restart on ${LONG}`).fill("");
        await expect(page.locator(".name-list .warn").first()).toBeVisible();
        expect(await cut(page, ".name-list textarea")).toEqual([0, 0, 0, 0, 0]);
        for (const selector of [".name-list", ".name-list .warn", ".name-list .opt-state"]) {
          expect((await cut(page, selector)).filter((past) => past > 0)).toEqual([]);
        }
        expect(
          await page.evaluate(
            () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
          ),
        ).toBe(0);
      });
    }
  }
}

const ties = (page: Page) => page.getByRole("group", { name: "Media servers" });
const tie = (page: Page, server: string) =>
  box(page, `Container that runs ${server} on docker`);

test("with no media server set up nothing is said of one", async ({ page }) => {
  await fake(page);
  await expect(box(page, "May be restarted on docker")).toBeVisible();
  await expect(page.getByText("Media servers")).toHaveCount(0);
});

test("each media server has a row, and a move is sent as one change", async ({ page }) => {
  const saves = await fake(page, () => TIED);
  await expect(ties(page)).toContainText(
    "Only a container listed here is checked: it is not restarted while its server plays.",
  );
  await expect(tie(page, "Living room")).toHaveValue("player");
  await expect(tie(page, "jellyfin")).toHaveValue("films");
  await expect(ties(page)).toContainText("Disabled: not restarted.");
  await expect(ties(page)).toContainText("Tied to a missing server");

  // A container that loses its tie, and may be restarted, is warned of.
  await tie(page, "Living room").fill("");
  await expect(ties(page)).toContainText(
    "Once saved, restarted without looking for streams: player.",
  );
  await tie(page, "jellyfin").fill("films\nplayer\nghost");
  await expect(ties(page)).not.toContainText("without looking for streams");
  await expect(ties(page)).toContainText("No effect (not under May be restarted): ghost.");

  await page.getByRole("button", { name: "Clear indexer" }).click();
  await expect(ties(page)).toContainText(
    "Once saved, restarted without looking for streams: indexer.",
  );
  await save(page).click();
  await expect
    .poll(() => saves)
    .toEqual([
      {
        containers: {
          docker: {
            media_servers: { plex: [], jellyfin: ["films", "player", "ghost"], "": ["indexer"] },
          },
        },
      },
    ]);
});

test("the ties fit a narrow screen", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 800 });
  await fake(page, () => TIED);
  await expect(tie(page, "Living room")).toBeVisible();
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
    ),
  ).toBe(0);
});

// TIED with the ties of its one Docker instance as given.
type Media = (typeof TIED)["containers"][number]["media"];
const tiedWith = (revision: string, media: Media, broken: string[]) => ({
  ...TIED,
  revision,
  containers: [{ ...TIED.containers[0]!, media, media_broken: broken }],
});
// A media server whose name holds every kind of character a name may have: letters, digits,
// hyphens. The page splits a field's name on dots, which none holds.
const DEN = { name: "a1-den-2", label: "Den", enabled: true, containers: ["player"] };
const FILMS = { name: "jellyfin", label: "jellyfin", enabled: true, containers: ["films"] };
const sent = (ties: Record<string, string[]>) => ({
  containers: { docker: { media_servers: ties } },
});

// The first save is refused as made against an older file, and ``after`` is read.
async function overtaken(
  page: Page,
  before: ReturnType<typeof tiedWith>,
  after: ReturnType<typeof tiedWith>,
): Promise<unknown[]> {
  let now = before;
  let first = true;
  return fake(
    page,
    () => now,
    async (route) => {
      if (first) {
        first = false;
        now = after;
        await route.fulfill({ status: 409, json: { error: "the file changed", code: "stale" } });
        return;
      }
      await route.fulfill({ json: now });
    },
  );
}

test("a tie that breaks under the page is not cleared with one the owner cleared", async ({
  page,
}) => {
  const saves = await overtaken(
    page,
    tiedWith("r1", [DEN, FILMS], ["indexer"]),
    tiedWith("r2", [FILMS], ["indexer", "player"]),
  );
  await page.getByRole("button", { name: "Clear indexer" }).click();
  await save(page).click();
  await expect(page.getByRole("alert")).toContainText(
    "These lists changed: Tied to a missing server on docker.",
  );
  await expect(ties(page)).toContainText("Changed. Now saved: indexer, player.");
  await expect(page.getByRole("button", { name: "Clear player" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Clear indexer" })).toHaveCount(0);
  await save(page).click();
  await expect.poll(() => saves).toEqual([sent({ "": ["indexer"] }), sent({ "": ["indexer"] })]);
});

test("a cleared tie that is no longer broken is not sent", async ({ page }) => {
  const saves = await overtaken(
    page,
    tiedWith("r1", [DEN], ["films", "indexer"]),
    tiedWith("r2", [DEN, FILMS], ["indexer"]),
  );
  await page.getByRole("button", { name: "Clear films" }).click();
  await save(page).click();
  await expect(page.getByRole("alert")).toContainText("has been read again");
  await expect(page.getByText(/unsaved change/)).toHaveCount(0);
  await expect(save(page)).toBeDisabled();
  await expect(page.getByRole("button", { name: "Clear indexer" })).toBeVisible();
  expect(saves).toHaveLength(1);
});

test("a cleared tie that broke again is shown and not cleared unasked", async ({ page }) => {
  const reads = [
    tiedWith("r1", [DEN], ["films", "indexer"]),
    tiedWith("r2", [DEN, FILMS], ["indexer"]),
    tiedWith("r3", [DEN], ["films", "indexer"]),
  ];
  let now = 0;
  const saves = await fake(
    page,
    () => reads[now],
    async (route) => {
      if (now < reads.length - 1) {
        now += 1;
        await route.fulfill({ status: 409, json: { error: "the file changed", code: "stale" } });
        return;
      }
      await route.fulfill({ json: reads[now] });
    },
  );
  await page.getByRole("button", { name: "Clear films" }).click();
  await page.getByRole("button", { name: "Clear indexer" }).click();
  await save(page).click();
  await expect(ties(page)).toContainText("Changed. Now saved: indexer.");
  await save(page).click();
  await expect(ties(page)).toContainText("Changed. Now saved: films, indexer.");
  await expect(page.getByRole("button", { name: "Clear films" })).toBeVisible();
  await save(page).click();
  await expect
    .poll(() => saves)
    .toEqual([
      sent({ "": ["films", "indexer"] }),
      sent({ "": ["indexer"] }),
      sent({ "": ["indexer"] }),
    ]);
});

test("when the last broken tie goes elsewhere its block says so", async ({ page }) => {
  await overtaken(
    page,
    tiedWith("r1", [DEN], ["indexer"]),
    tiedWith("r2", [{ ...DEN, containers: ["player", "indexer"] }], []),
  );
  await tie(page, "Den").fill("player\nfilms");
  await save(page).click();
  await expect(page.getByRole("alert")).toContainText("Tied to a missing server on docker");
  await expect(ties(page)).toContainText("Tied to a missing server");
  await expect(ties(page)).toContainText("Changed. Now saved: nothing.");
});

test("a row that another save changed says what it holds now", async ({ page }) => {
  await overtaken(
    page,
    tiedWith("r1", [DEN], []),
    tiedWith("r2", [{ ...DEN, containers: ["player", "indexer"] }], []),
  );
  await tie(page, "Den").fill("player\nfilms");
  await save(page).click();
  await expect(page.getByRole("alert")).toContainText(
    "These lists changed: Container that runs Den on docker.",
  );
  await expect(tie(page, "Den")).toHaveValue("player\nfilms");
  await expect(tie(page, "Den")).toHaveAccessibleDescription(
    /Changed\. Now saved: player, indexer\./,
  );
  await expect(ties(page)).toContainText(
    "Once saved, restarted without looking for streams: indexer.",
  );
});

test("a row whose server is gone is said as dropped, and its ties as broken", async ({
  page,
}) => {
  await overtaken(
    page,
    tiedWith("r1", [DEN], []),
    tiedWith("r2", [FILMS], ["player"]),
  );
  await expect(page.getByText("Tied to a missing server")).toHaveCount(0);
  await tie(page, "Den").fill("player\nindexer");
  await save(page).click();
  const alert = page.getByRole("alert");
  await expect(alert).toContainText("These lists changed: Tied to a missing server on docker.");
  await expect(alert).toContainText(
    "What you typed was dropped, as they can't be edited here now: Container that runs Den on docker.",
  );
  await expect(ties(page)).toContainText("Changed. Now saved: player.");
  await expect(page.getByRole("button", { name: "Clear player" })).toBeVisible();
});

test("a tie is counted as unsaved on its app's row", async ({ page }) => {
  await fake(page, () => tiedWith("r1", [DEN], ["indexer"]));
  const row = page.locator("details.change-app", { has: ties(page) }).locator(":scope > summary");
  await expect(row).not.toContainText("unsaved");
  await tie(page, "Den").fill("player\nfilms");
  await expect(row).toContainText("1 unsaved");
  await page.getByRole("button", { name: "Clear indexer" }).click();
  await expect(row).toContainText("2 unsaved");
});

test("only a container that may be restarted is warned of as unchecked", async ({ page }) => {
  await fake(page, () => tiedWith("r1", [{ ...DEN, containers: ["player", "ghost"] }], []));
  await tie(page, "Den").fill("");
  await expect(ties(page)).toContainText(
    "Once saved, restarted without looking for streams: player.",
  );
  await expect(ties(page)).not.toContainText("ghost");
});

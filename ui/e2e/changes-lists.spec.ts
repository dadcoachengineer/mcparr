import type { Page, Route } from "@playwright/test";

import { LISTS, LONG, manyNames } from "./changes-fixture";
import { PASSWORD } from "./fake-api";
import { expect, test } from "./test";

// Settings, Changes: the lists of tags and containers. A default install has none, since no change
// it ships reads them; the rest is against made-up answers. What the server refuses is tested in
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
  return saves;
}

const tags = (page: Page) => page.getByRole("region", { name: "Tags" });
const boxes = (page: Page) => page.getByRole("region", { name: /^Containers to restart/ });
const box = (page: Page, name: string) => page.getByRole("textbox", { name, exact: true });
const save = (page: Page) => page.getByRole("button", { name: "Save" });

test("a default install has no list", async ({ page }) => {
  await logIn(page);
  await expect(page.getByRole("heading", { name: "All changes" })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Tags" })).toHaveCount(0);
  await expect(page.getByRole("heading", { name: /^Containers/ })).toHaveCount(0);
  await expect(page.locator("textarea")).toHaveCount(0);
});

test("the lists are shown a name a line, each saying what empty means", async ({ page }) => {
  await fake(page);
  await expect(tags(page)).toContainText("qBittorrent, Sonarr");
  await expect(box(page, "Tags MCParr may change")).toHaveValue("keep\nextra");
  await expect(box(page, "Tags MCParr may change")).toHaveAccessibleDescription(
    /Empty: MCParr changes no tag\./,
  );
  await expect(box(page, "Protected tags")).toHaveValue("pinned");
  await expect(box(page, "May be restarted on docker")).toHaveValue("player\nindexer");
  await expect(box(page, "May be restarted on docker")).toHaveAccessibleDescription(
    /Empty: MCParr restarts no container here\./,
  );
  const safe = box(page, "Safe to restart without asking you on docker");
  await expect(safe).toHaveAccessibleDescription(
    /choose The assistant under Who confirms.*MCParr does not ask you.*asked before every restart/,
  );
  await expect(box(page, "Never restart on docker")).toHaveValue("database");
  await expect(page.locator(".name-list .warn")).toHaveCount(0);
  await expect(save(page)).toBeDisabled();
});

test("what is typed stays, and only the changed lists are sent, a name once", async ({ page }) => {
  const saves = await fake(page);
  const allowed = box(page, "Tags MCParr may change");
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

const WIDER = [
  ["Tags MCParr may change", "keep\nextra\nmore", "also add or remove: more."],
  ["Protected tags", "", "no longer protected: pinned."],
  ["May be restarted on docker", "player\nindexer\nmore", "also be asked of: more."],
  ["Safe to restart without asking you on docker", "player\nindexer", "asking you: indexer."],
  ["Never restart on docker", "", "no longer set aside: database."],
] as const;

const NARROWER = [
  ["Tags MCParr may change", "keep"],
  ["Protected tags", "pinned\nmore"],
  ["May be restarted on docker", "player"],
  ["Safe to restart without asking you on docker", ""],
  ["Never restart on docker", "database\nmore"],
] as const;

test("a list that lets more happen warns while unsaved, and a narrower one does not", async ({
  page,
}) => {
  await fake(page);
  for (const [name, text, warning] of WIDER) {
    const own = box(page, name);
    const before = await own.inputValue();
    await own.fill(text);
    await expect(page.locator(".name-list .warn")).toHaveCount(1);
    await expect(page.locator(".name-list .warn")).toContainText(warning);
    await expect(own).toHaveAccessibleDescription(new RegExp(warning.replace(".", "\\.")));
    await own.fill(before);
    await expect(page.locator(".name-list .warn")).toHaveCount(0);
  }
  for (const [name, text] of NARROWER) {
    await box(page, name).fill(text);
  }
  await expect(page.getByText("5 unsaved changes")).toBeVisible();
  await expect(page.locator(".name-list .warn")).toHaveCount(0);
});

test("a name that does nothing where it stands is said under its list", async ({ page }) => {
  await fake(page);
  await box(page, "May be restarted on docker").fill("database\nfront-proxy");
  await expect(boxes(page)).toContainText("Not restarted, as also under Never restart: database.");
  await expect(boxes(page)).toContainText("as this instance's own proxy: front-proxy.");
  await expect(boxes(page)).toContainText("not under May be restarted: player.");
});

test("a refusal stands beside its list, which takes the focus", async ({ page }) => {
  const why = "writes.docker.docker.restartable: 'a b' is not a container's name";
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
  await expect(page.locator(".name-list .field-error")).toHaveText(why);
  await expect(own).toBeFocused();
  await expect(own).toHaveValue("a b");
  await expect(own).toHaveAttribute("aria-invalid", "true");
  await expect(own).toHaveAccessibleDescription(/is not a container's name/);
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
      now = { ...LISTS, revision: "r2", tags: { ...LISTS.tags, protected: ["theirs"] } };
      await route.fulfill({ status: 409, json: { error: "the file changed", code: "stale" } });
    },
  );
  await box(page, "Protected tags").fill("mine");
  await save(page).click();
  await expect(page.getByRole("alert")).toContainText("has been read again");
  await expect(box(page, "Protected tags")).toHaveValue("mine");
  await expect(page.getByText("1 unsaved change")).toBeVisible();
  // What the other save protected would be let go by this one, which is said.
  await expect(page.locator(".name-list .warn")).toContainText("no longer protected: theirs.");
});

test("lists that cannot be read are said and not offered to type over", async ({ page }) => {
  await fake(page, () => ({
    ...LISTS,
    tags: { ...LISTS.tags, readable: false, allowed: [], protected: [] },
    containers: LISTS.containers.map((one) => ({ ...one, readable: false })),
  }));
  await expect(tags(page)).toContainText("every tag is protected and MCParr changes none");
  await expect(boxes(page)).toContainText("so MCParr restarts none");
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
          ...LISTS,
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
          const added = [text, ...manyNames(61).slice(60)].join("\n");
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

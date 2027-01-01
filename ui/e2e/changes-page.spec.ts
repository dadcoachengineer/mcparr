import type { Page, Route } from "@playwright/test";

import type { ChangeInstance, ChangeSettings } from "../src/api";
import { everythingOff, instancePatch, switchedOn } from "../src/pages/changeSwitches";
import { CHANGES, LISTS, LONG, openAll } from "./changes-fixture";
import { PASSWORD } from "./fake-api";
import { expect, test } from "./test";

// Settings, Changes: the box of what is on, the time limit, "Turn everything off", a drawer for
// each app, and what a change's one switch writes. Against made-up answers; the same against the
// real server is in writes-real.spec.ts.

async function logIn(page: Page): Promise<void> {
  await page.goto("./");
  await page.getByLabel("Username").fill("admin");
  await page.getByLabel("Password", { exact: true }).fill(PASSWORD);
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page.getByRole("heading", { name: "Home" })).toBeVisible();
  await page.goto("./#/settings/changes");
}

interface Fake {
  now: unknown;
  puts: { revision: string; changes: unknown }[];
  reads: number;
}

// A server that holds ``now``; a save answers with what ``put`` leaves there.
async function fake(
  page: Page,
  first: unknown,
  put?: (state: Fake, route: Route) => Promise<void>,
): Promise<Fake> {
  const state: Fake = { now: first, puts: [], reads: 0 };
  await page.route("**/api/v1/settings/writes", async (route) => {
    if (route.request().method() === "PUT") {
      state.puts.push(route.request().postDataJSON() as Fake["puts"][number]);
      if (put !== undefined) {
        await put(state, route);
        return;
      }
    } else {
      state.reads += 1;
    }
    await route.fulfill({ json: state.now });
  });
  await logIn(page);
  return state;
}

const main = (page: Page) => page.getByRole("switch", { name: "Allow changes" });
const save = (page: Page) => page.getByRole("button", { name: "Save" });
const allOff = (page: Page) => page.getByRole("button", { name: "Turn everything off" });
const onNow = (page: Page) => page.getByRole("region", { name: "On now" }).getByRole("listitem");
const app = (page: Page, name: RegExp) => page.getByRole("group", { name });
const summary = (page: Page, name: RegExp) => app(page, name).locator(":scope > summary");

// --- what one switch writes ----------------------------------------------------------------------

type Two = readonly [boolean, boolean];
const PAIRS: readonly Two[] = [
  [false, false],
  [false, true],
  [true, false],
  [true, true],
];

function instanceWith(cls: boolean, own: Two, other: boolean): ChangeInstance {
  const action = (name: string, kind: string, on: boolean) => ({
    name,
    title: name,
    sentence: "",
    class: kind,
    asks_a_person: true,
    asks_anyway: null,
    at_once: false,
    on,
    in_force: false,
  });
  return {
    name: "app",
    label: "app",
    app: "App",
    enabled: true,
    // Another kind stands beside it, off with its own switch on: nothing here may touch it.
    classes: { local: cls, external: false },
    actions: [action("a", "local", own[0]), action("b", "local", own[1]), action("c", "external", other)],
  };
}

// config.yaml after the patch, as the server writes it, and what it then has on: a change needs
// its kind and its own switch.
function after(instance: ChangeInstance, patch: ReturnType<typeof instancePatch>): ChangeInstance {
  return {
    ...instance,
    classes: { ...instance.classes, ...patch?.classes },
    actions: instance.actions.map((one) => ({ ...one, on: patch?.actions?.[one.name] ?? one.on })),
  };
}
const onIn = (instance: ChangeInstance): boolean[] =>
  instance.actions.map((one) => switchedOn(instance, one));

test("in each combination, what is saved is what the switches showed", () => {
  let cases = 0;
  for (const cls of [false, true]) {
    for (const own of PAIRS) {
      for (const wanted of PAIRS) {
        for (const other of [false, true]) {
          const instance = instanceWith(cls, own, other);
          const shown = onIn(instance);
          expect(shown).toEqual([cls && own[0], cls && own[1], false]);
          // The switches that are not as they were shown: what the page holds as edits.
          const edits = Object.fromEntries(
            (["a", "b"] as const).flatMap((name, at) =>
              wanted[at] === shown[at] ? [] : [[name, wanted[at]!]],
            ),
          );
          const patch = instancePatch(instance, edits);
          const saved = after(instance, patch);
          const said = JSON.stringify({ cls, own, wanted, other, patch });
          expect(onIn(saved), said).toEqual([...wanted, false]);
          if (Object.keys(edits).length === 0) {
            // Nothing touched here: an unrelated save writes nothing of it.
            expect(patch, said).toBeNull();
          }
          // The other kind is left as it is.
          expect(saved.classes["external"], said).toBe(false);
          expect(saved.actions[2]?.on, said).toBe(other);
          cases += 1;
        }
      }
    }
  }
  expect(cases).toBe(64);
});

test("everything off is every switch of every instance, and nothing else", () => {
  for (const cls of [false, true]) {
    for (const own of PAIRS) {
      const instance = instanceWith(cls, own, true);
      const patch = everythingOff({ instances: [instance] } as unknown as ChangeSettings);
      expect(Object.keys(patch).filter((key) => key !== "instances")).toEqual(["enabled"]);
      expect(patch.enabled).toBe(false);
      const saved = after(instance, patch.instances?.["app"] ?? null);
      expect(Object.values(saved.classes)).not.toContain(true);
      expect(saved.actions.map((one) => one.on)).toEqual([false, false, false]);
    }
  }
});

// A change with its own switch on under a kind that is off, beside another that is off.
const LATENT = {
  ...CHANGES,
  enabled: true,
  instances: [instanceWith(false, [false, true], false)],
};

test("a change whose kind is off is shown off, and another does not bring it on", async ({
  page,
}) => {
  const state = await fake(page, LATENT);
  await openAll(page);
  const b = page.getByRole("switch", { name: "app: b" });
  await expect(b).toHaveAttribute("aria-checked", "false");
  await expect(summary(page, /^app/i)).toContainText("Off");
  // An unrelated save leaves the instance alone.
  await page.getByLabel("Previews per hour").fill("20");
  await save(page).click();
  await expect(page.getByText("Saved", { exact: true })).toBeVisible();
  expect(state.puts[0]?.changes).toEqual({ limits: { preview_per_hour: 20 } });
  await page.getByRole("switch", { name: "app: a" }).click();
  await expect(b).toHaveAttribute("aria-checked", "false");
  await expect(summary(page, /^app/i)).toContainText("1 on");
  await save(page).click();
  await expect.poll(() => state.puts.length).toBe(2);
  expect(state.puts[1]?.changes).toEqual({
    instances: { app: { classes: { local: true }, actions: { a: true, b: false } } },
  });
});

// --- the box at the top --------------------------------------------------------------------------

const ON = {
  ...LISTS,
  enabled: true,
  enabled_until: "2031-03-04T15:40:00Z",
  seconds_left: 100_000,
  offered: [
    { title: "Monitor or unmonitor a series", instances: ["sonarr"] },
    { title: "Restart a container", instances: ["docker", LONG] },
  ],
};

test("what is on is what the server offers, and when it turns off", async ({ page }) => {
  await fake(page, ON);
  await expect(onNow(page)).toHaveText([
    "Sonarr: monitor or unmonitor a series",
    "Docker: restart a container",
    `${LONG}: restart a container`,
  ]);
  // Another day than today: the day is said.
  await expect(page.getByRole("region", { name: "Changes now" })).toContainText(
    /Turns off .*2031.* at \d{1,2}:40/,
  );
});

test("today's end is said by its time alone", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-05-06T10:00:00") });
  const at = await page.evaluate(() => new Date("2026-05-06T15:40:00").toISOString());
  await fake(page, { ...ON, enabled_until: at });
  await expect(page.getByRole("region", { name: "Changes now" })).toContainText(
    /Turns off at 3:40/,
  );
});

test("turning it on offers the four times, one hour first, and sends the one chosen", async ({
  page,
}) => {
  const state = await fake(page, CHANGES);
  await expect(page.getByRole("combobox", { name: "How long" })).toHaveCount(0);
  await main(page).click();
  const how = page.getByRole("combobox", { name: "How long" });
  await expect(how.locator("option")).toHaveText([
    "For 1 hour",
    "For 4 hours",
    "For 24 hours",
    "Until I turn it off",
  ]);
  await expect(how).toHaveValue("3600");
  for (const [value, duration] of [
    ["3600", 3600],
    ["14400", 14400],
    ["86400", 86400],
    ["null", null],
  ] as const) {
    if ((await main(page).getAttribute("aria-checked")) !== "true") {
      await main(page).click();
    }
    await how.selectOption(value);
    await save(page).click();
    await expect(page.getByText("Saved", { exact: true })).toBeVisible();
    expect(state.puts.at(-1)?.changes).toEqual({ enabled: true, duration });
  }
  // Switched on and off again is no edit, and the time goes with it.
  await main(page).click();
  await how.selectOption("14400");
  await main(page).click();
  await expect(save(page)).toBeDisabled();
});

for (const until of ["2031-03-04T15:40:00Z", null]) {
  test(`while it is on a new time can be chosen, with ${until ?? "no"} limit`, async ({ page }) => {
    const state = await fake(page, {
      ...ON,
      enabled_until: until,
      seconds_left: until === null ? null : 100_000,
    });
    const again = page.getByRole("combobox", { name: "Change when it turns off" });
    await expect(again).toHaveValue("");
    await again.selectOption("14400");
    await expect(page.getByText("1 unsaved change")).toBeVisible();
    await again.selectOption("");
    await expect(save(page)).toBeDisabled();
    // "Until I turn it off" over no limit is no change.
    await again.selectOption("null");
    await expect(save(page)).toBeEnabled({ enabled: until !== null });
    await again.selectOption("86400");
    await save(page).click();
    await expect.poll(() => state.puts.length).toBe(1);
    expect(state.puts[0]?.changes).toEqual({ enabled: true, duration: 86400 });
  });
}

const ENDED = {
  ...ON,
  enabled: false,
  seconds_left: 0,
  time_limit_ended: true,
  offered: [],
};

test("at the end the page shows the switch off by itself, and keeps what was typed", async ({
  page,
}) => {
  await page.clock.install({ time: Date.now() });
  const state = await fake(page, { ...ON, seconds_left: 90 });
  await openAll(page);
  const again = page.getByRole("combobox", { name: "Change when it turns off" });
  await again.selectOption("14400");
  await page.getByLabel("Previews per hour").fill("20");
  const reads = state.reads;
  await page.clock.runFor(60_000);
  expect(state.reads).toBe(reads);
  state.now = ENDED;
  await page.clock.runFor(32_000);
  await expect(main(page)).toHaveAttribute("aria-checked", "false");
  await expect(page.getByRole("status").filter({ hasText: "time limit" })).toHaveText(
    "Turned off at its time limit.",
  );
  await expect(page.getByText("Off. No change can be made.")).toBeVisible();
  // The new time goes with the switch that is off; the number stays.
  await expect(page.getByLabel("Previews per hour")).toHaveValue("20");
  await expect(page.getByText("1 unsaved change")).toBeVisible();
  await save(page).click();
  await expect.poll(() => state.puts.length).toBe(1);
  expect(state.puts[0]?.changes).toEqual({ limits: { preview_per_hour: 20 } });
});

test("a look at the end that fails, or is early, is made again", async ({ page }) => {
  await page.clock.install({ time: Date.now() });
  let answer: "early" | "fails" | "ended" = "early";
  let asked = 0;
  await page.route("**/api/v1/settings/writes", async (route) => {
    asked += 1;
    if (answer === "fails") {
      await route.abort();
      return;
    }
    // Early: the same words again, a second still to run.
    await route.fulfill({ json: answer === "ended" ? ENDED : { ...ON, seconds_left: 0 } });
  });
  await logIn(page);
  await expect(main(page)).toHaveAttribute("aria-checked", "true");
  const first = asked;
  await page.clock.runFor(1500);
  await expect.poll(() => asked).toBe(first + 1);
  await page.clock.runFor(1500);
  await expect.poll(() => asked).toBe(first + 2);
  answer = "fails";
  await page.clock.runFor(1500);
  await expect.poll(() => asked).toBe(first + 3);
  answer = "ended";
  await page.clock.runFor(31_000);
  await expect(main(page)).toHaveAttribute("aria-checked", "false");
});

test("turning everything off saves at once, clears the switches and nothing else", async ({
  page,
}) => {
  const off = {
    ...LISTS,
    revision: "r2",
    enabled: false,
    offered: [],
    instances: LISTS.instances.map((one) => ({
      ...one,
      classes: { local: false },
      actions: one.actions.map((action) => ({ ...action, on: false })),
    })),
  };
  const state = await fake(page, ON, async (state, route) => {
    state.now = off;
    await route.fulfill({ json: off });
  });
  await openAll(page);
  // Unsaved: a switch, which goes, and a list and a number, which stay.
  await page.getByRole("switch", { name: "sonarr: Monitor or unmonitor a series" }).click();
  await page.getByRole("textbox", { name: "Protected tags" }).fill("mine");
  await page.getByLabel("Previews per hour").fill("20");
  await expect(page.getByText("3 unsaved changes")).toBeVisible();
  page.on("dialog", () => {
    throw new Error("nothing is asked");
  });
  await allOff(page).click();
  const said = page.getByRole("status").filter({ hasText: "Changes are off." });
  await expect(said).toHaveText("Changes are off. Your other edits are not saved.");
  await expect(said).toBeFocused();
  expect(state.puts).toEqual([
    {
      revision: "r1",
      changes: {
        enabled: false,
        instances: {
          sonarr: {
            classes: { local: false },
            actions: { sonarr_set_monitored: false },
          },
          docker: {
            classes: { local: false },
            actions: { docker_restart_container: false },
          },
        },
      },
    },
  ]);
  await expect(page.getByRole("textbox", { name: "Protected tags" })).toHaveValue("mine");
  await expect(page.getByLabel("Previews per hour")).toHaveValue("20");
  await expect(page.getByText("2 unsaved changes")).toBeVisible();
  await expect(allOff(page)).toBeDisabled();
});

test("everything off is written again over a save that came first", async ({ page }) => {
  const newer = { ...ON, revision: "r2", instances: [instanceWith(true, [true, true], false)] };
  const state = await fake(page, ON, async (state, route) => {
    if (state.puts.length === 1) {
      state.now = newer;
      await route.fulfill({ status: 409, json: { error: "the file changed", code: "stale" } });
      return;
    }
    await route.fulfill({ json: { ...newer, enabled: false, offered: [] } });
  });
  await allOff(page).click();
  await expect(page.getByRole("status").filter({ hasText: "Changes are off." })).toBeVisible();
  expect(state.puts[1]).toEqual({
    revision: "r2",
    changes: {
      enabled: false,
      instances: { app: { classes: { local: false }, actions: { a: false, b: false } } },
    },
  });
});

test("a refusal to turn everything off is said beside the button", async ({ page }) => {
  await fake(page, ON, async (_, route) => {
    await route.fulfill({ status: 500, json: { error: "the change could not be written" } });
  });
  await allOff(page).click();
  await expect(page.getByRole("region", { name: "Changes now" }).getByRole("alert")).toHaveText(
    "Not turned off. the change could not be written",
  );
  await expect(main(page)).toHaveAttribute("aria-checked", "true");
  await expect(onNow(page)).toHaveCount(3);
});

test("where the server still offers a change, everything is not said to be off", async ({
  page,
}) => {
  await fake(page, ON, async (_, route) => {
    await route.fulfill({ json: { ...ON, enabled: false, file_in_force: false } });
  });
  await allOff(page).click();
  await expect(
    page.getByRole("status").filter({ hasText: "the server still offers" }),
  ).toBeVisible();
  await expect(page.getByText("Changes are off.")).toHaveCount(0);
  await expect(onNow(page)).toHaveCount(3);
});

// Saved as on or off, offered or not, the server running the file or not, and what is switched
// and not saved: the box says one of two lines, or none, and never that nothing is on.
const LINES = ["Off. No change can be made.", "No change is offered."] as const;

for (const enabled of [false, true]) {
  for (const offered of [[], ON.offered, null]) {
    for (const inForce of [true, false]) {
      const what = offered === null ? "no server" : `${offered.length} offered`;
      test(`the box does not contradict the rows: on=${enabled}, ${what}, file=${inForce}`, async ({
        page,
      }) => {
        // One change on and one off.
        const instances = [instanceWith(true, [true, false], false)];
        await fake(page, { ...CHANGES, instances, enabled, offered, file_in_force: inForce });
        await expect(main(page)).toBeVisible();
        await openAll(page);
        const box = page.getByRole("region", { name: "On now" });
        const expectLine = async (line: string | null): Promise<void> => {
          for (const one of LINES) {
            const said = offered?.length === 0 && line === one;
            await expect(page.getByText(one)).toHaveCount(said ? 1 : 0);
          }
          await expect(page.getByText("Nothing is on.")).toHaveCount(0);
        };
        const saved = enabled ? LINES[1] : LINES[0];
        await expectLine(saved);
        if (offered !== null && offered.length > 0) {
          await expect(box.getByRole("listitem")).toHaveCount(3);
        }
        // A change switched off and not saved, then taken back: no line changes.
        await page.getByRole("switch", { name: "app: a" }).click();
        await expectLine(saved);
        await page.getByRole("switch", { name: "app: a" }).click();
        // One switched on and not saved. With Allow changes off its line stays true.
        await page.getByRole("switch", { name: "app: b" }).click();
        await expectLine(enabled ? null : LINES[0]);
        await page.getByRole("switch", { name: "app: b" }).click();
        // Allow changes switched and not saved.
        await main(page).click();
        await expectLine(enabled ? LINES[1] : null);
      });
    }
  }
}

// --- another save, while something here is not saved -------------------------------------------

// The file after someone else saved: another revision, lists and a number changed, and the switch
// on until another time, which shows that the page took the reading.
const THEIRS = {
  ...ON,
  revision: "r2",
  enabled_until: "2031-03-04T18:05:00Z",
  tags: { ...ON.tags, protected: ["theirs"] },
  containers: ON.containers.map((one) => ({ ...one, essential: ["their-database"] })),
  limits: ON.limits.map((one) =>
    one.key === "preview_per_hour" ? { ...one, value: 7, state: "set" } : one,
  ),
};

const EDITS: Record<string, (page: Page) => Promise<void>> = {
  "a typed list": (page) =>
    page.getByRole("textbox", { name: "Never restart on docker" }).fill("mine"),
  "the protected tags": (page) =>
    page.getByRole("textbox", { name: "Protected tags" }).fill("mine"),
  "a number": (page) => page.getByLabel("Previews per hour").fill("20"),
  "a switch": (page) =>
    page.getByRole("switch", { name: "docker: Restart a container" }).click(),
};

const comeBack = (page: Page): Promise<boolean> =>
  page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));

const refusesOld = async (state: Fake, route: Route): Promise<void> => {
  const sent = state.puts.at(-1)!.revision;
  if (sent !== (state.now as { revision: string }).revision) {
    await route.fulfill({ status: 409, json: { error: "the file changed", code: "stale" } });
    return;
  }
  await route.fulfill({ json: state.now });
};

for (const [what, edit] of Object.entries(EDITS)) {
  for (const when of ["on the timer", "on coming back"]) {
    test(`another save is not taken over ${what}, ${when}`, async ({ page }) => {
      await page.clock.install({ time: Date.now() });
      const state = await fake(page, { ...ON, seconds_left: 90 }, refusesOld);
      await openAll(page);
      await edit(page);
      state.now = THEIRS;
      if (when === "on the timer") {
        await page.clock.runFor(92_000);
      } else {
        await comeBack(page);
      }
      const top = page.getByRole("region", { name: "Changes now" });
      await expect(top).toContainText(/at \d{1,2}:05/);
      // Still the page that the edit was made on.
      await expect(page.getByLabel("Previews per hour")).not.toHaveValue("7");
      await save(page).click();
      await expect(page.getByRole("alert")).toContainText(
        "has been read again: check it, then save.",
      );
      expect(state.puts.map((put) => put.revision)).toEqual(["r1"]);
      await expect(page.getByRole("alert")).toContainText(
        "These lists changed: Protected tags; Never restart on docker.",
      );
      await expect(page.getByRole("alert")).toContainText(
        "These limits changed: Previews per hour.",
      );
      await expect(summary(page, /^docker/i)).toContainText("changed", {
        useInnerText: true,
      });
      await expect(page.locator(".advanced > summary .flag-moved")).toBeVisible();
      await expect(summary(page, /^sonarr/i).locator(".flag-moved")).toBeHidden();
      await expect(page.locator(".limit .moved")).toHaveText(
        "Changed. Now saved: 7.",
      );
    });
  }
}

test("with nothing unsaved another save is taken, and nothing typed is kept", async ({
  page,
}) => {
  const state = await fake(page, ON, refusesOld);
  await openAll(page);
  // A blank line more is no edit: kept over another save, it would come to be one.
  await page.getByRole("textbox", { name: "Protected tags" }).fill("pinned\n");
  state.now = THEIRS;
  await comeBack(page);
  await expect(page.getByRole("textbox", { name: "Protected tags" })).toHaveValue("theirs");
  await expect(page.getByLabel("Previews per hour")).toHaveValue("7");
  await expect(save(page)).toBeDisabled();
});

test("the end of the time after another save shows the switch off, and keeps the revision", async ({
  page,
}) => {
  await page.clock.install({ time: Date.now() });
  const state = await fake(page, { ...ON, seconds_left: 90 }, refusesOld);
  await openAll(page);
  await page.getByLabel("Previews per hour").fill("20");
  state.now = { ...THEIRS, enabled: false, seconds_left: 0, time_limit_ended: true, offered: [] };
  await page.clock.runFor(92_000);
  await expect(main(page)).toHaveAttribute("aria-checked", "false");
  await expect(page.getByText("Turned off at its time limit.")).toBeVisible();
  await save(page).click();
  await expect(page.getByRole("alert")).toContainText("has been read again");
  expect(state.puts.map((put) => put.revision)).toEqual(["r1"]);
});

test("a refused save that is not for an old revision still says that config.yaml changed", async ({
  page,
}) => {
  await fake(page, ON, async (state, route) => {
    state.now = THEIRS;
    await route.fulfill({ status: 500, json: { error: "the change could not be written" } });
  });
  await openAll(page);
  await page.getByLabel("Previews per hour").fill("20");
  await save(page).click();
  await expect(page.getByRole("alert")).toContainText(
    "config.yaml has changed: check the page, then save.",
  );
  await expect(page.getByRole("alert")).toContainText("limits changed: Previews per hour.");
});

test("everything off over another save says what that save changed", async ({ page }) => {
  const state = await fake(page, ON, async (state, route) => {
    if (state.puts.length === 1) {
      state.now = THEIRS;
      await route.fulfill({ status: 409, json: { error: "the file changed", code: "stale" } });
      return;
    }
    await route.fulfill({ json: { ...THEIRS, revision: "r3", enabled: false, offered: [] } });
  });
  await openAll(page);
  await page.getByRole("textbox", { name: "Protected tags" }).fill("mine");
  await allOff(page).click();
  await expect(page.getByRole("status").filter({ hasText: "Changes are off." })).toHaveText(
    "Changes are off. Your other edits are not saved. These lists changed: " +
      "Protected tags; Never restart on docker. These limits changed: " +
      "Previews per hour.",
  );
  await expect(summary(page, /^docker/i).locator(".flag-moved")).toBeVisible();
  await expect(page.locator(".advanced > summary .flag-moved")).toBeVisible();
  expect(state.puts).toHaveLength(2);
});

for (const how of ["at once", "after another save"]) {
  test(`a failed turn-everything-off keeps every unsaved switch, ${how}`, async ({ page }) => {
    const state = await fake(page, ON, async (state, route) => {
      if (how === "after another save" && state.puts.length === 1) {
        state.now = THEIRS;
        await route.fulfill({ status: 409, json: { error: "stale", code: "stale" } });
        return;
      }
      await route.fulfill({ status: 500, json: { error: "the change could not be written" } });
    });
    await openAll(page);
    const restart = page.getByRole("switch", { name: "docker: Restart a container" });
    await restart.click();
    await main(page).click();
    await allOff(page).click();
    const said = page.getByRole("region", { name: "Changes now" }).getByRole("alert");
    await expect(said).toContainText("Not turned off.");
    await expect(restart).toHaveAttribute("aria-checked", "false");
    await expect(main(page)).toHaveAttribute("aria-checked", "false");
    await expect(page.getByText("2 unsaved changes")).toBeVisible();
    if (how === "after another save") {
      // Against what the page was, not what the second try read.
      await expect(said).toContainText("lists changed: Protected tags; Never restart on docker.");
      await expect(said).toContainText("config.yaml has changed: try again.");
    }
    expect(state.puts).toHaveLength(how === "at once" ? 1 : 2);
  });
}

for (const what of ["a save", "turning everything off"]) {
  test(`no reading lands while ${what} is on its way`, async ({ page }) => {
    await page.clock.install({ time: Date.now() });
    let answer: () => void = () => {};
    const answered = new Promise<void>((done) => {
      answer = done;
    });
    const state = await fake(page, { ...ON, seconds_left: 90 }, async (_, route) => {
      await answered;
      await route.fulfill({ status: 500, json: { error: "the change could not be written" } });
    });
    await openAll(page);
    await page.getByLabel("Previews per hour").fill("20");
    await (what === "a save" ? save(page) : allOff(page)).click();
    await expect.poll(() => state.puts.length).toBe(1);
    state.now = THEIRS;
    const reads = state.reads;
    await comeBack(page);
    await page.clock.runFor(95_000);
    expect(state.reads).toBe(reads);
    answer();
    // Its own reading after the failure lands, and says what it found.
    await expect(page.getByRole("alert")).toContainText("config.yaml has changed");
  });
}

// --- everything off drops what was switched on and not saved -----------------------------------

const offOf = (now: ChangeSettings, revision: string, offered: ChangeSettings["offered"] = []) => ({
  ...now,
  revision,
  enabled: false,
  enabled_until: null,
  seconds_left: null,
  offered,
  instances: now.instances.map((one) => ({
    ...one,
    classes: Object.fromEntries(Object.keys(one.classes).map((cls) => [cls, false])),
    actions: one.actions.map((action) => ({ ...action, on: false, in_force: false })),
  })),
});

test("everything off drops a change switched on and not saved", async ({ page }) => {
  const first = { ...CHANGES, instances: [instanceWith(true, [true, false], false)] };
  await fake(page, first, async (state, route) => {
    state.now = offOf(first as unknown as ChangeSettings, "r2");
    await route.fulfill({ json: state.now });
  });
  await openAll(page);
  const b = page.getByRole("switch", { name: "app: b" });
  await b.click();
  await allOff(page).click();
  await expect(page.getByText("Changes are off.")).toBeVisible();
  await expect(b).toHaveAttribute("aria-checked", "false");
  await expect(save(page)).toBeDisabled();
});

test("everything off drops Allow changes switched on with a time", async ({ page }) => {
  const first = { ...CHANGES, instances: [instanceWith(true, [true, false], false)] };
  await fake(page, first, async (state, route) => {
    state.now = offOf(first as unknown as ChangeSettings, "r2");
    await route.fulfill({ json: state.now });
  });
  await main(page).click();
  await page.getByRole("combobox", { name: "How long" }).selectOption("14400");
  await allOff(page).click();
  await expect(page.getByText("Changes are off.")).toBeVisible();
  await expect(main(page)).toHaveAttribute("aria-checked", "false");
  await expect(save(page)).toBeDisabled();
});

// --- what is said after a failure, or when something goes ----------------------------------------

test("everything off over a save of switches alone says that something was saved", async ({
  page,
}) => {
  const newer = { ...ON, revision: "r2" };
  await fake(page, ON, async (state, route) => {
    if (state.puts.length === 1) {
      state.now = newer;
      await route.fulfill({ status: 409, json: { error: "the file changed", code: "stale" } });
      return;
    }
    await route.fulfill({ json: offOf(newer as unknown as ChangeSettings, "r3") });
  });
  await allOff(page).click();
  await expect(page.getByRole("status").filter({ hasText: "Changes are off." })).toHaveText(
    "Changes are off. config.yaml had changed too.",
  );
});

test("everything off whose answer is lost after the write says that changes are off", async ({
  page,
}) => {
  await fake(page, ON, async (state, route) => {
    state.now = offOf(ON as unknown as ChangeSettings, "r2");
    await route.fulfill({ status: 502, json: { error: "no answer" } });
  });
  await allOff(page).click();
  await expect(page.getByRole("status").filter({ hasText: "Changes are off." })).toBeVisible();
  await expect(page.getByRole("alert")).toHaveCount(0);
});

test("where neither the save nor the reading answers, everything off is not confirmed", async ({
  page,
}) => {
  let down = false;
  await fake(page, ON);
  await expect(allOff(page)).toBeEnabled();
  await page.route("**/api/v1/settings/writes", async (route) => {
    down = down || route.request().method() === "PUT";
    await (down ? route.abort() : route.fallback());
  });
  await allOff(page).click();
  await expect(page.getByRole("region", { name: "Changes now" }).getByRole("alert")).toContainText(
    "Couldn't confirm that changes are off.",
  );
});

const OVER = {
  "the limit ended": ENDED,
  "another save turned changes off": {
    ...ON,
    revision: "r2",
    enabled: false,
    enabled_until: null,
    seconds_left: null,
    offered: [],
  },
};

for (const [why, after] of Object.entries(OVER)) {
  test(`a chosen time that goes because ${why} is said`, async ({ page }) => {
    const state = await fake(page, ON);
    await page.getByRole("combobox", { name: "Change when it turns off" }).selectOption("14400");
    state.now = after;
    await comeBack(page);
    const said = page.getByText("The time you chose was dropped.");
    await expect(said).toBeVisible();
    await expect(save(page)).toBeDisabled();
    // Old news once something else is done.
    await openAll(page);
    await page.getByLabel("Previews per hour").fill("20");
    await expect(said).toHaveCount(0);
  });
}

test("a chosen time that a refused save drops is said", async ({ page }) => {
  await fake(page, ON, async (state, route) => {
    state.now = OVER["another save turned changes off"];
    await route.fulfill({ status: 409, json: { error: "the file changed", code: "stale" } });
  });
  await page.getByRole("combobox", { name: "Change when it turns off" }).selectOption("14400");
  await save(page).click();
  await expect(page.getByRole("alert")).toContainText("The time you chose was dropped.");
});

test("an end that nothing runs to is said, and can be taken away", async ({ page }) => {
  const state = await fake(page, { ...ON, seconds_left: null, offered: [] });
  const top = page.getByRole("region", { name: "Changes now" });
  await expect(top).toContainText("Time limit ");
  await expect(top).not.toContainText("Turns off");
  await page
    .getByRole("combobox", { name: "Change when it turns off" })
    .selectOption({ label: "Until I turn it off" });
  await save(page).click();
  await expect.poll(() => state.puts.length).toBe(1);
  expect(state.puts[0]?.changes).toEqual({ enabled: true, duration: null });
});

const BROKEN = {
  ...CHANGES,
  revision: null,
  error: "config.yaml is not valid YAML",
  enabled: false,
  instances: [],
  limits: [],
  offered: ON.offered,
};

test("everything off with a file that cannot be read says that it is not off", async ({ page }) => {
  await fake(page, ON, async (state, route) => {
    state.now = BROKEN;
    await route.fulfill({ status: 409, json: { error: "fix config.yaml first", code: "stale" } });
  });
  await allOff(page).click();
  await expect(page.getByRole("alert").filter({ hasText: "Not turned off." })).toHaveText(
    "Not turned off. fix config.yaml first",
  );
  await expect(onNow(page)).toHaveCount(3);
});

test("a save with a file that cannot be read names no page to check", async ({ page }) => {
  await fake(page, ON, async (state, route) => {
    state.now = BROKEN;
    await route.fulfill({ status: 409, json: { error: "fix config.yaml first", code: "stale" } });
  });
  await openAll(page);
  await page.getByLabel("Previews per hour").fill("20");
  await save(page).click();
  await expect(page.getByRole("alert").filter({ hasText: "fix config.yaml" })).toHaveText(
    "fix config.yaml first",
  );
});

// --- the reading at the end of the time, and on coming back --------------------------------------

test("behind the file and off, the page still sees changes turned on again", async ({ page }) => {
  const state = await fake(page, ON);
  await openAll(page);
  await page.getByLabel("Previews per hour").fill("20");
  state.now = OVER["another save turned changes off"];
  await comeBack(page);
  await expect(page.getByText("Off. No change can be made.")).toBeVisible();
  state.now = { ...THEIRS, revision: "r3" };
  await comeBack(page);
  await expect(main(page)).toHaveAttribute("aria-checked", "true");
  await expect(onNow(page)).toHaveCount(3);
  await expect(page.getByText("Changed elsewhere.")).toBeVisible();
  await expect(page.getByLabel("Previews per hour")).toHaveValue("20");
});

test("a reading leaves what is typed in a list as typed", async ({ page }) => {
  const state = await fake(page, ON);
  await openAll(page);
  const tags = page.getByRole("textbox", { name: "Protected tags" });
  await page.getByLabel("Previews per hour").fill("20");
  await tags.fill("pinned\n");
  const reads = state.reads;
  await comeBack(page);
  await expect.poll(() => state.reads).toBe(reads + 1);
  await page.waitForTimeout(200);
  await expect(tags).toHaveValue("pinned\n");
});

test("a file that cannot be used, read under an unsaved edit, leaves the page", async ({
  page,
}) => {
  const state = await fake(page, ON);
  await openAll(page);
  await page.getByLabel("Previews per hour").fill("20");
  state.now = {
    ...CHANGES,
    revision: null,
    error: "config.yaml cannot be read",
    enabled: false,
    instances: [],
    limits: [],
    offered: ON.offered,
  };
  await comeBack(page);
  await expect(page.getByText("Changed elsewhere.")).toBeVisible();
  await expect(main(page)).toHaveAttribute("aria-checked", "true");
  await expect(page.getByRole("region", { name: "Changes now" })).toContainText("Turns off");
  await expect(page.getByLabel("Previews per hour")).toHaveValue("20");
  await expect(page.getByRole("alert")).toHaveText("config.yaml cannot be read");
  // Readable again: the file's error goes.
  state.now = THEIRS;
  await comeBack(page);
  await expect(page.getByRole("alert")).toHaveCount(0);
});

const UNUSABLE = {
  ...CHANGES,
  revision: null,
  error: "config.yaml cannot be read",
  instances: [],
  limits: [],
};

test("behind the file with no time limit, it is read on coming back and not on a timer", async ({
  page,
}) => {
  await page.clock.install({ time: Date.now() });
  const off = { ...ON, enabled: false, enabled_until: null, seconds_left: null, offered: [] };
  // Another save turns changes off, and no limit is left to wait for.
  const state = await fake(page, ON);
  await openAll(page);
  await page.getByLabel("Previews per hour").fill("20");
  state.now = { ...off, revision: "r2" };
  await comeBack(page);
  await expect(page.getByText("Changed elsewhere.")).toBeVisible();
  const reads = state.reads;
  await page.clock.runFor(600_000);
  expect(state.reads).toBe(reads);
  await comeBack(page);
  await expect.poll(() => state.reads).toBe(reads + 1);
  await page.waitForTimeout(200);
  await page.clock.runFor(600_000);
  expect(state.reads).toBe(reads + 1);
});

test("a failed turn-everything-off with a file that cannot be used is where focus goes", async ({
  page,
}) => {
  await fake(page, ON, async (state, route) => {
    state.now = UNUSABLE;
    await route.fulfill({ status: 500, json: { error: "the change could not be written" } });
  });
  await allOff(page).click();
  await expect(page.locator(":focus")).toContainText("Not turned off.");
});

for (const [typed, questions] of [
  ["an edit", 2],
  ["no edit", 0],
] as const) {
  test(`with a file that cannot be used, ${typed} is asked about ${questions} times`, async ({
    page,
  }) => {
    await fake(page, ON, async (state, route) => {
      state.now = UNUSABLE;
      await route.fulfill({ status: 409, json: { error: "stale", code: "stale" } });
    });
    await openAll(page);
    if (typed === "an edit") {
      await page.getByLabel("Previews per hour").fill("20");
      await save(page).click();
    } else {
      // A line more in a list says nothing new.
      await page.getByRole("textbox", { name: "Protected tags" }).fill("pinned\n");
      await allOff(page).click();
    }
    await expect(page.getByText("config.yaml cannot be read").first()).toBeVisible();
    const asked: string[] = [];
    page.on("dialog", (dialog) => {
      asked.push(dialog.message());
      void dialog.dismiss();
    });
    // Before leaving, and before Refresh.
    await page.getByRole("link", { name: "Home", exact: true }).click();
    await page.evaluate(() => window.location.assign("#/settings/changes"));
    if (questions > 0) {
      await page.getByRole("button", { name: "Refresh" }).click();
    }
    await expect.poll(() => asked.length).toBe(questions);
  });
}

test("an older answer of the pause does not undo a later reading", async ({ page }) => {
  const paused = (at: number) => ({ ...ON, paused_until: at });
  let release: () => void = () => {};
  let hold = false;
  const state = await fake(page, paused(1_930_003_600));
  await expect(page.getByText(/paused after a restored backup/)).toBeVisible();
  const first = await page.getByText(/paused after a restored backup/).innerText();
  await page.route("**/api/v1/settings/writes", async (route) => {
    if (!hold) {
      await route.fallback();
      return;
    }
    hold = false;
    await new Promise<void>((done) => {
      release = done;
    });
    await route.fulfill({ json: paused(1_930_003_600) });
  });
  state.now = paused(1_930_007_200);
  hold = true;
  // Both ask at once: the pause first, whose answer is held back.
  await comeBack(page);
  const line = page.getByText(/paused after a restored backup/);
  await expect(line).not.toHaveText(first);
  const later = await line.innerText();
  release();
  await page.waitForTimeout(300);
  await expect(line).toHaveText(later);
});

test("a reading taken whole forgets what was noted as changed", async ({ page }) => {
  const state = await fake(page, ON, refusesOld);
  await openAll(page);
  const previews = page.getByLabel("Previews per hour");
  await previews.fill("20");
  state.now = THEIRS;
  await save(page).click();
  await expect(page.locator(".limit .moved")).toHaveCount(1);
  await previews.fill("7");
  await expect(save(page)).toBeDisabled();
  state.now = { ...THEIRS, revision: "r3" };
  await comeBack(page);
  await expect(page.locator(".moved")).toHaveCount(0);
});

test("behind the file, no line of the old one is said", async ({ page }) => {
  const off = offOf(ON as unknown as ChangeSettings, "r1");
  const first = {
    ...ON,
    instances: off.instances,
    offered: [],
    all_person: true,
    confirmers: [
      { name: "x", title: "X", app: "Sonarr", confirmer: "person", asks_anyway: null },
    ],
    tags: { ...ON.tags, readable: false },
    containers: ON.containers.map((one) => ({ ...one, readable: false })),
    limits: ON.limits.map((one) =>
      one.key === "preview_per_hour" ? { ...one, state: "off" } : one,
    ),
  };
  const state = await fake(page, first);
  await openAll(page);
  const said = [
    /a confirmer that cannot be read/,
    /can.t read the tag lists/,
    /can.t read the container lists/,
    /Switched off in config\.yaml: there is no limit/,
  ];
  for (const line of said) {
    await expect(page.getByText(line).first()).toBeVisible();
  }
  await page.getByLabel("Previews per day").or(page.getByLabel("Previews per hour")).first().fill("20");
  state.now = { ...first, revision: "r2", enabled: false, seconds_left: null };
  await comeBack(page);
  await expect(page.getByText("Changed elsewhere.")).toBeVisible();
  for (const line of said) {
    await expect(page.getByText(line)).toHaveCount(0);
  }
  // Nothing is on in the page's own file, and what is in the new one is not known here.
  await expect(allOff(page)).toBeEnabled();
});

test("a reading under an unsaved edit takes all that the server now says", async ({ page }) => {
  const state = await fake(page, { ...ON, tokens_allowed: 1 });
  await openAll(page);
  await page.getByLabel("Previews per hour").fill("400");
  const wide = page.locator(".limit .warn");
  await expect(wide).toHaveCount(1);
  state.now = {
    ...THEIRS,
    tokens_allowed: 0,
    problems: ["writes.made_up: not known"],
    instances: THEIRS.instances.map((one) => ({ ...one, enabled: false })),
    limits: ON.limits.map((one) =>
      one.key === "preview_per_hour" ? { ...one, in_force: 1000 } : one,
    ),
  };
  await comeBack(page);
  await expect(page.getByText(/No token may make changes yet/)).toBeVisible();
  await expect(page.getByText("writes.made_up: not known")).toBeVisible();
  await expect(summary(page, /^sonarr/i)).toContainText("disabled");
  await expect(wide).toHaveCount(0);
});

test("what was noted as changed goes once the file has changed again", async ({ page }) => {
  const state = await fake(page, ON, refusesOld);
  await openAll(page);
  await page.getByLabel("Previews per hour").fill("20");
  state.now = THEIRS;
  await save(page).click();
  await expect(page.locator(".limit .moved")).toHaveCount(1);
  state.now = { ...THEIRS, revision: "r3" };
  await comeBack(page);
  await expect(page.getByText("Changed elsewhere.")).toBeVisible();
  await expect(page.locator(".moved")).toHaveCount(0);
});

// --- every line, in each state -------------------------------------------------------------------

// Saved as it was, another save, what it left on, whether the server offers a change, and what
// reads it: the lines shown are held against what the server holds now.
const STALE_ROW = "Off in config.yaml, but the running server still offers it.";
const IDLE_ROW = "Not offered by the running server.";

function stateOf(
  revision: string,
  on: "on" | "off" | "ended",
  offers: boolean,
): ChangeSettings {
  const enabled = on === "on";
  const base = instanceWith(true, [true, false], false);
  const instance = {
    ...base,
    actions: base.actions.map((one) => ({ ...one, in_force: offers && one.name === "a" })),
  };
  return {
    ...(CHANGES as unknown as ChangeSettings),
    revision,
    enabled,
    enabled_until: on === "off" ? null : "2031-03-04T15:40:00Z",
    seconds_left: on === "off" ? null : on === "ended" ? 0 : 100_000,
    time_limit_ended: on === "ended",
    offered: offers ? [{ title: "Change a", instances: ["app"] }] : [],
    file_in_force: !(offers && !enabled),
    instances: [instance],
  };
}

for (const trigger of ["a reading", "refresh", "save", "everything off"]) {
  test(`every line holds after ${trigger}`, async ({ page }) => {
    test.setTimeout(180_000);
    await logIn(page);
    page.on("dialog", (dialog) => void dialog.accept());
    let cases = 0;
    for (const unsaved of [false, true]) {
      for (const newer of [false, true]) {
        for (const on of ["on", "off", "ended"] as const) {
          for (const offers of [false, true]) {
            // Save needs an edit. With nothing on and a limit, the page reads by itself only
            // where it was on.
            if (trigger === "save" && !unsaved) {
              continue;
            }
            if (trigger === "a reading" && !newer && on === "off") {
              continue;
            }
            const said = JSON.stringify({ trigger, unsaved, newer, on, offers });
            // Where nothing else was saved, the page began from the same file.
            const was = newer || on === "ended" ? "on" : on;
            let now = stateOf("r1", was, offers);
            let reads = 0;
            await page.unrouteAll({ behavior: "wait" });
            await page.route("**/api/v1/settings/writes", async (route) => {
              const request = route.request();
              if (request.method() !== "PUT") {
                reads += 1;
              } else {
                const sent = request.postDataJSON() as { revision: string; changes: unknown };
                if (sent.revision !== now.revision) {
                  await route.fulfill({ status: 409, json: { error: "stale", code: "stale" } });
                  return;
                }
                if (trigger === "everything off") {
                  now = offOf(now, "r9", now.offered) as ChangeSettings;
                  now.file_in_force = !offers;
                  now.instances = now.instances.map((one) => ({
                    ...one,
                    actions: one.actions.map((a) => ({
                      ...a,
                      in_force: offers && a.name === "a",
                    })),
                  }));
                }
              }
              await route.fulfill({ json: now });
            });
            await page.goto("about:blank");
            await page.goto("./#/settings/changes");
            await openAll(page);
            const previews = page.getByLabel("Previews per hour");
            if (unsaved) {
              await previews.fill("20");
            }
            now = stateOf(newer ? "r2" : "r1", on, offers);
            const before = reads;
            if (trigger === "a reading") {
              await comeBack(page);
              await expect.poll(() => reads, said).toBeGreaterThan(before);
            } else if (trigger === "refresh") {
              await page.getByRole("button", { name: "Refresh" }).click();
              await expect.poll(() => reads, said).toBeGreaterThan(before);
            } else if (trigger === "save") {
              await save(page).click();
              await (newer
                ? expect(page.getByRole("alert"), said).toContainText("read again")
                : expect(page.getByText("Saved", { exact: true }), said).toBeVisible());
            } else {
              await allOff(page).click();
              await expect(
                page.getByRole("status").filter({
                  hasText: offers ? "still offers what is listed" : "Changes are off.",
                }),
                said,
              ).toBeVisible();
            }
            // The page is behind the file only where a reading found an edit in the way.
            const behind = trigger === "a reading" && unsaved && newer;
            const top = page.getByRole("region", { name: "Changes now" });
            await expect(main(page), said).toHaveAttribute("aria-checked", String(now.enabled));
            await expect(page.getByText("Changed elsewhere."), said).toHaveCount(behind ? 1 : 0);
            if (behind) {
              await expect(top, said).toContainText("Save or refresh to see it.");
            }
            await expect(onNow(page), said).toHaveText(offers ? ["App: change a"] : []);
            await expect(page.getByText(LINES[0]), said).toHaveCount(
              !offers && !now.enabled ? 1 : 0,
            );
            await expect(page.getByText(LINES[1]), said).toHaveCount(
              !offers && now.enabled ? 1 : 0,
            );
            await expect(page.getByText("Turned off at its time limit."), said).toHaveCount(
              now.time_limit_ended ? 1 : 0,
            );
            await expect(top.getByText(/^Turns off /), said).toHaveCount(now.enabled ? 1 : 0);
            const a = now.instances[0]?.actions[0];
            const shown = (await page
              .getByRole("switch", { name: "app: a" })
              .getAttribute("aria-checked")) === "true";
            const wanted = now.enabled && shown;
            await expect(page.getByText(STALE_ROW), said).toHaveCount(
              !behind && a?.in_force === true && !wanted ? 1 : 0,
            );
            await expect(page.getByText(IDLE_ROW), said).toHaveCount(
              !behind && a?.in_force === false && wanted ? 1 : 0,
            );
            await expect(summary(page, /^app/i).locator(".app-tools"), said).toHaveText(
              behind ? "" : shown ? "1 on" : "Off",
            );
            cases += 1;
          }
        }
      }
    }
    expect(cases).toBe(trigger === "save" ? 12 : trigger === "a reading" ? 20 : 24);
  });
}

test("a mistyped number under a closed Advanced says error on its line", async ({ page }) => {
  await fake(page, ON);
  const head = page.locator(".advanced > summary");
  await head.click();
  await page.getByLabel("Previews per hour").fill("many");
  await head.click();
  await expect(head.locator(".flag-error")).toBeVisible();
});

// --- the name of an app -------------------------------------------------------------------------

test("an id that only repeats the app's name is said once", async ({ page }) => {
  const one = instanceWith(true, [true, false], false);
  const named = (name: string, label: string, application: string) => ({
    ...one,
    name,
    label,
    app: application,
  });
  await fake(page, {
    ...CHANGES,
    enabled: true,
    offered: [
      { title: "Restart a container", instances: ["qbittorrent", "tv", "Films", "sonarr"] },
    ],
    instances: [
      named("qbittorrent", "qbittorrent", "qBittorrent"),
      named("tv", "tv", "Sonarr"),
      named("radarr", "Films", "Radarr"),
      // A friendly name that is another instance's app name: its id stays in the list.
      named("sonarr", "sonarr", "Sonarr"),
      named("tv2", "Sonarr", "Sonarr"),
    ],
  });
  const names = page.locator("details.change-app .app-name");
  await expect(names).toHaveText([
    "qBittorrent",
    "tv Sonarr",
    "FilmsRadarr · radarr",
    "Sonarr",
    "SonarrSonarr · tv2",
  ]);
  await expect(onNow(page)).toHaveText([
    "qBittorrent: restart a container",
    "tv: restart a container",
    "Films: restart a container",
    "sonarr: restart a container",
  ]);
});

// --- a drawer for each app -----------------------------------------------------------------------

test("each app is a line that says what is on, and opens by keyboard", async ({ page }) => {
  await fake(page, LISTS);
  await expect(summary(page, /^sonarr/i)).toContainText("1 on");
  await expect(summary(page, /^docker/i)).toContainText("1 on");
  await expect(page.getByRole("switch", { name: "docker: Restart a container" })).toBeHidden();
  await summary(page, /^docker/i).focus();
  await page.keyboard.press("Enter");
  const restart = page.getByRole("switch", { name: "docker: Restart a container" });
  await expect(restart).toBeVisible();
  await restart.focus();
  await page.keyboard.press("Space");
  await expect(summary(page, /^docker/i)).toContainText("Off");
  await expect(summary(page, /^docker/i)).toContainText("1 unsaved");
  // Closed again, the line still says so.
  await summary(page, /^docker/i).click();
  await expect(summary(page, /^docker/i)).toContainText("1 unsaved");
});

for (const [field, name, at] of [
  ["containers.docker.essential", "Never restart on docker", /^docker/i],
  ["tags.allowed", "Tags it may use on sonarr", /^sonarr/i],
  ["tags.protected", "Protected tags", null],
] as const) {
  test(`a refused save opens where ${field} stands`, async ({ page }) => {
    await fake(page, LISTS, async (_, route) => {
      const error = `writes.${field}: refused for this test`;
      await route.fulfill({ status: 400, json: { error, field } });
    });
    const part = at === null ? page.locator("details.advanced") : app(page, at);
    const head = part.locator(":scope > summary");
    await head.click();
    const own = page.getByRole("textbox", { name, exact: true });
    await own.fill("other");
    await head.click();
    await expect(part).not.toHaveAttribute("open", "");
    await save(page).click();
    await expect(part).toHaveAttribute("open", "");
    await expect(own).toBeFocused();
    await expect(part.locator(".field-error")).toHaveText("Refused for this test");
    await expect(page.getByRole("alert")).toContainText("refused for this test");
    // Closed, the line says that an error is inside.
    await head.click();
    await expect(head.locator(".flag-error")).toBeVisible();
  });
}

test("a warning inside is said on the closed line", async ({ page }) => {
  await fake(page, {
    ...LISTS,
    containers: LISTS.containers.map((one) => ({ ...one, refused: ["indexer"] })),
  });
  await expect(summary(page, /^docker/i).locator(".flag-warning")).toBeVisible();
  await expect(summary(page, /^sonarr/i).locator(".flag-error")).toBeHidden();
});

test("with two apps that change tags, the one list is said to be the same", async ({ page }) => {
  await fake(page, {
    ...LISTS,
    instances: [...CHANGES.instances, ...LISTS.instances.slice(1)],
  });
  await openAll(page);
  const first = page.getByRole("textbox", { name: "Tags it may use on sonarr", exact: true });
  const second = page.getByRole("textbox", { name: `Tags it may use on ${LONG}` });
  await expect(second).toHaveAccessibleDescription(/Same list for every app\./);
  await first.fill("one");
  await expect(second).toHaveValue("one");
  await expect(page.getByText("1 unsaved change")).toBeVisible();
});

for (const width of [320, 390]) {
  for (const theme of ["light", "dark"] as const) {
    test(`everything open fits at ${width}, ${theme}`, async ({ page }) => {
      await page.addInitScript((kept) => window.localStorage.setItem("mcparr.theme", kept), theme);
      await page.setViewportSize({ width, height: 800 });
      await fake(page, { ...ON, tokens_allowed: 0, record_waiting: true, no_lease: true });
      await openAll(page);
      await page.getByRole("switch", { name: "docker: Restart a container" }).click();
      await page.getByRole("switch", { name: "docker: Restart a container" }).click();
      expect(
        await page.evaluate(
          () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
        ),
      ).toBe(0);
    });
  }
}

test("on a wide window who confirms stands on one line with its label", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 800 });
  await fake(page, LISTS);
  await openAll(page);
  const who = app(page, /^docker/i).locator(".change-who label");
  const label = await who.evaluate((one) => {
    const range = document.createRange();
    range.selectNodeContents(one.firstChild!);
    return range.getBoundingClientRect().toJSON() as DOMRect;
  });
  const choice = (await who.locator("select").boundingBox())!;
  expect(label.x + label.width).toBeLessThanOrEqual(choice.x);
  expect(Math.abs(label.y + label.height / 2 - (choice.y + choice.height / 2))).toBeLessThan(5);
});

test("a reading under an unsaved edit says that no token can search", async ({ page }) => {
  const state = await fake(page, { ...ON, tokens_allowed: 1 });
  await openAll(page);
  await page.getByLabel("Previews per hour").fill("400");
  state.now = { ...THEIRS, tokens_allowed: 1, search_token_missing: true };
  await comeBack(page);
  await expect(page.getByText("No token can search or approve yet.")).toBeVisible();
});

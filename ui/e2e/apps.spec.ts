import { readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";

import type { Locator, Page, Request } from "@playwright/test";
import { expect, test } from "./test";

import { type Fake, makeFake, serve, type Served } from "./apps-fixture";
import { logIn } from "./fake-api";

// Tools and Masking (#461) against the real server where a save is concerned, and against made-up
// apps where the page's own behaviour is: 23 apps, 40 apps with 120 tools, a tool that reads a
// file. One Save writes both sections of config.yaml, or neither.

const dataDir = process.env["MCPARR_E2E_DIR"] ?? "";
const CONFIG = join(dataDir, "config.yaml");

function configText(): string {
  return readFileSync(CONFIG, "utf8");
}

function drawer(page: Page, title: string): Locator {
  return page
    .locator("details.drawer")
    .filter({ has: page.locator(".app-name", { hasText: new RegExp(`^${title}$`) }) });
}

async function openDrawer(page: Page, title: string): Promise<Locator> {
  const found = drawer(page, title);
  await found.locator("summary").click();
  await expect(found).toHaveAttribute("open", "");
  return found;
}

async function real(page: Page): Promise<void> {
  await logIn(page);
  await page.goto("./#/tools");
  await expect(page.getByRole("heading", { name: "Tools and Masking" })).toBeAttached();
  await expect(drawer(page, "qBittorrent")).toBeVisible();
  await expect(page.getByRole("button", { name: "Refresh" })).toBeEnabled();
}

async function fake(page: Page, count: number): Promise<Served> {
  const served = await serve(page, makeFake(count));
  await logIn(page);
  await page.goto("./#/tools");
  await expect(page.getByRole("button", { name: "Refresh" })).toBeEnabled();
  return served;
}

async function fakeWith(page: Page, model: Fake): Promise<Served> {
  const served = await serve(page, model);
  await logIn(page);
  await page.goto("./#/tools");
  await expect(page.getByRole("button", { name: "Refresh" })).toBeEnabled();
  return served;
}

function changeRow(id: number): Record<string, unknown> {
  return {
    time: 1_700_000_000 + id,
    service_title: "qBittorrent",
    kind_title: "Addresses",
    from: "masked",
    to: "shown",
    by: "admin",
    notes: [],
  };
}

function changesSent(page: Page): Request[] {
  const sent: Request[] = [];
  page.on("request", (request) => {
    if (request.url().includes("/api/") && request.method() !== "GET") {
      sent.push(request);
    }
  });
  return sent;
}

async function noSidewaysScroll(page: Page): Promise<void> {
  const wide = await page.evaluate(
    () => document.documentElement.scrollWidth > document.documentElement.clientWidth,
  );
  expect(wide).toBe(false);
}

test.describe("saving against the real server", () => {
  let original = "";
  test.beforeEach(() => {
    original = configText();
  });
  test.afterEach(() => {
    writeFileSync(CONFIG, original);
  });

  test("one Save writes a tool switch and a masking choice, in one request", async ({ page }) => {
    await real(page);
    const sent = changesSent(page);
    const stack = await openDrawer(page, "Across apps");
    const qbit = await openDrawer(page, "qBittorrent");
    const save = page.getByRole("button", { name: "Save" });
    await expect(save).toBeDisabled();

    await stack.getByRole("switch", { name: "Offer stack_health" }).click();
    const addresses = qbit.getByRole("group", { name: "qBittorrent addresses" });
    await addresses.getByRole("radio", { name: "Shown" }).check();
    await expect(page.getByRole("status").first()).toHaveText("2 unsaved changes");
    // The closed drawer of an app with an unsaved change says so, and the warning is in the row.
    await expect(qbit.locator(".app-unsaved")).toHaveText("1 unsaved");
    await expect(qbit.locator(".app-shows")).toHaveText("shows addresses");
    await expect(qbit.getByText("Once saved, the assistant will see IP addresses")).toBeVisible();
    expect(sent).toHaveLength(0);
    expect(configText()).toBe(original);

    await save.click();
    await expect.poll(configText).toMatch(/stack_health: disabled/);
    await expect.poll(configText).toMatch(/masking:\s+services:\s+qbittorrent:\s+address: show/);
    await expect(page.getByRole("status").first()).toHaveText("Saved");
    expect(sent).toHaveLength(1);
    expect(sent[0]?.url()).toMatch(/\/api\/v1\/apps$/);
    expect(sent[0]?.postData()).not.toContain("password");
    await expect(
      qbit.getByText("More than the default: the assistant sees IP addresses and host names"),
    ).toBeVisible();

    // The log of masking changes has the row, with a time in words and the exact time beside it.
    const log = page.getByRole("region", { name: "Changes" });
    await expect(log.getByRole("row")).toHaveCount(2);
    await expect(log.getByRole("row").nth(1)).toContainText("admin, in the web interface");
    await expect(log.locator("time").first()).toHaveText(/just now|minute/);
    await expect(log.locator("time").first()).toHaveAttribute("title", /\d/);

    // Back to how it was: neither line is left in the file.
    await stack.getByRole("switch", { name: "Offer stack_health" }).click();
    await addresses.getByRole("radio", { name: "Masked" }).check();
    await save.click();
    await expect.poll(configText).not.toMatch(/stack_health|masking/);
    expect(sent).toHaveLength(2);
  });

  test("a file edited meanwhile refuses both halves and keeps the changes on the page", async ({
    page,
  }) => {
    await real(page);
    const qbit = await openDrawer(page, "qBittorrent");
    await openDrawer(page, "Across apps");
    await qbit.getByRole("group", { name: "qBittorrent addresses" }).getByLabel("Shown").check();
    await page.getByRole("switch", { name: "Offer stack_health" }).click();
    writeFileSync(CONFIG, `${original}# edited by hand\n`);
    await page.getByRole("button", { name: "Save" }).click();
    await expect(page.getByRole("alert")).toContainText(
      "config.yaml changed since this page loaded",
    );
    await expect(page.getByRole("alert")).toContainText("Nothing was saved");
    expect(configText()).toContain("# edited by hand");
    expect(configText()).not.toMatch(/masking|stack_health/);
    await expect(page.getByRole("status").first()).toHaveText("2 unsaved changes");
  });

  test("a save the server could not apply yet says so once, for both halves", async ({ page }) => {
    await real(page);
    await page.route("**/api/v1/apps", async (route) => {
      if (route.request().method() !== "PUT") {
        await route.fallback();
        return;
      }
      const response = await route.fetch();
      await route.fulfill({ response, json: { ...(await response.json()), applied: false } });
    });
    const qbit = await openDrawer(page, "qBittorrent");
    await openDrawer(page, "Across apps");
    await qbit.getByRole("group", { name: "qBittorrent addresses" }).getByLabel("Shown").check();
    await page.getByRole("switch", { name: "Offer stack_health" }).click();
    await page.getByRole("button", { name: "Save" }).click();
    await expect(page.getByText("Saved, but it was not applied right away")).toHaveCount(1);
    await expect.poll(configText).toMatch(/stack_health: disabled/);
    await expect.poll(configText).toMatch(/address: show/);
  });

  test("what config.yaml holds that cannot be read is shown, and Save settles it", async ({
    page,
  }) => {
    writeFileSync(
      CONFIG,
      `${original}masking:\n  services:\n    qbittorrent:\n      address: sho\n    nosuch:\n      address: show\n`,
    );
    await real(page);
    const problems = page.getByRole("region", { name: "In config.yaml" });
    await expect(problems).toContainText('"sho"');
    await expect(problems).toContainText("Replaced on Save");
    await expect(problems).toContainText("nosuch");
    const save = page.getByRole("button", { name: "Save" });
    await expect(save).toBeEnabled();
    await save.click();
    await expect.poll(configText).not.toContain("sho\n");
    expect(configText()).toContain("nosuch");
  });

  test("the old addresses lead to the page, the Masking one with its part in view", async ({
    page,
  }) => {
    await real(page);
    await page.goto("./#/settings/masking");
    await expect(page.getByRole("link", { name: "Tools and Masking" })).toHaveAttribute(
      "aria-current",
      "page",
    );
    await expect(page.getByRole("link", { name: /^Masking$/ })).toHaveCount(0);
    await expect(page.locator("#masking")).toBeInViewport();
    await expect(page.getByRole("region", { name: "Changes" })).toBeVisible();
    await page.goto("./#/tools");
    await expect(page.getByPlaceholder("Find an app or a tool")).toBeVisible();
  });

  test("the keyboard alone reaches a masking choice and a switch", async ({ page }) => {
    await real(page);
    const qbit = await openDrawer(page, "qBittorrent");
    const group = qbit.getByRole("group", { name: "qBittorrent addresses" });
    await group.getByRole("radio", { name: "Masked" }).focus();
    await page.keyboard.press("ArrowRight");
    await expect(group.getByRole("radio", { name: "Shown" })).toBeChecked();
    await expect(group).toHaveAccessibleDescription(/Once saved, the assistant will see/);
    const toggle = qbit.getByRole("switch", { name: "Offer qbittorrent_torrents" });
    await toggle.focus();
    await page.keyboard.press("Space");
    await expect(toggle).toHaveAttribute("aria-checked", "false");
    // A visible focus ring on the switch.
    const ring = await toggle.evaluate((element) => getComputedStyle(element).boxShadow);
    expect(ring).toContain("3px");
  });
});

test.describe("leaving with unsaved changes", () => {
  test("asks first, and a refusal keeps the page and its changes", async ({ page }) => {
    await fake(page, 23);
    await (await openDrawer(page, "Radarr")).getByRole("switch", { name: "Offer radarr_queue" }).click();
    const messages: string[] = [];
    page.on("dialog", (dialog) => {
      messages.push(dialog.message());
      void dialog.dismiss();
    });
    await page.getByRole("link", { name: "Activity" }).click();
    await expect.poll(() => messages.length).toBe(1);
    expect(messages[0]).toContain("unsaved changes");
    await expect(page.getByRole("heading", { name: "Tools and Masking" })).toBeAttached();
    await expect(page.getByRole("status").first()).toHaveText("1 unsaved change");
    await expect(page.getByRole("switch", { name: "Offer radarr_queue" })).toHaveAttribute(
      "aria-checked",
      "false",
    );
    expect(page.url()).toContain("#/tools");

    // Accepting goes on, and the old address of the Masking page is the same page: no question.
    page.removeAllListeners("dialog");
    page.on("dialog", (dialog) => void dialog.accept());
    await page.evaluate(() => {
      window.location.hash = "#/settings/masking";
    });
    await expect(page.getByRole("status").first()).toHaveText("1 unsaved change");
    await page.getByRole("link", { name: "Activity" }).click();
    await expect(page.getByRole("heading", { name: "Activity" })).toBeAttached();
  });

  test("no question without changes", async ({ page }) => {
    await fake(page, 3);
    let asked = false;
    page.on("dialog", (dialog) => {
      asked = true;
      void dialog.dismiss();
    });
    await page.getByRole("link", { name: "Activity" }).click();
    await expect(page.getByRole("heading", { name: "Activity" })).toBeAttached();
    expect(asked).toBe(false);
  });

  test("the browser is asked before the tab closes", async ({ page }) => {
    await fake(page, 3);
    await openDrawer(page, "Sonarr");
    await page.getByRole("switch", { name: "Offer sonarr_queue" }).click();
    const prevented = await page.evaluate(() => {
      const event = new Event("beforeunload", { cancelable: true });
      window.dispatchEvent(event);
      return event.defaultPrevented;
    });
    expect(prevented).toBe(true);
  });
});

test.describe("the page with made-up apps", () => {
  test("every drawer is closed, and says what its app does and shows", async ({ page }) => {
    await fake(page, 23);
    await expect(page.locator("details.drawer")).toHaveCount(24);
    await expect(page.locator("details.drawer[open]")).toHaveCount(0);
    await expect(page.getByText("23 apps", { exact: true })).toBeVisible();
    const qbit = drawer(page, "qBittorrent");
    await expect(qbit.locator(".app-tools")).toHaveText("3 of 3 tools on");
    await expect(qbit.locator(".app-shows")).toHaveText("shows addresses");
    await expect(drawer(page, "Radarr").locator(".app-shows")).toHaveText("");
    await expect(drawer(page, "qBittorrent").locator(".app-instances")).toHaveText("no instance");
    // Credentials are said once, not in every drawer.
    await expect(page.getByText("Credentials are always masked")).toHaveCount(1);
    await expect(page.getByText("Always masked", { exact: true })).toHaveCount(0);
  });

  test("apps are in alphabetical order without regard to case, Across apps last", async ({
    page,
  }) => {
    await fake(page, 23);
    const names = await page.locator(".drawer .app-name").allTextContents();
    expect(names.at(-1)).toBe("Across apps");
    const apps = names.slice(0, -1);
    expect(apps).toEqual(
      [...apps].sort((a, b) => a.localeCompare(b, "en", { sensitivity: "base" })),
    );
    expect(apps.indexOf("qbit_manage")).toBeLessThan(apps.indexOf("qBittorrent"));
  });

  test("an app with no instance is muted, and the toolbar has no gap before Save", async ({
    page,
  }) => {
    await fake(page, 23);
    const idle = drawer(page, "qBittorrent");
    const busy = drawer(page, "Radarr");
    await expect(idle).toHaveClass(/idle/);
    const colour = (box: Locator): Promise<string> =>
      box.locator(".app-name").evaluate((element) => getComputedStyle(element).color);
    expect(await colour(idle)).not.toBe(await colour(busy));
    const save = await page.getByRole("button", { name: "Save" }).boundingBox();
    const refresh = await page.getByRole("button", { name: "Refresh" }).boundingBox();
    const content = await page.locator("main.content").boundingBox();
    // Save is the first thing in the toolbar, as on the other pages.
    expect((save?.x ?? 999) - (content?.x ?? 0)).toBeLessThan(40);
    expect((refresh?.x ?? 0) - ((save?.x ?? 0) + (save?.width ?? 0))).toBeLessThan(40);
  });

  test("the explanations are open the first time and folded after that", async ({ page }) => {
    await fake(page, 3);
    const how = page.locator("details.how");
    await expect(how).toHaveAttribute("open", "");
    await expect(how.getByText("One Save writes the tools and the masking choices")).toBeVisible();
    await page.reload();
    await expect(page.getByRole("button", { name: "Refresh" })).toBeEnabled();
    await expect(how).not.toHaveAttribute("open", "");
    await how.locator("summary").click();
    await expect(how.getByText("[REDACTED-IP]")).toBeVisible();
  });

  test("the credential is not a row of any drawer, and a drawer has both parts", async ({
    page,
  }) => {
    await fake(page, 23);
    const radarr = await openDrawer(page, "Radarr");
    await expect(radarr.getByRole("heading", { name: "Tools" })).toBeVisible();
    await expect(radarr.getByRole("heading", { name: "What the assistant sees" })).toBeVisible();
    await expect(radarr.getByText("Credentials", { exact: true })).toHaveCount(0);
    await expect(radarr.getByRole("radio", { name: "Masked" })).toHaveCount(3);
    // Masked and Shown are two controls in view, not a select.
    await expect(radarr.locator("select")).toHaveCount(0);
  });

  test("Open all and Close all, and the drawers stay as they were across a visit elsewhere", async ({
    page,
  }) => {
    await fake(page, 23);
    await page.getByRole("button", { name: "Open all" }).click();
    await expect(page.locator("details.drawer[open]")).toHaveCount(24);
    await page.getByRole("button", { name: "Close all" }).click();
    await expect(page.locator("details.drawer[open]")).toHaveCount(0);
    await openDrawer(page, "Plex");
    await page.getByRole("link", { name: "Lookup" }).click();
    await expect(page.getByRole("heading", { name: "Lookup" })).toBeAttached();
    await page.getByRole("link", { name: "Tools and Masking" }).click();
    await expect(page.locator("details.drawer[open]")).toHaveCount(1);
    await expect(drawer(page, "Plex")).toHaveAttribute("open", "");
  });

  test("a search finds an app or a tool by name or description and opens what it finds", async ({
    page,
  }) => {
    await fake(page, 23);
    const search = page.getByPlaceholder("Find an app or a tool");
    await search.fill("tdarr_queue");
    await expect(page.locator("details.drawer")).toHaveCount(1);
    const tdarr = drawer(page, "Tdarr");
    await expect(tdarr).toHaveAttribute("open", "");
    await expect(tdarr.getByText("tdarr_queue")).toBeVisible();
    await expect(tdarr.getByText("tdarr_status")).toHaveCount(0);
    await expect(page.getByText("1 of 23 apps")).toBeVisible();
    // The description is searched too, and an app's name shows all its tools.
    await search.fill("as the app reports it");
    await expect(page.locator("details.drawer")).toHaveCount(24);
    await search.fill("plex");
    await expect(drawer(page, "Plex").getByText("plex_history")).toBeVisible();
    await search.fill("zzz");
    await expect(page.getByText("No app or tool matches")).toBeVisible();
    await page.getByRole("button", { name: "Clear them" }).click();
    await expect(page.locator("details.drawer")).toHaveCount(24);
    // Escape empties the field.
    await search.fill("plex");
    await search.press("Escape");
    await expect(search).toHaveValue("");
  });

  test("the filters keep apps with an instance, or apps that differ from the defaults", async ({
    page,
  }) => {
    await fake(page, 23);
    await page.locator(".filter select").selectOption("set-up");
    // 23 apps, 3 of them (every sixth) with no instance, and the place for the shared tools.
    await expect(page.locator("details.drawer")).toHaveCount(21);
    await page.locator(".filter select").selectOption("differs");
    await expect(page.locator("details.drawer")).toHaveCount(1);
    await expect(drawer(page, "qBittorrent")).toBeVisible();
  });

  test("All tools of this app moves switches only, never masking", async ({ page }) => {
    const served = await fake(page, 23);
    const radarr = await openDrawer(page, "Radarr");
    const all = radarr.getByRole("switch", { name: "All tools of Radarr" });
    await expect(all).toHaveAttribute("aria-checked", "true");
    await radarr.getByRole("group", { name: "Radarr addresses" }).getByLabel("Shown").check();
    await all.click();
    await expect(all).toHaveAttribute("aria-checked", "false");
    for (const name of ["radarr_status", "radarr_queue", "radarr_history"]) {
      await expect(radarr.getByRole("switch", { name: `Offer ${name}` })).toHaveAttribute(
        "aria-checked",
        "false",
      );
    }
    // One tool back on: the switch for all shows a mix, and a click turns them all on.
    await radarr.getByRole("switch", { name: "Offer radarr_queue" }).click();
    await expect(all).toHaveAttribute("aria-checked", "mixed");
    await expect(radarr.locator(".app-tools")).toHaveText("1 of 3 tools on");
    // Masking stayed as it was chosen: shown, and unsaved.
    await expect(radarr.getByRole("group", { name: "Radarr addresses" }).getByLabel("Shown")).toBeChecked();
    await page.getByRole("button", { name: "Save" }).click();
    await expect.poll(() => served.puts.length).toBe(1);
    const sent = served.puts[0] as { tools: { overrides: Record<string, string> }; services: unknown };
    expect(sent.tools.overrides).toEqual({
      radarr_status: "disabled",
      radarr_history: "disabled",
    });
    // The switch for all tools wrote nothing to masking beyond the one choice made by hand.
    expect(JSON.stringify(sent.services)).toContain('"radarr":{"address":"show"');
  });

  test("a masking choice alone, or a tool alone, is sent as that part only", async ({ page }) => {
    const served = await fake(page, 23);
    const sonarr = await openDrawer(page, "Sonarr");
    await sonarr.getByRole("switch", { name: "Offer sonarr_queue" }).click();
    await page.getByRole("button", { name: "Save" }).click();
    await expect.poll(() => served.puts.length).toBe(1);
    expect(Object.keys(served.puts[0] ?? {}).sort()).toEqual(["revision", "tools"]);
    await sonarr.getByRole("group", { name: "Sonarr file paths" }).getByLabel("Masked").check();
    await page.getByRole("button", { name: "Save" }).click();
    await expect.poll(() => served.puts.length).toBe(2);
    expect(Object.keys(served.puts[1] ?? {}).sort()).toEqual(["revision", "services"]);
  });

  test("New tools says what it means, and moves the tools that follow it", async ({ page }) => {
    const served = await fake(page, 3);
    await expect(page.getByText("What a tool does when you have not set it yourself")).toBeVisible();
    await page.getByRole("radio", { name: "Off" }).check();
    await expect(drawer(page, "Sonarr").locator(".app-tools")).toHaveText("0 of 3 tools on");
    await expect(page.getByRole("status").first()).toHaveText("1 unsaved change");
    await page.getByRole("button", { name: "Save" }).click();
    await expect.poll(() => served.puts.length).toBe(1);
    expect((served.puts[0] as { tools: unknown }).tools).toEqual({
      default: "disabled",
      overrides: {},
    });
  });

  test("'own setting' is gone: a tool is marked only when it keeps a setting equal to the default", async ({
    page,
  }) => {
    const model = makeFake(3);
    const radarr = model.apps.find((a) => a["kind"] === "radarr") as {
      tools: Record<string, unknown>[];
    };
    radarr.tools[0]!["override"] = "disabled";
    radarr.tools[0]!["enabled"] = false;
    radarr.tools[1]!["override"] = "enabled";
    await serve(page, model);
    await logIn(page);
    await page.goto("./#/tools");
    await openDrawer(page, "Radarr");
    await expect(drawer(page, "Radarr").getByText("own setting")).toHaveCount(0);
    await expect(page.getByText("kept as set")).toHaveCount(1);
    await expect(page.getByRole("switch", { name: "Offer radarr_status" })).toHaveAttribute(
      "aria-checked",
      "false",
    );
  });

  test("a tool that reads a file says so, and the others list their requests", async ({ page }) => {
    await fake(page, 23);
    const kometa = await openDrawer(page, "Kometa");
    await expect(kometa.getByText("reads a file")).toHaveCount(1);
    await expect(page.getByText("0 requests")).toHaveCount(0);
    await expect(kometa.getByRole("button", { name: "1 request" })).toHaveCount(2);
    await kometa.getByRole("button", { name: "1 request" }).first().click();
    const row = kometa.locator("table.requests").getByRole("row", { name: /\/api\/v1\/kometa_queue/ });
    await expect(row).toContainText("GET");
    await expect(row).toContainText("page=…");
  });

  test("stack_find and stack_health have a place, with the sentence that they never show more than the defaults", async ({
    page,
  }) => {
    await fake(page, 23);
    const shared = await openDrawer(page, "Across apps");
    await expect(shared.getByText("never show more than the defaults")).toBeVisible();
    await expect(shared.getByText("also hidden where that app's setting hides them")).toBeVisible();
    await expect(shared.getByRole("switch", { name: "Offer stack_find" })).toBeVisible();
    await expect(shared.getByRole("switch", { name: "Offer stack_health" })).toBeVisible();
    await expect(shared.getByRole("heading", { name: "What the assistant sees" })).toHaveCount(0);
  });

  test("40 apps with 120 tools draw and open quickly", async ({ page }) => {
    const started = Date.now();
    await fake(page, 40);
    await expect(page.locator("details.drawer")).toHaveCount(41);
    expect(Date.now() - started).toBeLessThan(5000);
    const open = Date.now();
    await page.getByRole("button", { name: "Open all" }).click();
    await expect(page.locator("details.drawer[open]")).toHaveCount(41);
    expect(Date.now() - open).toBeLessThan(1500);
    const toggled = Date.now();
    await page.getByRole("switch", { name: "Offer sonarr_queue" }).click();
    await expect(page.getByRole("status").first()).toHaveText("1 unsaved change");
    expect(Date.now() - toggled).toBeLessThan(1000);
  });

  test("on a phone-width screen nothing scrolls sideways, closed or open", async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await fake(page, 23);
    await noSidewaysScroll(page);
    const qbit = await openDrawer(page, "qBittorrent");
    await qbit.getByRole("button", { name: "1 request" }).first().click();
    await qbit.getByRole("group", { name: "qBittorrent file paths" }).getByLabel("Masked").check();
    await expect(page.getByText("unsaved").first()).toBeVisible();
    await noSidewaysScroll(page);
    await page.getByRole("button", { name: "Open all" }).click();
    await noSidewaysScroll(page);
  });

  test("the sentence that points to the masking below is only where there is one (#463)", async ({
    page,
  }) => {
    await fake(page, 23);
    const sonarr = await openDrawer(page, "Sonarr");
    await expect(sonarr.getByText("shows to the assistant is set below")).toHaveCount(1);
    await expect(sonarr.getByRole("region", { name: "Sonarr masking" })).toBeVisible();
    const across = await openDrawer(page, "Across apps");
    await expect(across.getByRole("region", { name: /masking/ })).toHaveCount(0);
    await expect(across.getByText("shows to the assistant is set below")).toHaveCount(0);
    // Its own hint is a readable line, not as wide as the window.
    await page.setViewportSize({ width: 1920, height: 1080 });
    const hint = across.getByText("These tools read several apps at once");
    const [wide, ch] = await hint.evaluate((element) => {
      const probe = document.createElement("span");
      probe.style.cssText = "position:absolute;visibility:hidden;width:1ch";
      element.appendChild(probe);
      const one = probe.getBoundingClientRect().width;
      probe.remove();
      return [element.getBoundingClientRect().width, one];
    });
    expect(wide / (ch ?? 1)).toBeLessThanOrEqual(81);
  });

  test("a request lists the app by its proper name (#463)", async ({ page }) => {
    await fake(page, 23);
    const sonarr = await openDrawer(page, "Sonarr");
    await sonarr.getByRole("button", { name: /^1 request$/ }).first().click();
    await expect(sonarr.locator("table.requests tbody td").first()).toHaveText("Sonarr");
  });

  test("switches for tools MCParr does not have are removed after a confirmation", async ({
    page,
  }) => {
    // #23: such a switch refused the whole config, and the page could not fix it. The broken
    // config.yaml is played by the browser; the server's own checks are tested in Python.
    const sent: unknown[] = [];
    let fixed = false;
    const model = makeFake(3);
    await page.route("**/api/v1/apps", async (route) => {
      await route.fulfill({
        json: fixed
          ? { ...model, tools: undefined }
          : {
              revision: null,
              error: "fix config.yaml first: config.yaml: tools.overrides names unknown tools",
              unknown_overrides: ["gone_tool", "old_tool"],
              config_revision: "rev-1",
              apps: [],
              shared: [],
              problems: [],
            },
      });
    });
    await page.route("**/api/v1/tools/drop-unknown", async (route) => {
      sent.push(route.request().postDataJSON());
      fixed = true;
      await route.fulfill({ json: { applied: false } });
    });
    await logIn(page);
    await page.goto("./#/tools");
    const card = page.getByRole("region", { name: "Unknown tools" });
    await expect(card).toContainText("gone_tool, old_tool");
    // #225: while config.yaml is refused its default is not known, so none is chosen.
    await expect(page.getByRole("radio", { name: "On" })).not.toBeChecked();
    await expect(page.getByRole("radio", { name: "On" })).toBeDisabled();
    const remove = card.getByRole("button", { name: "Remove the unknown tools' switches" });
    await remove.click();
    await card.getByRole("button", { name: "Keep them" }).click();
    expect(sent).toEqual([]);
    await remove.click();
    await card.getByRole("button", { name: "Yes, remove" }).click();
    await expect(card).toBeHidden();
    await expect(drawer(page, "Sonarr")).toBeVisible();
    // #530: removed from config.yaml, not yet in force: the shell says so.
    await expect(page.getByText("Saved, but it was not applied right away")).toHaveCount(1);
    expect(sent).toEqual([{ revision: "rev-1", names: ["gone_tool", "old_tool"] }]);
  });

  test("the button for older changes keeps the focus, and is off while they load", async ({
    page,
  }) => {
    const row = (id: number): Record<string, unknown> => ({
      time: 1_700_000_000 + id,
      service_title: "qBittorrent",
      kind_title: "Addresses",
      from: "masked",
      to: "shown",
      by: "admin",
      notes: [],
    });
    const asked: string[] = [];
    await page.route(/masking\/changes\?/, async (route) => {
      const before = new URL(route.request().url()).searchParams.get("before");
      const top = before === null ? 300 : Number(before) - 1;
      const count = before === null ? 10 : 100;
      if (before !== null) {
        asked.push(before);
        await new Promise((resolve) => setTimeout(resolve, 400));
      }
      await route.fulfill({
        json: {
          changes: Array.from({ length: count }, (_, at) => row(top - at)),
          total: 300,
          next_before: top - count + 1,
        },
      });
    });
    await fake(page, 3);
    const more = page.getByRole("button", { name: /^Show older changes/ });
    await expect(more).toHaveText("Show older changes (290)");
    // The newest 10 at first: a header row and ten.
    await expect(page.getByRole("region", { name: "Changes" }).getByRole("row")).toHaveCount(11);
    await more.focus();
    await page.keyboard.press("Enter");
    await expect(more).toHaveAttribute("aria-disabled", "true");
    await expect(page.getByRole("button", { name: "Refresh" })).toBeDisabled();
    await expect(more).toHaveText("Show older changes (190)");
    await expect(more).toBeFocused();
    expect(asked).toEqual(["291"]);
  });
});

test.describe("one thing at a time", () => {
  test("while a save runs nothing can be changed, and a second Save sends nothing", async ({
    page,
  }) => {
    const served = await fake(page, 3);
    let release: () => void = () => undefined;
    served.hold = new Promise<void>((resolve) => {
      release = resolve;
    });
    const sonarr = await openDrawer(page, "Sonarr");
    await sonarr.getByRole("switch", { name: "Offer sonarr_queue" }).click();
    const save = page.getByRole("button", { name: "Save" });
    await save.click();
    await expect.poll(() => served.puts.length).toBe(1);
    await expect(save).toBeDisabled();
    await expect(sonarr.getByRole("switch", { name: "Offer sonarr_status" })).toBeDisabled();
    await expect(sonarr.getByRole("switch", { name: "All tools of Sonarr" })).toBeDisabled();
    await expect(
      sonarr.getByRole("group", { name: "Sonarr addresses" }).getByRole("radio").first(),
    ).toBeDisabled();
    await expect(page.getByRole("radio", { name: "Off" })).toBeDisabled();
    await expect(page.getByRole("searchbox")).toBeEnabled();
    // A Refresh's answer could otherwise land before the save's, or after it (#29).
    await expect(page.getByRole("button", { name: "Refresh" })).toBeDisabled();
    await page.keyboard.press("Enter");
    await page.waitForTimeout(300);
    expect(served.puts).toHaveLength(1);
    release();
    await expect(page.getByRole("button", { name: "Refresh" })).toBeEnabled();
    await expect(sonarr.getByRole("switch", { name: "Offer sonarr_status" })).toBeEnabled();
    expect(served.puts).toHaveLength(1);
  });

  test("older changes asked for right after a save stay, with the newest one", async ({ page }) => {
    let top = 300;
    await page.route(/masking\/changes\?/, async (route) => {
      const before = new URL(route.request().url()).searchParams.get("before");
      const first = before === null;
      if (first && top === 301) {
        await new Promise((resolve) => setTimeout(resolve, 700));
      }
      const start = first ? top : Number(before) - 1;
      const count = first ? 10 : 100;
      if (!first) {
        await new Promise((resolve) => setTimeout(resolve, 100));
      }
      await route.fulfill({
        json: {
          changes: Array.from({ length: count }, (_, at) => changeRow(start - at)),
          total: top,
          next_before: start - count + 1,
        },
      });
    });
    const served = await fake(page, 3);
    const sonarr = await openDrawer(page, "Sonarr");
    await sonarr.getByRole("switch", { name: "Offer sonarr_queue" }).click();
    top = 301;
    await page.getByRole("button", { name: "Save" }).click();
    await expect.poll(() => served.puts.length).toBe(1);
    // The list that follows the save comes late. The button is off meanwhile, and a press that
    // gets through anyway does nothing.
    const more = page.getByRole("button", { name: /^Show older changes/ });
    await expect(more).toHaveAttribute("aria-disabled", "true");
    await more.dispatchEvent("click");
    await expect(more).toHaveAttribute("aria-disabled", "false");
    await more.click();
    const log = page.getByRole("region", { name: "Changes" });
    await expect(log.getByRole("row")).toHaveCount(111);
    await page.waitForTimeout(900);
    await expect(log.getByRole("row")).toHaveCount(111);
    await expect(log.locator("time").first()).toHaveAttribute(
      "datetime",
      new Date((1_700_000_000 + 301) * 1000).toISOString(),
    );
  });

  test("the button for older changes is off while Refresh waits for the list of changes", async ({
    page,
  }) => {
    let release: () => void = () => undefined;
    let hold: Promise<void> | null = null;
    await page.route(/masking\/changes\?/, async (route) => {
      if (hold !== null) {
        await hold;
      }
      await route.fulfill({
        json: {
          changes: Array.from({ length: 10 }, (_, at) => changeRow(300 - at)),
          total: 300,
          next_before: 291,
        },
      });
    });
    await fake(page, 3);
    const more = page.getByRole("button", { name: /^Show older changes/ });
    await expect(more).toHaveText("Show older changes (290)");
    await expect(more).toHaveAttribute("aria-disabled", "false");
    hold = new Promise<void>((resolve) => {
      release = resolve;
    });
    await page.getByRole("button", { name: "Refresh" }).click();
    await expect(page.getByRole("button", { name: "Refresh" })).toBeDisabled();
    await expect(more).toHaveAttribute("aria-disabled", "true");
    await page.waitForTimeout(300);
    await expect(more).toHaveAttribute("aria-disabled", "true");
    release();
    await expect(more).toHaveAttribute("aria-disabled", "false");
    await expect(page.getByRole("button", { name: "Refresh" })).toBeEnabled();
  });
});

test.describe("a tool's setting against the defaults", () => {
  function sonarrTools(model: Fake): Record<string, unknown>[] {
    const found = model.apps.find((a) => a["kind"] === "sonarr") as {
      tools: Record<string, unknown>[];
    };
    return found.tools;
  }
  const on = (page: Page, name: string): Locator =>
    page.getByRole("switch", { name: `Offer ${name}` });

  test("a tool's own setting is kept when the default moves", async ({ page }) => {
    const model = makeFake(3);
    const tools = sonarrTools(model);
    tools[0]!["override"] = "disabled";
    tools[0]!["enabled"] = false;
    tools[1]!["override"] = "enabled";
    const served = await fakeWith(page, model);
    await openDrawer(page, "Sonarr");
    await expect(on(page, "sonarr_status")).toHaveAttribute("aria-checked", "false");

    await page.getByRole("radio", { name: "Off" }).check();
    await expect(on(page, "sonarr_history")).toHaveAttribute("aria-checked", "false");
    await expect(on(page, "sonarr_queue")).toHaveAttribute("aria-checked", "true");
    await page.getByRole("radio", { name: "On" }).check();
    await expect(on(page, "sonarr_status")).toHaveAttribute("aria-checked", "false");
    await expect(on(page, "sonarr_history")).toHaveAttribute("aria-checked", "true");
    await expect(page.getByRole("button", { name: "Save" })).toBeDisabled();

    await page.getByRole("radio", { name: "Off" }).check();
    await page.getByRole("button", { name: "Save" }).click();
    await expect.poll(() => served.puts.length).toBe(1);
    expect((served.puts[0] as { tools: unknown }).tools).toEqual({
      default: "disabled",
      overrides: { sonarr_status: "disabled", sonarr_queue: "enabled" },
    });
  });

  test("a flip the default then matches leaves nothing to save", async ({ page }) => {
    // #29: the tool showed what was saved, yet Save was enabled, to store a setting equal to the
    // default.
    const served = await fake(page, 3);
    await openDrawer(page, "Sonarr");
    const save = page.getByRole("button", { name: "Save" });
    const follower = on(page, "sonarr_history");

    await page.getByRole("radio", { name: "Off" }).check();
    await follower.click();
    await page.getByRole("radio", { name: "On" }).check();
    await expect(follower).toHaveAttribute("aria-checked", "true");
    await expect(save).toBeDisabled();
    await expect(page.getByRole("status").first()).toHaveText("");

    // The flip is still there if the default moves away again.
    await page.getByRole("radio", { name: "Off" }).check();
    await expect(follower).toHaveAttribute("aria-checked", "true");
    await save.click();
    await expect.poll(() => served.puts.length).toBe(1);
    expect((served.puts[0] as { tools: unknown }).tools).toEqual({
      default: "disabled",
      overrides: { sonarr_history: "enabled" },
    });
  });

  test("each tool's requests are listed with the credential, the body and the pinned arrays", async ({
    page,
  }) => {
    const model = makeFake(3);
    const first = sonarrTools(model)[0]!;
    first["requests"] = [
      {
        kind: "sonarr",
        name: "table",
        method: "POST",
        path: "/api/v2/table",
        fixed_query: { includeUnknown: "false" },
        free_query: ["page"],
        auth_query: ["apikey"],
        body: "json",
        fixed_body: { "data.mode": "getAll" },
        free_body: ["data.start"],
        empty_arrays: ["data.filters"],
        fixed_arrays: { "data.sorts": [{ id: "date", desc: true }] },
        json_body: null,
        auth_body: [],
      },
    ];
    await fakeWith(page, model);
    const sonarr = await openDrawer(page, "Sonarr");
    await sonarr.getByRole("button", { name: "1 request" }).first().click();
    const row = sonarr.locator("table.requests").getByRole("row", { name: /\/api\/v2\/table/ });
    await expect(row).toContainText("POST");
    await expect(row).toContainText('includeUnknown="false"');
    await expect(row).toContainText("apikey=(credential)");
    await expect(row).toContainText('data.mode="getAll"');
    await expect(row).toContainText("data.start=…");
    await expect(row).toContainText('data.sorts=[{"id":"date","desc":true}]');
    await expect(row).toContainText("data.filters=[]");
  });

  test("a pinned JSON-RPC body and a credential in a form body are listed as they are held", async ({
    page,
  }) => {
    const model = makeFake(3);
    const first = sonarrTools(model)[0]!;
    const base = {
      kind: "sonarr",
      method: "POST",
      free_query: [],
      auth_query: [],
      fixed_query: {},
      fixed_body: {},
      free_body: [],
      empty_arrays: [],
      fixed_arrays: {},
      json_body: null,
      auth_body: [],
    };
    first["requests"] = [
      {
        ...base,
        name: "log",
        path: "/jsonrpc",
        body: "json",
        json_body: {
          method: "log",
          params: [
            0,
            { free: "count", type: "integer", minimum: 1, maximum: 500 },
            { free: "path", type: "string", pattern: "[a-z/]+", max_length: 64 },
          ],
        },
      },
      {
        ...base,
        name: "history",
        path: "/api",
        body: "form",
        fixed_body: { mode: "history" },
        free_body: ["limit"],
        auth_body: ["apikey"],
      },
    ];
    await fakeWith(page, model);
    const sonarr = await openDrawer(page, "Sonarr");
    await sonarr.getByRole("button", { name: "2 requests" }).first().click();
    const pinned = sonarr.locator("table.requests").getByRole("row", { name: /\/jsonrpc/ });
    await expect(pinned).toContainText(
      'JSON: {"method":"log","params":[0,{"free":"count","type":"integer","minimum":1,"maximum":500},' +
        '{"free":"path","type":"string","pattern":"[a-z/]+","max_length":64}]}',
    );
    const keyed = sonarr.locator("table.requests").getByRole("row", { name: /form: mode/ });
    await expect(keyed).toContainText('form: mode="history", limit=…, apikey=(credential)');
  });
});

test.describe("what the real server keeps", () => {
  let original = "";
  test.beforeEach(() => {
    original = configText();
  });
  test.afterEach(() => {
    writeFileSync(CONFIG, original);
  });

  test("a tool switch is saved to config.yaml and survives a reload", async ({ page }) => {
    await real(page);
    const stack = await openDrawer(page, "Across apps");
    await stack.getByRole("switch", { name: "Offer stack_health" }).click();
    await page.getByRole("button", { name: "Save" }).click();
    await expect.poll(configText).toMatch(/stack_health: disabled/);
    await page.reload();
    const again = await openDrawer(page, "Across apps");
    await expect(again.getByRole("switch", { name: "Offer stack_health" })).toHaveAttribute(
      "aria-checked",
      "false",
    );
  });
});

test.describe("what differs from the defaults", () => {
  test("a stored setting equal to the default does not count, and a hidden kind is said", async ({
    page,
  }) => {
    const model = makeFake(6);
    const apps = model.apps as { kind: string; tools: Record<string, unknown>[]; values: Record<string, unknown>[] }[];
    // Sonarr keeps a setting of its own that equals New tools: no difference.
    apps.find((a) => a.kind === "sonarr")!.tools[0]!["override"] = "enabled";
    // Bazarr hides file paths, which are shown at first: a choice the owner made.
    const bazarr = apps.find((a) => a.kind === "bazarr")!;
    bazarr.values.find((v) => v["kind"] === "file_path")!["current"] = "mask";
    await fakeWith(page, model);
    await expect(drawer(page, "Bazarr").locator(".app-shows")).toHaveText("hides file paths");
    await expect(drawer(page, "Sonarr").locator(".app-shows")).toHaveText("");
    await page.locator(".filter select").selectOption("differs");
    await expect(page.locator("details.drawer .app-name")).toHaveText(["Bazarr", "qBittorrent"]);
    await expect(
      page.locator(".filter select option[value=differs]"),
    ).toHaveText("Apps that differ from the defaults (2)");
  });
});

test.describe("leaving, signing out and the history", () => {
  test("logging out asks first when changes are not saved", async ({ page }) => {
    await fake(page, 3);
    await (await openDrawer(page, "Sonarr"))
      .getByRole("switch", { name: "Offer sonarr_queue" })
      .click();
    const answers: boolean[] = [true];
    const messages: string[] = [];
    page.on("dialog", (dialog) => {
      messages.push(dialog.message());
      void (answers.shift() === false ? dialog.dismiss() : dialog.accept());
    });
    answers.unshift(false);
    await page.getByRole("button", { name: "Log out" }).click();
    await expect.poll(() => messages.length).toBe(1);
    expect(messages[0]).toContain("unsaved changes");
    await expect(page.getByRole("status").first()).toHaveText("1 unsaved change");
    await page.getByRole("button", { name: "Log out" }).click();
    await expect(page.getByText("Log in to continue")).toBeVisible();
    expect(messages).toHaveLength(2);
  });

  test("an ended session says on the login page that unsaved changes were dropped", async ({
    page,
  }) => {
    await fake(page, 3);
    await page.route(/\/api\/v1\/apps$/, async (route) => {
      if (route.request().method() === "PUT") {
        await route.fulfill({ status: 401, json: { error: "not signed in" } });
      } else {
        await route.fallback();
      }
    });
    await (await openDrawer(page, "Sonarr"))
      .getByRole("switch", { name: "Offer sonarr_queue" })
      .click();
    await page.getByRole("button", { name: "Save" }).click();
    await expect(page.getByText("Log in to continue")).toBeVisible();
    await expect(page.getByRole("status")).toContainText("changes you had not saved were dropped");
  });

  test("a session that ends with nothing unsaved gives no such note", async ({ page }) => {
    await fake(page, 3);
    await page.route(/\/api\/v1\/apps$/, (route) =>
      route.fulfill({ status: 401, json: { error: "not signed in" } }),
    );
    await page.getByRole("button", { name: "Refresh" }).click();
    await expect(page.getByText("Log in to continue")).toBeVisible();
    await expect(page.getByText("were dropped")).toHaveCount(0);
  });

  test("after a refusal Back leads where it led before: a link, and Back itself", async ({
    page,
  }) => {
    await fake(page, 3);
    await page.goto("./#/lookup");
    await page.goto("./#/tools");
    await expect(page.getByRole("button", { name: "Refresh" })).toBeEnabled();
    await (await openDrawer(page, "Sonarr"))
      .getByRole("switch", { name: "Offer sonarr_queue" })
      .click();
    let accept = false;
    page.on("dialog", (dialog) => void (accept ? dialog.accept() : dialog.dismiss()));

    // A link, refused: no entry is added.
    await page.getByRole("link", { name: "Activity" }).click();
    await expect(page.getByRole("status").first()).toHaveText("1 unsaved change");
    expect(page.url()).toMatch(/#\/tools$/);
    const before = await page.evaluate(() => window.history.length);

    // Back, refused: the page stays, and its entry for Lookup is not overwritten.
    await page.goBack();
    await expect(page.getByRole("status").first()).toHaveText("1 unsaved change");
    expect(page.url()).toMatch(/#\/tools$/);
    expect(await page.evaluate(() => window.history.length)).toBe(before);

    // Back, accepted: Lookup, as it was before.
    accept = true;
    await page.goBack();
    await expect(page.getByRole("heading", { name: "Lookup" })).toBeAttached();
    expect(page.url()).toMatch(/#\/lookup$/);
  });
});

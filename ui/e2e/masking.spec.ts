import { readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";

import { expect, type Page, type Request, test } from "@playwright/test";

import { logIn } from "./fake-api";

// Settings, Masking against the real server: a change applies at Save with no password, no dialog
// and no checkbox, and a warning stands beside a setting that shows more than its default before
// it is saved.

const dataDir = process.env["MCPARR_E2E_DIR"] ?? "";
const CONFIG = join(dataDir, "config.yaml");

function configText(): string {
  return readFileSync(CONFIG, "utf8");
}

async function masking(page: Page): Promise<void> {
  await logIn(page);
  await page.getByRole("navigation", { name: "Sections" }).getByRole("link", { name: "Masking" }).click();
  await expect(page.getByRole("heading", { name: "Masking" })).toBeVisible();
  await expect(page.getByLabel("qBittorrent addresses")).toBeVisible();
  await loaded(page);
}

// The page does one thing at a time: Save and Refresh are off until its list of changes is there.
async function loaded(page: Page): Promise<void> {
  await expect(page.getByRole("button", { name: "Refresh" })).toBeEnabled();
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

test.describe("masking", () => {
  let original = "";
  test.beforeEach(() => {
    original = configText();
  });
  test.afterEach(() => {
    writeFileSync(CONFIG, original);
  });

  test("a widening warns before Save, asks for nothing, and Save writes the file", async ({
    page,
  }) => {
    await masking(page);
    const sent = changesSent(page);
    await expect(page.getByRole("dialog")).toHaveCount(0);
    await expect(page.locator("input[type=password], input[type=checkbox]")).toHaveCount(0);
    await expect(page.getByText("Always masked").first()).toBeVisible();
    await expect(page.getByText(/always hide passwords, addresses, email addresses/)).toBeVisible();
    // Every service follows its settings now, so no service waits for them: the sentence that
    // lists such services is not there.
    await expect(page.getByText("always use the default masking")).toHaveCount(0);
    // The credential row has no control: its row holds no select, button or input.
    const credentials = page.getByRole("row", { name: /^Credentials/ }).first();
    await expect(credentials.locator("select, button, input")).toHaveCount(0);
    await expect(page.getByText("Never shown").first()).toBeVisible();

    const select = page.getByLabel("qBittorrent addresses");
    await expect(select).toHaveValue("mask");
    await expect(page.getByText("Once saved, the assistant will see")).toHaveCount(0);
    const save = page.getByRole("button", { name: "Save" });
    await expect(save).toBeDisabled();

    // From the keyboard: focus the select and type the first letter of Shown.
    await select.focus();
    await page.keyboard.press("s");
    await expect(select).toHaveValue("show");
    const warning = page.getByText(
      "Once saved, the assistant will see IP addresses and host names",
    );
    await expect(warning).toBeVisible();
    await expect(warning).toContainText("can't be taken back");
    await expect(warning).toContainText("text other people wrote");
    await expect(select).toHaveAccessibleDescription(/Once saved, the assistant will see/);
    // The warning is in the row of the setting, and nothing was sent yet.
    await expect(page.getByRole("row").filter({ has: select })).toContainText("Once saved");
    expect(sent).toHaveLength(0);
    expect(configText()).toBe(original);

    await expect(save).toBeEnabled();
    await save.focus();
    await page.keyboard.press("Enter");
    await expect.poll(configText).toMatch(/masking:\s+services:\s+qbittorrent:\s+address: show/);
    await expect(page.getByText("Once saved, the assistant will see")).toHaveCount(0);
    await expect(page.getByText("changed", { exact: true })).toBeVisible();
    await expect(page.getByText("shows addresses")).toBeVisible();
    // The row says it shows more than the default, also after a reload, in one short line.
    const reminder = page.getByText(
      "More than the default: the assistant sees IP addresses and host names from qBittorrent.",
    );
    await expect(reminder).toBeVisible();
    await page.getByRole("button", { name: "Refresh" }).click();
    await loaded(page);
    await expect(reminder).toBeVisible();
    await expect(page.getByText("More than the default")).toHaveCount(1);
    expect(sent).toHaveLength(1);
    expect(sent[0]?.postData()).not.toContain("password");

    // One row in the log of changes, with who made it.
    const log = page.getByRole("region", { name: "Changes" });
    await expect(log.getByRole("row")).toHaveCount(2);
    await expect(log.getByRole("row").nth(1)).toContainText("admin, in the web interface");
    await expect(log.getByRole("row").nth(1)).toContainText("Addresses");

    // Narrowing needs no more: back to the default leaves no line in the file.
    await select.focus();
    await page.keyboard.press("m");
    await expect(page.getByText("Once saved, the assistant will see")).toHaveCount(0);
    await expect(save).toBeEnabled();
    await save.focus();
    await page.keyboard.press("Enter");
    await expect.poll(configText).not.toMatch(/masking/);
    await expect(page.getByText("More than the default")).toHaveCount(0);
    await expect(log.getByRole("row")).toHaveCount(3);
    expect(sent).toHaveLength(2);
  });

  test("a save the server could not apply yet says it is saved and not applied", async ({
    page,
  }) => {
    await masking(page);
    await page.route("**/api/v1/settings/masking", async (route) => {
      if (route.request().method() !== "PUT") {
        await route.fallback();
        return;
      }
      const real = await route.fetch();
      await route.fulfill({ response: real, json: { ...(await real.json()), applied: false } });
    });
    const notice = page.getByText("Saved, but not applied yet");
    await expect(notice).toHaveCount(0);
    const select = page.getByLabel("qBittorrent addresses");
    await select.focus();
    await page.keyboard.press("s");
    await page.getByRole("button", { name: "Save" }).click();
    await expect(notice).toBeVisible();
    await expect(page.getByRole("status")).toContainText("System says why");
    await expect.poll(configText).toMatch(/address: show/);
    // The next save that applies takes the notice away.
    await page.unroute("**/api/v1/settings/masking");
    await loaded(page);
    await select.focus();
    await page.keyboard.press("m");
    await page.getByRole("button", { name: "Save" }).click();
    await expect(notice).toHaveCount(0);
    await expect.poll(configText).not.toMatch(/masking/);
  });

  test("the log shows the newest 10 and a button says how many are older", async ({ page }) => {
    await masking(page);
    const select = page.getByLabel("qBittorrent addresses");
    const save = page.getByRole("button", { name: "Save" });
    for (let turn = 0; turn < 12; turn += 1) {
      await select.selectOption(turn % 2 === 0 ? "show" : "mask");
      await save.click();
      await expect(save).toBeDisabled();
    }
    // Earlier tests in this run logged changes too, so the count is not fixed: it says how many.
    const log = page.getByRole("region", { name: "Changes" });
    await expect(log.getByRole("row")).toHaveCount(11);
    const more = log.getByRole("button", { name: /^Show older changes \(\d+\)$/ });
    await expect(more).toBeVisible();
    await more.click();
    await expect(more).toHaveCount(0);
    expect(await log.getByRole("row").count()).toBeGreaterThanOrEqual(13);
  });

  test("older changes asked for right after a save stay, with the newest one", async ({ page }) => {
    await masking(page);
    const select = page.getByLabel("qBittorrent addresses");
    const save = page.getByRole("button", { name: "Save" });
    for (let turn = 0; turn < 11; turn += 1) {
      await select.selectOption(turn % 2 === 0 ? "show" : "mask");
      await save.click();
      await expect(save).toBeDisabled();
    }
    const log = page.getByRole("region", { name: "Changes" });
    const more = log.getByRole("button", { name: /^Show older changes/ });
    await expect(more).toBeEnabled();
    // The list that follows the next save comes late.
    let held = 0;
    await page.route(/masking\/changes\?limit=10$/, async (route) => {
      held += 1;
      await new Promise((resolve) => setTimeout(resolve, 700));
      await route.continue();
    });
    await select.selectOption("mask");
    await save.click();
    await expect(page.getByText("Once saved, the assistant will see")).toHaveCount(0);
    await more.click();
    await expect(more).toHaveCount(0);
    await page.waitForTimeout(900);
    expect(held).toBe(1);
    await expect(more).toHaveCount(0);
    expect(await log.getByRole("row").count()).toBeGreaterThanOrEqual(13);
    await expect(log.getByRole("row").nth(1).getByRole("cell").nth(4)).toContainText(/hidden|mask/i);
  });

  test("the button for older changes keeps the focus, and is off while they load", async ({
    page,
  }) => {
    const row = (id: number) => ({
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
      const url = new URL(route.request().url());
      const before = url.searchParams.get("before");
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
    await masking(page);
    const more = page.getByRole("button", { name: /^Show older changes/ });
    await expect(more).toHaveText("Show older changes (290)");
    await more.focus();
    await page.keyboard.press("Enter");
    await expect(more).toBeDisabled();
    // Neither the button again nor Refresh does anything until the rows are there.
    await page.keyboard.press("Enter");
    await expect(page.getByRole("button", { name: "Refresh" })).toBeDisabled();
    await expect(more).toHaveText("Show older changes (190)");
    await expect(more).toBeEnabled();
    await expect(more).toBeFocused();
    expect(asked).toEqual(["291"]);
    await page.keyboard.press("Enter");
    await expect(more).toHaveText("Show older changes (90)");
    expect(asked).toEqual(["291", "191"]);
  });

  test("the button for older changes is off while Refresh waits for the list of changes", async ({
    page,
  }) => {
    const row = (id: number) => ({
      time: 1_700_000_000 + id,
      service_title: "qBittorrent",
      kind_title: "Addresses",
      from: "masked",
      to: "shown",
      by: "admin",
      notes: [],
    });
    let release: () => void = () => undefined;
    let hold: Promise<void> | null = null;
    await page.route(/masking\/changes\?/, async (route) => {
      if (hold !== null) {
        await hold;
      }
      await route.fulfill({
        json: {
          changes: Array.from({ length: 10 }, (_, at) => row(300 - at)),
          total: 300,
          next_before: 291,
        },
      });
    });
    await masking(page);
    const more = page.getByRole("button", { name: /^Show older changes/ });
    await expect(more).toHaveText("Show older changes (290)");
    await expect(more).toHaveAttribute("aria-disabled", "false");
    // Refresh asks for the list again, and the answer is held back.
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

  test("the page can be used from the keyboard alone", async ({ page }) => {
    await masking(page);
    await page.getByRole("button", { name: "Save" }).focus();
    let reached = false;
    for (let step = 0; step < 60 && !reached; step += 1) {
      await page.keyboard.press("Tab");
      reached = await page.evaluate(
        () => document.activeElement?.getAttribute("aria-label") === "qBittorrent addresses",
      );
    }
    expect(reached).toBe(true);
    await page.keyboard.press("s");
    await expect(page.getByText("Once saved, the assistant will see")).toBeVisible();
    // A visible focus ring: the form controls draw theirs as a border and a halo, not an outline.
    const halo = await page.evaluate(() => {
      const element = document.activeElement as Element;
      return [element.tagName, getComputedStyle(element).boxShadow.includes("0px 0px 0px 3px")];
    });
    expect(halo).toEqual(["SELECT", true]);
  });

  test("what config.yaml holds that cannot be read is shown, and Save settles it", async ({
    page,
  }) => {
    writeFileSync(
      CONFIG,
      `${original}masking:\n  services:\n    qbittorrent:\n      address: sho\n    nosuch:\n      address: show\n`,
    );
    await masking(page);
    const problems = page.getByRole("region", { name: "In config.yaml" });
    await expect(problems).toContainText('"sho"');
    await expect(problems).toContainText("Replaced on Save");
    await expect(problems).toContainText("nosuch");
    await expect(problems).toContainText("Kept");
    await expect(page.getByLabel("qBittorrent addresses")).toHaveValue("mask");
    const save = page.getByRole("button", { name: "Save" });
    await expect(save).toBeEnabled();
    await save.click();
    await expect.poll(configText).not.toContain("sho\n");
    expect(configText()).toContain("nosuch");
    await expect(page.getByRole("region", { name: "In config.yaml" })).not.toContainText('"sho"');
  });

  test("a file edited meanwhile is not overwritten", async ({ page }) => {
    await masking(page);
    await page.getByLabel("qBittorrent addresses").selectOption("show");
    writeFileSync(CONFIG, `${original}# edited by hand\n`);
    await page.getByRole("button", { name: "Save" }).click();
    await expect(page.getByRole("alert")).toContainText(
      "config.yaml changed since this page loaded",
    );
    expect(configText()).toContain("# edited by hand");
    expect(configText()).not.toMatch(/masking/);
  });

  test("on a phone-width screen nothing scrolls sideways and the warning shows", async ({
    page,
  }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await masking(page);
    await page.getByLabel("qBittorrent addresses").selectOption("show");
    await expect(page.getByText("Once saved, the assistant will see")).toBeVisible();
    const wide = await page.evaluate(
      () => document.documentElement.scrollWidth > document.documentElement.clientWidth,
    );
    expect(wide).toBe(false);
  });
});

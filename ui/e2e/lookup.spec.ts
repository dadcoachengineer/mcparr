import type { Page } from "@playwright/test";
import { expect, test } from "./test";

import { logIn } from "./fake-api";

// Lookup (#333, 4h) against the real server, which has given no numbers: the page explains itself,
// finds a marker in a pasted sentence at once, says why a number is not known, and works from the
// keyboard. The values themselves are tested in Python, with a real server process and two sessions.

test.describe("lookup", () => {
  test("a pasted sentence is looked up at once and an unknown number says why", async ({
    page,
  }) => {
    await logIn(page);
    await page.getByRole("navigation", { name: "Sections" }).getByRole("link", { name: "Lookup" }).click();
    await expect(page.getByRole("heading", { name: "Lookup" })).toBeAttached();
    await expect(page.getByText("MCParr never gives the value to the assistant.")).toBeVisible();
    const box = page.getByLabel("Marker, or a sentence that holds one");
    await box.fill("The assistant said [REDACTED-IP-3] refuses connections");
    await expect(page.getByRole("heading", { name: /\[REDACTED-IP-3\]/ })).toBeVisible();
    await expect(page.getByText("not given", { exact: true })).toBeVisible();
    await expect(page.getByText("probably ran against another MCParr server")).toBeVisible();
    await box.fill("ip 4");
    await expect(page.getByRole("heading", { name: /\[REDACTED-IP-4\]/ })).toBeVisible();
    await box.fill("hello");
    await expect(page.getByText("No marker with a number was found")).toBeVisible();
    await box.fill("[REDACTED-IP]");
    await expect(page.getByText("A marker with no number")).toBeVisible();
  });

  test("it works from the keyboard and Activity-style links fill the box", async ({ page }) => {
    await logIn(page);
    await page.goto("./#/lookup?m=%5BREDACTED-HOST-2%5D");
    const box = page.getByLabel("Marker, or a sentence that holds one");
    await expect(box).toHaveValue("[REDACTED-HOST-2]");
    await expect(page.getByRole("heading", { name: /\[REDACTED-HOST-2\]/ })).toBeVisible();
    await box.fill("");
    await box.focus();
    await page.keyboard.type("user 7");
    await page.keyboard.press("Enter");
    await expect(page.getByRole("heading", { name: /\[REDACTED-USER-7\]/ })).toBeVisible();
    await page.keyboard.press("Tab");
    await expect(page.getByRole("button", { name: "Look up" })).toBeFocused();
    await page.getByText("How the numbers work").click();
    await expect(page.getByText("opens nothing here")).toBeVisible();
  });

  test("a found value says to keep it out of the chat, and a number never given does not", async ({
    page,
  }) => {
    const base = {
      available: true,
      started_at: 1_700_000_000,
      counts: { IP: 2 },
      given: { IP: 2 },
      limits: { per_kind: 4096, length: 320, markers: 20, text: 4000 },
      kinds: { IP: "IP address" },
      more: 0,
      plain: false,
      internal: false,
      foreign: false,
      asked: 1,
    };
    const found = (number: number): Record<string, unknown> => ({
      marker: `[REDACTED-IP-${number}]`,
      kind: "IP",
      kind_label: "IP address",
      number,
      status: "found",
      value: `192.0.2.${number}`,
      services: ["qbittorrent"],
      given_at: 1_700_000_100,
      given_by: "qbittorrent_torrents",
      last_seen: 1_700_000_200,
      last_seen_by: "qbittorrent_torrents",
    });
    await page.route(/\/api\/v1\/lookup$/, async (route) => {
      if (route.request().method() !== "POST") {
        await route.fallback();
        return;
      }
      const text = (route.request().postDataJSON() as { text: string }).text;
      const results = text.includes("1 and 2")
        ? [found(1), found(2)]
        : text.includes("found")
          ? [found(1)]
          : [{ ...found(9), status: "never", value: undefined }];
      await route.fulfill({
        contentType: "application/json",
        body: JSON.stringify({ ...base, results }),
      });
    });
    await logIn(page);
    await page.getByRole("navigation", { name: "Sections" }).getByRole("link", { name: "Lookup" }).click();
    const box = page.getByLabel("Marker, or a sentence that holds one");
    const keepOut = page.getByText(
      "Keep this out of your chat: if you paste it there, the assistant has it.",
    );
    await expect(keepOut).toHaveCount(0);
    await box.fill("ip 9");
    await expect(page.getByText("not given", { exact: true })).toBeVisible();
    await expect(keepOut).toHaveCount(0);
    await box.fill("found ip 1");
    await expect(page.getByText("192.0.2.1")).toBeVisible();
    await expect(keepOut).toBeVisible();
    // Several values found: the line is there once.
    await box.fill("ip 1 and 2");
    await expect(page.getByText("192.0.2.2")).toBeVisible();
    await expect(keepOut).toHaveCount(1);
  });

  test("a marker in an Activity row links here, fills the box and is looked up", async ({
    page,
  }) => {
    await page.route(/\/api\/v1\/activity\?/, async (route) => {
      await route.fulfill({
        contentType: "application/json",
        body: JSON.stringify({
          entries: [
            {
              id: 1,
              time: 1_700_000_000,
              client: "fake-client",
              tool: "stack_find",
              instance: null,
              arguments: '{"query": "[REDACTED-HOST-2] refuses connections"}',
              outcome: "ok",
              duration_ms: 12,
              result_bytes: 2048,
              transport: "http",
              address: null,
              masking_shown: null,
              reason: null,
            },
          ],
          next_before: null,
          values: { tool: ["stack_find"], instance: [], outcome: ["ok"], reason: [] },
        }),
      });
    });
    await logIn(page);
    await page.getByRole("navigation", { name: "Sections" }).getByRole("link", { name: "Activity" }).click();
    await page.getByRole("link", { name: "[REDACTED-HOST-2]" }).click();
    await expect(page.getByRole("heading", { name: "Lookup" })).toBeAttached();
    await expect(page.getByLabel("Marker, or a sentence that holds one")).toHaveValue(
      "[REDACTED-HOST-2]",
    );
    await expect(page.getByRole("heading", { name: /\[REDACTED-HOST-2\]/ })).toBeVisible();
    await expect(page.getByText("not given", { exact: true })).toBeVisible();
  });

  // The sentences that promise a number is never used for another value hold only where the
  // highest numbers were stored (`kept`).
  const NEVER = "never used for another value";
  const NEVER_GIVEN = "never given to another value";

  async function lookupAs(
    page: Page,
    kept: boolean,
    status: "found" | "before" | "gone",
  ): Promise<void> {
    const marker = {
      marker: "[REDACTED-IP-1]",
      kind: "IP",
      kind_label: "IP address",
      number: 1,
    };
    const result =
      status === "found"
        ? {
            ...marker,
            status,
            value: "192.0.2.1",
            services: ["qbittorrent"],
            given_at: 1_700_000_100,
            given_by: "qbittorrent_torrents",
            last_seen: 1_700_000_200,
            last_seen_by: "qbittorrent_torrents",
          }
        : { ...marker, status };
    await page.route(/\/api\/v1\/lookup$/, async (route) => {
      if (route.request().method() !== "POST") {
        await route.fallback();
        return;
      }
      await route.fulfill({
        contentType: "application/json",
        body: JSON.stringify({
          available: true,
          started_at: 1_700_000_000,
          counts: { IP: 1 },
          given: { IP: 1 },
          before: { IP: 0 },
          kept,
          limits: { per_kind: 4096, length: 320, markers: 20, text: 4000 },
          kinds: { IP: "IP address" },
          more: 0,
          plain: false,
          internal: false,
          foreign: false,
          asked: 1,
          results: [result],
        }),
      });
    });
    await logIn(page);
    await page.getByRole("navigation", { name: "Sections" }).getByRole("link", { name: "Lookup" }).click();
    await page.getByLabel("Marker, or a sentence that holds one").fill("ip 1");
  }

  test("where the numbers are kept, the page says a number is never used for another value", async ({
    page,
  }) => {
    await lookupAs(page, true, "found");
    await expect(page.getByText("192.0.2.1")).toBeVisible();
    await expect(page.getByText(NEVER)).toBeVisible();
    await page.getByText("How the numbers work").click();
    await expect(page.getByText(NEVER_GIVEN)).toBeVisible();
    await expect(page.getByText("could not be stored or read")).toHaveCount(0);
  });

  test("where the numbers could not be kept, the page makes no such promise and warns", async ({
    page,
  }) => {
    await lookupAs(page, false, "found");
    await expect(page.getByText("192.0.2.1")).toBeVisible();
    await expect(page.getByText("could not be stored or read")).toBeVisible();
    await expect(page.getByText(NEVER)).toHaveCount(0);
    await expect(page.getByText(NEVER_GIVEN)).toHaveCount(0);
  });

  test("a number from before a restart is no longer known, and promises only where kept", async ({
    page,
  }) => {
    await lookupAs(page, true, "before");
    const before = page.locator("p", {
      hasText: "It does not keep values over a restart",
    });
    await expect(before).toBeVisible();
    await expect(before).toContainText(NEVER_GIVEN);
  });

  test("a number from before a restart, where the numbers could not be kept, has no promise", async ({
    page,
  }) => {
    await lookupAs(page, false, "before");
    const before = page.locator("p", {
      hasText: "It does not keep values over a restart",
    });
    await expect(before).toBeVisible();
    await expect(before).not.toContainText(NEVER_GIVEN);
  });

  for (const kept of [true, false]) {
    test(`a value that is no longer held ${kept ? "has" : "has no"} promise`, async ({ page }) => {
      await lookupAs(page, kept, "gone");
      const gone = page.locator("p", { hasText: "but no longer holds its value" });
      await expect(gone).toBeVisible();
      if (kept) {
        await expect(gone).toContainText(NEVER);
      } else {
        await expect(gone).not.toContainText(NEVER);
      }
    });
  }
});

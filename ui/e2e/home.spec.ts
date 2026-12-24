import { expect, type Page, test } from "@playwright/test";

import { FakeInstances, KIND, logIn } from "./fake-api";

// Home (#460) and the state on each Instances card (#462). The kept answer of the server's states
// is routed in the browser, so no app is asked; its rules (60 seconds, one run, a rejected login
// not sent again) are tested in Python.

type Row = Record<string, unknown>;

function row(instance: string, kind: string, extra: Row = {}): Row {
  const titles: Record<string, string> = { sonarr: "Sonarr", radarr: "Radarr", qbittorrent: "qBittorrent" };
  const groups: Record<string, [string, number, string]> = {
    sonarr: ["Arr apps", 0, "tv"],
    radarr: ["Arr apps", 0, "film"],
    qbittorrent: ["Downloads", 1, "arrow-down-to-line"],
  };
  const [group, rank, icon] = groups[kind] ?? ["Other", 5, "box"];
  return {
    instance,
    kind,
    app: titles[kind] ?? kind,
    icon,
    group,
    group_rank: rank,
    state: "ok",
    version: "4.0.1",
    detail: null,
    ms: 42,
    ...extra,
  };
}

const HOME = {
  mcp: { path: "/mcp", enabled: true, token_set: false },
  activity: {
    calls_24h: 12,
    failed_24h: 2,
    clients: [{ client: "example-assistant", last: Date.now() / 1000 - 300 }],
    failures: [
      {
        id: 7,
        time: Date.now() / 1000 - 600,
        client: "example-assistant",
        tool: "sonarr_queue",
        instance: "tv",
        outcome: "error",
        reason: "unreachable",
      },
    ],
  },
  tools: { on: 58, total: 67 },
  masking: [{ kind: "qbittorrent", title: "qBittorrent", shown: ["Addresses"] }],
  log_export: { destinations: 0, enabled: 0 },
};

interface Fakes {
  asked: string[];
}

async function fakeHome(
  page: Page,
  answers: Row[],
  home: Row = HOME,
): Promise<Fakes> {
  const fakes: Fakes = { asked: [] };
  await page.route(/\/api\/v1\/states(\?.*)?$/, async (route) => {
    fakes.asked.push(new URL(route.request().url()).search);
    const next = answers.length > 1 ? answers.shift() : answers[0];
    await route.fulfill({ json: next });
  });
  await page.route(/\/api\/v1\/home$/, (route) => route.fulfill({ json: home }));
  return fakes;
}

const SETTLED = (instances: Row[], warnings: Row[] = []): Row => ({
  complete: true,
  checked_at: Date.now() / 1000 - 5,
  instances,
  warnings,
});

test("Home sums it up, puts what needs attention first, and leads to where it is fixed", async ({
  page,
}) => {
  await fakeHome(page, [
    SETTLED(
      [
        row("tv", "sonarr"),
        row("movies10", "radarr", { state: "unreachable", ms: 15000, version: null }),
        row("movies2", "radarr", { state: "refused", version: null }),
        row("qbt", "qbittorrent", { state: "disabled", ms: null }),
      ],
      [
        {
          instance: "tv",
          check: "disk-space",
          severity: "warning",
          message: "Less than 5 percent of the disk is free.",
        },
      ],
    ),
  ]);
  await logIn(page);
  const figures = page.getByRole("list", { name: "Summary" });
  await expect(figures.getByText("1 of 3")).toBeVisible();
  await expect(figures.getByText("2 do not")).toBeVisible();
  await expect(figures.getByText("12", { exact: true })).toBeVisible();
  await expect(figures.getByText("2 failed")).toBeVisible();
  await expect(figures.getByText("58 of 67")).toBeVisible();

  const attention = page.getByRole("region", { name: "Needs attention" });
  const rows = attention.getByRole("row");
  // The header, then errors before warnings, each app by name.
  await expect(rows).toHaveCount(4);
  await expect(rows.nth(1)).toContainText("movies2");
  await expect(rows.nth(1)).toContainText("error");
  await expect(rows.nth(1)).toContainText("login refused");
  await expect(rows.nth(2)).toContainText("movies10");
  await expect(rows.nth(3)).toContainText("Less than 5 percent of the disk is free.");
  await expect(rows.nth(3)).toContainText("disk-space");
  await expect(rows.nth(1).getByRole("link", { name: /Instances/ })).toHaveAttribute(
    "href",
    "#/instances",
  );

  // The apps in the picker's groups, by name inside a group, with their state in words.
  const names = await page.locator("table.apps th[scope=row]").allTextContents();
  expect(names.map((name) => name.trim().split(" ")[0])).toEqual(["movies2", "movies10", "tv", "qbt"]);
  await expect(page.locator("table.apps").getByText("Can't be reached")).toBeVisible();
  await expect(page.locator("table.apps").getByText("Login refused")).toBeVisible();
  await expect(page.locator("table.apps").getByText("Switched off")).toBeVisible();
  await expect(page.locator("table.apps").getByText("Working")).toBeVisible();
  await expect(page.locator("table.apps").getByText("15000 ms")).toBeVisible();
  await expect(page.getByText(/example-assistant \(5 minutes ago/)).toBeVisible();
});

test("states that have not all come yet fill in, and Refresh asks anew", async ({ page }) => {
  const pending = {
    complete: false,
    checked_at: null,
    instances: [row("tv", "sonarr", { state: "checking", version: null, ms: null })],
    warnings: [],
  };
  const fakes = await fakeHome(page, [pending, SETTLED([row("tv", "sonarr")])]);
  await logIn(page);
  await expect(page.locator("table.apps").getByText("Checking")).toBeVisible();
  await expect(page.locator("table.apps").getByText("Working")).toBeVisible({ timeout: 8000 });
  expect(fakes.asked[0]).toBe("");
  await page.getByRole("button", { name: "Refresh" }).click();
  await expect.poll(() => fakes.asked.at(-1)).toBe("?refresh=1");
});

test("a new install shows the first steps, and the commands still carry a placeholder", async ({
  page,
}) => {
  await fakeHome(page, [SETTLED([])], { ...HOME, activity: { calls_24h: 0, failed_24h: 0, clients: [], failures: [] } });
  await logIn(page);
  await expect(page.getByRole("heading", { name: "Welcome to MCParr" })).toBeVisible();
  await expect(page.getByRole("link", { name: "Add an app" })).toHaveAttribute("href", "#/instances");
  await expect(page.getByRole("region", { name: "Needs attention" })).toHaveCount(0);
  await expect(page.getByText("No calls yet.")).toBeVisible();
  await expect(page.locator("pre").first()).toContainText('--header "Authorization: Bearer <token>"');
});

test("the commands use the address the browser uses and carry a new token once it is made", async ({
  page,
}) => {
  await fakeHome(page, [SETTLED([row("tv", "sonarr")])]);
  await logIn(page);
  const address = new URL("mcp", page.url()).href;
  const connect = page.getByRole("region", { name: "Connect an assistant" });
  await expect(connect.getByText(address, { exact: true })).toBeVisible();
  await expect(connect.locator("pre").first()).toContainText(`claude mcp add --transport http mcparr ${address}`);
  await expect(connect.locator("pre").nth(1)).toContainText('"args": [');
  await expect(connect.locator("pre").nth(1)).toContainText('"--stdio"');

  const form = connect.getByRole("form", { name: "Bearer token" });
  await form.getByRole("button", { name: /Make a new token|Replace the token/ }).first().click();
  if (await form.getByRole("button", { name: "Replace the token" }).isVisible()) {
    await form.getByRole("button", { name: "Replace the token" }).click();
  }
  const token = (await form.getByLabel("New bearer token").textContent()) ?? "";
  expect(token.length).toBeGreaterThan(20);
  await expect(connect.locator("pre").first()).toContainText(`Bearer ${token}`);
  await expect(connect.locator("pre").first()).not.toContainText("<token>");
});

test("the old address of Status opens Home, and nothing is loaded from outside", async ({
  page,
}) => {
  const origins = new Set<string>();
  page.on("request", (request) => origins.add(new URL(request.url()).origin));
  await fakeHome(page, [SETTLED([row("tv", "sonarr")])]);
  await logIn(page);
  await page.goto("./#/system/status");
  await expect(page.getByRole("heading", { name: "Home" })).toBeVisible();
  await expect(page.getByRole("navigation", { name: "Sections" }).getByRole("link", { name: "Home" })).toHaveAttribute("aria-current", "page");
  expect([...origins]).toEqual([new URL(page.url()).origin]);
  // The two links at the sidebar's foot are plain links to another tab.
  const foot = page.getByRole("navigation", { name: "Sections" }).getByRole("link", { name: /Report a problem/ });
  await expect(foot).toHaveAttribute("target", "_blank");
  await expect(foot).toHaveAttribute("rel", /noopener/);
});

test("Home and Instances do not scroll sideways on a phone", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 800 });
  const rows = [
    row("tv", "sonarr"),
    row("movies10", "radarr", { state: "unreachable", detail: "request failed" }),
  ];
  await fakeHome(page, [SETTLED(rows, [{ instance: "tv", check: "a-check-with-a-long-name", severity: "warning", message: "A sentence long enough to wrap onto more than one line on a narrow screen." }])]);
  const fake = new FakeInstances();
  fake.kind = { ...KIND, icon: "box" };
  fake.instances = [{ kind: "fakearr", name: "main", url: "http://192.0.2.10:8989", enabled: true, credential: {}, options: {}, confirmed: true }];
  await fake.install(page);
  await logIn(page);
  for (const path of ["./#/home", "./#/instances"]) {
    await page.goto(path);
    await expect(page.locator("main")).toBeVisible();
    await page.waitForTimeout(300);
    expect(
      await page.evaluate(() => document.documentElement.scrollWidth > document.documentElement.clientWidth),
    ).toBe(false);
  }
});

test.describe("Instances", () => {
  async function instancesPage(page: Page, names: string[], states: Row[]): Promise<void> {
    const fake = new FakeInstances();
    fake.instances = names.map((name) => ({
      kind: "fakearr",
      name,
      url: `http://192.0.2.10:${8000 + name.length}`,
      enabled: !name.startsWith("off"),
      credential: {},
      options: {},
      confirmed: !name.startsWith("new"),
    }));
    await fake.install(page);
    await fakeHome(page, [SETTLED(states)]);
    await logIn(page);
    await page.goto("./#/instances");
  }

  test("cards are sorted by name, numbers in their natural order, with the state in words", async ({
    page,
  }) => {
    const names = ["radarr10", "Zeta", "radarr2", "alpha", "off-one", "new-one"];
    await instancesPage(
      page,
      names,
      names.map((name) => row(name, "fakearr", { state: name === "radarr2" ? "unreachable" : "ok", version: "1.2.3" })),
    );
    const cards = page.locator(".instance-card .instance-name");
    await expect(cards).toHaveText(["alpha", "new-one", "off-one", "radarr2", "radarr10", "Zeta"]);
    const card = (name: string) => page.locator(".instance-card", { hasText: name });
    await expect(card("radarr2").getByText("Can't be reached")).toBeVisible();
    await expect(card("alpha").getByText("Working")).toBeVisible();
    await expect(card("alpha").getByText("1.2.3")).toBeVisible();
    await expect(card("off-one").getByText("Switched off")).toBeVisible();
    await expect(card("new-one").getByText("Address not confirmed")).toBeVisible();
    // Fewer than twelve instances: no search box.
    await expect(page.getByLabel("Find an instance")).toHaveCount(0);
  });

  test("a search box appears from twelve instances on", async ({ page }) => {
    const names = Array.from({ length: 12 }, (_, i) => `app${i + 1}`);
    await instancesPage(page, names, names.map((name) => row(name, "fakearr")));
    await page.getByLabel("Find an instance").fill("app1");
    await expect(page.locator(".instance-card")).toHaveCount(4);
    await expect(page.getByRole("status")).toContainText("4 of 12");
  });

  test("a card names the app only where that says more than the name", async ({ page }) => {
    await instancesPage(page, ["main", "fakearr-4k"], []);
    await expect(page.locator(".instance-card", { hasText: "main" }).locator(".instance-kind")).toHaveText("fakearr");
    await expect(page.locator(".instance-card", { hasText: "fakearr-4k" }).locator(".instance-kind")).toHaveCount(0);
  });
});

test("a page with unsaved changes asks before it is left, and keeps them when told to stay", async ({
  page,
}) => {
  await logIn(page);
  await page.getByRole("navigation", { name: "Sections" }).getByRole("link", { name: "General" }).click();
  const port = page.getByLabel("Port");
  await expect(port).toBeVisible();
  const original = await port.inputValue();
  await port.fill(String(Number(original) + 1));
  const dialogs: string[] = [];
  page.on("dialog", (dialog) => {
    dialogs.push(dialog.message());
    void dialog.dismiss();
  });
  await page.getByRole("navigation", { name: "Sections" }).getByRole("link", { name: "Logs" }).click();
  await expect.poll(() => dialogs.length).toBe(1);
  expect(dialogs[0]).toContain("unsaved changes");
  await expect(page.getByRole("heading", { name: "General" })).toBeVisible();
  await expect(port).toHaveValue(String(Number(original) + 1));

  page.removeAllListeners("dialog");
  page.on("dialog", (dialog) => void dialog.accept());
  await page.getByRole("navigation", { name: "Sections" }).getByRole("link", { name: "Logs" }).click();
  await expect(page.getByRole("heading", { name: "Logs" })).toBeVisible();
});

test("a name the server refuses is explained, marked, and the nearest allowed name is offered", async ({
  page,
}) => {
  const fake = new FakeInstances();
  await fake.install(page);
  await page.route(/\/api\/v1\/kinds$/, (route) =>
    route.fulfill({
      json: { kinds: [KIND], name_rule: "A name has lowercase letters, digits and hyphens." },
    }),
  );
  await fakeHome(page, [SETTLED([])]);
  await page.route(/\/api\/v1\/instances$/, async (route) => {
    if (route.request().method() === "POST") {
      const sent = route.request().postDataJSON() as { instance: { name: string } };
      if (sent.instance.name !== "fakearr-4k") {
        await route.fulfill({
          status: 400,
          json: {
            error: "A name has lowercase letters, digits and hyphens.",
            field: "name",
            suggestion: "fakearr-4k",
          },
        });
        return;
      }
    }
    await route.fallback();
  });
  await logIn(page);
  await page.goto("./#/instances");
  await page.getByRole("button", { name: "Add instance" }).click();
  await page.getByRole("button", { name: "fakearr" }).click();
  const dialog = page.getByRole("dialog", { name: "Add fakearr" });
  const name = dialog.getByRole("textbox", { name: "Name", exact: true });
  // The rule is under the field before anything is typed.
  await expect(dialog.getByText("A name has lowercase letters, digits and hyphens.")).toBeVisible();
  await name.fill("Fakearr 4K");
  await dialog.getByLabel("URL").fill("http://192.0.2.10:8989");
  await dialog.getByLabel("API key").fill("fake-api-key-0000");
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(name).toHaveAttribute("aria-invalid", "true");
  await expect(dialog.getByRole("alert")).toContainText("lowercase letters, digits and hyphens");
  await expect(dialog.getByRole("alert")).not.toContainText("pattern");
  await dialog.getByRole("button", { name: "Use fakearr-4k" }).click();
  await expect(name).toHaveValue("fakearr-4k");
  await expect(name).toHaveAttribute("aria-invalid", "false");
});

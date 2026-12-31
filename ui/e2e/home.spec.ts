import type { Page } from "@playwright/test";
import { expect, test } from "./test";

import { shellWord, tomlString } from "../src/clients";
import { FakeInstances, KIND, logIn, makeToken } from "./fake-api";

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
    reports: null,
    ...extra,
  };
}

const HOME = {
  mcp: { path: "/mcp", enabled: true, token_set: false },
  instructions: "MCParr gives you read-only access to my media stack.\n- Start with `stack_health`.",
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

const SETTLED = (instances: Row[], warnings: Row[] = [], setup: Row[] = []): Row => ({
  complete: true,
  checked_at: Date.now() / 1000 - 5,
  instances,
  warnings,
  setup,
});

const NOTE = (instance: string, tool: string, option: string): Row => ({
  instance,
  tool,
  option,
  message: `${tool} cannot be used until the ${option} option of this instance is filled in (or switch the tool off to end this note); the instance itself is not affected`,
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
  await expect(figures.getByText("2 don't answer")).toBeVisible();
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
  await expect(page.locator("pre").first()).toContainText("--header 'Authorization: Bearer <token>'");
});

test("each client gets its setup with the address the browser uses and a placeholder for the token", async ({
  page,
}) => {
  await fakeHome(page, [SETTLED([row("tv", "sonarr")])]);
  await logIn(page);
  const address = new URL("mcp", page.url()).href;
  const connect = page.getByRole("region", { name: "Connect an assistant" });
  await expect(connect.getByText(address, { exact: true })).toBeVisible();
  const pick = async (name: string): Promise<void> => {
    await connect.getByRole("radio", { name }).check();
  };
  await expect(connect.getByLabel("Setup for Claude Code")).toContainText(
    `claude mcp add --transport http mcparr '${address}'`,
  );
  await expect(connect.getByLabel("Setup for Claude Code")).toContainText("Bearer <token>");
  await pick("Codex");
  // Two blocks: the environment, and the file.
  await expect(connect.getByLabel("Setup for Codex, environment")).toContainText("export MCPARR_TOKEN='<token>'");
  await expect(connect.getByLabel("Setup for Codex, config file")).toContainText(`url = "${address}"`);
  await expect(connect.getByLabel("Setup for Codex, config file")).toContainText("bearer_token_env_var");
  await pick("Open WebUI");
  await expect(connect.getByLabel("Setup for Open WebUI")).toContainText(`URL:   ${address}`);
  await pick("Another client");
  await expect(connect.getByLabel("Setup for Another client")).toContainText("Authorization: Bearer <token>");
  await pick("Claude Desktop (this machine)");
  await expect(connect.getByLabel("Setup for Claude Desktop (this machine)")).toContainText('"--stdio"');
  // A client that cannot reach a home network gets a sentence, not a command.
  await pick("ChatGPT or a Claude connector");
  await expect(connect.getByRole("note")).toContainText("do not work with MCParr on a home network with a token");
  await expect(connect.locator("fieldset pre")).toHaveCount(0);
  // The documentation links open another tab and send nothing.
  await pick("Codex");
  await expect(connect.getByRole("link", { name: "Codex's MCP documentation" })).toHaveAttribute("target", "_blank");
  // The recommended instructions are folded, from the server's text.
  await connect.getByText("Recommended instructions").click();
  await expect(connect.getByLabel("Recommended instructions")).toContainText("stack_health");
});

test("making a token leads to a connected assistant, and says when the first call comes in", async ({
  page,
}) => {
  await fakeHome(page, [SETTLED([row("tv", "sonarr")])]);
  let polls = 0;
  await page.route(/\/api\/v1\/home$/, async (route) => {
    polls += 1;
    const response = await route.fetch();
    const body = (await response.json()) as { activity: { clients: unknown[] } };
    body.activity.clients =
      polls < 3 ? [{ client: "example-cli", last: 1000 }] : [{ client: "example-assistant", last: Date.now() / 1000 }];
    await route.fulfill({ response, json: body });
  });
  await logIn(page);
  await makeToken(page);
  const dialog = page.getByRole("dialog");
  const token = (await dialog.getByLabel("New bearer token").textContent()) ?? "";
  expect(token.length).toBeGreaterThan(20);
  await expect(dialog.getByLabel("Setup for Claude Code")).toContainText(`Bearer ${token}`);
  await expect(dialog.getByLabel("Setup for Claude Code")).not.toContainText("<token>");
  await dialog.getByRole("radio", { name: "Codex" }).check();
  await expect(dialog.getByLabel("Setup for Codex, environment")).toContainText(`MCPARR_TOKEN='${token}'`);
  await expect(dialog.getByText("Waiting for the first call")).toBeVisible();
  await expect(dialog.getByText(/It works: a call came in from example-assistant/)).toBeVisible({
    timeout: 15000,
  });
});

test("the token dialog holds on a phone", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await fakeHome(page, [SETTLED([row("tv", "sonarr")])]);
  await logIn(page);
  await makeToken(page);
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByLabel("New bearer token")).toBeVisible();
  const wide = await dialog.evaluate((el) => el.scrollWidth > el.clientWidth);
  expect(wide).toBe(false);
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
  const name = dialog.getByRole("textbox", { name: "Id", exact: true });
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

test("the warnings of an app are shown as text, and forty of them do not push the rest away", async ({
  page,
}) => {
  const many = Array.from({ length: 5 }, (_, n) => ({
    instance: "movies",
    check: `Check${n}`,
    severity: "warning",
    message: n === 0 ? "<img src=x onerror=alert(1)> Indexers unavailable" : `Notice ${n}`,
    see: "radarr_status",
  }));
  many.push({
    instance: "movies",
    check: "more",
    severity: "warning",
    message: "and 35 more",
    see: "radarr_status",
    more: "35",
  } as never);
  await fakeHome(page, [
    SETTLED([row("tv", "sonarr"), row("movies", "radarr")], [
      ...many,
      {
        instance: "tv",
        check: "its own warnings",
        severity: "warning",
        message: "Its own warnings could not be read, so it is not fully checked.",
        see: "sonarr_status",
      },
    ]),
  ]);
  await logIn(page);
  const attention = page.getByRole("region", { name: "Needs attention" });
  // Three of the app's, one line for the other 37, and the other app's line.
  await expect(attention.getByRole("row")).toHaveCount(1 + 3 + 1 + 1);
  await expect(attention.getByText("and 37 more. The tool radarr_status shows all of them.")).toBeVisible();
  await expect(attention.getByText("not fully checked")).toBeVisible();
  // An app's text is text: no element came of it.
  await expect(attention.getByText("<img src=x onerror=alert(1)> Indexers unavailable")).toBeVisible();
  await expect(attention.locator("img")).toHaveCount(0);
  // The apps are still there below.
  await expect(page.locator("table.apps")).toBeVisible();
});

const REPORTS = (errors: number, warnings: number): Row => ({ read: true, errors, warnings });

test("the tile counts what the apps report, apart as errors and warnings, and the apps say so", async ({
  page,
}) => {
  await fakeHome(page, [
    SETTLED(
      [
        row("movies", "radarr", { reports: REPORTS(1, 42) }),
        row("tv", "sonarr", { reports: { read: false, errors: 0, warnings: 0 } }),
        row("tv-4k", "sonarr", { reports: REPORTS(0, 1) }),
        row("qbt", "qbittorrent"),
      ],
      [
        { instance: "movies", check: "A", severity: "error", message: "bad", see: "radarr_status" },
        { instance: "movies", check: "B", severity: "warning", message: "w", see: "radarr_status" },
        { instance: "movies", check: "more", severity: "warning", message: "and 41 more", see: "radarr_status", more: "41" },
        { instance: "tv-4k", check: "C", severity: "warning", message: "x", see: "sonarr_status" },
        { instance: "tv", check: "its own warnings", severity: "warning", message: "Its own warnings could not be read, so it is not fully checked.", see: "sonarr_status" },
      ],
    ),
  ]);
  await logIn(page);
  const figures = page.getByRole("list", { name: "Summary" });
  // 1 + 42 + 1 reports, counted in full and not by the rows listed.
  await expect(figures.getByText("44", { exact: true })).toBeVisible();
  await expect(figures.getByText("1 error, 43 warnings, 1 not fully checked")).toBeVisible();
  // Every app answers, so the first tile says so.
  await expect(figures.getByText("All of them")).toBeVisible();

  // An app's rows stay together, the app with an error first, its "more" line last, unlabelled.
  const rows = page.getByRole("region", { name: "Needs attention" }).getByRole("row");
  await expect(rows).toHaveCount(1 + 3 + 1 + 1);
  await expect(rows.nth(1)).toContainText("movies");
  await expect(rows.nth(1)).toContainText("error");
  await expect(rows.nth(2)).toContainText("movies");
  await expect(rows.nth(3)).toContainText("and 41 more");
  await expect(rows.nth(3).locator(".level")).toHaveCount(0);
  await expect(rows.nth(4)).toContainText("tv");
  // The apps table says it beside Working, as stack_health does.
  const apps = page.locator("table.apps");
  await expect(apps.getByText("Working, 43 reports")).toBeVisible();
  await expect(apps.getByText("Working, 1 report", { exact: true })).toBeVisible();
  await expect(apps.getByText("Working, not fully checked")).toBeVisible();
});

test("an app with reports says so on its Instances card, and counts read right for one and many", async ({
  page,
}) => {
  const fake = new FakeInstances();
  fake.instances = ["tv", "movies"].map((name) => ({
    kind: "fakearr",
    name,
    url: "http://192.0.2.10:8989",
    enabled: true,
    credential: {},
    options: {},
    confirmed: true,
  }));
  await fake.install(page);
  await fakeHome(page, [
    SETTLED([
      row("tv", "fakearr", { reports: REPORTS(0, 40) }),
      row("movies", "fakearr", { state: "unreachable", version: null }),
    ]),
  ]);
  await logIn(page);
  const figures = page.getByRole("list", { name: "Summary" });
  await expect(figures.getByText("1 doesn't answer")).toBeVisible();
  await expect(figures.getByText("1 of 2")).toBeVisible();
  await expect(figures.getByText("40 warnings")).toBeVisible();
  await page.goto("./#/instances");
  await expect(page.locator(".instance-card", { hasText: "tv" }).getByText("Working, 40 reports")).toBeVisible();
});

test("a setup note is last, labeled Setup, counted nowhere, leads to its instance, and alone it reads as fine", async ({
  page,
}) => {
  const fake = new FakeInstances();
  fake.instances = ["socket", "books"].map((name) => ({
    kind: "fakearr",
    name,
    url: "http://192.0.2.10:8989",
    enabled: true,
    credential: {},
    options: {},
    confirmed: true,
  }));
  await fake.install(page);
  const note = NOTE("socket", "docker_logs", "log_containers");
  await fakeHome(page, [
    SETTLED(
      [row("socket", "fakearr"), row("books", "fakearr", { reports: REPORTS(0, 1) })],
      [{ instance: "books", check: "C", severity: "warning", message: "x", see: "sonarr_status" }],
      [note],
    ),
  ]);
  await logIn(page);
  const figures = page.getByRole("list", { name: "Summary" });
  await expect(figures.getByText("All of them")).toBeVisible();
  await expect(figures.getByText("1 warning", { exact: true })).toBeVisible();
  const rows = page.getByRole("region", { name: "Needs attention" }).getByRole("row");
  await expect(rows).toHaveCount(3);
  await expect(rows.nth(1)).toContainText("books");
  await expect(rows.nth(2)).toContainText("Setup");
  await expect(rows.nth(2)).toContainText(note["message"] as string);
  await expect(page.locator("table.apps").getByText("Working", { exact: false }).first()).toBeVisible();
  // The card says it too, and the link opens the instance.
  await rows.nth(2).getByRole("link", { name: /Instance/ }).click();
  await expect(page.getByRole("dialog")).toContainText("socket");
  await expect(page).toHaveURL(/#\/instances$/);
});

test("with nothing else wrong, a setup note leaves the figures fine", async ({ page }) => {
  await fakeHome(page, [
    SETTLED([row("socket", "fakearr")], [], [NOTE("socket", "docker_logs", "log_containers")]),
  ]);
  await logIn(page);
  const figures = page.getByRole("list", { name: "Summary" });
  await expect(figures.getByText("Nothing to look at")).toBeVisible();
  // The tile for apps and the one for warnings stay plain (the calls tile has its own failures).
  await expect(figures.locator(".figure-attention")).toHaveCount(1);
  await expect(figures.locator(".figure-attention")).toContainText("Calls in 24 hours");
  await expect(page.getByRole("region", { name: "What is missing" })).toContainText("Setup");
  await expect(page.getByRole("region", { name: "Needs attention" })).toHaveCount(0);
});

test("an address or token with quotes cannot end a shell word or a TOML string", () => {
  expect(shellWord("a'b")).toBe("'a'\\''b'");
  expect(shellWord("$(id)")).toBe("'$(id)'");
  expect(tomlString('a"b\\c')).toBe('"a\\"b\\\\c"');
  expect(tomlString("a\nb")).toBe('"a\\u000ab"');
});

test("an app that has not answered this run is never counted as answering, and says so at the end", async ({
  page,
}) => {
  await page.clock.install();
  const done = SETTLED([row("tv", "sonarr"), row("movies", "radarr")]);
  const pending = {
    complete: false,
    checked_at: null,
    instances: [
      row("tv", "sonarr"),
      row("movies", "radarr", { state: "checking", version: null, ms: null }),
    ],
    warnings: [],
    setup: [],
  };
  await fakeHome(page, [done, pending]);
  await logIn(page);
  const figures = page.getByRole("list", { name: "Summary" });
  await expect(figures.getByText("All of them")).toBeVisible();
  await expect(figures.getByText("Nothing to look at")).toBeVisible();
  await page.getByRole("button", { name: "Refresh" }).click();
  // Still on its way: both tiles say so, the app is not Working, and the old result is shown as old.
  await expect(figures.getByText("Checking")).toHaveCount(2);
  await expect(figures.getByText("All of them")).toHaveCount(0);
  await expect(figures.getByText("Nothing to look at")).toHaveCount(0);
  const movies = page.locator("table.apps tr", { hasText: "movies" });
  await expect(movies).toContainText("Checking");
  await expect(movies).toContainText("was working");
  await expect(movies).not.toContainText("Working");
  // After the last try the row says that it did not answer in time, and the tile counts it.
  test.setTimeout(90_000);
  await expect(async () => {
    await page.clock.fastForward(1600);
    await expect(movies).toContainText("Didn't answer in time", { timeout: 300 });
  }).toPass({ timeout: 60_000 });
  await expect(figures.getByText("1 doesn't answer")).toBeVisible();
  await expect(figures.getByText("not known for 1")).toBeVisible();
  // The row names what was asked, and the sentence says what came of it, not the same words twice.
  const late = page.getByRole("region", { name: "Needs attention" }).getByRole("row").nth(1);
  await expect(late).toContainText("status");
  await expect(late).toContainText("got no answer in time");
  await expect(figures.getByText("Checking")).toHaveCount(0);
});

test("the warnings tile is not fine before the status of MCParr itself has come", async ({
  page,
}) => {
  await fakeHome(page, [SETTLED([row("tv", "sonarr")])]);
  let release: (() => void) | undefined;
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  await page.route(/\/api\/v1\/system\/status$/, async (route) => {
    await held;
    await route.continue();
  });
  await logIn(page);
  const figures = page.getByRole("list", { name: "Summary" });
  await expect(figures.getByText("All of them")).toBeVisible();
  await expect(figures.getByText("Nothing to look at")).toHaveCount(0);
  release?.();
  await expect(figures.getByText("Nothing to look at")).toBeVisible();
});

test("a new token that is not copied is not lost to Back, a link or a reload without a question", async ({
  page,
}) => {
  await fakeHome(page, [SETTLED([row("tv", "sonarr")])]);
  await logIn(page);
  await makeToken(page);
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByLabel("New bearer token")).toBeVisible();
  const asked: string[] = [];
  page.on("dialog", (confirm) => {
    asked.push(confirm.message());
    void confirm.dismiss();
  });
  // A move to another page (Back, Forward, an address typed) asks, and a refusal stays.
  await page.evaluate(() => {
    window.location.hash = "#/activity";
  });
  await expect.poll(() => asked.length).toBe(1);
  expect(asked[0]).toContain("cannot be shown again");
  await expect(page).not.toHaveURL(/activity/);
  await expect(dialog.getByLabel("New bearer token")).toBeVisible();
  // Once the token is marked as saved nothing is asked.
  await dialog.getByLabel("I have saved the token somewhere safe").check();
  await page.evaluate(() => {
    window.location.hash = "#/activity";
  });
  await expect(page).toHaveURL(/#\/activity$/);
  expect(asked.length).toBe(1);
});

async function figureBoxes(page: Page): Promise<{ box: { x: number; y: number; width: number; height: number }; value: number; label: number; line: number }[]> {
  return page.locator(".figures > li").evaluateAll((items) =>
    items.map((item) => {
      const tile = item.firstElementChild as HTMLElement;
      const top = (el: Element | null): number => (el ? el.getBoundingClientRect().top : 0) - tile.getBoundingClientRect().top;
      const r = tile.getBoundingClientRect();
      return {
        box: { x: r.x, y: r.y, width: r.width, height: r.height },
        label: top(tile.querySelector(".figure-label")),
        value: top(tile.querySelector(".figure-value")),
        line: top(tile.querySelector(".figure-line")),
      };
    }),
  );
}

const FIGURE_STATES: Record<string, () => Row[]> = {
  fine: () => [SETTLED([row("tv", "sonarr")])],
  "a warning, so the figure is a button": () => [
    SETTLED(
      [row("tv", "sonarr", { reports: REPORTS(0, 2) })],
      [{ instance: "tv", check: "A", severity: "warning", message: "w", see: "sonarr_status" }],
    ),
  ],
  "an app that does not answer": () => [
    SETTLED([row("tv", "sonarr", { state: "unreachable", version: null })]),
  ],
  checking: () => [
    {
      complete: false,
      checked_at: null,
      instances: [row("tv", "sonarr", { state: "checking", version: null, ms: null })],
      warnings: [],
      setup: [],
    },
  ],
  "a setup note": () => [
    SETTLED([row("tv", "sonarr")], [], [NOTE("tv", "docker_logs", "log_containers")]),
  ],
};

for (const width of [1280, 768, 320]) {
  for (const [name, answers] of Object.entries(FIGURE_STATES)) {
    test(`the four figures have one size and the same baselines: ${name}, ${width} pixels`, async ({
      page,
    }) => {
      await page.setViewportSize({ width, height: 900 });
      await fakeHome(page, answers());
      await logIn(page);
      await expect(page.locator(".figure-value").first()).toBeVisible();
      const tiles = await figureBoxes(page);
      expect(tiles).toHaveLength(4);
      const first = tiles[0];
      if (first === undefined) {
        throw new Error("no figures");
      }
      for (const tile of tiles) {
        expect(Math.abs(tile.box.width - first.box.width), "width").toBeLessThan(1.5);
        // Tiles of one row of the grid share a height; rows may differ from each other.
        for (const other of tiles) {
          if (Math.abs(other.box.y - tile.box.y) < 1) {
            expect(Math.abs(tile.box.height - other.box.height), "height in a row").toBeLessThan(1.5);
          }
        }
        expect(Math.abs(tile.label - first.label), "the label's place").toBeLessThan(1);
        expect(Math.abs(tile.value - first.value), `the value's place ${JSON.stringify(tiles)}`).toBeLessThan(1);
        expect(Math.abs(tile.line - first.line), "the line's place").toBeLessThan(1);
      }
    });
  }
}

const PENDING_MOVIES = {
  complete: false,
  checked_at: null,
  instances: [
    row("tv", "sonarr"),
    row("movies", "radarr", { state: "checking", version: null, ms: null }),
  ],
  warnings: [],
  setup: [],
};

async function pollsUntil(page: Page, fakes: Fakes, count: number): Promise<void> {
  await expect(async () => {
    await page.clock.fastForward(1600);
    expect(fakes.asked.length).toBeGreaterThanOrEqual(count);
  }).toPass({ timeout: 30_000 });
}

test("the old result of an app stays beside Checking through every poll, not only the first", async ({
  page,
}) => {
  await page.clock.install();
  const done = SETTLED([row("tv", "sonarr"), row("movies", "radarr")]);
  const fakes = await fakeHome(page, [done, PENDING_MOVIES]);
  await logIn(page);
  await expect(page.getByRole("list", { name: "Summary" }).getByText("All of them")).toBeVisible();
  await page.getByRole("button", { name: "Refresh" }).click();
  const movies = page.locator("table.apps tr", { hasText: "movies" });
  await expect(movies).toContainText("was working");
  await pollsUntil(page, fakes, 5);
  await expect(movies).toContainText("Checking");
  await expect(movies).toContainText("was working");
});

test("two Refreshes in a row keep the old result of the last answer, with its age", async ({
  page,
}) => {
  test.setTimeout(120_000);
  await page.clock.install();
  const done = SETTLED([row("tv", "sonarr"), row("movies", "radarr")]);
  await fakeHome(page, [done, PENDING_MOVIES]);
  await logIn(page);
  await expect(page.getByRole("list", { name: "Summary" }).getByText("All of them")).toBeVisible();
  const movies = page.locator("table.apps tr", { hasText: "movies" });
  await page.clock.fastForward(5 * 60_000);
  await page.getByRole("button", { name: "Refresh" }).click();
  await expect(movies).toContainText("was working, 5 minutes ago");
  // The page is busy until the last try, then says the app did not answer, and Refresh is there again.
  await expect(async () => {
    await page.clock.fastForward(1600);
    await expect(movies).toContainText("Didn't answer in time", { timeout: 300 });
  }).toPass({ timeout: 60_000 });
  await expect(movies).toContainText(/was working, \d+ minutes? ago/);
  await page.getByRole("button", { name: "Refresh" }).click();
  // Asked again: Checking, and still the result of the last answer that held one.
  await expect(movies).toContainText("Checking");
  await expect(movies).toContainText(/was working, \d+ minutes? ago/);
  await expect(movies).not.toContainText("Working");
});

test("no page is wider than a 320 pixel window with an app that is checking or did not answer", async ({
  page,
}) => {
  test.setTimeout(120_000);
  await page.setViewportSize({ width: 320, height: 800 });
  await page.clock.install();
  const fake = new FakeInstances();
  fake.kind = { ...KIND, icon: "box" };
  fake.instances = ["tv", "movies"].map((name) => ({
    kind: "fakearr",
    name,
    url: "http://192.0.2.10:8989",
    enabled: true,
    credential: {},
    options: {},
    confirmed: true,
  }));
  await fake.install(page);
  const done = SETTLED([row("tv", "fakearr"), row("movies", "fakearr")]);
  const pending = {
    ...PENDING_MOVIES,
    instances: [
      row("tv", "fakearr"),
      row("movies", "fakearr", { state: "checking", version: null, ms: null }),
    ],
  };
  const fakes = await fakeHome(page, [done, pending]);
  await logIn(page);
  await expect(page.getByRole("list", { name: "Summary" }).getByText("All of them")).toBeVisible();
  await page.clock.fastForward(6 * 60_000);
  await page.getByRole("button", { name: "Refresh" }).click();
  const wide = (): Promise<boolean> =>
    page.evaluate(() => document.documentElement.scrollWidth > document.documentElement.clientWidth);
  await expect(page.locator("table.apps")).toContainText("was working");
  expect(await wide()).toBe(false);
  await pollsUntil(page, fakes, 3);
  await expect(page.locator("table.apps")).toContainText("Checking");
  // Until the last try: the row says it did not answer in time.
  await expect(async () => {
    await page.clock.fastForward(1600);
    await expect(page.locator("table.apps")).toContainText("Didn't answer in time", { timeout: 300 });
  }).toPass({ timeout: 60_000 });
  expect(await wide()).toBe(false);
  await page.evaluate(() => {
    window.location.hash = "#/instances";
  });
  await expect(page.locator(".instance-card", { hasText: "movies" })).toBeVisible();
  expect(await wide()).toBe(false);
});

test("an app that accepts and never answers says it didn't answer in time, not that it can't be reached", async ({
  page,
}) => {
  await fakeHome(page, [
    SETTLED([
      row("slow", "radarr", { state: "unreachable", detail: "timed out", ms: 15000, version: null }),
      row("gone", "radarr", { state: "unreachable", detail: "unreachable", version: null }),
    ]),
  ]);
  await logIn(page);
  const apps = page.locator("table.apps");
  await expect(apps.locator("tr", { hasText: "slow" }).getByText("Didn't answer in time")).toBeVisible();
  await expect(apps.locator("tr", { hasText: "slow" }).getByText("Can't be reached")).toHaveCount(0);
  await expect(apps.locator("tr", { hasText: "gone" }).getByText("Can't be reached")).toBeVisible();
  const attention = page.getByRole("region", { name: "Needs attention" });
  await expect(attention.getByRole("row").filter({ hasText: "slow" })).toContainText(
    "MCParr asked and got no answer in time.",
  );
  await expect(attention.getByRole("row").filter({ hasText: "slow" })).not.toContainText("timed out");
  await expect(attention.getByRole("row").filter({ hasText: "gone" })).toContainText("Can't reach it.");
});

test("information alone is good to know and counted as nothing", async ({ page }) => {
  const message = "another server makes the changes";
  await page.route(/\/api\/v1\/system\/status$/, async (route) => {
    const response = await route.fetch();
    const found = (await response.json()) as Row;
    await route.fulfill({
      response,
      json: { ...found, health: [{ key: "writes:lease", severity: "info", message }] },
    });
  });
  await fakeHome(page, [SETTLED([row("tv", "sonarr")])]);
  await logIn(page);
  const listed = page.getByRole("region", { name: "Good to know" });
  await expect(listed.getByRole("row").nth(1)).toContainText(message);
  await expect(listed.getByRole("row").nth(1)).toContainText("info");
  // Nothing is said to be wrong or in need of a fix.
  await expect(listed.getByRole("columnheader", { name: "What to know" })).toBeVisible();
  await expect(listed.getByRole("group", { name: "The list of what is good to know" })).toBeVisible();
  await expect(listed.getByRole("link")).toHaveAccessibleName(/ about MCParr$/);
  await expect(listed).not.toContainText(/wrong|to fix|attention/);
  const figures = page.getByRole("list", { name: "Summary" });
  await expect(figures.getByText("Nothing to look at")).toBeVisible();
  await expect(page.getByTitle(/health messages/)).toHaveCount(0);
});

test("the pause after a restored backup says when it ends and leads to Changes", async ({ page }) => {
  const message = "changes are paused after a restored backup";
  // Another message that has an end says no pause.
  const other = "a value of a short credential is held until a date";
  const health = [
    { key: "writes:restored", severity: "warning", message, until: 1_780_003_600 },
    { key: "short-unsaved-credential:tv", severity: "warning", message: other, until: 1_780_003_600 },
  ];
  await page.route(/\/api\/v1\/system\/status$/, async (route) => {
    const response = await route.fetch();
    const found = (await response.json()) as Row;
    await route.fulfill({ response, json: { ...found, health } });
  });
  await fakeHome(page, [SETTLED([row("tv", "sonarr")])]);
  await logIn(page);
  const rows = page.getByRole("region", { name: "Needs attention" }).getByRole("row");
  await expect(rows).toHaveCount(3);
  await expect(rows.filter({ hasText: other })).not.toContainText("pause");
  const listed = rows.filter({ hasText: message });
  await expect(listed).toContainText(`${message}. The pause ends `);
  await expect(listed).toContainText("2026");
  await expect(listed.getByRole("link", { name: "Changes" })).toHaveAttribute(
    "href",
    "#/settings/changes",
  );
});

test("information is listed after the warnings", async ({ page }) => {
  // The information comes first from the server: the page puts it last.
  const health = [
    { key: "writes:lease", severity: "info", message: "another server makes the changes" },
    { key: "writes:disk", severity: "warning", message: "the disk is nearly full" },
  ];
  await page.route(/\/api\/v1\/system\/status$/, async (route) => {
    const response = await route.fetch();
    const found = (await response.json()) as Row;
    await route.fulfill({ response, json: { ...found, health } });
  });
  await fakeHome(page, [SETTLED([row("tv", "sonarr")])]);
  await logIn(page);
  const rows = page.getByRole("region", { name: "Needs attention" }).getByRole("row");
  await expect(rows.nth(1)).toContainText("the disk is nearly full");
  await expect(rows.nth(2)).toContainText("another server makes the changes");
  const figures = page.getByRole("list", { name: "Summary" });
  await expect(figures.getByText("1 warning", { exact: true })).toBeVisible();
});

const APP_SENTENCES: [string, string, string | null, string][] = [
  ["down", "unreachable", "unreachable", "Can't reach it. Check the address and that it's running."],
  ["cut", "unreachable", "response interrupted", "The connection dropped while it answered."],
  ["denied", "refused", "login rejected", "It refused the key or password."],
  ["keyless", "refused", "request failed (HTTP 401)", "It refused the key or password (HTTP 401)."],
  [
    "other",
    "error",
    "the answer is not in the expected shape: is the address right, or is a login page or a proxy in front of the app?",
    "It answered, but not like this app. Check the address, or a login page or proxy in front.",
  ],
  [
    "moved",
    "error",
    "redirect refused (HTTP 302)",
    "It answered, but not like this app (HTTP 302). Check the address, or a login page or proxy in front.",
  ],
  ["broken", "error", "request failed (HTTP 500)", "It answered with an error (HTTP 500)."],
  ["odd", "error", "unexpected response", "MCParr couldn't check it."],
  ["swapped", "error", "this is Sonarr, not Radarr: check the address and the key", "This is Sonarr, not Radarr: check the address and the key"],
];

test("Needs attention says what is wrong in one plain sentence and keeps the cause", async ({
  page,
}) => {
  await fakeHome(page, [
    SETTLED(
      APP_SENTENCES.map(([name, state, detail]) =>
        row(name, "radarr", { state, detail, version: null }),
      ),
    ),
  ]);
  await logIn(page);
  const attention = page.getByRole("region", { name: "Needs attention" });
  for (const [name, , , sentence] of APP_SENTENCES) {
    await expect(
      attention.getByRole("row").filter({ hasText: name }).getByText(sentence, { exact: true }),
    ).toBeVisible();
  }
});

test("a check's name stays whole beside a long sentence", async ({ page }) => {
  // Only "problem" rows, so that no longer name widens the column.
  const rows = APP_SENTENCES.filter(([, state]) => state === "error");
  await fakeHome(page, [
    SETTLED(
      rows.map(([name, state, detail]) => row(name, "radarr", { state, detail, version: null })),
    ),
  ]);
  await logIn(page);
  const checks = page
    .getByRole("region", { name: "Needs attention" })
    .getByText("problem", { exact: true });
  await expect(checks).toHaveCount(rows.length);
  const lines = await checks.evaluateAll((all) => all.map((one) => one.getClientRects().length));
  expect(new Set(lines)).toEqual(new Set([1]));
});

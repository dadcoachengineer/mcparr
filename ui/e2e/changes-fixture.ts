// Made-up answers for Settings, Changes, the Journal and the token levels, routed in the browser
// to show states a default install does not have. What the server refuses is tested in Python
// (tests/writes/test_web_*.py).

import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import type { Page } from "@playwright/test";

import { expect } from "./test";

export const LONG = "Living room television archive of everything we ever recorded, second copy";

export const CHANGES = {
  revision: "r1",
  has_actions: true,
  enabled: false,
  enabled_until: null as string | null,
  seconds_left: null as number | null,
  time_limit_ended: false,
  offered: [] as { title: string; instances: string[] }[],
  file_in_force: true,
  journal_locked: false,
  record_waiting: false,
  no_lease: false,
  paused_until: null as number | null,
  instances: [
    {
      name: "sonarr",
      label: "sonarr",
      app: "Sonarr",
      enabled: true,
      classes: { local: false },
      actions: [
        {
          name: "sonarr_set_monitored",
          title: "Monitor or unmonitor a series",
          sentence:
            "Monitors or unmonitors one series; Sonarr's automatic checks can then download " +
            "episodes of a series that is monitored.",
          class: "local",
          asks_a_person: false,
          asks_anyway: null as string | null,
          at_once: false,
          on: false,
          in_force: false,
        },
      ],
    },
    {
      name: "sonarr-archive",
      label: LONG,
      app: "Sonarr",
      enabled: true,
      classes: { local: true },
      actions: [
        {
          name: "sonarr_set_monitored",
          title: "Monitor or unmonitor a series",
          sentence: "Monitors or unmonitors one series.",
          class: "local",
          asks_a_person: false,
          asks_anyway: null as string | null,
          at_once: false,
          on: true,
          in_force: false,
        },
      ],
    },
  ],
  confirmers: [] as {
    name: string;
    title: string;
    app: string;
    confirmer: string;
    asks_anyway: string | null;
    at_once: { asks: boolean; line: string } | null;
  }[],
  all_person: false,
  limits: [
    ["local.per_hour", 60, 0, 10000],
    ["local.per_day", 300, 0, 100000],
    ["preview_per_hour", 300, 0, 10000],
    ["cooldown_minutes", 10, 1, 1440],
    ["pause_minutes", 60, 1, 1440],
    ["preview_minutes", 5, 1, 30],
    ["journal_retention_days", 90, 30, 3650],
  ].map(([key, value, min, max]) => ({
    key,
    value,
    state: "default",
    in_force: value,
    default: value,
    min,
    max,
  })),
  problems: [] as string[],
  tokens_allowed: 0,
  search_token_missing: false,
};

const step = (event: string, more: Record<string, unknown> = {}) => ({
  time: 1_780_000_000,
  event,
  outcome: null,
  token_id: "k3m9q2xa",
  token: "living-room",
  tier: "local",
  client: "example-client 1.0",
  address: "192.0.2.10",
  tool: "sonarr_set_monitored",
  title: "Monitor or unmonitor a series",
  instance: "sonarr",
  class: "local",
  target: "A Made Up Show (2019)",
  plan: "monitored: yes -> no",
  confirmed_by: "model-token",
  latency_ms: null,
  status: null,
  detail: null,
  ...more,
});

const LONG_TARGET =
  "The Extraordinarily Long and Entirely Invented Chronicle of a Series Nobody Ever Made (2021)";

export const ENTRIES = [
  {
    id: 9,
    attempt: "a3",
    needs_look: true,
    steps: [
      step("sending", { target: LONG_TARGET }),
      step("settled", { target: LONG_TARGET, outcome: "unknown", status: 504, latency_ms: 30000 }),
    ],
  },
  {
    id: 7,
    attempt: "a2",
    needs_look: false,
    steps: [
      step("sending"),
      step("settled", { outcome: "applied", status: 202, latency_ms: 184 }),
    ],
  },
  {
    id: 5,
    attempt: null,
    needs_look: false,
    steps: [
      step("config", {
        token_id: null,
        token: null,
        tier: null,
        client: "admin",
        tool: null,
        title: null,
        instance: null,
        class: null,
        target: null,
        confirmed_by: null,
        plan: "writes.enabled: on -> not set; writes.limits.local.per_hour: not set -> 20; "
          + "writes.instance_is.sonarr: not set -> sonarr 0123456789ab",
        detail: "source: web",
      }),
    ],
  },
  {
    id: 4,
    attempt: "a1",
    needs_look: false,
    steps: [step("refused", { confirmed_by: null, detail: "limit" })],
  },
];

// As the server says it.
export const PRUNE_HELD =
  "Old changes were not removed from the record: there are so many that they wait for your " +
  "confirmation on the Journal page.";

export const JOURNAL = {
  entries: ENTRIES,
  next_before: null as number | null,
  events: ["sending", "settled", "refused", "config"],
  to_look_at: true,
  labels: { sonarr: "sonarr" },
  names: { sonarr: "Sonarr" } as Record<string, string>,
  actions: {
    sonarr_set_monitored: {
      title: "Monitor or unmonitor a series",
      app: "Sonarr",
      class: "local",
      at_once: false,
    },
    radarr_change_tags: {
      title: "Change a movie's tags",
      app: "Radarr",
      class: "local",
      at_once: false,
    },
  },
  state: null as { kind: string; revision?: string } | null,
  prune_held: null as string | null,
};

// Long names, as long as the server takes, with and without a place to break at.
const longName = (n: number): string => `container-${n}-${"x".repeat(80)}`;
export const manyNames = (n: number): string[] =>
  Array.from({ length: n }, (_, at) => (at % 2 === 0 ? longName(at) : `app-${at}`));

// The table of odd names that the server's tests read too (tests/writes/test_web_lists.py).
export const ODD = JSON.parse(
  readFileSync(join(dirname(fileURLToPath(import.meta.url)), "odd-names.json"), "utf8"),
) as {
  names: { line: string; sent: string; taken: boolean }[];
  pairs: { allowed: string; protected: string; same: boolean }[];
  fold: Record<string, string>;
};

// The server's table of casefold, as far as these tests need it.
const FOLD = {
  ...Object.fromEntries(Array.from("ABCDEFGHIJKLMNOPQRSTUVWXYZ", (c) => [c, c.toLowerCase()])),
  ...ODD.fold,
};

const RESTART = {
  name: "docker_restart_container",
  title: "Restart a container",
  sentence: "Restarts one container.",
  class: "local",
  asks_a_person: true,
  asks_anyway: null as string | null,
  on: true,
  in_force: false,
};

// A build that has a change of tags and a restart, on a Docker instance with a long name. Every
// switch the lists hang on is on.
export const LISTS = {
  ...CHANGES,
  enabled: true,
  fold: FOLD,
  instances: [
    // One Sonarr, with a change of tags that is on, so that the tag lists stand in one place.
    { ...CHANGES.instances[1]!, name: "sonarr", label: "sonarr" },
    {
      name: "docker",
      label: "docker",
      app: "Docker",
      enabled: true,
      classes: { local: true },
      actions: [RESTART],
    },
  ],
  confirmers: [
    {
      name: "docker_restart_container",
      title: "Restart a container",
      app: "Docker",
      confirmer: "person",
      asks_anyway: null as string | null,
      at_once: null,
    },
  ],
  tags: {
    apps: ["qBittorrent", "Sonarr"],
    actions: ["sonarr_set_monitored"],
    readable: true,
    allowed: ["keep", "extra"],
    protected: ["pinned"],
  },
  containers: [
    {
      name: "docker",
      label: "docker",
      app: "Docker",
      enabled: true,
      readable: true,
      proxy: ["front-proxy"],
      actions: ["docker_restart_container"],
      restart_actions: ["docker_restart_container"],
      restartable: ["player", "indexer"],
      safe_to_bounce: ["player"],
      essential: ["database"],
      // No media server is set up, so nothing is said of one.
      media: [] as { name: string; label: string; enabled: boolean; containers: string[] }[],
      media_broken: [] as string[],
    },
  ],
};

// The same with two media servers, and a tie to one that is gone.
export const TIED = {
  ...LISTS,
  containers: [
    {
      ...LISTS.containers[0]!,
      restartable: ["player", "indexer", "films"],
      media: [
        { name: "plex", label: "Living room", enabled: true, containers: ["player"] },
        { name: "jellyfin", label: "jellyfin", enabled: false, containers: ["films"] },
      ],
      media_broken: ["indexer"],
    },
  ],
};

// Every app of the page, opened, and Advanced.
export async function openAll(page: Page): Promise<void> {
  await expect(page.getByRole("switch", { name: "Allow changes" })).toBeVisible();
  for (const part of await page.locator("details.change-app, details.advanced").all()) {
    if ((await part.getAttribute("open")) === null) {
      await part.locator(":scope > summary").click();
      await expect(part).toHaveAttribute("open", "");
    }
  }
}

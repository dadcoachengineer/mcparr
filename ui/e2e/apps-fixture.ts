import type { Page, Route } from "@playwright/test";

// Made-up data for the Tools and Masking page: apps with tools and kinds of value, served in place
// of /api/v1/apps, so the page can be tested with 23 or 40 apps and no live service. Names are the
// apps' proper names; everything else (counts, descriptions, instances) is invented.

type Json = Record<string, unknown>;

export const KINDS: Record<string, Json> = {
  address: {
    kind: "address",
    title: "Addresses",
    covers: "IP addresses and host names",
    what: "IP addresses and host names",
    note: null,
    default: "mask",
  },
  email: {
    kind: "email",
    title: "Email addresses",
    covers: "The email addresses of the app's users and contacts",
    what: "email addresses",
    note: null,
    default: "mask",
  },
  user_name: {
    kind: "user_name",
    title: "User names",
    covers: "Login names MCParr holds",
    what: "login names",
    note: null,
    default: "mask",
  },
  file_path: {
    kind: "file_path",
    title: "File paths",
    covers: "Folders and file names on disk",
    what: "file paths",
    note: "Paths in free text are found by their shape, as a best effort, so one in an unusual form may be missed.",
    default: "show",
  },
  tracker_name: {
    kind: "tracker_name",
    title: "Tracker names",
    covers: "A tracker's name or host",
    what: "tracker names",
    note: null,
    default: "show",
  },
};

export const NAMES = [
  "Sonarr",
  "Radarr",
  "Bazarr",
  "Prowlarr",
  "Recyclarr",
  "qBittorrent",
  "qbit_manage",
  "autobrr",
  "FlareSolverr",
  "MouseHole",
  "Threadfin",
  "Plex",
  "Tautulli",
  "Seerr",
  "Maintainerr",
  "Kometa",
  "Tdarr",
  "Calibre-Web",
  "ReadMeABook",
  "Shelfmark",
  "OpenAudible",
  "Docker",
  "Uptime Kuma",
];

export interface Fake {
  tools: Json[];
  apps: Json[];
  shared: Json[];
  default: "enabled" | "disabled";
  revision: string;
  problems: Json[];
}

function tool(kind: string, name: string, override: string | null, withRequest: boolean): Json {
  return {
    name,
    title: name,
    description: `Shows ${name.replace(/_/g, " ")} for ${kind}, as the app reports it.`,
    service: kind,
    enabled: override !== "disabled",
    override,
    has_instance: true,
    reads_file: !withRequest,
    requests: withRequest
      ? [
          {
            kind,
            name: "status",
            method: "GET",
            path: `/api/v1/${name}`,
            fixed_query: {},
            free_query: ["page"],
            auth_query: [],
            body: "none",
            fixed_body: {},
            free_body: [],
            empty_arrays: [],
            fixed_arrays: {},
            json_body: null,
            auth_body: [],
          },
        ]
      : [],
  };
}

// `count` apps, the first few named as the real ones are, each with 3 tools and 2 to 4 kinds of
// value. Every sixth app has no instance, and one shows addresses (more than its default).
export function makeFake(count: number): Fake {
  const apps: Json[] = [];
  for (let at = 0; at < count; at += 1) {
    const title = NAMES[at] ?? `Fakeapp ${at + 1}`;
    const kind = title.toLowerCase().replace(/[^a-z0-9]/g, "");
    const names = ["status", "queue", "history"].map((part) => `${kind}_${part}`);
    const values = [KINDS["address"], KINDS["file_path"], KINDS["tracker_name"], KINDS["email"]]
      .slice(0, 2 + (at % 3))
      .map((value) => ({
        ...value,
        current: at === 5 && value?.["kind"] === "address" ? "show" : value?.["default"],
      }));
    apps.push({
      kind,
      title,
      instances: at % 6 === 5 ? 0 : 1,
      has_values: true,
      values,
      tools: names.map((name, index) => tool(kind, name, null, !(at === 15 && index === 0))),
    });
  }
  // As the server lists them: by shown name, without regard to case.
  apps.sort((a, b) => String(a["title"]).localeCompare(String(b["title"]), "en", { sensitivity: "base" }));
  return {
    tools: [],
    apps,
    shared: [tool("stack", "stack_find", null, true), tool("stack", "stack_health", null, true)],
    default: "enabled",
    revision: "r1",
    problems: [],
  };
}

export interface Served {
  fake: Fake;
  puts: Json[];
  gets: number;
  // While set, a PUT waits for it before it is answered.
  hold: Promise<void> | null;
}

// Serves the fake for GET and records each PUT. A PUT answers with the fake unchanged, so a test
// that wants the saved state sets `fake` first.
export async function serve(page: Page, fake: Fake): Promise<Served> {
  const served: Served = { fake, puts: [], gets: 0, hold: null };
  await page.route(/\/api\/v1\/apps$/, async (route: Route) => {
    const request = route.request();
    if (request.method() === "PUT") {
      served.puts.push(request.postDataJSON() as Json);
      if (served.hold !== null) {
        await served.hold;
      }
    } else {
      served.gets += 1;
    }
    const { tools: _unused, ...body } = served.fake;
    await route.fulfill({ contentType: "application/json", json: body });
  });
  return served;
}

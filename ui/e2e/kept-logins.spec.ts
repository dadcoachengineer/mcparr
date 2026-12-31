import type { Page } from "@playwright/test";

import { FakeInstances, logIn } from "./fake-api";
import { expect, test } from "./test";

// Opening an app and pressing Save changes nothing (#682), for every kind of app. The list of
// kinds, and which parts each may have stored, are the real server's, so a new kind is covered
// with no change here. The instances and the save are the fake's: nothing is written or sent.

const URL = "http://192.0.2.10:8989";

type Json = Record<string, unknown>;

interface RealKind {
  name: string;
  title: string;
  url_required: boolean;
  credential_parts: { name: string }[];
  options: { properties?: Record<string, { type?: string; default?: unknown }>; required?: string[] };
}

interface Case {
  title: string;
  // As the page lists it, and what a Save of it must send.
  instance: Json;
  sent: Json;
}

// Every set of an app's parts, none and all of them too.
function subsets(parts: string[]): string[][] {
  return parts.reduce<string[][]>(
    (sets, part) => [...sets, ...sets.map((set) => [...set, part])],
    [[]],
  );
}

// The sets the server takes. It is asked with its check, which writes and sends nothing.
// A set it refuses has a problem at the credential.
async function legalSets(page: Page, kind: RealKind): Promise<string[][]> {
  const session = (await (await page.request.get("api/v1/session")).json()) as Json;
  const headers = {
    origin: new globalThis.URL(page.url()).origin,
    "x-csrf-token": String(session["csrf_token"]),
  };
  const legal: string[][] = [];
  for (const parts of subsets(kind.credential_parts.map((part) => part.name))) {
    const credential = Object.fromEntries(
      parts.map((part) => [part, { source: "stored", value: "fake-value-0000" }]),
    );
    const instance = {
      kind: kind.name,
      name: "probe",
      credential,
      options: {},
      ...(kind.url_required ? { url: URL } : {}),
    };
    const answer = await page.request.post("api/v1/instances/check", {
      headers,
      data: { instance, saving: false },
    });
    expect([200, 400], `${kind.name}: the check answered`).toContain(answer.status());
    const { problems = [] } = (await answer.json()) as { problems?: { field: string }[] };
    // A refusal that names no field could be of the credential, so it is not taken as accepted.
    expect(answer.status() === 200 || problems.length > 0, `${kind.name}: fields named`).toBe(true);
    // Another refusal, such as of an option, leaves the set of parts accepted.
    if (!problems.some((problem) => problem.field === "credential")) {
      legal.push(parts);
    }
  }
  expect(legal.length, `${kind.name} takes some set of parts`).toBeGreaterThan(0);
  return legal;
}

// Options as config.yaml might hold them: each with a default, and each that is required.
function optionsOf(kind: RealKind): Json {
  const made: Json = {};
  const standIns: Record<string, unknown> = {
    boolean: true,
    integer: 1,
    number: 1,
    array: [],
    object: {},
  };
  for (const [name, property] of Object.entries(kind.options.properties ?? {})) {
    if (property.default !== undefined && property.default !== null) {
      made[name] = property.default;
    } else if (kind.options.required?.includes(name)) {
      made[name] = standIns[property.type ?? ""] ?? "fake";
    }
  }
  return made;
}

const SOURCES: Record<string, (part: string) => { view: Json; sent: Json }> = {
  stored: () => ({ view: { source: "stored", set: true }, sent: { source: "stored" } }),
  env: (part) => {
    const source = { source: "env", env: `FAKE_${part.toUpperCase()}` };
    return { view: source, sent: source };
  },
  file: (part) => {
    const source = { source: "file", file: `/fake/${part}`, format: "dotenv", key: "FAKE_KEY" };
    return { view: source, sent: source };
  },
};

// Each set stored, from variables, from files and, where it has two parts, one of them stored.
function sourcesFor(parts: string[]): string[][] {
  if (parts.length === 0) {
    return [[]];
  }
  const same = ["stored", "env", "file"].map((source) => parts.map(() => source));
  return parts.length === 1 ? same : [...same, parts.map((_, i) => (i === 0 ? "stored" : "env"))];
}

async function casesFor(page: Page, kinds: RealKind[]): Promise<Case[]> {
  const cases: Case[] = [];
  // Proof that the refused sets are left out, on the two kinds of rule there are.
  const known: Record<string, string> = {
    qbittorrent: "api_key | password+username",
    transmission: " | password+username",
  };
  for (const kind of kinds) {
    const legal = await legalSets(page, kind);
    if (kind.name in known) {
      const sets = legal.map((parts) => [...parts].sort().join("+")).sort();
      expect(sets.join(" | "), kind.name).toBe(known[kind.name]);
      delete known[kind.name];
    }
    for (const parts of legal) {
      for (const sources of sourcesFor(parts)) {
        const name = `case-${String(cases.length).padStart(3, "0")}`;
        const made = parts.map((part, i) => [part, SOURCES[sources[i] ?? ""]!(part)] as const);
        // A switched-off app keeps its login too.
        const enabled = sources[0] !== "env";
        const shared = {
          kind: kind.name,
          name,
          friendly_name: `${kind.name} ${name}`,
          enabled,
          options: optionsOf(kind),
          ...(kind.url_required ? { url: URL } : {}),
        };
        cases.push({
          title: `${kind.name}: ${parts.map((p, i) => `${p} ${sources[i]}`).join(", ") || "no login"}`,
          instance: {
            url: null,
            ...shared,
            app: kind.title,
            label: shared.friendly_name,
            credential: Object.fromEntries(made.map(([part, source]) => [part, source.view])),
            confirmed: true,
          },
          sent: {
            ...shared,
            credential: Object.fromEntries(made.map(([part, source]) => [part, source.sent])),
          },
        });
      }
    }
  }
  expect(Object.keys(known), "kinds not seen").toEqual([]);
  return cases;
}

for (const mode of ["basic", "advanced"] as const) {
  test(`every kind of app is saved unchanged with what it had, in ${mode} mode`, async ({
    page,
  }) => {
    test.setTimeout(120_000);
    await logIn(page);
    const answer = await page.request.get("api/v1/kinds");
    const { kinds } = (await answer.json()) as { kinds: RealKind[] };
    expect(kinds.length).toBeGreaterThan(1);
    const cases = await casesFor(page, kinds);

    const fake = new FakeInstances();
    const [first, ...rest] = kinds as unknown as Json[];
    fake.kind = first!;
    fake.moreKinds = rest;
    fake.instances = cases.map((item) => item.instance);
    await fake.install(page);
    await page.evaluate((advanced) => {
      window.localStorage.setItem("mcparr.instances.advanced", String(advanced));
    }, mode === "advanced");
    await page.goto("./#/instances");
    await page.reload();

    const dialog = page.getByRole("dialog");
    for (const item of cases) {
      const before = fake.writes().length;
      await page.locator("button.instance-card", { hasText: String(item.instance["name"]) }).click();
      await expect(dialog.locator(".removal-warning"), item.title).toBeEmpty();
      await dialog.getByRole("button", { name: "Save" }).click();
      await expect(dialog, item.title).toBeHidden();
      expect(fake.writes().length, item.title).toBe(before + 1);
      const write = fake.writes()[before];
      expect(write?.path, item.title).toBe(`instances/${String(item.instance["name"])}`);
      expect(write?.body?.["instance"], item.title).toEqual(item.sent);
    }
  });
}

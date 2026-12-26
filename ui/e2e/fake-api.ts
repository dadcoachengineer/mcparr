import type { Page, Request } from "@playwright/test";

// The pages that edit instances are tested against a fake of the instance API, routed in the
// browser, so a Test never reaches a real app and the kinds stay fixed. Login and the session stay
// real. The fake keeps the real server's rules where the page depends on them
// (src/mcparr/web/api.py): a stale revision is a 409; no request carries a password, and one that
// does is a 400, as the server refuses an unknown field; a Save confirms the address it writes,
// except for an unconfirmed instance saved as it was (changed by hand in config.yaml), which only
// the confirm request confirms; a Test sends the credential and confirms nothing.
//
// It does not run the server's checks of a draft (parse_draft), so a value the server would
// refuse with a 400 is accepted here. Tests of those rules run against the real server, in Python.

export const PASSWORD = "e2e-fake-password-0000";

export interface Call {
  method: string;
  path: string;
  body: Record<string, unknown> | null;
}

export const KIND = {
  name: "fakearr",
  title: "fakearr",
  icon: "box",
  group: "Other",
  group_rank: 5,
  also: [] as string[],
  url_note: null as string | null,
  url_required: true,
  credential_parts: [
    { name: "username", label: "User name", required: false, secret: false },
    { name: "api_key", label: "API key", required: true, secret: true },
  ],
  alternatives: [] as string[][],
  options: {
    type: "object",
    title: "FakeOptions",
    properties: {
      timeout: { type: "integer", title: "Timeout", default: 30 },
      ratio: { type: "number", title: "Ratio" },
      mode: { $ref: "#/$defs/Mode", default: "fast" },
      verbose: { type: "boolean", title: "Verbose", default: false },
      retries: { anyOf: [{ type: "integer" }, { type: "null" }], title: "Retries", default: 3 },
      label: { type: "string", title: "Label", default: "fake" },
    },
    $defs: { Mode: { type: "string", title: "Mode", enum: ["fast", "slow"] } },
  },
  testable: true,
};

type Json = Record<string, unknown>;

export class FakeInstances {
  readonly calls: Call[] = [];
  kind: Json = KIND;
  // More kinds, after it, for the kind picker's tests.
  moreKinds: Json[] = [];
  instances: Json[] = [];
  revision = "r1";
  testDetail = "unreachable";
  // The credential's login was rejected before; a retry clears it (#46).
  loginWithheld = false;
  // What the app's names are, by instance, for an option chosen from a list (#503): the names, or
  // the reason they cannot be read.
  // Set to false to have every save answer ``applied: false``.
  applied: boolean | undefined = undefined;
  choices: Record<
    string,
    | { names: string[]; items?: { name: string; media: boolean; stopped: boolean }[] }
    | { error: string }
  > = {};
  // How long a retry's answer takes, so a test can press keys while it is in flight.
  retryDelayMs = 0;
  // The refusal the next Save or Test gets, as the server words it (#558): a status and a body.
  refuse: { status: number; body: Json } | null = null;
  // Holds a refusal until it resolves, so a test can change the form before it comes back.
  refuseGate: Promise<void> | null = null;
  // What a check of a container's log answers (#480), by container: the counts, or a failure. A
  // container with no entry is not found. ``logCheckGate``, if set, holds every answer until it
  // resolves, so a test can look at the page while a check runs.
  logChecks: Record<string, Json> = {};
  logCheckGate: Promise<void> | null = null;

  async install(page: Page): Promise<void> {
    await page.route(
      /\/api\/v1\/(kinds|instances)(\/[^?]*)?(\?.*)?$/,
      async (route) => {
        const request = route.request();
        const path = new URL(request.url()).pathname.replace(
          /^.*\/api\/v1\//,
          "",
        );
        const call: Call = {
          method: request.method(),
          path,
          body: parseBody(request),
        };
        this.calls.push(call);
        if (call.body?.["retry_login"] === true && this.retryDelayMs > 0) {
          await new Promise((resolve) =>
            setTimeout(resolve, this.retryDelayMs),
          );
        }
        if (this.refuse !== null && this.refuseGate !== null && call.method !== "GET") {
          await this.refuseGate;
        }
        if (
          /^instances\/[^/]+\/log-check$/.test(call.path) &&
          this.logCheckGate !== null
        ) {
          await this.logCheckGate;
        }
        const [status, answer, headers] = this.answer(call);
        // What the server says of a save that is written and not yet in force (#530).
        const body =
          this.applied !== undefined &&
          call.method !== "GET" &&
          status < 300 &&
          answer !== null &&
          typeof answer === "object"
            ? { ...(answer as object), applied: this.applied }
            : answer;
        await route.fulfill({
          status,
          contentType: "application/json",
          headers,
          body: JSON.stringify(body),
        });
      },
    );
  }

  private find(name: unknown): Json | undefined {
    return this.instances.find((instance) => instance["name"] === name);
  }

  // The server's rule (_unbound in src/mcparr/web/instances.py): a Save leaves an unconfirmed
  // instance unconfirmed when the draft changes none of its name, address or credential sources.
  private leavesAsSaved(before: Json | undefined, draft: Json): boolean {
    if (before === undefined || before["confirmed"] === true) {
      return false;
    }
    if (before["url"] !== draft["url"] || before["name"] !== draft["name"]) {
      return false;
    }
    const was = before["credential"] as Record<string, Json>;
    const now = draft["credential"] as Record<string, Json>;
    return Object.entries(now).every(([part, source]) => {
      const old = was[part];
      if (old === undefined || old["source"] !== source["source"]) {
        return false;
      }
      return source["source"] === "env"
        ? old["env"] === source["env"]
        : source["source"] !== "file" ||
            (old["file"] === source["file"] && (old["key"] ?? null) === (source["key"] ?? null));
    });
  }

  private answer(call: Call): [number, unknown, Record<string, string>] {
    if (/^instances\/[^/]+\/log-check$/.test(call.path)) {
      const found = this.logChecks[String(call.body?.["container"])];
      if (found === undefined) {
        return [404, { error: "Docker has no container of that name" }, {}];
      }
      return typeof found["fail"] === "number"
        ? [found["fail"], { error: found["error"] }, {}]
        : [200, found, {}];
    }
    if (
      this.refuse !== null &&
      call.method !== "GET" &&
      !call.path.endsWith("/confirm")
    ) {
      const refusal = this.refuse;
      this.refuse = null;
      return [refusal.status, refusal.body, {}];
    }
    // The check of a form the page cannot send as it is (#619): nothing is written.
    if (call.path === "instances/check") {
      return [200, {}, {}];
    }
    if (call.method === "GET" && call.path === "kinds") {
      return [200, { kinds: [this.kind, ...this.moreKinds] }, {}];
    }
    if (call.method === "GET" && /^instances\/[^/]+\/choices\/[^/]+$/.test(call.path)) {
      const name = decodeURIComponent(call.path.split("/")[1] ?? "");
      const found = this.choices[name];
      if (found === undefined || "error" in found) {
        return [200, { names: null, reason: "unreachable", error: found?.error ?? "no answer" }, {}];
      }
      const items =
        found.items ?? found.names.map((n) => ({ name: n, media: false, stopped: false }));
      return [200, { names: items.map((i) => i.name), items }, {}];
    }
    if (call.method === "GET" && call.path === "instances") {
      return [
        200,
        { revision: this.revision, instances: this.instances.map((i) => ({ app: "fakearr", ...i })) },
        {},
      ];
    }
    if (call.body !== null && "password" in call.body) {
      return [400, { error: "the body must not carry a password" }, {}];
    }
    const isTest = call.path === "instances/test";
    if (!isTest && call.body?.["revision"] !== this.revision) {
      return [409, { error: "config.yaml changed since this page loaded" }, {}];
    }
    if (call.method === "POST" && call.path.endsWith("/confirm")) {
      const name = decodeURIComponent(
        call.path.replace(/^instances\//, "").replace(/\/confirm$/, ""),
      );
      const found = this.find(name);
      if (found === undefined) {
        return [404, { error: "not found" }, {}];
      }
      const view = { ...found, confirmed: true };
      this.instances = this.instances.map((i) => (i["name"] === name ? view : i));
      return [200, { instance: view }, {}];
    }
    if (call.method === "DELETE") {
      const name = decodeURIComponent(call.path.replace("instances/", ""));
      this.instances = this.instances.filter((instance) => instance["name"] !== name);
      return [200, { revision: this.bump() }, {}];
    }
    if (isTest) {
      if (call.body?.["retry_login"] === true) {
        this.loginWithheld = false;
        return [200, { state: "ok", version: "1.0", detail: null, login_withheld: false }, {}];
      }
      const result = { state: "error", version: null, detail: this.testDetail };
      return [200, { ...result, login_withheld: this.loginWithheld }, {}];
    }
    const draft = call.body?.["instance"] as Json;
    const original = call.method === "PUT" ? decodeURIComponent(call.path.slice(10)) : null;
    const before = original === null ? undefined : this.find(original);
    const confirmed = !this.leavesAsSaved(before, draft);
    const credential = viewOf(draft["credential"] as Record<string, Json>);
    // The server keeps no friendly name that is blank, and shows it as it is.
    const friendly = String(draft["friendly_name"] ?? "").trim();
    const view: Json = {
      ...draft,
      friendly_name: friendly === "" ? null : friendly,
      label: friendly === "" ? null : friendly,
      credential,
      confirmed,
    };
    this.instances = [
      ...this.instances.filter((i) => i["name"] !== draft["name"] && i["name"] !== original),
      view,
    ];
    return [call.method === "POST" ? 201 : 200, { revision: this.bump(), instance: view }, {}];
  }

  private bump(): string {
    this.revision = `r${Number(this.revision.slice(1)) + 1}`;
    return this.revision;
  }

  // What would change something or send something to an app: not the check of a form.
  writes(): Call[] {
    return this.calls.filter((call) => call.method !== "GET" && call.path !== "instances/check");
  }
}

// What the server shows of each credential source: a stored value only as set.
function viewOf(credential: Record<string, Json>): Record<string, Json> {
  return Object.fromEntries(
    Object.entries(credential).map(([part, source]) => {
      switch (source["source"]) {
        case "stored":
          return [part, { source: "stored", set: true }];
        case "env":
          return [part, { source: "env", env: source["env"] }];
        default:
          return [part, { ...source, key: source["key"] ?? null }];
      }
    }),
  );
}

function parseBody(request: Request): Json | null {
  const text = request.postData();
  return text === null ? null : (JSON.parse(text) as Json);
}

export async function logIn(page: Page): Promise<void> {
  await page.goto("./");
  await page.getByLabel("Username").fill("admin");
  await page.getByLabel("Password", { exact: true }).fill(PASSWORD);
  await page.getByRole("button", { name: "Log in" }).click();
  await page.getByRole("heading", { name: "Home" }).waitFor();
}

let madeNames = 0;

// A name no other test of this run used: the tokens of one run share a server.
export function tokenName(prefix = "e2e"): string {
  madeNames += 1;
  return `${prefix}-${Date.now().toString(36).slice(-5)}${madeNames}`;
}

// Opens the token dialog on Home, names the token, and makes it. Returns the token as shown.
export async function makeToken(page: Page, name: string = tokenName()): Promise<string> {
  await page.getByRole("button", { name: "Make a token" }).first().click();
  const dialog = page.getByRole("dialog");
  await dialog.getByLabel("Name").fill(name);
  await dialog.getByRole("button", { name: "Make the token" }).click();
  const shown = dialog.getByLabel("New bearer token");
  await shown.waitFor();
  return (await shown.textContent()) ?? "";
}

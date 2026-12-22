import type { Page, Request } from "@playwright/test";

// The pages that edit instances are tested against a fake of the instance API, routed in the
// browser, so a Test never reaches a real app and the kinds stay fixed. Login and the session stay
// real. The fake keeps
// the real server's rules where the page depends on them (src/mcparr/web/api.py): a stale revision
// is a 409; the password is asked for (403, password_required) only for a new instance, a new name
// or URL, or a Test of an address not yet confirmed; a wrong one is a 403; too many is a 429.
//
// It is stricter than the server in two ways, which the tests rely on and which are safe (#27): it
// asks for the password on any change to the URL's text and for every new instance, where the
// server compares origins and asks only when a credential would go somewhere it has not; and it
// does not run the server's checks of a draft (parse_draft), so a value the server would refuse
// with a 400 is accepted here. Tests of those rules run against the real server, in Python.

export const PASSWORD = "e2e-fake-password-0000";

export interface Call {
  method: string;
  path: string;
  body: Record<string, unknown> | null;
}

export const KIND = {
  name: "fakearr",
  title: "fakearr",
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
  // The credential's login was rejected before; a retry the password confirms clears it (#46).
  loginWithheld = false;
  // How long a retry's answer takes, so a test can press keys while it is in flight.
  retryDelayMs = 0;
  rateLimited = false;
  // The draft of the last Test the password confirmed: a Save of the same draft needs no second
  // password, once (TestConfirmations in src/mcparr/web/instances.py).
  private confirmedTest: string | null = null;

  async install(page: Page): Promise<void> {
    await page.route(/\/api\/v1\/(kinds|instances)(\/[^?]*)?(\?.*)?$/, async (route) => {
      const request = route.request();
      const path = new URL(request.url()).pathname.replace(/^.*\/api\/v1\//, "");
      const call: Call = { method: request.method(), path, body: parseBody(request) };
      this.calls.push(call);
      if (call.body?.["retry_login"] === true && this.retryDelayMs > 0) {
        await new Promise((resolve) => setTimeout(resolve, this.retryDelayMs));
      }
      const [status, body, headers] = this.answer(call);
      await route.fulfill({
        status,
        contentType: "application/json",
        headers,
        body: JSON.stringify(body),
      });
    });
  }

  private find(name: unknown): Json | undefined {
    return this.instances.find((instance) => instance["name"] === name);
  }

  // The server's rule (plan_save and plan_test in src/mcparr/web/instances.py): every credential
  // must already be confirmed for the address. A stored value counts only if the instance keeps
  // its name, its address and that part as stored; an environment variable or a file counts if
  // the instance already named it for that address. A new instance always asks.
  private needsPassword(call: Call, before: Json | undefined): boolean {
    const draft = call.body?.["instance"] as Json;
    if (before === undefined || before["confirmed"] !== true) {
      return true;
    }
    if (before["url"] !== draft["url"] || before["name"] !== draft["name"]) {
      return true;
    }
    const was = before["credential"] as Record<string, Json>;
    const now = draft["credential"] as Record<string, Json>;
    return Object.entries(now).some(([part, source]) => {
      const old = was[part];
      if (old === undefined || old["source"] !== source["source"]) {
        return true;
      }
      // A file reference's identity is its path and key (config.FileReference.identity).
      return source["source"] === "env"
        ? old["env"] !== source["env"]
        : source["source"] === "file" &&
            (old["file"] !== source["file"] || (old["key"] ?? null) !== (source["key"] ?? null));
    });
  }

  private before(call: Call): Json | undefined {
    if (call.path === "instances/test") {
      return this.find(call.body?.["original"]);
    }
    return call.method === "PUT"
      ? this.find(decodeURIComponent(call.path.replace("instances/", "")))
      : undefined;
  }

  private answer(call: Call): [number, unknown, Record<string, string>] {
    if (call.method === "GET" && call.path === "kinds") {
      return [200, { kinds: [this.kind, ...this.moreKinds] }, {}];
    }
    if (call.method === "GET" && call.path === "instances") {
      return [200, { revision: this.revision, instances: this.instances }, {}];
    }
    const isTest = call.path === "instances/test";
    if (!isTest && call.body?.["revision"] !== this.revision) {
      return [409, { error: "config.yaml changed since this page loaded" }, {}];
    }
    if (call.method === "DELETE") {
      const name = decodeURIComponent(call.path.replace("instances/", ""));
      this.instances = this.instances.filter((instance) => instance["name"] !== name);
      return [200, { revision: this.bump() }, {}];
    }
    const password = call.body?.["password"];
    const draftText = JSON.stringify(call.body?.["instance"]);
    const tested = !isTest && this.confirmedTest === draftText;
    if (tested) {
      this.confirmedTest = null;
    }
    // A retry of a rejected login always asks for the password, as the server does.
    const retry = isTest && call.body?.["retry_login"] === true;
    const needed = !tested && (retry || this.needsPassword(call, this.before(call)));
    if (needed) {
      if (password === undefined) {
        const error = retry
          ? "trying a rejected login again needs your password"
          : "sending a credential to a new address needs your password";
        return [403, { error, password_required: true }, {}];
      }
      if (this.rateLimited) {
        const error = "too many failed logins; try again later";
        return [429, { error }, { "Retry-After": "120" }];
      }
      if (password !== PASSWORD) {
        return [403, { error: "the password is wrong", password_required: true }, {}];
      }
    }
    if (isTest) {
      // Only a Test the password confirmed counts (it got here past the checks above).
      if (needed) {
        this.confirmedTest = draftText;
      }
      if (retry) {
        this.loginWithheld = false;
        return [200, { state: "ok", version: "1.0", detail: null, login_withheld: false }, {}];
      }
      const result = { state: "error", version: null, detail: this.testDetail };
      return [200, { ...result, login_withheld: this.loginWithheld }, {}];
    }
    const draft = call.body?.["instance"] as Json;
    const credential = viewOf(draft["credential"] as Record<string, Json>);
    const view: Json = { ...draft, credential, confirmed: true };
    const original = call.method === "PUT" ? decodeURIComponent(call.path.slice(10)) : null;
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

  writes(): Call[] {
    return this.calls.filter((call) => call.method !== "GET");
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
  await page.getByRole("heading", { name: "Status" }).waitFor();
}

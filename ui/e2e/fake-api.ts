import type { Page, Request } from "@playwright/test";

// The real server has no service kinds yet, so the pages that edit instances are tested against a
// fake of the instance API, routed in the browser. Login and the session stay real.

export const PASSWORD = "e2e-fake-password-0000";

export interface Call {
  method: string;
  path: string;
  body: Record<string, unknown> | null;
}

export const KIND = {
  name: "fakearr",
  url_required: true,
  credential_parts: [{ name: "api_key", required: true }],
  options: {
    type: "object",
    title: "FakeOptions",
    properties: {
      timeout: { type: "integer", title: "Timeout", default: 30 },
      mode: { $ref: "#/$defs/Mode", default: "fast" },
      verbose: { type: "boolean", title: "Verbose", default: false },
    },
    $defs: { Mode: { type: "string", title: "Mode", enum: ["fast", "slow"] } },
  },
  testable: true,
};

export class FakeInstances {
  readonly calls: Call[] = [];
  instances: Record<string, unknown>[] = [];
  testDetail = "unreachable";

  async install(page: Page): Promise<void> {
    await page.route(/\/api\/v1\/(kinds|instances)(\/[^?]*)?(\?.*)?$/, async (route) => {
      const request = route.request();
      const path = new URL(request.url()).pathname.replace(/^.*\/api\/v1\//, "");
      const call: Call = { method: request.method(), path, body: parseBody(request) };
      this.calls.push(call);
      const [status, body] = this.answer(call);
      await route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
    });
  }

  private answer(call: Call): [number, unknown] {
    const password = call.body?.["password"];
    if (call.method === "GET" && call.path === "kinds") {
      return [200, { kinds: [KIND] }];
    }
    if (call.method === "GET" && call.path === "instances") {
      return [200, { revision: "r1", instances: this.instances }];
    }
    if (call.method === "POST" && call.path === "instances/test") {
      return [200, { state: "error", version: null, detail: this.testDetail }];
    }
    if (call.method === "DELETE") {
      const name = decodeURIComponent(call.path.replace("instances/", ""));
      this.instances = this.instances.filter((instance) => instance["name"] !== name);
      return [200, { revision: "r2" }];
    }
    const draft = call.body?.["instance"] as Record<string, unknown>;
    if (call.method === "POST" && password === undefined) {
      const error = "sending a credential to a new address needs your password";
      return [403, { error, password_required: true }];
    }
    if (password !== undefined && password !== PASSWORD) {
      return [403, { error: "the password is wrong", password_required: true }];
    }
    const credential = { api_key: { source: "stored", set: true } };
    const view = { ...draft, credential, confirmed: true };
    this.instances = [...this.instances.filter((i) => i["name"] !== draft["name"]), view];
    return [call.method === "POST" ? 201 : 200, { revision: "r2", instance: view }];
  }

  writes(): Call[] {
    return this.calls.filter((call) => call.method !== "GET");
  }
}

function parseBody(request: Request): Record<string, unknown> | null {
  const text = request.postData();
  return text === null ? null : (JSON.parse(text) as Record<string, unknown>);
}

export async function logIn(page: Page): Promise<void> {
  await page.goto("./");
  await page.getByLabel("Username").fill("admin");
  await page.getByLabel("Password", { exact: true }).fill(PASSWORD);
  await page.getByRole("button", { name: "Log in" }).click();
  await page.getByRole("heading", { name: "Status" }).waitFor();
}

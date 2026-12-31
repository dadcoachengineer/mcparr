import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import { logIn } from "./fake-api";
import { expect, test } from "./test";

// What Home says of each cause, from the details a probe really gives
// (tests/test_ui_problem_words.py writes them).

interface Cause {
  cause: string;
  kind: string;
  state: string;
  detail: string;
}

const CAUSES = JSON.parse(
  readFileSync(join(dirname(fileURLToPath(import.meta.url)), "probe-details.json"), "utf8"),
) as Cause[];

const CANT_REACH = "Can't reach it. Check the address and that it's running.";
const NO_ANSWER = "MCParr asked and got no answer in time.";
const PARTWAY = "Its answer couldn't be read to the end.";
const NOT_LIKE = "It answered, but not like this app. Check the address, or a login page or proxy in front.";
const FORBIDDEN =
  "It refused the request (HTTP 403). Check the key, or what the app or its proxy allows.";

const SENTENCES: Record<string, string> = {
  "connection refused": CANT_REACH,
  "no answer": NO_ANSWER,
  "no answer by the deadline": NO_ANSWER,
  "dropped partway": PARTWAY,
  "stopped partway": PARTWAY,
  "body that cannot be decoded": PARTWAY,
  "answer too large": "Response too large",
  "key refused": "It refused the key or password (HTTP 401).",
  "request refused": FORBIDDEN,
  "proxy refuses docker": FORBIDDEN,
  "not found": "It answered with an error (HTTP 404).",
  "app error": "It answered with an error (HTTP 500).",
  redirect:
    "It answered, but not like this app (HTTP 302). Check the address, or a login page or proxy in front.",
  "a web page": NOT_LIKE,
  "our own fault": "MCParr couldn't check it.",
  "login rejected, answered 200": "It refused the key or password.",
  "login rejected, answered 401": "It refused the key or password (HTTP 401).",
  "login refused with 403": "Login refused; the address may be banned (HTTP 403)",
  "login answer not the app's": NOT_LIKE,
};

test("Needs attention says each cause in one plain sentence", async ({ page }) => {
  expect(CAUSES.map((c) => c.cause).sort()).toEqual(Object.keys(SENTENCES).sort());
  const rows = CAUSES.map((c, at) => ({
    instance: `app-${at}-end`,
    label: null,
    kind: c.kind,
    app: c.kind,
    icon: "box",
    group: "Other",
    group_rank: 5,
    state: c.state,
    version: null,
    detail: c.detail,
    ms: 10,
    reports: null,
  }));
  await page.route(/\/api\/v1\/states(\?.*)?$/, (route) =>
    route.fulfill({
      json: { complete: true, checked_at: Date.now() / 1000, instances: rows, warnings: [], setup: [] },
    }),
  );
  await logIn(page);
  const attention = page.getByRole("region", { name: "Needs attention" });
  for (const [at, c] of CAUSES.entries()) {
    await expect(
      attention
        .getByRole("row")
        .filter({ hasText: `app-${at}-end` })
        .getByText(SENTENCES[c.cause] ?? "", { exact: true }),
      c.cause,
    ).toBeVisible();
  }
});

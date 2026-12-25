import { readFileSync, readdirSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import { expect, test } from "./test";

// The shared `test` removes the routes after each test and ignores what the handlers still running
// do then (test.ts). Two checks that this does not hide more than that.

test("every browser test file takes `test` from the shared fixture", () => {
  const here = dirname(fileURLToPath(import.meta.url));
  const files = readdirSync(here).filter((name) => name.endsWith(".spec.ts"));
  expect(files.length).toBeGreaterThan(10);
  const apart = files.filter((name) => {
    const source = readFileSync(join(here, name), "utf8");
    return /import[^;]*\b(test|expect)\b[^;]*from "@playwright\/test"/.test(source);
  });
  expect(apart).toEqual([]);
});

// The same steps with a handler that does not throw pass, so it is the handler's error that fails
// the next test and not the steps.
test("the same steps pass when the handler does not throw", async ({ page }) => {
  await page.route("**/api/v1/session", (route) => route.fallback());
  await page.goto("./");
  await page.waitForTimeout(1500);
});

// A handler that throws during the test must still fail it: this test is expected to fail, and
// would be reported as an unexpected pass if the error went by.
test.fail("an error a handler throws during a test still fails the test", async ({ page }) => {
  await page.route("**/api/v1/session", () => {
    throw new Error("handler broke on purpose");
  });
  await page.goto("./");
  await page.waitForTimeout(1500);
});

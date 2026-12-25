import { test as base } from "@playwright/test";

export { expect } from "@playwright/test";

// Every browser test imports `test` from here. A page's own timers can still have a request in
// flight, answered by a route handler that fetches from the server, when a test has seen what it
// waits for and ends. Closing the page then made the handler's `route.fetch()` fail with
// "Response has been disposed", and that failed a test that had passed. After each test, the
// routes are removed and the handlers still running are waited for, with their errors ignored:
// only what happens after the test body is let go. An error a handler throws during the test is
// still reported (see route-errors.spec.ts).
export const test = base.extend<{ routesEndCleanly: undefined }>({
  routesEndCleanly: [
    async ({ page }, use) => {
      await use(undefined);
      await page.unrouteAll({ behavior: "ignoreErrors" });
    },
    { auto: true },
  ],
});

import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import { expect, test } from "./test";

// #530: a save that is written and not yet in force is told on every page, from one place, so a
// page added later cannot forget it. Every save of the interface goes through ``request`` in
// api.ts, which reads ``applied``; this test reads that file for a save that goes round it.

const SOURCE = readFileSync(join(dirname(fileURLToPath(import.meta.url)), "..", "src", "api.ts"), "utf8");

test("every call that changes something goes through the one function that reads applied", () => {
  // Only ``request`` talks to the server.
  expect(SOURCE.match(/\bfetch\(/g)).toHaveLength(1);
  const body = SOURCE.slice(SOURCE.indexOf("async function request<T>("), SOURCE.indexOf("function remember"));
  expect(body).toContain("applied");
  expect(body).toContain('method !== "GET"');
  // Each call that is not a GET, with the path it sends to.
  const calls = [...SOURCE.matchAll(/request(?:<[^(]*?>)?\(\s*"(POST|PUT|DELETE|PATCH)",\s*([^,)]+)/gs)].map(
    (m) => [m[1], m[2]] as const,
  );
  expect(calls.length).toBeGreaterThanOrEqual(15);
  // The ones that do not tell the shell say so by a ``false`` at the end: the three of the tokens
  // (#464), whose dialogs say it themselves, and nothing else.
  const quiet = [...SOURCE.matchAll(/request(?:<[^(]*?>)?\(\s*"(?:POST|PUT|DELETE|PATCH)",\s*([^;]*?),\s*false,?\s*\)/gs)].map((m) => m[1]);
  expect(quiet).toHaveLength(3);
  for (const path of quiet) {
    expect(path).toContain("settings/tokens");
  }
});

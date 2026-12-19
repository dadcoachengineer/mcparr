import { rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { basename, dirname, resolve } from "node:path";

// Removes the temporary data directory the screenshot run made, and only that directory.
export default function teardown(): void {
  const dir = process.env["MCPARR_SHOTS_DIR"];
  if (dir === undefined) {
    return;
  }
  const full = resolve(dir);
  if (dirname(full) === resolve(tmpdir()) && basename(full).startsWith("mcparr-shots-")) {
    rmSync(full, { recursive: true, force: true });
  }
}

// The kinds of value that MCParr gives a number (`KINDS` in src/mcparr/safety/markers.py), in that
// order: `[REDACTED-IP-1]` is the first address. The pages take the list from here, and
// tests/test_ui_marker_kinds.py fails if it differs from the server's.
export const MARKER_KINDS = ["IP", "EMAIL", "HOST", "USER", "TRACKER", "NAME", "DEVICE"] as const;

// A numbered marker in a text.
export const MARKER = new RegExp(`\\[REDACTED-(?:${MARKER_KINDS.join("|")})-[1-9][0-9]*\\]`, "g");

// "IP, EMAIL, HOST, USER, TRACKER, NAME or DEVICE", for a sentence.
export const MARKER_KIND_WORDS = `${MARKER_KINDS.slice(0, -1).join(", ")} or ${
  MARKER_KINDS[MARKER_KINDS.length - 1]
}`;

import type { Tier } from "./api";

// Whether a bearer token is set, as a page may say it (#569). The server leaves the answer out while
// config.yaml cannot be read, so "not there" is not "no": the three states come from here, and no
// page tests the field for itself.
export type TokenState = "set" | "none" | "unknown";

export function tokenState(tokenSet: boolean | undefined): TokenState {
  if (tokenSet === undefined) {
    return "unknown";
  }
  return tokenSet ? "set" : "none";
}

// The one sentence for a page that cannot tell.
export const TOKEN_UNKNOWN =
  "MCParr can't tell whether a token is set until config.yaml can be read.";

// --- the bearer tokens (#464) -----------------------------------------------------------------

// Said where tokens.json cannot be read: the count is not known, which is not none.
export const TOKENS_UNKNOWN =
  "MCParr can't count the tokens until its token file can be read. Making one is off until then.";

export const DAY_SECONDS = 86_400;
// The server warns this long before an expiry.
export const WARN_DAYS = 14;

export const NAME_HINT = "Lower-case letters, digits, dots, dashes and underscores. Up to 24.";

// Said by a dialog whose list changed since it was read (a 409 with the code "stale").
export const TOKEN_STALE =
  "The tokens changed since this page loaded. The list is loaded again: check the name, then try again.";

export const EXPIRY_CHOICES = [
  ["never", "Never"],
  ["30d", "30 days"],
  ["90d", "90 days"],
  ["1y", "1 year"],
  ["date", "On a date"],
] as const;

export type ExpiryChoice = (typeof EXPIRY_CHOICES)[number][0];

// The local date `days` from `now`, as YYYY-MM-DD, for the date field's lower bound.
export function dateInput(now: Date, days: number): string {
  const day = new Date(now.getTime() + days * DAY_SECONDS * 1000);
  const two = (n: number): string => String(n).padStart(2, "0");
  return `${day.getFullYear()}-${two(day.getMonth() + 1)}-${two(day.getDate())}`;
}

// What the server is sent for an expiry choice: never, 30d, 90d, 1y or a date as YYYY-MM-DD.
export function expiryValue(choice: ExpiryChoice, date: string): string {
  return choice === "date" ? date : choice;
}

// Whole days from `now` to `expires` (seconds), rounded up: what "in 5 days" says.
export function daysLeft(expires: number, now: number): number {
  return Math.ceil((expires - now) / DAY_SECONDS);
}

export function longDate(seconds: number): string {
  return new Date(seconds * 1000).toLocaleDateString("en-US", {
    year: "numeric",
    month: "long",
    day: "numeric",
  });
}

export function shortDate(seconds: number): string {
  return new Date(seconds * 1000).toLocaleDateString("en-US", {
    year: "numeric",
    month: "short",
    day: "numeric",
  });
}

// "3 tokens, 1 expires within 14 days." for Home and Access: counts only.
export function tokenCountLine(count: number, expiring: number, expired: number): string {
  const parts = [`${count} ${count === 1 ? "token" : "tokens"}`];
  if (expiring > 0) {
    parts.push(`${expiring} ${expiring === 1 ? "expires" : "expire"} within ${WARN_DAYS} days`);
  }
  if (expired > 0) {
    parts.push(`${expired} ${expired === 1 ? "has" : "have"} expired`);
  }
  return `${parts.join(", ")}.`;
}

// --- how far a token may go --------------------------------------------------------------------

export const TIER_NAMES: Record<Tier, string> = {
  read: "Read only",
  local: "Read and write",
  external: "External changes",
  indexer: "Indexer changes",
  destructive: "Destructive changes",
};

export const TIERS = Object.keys(TIER_NAMES) as Tier[];

// Why the first token cannot be raised.
export const DEFAULT_STAYS =
  "default stays read-only: it is from before tokens had names, and is likely in more than one " +
  "client. For changes, make a new token.";

// What the journal's rows hold in MCParr's own short words, said for the owner. Rows are stored as
// they are; only the page translates, and a word it does not know is shown as it is.
//
// One word can be stored in several places, so each sentence says only what is true at all of
// them. tests/test_journal_words.py collects the words written out in src/mcparr/writes, and the
// f-strings there that make a note, and fails for one that has nothing here. It cannot collect
// text made elsewhere and passed on: what an action notes about its read back or why it refused
// a plan, and why a login failed. Those are shown as stored.

// The parts of a row's note, as src/mcparr/writes writes them.
const NOTES: Record<string, string> = {
  // Why a change was refused.
  limit: "Refused by a limit.",
  gate: "Refused before anyone was asked or anything was sent.",
  after_token: "Refused after its preview was used.",
  too_fast: "The answer came too fast to be a person's.",
  bad_answer: "The answer to the question could not be used.",
  elicit_error: "The question to a person failed.",
  no_form: "The client can't show a question, so nobody was asked.",
  prompt_fatigue: "Too many questions went unanswered, so nobody was asked.",
  voided:
    "No longer valid: the settings or the token's level changed, or the time limit was reached.",
  "voided; playing": "Not sent: its media server was playing.",
  "voided; not sent": "Not sent.",
  // Why the rest of a change of several was not begun.
  "an earlier one did not end as planned": "An earlier one did not end as planned.",
  "the call had too little time left": "The call had too little time left.",
  "it could not be sent safely": "It could not be sent safely.",
  "the call ended first": "The call ended first.",
  "MCParr cannot see when Seerr is done passing another season of this show to Sonarr. Ask again in a minute":
    "MCParr cannot see when Seerr is done passing another season of this show to Sonarr. Ask again in a minute.",
  "MCParr has not yet seen Seerr pass another season of this show to Sonarr. Ask again in a minute":
    "MCParr has not yet seen Seerr pass another season of this show to Sonarr. Ask again in a minute.",
  "Seerr could not pass another season of this show to Sonarr. Look in Seerr, then ask again":
    "Seerr could not pass another season of this show to Sonarr. Look in Seerr, then ask again.",
  "gate; late answer": "It came after the question had closed.",
  // Why a target was paused, after the limit's name.
  "the last question about it ended in a no": "The last question about it ended in a no.",
  "the last question about it was cancelled": "The last question about it was cancelled.",
  "the last question about it was not answered": "The last question about it was not answered.",
  "a question about it is still open": "A question about it was still open.",
  "the last try was refused": "The last try was refused.",
  "nobody could be asked about it": "Nobody could be asked about it.",
  "it was asked for together with others": "It was asked for together with others.",
  // How a question or a change ended.
  "the server stopped": "MCParr stopped.",
  "the call was cut off": "The assistant's call was cut off.",
  "MCParr is stopping": "MCParr was stopping.",
  "the change ended before its request was sent": "It ended before its request was sent.",
  "the row was not read": "The journal failed while this was being recorded.",
  "the head file was not written": "The journal's head file could not be written.",
  "MCParr's journal could not be written": "The journal could not be written.",
  "lease lost before the request was sent":
    "MCParr no longer held the right to make changes before it was sent.",
  "Allow changes turned off at its time limit": "Allow changes turned off at its time limit.",
  "MCParr's settings changed": "The settings changed.",
  "this caller may no longer make this change": "The token may no longer make this change.",
  "this caller's level changed, so preview again": "The token's level changed.",
  "this question has ended, so call again": "The question had run out.",
  "this call took too long, so call again": "The call took too long.",
  "this preview ended, so preview again": "The preview had run out.",
  "this server no longer holds the write lease": "MCParr no longer held the right to make changes.",
  "the journal takes no change, so preview again": "The journal took no entry.",
  "the journal was busy, so preview again": "The journal was busy or could not be read.",
  "the request was not the previewed one": "The request was not the one previewed.",
  "the request could not be built": "The request could not be built.",
  "the change is no longer allowed": "The change was no longer allowed.",
  "the login failed": "The login to the app failed.",
  unreachable: "The app could not be reached.",
  "timed out": "The app did not answer in time.",
  "the connection was cut": "The connection to the app was cut.",
  "sending failed": "Sending it failed.",
  "cut off while it was sent": "It was cut off while it was sent.",
  "response too large": "The app's answer was too large to read.",
  "the app refused the change": "The app refused the change.",
  "the session ended": "The app's login session ended.",
  "the session ended, or the account may not do this":
    "The app's login session ended, or the account may not do this.",
  "the app did not say whether it did it": "The app did not say whether it did it.",
  "the app answered with an error, which does not say what it did":
    "The app answered with an error that does not say what it did.",
  "the app answered with an error, and the read back differs":
    "The app answered with an error, and reading it again shows something else.",
  "the app did not answer, and the read back differs":
    "The app did not answer, and reading it again shows something else.",
  "the app says the search did not finish": "The app says the search did not finish.",
  "the read back differs": "Reading it again shows something else than planned.",
  "the read back could not tell": "Reading it again could not tell what happened.",
  "the app's answer did not show what happened": "The app's answer did not show what happened.",
  "the read back failed": "The check after it failed.",
  "reviewed by the owner": "You looked at it.",
  held_value_removed: "A stored password or key was removed from this entry.",
  "source: web": "Saved in this interface.",
  "source: file": "Read from the configuration.",
  "source: time limit": "Turned off by MCParr at the time limit.",
};

// Where the safety check found something, for a change it refused ("guard: …").
const GUARD: Record<string, string> = {
  "the text arguments together": "in the text arguments read together",
  "the request path": "in the address of the request",
  "the request query": "in the query of the request",
  "the request body": "in the body of the request",
  "the request's bearer token, which could not be read": "because the token could not be read",
  "the check, which failed": "because the check itself failed",
};
const ARGUMENT = "the argument ";

const own = (of: Record<string, string>, key: string): string | undefined =>
  Object.hasOwn(of, key) ? of[key] : undefined;

// A change's line in the words of the page: only "guard: …", and why one of several was not
// begun ("not sent: …"), are MCParr's short words.
export function changeWords(plan: string): string {
  if (plan.startsWith("not sent: ")) {
    return own(NOTES, plan.slice("not sent: ".length)) ?? plan;
  }
  if (!plan.startsWith("guard: ")) {
    return plan;
  }
  const where = plan.slice("guard: ".length);
  const said = where.startsWith(ARGUMENT)
    ? `in the argument “${where.slice(ARGUMENT.length)}”`
    : own(GUARD, where);
  return said === undefined ? plan : `The safety check refused it ${said}.`;
}

// The notes that hold a number or a time.
const TAKEN_OVER = /^taken over at (.+)$/;
const RESTORED = /^the head was (?:none|row (\d+) \S+); the database ends at row (\d+) \S+$/;
const BEHIND = /^the head was one row behind, at row (\d+)$/;
const PRUNED = /^removed (\d+) rows through row (\d+)$/;
const TRIED = /^a change to it was tried (.+) ago$/;
const NOT_SENT = "not sent: ";
// Beside why one of several was left out, for MCParr's limits: the reason says enough.
const NOTHING_TRIED = "nothing was tried";
const LATE = "gate; late answer";

// Whether a row is for an answer that came after its question had closed.
export const isLateAnswer = (detail: string | null): boolean => detail?.startsWith(LATE) === true;

// What a restore was accepted over: it is told whole, since it holds a "; " of its own.
function restoreWords(note: string): string | undefined {
  const found = RESTORED.exec(note);
  if (found === null) {
    return undefined;
  }
  const [, named, ends] = found;
  const head =
    named === undefined
      ? "The head file could not be read."
      : `The head file named entry ${named}.`;
  return `Accepted: the journal ended at entry ${ends}. ${head}`;
}

function partWords(part: string): string | undefined {
  if (part.startsWith(NOT_SENT)) {
    const why = own(NOTES, part.slice(NOT_SENT.length));
    return why === undefined ? undefined : `Not sent. ${why}`;
  }
  const tried = TRIED.exec(part);
  if (tried !== null) {
    return `A change to it was tried ${tried[1]} ago.`;
  }
  const taken = TAKEN_OVER.exec(part);
  if (taken !== null) {
    return `Changes were taken over at ${taken[1]}.`;
  }
  const behind = BEHIND.exec(part);
  if (behind !== null) {
    return `The head file was one entry behind. The journal ended at entry ${behind[1]}.`;
  }
  const pruned = PRUNED.exec(part);
  if (pruned !== null) {
    const [, count, through] = pruned;
    const entries = count === "1" ? "entry" : "entries";
    return `Removed ${count} old ${entries}, up to entry ${through}.`;
  }
  return own(NOTES, part);
}

export function noteWords(note: string): string {
  const restored = restoreWords(note);
  if (restored !== undefined) {
    return restored;
  }
  // Parts are joined with "; ", and one may hold that itself: what is not known stays as written.
  const parts = note.split("; ").filter((part) => part !== NOTHING_TRIED);
  // Two parts that are said as one: a late answer, a limit with its name, and a restart that a
  // playing media server held up (counted as voided).
  if (isLateAnswer(note)) {
    parts.splice(0, 2, LATE);
  } else if (parts[0] === "limit" && parts[1] !== undefined && parts[1] !== "held_value_removed") {
    parts.splice(0, 2, `Refused by a limit: ${parts[1]}.`);
  } else if (parts[0] === "voided" && (parts[1] === "playing" || parts[1] === "not sent")) {
    parts.splice(0, 2, `voided; ${parts[1]}`);
  }
  return parts
    .map((part) => partWords(part) ?? part)
    .reduce((all, part) => `${all}${all.endsWith(".") ? " " : "; "}${part}`);
}

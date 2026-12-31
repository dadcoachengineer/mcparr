// What the journal's rows hold in MCParr's own short words, said for the owner. Rows are stored as
// they are; only the page translates, and a word it does not know is shown as it is.
// tests/test_journal_words.py reads the server's words and fails for one that is not here.

// The parts of a row's note, as src/mcparr/writes writes them.
const NOTES: Record<string, string> = {
  // Why a change was refused.
  limit: "A limit was reached.",
  gate: "Refused before anyone was asked or anything was sent.",
  after_token: "Refused after it was confirmed.",
  too_fast: "The yes came too fast to be a person's.",
  bad_answer: "The answer to the question could not be used.",
  elicit_error: "The question could not be put to a person.",
  no_form: "The client can't show a question, so nobody was asked.",
  prompt_fatigue: "Too many questions went unanswered, so nobody was asked.",
  voided: "No answer counted any more: the settings, the token's level or the time changed.",
  // How a question or a change ended.
  "the server stopped": "MCParr stopped.",
  "the call was cut off": "The assistant's call was cut off.",
  "MCParr is stopping": "MCParr was stopping.",
  "the change ended before its request was sent": "It ended before anything was sent.",
  "the row was not read": "The journal could not be read.",
  "the head file was not written": "The journal could not be written.",
  "MCParr's journal could not be written": "The journal could not be written.",
  "lease lost before the request was sent": "Another server took over before it was sent.",
  "Allow changes turned off at its time limit": "Allow changes turned off at its time limit.",
  "MCParr's settings changed": "The settings changed.",
  "this caller may no longer make this change": "The token may no longer make this change.",
  "this caller's level changed, so preview again": "The token's level changed.",
  "this question has ended, so call again": "The question had run out.",
  "this preview ended, so preview again": "The preview had run out.",
  "this server no longer holds the write lease": "Another server had taken over changes.",
  "the journal takes no change, so preview again": "The journal took no entry.",
  "the journal was busy, so preview again": "The journal was busy.",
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
  "the read back differs": "Reading it again shows something else than planned.",
  "the read back could not tell": "Reading it again could not tell what happened.",
  "the read back failed": "It could not be read again to check it.",
  "reviewed by the owner": "You looked at it.",
  held_value_removed: "A stored password or key was removed from this entry.",
  "source: web": "Saved in this interface.",
  "source: file": "Changed in config.yaml.",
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

// A change's line in the words of the page: only "guard: …" is one of MCParr's short words.
export function changeWords(plan: string): string {
  if (!plan.startsWith("guard: ")) {
    return plan;
  }
  const where = plan.slice("guard: ".length);
  const said = where.startsWith(ARGUMENT)
    ? `in the argument “${where.slice(ARGUMENT.length)}”`
    : own(GUARD, where);
  return said === undefined ? plan : `The safety check refused it ${said}.`;
}

const TAKEN_OVER = /^taken over at (.+)$/;
const RESTORED = /^the head was (?:none|row (\d+) \S+); the database ends at row (\d+) \S+$/;
const NOT_SENT = "not sent: ";

function partWords(part: string): string | undefined {
  if (part.startsWith(NOT_SENT)) {
    const why = own(NOTES, part.slice(NOT_SENT.length));
    return why === undefined ? undefined : `Not sent. ${why}`;
  }
  const taken = TAKEN_OVER.exec(part);
  return taken === null ? own(NOTES, part) : `Changes were taken over at ${taken[1]}.`;
}

export function noteWords(note: string): string {
  const restored = RESTORED.exec(note);
  if (restored !== null) {
    const [, was, now] = restored;
    const before = was === undefined ? "There was none before" : `Before, it was number ${was}`;
    return `The newest entry is now number ${now}. ${before}.`;
  }
  // Parts are joined with "; ", and one may hold that itself: what is not known stays as written.
  return note
    .split("; ")
    .map((part) => partWords(part) ?? part)
    .reduce((all, part) => `${all}${all.endsWith(".") ? " " : "; "}${part}`);
}

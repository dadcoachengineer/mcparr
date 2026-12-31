// What Home and the instance editor's Test say of an app that isn't working: one plain sentence
// for a cause the page has words for, else the server's own words, so no cause is lost.

const CANT_REACH = "Can't reach it. Check the address and that it's running.";
const REFUSED = "It refused the key or password.";
export const NO_ANSWER_SENTENCE = "MCParr asked and got no answer in time.";

// The server's words for an answer that isn't the app's (tests/test_ui_problem_words.py holds
// them to the server's).
const NOT_THE_APPS = new Set([
  "the answer is not in the expected shape: is the address right, or is a login page or a proxy in front of the app?",
  "the answer is not in the expected shape",
  "answer is not a JSON list",
  "unexpected login answer",
]);

function notLikeThisApp(status: string): string {
  return `It answered, but not like this app${status}. Check the address, or a login page or proxy in front.`;
}

export function problemSentence(state: string, detail: string | null): string {
  if (detail === null) {
    return state === "unreachable" ? CANT_REACH : "It didn't work.";
  }
  if (detail === "timed out") {
    return NO_ANSWER_SENTENCE;
  }
  if (detail === "unreachable") {
    return CANT_REACH;
  }
  if (detail === "response interrupted") {
    return "The connection dropped while it answered.";
  }
  if (detail === "login rejected") {
    return REFUSED;
  }
  if (detail === "unexpected response") {
    return "MCParr couldn't check it.";
  }
  if (NOT_THE_APPS.has(detail)) {
    return notLikeThisApp("");
  }
  const http = /^(request failed|redirect refused) \((HTTP \d{3})\)$/.exec(detail);
  if (http !== null) {
    const [, what, status] = http;
    if (what === "redirect refused") {
      return notLikeThisApp(` (${status})`);
    }
    return status === "HTTP 401" || status === "HTTP 403"
      ? `It refused the key or password (${status}).`
      : `It answered with an error (${status}).`;
  }
  return detail.charAt(0).toUpperCase() + detail.slice(1);
}

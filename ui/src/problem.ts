// What Home and the instance editor's Test say of an app that isn't working: one plain sentence
// for a cause the page has words for, else the server's own words, so no cause is lost.

const CANT_REACH = "Can't reach it. Check the address and that it's running.";
const REFUSED = "It refused the key or password.";
export const NO_ANSWER_SENTENCE = "MCParr asked and got no answer in time.";

// The server's words for an answer that isn't the app's.
const NOT_THE_APP =
  "the answer is not in the expected shape: is the address right, or is a login page or a proxy in front of the app?";

function notLikeThisApp(status: string): string {
  return `It answered, but not like this app${status}. Check the address, or a login page or proxy in front.`;
}

// A detail the server writes with or without " (HTTP nnn)" after it, taken apart.
const WITH_STATUS = /^(.*?) \(HTTP (\d{3})\)$/s;

function withStatus(words: string, status: string): string | null {
  if (words === "login rejected") {
    // A login rejected with "200 OK" says nothing by its status.
    return status === "200" ? REFUSED : `It refused the key or password (HTTP ${status}).`;
  }
  if (words === "redirect refused") {
    return notLikeThisApp(` (HTTP ${status})`);
  }
  if (words !== "request failed") {
    return null;
  }
  if (status === "401") {
    return "It refused the key or password (HTTP 401).";
  }
  // Not always the key: a proxy or an address list answers 403 too, and Docker has no key.
  return status === "403"
    ? "It refused the request (HTTP 403). Check the key, or what the app or its proxy allows."
    : `It answered with an error (HTTP ${status}).`;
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
    // Dropped, stopped, or not to be decoded: the server says the same of each.
    return "Its answer couldn't be read to the end.";
  }
  if (detail === "login rejected") {
    return REFUSED;
  }
  if (detail === "unexpected response") {
    return "MCParr couldn't check it.";
  }
  if (detail === NOT_THE_APP || detail === "unexpected login answer") {
    return notLikeThisApp("");
  }
  const parts = WITH_STATUS.exec(detail);
  const said = parts === null ? null : withStatus(parts[1] ?? "", parts[2] ?? "");
  return said ?? detail.charAt(0).toUpperCase() + detail.slice(1);
}

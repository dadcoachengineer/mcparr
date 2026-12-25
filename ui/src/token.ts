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

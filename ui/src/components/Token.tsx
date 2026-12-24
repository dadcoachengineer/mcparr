import { Copy, KeyRound } from "lucide-react";
import { type FormEvent, type KeyboardEvent, type ReactNode, useEffect, useId, useRef, useState } from "react";

import { ApiError, describeError, newBearerToken } from "../api";
import { ErrorNote } from "./Layout";

// The HTTP transport's bearer token: made here, shown once, and replaced only after asking, since
// every client stops working until it has the new one. Only its hash is kept.

function refusal(caught: unknown): string {
  const message = describeError(caught);
  return caught instanceof ApiError && caught.status === 409
    ? `${message}. Refresh the page.`
    : message;
}

export function TokenForm({
  tokenSet,
  onToken,
}: {
  tokenSet: boolean;
  // Told the new token once it is made, so the commands beside it can carry it.
  onToken: (token: string) => void;
}): ReactNode {
  const [token, setToken] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [copied, setCopied] = useState<"no" | "yes" | "failed">("no");
  const [busy, setBusy] = useState(false);
  // Replacing a token that is set asks once more, in place: the old one cannot be brought back.
  const [armed, setArmed] = useState(false);
  const first = useRef<HTMLButtonElement>(null);
  const copyButton = useRef<HTMLButtonElement>(null);
  const shown = useRef<HTMLElement>(null);
  const heading = useId();
  const hasToken = token !== null || tokenSet;

  // The button that was pressed is gone once a token is shown: keep the keyboard on the result.
  useEffect(() => {
    if (token !== null) {
      (copyButton.current ?? shown.current)?.focus();
    }
  }, [token]);

  function disarm(): void {
    setArmed(false);
    // The button that was pressed is back; keep the keyboard where it was.
    setTimeout(() => first.current?.focus(), 0);
  }

  function cancelOnEscape(event: KeyboardEvent): void {
    if (event.key === "Escape" && armed) {
      event.preventDefault();
      event.stopPropagation();
      disarm();
    }
  }

  async function submit(event: FormEvent): Promise<void> {
    event.preventDefault();
    if (hasToken && !armed) {
      setArmed(true);
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const made = (await newBearerToken()).token;
      setToken(made);
      onToken(made);
      setArmed(false);
      setCopied("no");
    } catch (caught) {
      setError(refusal(caught));
    } finally {
      setBusy(false);
    }
  }

  const clipboard = typeof navigator.clipboard?.writeText === "function";
  return (
    <form
      className="token-panel form"
      aria-labelledby={heading}
      onSubmit={(e) => void submit(e)}
      onKeyDown={cancelOnEscape}
    >
      <h3 id={heading}>Bearer token</h3>
      <p className="hint">
        Clients send it to reach /mcp over HTTP. Only its hash is kept, so a new one is shown once.
      </p>
      {token !== null && (
        <div className="token" role="status">
          <span>Copy it now: it is not shown again.</span>
          <code ref={shown} tabIndex={-1} aria-label="New bearer token">
            {token}
          </code>
          {clipboard && (
            <button
              ref={copyButton}
              type="button"
              onClick={() =>
                void navigator.clipboard.writeText(token).then(
                  () => setCopied("yes"),
                  () => setCopied("failed"),
                )
              }
            >
              <Copy size={16} aria-hidden />
              {{ no: "Copy", yes: "Copied", failed: "Copy failed" }[copied]}
            </button>
          )}
        </div>
      )}
      <ErrorNote message={error} />
      {armed && (
        <p className="address-line" role="alert">
          Replace the token: clients stop working until they have the new one. The old token cannot
          be brought back.
        </p>
      )}
      <div className="token-row">
        <p>{token !== null || tokenSet ? "A token is set." : "No token is set."}</p>
      <div className="form-actions">
        {armed ? (
          <>
            <button type="submit" className="danger" disabled={busy}>
              <KeyRound size={16} aria-hidden />
              Replace the token
            </button>
            <button type="button" autoFocus disabled={busy} onClick={disarm}>
              Cancel
            </button>
          </>
        ) : (
          <button ref={first} type="submit" disabled={busy}>
            <KeyRound size={16} aria-hidden />
            Make a new token
          </button>
        )}
      </div>
      </div>
    </form>
  );
}

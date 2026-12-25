import { KeyRound } from "lucide-react";
import { type ReactNode, useEffect, useId, useRef, useState } from "react";

import { ApiError, describeError, home as loadHome, newBearerToken } from "../api";
import { ago, useLeaveGuard } from "../hooks";
import { type TokenState, tokenState as stateOf } from "../token";
import { ClientPicker } from "./ClientPicker";
import { CopyButton, selectContents } from "./CopyButton";
import { ErrorNote } from "./Layout";
import { Modal } from "./Modal";

// Making the HTTP transport's bearer token, and getting from it to a connected assistant. The token
// is shown once, here, and lives only in this dialog's state: never in the address, in the
// browser's storage or in a log. Only its hash is kept by the server.

function refusal(caught: unknown): string {
  const message = describeError(caught);
  return caught instanceof ApiError && caught.status === 409
    ? `${message}. Refresh the page.`
    : message;
}

const POLL_MS = 3000;
const POLL_FOR_MS = 10 * 60 * 1000;

// "It works": the first call that comes in after the token was made, read from the same activity
// the Activity page shows.
function useFirstCall(
  started: boolean,
  tag: string | null,
): { seen: { client: string; last: number } | null; replaced: boolean } {
  const [seen, setSeen] = useState<{ client: string; last: number } | null>(null);
  // Another session made a newer token: this one no longer works.
  const [replaced, setReplaced] = useState(false);
  useEffect(() => {
    if (!started) {
      return;
    }
    let baseline: number | null = null;
    let stopped = false;
    const begun = Date.now();
    const poll = async (): Promise<void> => {
      try {
        const home = await loadHome();
        const current = home.mcp?.token_tag;
        if (tag !== null && current !== undefined && current !== null && current !== tag) {
          stopped = true;
          setReplaced(true);
          return;
        }
        const latest = home.activity.clients[0];
        const last = latest?.last ?? 0;
        if (baseline === null) {
          baseline = last;
        } else if (latest !== undefined && last > baseline && !stopped) {
          stopped = true;
          setSeen(latest);
        }
      } catch {
        // A poll that fails is tried again; the sentence on how to try it stays.
      }
    };
    void poll();
    const timer = setInterval(() => {
      if (stopped || Date.now() - begun > POLL_FOR_MS) {
        clearInterval(timer);
        return;
      }
      void poll();
    }, POLL_MS);
    return () => {
      stopped = true;
      clearInterval(timer);
    };
  }, [started, tag]);
  return { seen, replaced };
}

export function TokenDialog({
  tokenState,
  address,
  instructions,
  onMade,
  onClose,
}: {
  // What the page knew when the dialog was opened. It is read again when the button is pressed.
  tokenState: TokenState;
  address: string;
  instructions: string | undefined;
  // Told once a token is made, so the page can say a token is set.
  onMade: () => void;
  onClose: () => void;
}): ReactNode {
  const [token, setToken] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [copied, setCopied] = useState(false);
  const [saved, setSaved] = useState(false);
  const copyToken = useRef<HTMLButtonElement>(null);
  const [tag, setTag] = useState<string | null>(null);
  const [notInForce, setNotInForce] = useState(false);
  // The warning is shown when a token is set or might be: judged at the opening, and again at the
  // press (#569). One that turns out to be set at the press is warned of, and nothing is sent until
  // the button is pressed again.
  const [warning, setWarning] = useState<TokenState>(tokenState);
  // A warning that appears at the press takes the focus itself, so it is read and heard before
  // anything is sent: not the button, where a second Enter would replace the token unread.
  const warningId = useId();
  const warningText = useRef<HTMLParagraphElement>(null);
  const warnedAtPress = useRef(false);
  useEffect(() => {
    if (warnedAtPress.current && warning !== "none") {
      warnedAtPress.current = false;
      warningText.current?.focus();
    }
  }, [warning]);
  const { seen: first, replaced } = useFirstCall(token !== null, tag);

  // The button that was pressed is gone once the token is shown: keep the keyboard on the result.
  useEffect(() => {
    if (token !== null) {
      copyToken.current?.focus();
    }
  }, [token]);

  async function make(): Promise<void> {
    setBusy(true);
    setError(null);
    try {
      if (warning === "none") {
        const now = await loadHome().then(
          (fresh) => stateOf(fresh.mcp?.token_set),
          () => "unknown" as const,
        );
        if (now !== "none") {
          warnedAtPress.current = true;
          setWarning(now);
          return;
        }
      }
      const made = await newBearerToken();
      setTag(made.tag ?? null);
      setNotInForce(made.applied === false);
      setToken(made.token);
      onMade();
    } catch (caught) {
      setError(refusal(caught));
    } finally {
      setBusy(false);
    }
  }

  const unsafe = token !== null && !copied && !saved && !replaced;
  // Back, Forward, a reload or closing the tab ends the dialog too, after the old token has
  // stopped working: ask first while the new one is neither copied nor marked as saved.
  useLeaveGuard(
    unsafe,
    (route) => route === "/home",
    "The new token is not copied or marked as saved, and it cannot be shown again. Leave anyway?",
  );
  return (
    <Modal
      title={token === null ? "Make a token" : "Connect an assistant"}
      onClose={onClose}
      confirmClose={
        unsafe
          ? {
              question:
                "The token is not copied or marked as saved, and it cannot be shown again. Close anyway?",
              leave: "Close",
              stay: "Go back",
            }
          : null
      }
      footer={(leave) =>
        token === null ? (
          <>
            <button type="button" onClick={onClose}>
              Cancel
            </button>
            <button
              type="submit"
              form="token-start"
              disabled={busy}
              aria-describedby={warning !== "none" ? warningId : undefined}
            >
              <KeyRound size={16} aria-hidden />
              {warning === "none" ? "Make the token" : "Replace the token"}
            </button>
          </>
        ) : (
          <button type="button" onClick={leave}>
            Done
          </button>
        )
      }
    >
      {token === null ? (
        <form
          id="token-start"
          className="form"
          onSubmit={(event) => {
            event.preventDefault();
            void make();
          }}
        >
          <p>
            Your assistant sends a bearer token to reach MCParr over HTTP. The token is shown once,
            and only its hash is kept.
          </p>
          {warning !== "none" && (
            <p role="note" className="warn-line" id={warningId} ref={warningText} tabIndex={-1}>
              {warning === "set" ? "A token is set already." : "A token may be set already."}{" "}
              Replacing it ends the old one: every client that uses it stops working until it has
              the new token.
            </p>
          )}
          <ErrorNote message={error} />
        </form>
      ) : (
        <div className="token-steps">
          <section aria-label="The token">
            <h3>Your token</h3>
            {replaced ? (
              <p role="alert" className="warn-line">
                Another session made a newer token, so this one no longer works. Close this dialog
                and use the newer one.
              </p>
            ) : (
              <p role="status">
                Copy it now. It is not shown again. A token made later replaces this one.
              </p>
            )}
            {notInForce && !replaced && (
              <p role="alert" className="warn-line">
                Saved, but not in force yet. The old token still works until MCParr applies the
                new one, within a few seconds. The reason is on Home, under Needs attention, if it
                does not.
              </p>
            )}
            <div className="copy-line">
              <code
                tabIndex={0}
                aria-label="New bearer token"
                onClick={(event) => selectContents(event.currentTarget)}
              >
                {token}
              </code>
              <CopyButtonFocus
                text={token}
                buttonRef={copyToken}
                onCopied={() => setCopied(true)}
              />
            </div>
            <label className="check inline">
              <input
                type="checkbox"
                checked={saved}
                onChange={(event) => setSaved(event.target.checked)}
              />
              I have saved the token somewhere safe
            </label>
          </section>
          <section aria-label="Connect a client">
            <h3>Connect your assistant</h3>
            <ClientPicker address={address} token={token} />
          </section>
          {instructions !== undefined && <Instructions text={instructions} />}
          <section aria-label="Does it work" className="works">
            <h3>Does it work?</h3>
            {first === null ? (
              <p role="status">
                Waiting for the first call. Ask your assistant: <em>Is anything in my media stack
                unhealthy?</em>
              </p>
            ) : (
              <p role="status" className="state-ok">
                It works: a call came in from {first.client} {ago(first.last)}.
              </p>
            )}
          </section>
        </div>
      )}
    </Modal>
  );
}

function CopyButtonFocus({
  text,
  buttonRef,
  onCopied,
}: {
  text: string;
  buttonRef: React.RefObject<HTMLButtonElement | null>;
  onCopied: () => void;
}): ReactNode {
  // The wrapper's button is found by its label, so the dialog can put the keyboard on it.
  const holder = useRef<HTMLSpanElement>(null);
  useEffect(() => {
    buttonRef.current = holder.current?.querySelector("button") ?? null;
  });
  return (
    <span ref={holder}>
      <CopyButton text={text} label="Copy the token" onCopied={onCopied} />
    </span>
  );
}

// The text for the assistant's own prompt, folded: MCParr already sends the main points itself.
export function Instructions({ text }: { text: string }): ReactNode {
  return (
    <details className="command instructions">
      <summary>Recommended instructions</summary>
      <p className="hint">
        MCParr sends the main points to a client by itself when it connects. This is the longer
        form, for the client's system or project prompt.
      </p>
      <pre
        tabIndex={0}
        aria-label="Recommended instructions"
        onClick={(event) => selectContents(event.currentTarget)}
      >
        {text}
      </pre>
      <CopyButton text={text} label="Copy the text for the prompt" />
    </details>
  );
}

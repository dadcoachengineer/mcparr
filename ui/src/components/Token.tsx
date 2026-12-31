import { KeyRound } from "lucide-react";
import { type ReactNode, useCallback, useEffect, useId, useRef, useState } from "react";

import {
  ApiError,
  describeError,
  home as loadHome,
  makeToken,
  type MadeToken,
  type Tier,
  type TokenList,
  tokenList,
} from "../api";
import { ago, useLeaveGuard, useRoute } from "../hooks";
import {
  DAY_SECONDS,
  dateInput,
  EXPIRY_CHOICES,
  type ExpiryChoice,
  expiryValue,
  longDate,
  NAME_HINT,
  TOKEN_STALE,
  WARN_DAYS,
} from "../token";
import { ClientPicker } from "./ClientPicker";
import { CopyButton, selectContents } from "./CopyButton";
import { ErrorNote } from "./Layout";
import { LevelField, RaiseWarning } from "./Level";
import { Modal } from "./Modal";

function refusal(caught: unknown): string {
  return describeError(caught);
}

const POLL_MS = 3000;
const POLL_FOR_MS = 10 * 60 * 1000;

// "It works": the first call that comes in after the token was made, read from the same activity
// the Activity page shows.
function useFirstCall(started: boolean): { client: string; last: number } | null {
  const [seen, setSeen] = useState<{ client: string; last: number } | null>(null);
  useEffect(() => {
    if (!started) {
      return;
    }
    let baseline: number | null = null;
    let stopped = false;
    const begun = Date.now();
    const poll = async (): Promise<void> => {
      try {
        const latest = (await loadHome()).activity.clients[0];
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
  }, [started]);
  return seen;
}

// Making a token beside the others, and getting from it to a connected assistant. The dialog asks
// for a name, an expiry and a level, then shows the token once: it lives only in this dialog's state, never
// in the address, in the browser's storage or in a log. Only its hash is kept by the server. It
// is the one dialog of Access and of Home. No password is asked: the person is signed in.
export function TokenDialog({
  address,
  instructions,
  onMade,
  onClose,
}: {
  address: string;
  instructions: string | undefined;
  // Told once a token is made, with the list as the server now has it.
  onMade: (made: MadeToken) => void;
  onClose: () => void;
}): ReactNode {
  const [list, setList] = useState<TokenList | null>(null);
  const [name, setName] = useState("");
  const [choice, setChoice] = useState<ExpiryChoice>("90d");
  const [date, setDate] = useState("");
  const [tier, setTier] = useState<Tier>("read");
  const [token, setToken] = useState<string | null>(null);
  const [madeName, setMadeName] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [copied, setCopied] = useState(false);
  const [saved, setSaved] = useState(false);
  const [notInForce, setNotInForce] = useState(false);
  const copyToken = useRef<HTMLButtonElement>(null);
  const nameField = useRef<HTMLInputElement>(null);
  const nameHint = useId();
  const first = useFirstCall(token !== null);

  // The list is read when the dialog opens, and again after a refusal that says it is stale, so
  // the revision a change is drawn from is the server's now. The typed name stays.
  const load = useCallback(async (): Promise<TokenList | null> => {
    try {
      const read = await tokenList();
      setList(read);
      return read;
    } catch (caught) {
      setError(`The tokens could not be read. ${refusal(caught)}`);
      return null;
    }
  }, []);
  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    nameField.current?.focus();
  }, []);

  // The button that was pressed is gone once the token is shown: keep the keyboard on the result.
  useEffect(() => {
    if (token !== null) {
      copyToken.current?.focus();
    }
  }, [token]);

  const taken = list?.tokens.some((t) => t.name === name) === true;
  const full = list !== null && list.tokens.length >= list.max;
  const dateMissing = choice === "date" && date === "";

  async function make(): Promise<void> {
    setBusy(true);
    setError(null);
    try {
      // A press while the list is still being read waits for it and goes on: it is never lost. If
      // the list cannot be read at all, load() has said so in the dialog and nothing is made.
      const current = list ?? (await load());
      if (current === null) {
        return;
      }
      const made = await makeToken(name, expiryValue(choice, date), tier, current.revision);
      setMadeName(made.name);
      setNotInForce(made.applied === false);
      setToken(made.token);
      // Without the list (it could not be read after the write) the token is shown all the same,
      // and the list is read again behind it.
      if (made.tokens !== undefined && made.revision !== undefined) {
        // Built from these three alone: the token's value is never kept in the list.
        setList({ tokens: made.tokens, revision: made.revision, max: made.max ?? 32 });
      } else {
        void load();
      }
      onMade(made);
    } catch (caught) {
      if (caught instanceof ApiError && caught.status === 409 && caught.code === "stale") {
        // Loaded again, with the name, the expiry and the level as chosen.
        await load();
        setError(TOKEN_STALE);
        nameField.current?.focus();
      } else {
        setError(refusal(caught));
      }
    } finally {
      setBusy(false);
    }
  }

  const unsafe = token !== null && !copied && !saved;
  // Back, Forward, a reload or closing the tab ends the dialog too: ask first while the new token
  // is neither copied nor marked as saved.
  // The page that opened the dialog: a move to any other page ends it, and is asked about; the
  // same page (Home or Access) is not a move.
  const opened = useRef(useRoute());
  useLeaveGuard(
    unsafe,
    (route) => route === opened.current,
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
              className="primary"
              disabled={busy || taken || full || dateMissing}
            >
              <KeyRound size={16} aria-hidden />
              Make the token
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
            Your assistant sends a bearer token to reach MCParr over HTTP. Give each assistant its
            own, so Activity can say which one made a call. The token is shown once, and only its
            hash is kept.
          </p>
          <fieldset>
            <label>
              Name
              <input
                ref={nameField}
                value={name}
                onChange={(event) => setName(event.target.value)}
                maxLength={24}
                required
                autoComplete="off"
                spellCheck={false}
                aria-describedby={nameHint}
                aria-invalid={taken}
              />
              <span className="hint" id={nameHint}>
                {taken ? "A token has that name already." : NAME_HINT}
              </span>
            </label>
            <label>
              Expires
              <select
                value={choice}
                onChange={(event) => setChoice(event.target.value as ExpiryChoice)}
              >
                {EXPIRY_CHOICES.map(([value, label]) => (
                  <option key={value} value={value}>
                    {label}
                  </option>
                ))}
              </select>
              {choice !== "date" && (
                <span className="hint" role="status">
                  {expiryHint(choice, date)}
                </span>
              )}
            </label>
            {choice === "date" && (
              <label>
                Last day it works
                <input
                  type="date"
                  value={date}
                  min={dateInput(new Date(), 1)}
                  onChange={(event) => setDate(event.target.value)}
                  required
                />
                <span className="hint" role="status">
                  {expiryHint(choice, date)}
                </span>
              </label>
            )}
            <LevelField
              value={tier}
              levels={list?.levels ?? []}
              disabled={busy}
              onChange={setTier}
            />
          </fieldset>
          {tier !== "read" && <RaiseWarning who="Every client that uses this token" />}
          {list === null && error === null && (
            <p className="hint" role="status">
              Reading the list of tokens. Pressing Make the token waits for it.
            </p>
          )}
          {full && (
            <p className="warn-line" role="note">
              There are {list?.max} tokens already. Revoke one first.
            </p>
          )}
          <ErrorNote message={error} />
        </form>
      ) : (
        <div className="token-steps">
          <section aria-label="The token">
            <h3>
              Your token <code>{madeName}</code>
            </h3>
            <p role="status">Copy it now. It is not shown again. Other tokens keep working.</p>
            {notInForce && (
              <p role="alert" className="warn-line">
                The token is made, but not in force yet. The reason is on Home, under Needs
                attention. Other tokens keep working.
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

function expiryHint(choice: ExpiryChoice, date: string): string {
  return choice === "never"
    ? "It works until you revoke it."
    : `${expiryLine(choice, date)} MCParr warns ${WARN_DAYS} days before.`;
}

// The sentence under the expiry: the day it stops working.
function expiryLine(choice: ExpiryChoice, date: string): string {
  const days = choice === "30d" ? 30 : choice === "90d" ? 90 : choice === "1y" ? 365 : null;
  if (days !== null) {
    return `It stops working on ${longDate(Date.now() / 1000 + days * DAY_SECONDS)}.`;
  }
  return date === "" ? "Pick the last day it works." : `It works through ${date}.`;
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

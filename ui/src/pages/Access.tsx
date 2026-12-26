import { KeyRound, Pencil, Plus, RefreshCw, Trash2, TriangleAlert } from "lucide-react";
import { type ReactNode, useCallback, useEffect, useId, useRef, useState } from "react";

import {
  ApiError,
  describeError,
  home,
  renameToken,
  revokeToken,
  type TokenInfo,
  type TokenList,
  tokenList,
} from "../api";
import { Ago } from "../components/Ago";
import { ErrorNote, PageToolbar } from "../components/Layout";
import { Modal } from "../components/Modal";
import { TokenDialog } from "../components/Token";
import {
  daysLeft,
  NAME_HINT,
  shortDate,
  TOKEN_STALE,
  tokenCountLine,
  WARN_DAYS,
} from "../token";

// Settings, Access (#464): every bearer token, with when it was made, when it expires and when it
// was last used. A token is never shown again; only its name is. No password is asked: the person
// is signed in, and a change names the list it was drawn from, so a list that changed since is
// refused and loaded again (a 409 with the code "stale").

const DEFAULT = "default";
// Why Rename is off for the first token: said for the mouse (title) and for a screen reader.
const KEEPS_NAME = "default keeps its name, so that going back works";

function Expiry({ token }: { token: TokenInfo }): ReactNode {
  if (token.expires === null) {
    return (
      <span className="hint">
        {token.name === DEFAULT ? "never (kept so going back works)" : "never"}
      </span>
    );
  }
  const now = Date.now() / 1000;
  const date = shortDate(token.expires);
  if (token.state === "expired" || token.expires <= now) {
    return <span className="pill pill-warning">expired {date}</span>;
  }
  const days = daysLeft(token.expires, now);
  if (token.state === "expiring" || days <= WARN_DAYS) {
    return (
      <>
        {date}{" "}
        <span className="pill pill-warning">
          in {days} {days === 1 ? "day" : "days"}
        </span>
      </>
    );
  }
  return <>{date}</>;
}

export function AccessPage(): ReactNode {
  const [list, setList] = useState<TokenList | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [making, setMaking] = useState(false);
  const [renaming, setRenaming] = useState<TokenInfo | null>(null);
  const [revoking, setRevoking] = useState<TokenInfo | null>(null);
  const [said, setSaid] = useState<string | null>(null);
  // Where focus goes when a dialog closes and what had it is gone (a revoked row, a list that
  // changed): the button that makes a token, or the renamed token's own Rename button.
  const makeButton = useRef<HTMLButtonElement>(null);
  const [landed, setLanded] = useState<{ rename: string | null } | null>(null);
  const [instructions, setInstructions] = useState<string | undefined>(undefined);
  // Only the latest read may set the list.
  const latest = useRef(0);

  const load = useCallback(async (): Promise<void> => {
    const id = ++latest.current;
    try {
      const read = await tokenList();
      if (id === latest.current) {
        setList(read);
        setError(null);
      }
    } catch (caught) {
      if (id === latest.current) {
        setError(describeError(caught));
      }
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  // The prompt text for the dialog's last step. Without it the step is left out.
  useEffect(() => {
    home()
      .then((read) => setInstructions(read.instructions))
      .catch(() => undefined);
  }, []);

  const keepsName = useId();
  useEffect(() => {
    if (landed === null) {
      return;
    }
    // The dialog has been taken away, and its cleanup has given focus to its opener if that is
    // still there. Anything else is on the body: put it somewhere a keyboard can go on from.
    const rename =
      landed.rename === null
        ? null
        : document.querySelector<HTMLElement>(`button[aria-label="Rename ${landed.rename}"]`);
    if (rename !== null) {
      rename.focus();
    } else if (document.activeElement === null || document.activeElement === document.body) {
      makeButton.current?.focus();
    } else if (landed.rename === null && !document.activeElement.isConnected) {
      makeButton.current?.focus();
    }
    setLanded(null);
  }, [landed]);

  const address = new URL("mcp", document.baseURI).href;
  const expiring = list?.tokens.filter((t) => t.state === "expiring").length ?? 0;
  const expired = list?.tokens.filter((t) => t.state === "expired").length ?? 0;
  return (
    <>
      <PageToolbar title="Access">
        <button
          ref={makeButton}
          type="button"
          className="primary"
          onClick={() => setMaking(true)}
        >
          <Plus size={16} aria-hidden />
          Make a token
        </button>
        <button type="button" onClick={() => void load()}>
          <RefreshCw size={16} aria-hidden />
          Refresh
        </button>
      </PageToolbar>
      <ErrorNote message={error} />
      {/* Always in the page, so that what is put in it is read out when it appears. */}
      <div role="status" aria-live="polite">
        {said !== null && <p className="ok">{said}</p>}
      </div>
      <section className="card">
        <p>
          Each assistant that connects over HTTP uses a token of its own, so you can see which one
          made a call and cut off one without the others. A token is shown once when it is made, and
          only its hash is kept.
        </p>
        {list !== null && (
          <p className="hint">
            {tokenCountLine(list.tokens.length, expiring, expired).replace(
              /^(\d+ tokens?)/,
              `$1 of ${list.max}`,
            )}{" "}
            Revoking a token ends its open sessions within seconds.
          </p>
        )}
        {list !== null && list.tokens.length === 0 && (
          <p>No token yet. Make one to connect an assistant over HTTP.</p>
        )}
        {list !== null && list.tokens.length > 0 && (
          <table className="table activity tokens">
            <caption className="visually-hidden">Bearer tokens</caption>
            <thead>
              <tr>
                <th scope="col">Name</th>
                <th scope="col">Made</th>
                <th scope="col">Expires</th>
                <th scope="col">Last used</th>
                <th scope="col">
                  <span className="visually-hidden">Actions</span>
                </th>
              </tr>
            </thead>
            <tbody>
              {list.tokens.map((token) => (
                <tr key={token.id}>
                  <td data-label="Name">
                    <code>{token.name}</code>
                  </td>
                  <td className="nowrap" data-label="Made">
                    {token.made === null ? (
                      <span className="hint">before names</span>
                    ) : (
                      <Ago time={token.made} />
                    )}
                  </td>
                  <td data-label="Expires">
                    <Expiry token={token} />
                  </td>
                  <td className="nowrap" data-label="Last used">
                    {token.last_used === null && token.last_used_known === false ? (
                      <span className="hint">not known</span>
                    ) : token.last_used === null ? (
                      <span className="pill pill-warning">never used</span>
                    ) : (
                      <Ago time={token.last_used} />
                    )}
                  </td>
                  <td className="nowrap row-end">
                    {token.name === DEFAULT && (
                      <span id={keepsName} className="visually-hidden">
                        {KEEPS_NAME}
                      </span>
                    )}
                    <button
                      type="button"
                      aria-label={`Rename ${token.name}`}
                      disabled={token.name === DEFAULT}
                      title={token.name === DEFAULT ? KEEPS_NAME : undefined}
                      aria-describedby={token.name === DEFAULT ? keepsName : undefined}
                      onClick={() => setRenaming(token)}
                    >
                      <Pencil size={14} aria-hidden /> Rename
                    </button>{" "}
                    <button
                      type="button"
                      className="danger"
                      aria-label={`Revoke ${token.name}`}
                      onClick={() => setRevoking(token)}
                    >
                      <Trash2 size={14} aria-hidden /> Revoke
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>
      {making && (
        <TokenDialog
          address={address}
          instructions={instructions}
          onMade={() => void load()}
          onClose={() => {
            setMaking(false);
            setLanded({ rename: null });
            void load();
          }}
        />
      )}
      {renaming !== null && (
        <RenameDialog
          token={renaming}
          revision={list?.revision ?? null}
          onClose={() => {
            setRenaming(null);
            setLanded({ rename: null });
          }}
          onDone={(next, to) => {
            setList(next);
            setSaid(`Renamed ${renaming.name} to ${to}.`);
            setRenaming(null);
            setLanded({ rename: to });
          }}
          onStale={load}
        />
      )}
      {revoking !== null && (
        <RevokeDialog
          token={revoking}
          revision={list?.revision ?? null}
          onClose={() => {
            setRevoking(null);
            setLanded({ rename: null });
          }}
          onDone={(next) => {
            setList(next);
            setSaid(`Revoked ${revoking.name}. Other tokens keep working.`);
            setRevoking(null);
            setLanded({ rename: null });
          }}
          onStale={load}
        />
      )}
    </>
  );
}

// A refusal as the dialog says it: a stale list is its own sentence, and the page loads anew.
async function refused(caught: unknown, reload: () => Promise<void>): Promise<string> {
  if (caught instanceof ApiError && caught.status === 409 && caught.code === "stale") {
    await reload();
    return TOKEN_STALE;
  }
  return describeError(caught);
}

function RenameDialog({
  token,
  revision,
  onClose,
  onDone,
  onStale,
}: {
  token: TokenInfo;
  revision: string | null;
  onClose: () => void;
  onDone: (list: TokenList, to: string) => void;
  onStale: () => Promise<void>;
}): ReactNode {
  const [to, setTo] = useState(token.name);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const hint = useId();
  async function save(): Promise<void> {
    if (revision === null) {
      return;
    }
    setBusy(true);
    setError(null);
    try {
      onDone(await renameToken(token.name, to, revision), to);
    } catch (caught) {
      setError(await refused(caught, onStale));
    } finally {
      setBusy(false);
    }
  }
  return (
    <Modal
      title={`Rename ${token.name}`}
      onClose={onClose}
      footer={
        <>
          <button type="button" onClick={onClose}>
            Cancel
          </button>
          <button
            type="submit"
            form="token-rename"
            className="primary"
            disabled={busy || to === token.name || revision === null}
          >
            Rename
          </button>
        </>
      }
    >
      <form
        id="token-rename"
        className="form"
        onSubmit={(event) => {
          event.preventDefault();
          void save();
        }}
      >
        <p>
          The token itself does not change, so nothing that uses it needs the new name. Activity
          shows the new name for its past calls too.
        </p>
        <label>
          New name
          <input
            value={to}
            onChange={(event) => setTo(event.target.value)}
            maxLength={24}
            required
            autoFocus
            autoComplete="off"
            spellCheck={false}
            aria-describedby={hint}
          />
          <span className="hint" id={hint}>
            {NAME_HINT}
          </span>
        </label>
        <ErrorNote message={error} />
      </form>
    </Modal>
  );
}

function RevokeDialog({
  token,
  revision,
  onClose,
  onDone,
  onStale,
}: {
  token: TokenInfo;
  revision: string | null;
  onClose: () => void;
  onDone: (list: TokenList) => void;
  onStale: () => Promise<void>;
}): ReactNode {
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const sessions = token.open_sessions;
  async function revoke(): Promise<void> {
    if (revision === null) {
      return;
    }
    setBusy(true);
    setError(null);
    try {
      onDone(await revokeToken(token.name, revision));
    } catch (caught) {
      setError(await refused(caught, onStale));
    } finally {
      setBusy(false);
    }
  }
  return (
    <Modal
      title={`Revoke ${token.name}?`}
      onClose={onClose}
      footer={
        <>
          <span className="spacer" />
          <button type="button" onClick={onClose}>
            Keep it
          </button>
          <button
            type="button"
            className="danger"
            disabled={busy || revision === null}
            onClick={() => void revoke()}
          >
            <KeyRound size={16} aria-hidden />
            Revoke {token.name}
          </button>
        </>
      }
    >
      <div className="revoke">
        <p role="alert" className="warn-line">
          <TriangleAlert size={16} aria-hidden /> This cuts off every client that uses{" "}
          <strong>{token.name}</strong>. They stop working until they are given another token.
        </p>
        <ul>
          <li>
            {token.last_used === null && token.last_used_known === false ? (
              "It is not known when it was last used."
            ) : token.last_used === null ? (
              "It has never been used."
            ) : (
              <>
                Last used <Ago time={token.last_used} />
                {token.last_client === null
                  ? ", by a client that is not known"
                  : ` by ${token.last_client}`}
                {token.last_address !== null && <> from {token.last_address}</>}.
              </>
            )}
          </li>
          <li>
            {sessions === null
              ? "Open sessions with it end within seconds, at the next message."
              : sessions === 0
                ? "No session is open with it now."
                : `${sessions} ${sessions === 1 ? "session is" : "sessions are"} open with it now. ${sessions === 1 ? "It ends" : "They end"} within seconds, at the next message.`}
          </li>
          {token.name === DEFAULT && (
            <li>
              This is the token made before tokens had names. Going back to 0.6.1 later will then
              have no token until you run <code>mcparr token</code>.
            </li>
          )}
          <li>This cannot be undone. Other tokens keep working.</li>
        </ul>
        <ErrorNote message={error} />
      </div>
    </Modal>
  );
}

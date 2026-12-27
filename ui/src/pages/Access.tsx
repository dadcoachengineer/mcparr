import { KeyRound, Pencil, Plus, RefreshCw, Trash2, TriangleAlert } from "lucide-react";
import { type ReactNode, useCallback, useEffect, useId, useRef, useState } from "react";

import {
  ApiError,
  describeError,
  home,
  renameToken,
  revokeToken,
  setTokenTier,
  type Tier,
  type TierLevel,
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
  DEFAULT_STAYS,
  NAME_HINT,
  shortDate,
  TIER_NAMES,
  TIERS,
  TOKEN_STALE,
  tokenCountLine,
  WARN_DAYS,
} from "../token";

// Settings, Access (#464): every bearer token, with when it was made, when it expires and when it
// was last used. A token is never shown again; only its name is. No password is asked: the person
// is signed in, and a change names the list it was drawn from, so a list that changed since is
// refused and loaded again (a 409 with the code "stale"). Each token has a level, how far it may
// go: read-only unless it was raised here.

const DEFAULT = "default";
// Why the first token's name cannot be changed.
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
  // By id, so that the dialog shows the token as the latest list has it.
  const [editingId, setEditing] = useState<string | null>(null);
  const [revoking, setRevoking] = useState<TokenInfo | null>(null);
  const [said, setSaid] = useState<string | null>(null);
  // Where focus goes when a dialog closes and what had it is gone (a revoked row, a list that
  // changed): the button that makes a token, or the edited token's own Edit button.
  const makeButton = useRef<HTMLButtonElement>(null);
  const [landed, setLanded] = useState<{ edit: string | null } | null>(null);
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

  const editing = list?.tokens.find((token) => token.id === editingId) ?? null;
  const gone = editingId !== null && list !== null && editing === null;
  useEffect(() => {
    if (gone) {
      setEditing(null);
      setSaid("That token is no longer in the list.");
      setLanded({ edit: null });
    }
  }, [gone]);

  // The prompt text for the dialog's last step. Without it the step is left out.
  useEffect(() => {
    home()
      .then((read) => setInstructions(read.instructions))
      .catch(() => undefined);
  }, []);

  useEffect(() => {
    if (landed === null) {
      return;
    }
    // The dialog has been taken away, and its cleanup has given focus to its opener if that is
    // still there. Anything else is on the body: put it somewhere a keyboard can go on from.
    const edit =
      landed.edit === null
        ? null
        : document.querySelector<HTMLElement>(`button[aria-label="Edit ${landed.edit}"]`);
    if (edit !== null) {
      edit.focus();
    } else if (document.activeElement === null || document.activeElement === document.body) {
      makeButton.current?.focus();
    } else if (landed.edit === null && !document.activeElement.isConnected) {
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
          <>
          <LevelNotes tokens={list.tokens} />
          <table className="table activity tokens">
            <caption className="visually-hidden">Bearer tokens</caption>
            <thead>
              <tr>
                <th scope="col">Name</th>
                <th scope="col">Level</th>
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
                  <td data-label="Level">
                    {token.tier === "read" ? (
                      TIER_NAMES.read
                    ) : (
                      <span className="pill pill-warning">{TIER_NAMES[token.tier]}</span>
                    )}
                    {token.tier_fault === true && <span className="reason hint">not readable</span>}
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
                    <button
                      type="button"
                      aria-label={`Edit ${token.name}`}
                      onClick={() => setEditing(token.id)}
                    >
                      <Pencil size={14} aria-hidden /> Edit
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
          </>
        )}
      </section>
      {making && (
        <TokenDialog
          address={address}
          instructions={instructions}
          onMade={() => void load()}
          onClose={() => {
            setMaking(false);
            setLanded({ edit: null });
            void load();
          }}
        />
      )}
      {editing !== null && (
        <EditDialog
          token={editing}
          levels={list?.levels ?? []}
          revision={list?.revision ?? null}
          onClose={() => {
            setEditing(null);
            setLanded({ edit: null });
          }}
          onDone={(next, name, words) => {
            setList(next);
            setSaid(words);
            setEditing(null);
            setLanded({ edit: name });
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
            setLanded({ edit: null });
          }}
          onDone={(next) => {
            setList(next);
            setSaid(`Revoked ${revoking.name}. Other tokens keep working.`);
            setRevoking(null);
            setLanded({ edit: null });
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

// Each token that is above read-only, or whose level cannot be read, by name, with what to do.
function LevelNotes({ tokens }: { tokens: TokenInfo[] }): ReactNode {
  const noted = tokens.filter((token) => token.tier !== "read" || token.tier_fault === true);
  if (noted.length === 0) {
    return null;
  }
  return (
    <ul className="level-notes measure">
      {noted.map((token) => (
        <li key={token.id}>
          <code>{token.name}</code>
          {token.tier_fault === true
            ? ": its level in tokens.json cannot be read, so it is read-only. Choose Edit, pick a " +
              "level and Save to replace it."
            : `: ${TIER_NAMES[token.tier]}. To make it read-only again, choose Edit and set ` +
              "Read only."}
        </li>
      ))}
    </ul>
  );
}

// The name and the level of one token. One Save makes one change: a rename sets the level back
// to read-only, so the two are not sent together.
function EditDialog({
  token,
  levels,
  revision,
  onClose,
  onDone,
  onStale,
}: {
  token: TokenInfo;
  levels: TierLevel[];
  revision: string | null;
  onClose: () => void;
  onDone: (list: TokenList, name: string, words: string) => void;
  onStale: () => Promise<void>;
}): ReactNode {
  const [to, setTo] = useState(token.name);
  const [tier, setTier] = useState<Tier>(token.tier);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  // A name or a level changed elsewhere, which a stale save reads, replaces what was chosen.
  const [was, setWas] = useState({ name: token.name, tier: token.tier });
  if (was.name !== token.name || was.tier !== token.tier) {
    setWas({ name: token.name, tier: token.tier });
    // Only what changed: a name being typed is kept where the level alone moved.
    if (was.name !== token.name) {
      setTo(token.name);
    }
    setTier(token.tier);
  }
  const nameHint = useId();
  const tierHint = useId();
  const first = token.name === DEFAULT;
  const renamed = to !== token.name;
  // A rename sets the level back to read-only, which is what is shown while one is typed.
  const chosen: Tier = renamed ? "read" : tier;
  const raising = TIERS.indexOf(chosen) > TIERS.indexOf(token.tier);
  // Read-only, the token's own level and, but for default, the levels this version can use.
  const offered = TIERS.filter(
    (level) =>
      level === "read" ||
      level === token.tier ||
      (!first && levels.some((known) => known.tier === level)),
  );
  const actions = levels.find((level) => level.tier === chosen)?.actions ?? [];
  const usable = levels.some((level) => level.actions.length > 0);
  // A level that could not be read can be saved as it is shown, which writes it again.
  const unchanged = tier === token.tier && token.tier_fault !== true;

  async function save(): Promise<void> {
    if (revision === null) {
      return;
    }
    setBusy(true);
    setError(null);
    try {
      if (renamed) {
        const reset = token.tier === "read" ? "" : " It is read-only now.";
        onDone(
          await renameToken(token.name, to, revision),
          to,
          `Renamed ${token.name} to ${to}.${reset}`,
        );
      } else {
        onDone(
          await setTokenTier(token.name, tier, revision),
          token.name,
          `${token.name} is now: ${TIER_NAMES[tier]}.`,
        );
      }
    } catch (caught) {
      setError(await refused(caught, onStale));
    } finally {
      setBusy(false);
    }
  }

  let about = "Can look at your stack, and changes nothing.";
  if (chosen !== "read") {
    about =
      actions.length > 0
        ? `Can look, and can also ask for: ${actions.join(", ")}. Only where that is switched ` +
          "on under Changes."
        : "No change needs this level.";
  }
  if (!usable) {
    const none = "This version of MCParr has no change an assistant can make.";
    about = chosen === "read" ? `${about} ${none}` : none;
  }

  return (
    <Modal
      title={`Edit ${token.name}`}
      onClose={onClose}
      footer={
        <>
          <button type="button" onClick={onClose}>
            Cancel
          </button>
          <button
            type="submit"
            form="token-edit"
            className="primary"
            disabled={busy || (!renamed && unchanged) || revision === null}
          >
            Save
          </button>
        </>
      }
    >
      <form
        id="token-edit"
        className="form"
        onSubmit={(event) => {
          event.preventDefault();
          void save();
        }}
      >
        <p>
          The token itself does not change, so nothing that uses it needs to be told. Activity shows
          a new name for its past calls too.
        </p>
        <label>
          Name
          <input
            value={to}
            onChange={(event) => setTo(event.target.value)}
            maxLength={24}
            required
            autoFocus={!first}
            disabled={first}
            autoComplete="off"
            spellCheck={false}
            aria-describedby={nameHint}
          />
          <span className="hint" id={nameHint}>
            {first ? KEEPS_NAME : NAME_HINT}
          </span>
        </label>
        <label>
          Level
          <select
            value={chosen}
            disabled={busy || renamed || offered.length < 2}
            onChange={(event) => setTier(event.target.value as Tier)}
            aria-describedby={tierHint}
          >
            {offered.map((level) => (
              <option key={level} value={level}>
                {TIER_NAMES[level]}
              </option>
            ))}
          </select>
          <span className="hint" id={tierHint}>
            {about}
            {usable && first && ` ${DEFAULT_STAYS}`}
          </span>
        </label>
        {renamed && token.tier !== "read" && (
          <p className="warn" role="status">
            A rename sets the level back to Read only. Raise it again after saving the new name.
          </p>
        )}
        {renamed && token.tier === "read" && usable && !first && (
          <p className="hint" role="status">
            Save the new name first, then set the level.
          </p>
        )}
        {raising && (
          <p className="warn" role="status">
            Once saved, every client that uses <strong>{token.name}</strong> can ask for these
            changes. Give it to one assistant, and keep that assistant asking you before it runs a
            tool: don&apos;t set it to always allow.
          </p>
        )}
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

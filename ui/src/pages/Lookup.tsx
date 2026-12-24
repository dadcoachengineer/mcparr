import { Eraser, Search } from "lucide-react";
import { type ReactNode, useCallback, useEffect, useRef, useState } from "react";

import {
  describeError,
  type LookupAnswer,
  lookupMarkers,
  type LookupPage as LookupInfo,
  lookupPage,
  type LookupResult,
} from "../api";
import { ErrorNote, PageToolbar } from "../components/Layout";
import { formatTime } from "../hooks";
import { MARKER_KIND_WORDS } from "../markers";
import { Ago } from "../components/Ago";

// Lookup (#333, 4h): what a marker such as [REDACTED-IP-3] stands for. MCParr never gives the
// value to the assistant; a person signed in to this page gets it.
// The values are in the server's memory only.

// A pause after the last key or paste, so a lookup is not sent for every character.
const TYPING_MS = 300;
const EXAMPLE = "[REDACTED-IP-3] refuses connections";

// A marker named in the address (`#/lookup?m=[REDACTED-IP-3]`), which Activity links to.
function markerFromHash(): string {
  const query = window.location.hash.split("?")[1] ?? "";
  return new URLSearchParams(query).get("m") ?? "";
}

export function LookupPage(): ReactNode {
  const [text, setText] = useState(markerFromHash);
  const [info, setInfo] = useState<LookupInfo | null>(null);
  const [answer, setAnswer] = useState<LookupAnswer | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  // Which question the last answer is for: a slow answer to an older one is dropped.
  const sequence = useRef(0);

  const ask = useCallback(async (question: string): Promise<void> => {
    sequence.current += 1;
    const mine = sequence.current;
    if (question.trim() === "") {
      setAnswer(null);
      setBusy(false);
      return;
    }
    setBusy(true);
    try {
      const reply = await lookupMarkers(question);
      if (mine === sequence.current) {
        setAnswer(reply);
        setError(null);
      }
    } catch (caught) {
      if (mine === sequence.current) {
        setError(describeError(caught));
      }
    } finally {
      if (mine === sequence.current) {
        setBusy(false);
      }
    }
  }, []);

  useEffect(() => {
    lookupPage()
      .then(setInfo)
      .catch((caught: unknown) => setError(describeError(caught)));
  }, []);

  // A paste or a keystroke looks up on its own after a pause; the button and Enter look up now.
  useEffect(() => {
    const timer = window.setTimeout(() => void ask(text), TYPING_MS);
    return () => window.clearTimeout(timer);
  }, [text, ask]);

  const shown: LookupInfo | null = answer ?? info;

  return (
    <>
      <PageToolbar title="Lookup">
        <button
          type="button"
          disabled={text === ""}
          onClick={() => {
            setText("");
            document.getElementById("lookup-text")?.focus();
          }}
        >
          <Eraser size={16} aria-hidden />
          Clear
        </button>
      </PageToolbar>
      <ErrorNote message={error} />
      <p className="hint page-hint">
        When an assistant reads a result from MCParr, a masked address, host name, email, user name,
        tracker name or person&apos;s name shows as a marker such as <code>[REDACTED-IP-3]</code>.
        MCParr never gives the value to the assistant. If it tells you that{" "}
        <code>[REDACTED-IP-3]</code> refuses connections, paste the marker here, or the whole
        sentence, to see which machine that is. Only you see this page, signed in. Each time you
        look, the value is checked against the credentials MCParr holds, and one that matches is
        not shown.
      </p>
      <form
        className="lookup-form"
        onSubmit={(event) => {
          event.preventDefault();
          void ask(text);
        }}
      >
        <label htmlFor="lookup-text">Marker, or a sentence that holds one</label>
        <textarea
          id="lookup-text"
          rows={2}
          value={text}
          placeholder={EXAMPLE}
          spellCheck={false}
          autoComplete="off"
          aria-describedby="lookup-help"
          onChange={(event) => setText(event.target.value)}
          onKeyDown={(event) => {
            // Enter looks up; Shift+Enter is a line break.
            if (event.key === "Enter" && !event.shiftKey) {
              event.preventDefault();
              void ask(text);
            }
          }}
        />
        <p id="lookup-help" className="hint">
          Paste a whole chat if you like: in a sentence only the exact form{" "}
          <code>[REDACTED-IP-3]</code> counts, since anyone can write another. A marker typed alone
          can be written loosely, as <code>ip 3</code> or <code>IP-3</code>. The lookup runs when
          you stop typing, or press Enter.
        </p>
        <button type="submit" className="primary" disabled={busy || text.trim() === ""}>
          <Search size={16} aria-hidden />
          Look up
        </button>
      </form>
      <div aria-live="polite" className="lookup-answers">
        {answer !== null && <Answers answer={answer} />}
      </div>
      <Numbers info={shown} />
      <HowItWorks info={shown} />
    </>
  );
}

function Answers({ answer }: { answer: LookupAnswer }): ReactNode {
  if (!answer.available) {
    return (
      <p className="warn">
        This MCParr has no numbers to look up. Numbers are given only in results sent to an
        assistant over HTTP, so a <code>--stdio</code> MCParr has none.
      </p>
    );
  }
  return (
    <>
      {answer.results.length === 0 && <Nothing answer={answer} />}
      {answer.results.some((r) => r.status === "found") && (
        <p className="warn" id="lookup-keep-out">
          Keep this out of your chat: if you paste it there, the assistant has it.
        </p>
      )}
      {answer.results.map((result) => (
        <Result key={result.marker} result={result} answer={answer} />
      ))}
      {answer.foreign && (
        <p className="warn">
          That text holds something that looks like a marker but is not one of MCParr&apos;s own
          (no brackets, another number form or another case), so it was not looked up. Someone
          else may have written it, in a torrent&apos;s name for example. MCParr writes markers
          exactly like <code>[REDACTED-IP-3]</code>. To look up one you typed another way, put only
          it in the box.
        </p>
      )}
      {answer.results.some((r) => r.status === "found") && (
        <p className="hint">
          In this run of the server a number
          stands for one value in every chat and session of every assistant
          {answer.kept ? ", and is never used for another value, also after a restart" : ""}
          {answer.started_at !== null && <> (this run began {formatTime(answer.started_at)})</>}.
          A number from before it is no longer known.
        </p>
      )}
      {answer.more > 0 && (
        <p className="warn">
          {answer.more} more {answer.more === 1 ? "marker was" : "markers were"} left out: at
          most {answer.limits.markers} are looked up at once.
        </p>
      )}
    </>
  );
}

function Nothing({ answer }: { answer: LookupAnswer }): ReactNode {
  if (answer.internal) {
    return (
      <p className="warn">
        That form, with a <code>~</code> in it, exists only inside MCParr while a tool runs. An
        assistant never sees it. Look up the marker the assistant wrote: it ends in a plain number,
        such as <code>[REDACTED-IP-3]</code>.
      </p>
    );
  }
  if (answer.plain) {
    return (
      <p className="warn">
        A marker with no number, such as <code>[REDACTED]</code> or <code>[REDACTED-IP]</code>, has
        nothing to look up. Either it hides a credential, which MCParr never keeps; or it was one
        of more than 16 of its kind in one result, and only the first 16 get numbers; or it comes
        from the log, Activity, the log export or a <code>--stdio</code> MCParr, which give no
        numbers. For the last two, ask the assistant to run the tool again over HTTP.
      </p>
    );
  }
  return (
    <p className="warn">
      No marker with a number was found in that text. A marker looks like{" "}
      <code>[REDACTED-IP-3]</code>: a kind ({MARKER_KIND_WORDS}) and a number.
    </p>
  );
}

function Who({ tool, at }: { tool: string | undefined; at: number | undefined }): ReactNode {
  if (at === undefined) {
    return null;
  }
  return (
    <>
      <Ago time={at} />
      {tool !== undefined && tool !== "" && (
        <>
          , by <code>{tool}</code>
        </>
      )}
    </>
  );
}

function Result({ result, answer }: { result: LookupResult; answer: LookupAnswer }): ReactNode {
  const started = answer.started_at;
  const given = answer.given[result.kind] ?? 0;
  return (
    <section className="card lookup-result" aria-labelledby={`found-${result.marker}`}>
      <h2 id={`found-${result.marker}`}>
        <code>{result.marker}</code>
        <span className="sub">{result.kind_label}</span>
        <span className={result.status === "found" ? "pill" : "pill pill-warning"}>
          {STATUS[result.status]}
        </span>
      </h2>
      {result.status === "found" && result.value !== undefined && (
        <>
          <dl className="facts">
            <dt>Value</dt>
            <dd>
              <code className="lookup-value" dir="auto">
                {result.value}
              </code>
              {result.mixed_script === true && (
                <span className="why">
                  This value holds letters of another script that can look like Latin ones. Check
                  it character by character before you trust it.
                </span>
              )}
            </dd>
            <dt>Seen in results of</dt>
            <dd>
              {(result.services ?? []).length === 0
                ? "no service name was kept"
                : (result.services ?? []).join(", ")}
            </dd>
            <dt>First given</dt>
            <dd>
              <Who at={result.given_at} tool={result.given_by} />
            </dd>
            <dt>Last seen</dt>
            <dd>
              <Who at={result.last_seen} tool={result.last_seen_by} />
            </dd>
          </dl>
        </>
      )}
      {result.status === "gone" && (
        <p>
          MCParr gave <code>{result.marker}</code> earlier but no longer holds its value. It keeps
          only the {answer.limits.per_kind.toLocaleString()} values of each kind seen most
          recently, and drops any value that is, or has become, a credential. Ask the assistant to
          run the tool again for a new number
          {answer.kept ? ". An old number is never used for another value" : ""}.
        </p>
      )}
      {result.status === "before" && (
        <p>
          This server gave <code>{result.marker}</code> before it started
          {started !== null && <> ({formatTime(started)})</>}. It does not keep values over a
          restart, so what it stood for is no longer known
          {answer.kept ? ", and the number is never given to another value" : ""}. Ask the
          assistant to run the tool again and look up the new marker.
        </p>
      )}
      {result.status === "never" && (
        <p>
          This server has not given <code>{result.marker}</code>
          {given === 0
            ? ` yet: it has numbered no ${inSentence(result.kind_label)} since it started`
            : `: the highest ${inSentence(result.kind_label)} number it has given is ${given}`}
          {started !== null && <> (it started {formatTime(started)})</>}. The chat that wrote it
          probably ran against another MCParr server, or the number was made up. Ask the assistant
          to run the tool again and look up the new marker.
        </p>
      )}
    </section>
  );
}

// A kind's name starts with a capital as a label; inside a sentence it does not (IP stays).
function inSentence(label: string): string {
  return label.startsWith("IP") ? label : label.charAt(0).toLowerCase() + label.slice(1);
}

const STATUS: Record<LookupResult["status"], string> = {
  found: "known",
  gone: "not kept any more",
  before: "no longer known",
  never: "not given",
};

function Numbers({ info }: { info: LookupInfo | null }): ReactNode {
  if (info === null || !info.available) {
    return null;
  }
  const kinds = Object.keys(info.kinds);
  const total = kinds.reduce((sum, kind) => sum + (info.counts[kind] ?? 0), 0);
  return (
    <section className="card" aria-labelledby="lookup-numbers">
      <h2 id="lookup-numbers">What this server holds</h2>
      <p className="hint">
        {total === 0
          ? "No value has a number yet."
          : `${total.toLocaleString()} ${total === 1 ? "value has" : "values have"} a number.`}{" "}
        {info.started_at !== null && <>The server started {formatTime(info.started_at)}.</>}
      </p>
      {!info.kept && (
        <p className="warn">
          The highest numbers could not be stored or read. They go on in memory, and after the
          next start they may begin again: a number from an older chat may then stand for another
          value.
        </p>
      )}
      <table className="table lookup-counts">
        <thead>
          <tr>
            <th scope="col">Kind</th>
            <th scope="col">Marker</th>
            <th scope="col">Held now</th>
            <th scope="col">Highest number given</th>
          </tr>
        </thead>
        <tbody>
          {kinds.map((kind) => (
            <tr key={kind}>
              <th scope="row">{info.kinds[kind]}</th>
              <td data-label="Marker">
                <code>[REDACTED-{kind}-n]</code>
              </td>
              <td data-label="Held now">{info.counts[kind] ?? 0}</td>
              <td data-label="Highest given">{info.given[kind] ?? 0}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </section>
  );
}

function HowItWorks({ info }: { info: LookupInfo | null }): ReactNode {
  const limits = info?.limits ?? { per_kind: 4096, length: 320, markers: 20 };
  return (
    <details className="card lookup-how">
      <summary>How the numbers work</summary>
      <ul>
        <li>
          A value gets its number the first time a result with it goes to an assistant over HTTP,
          and keeps it in every later result, for every assistant, until MCParr restarts. The same
          machine written two ways (<code>NAS.example</code>, <code>nas.example.</code>) has one
          number.
        </li>
        <li>
          The values are kept in the memory of the server only: in no file, log, export, Activity
          row or tool result, and a restart forgets them. The database keeps only the highest
          number of each kind
          {info?.kept === false ? " (it could not be kept now)" : ", so a number is never given to another value"}
          , and one from before a restart is no longer known.
        </li>
        <li>
          At most {limits.per_kind.toLocaleString()} values of a kind are kept, each up to{" "}
          {limits.length} characters. When it is full, the value seen longest ago is forgotten, and
          its number is never given again. A value that becomes a credential is forgotten at the
          next reload, and is checked again here.
        </li>
        <li>
          One result numbers at most 16 values of a kind. The rest read{" "}
          <code>[REDACTED-IP]</code>, <code>[REDACTED-EMAIL]</code> or <code>[REDACTED]</code>, and
          have nothing to look up. A <code>--stdio</code> process gives no numbers.
        </li>
        <li>
          A credential, a login, and a user name that is also held as a credential are not kept, and
          each lookup checks the value again against the credentials held now. A tracker or
          person&apos;s name is kept as first written, decoded and cleaned.
        </li>
        <li>
          Only a person signed in to this web interface can look up. The token an assistant uses
          opens nothing here. This page writes nothing and logs no lookup.
        </li>
      </ul>
    </details>
  );
}

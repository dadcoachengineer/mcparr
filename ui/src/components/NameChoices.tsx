import { RefreshCw } from "lucide-react";
import { type ReactNode, useEffect, useId, useLayoutEffect, useRef, useState } from "react";

import { type Choices, describeError, instanceChoices } from "../api";

// An option that is a list of names, chosen from the names the app gives (#503): each a checkbox,
// none checked in advance and no "select all", since a choice can open more than its owner expects.
// The value is the option's JSON text, as the form keeps every option, so a save sends the same
// list as before; the JSON field itself is shown with the advanced setting. A checked name that the
// app no longer has stays, marked, until it is unchecked, and a save never drops a name unseen.
// Written for any option of that kind: it knows nothing of containers but the words it is given.

interface Props {
  // What the option is called, and what one of its names is called, for the words around the list.
  label: string;
  noun: string;
  nouns: string;
  description: string | null;
  option: string;
  // The saved instance the names are read from; null for one that is not saved yet.
  instance: string | null;
  value: string;
  onChange: (value: string) => void;
  advanced: boolean;
}

type Names =
  | { state: "loading" }
  | { state: "ready"; names: string[] }
  | { state: "unreadable"; why: string };

// The names the JSON text holds, or null where it is not a list of text.
export function parseNames(value: string): string[] | null {
  if (value.trim() === "") {
    return [];
  }
  try {
    const parsed: unknown = JSON.parse(value);
    return Array.isArray(parsed) && parsed.every((item) => typeof item === "string")
      ? (parsed as string[])
      : null;
  } catch {
    return null;
  }
}

const byName = (a: string, b: string): number =>
  a.localeCompare(b, undefined, { numeric: true, sensitivity: "base" }) || (a < b ? -1 : a > b ? 1 : 0);

export function NameChoices({
  label,
  noun,
  nouns,
  description,
  option,
  instance,
  value,
  onChange,
  advanced,
}: Props): ReactNode {
  const [found, setFound] = useState<Names>(
    instance === null ? { state: "unreadable", why: "" } : { state: "loading" },
  );
  const [search, setSearch] = useState("");
  const [typed, setTyped] = useState("");
  const [typedProblem, setTypedProblem] = useState<string | null>(null);
  const [round, setRound] = useState(0);
  const root = useRef<HTMLFieldSetElement>(null);
  const refocus = useRef<string | null>(null);
  const searchId = useId();
  const typedId = useId();
  const problemId = useId();

  useEffect(() => {
    if (instance === null) {
      return;
    }
    let current = true;
    setFound({ state: "loading" });
    void (async (): Promise<void> => {
      let answer: Choices;
      try {
        answer = await instanceChoices(instance, option);
      } catch (caught) {
        answer = { names: null, error: describeError(caught) };
      }
      if (!current) {
        return;
      }
      setFound(
        answer.names === null
          ? { state: "unreadable", why: answer.error ?? "no answer" }
          : { state: "ready", names: [...answer.names].sort(byName) },
      );
    })();
    return () => {
      current = false;
    };
  }, [instance, option, round]);

  const selected = parseNames(value);
  const readable = selected !== null;
  const chosen = [...(selected ?? [])].sort(byName);
  const known = found.state === "ready" ? new Set(found.names) : null;
  const picked = new Set(chosen);
  const wanted = search.trim().toLowerCase();
  const others =
    found.state === "ready"
      ? found.names.filter(
          (name) => !picked.has(name) && (wanted === "" || name.toLowerCase().includes(wanted)),
        )
      : [];

  // A name that moves between the lists keeps the focus it had.
  useLayoutEffect(() => {
    if (refocus.current === null || root.current === null) {
      return;
    }
    const wantedName = refocus.current;
    refocus.current = null;
    for (const box of root.current.querySelectorAll<HTMLInputElement>("input[data-choice]")) {
      if (box.dataset["choice"] === wantedName) {
        box.focus();
      }
    }
  });

  function emit(next: string[]): void {
    onChange(next.length === 0 ? "[]" : JSON.stringify(next, null, 2));
  }

  function toggle(name: string, on: boolean): void {
    refocus.current = name;
    // The list keeps the order it had, and a name added goes at its end: a change is a name more
    // or fewer, and no other line of config.yaml moves.
    const had = selected ?? [];
    emit(on ? [...had, name] : had.filter((item) => item !== name));
  }

  function add(): void {
    const name = typed.trim();
    if (name === "") {
      setTypedProblem(`Type the name of a ${noun}.`);
      return;
    }
    if (picked.has(name)) {
      setTypedProblem(`${name} is checked already.`);
      return;
    }
    setTypedProblem(null);
    setTyped("");
    emit([...(selected ?? []), name]);
  }

  const status =
    found.state === "loading"
      ? `Reading the ${nouns} from the app.`
      : `${chosen.length} checked.`;

  return (
    <fieldset className="name-choices" ref={root}>
      <legend>{label}</legend>
      {description !== null && <p className="hint">{description}</p>}
      {!readable && (
        <p className="field-error" role="alert">
          This is not a list of names. Fix the JSON below, or replace it with a list such as
          [&quot;name&quot;].
        </p>
      )}
      {found.state === "unreadable" && (
        <p className="hint" role="status">
          {instance === null
            ? `The ${nouns} can be listed once the instance is saved. Until then, type a name.`
            : `The ${nouns} can't be read${found.why === "" ? "" : `: ${found.why}`}. Type a name instead.`}
        </p>
      )}
      <p className="hint name-choices-count" role="status" aria-live="polite">
        {status}
      </p>
      {found.state === "ready" && (
        <div className="name-choices-search">
          <label htmlFor={searchId}>Search the {nouns}</label>
          <input
            id={searchId}
            type="search"
            value={search}
            autoComplete="off"
            onChange={(event) => setSearch(event.target.value)}
          />
        </div>
      )}
      {chosen.length > 0 && (
        <ul className="name-choices-list" aria-label={`Checked ${nouns}`}>
          {chosen.map((name) => (
            <li key={name}>
              <label className="checkbox">
                <input
                  type="checkbox"
                  data-choice={name}
                  checked
                  disabled={!readable}
                  onChange={() => toggle(name, false)}
                />
                <span className="choice-name">{name}</span>
                {known !== null && !known.has(name) && (
                  <span className="pill pill-warning">not found</span>
                )}
              </label>
            </li>
          ))}
        </ul>
      )}
      {found.state === "ready" && (
        <ul className="name-choices-list" aria-label={`Other ${nouns}`}>
          {others.map((name) => (
            <li key={name}>
              <label className="checkbox">
                <input
                  type="checkbox"
                  data-choice={name}
                  checked={false}
                  disabled={!readable}
                  onChange={() => toggle(name, true)}
                />
                <span className="choice-name">{name}</span>
              </label>
            </li>
          ))}
          {others.length === 0 && (
            <li className="hint">
              {wanted !== ""
                ? `No ${noun} matches.`
                : found.names.length === 0
                  ? `The app has no ${nouns}.`
                  : `Every ${noun} is checked.`}
            </li>
          )}
        </ul>
      )}
      <div className="name-choices-add">
        <label htmlFor={typedId}>
          {found.state === "ready" ? `Add a ${noun} by name` : `${noun[0]?.toUpperCase() ?? ""}${noun.slice(1)} name`}
        </label>
        <input
          id={typedId}
          value={typed}
          autoComplete="off"
          spellCheck={false}
          aria-invalid={typedProblem !== null}
          aria-describedby={typedProblem !== null ? problemId : undefined}
          disabled={!readable}
          onChange={(event) => {
            setTyped(event.target.value);
            setTypedProblem(null);
          }}
          onKeyDown={(event) => {
            if (event.key === "Enter") {
              event.preventDefault();
              add();
            }
          }}
        />
        <button type="button" onClick={add} disabled={!readable}>
          Add
        </button>
        {instance !== null && (
          <button type="button" onClick={() => setRound((n) => n + 1)} disabled={found.state === "loading"}>
            <RefreshCw size={14} aria-hidden />
            Read the {nouns} again
          </button>
        )}
      </div>
      {typedProblem !== null && (
        <p className="field-error" id={problemId} role="alert">
          {typedProblem}
        </p>
      )}
      {advanced && (
        <label className="name-choices-json">
          {label} (JSON)
          <textarea rows={4} value={value} onChange={(event) => onChange(event.target.value)} />
        </label>
      )}
    </fieldset>
  );
}

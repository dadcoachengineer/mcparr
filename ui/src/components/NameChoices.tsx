import { RefreshCw } from "lucide-react";
import { type ReactNode, useEffect, useId, useLayoutEffect, useRef, useState } from "react";

import { type Choices, type ChoiceItem, describeError, instanceChoices } from "../api";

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
  // What to say above the list, where the names can be read, and where they cannot.
  intro: string;
  introTyped: string;
  option: string;
  // The saved instance the names are read from; null for one that is not saved yet.
  instance: string | null;
  value: string;
  onChange: (value: string) => void;
  advanced: boolean;
  // The address in the form is not the saved one: the names still come from the saved one.
  addressChanged: boolean;
  // Told what the app's names are once they are read (null where they cannot be), so that another
  // part of the form need not ask the app again.
  onRead?: ((names: string[] | null) => void) | undefined;
  // What the server refused in this option (#558): the sentence under the list, tied to it by id,
  // and the list as what the focus goes to.
  problem?: {
    ref: (element: HTMLElement | null) => void;
    message: string | null;
    id: string;
    alert: boolean;
  };
}

type Names =
  | { state: "loading" }
  | { state: "ready"; items: ChoiceItem[] }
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

// More other names than this are folded away until asked for, or found by a search.
const FOLD_FROM = 10;

const byName = (a: string, b: string): number =>
  a.localeCompare(b, undefined, { numeric: true, sensitivity: "base" }) || (a < b ? -1 : a > b ? 1 : 0);

export function NameChoices({
  label,
  noun,
  nouns,
  intro,
  introTyped,
  option,
  instance,
  value,
  onChange,
  advanced,
  addressChanged,
  problem,
  onRead,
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
      onRead?.(answer.names);
      setFound(
        answer.names === null
          ? { state: "unreadable", why: answer.error ?? "no answer" }
          : {
              state: "ready",
              items: (answer.items ?? answer.names.map((name) => ({ name, media: false, stopped: false }))).sort(
                (a, b) => byName(a.name, b.name),
              ),
            },
      );
    })();
    return () => {
      current = false;
    };
  }, [instance, option, round]);

  const selected = parseNames(value);
  const readable = selected !== null;
  const chosen = [...(selected ?? [])].sort(byName);
  const items = found.state === "ready" ? found.items : null;
  const byId = new Map((items ?? []).map((item) => [item.name, item]));
  const picked = new Set(chosen);
  const wanted = search.trim().toLowerCase();
  const rest = (items ?? []).filter(
    (item) => !picked.has(item.name) && (wanted === "" || item.name.toLowerCase().includes(wanted)),
  );
  const media = rest.filter((item) => item.media);
  const other = rest.filter((item) => !item.media);
  const otherTotal = (items ?? []).filter((item) => !item.media && !picked.has(item.name)).length;
  // Folded where there are many, and open when a search finds some in it.
  const folded = otherTotal > FOLD_FROM && (wanted === "" || other.length === 0);
  const [opened, setOpened] = useState(false);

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

  const row = (name: string, isChecked: boolean): ReactNode => {
    const item = byId.get(name);
    return (
      <li key={name}>
        <label className="checkbox">
          <input
            type="checkbox"
            data-choice={name}
            checked={isChecked}
            disabled={!readable}
            onChange={() => toggle(name, !isChecked)}
          />
          <span className="choice-name">{name}</span>
          {items !== null && item === undefined && isChecked && (
            <span className="pill pill-warning">not found</span>
          )}
          {item?.stopped === true && <span className="choice-stopped">stopped</span>}
        </label>
      </li>
    );
  };

  return (
    <fieldset
      className="name-choices"
      ref={(element) => {
        root.current = element;
        // With the JSON field showing, the focus goes there; else to the list.
        if (!advanced) {
          problem?.ref(element);
        }
      }}
      tabIndex={problem?.message != null ? -1 : undefined}
      aria-describedby={problem?.message != null ? problem.id : undefined}
    >
      <legend>{label}</legend>
      {problem?.message != null && (
        <p
          className="field-error"
          id={problem.id}
          role={problem.alert ? "alert" : undefined}
        >
          {problem.message}
        </p>
      )}
      <p className="hint">{found.state === "ready" ? intro : introTyped}</p>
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
      {/* Said to a screen reader as it changes; the group headings show the count to the eye. */}
      <p
        className={found.state === "loading" ? "hint name-choices-count" : "visually-hidden"}
        role="status"
        aria-live="polite"
      >
        {status}
      </p>
      {addressChanged && instance !== null && (
        <p className="hint" role="note">
          These are the containers at the saved address. Save first to see the new host&apos;s.
        </p>
      )}
      {found.state === "ready" && (
        <label className="name-choices-search">
          Search the {nouns}
          <input
            type="search"
            value={search}
            autoComplete="off"
            onChange={(event) => setSearch(event.target.value)}
            onKeyDown={(event) => {
              // A search is no save: Enter would otherwise submit the whole form (#570). An input
              // method's Enter ends its composition, and the browser submits nothing for it.
              if (event.key === "Enter" && !event.nativeEvent.isComposing) {
                event.preventDefault();
              }
            }}
          />
        </label>
      )}
      {chosen.length > 0 && (
        <section className="name-choices-group" aria-label="Checked">
          <h4>Checked ({chosen.length})</h4>
          <ul className="name-choices-list" aria-label={`Checked ${nouns}`}>
            {chosen.map((name) => row(name, true))}
          </ul>
        </section>
      )}
      {media.length > 0 && (
        <section className="name-choices-group" aria-label="Media services">
          <h4>Media services ({media.length})</h4>
          <ul className="name-choices-list" aria-label="Media services">
            {media.map((item) => row(item.name, false))}
          </ul>
        </section>
      )}
      {other.length > 0 && (
        <section className="name-choices-group" aria-label="Other containers">
          <details
            open={!folded || opened}
            onToggle={(event) => {
              if (folded) {
                setOpened(event.currentTarget.open);
              }
            }}
          >
            <summary>
              <h4>Other containers ({other.length})</h4>
            </summary>
            <ul className="name-choices-list" aria-label={`Other ${nouns}`}>
              {other.map((item) => row(item.name, false))}
            </ul>
          </details>
        </section>
      )}
      {found.state === "ready" && rest.length === 0 && chosen.length === 0 && (
        <p className="hint">{wanted !== "" ? `No ${noun} matches.` : `The app has no ${nouns}.`}</p>
      )}
      {found.state === "ready" && rest.length === 0 && chosen.length > 0 && wanted !== "" && (
        <p className="hint">{`No other ${noun} matches.`}</p>
      )}
      {found.state !== "ready" && (
        <label className="name-choices-typed">
          {`${noun[0]?.toUpperCase() ?? ""}${noun.slice(1)} name`}
          <input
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
              if (event.key === "Enter" && !event.nativeEvent.isComposing) {
                event.preventDefault();
                add();
              }
            }}
          />
        </label>
      )}
      {found.state !== "ready" && (
        <div className="name-choices-add">
          <button type="button" onClick={add} disabled={!readable}>
            Add
          </button>
        </div>
      )}
      {instance !== null && (
        <div className="name-choices-add">
          <button
            type="button"
            aria-disabled={found.state === "loading"}
            onClick={() => {
              // aria-disabled, not disabled: the focus stays, and quick clicks send one request.
              if (found.state !== "loading") setRound((n) => n + 1);
            }}
          >
            <RefreshCw size={14} aria-hidden />
            Read the {nouns} again
          </button>
        </div>
      )}
      {typedProblem !== null && (
        <p className="field-error" id={problemId} role="alert">
          {typedProblem}
        </p>
      )}
      {advanced && (
        <label className="name-choices-json">
          {label} (JSON)
          <textarea
            rows={4}
            value={value}
            ref={problem?.ref}
            aria-invalid={problem?.message != null}
            aria-describedby={problem?.message != null ? problem.id : undefined}
            onChange={(event) => onChange(event.target.value)}
          />
        </label>
      )}
    </fieldset>
  );
}

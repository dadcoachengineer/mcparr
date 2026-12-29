import { type ReactNode, useId } from "react";

import type { ChangeContainers, ChangeSettings, ContainerList } from "../api";
import { InstanceName } from "../components/InstanceName";

// The lists of tags and containers on Settings, Changes. A name a line. The page is given a list
// only where a change that reads it can be made here, and a list that config.yaml holds in a way
// that cannot be read is not offered to type over.

const CONTAINER_LISTS: readonly ContainerList[] = ["restartable", "safe_to_bounce", "essential"];

// The names typed: one a line, without the space around it, each once.
export const namesOf = (text: string): string[] => [
  ...new Set(
    text
      .split("\n")
      .map((line) => line.trim())
      .filter((line) => line !== ""),
  ),
];

// The lists that can be edited, each as saved, by the name the server gives its field.
export function savedLists(settings: ChangeSettings): Record<string, string[]> {
  const found: Record<string, string[]> = {};
  if (settings.tags?.readable === true) {
    found["tags.allowed"] = settings.tags.allowed;
    found["tags.protected"] = settings.tags.protected;
  }
  for (const one of settings.containers ?? []) {
    if (one.readable) {
      for (const list of CONTAINER_LISTS) {
        found[`containers.${one.name}.${list}`] = one[list];
      }
    }
  }
  return found;
}

export function listChanged(saved: string[], text: string): boolean {
  return JSON.stringify(namesOf(text)) !== JSON.stringify(namesOf(saved.join("\n")));
}

export interface ListEdit {
  // What is typed and not saved, by field.
  drafts: Record<string, string>;
  edited: string[];
  // The field the server refused at the last save, with its words.
  refused: { field: string; message: string } | null;
  disabled: boolean;
  change: (field: string, text: string) => void;
}

interface Words {
  label: string;
  hint: string;
  // Which way a new list lets more happen, and what that means for the names it frees.
  wider: "added" | "removed";
  warning: (names: string) => string;
}

const TAG_WORDS: Record<"allowed" | "protected", Words> = {
  allowed: {
    label: "Tags MCParr may change",
    hint:
      "Spell each tag as the app does. A change can add or remove only these. Empty: MCParr " +
      "changes no tag.",
    wider: "added",
    warning: (names) => `Once saved, a change can also add or remove: ${names}.`,
  },
  protected: {
    label: "Protected tags",
    hint:
      "No change adds or removes these, even if they are also listed above. Empty: no tag is " +
      "protected.",
    wider: "removed",
    warning: (names) => `Once saved, these are no longer protected: ${names}.`,
  },
};

const CONTAINER_WORDS: Record<ContainerList, Words> = {
  restartable: {
    label: "May be restarted",
    hint:
      "MCParr restarts only these, and can still refuse one of them. Empty: MCParr restarts no " +
      "container here.",
    wider: "added",
    warning: (names) => `Once saved, a restart can also be asked of: ${names}.`,
  },
  safe_to_bounce: {
    label: "Safe to restart without asking you",
    hint:
      "This matters only where you choose The assistant under Who confirms: it can then restart " +
      "these on its own yes, and MCParr does not ask you. For every other container a person is " +
      "still asked. A name counts only if it is also under May be restarted. Empty: a person is " +
      "asked before every restart.",
    wider: "added",
    warning: (names) =>
      `Once saved, if The assistant confirms restarts, it can restart these without MCParr ` +
      `asking you: ${names}. Keep your client asking before it runs a tool.`,
  },
  essential: {
    label: "Never restart",
    hint: "These are not restarted, even if listed above. Empty: no name is set aside here.",
    wider: "removed",
    warning: (names) => `Once saved, these are no longer set aside: ${names}.`,
  },
};

function NameList(props: {
  field: string;
  words: Words;
  saved: string[];
  // Names the screen reader is told the list belongs to, where the page has several.
  of?: string;
  edit: ListEdit;
  notes?: string[] | undefined;
}): ReactNode {
  const { field, words, saved, edit } = props;
  const id = useId();
  const text = edit.drafts[field] ?? saved.join("\n");
  const unsaved = edit.edited.includes(field);
  const refused = edit.refused?.field === field ? edit.refused.message : null;
  const before = new Set(namesOf(saved.join("\n")));
  const now = new Set(namesOf(text));
  const freed =
    words.wider === "added"
      ? [...now].filter((name) => !before.has(name))
      : [...before].filter((name) => !now.has(name));
  const notes = props.notes ?? [];
  const described = [
    `${id}-hint`,
    ...(refused === null ? [] : [`${id}-error`]),
    ...(notes.length === 0 ? [] : [`${id}-notes`]),
    ...(unsaved && freed.length > 0 ? [`${id}-warning`] : []),
  ];
  return (
    <div className="name-list">
      <div className="name-list-head">
        <label htmlFor={id} className="opt-title">
          {words.label}
          {props.of !== undefined && <span className="visually-hidden"> on {props.of}</span>}
        </label>
        {unsaved && <span className="pill pill-warning">unsaved</span>}
      </div>
      <span id={`${id}-hint`} className="opt-sentence">
        {words.hint}
      </span>
      <textarea
        id={id}
        data-field={field}
        rows={Math.min(Math.max(text.split("\n").length, 2), 10)}
        value={text}
        disabled={edit.disabled}
        aria-describedby={described.join(" ")}
        aria-invalid={refused === null ? undefined : true}
        spellCheck={false}
        autoCapitalize="none"
        autoCorrect="off"
        autoComplete="off"
        onChange={(event) => edit.change(field, event.target.value)}
      />
      {refused !== null && (
        <span id={`${id}-error`} className="field-error">
          {refused}
        </span>
      )}
      {notes.length > 0 && (
        <div id={`${id}-notes`}>
          {notes.map((note) => (
            <p key={note} className="opt-state">
              {note}
            </p>
          ))}
        </div>
      )}
      <div id={`${id}-warning`} aria-live="polite">
        {unsaved && freed.length > 0 && <p className="warn">{words.warning(freed.join(", "))}</p>}
      </div>
    </div>
  );
}

export function TagLists({ settings, edit }: { settings: ChangeSettings; edit: ListEdit }) {
  const heading = useId();
  const tags = settings.tags;
  if (tags === undefined) {
    return null;
  }
  return (
    <section className="card" aria-labelledby={heading}>
      <h2 id={heading}>Tags</h2>
      <p className="measure">
        For changes of tags in {tags.apps.join(", ")}. The two lists hold for all of them. One tag
        a line.
      </p>
      {tags.readable ? (
        (["allowed", "protected"] as const).map((list) => (
          <NameList
            key={list}
            field={`tags.${list}`}
            words={TAG_WORDS[list]}
            saved={tags[list]}
            edit={edit}
          />
        ))
      ) : (
        <p className="warn measure">
          The tags in config.yaml cannot be read, so every tag is protected and MCParr changes
          none. Correct that file to set them here.
        </p>
      )}
    </section>
  );
}

// What a list as it stands does not do, said under it.
function containerNotes(
  one: ChangeContainers,
  drafts: Record<string, string>,
): Partial<Record<ContainerList, string[]>> {
  const now = (list: ContainerList): string[] =>
    namesOf(drafts[`containers.${one.name}.${list}`] ?? one[list].join("\n"));
  const never = (list: ContainerList): string[] => {
    const proxy = now(list).filter((name) => one.proxy.includes(name));
    return proxy.length === 0
      ? []
      : [`Never restarted, as this instance's own proxy: ${proxy.join(", ")}.`];
  };
  const restartable = now("restartable");
  const essential = now("essential");
  const both = restartable.filter((name) => essential.includes(name));
  const alone = now("safe_to_bounce").filter((name) => !restartable.includes(name));
  return {
    restartable: [
      ...(both.length === 0
        ? []
        : [`Not restarted, as also under Never restart: ${both.join(", ")}.`]),
      ...never("restartable"),
    ],
    safe_to_bounce: [
      ...(alone.length === 0
        ? []
        : [`Not counted, as not under May be restarted: ${alone.join(", ")}.`]),
      ...never("safe_to_bounce"),
    ],
  };
}

function ContainerCard({ one, edit }: { one: ChangeContainers; edit: ListEdit }): ReactNode {
  const heading = useId();
  const friendly = one.label === one.name ? null : one.label;
  const notes = containerNotes(one, edit.drafts);
  return (
    <section className="card" aria-labelledby={heading}>
      <h2 id={heading} className="opt-heading">
        Containers to restart: <InstanceName id={one.name} label={friendly} app={one.app} />
      </h2>
      {!one.enabled && (
        <p className="hint">This instance is disabled, so none of its changes is offered.</p>
      )}
      {one.readable ? (
        <>
          <p className="measure">One container&apos;s name a line, spelled as Docker shows it.</p>
          {CONTAINER_LISTS.map((list) => (
            <NameList
              key={list}
              field={`containers.${one.name}.${list}`}
              words={CONTAINER_WORDS[list]}
              saved={one[list]}
              of={one.label}
              edit={edit}
              notes={notes[list]}
            />
          ))}
        </>
      ) : (
        <p className="warn measure">
          The containers of this instance in config.yaml cannot be read, so MCParr restarts none.
          Correct that file to set them here.
        </p>
      )}
    </section>
  );
}

export function ContainerLists({ settings, edit }: { settings: ChangeSettings; edit: ListEdit }) {
  return (settings.containers ?? []).map((one) => (
    <ContainerCard key={one.name} one={one} edit={edit} />
  ));
}

import { type ReactNode, useId } from "react";

import type { ChangeContainers, ChangeSettings, ContainerList } from "../api";

// The lists of tags and containers on Settings, Changes. A name a line. The page is given a list
// only where a change that reads it can be made here, and a list that config.yaml holds in a way
// that cannot be read is not offered to type over. The tags that may be used and the containers
// stand with their app, the protected tags under Advanced.

const CONTAINER_LISTS: readonly ContainerList[] = ["restartable", "safe_to_bounce", "essential"];

// The names typed: one a line, without plain spaces and tabs around it, each once. Any other
// character is sent as typed: the server reads it, and says what it cannot take.
export const namesOf = (text: string): string[] => [
  ...new Set(
    text
      .split("\n")
      .map((line) => line.replace(/^[ \t\r]+|[ \t\r]+$/g, ""))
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

// A list by the words above it: "tags.protected" is "Protected tags".
export function listName(field: string, containers: ChangeContainers[]): string {
  const [section, second = "", third] = field.split(".");
  if (section === "tags") {
    return TAG_WORDS[second as TagList].label;
  }
  // The instance by the name its row shows.
  const label = containers.find((one) => one.name === second)?.label ?? second;
  return `${CONTAINER_WORDS[third as ContainerList].label} on ${label}`;
}

export function listChanged(saved: string[], text: string): boolean {
  return JSON.stringify(namesOf(text)) !== JSON.stringify(namesOf(saved.join("\n")));
}

export interface ListEdit {
  // What is typed and not saved, by field.
  drafts: Record<string, string>;
  edited: string[];
  // The lists that another save changed since this page read them.
  moved: string[];
  // The field the server refused at the last save, with its words.
  refused: { field: string; message: string } | null;
  disabled: boolean;
  change: (field: string, text: string) => void;
}

type TagList = "allowed" | "protected";

interface Words {
  label: string;
  hint: string;
}

export const TAG_WORDS: Record<TagList, Words> = {
  allowed: {
    label: "Tags it may use",
    hint: "One per line, spelled as in the app. Empty: no tag changes.",
  },
  protected: {
    label: "Protected tags",
    hint: "One per line. Never added or removed, even if it may use them.",
  },
};

export const CONTAINER_WORDS: Record<ContainerList, Words> = {
  restartable: {
    label: "May be restarted",
    hint: "One per line, as Docker shows it. Empty: nothing is restarted.",
  },
  safe_to_bounce: {
    label: "Safe to restart without asking you",
    hint: "Used only when the assistant confirms. All others ask you.",
  },
  essential: {
    label: "Never restart",
    hint: "MCParr also refuses some others, such as itself, a proxy it recognizes and databases it knows by name.",
  },
};

// The server names the place in config.yaml first, which the field's own place already says.
function besideField(message: string): string {
  const said = message.replace(/^writes\.[^:]+: /, "");
  return said.charAt(0).toUpperCase() + said.slice(1);
}

// What a list lets happen once it is saved, or a line under a list on what does nothing.
interface Told {
  warning?: string | undefined;
  // Of names a change can be refused for.
  stuck?: string | undefined;
  notes?: string[] | undefined;
}

function NameList(
  props: Told & {
    field: string;
    words: Words;
    saved: string[];
    // Told to a screen reader after the label, where the page has several of a kind.
    of?: string;
    shared?: string | undefined;
    edit: ListEdit;
  },
): ReactNode {
  const { field, words, saved, edit, warning, stuck } = props;
  const id = useId();
  const text = edit.drafts[field] ?? saved.join("\n");
  const unsaved = edit.edited.includes(field);
  const refused = edit.refused?.field === field ? besideField(edit.refused.message) : null;
  const moved = edit.moved.includes(field)
    ? `Changed. Now saved: ${saved.length === 0 ? "nothing" : saved.join(", ")}.`
    : null;
  const notes = [...(moved === null ? [] : [moved]), ...(props.notes ?? [])];
  const described = [
    `${id}-hint`,
    ...(refused === null ? [] : [`${id}-error`]),
    ...(notes.length === 0 ? [] : [`${id}-notes`]),
    ...(warning === undefined && stuck === undefined ? [] : [`${id}-warning`]),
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
        {props.shared !== undefined && ` ${props.shared}`}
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
            <p key={note} className={note === moved ? "opt-state moved" : "opt-state"}>
              {note}
            </p>
          ))}
        </div>
      )}
      <div id={`${id}-warning`} aria-live="polite">
        {stuck !== undefined && <p className="warn">{stuck}</p>}
        {warning !== undefined && <p className="warn">{warning}</p>}
      </div>
    </div>
  );
}

const without = (names: string[], others: string[]): string[] =>
  names.filter((name) => !others.includes(name));

// ``words`` and the names, or nothing where there is no name.
const naming = (words: string, names: string[]): string | undefined =>
  names.length === 0 ? undefined : `${words}: ${names.join(", ")}.`;

// The names still typed that a change can be refused for, of those the server has read.
function stuckNames(refused: string[] | undefined, now: string[]): string | undefined {
  const names = now.filter((name) => refused?.includes(name));
  const holds = names.length === 1 ? "it contains" : "each contains";
  return naming(`May be refused, since ${holds} a user name MCParr stores`, names);
}

const notes = (...lines: (string | undefined)[]): string[] =>
  lines.filter((line): line is string => line !== undefined);

// The names that are not held, compared as the server compares a protected tag, a container that
// is never restarted and a proxy: folded by its own table (str.casefold).
type NotIn = (names: string[], held: string[]) => string[];

function notInBy(fold: Record<string, string>): NotIn {
  const folded = (name: string): string =>
    Array.from(name, (char) => (Object.hasOwn(fold, char) ? fold[char] : char)).join("");
  return (names, held) => {
    const taken = new Set(held.map(folded));
    return names.filter((name) => !taken.has(folded(name)));
  };
}

// "Once saved", or that a change has to be on before the lists let anything happen.
const lead = (on: boolean): string => (on ? "Once saved" : "Once its changes are on");

// Whether one of ``actions`` is on for one of the instances, as the page now has the switches.
export type SwitchedOn = (actions: string[], instance?: string) => boolean;

// A line with a comma is one tag to MCParr, which a person may have meant as two.
const oneTag = (names: string[]): string[] =>
  names
    .filter((name) => name.includes(","))
    .map((name) => `"${name}" counts as one tag: put one tag per line.`);

function tagsTold(
  saved: Record<TagList, string[]>,
  now: Record<TagList, string[]>,
  notIn: NotIn,
  on: boolean,
  refused: string[] | undefined,
): Record<TagList, Told> {
  // The tags that can be changed with these lists.
  const changeable = (lists: Record<TagList, string[]>): string[] =>
    notIn(lists.allowed, lists.protected);
  // What the save lets MCParr change and it could not before, under the list that does it.
  const freed = without(changeable(now), changeable(saved));
  const added = without(freed, saved.allowed);
  const both = without(now.allowed, notIn(now.allowed, now.protected));
  return {
    allowed: {
      warning: naming(`${lead(on)}, MCParr can also change`, added),
      stuck: stuckNames(refused, now.allowed),
      notes: [...oneTag(now.allowed), ...notes(naming("Never changed (protected)", both))],
    },
    protected: {
      warning: naming(`${lead(on)}, MCParr can also change`, without(freed, added)),
      notes: oneTag(now.protected),
    },
  };
}

// The containers MCParr may restart with these lists, and those of them that are safe.
function restarted(
  lists: Record<ContainerList, string[]>,
  proxy: string[],
  notIn: NotIn,
): string[] {
  return notIn(notIn(lists.restartable, lists.essential), proxy);
}

function containersTold(
  one: ChangeContainers,
  now: Record<ContainerList, string[]>,
  delegated: { saved: boolean; form: boolean },
  notIn: NotIn,
  on: boolean,
): Record<ContainerList, Told> {
  const before = restarted(one, one.proxy, notIn);
  const after = restarted(now, one.proxy, notIn);
  const freed = without(after, before);
  const added = without(freed, one.restartable);
  // Restarted without asking: only safe ones, and only while the assistant confirms.
  const unasked = (model: boolean, lists: Record<ContainerList, string[]>, may: string[]) =>
    model ? lists.safe_to_bounce.filter((name) => may.includes(name)) : [];
  const alone = without(now.safe_to_bounce, now.restartable);
  const essential = without(now.restartable, notIn(now.restartable, now.essential));
  const own = (names: string[]): string[] => without(names, notIn(names, one.proxy));
  const widened = without(without(now.safe_to_bounce, one.safe_to_bounce), alone);
  return {
    restartable: {
      warning: naming(`${lead(on)}, MCParr may also restart`, added),
      stuck: stuckNames(one.refused, now.restartable),
      notes: notes(
        naming("Never restarted (listed below)", essential),
        naming("Never restarted (this instance's own proxy)", own(now.restartable)),
      ),
    },
    safe_to_bounce: {
      warning: naming(
        `${lead(on)}, the assistant can restart these without asking you`,
        without(unasked(delegated.form, now, after), unasked(delegated.saved, one, before)),
      ),
      notes: notes(
        naming("No effect (not under May be restarted)", alone),
        naming("Never restarted (this instance's own proxy)", own(now.safe_to_bounce)),
        !delegated.form && widened.length > 0
          ? "No effect until you let the assistant confirm restarts."
          : undefined,
      ),
    },
    essential: {
      warning: naming(`${lead(on)}, MCParr may also restart`, without(freed, added)),
    },
  };
}

const typed = (edit: ListEdit, field: string, saved: string[]): string[] =>
  namesOf(edit.drafts[field] ?? saved.join("\n"));

// Of the two tag lists, the one asked for.
export function TagList(props: {
  settings: ChangeSettings;
  list: TagList;
  edit: ListEdit;
  on: SwitchedOn;
  // The instance it stands with, for a screen reader.
  of?: string;
  // Said where the same list stands with more than one app.
  note?: string | undefined;
}): ReactNode {
  const { settings, edit, list } = props;
  const tags = settings.tags;
  if (tags === undefined) {
    return null;
  }
  if (!tags.readable) {
    // Not said of a file that has changed since.
    if ("elsewhere" in settings) {
      return null;
    }
    return (
      <p className="warn">
        MCParr can&apos;t read the tag lists, so it changes no tags. See In config.yaml, above.
      </p>
    );
  }
  const told = tagsTold(
    tags,
    {
      allowed: typed(edit, "tags.allowed", tags.allowed),
      protected: typed(edit, "tags.protected", tags.protected),
    },
    notInBy(settings.fold ?? {}),
    props.on(tags.actions),
    tags.refused,
  )[list];
  return (
    <NameList
      field={`tags.${list}`}
      words={TAG_WORDS[list]}
      saved={tags[list]}
      edit={edit}
      shared={props.note}
      {...(props.of === undefined ? {} : { of: props.of })}
      {...told}
    />
  );
}

// Whether the assistant confirms any of these changes, as saved and as the page now has it.
export type Delegated = (actions: string[]) => { saved: boolean; form: boolean };

export function ContainerLists(props: {
  settings: ChangeSettings;
  one: ChangeContainers;
  edit: ListEdit;
  delegated: Delegated;
  on: SwitchedOn;
}): ReactNode {
  const { one, edit } = props;
  if (!one.readable) {
    if ("elsewhere" in props.settings) {
      return null;
    }
    return (
      <p className="warn">
        MCParr can&apos;t read the container lists, so it restarts nothing here. See In
        config.yaml, above.
      </p>
    );
  }
  const now = (list: ContainerList): string[] =>
    typed(edit, `containers.${one.name}.${list}`, one[list]);
  const told = containersTold(
    one,
    {
      restartable: now("restartable"),
      safe_to_bounce: now("safe_to_bounce"),
      essential: now("essential"),
    },
    props.delegated(one.restart_actions),
    notInBy(props.settings.fold ?? {}),
    props.on(one.actions, one.name),
  );
  return CONTAINER_LISTS.map((list) => (
    <NameList
      key={list}
      field={`containers.${one.name}.${list}`}
      words={CONTAINER_WORDS[list]}
      saved={one[list]}
      of={one.label}
      edit={edit}
      {...told[list]}
    />
  ));
}

import { Lock } from "lucide-react";
import { memo, type ReactNode } from "react";

import type {
  MaskingChange,
  MaskingChanges,
  MaskingProblem,
  MaskingService,
  MaskingValue,
  MaskState,
} from "../api";
import { timeAgo } from "../ago";
import { formatTime } from "../hooks";

// The masking half of an app's drawer on the Tools and Masking page (#333, #461): which kinds of
// value the assistant sees from this app. A change applies when it is saved, and asks for no
// password and no confirmation. Beside a setting that shows more than its default, a warning
// stands in the row from the moment it is chosen.

export type Draft = Record<string, MaskState>;

// The kinds that show more than their default, as the page holds them now.
export function widenedKinds(values: MaskingValue[], draft: Draft): MaskingValue[] {
  return values.filter((v) => (draft[v.kind] ?? v.current) === "show" && v.default === "mask");
}

// The kinds hidden beyond their default, which the owner chose to hide.
export function narrowedKinds(values: MaskingValue[], draft: Draft): MaskingValue[] {
  return values.filter((v) => (draft[v.kind] ?? v.current) === "mask" && v.default === "show");
}

export function draftOf(service: MaskingService): Draft {
  return Object.fromEntries(service.values.map((value) => [value.kind, value.current]));
}

export function maskingEdits(service: MaskingService, draft: Draft): number {
  return service.values.filter((v) => (draft[v.kind] ?? v.current) !== v.current).length;
}

interface PartProps {
  service: MaskingService;
  draft: Draft;
  disabled: boolean;
  onChange: (kind: string, state: MaskState) => void;
}

function MaskingPartView({ service, draft, disabled, onChange }: PartProps): ReactNode {
  return (
    <section className="part" aria-label={`${service.title} masking`}>
      <div className="part-head">
        <h3>What the assistant sees</h3>
      </div>
      {service.values.length === 0 ? (
        <p className="hint">
          Nothing to set: the results of {service.title} hold none of these kinds of value.
        </p>
      ) : (
        <ul className="mask-list">
          {service.values.map((value) => (
            <ValueRow
              key={value.kind}
              service={service}
              value={value}
              state={draft[value.kind] ?? value.current}
              disabled={disabled}
              onChange={(state) => onChange(value.kind, state)}
            />
          ))}
        </ul>
      )}
    </section>
  );
}

export const MaskingPart = memo(MaskingPartView);

// Masked and Shown, one click each, both in view: a radio group, so the arrow keys move between them and
// a screen reader says which is chosen.
export function Choice(props: {
  name: string;
  label: string;
  value: string;
  options: readonly (readonly [string, string])[];
  disabled: boolean;
  describedBy?: string;
  onChange: (value: string) => void;
}): ReactNode {
  return (
    <fieldset className="choice" aria-describedby={props.describedBy} disabled={props.disabled}>
      <legend className="visually-hidden">{props.label}</legend>
      {props.options.map(([value, text]) => (
        <label key={value} className={props.value === value ? "chosen" : undefined}>
          <input
            type="radio"
            name={props.name}
            value={value}
            checked={props.value === value}
            onChange={() => props.onChange(value)}
          />
          <span>{text}</span>
        </label>
      ))}
    </fieldset>
  );
}

const MASK_OPTIONS = [
  ["mask", "Masked"],
  ["show", "Shown"],
] as const;

function ValueRow(props: {
  service: MaskingService;
  value: MaskingValue;
  state: MaskState;
  disabled: boolean;
  onChange: (state: MaskState) => void;
}): ReactNode {
  const { service, value, state, disabled, onChange } = props;
  const id = `${service.kind}-${value.kind}`;
  const unsaved = state !== value.current;
  const wider = state === "show" && value.default === "mask";
  return (
    <li className={wider ? "mask-row widened" : "mask-row"}>
      <div className="mask-what">
        <span className="mask-title">{value.title}</span>
        <span className="mask-covers">
          {value.covers}
          {value.note !== null && <span className="why">{value.note}</span>}
        </span>
      </div>
      <div className="mask-default">Default: {value.default === "show" ? "shown" : "masked"}</div>
      <div className="mask-setting">
        <Choice
          name={id}
          label={`${service.title} ${value.title.toLowerCase()}`}
          value={state}
          options={MASK_OPTIONS}
          disabled={disabled}
          describedBy={`${id}-warning`}
          onChange={(next) => onChange(next as MaskState)}
        />
        {unsaved && <span className="pill pill-warning">unsaved</span>}
      </div>
      <div id={`${id}-warning`} className="mask-warning" aria-live="polite">
        {!unsaved && wider && (
          <span className="why">
            More than the default: the assistant sees {value.what} from {service.title}.
          </span>
        )}
        {wider && unsaved && (
          <p className="warn">
            Once saved, the assistant will see {value.what} from {service.title} in every result and
            error. What it has read can&apos;t be taken back, and text other people wrote is in the
            same results.
          </p>
        )}
      </div>
    </li>
  );
}

export function CredentialNote(): ReactNode {
  return (
    <p className="credential-note">
      <Lock size={16} aria-hidden />
      <span>
        <strong>Credentials are always masked.</strong> No setting shows a key, token, password,
        cookie or passkey, for any app. Activity, the logs and the log export also hide addresses,
        email addresses and user names, whatever is chosen here.
      </span>
    </p>
  );
}

const FATE: Record<MaskingProblem["fate"], string> = {
  kept: "Kept",
  replaced: "Replaced on Save",
  removed: "Removed on Save",
};

export function Problems({ problems }: { problems: MaskingProblem[] }): ReactNode {
  if (problems.length === 0) {
    return null;
  }
  return (
    <section className="card" aria-label="In config.yaml">
      <h2>In config.yaml</h2>
      <p className="hint measure">
        This is in the masking section of config.yaml and is not shown as a setting above. What Save
        does with each is named.
      </p>
      <ul className="problems">
        {problems.map((problem, index) => (
          <li key={`${problem.code}-${index}`}>
            <span className={problem.fate === "kept" ? "pill" : "pill pill-warning"}>
              {FATE[problem.fate]}
            </span>{" "}
            {problem.text}
          </li>
        ))}
      </ul>
    </section>
  );
}

export function ChangeLog({
  changes,
  busy,
  onOlder,
}: {
  changes: MaskingChanges | null;
  busy: boolean;
  onOlder: () => void;
}): ReactNode {
  const loaded = changes?.changes ?? [];
  const older = (changes?.total ?? 0) - loaded.length;
  return (
    <section className="card" aria-labelledby="masking-changes">
      <h2 id="masking-changes">Changes</h2>
      {changes === null ? null : loaded.length === 0 ? (
        <p className="hint measure">
          No masking changes yet. A change made here, or by editing config.yaml, is logged with who
          made it. The log is kept and cannot be edited from this page.
        </p>
      ) : (
        <>
          <table className="table changes">
            <thead>
              <tr>
                <th scope="col">Time</th>
                <th scope="col">App</th>
                <th scope="col">Kind of value</th>
                <th scope="col">From</th>
                <th scope="col">To</th>
                <th scope="col">By</th>
              </tr>
            </thead>
            <tbody>
              {loaded.map((change, index) => (
                <ChangeRow key={`${change.time}-${index}`} change={change} />
              ))}
            </tbody>
          </table>
          {changes.next_before !== null && older > 0 && (
            <div className="form-actions">
              {/* Not `disabled`, which would take the keyboard's focus away with it. */}
              <button type="button" aria-disabled={busy} onClick={onOlder}>
                Show older changes ({older})
              </button>
            </div>
          )}
        </>
      )}
    </section>
  );
}

function ChangeRow({ change }: { change: MaskingChange }): ReactNode {
  const exact = formatTime(change.time);
  return (
    <tr>
      <td data-label="Time" className="nowrap">
        <time dateTime={new Date(change.time * 1000).toISOString()} title={exact}>
          {timeAgo(change.time)}
          <span className="visually-hidden">, {exact}</span>
        </time>
      </td>
      <td data-label="App">{change.service_title}</td>
      <td data-label="Kind of value">{change.kind_title}</td>
      <td data-label="From">{change.from}</td>
      <td data-label="To">{change.to}</td>
      <td data-label="By">
        {change.by}
        {change.notes.map((note) => (
          <span key={note} className="why">
            {note}
          </span>
        ))}
      </td>
    </tr>
  );
}

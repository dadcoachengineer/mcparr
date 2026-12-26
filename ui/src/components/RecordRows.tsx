import { Plus, X } from "lucide-react";
import { type CSSProperties, type ReactNode, useEffect, useId, useRef, useState } from "react";

import type { Mark } from "../pages/Instances";
import { type Field, type FieldValue, type Row, rowsOf } from "../schema";

interface RecordRowsProps {
  field: Field;
  value: FieldValue;
  // ``place`` is the box that was typed in; null where rows moved, so no mark stays.
  onChange: (value: FieldValue, place: string | null) => void;
  mark: (place: string) => Mark;
}

// A backquoted word of a description is a name from outside the form, set as one.
function described(text: string): ReactNode {
  return text.split("`").map((part, index) => (index % 2 === 1 ? <code key={index}>{part}</code> : part));
}

// An option that is a list of small records: a row of boxes each, one box per field.
export function RecordRows({ field, value, onChange, mark }: RecordRowsProps): ReactNode {
  const rows = rowsOf(value);
  const labelId = useId();
  const hintId = useId();
  const group = mark(`option:${field.name}`);
  const add = useRef<HTMLButtonElement>(null);
  const added = useRef<HTMLInputElement>(null);
  // Where the focus goes once the rows have changed: the new row, or the button after a removal.
  const [focus, setFocus] = useState<"added" | "add" | null>(null);
  useEffect(() => {
    if (focus !== null) {
      (focus === "added" ? added.current : add.current)?.focus();
      setFocus(null);
    }
  }, [focus]);
  const change = (next: Row[], place: string | null): void => onChange(JSON.stringify(next), place);
  const columns = { "--columns": field.columns.map((c) => (c.integer ? "120px" : "minmax(0, 1fr)")).join(" ") };
  return (
    <div className="records" role="group" aria-labelledby={labelId}>
      <div className="records-label" id={labelId}>
        {field.label}
        {field.required ? "" : " (optional)"}
      </div>
      <div className="records-body" style={columns as CSSProperties}>
        {rows.length > 0 && (
          <div className="records-row records-head" aria-hidden>
            {field.columns.map((column) => (
              <span key={column.name}>{column.label}</span>
            ))}
          </div>
        )}
        {rows.map((row, index) => {
          const marks = field.columns.map((column) => mark(`option:${field.name}.${index}.${column.name}`));
          return (
            <div key={index} className="records-entry">
              <div className="records-row">
                {field.columns.map((column, at) => {
                  const here = marks[at] as Mark;
                  return (
                    <input
                      key={column.name}
                      aria-label={`${column.label}, row ${index + 1}`}
                      inputMode={column.integer ? "numeric" : undefined}
                      autoComplete="off"
                      spellCheck={false}
                      value={row[column.name] ?? ""}
                      ref={(element) => {
                        here.ref(element);
                        // A refusal of the whole list is marked at its first box.
                        if (index === 0 && at === 0) {
                          group.ref(element);
                        }
                        if (index === rows.length - 1 && at === 0) {
                          added.current = element;
                        }
                      }}
                      aria-invalid={here.invalid || (group.invalid && index === 0 && at === 0)}
                      aria-describedby={here.describedBy ?? group.describedBy ?? hintId}
                      onChange={(event) =>
                        change(
                          rows.map((other, i) =>
                            i === index ? { ...other, [column.name]: event.target.value } : other,
                          ),
                          `option:${field.name}.${index}.${column.name}`,
                        )
                      }
                    />
                  );
                })}
                <button
                  type="button"
                  className="icon-button"
                  aria-label={`Remove row ${index + 1}`}
                  onClick={() => {
                    change(
                      rows.filter((_, i) => i !== index),
                      null,
                    );
                    setFocus("add");
                  }}
                >
                  <X size={16} aria-hidden />
                </button>
              </div>
              {marks.map(
                (here) =>
                  here.message !== null && (
                    <p key={here.id} className="field-error" id={here.id} role={here.alert ? "alert" : undefined}>
                      {here.message}
                    </p>
                  ),
              )}
            </div>
          );
        })}
        <button
          type="button"
          ref={(element) => {
            add.current = element;
            if (rows.length === 0) {
              group.ref(element);
            }
          }}
          onClick={() => {
            change([...rows, Object.fromEntries(field.columns.map((column) => [column.name, ""]))], null);
            setFocus("added");
          }}
        >
          <Plus size={16} aria-hidden />
          {field.addLabel}
        </button>
        {group.message !== null && (
          <p className="field-error" id={group.id} role={group.alert ? "alert" : undefined}>
            {group.message}
          </p>
        )}
        {field.description !== null && (
          <span className="hint" id={hintId}>
            {described(field.description)}
          </span>
        )}
      </div>
    </div>
  );
}

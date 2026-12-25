import { Copy } from "lucide-react";
import { type ReactNode, useRef, useState } from "react";

// Copies text, and says whether the browser allowed it. Nothing is kept anywhere else.
//
// A page gets the clipboard API only over https or on localhost, and most people open MCParr over
// plain http on their own network (#530). There the older way is used: the text goes in a field,
// is selected, and the browser's copy command runs. The field exists only for that moment, inside
// the dialog that holds the focus (a field outside it would lose the focus to the trap), and the
// focus goes back to where it was. "Copied" is said only when a way worked. Where none does, the
// text beside the button is selected, and a line says how to copy it.

// Copies with the browser's own command. True only if the browser says it copied.
function copyBySelection(text: string): boolean {
  const before = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  const holder = before?.closest("[role=dialog]") ?? document.body;
  const field = document.createElement("textarea");
  field.value = text;
  field.readOnly = true;
  field.setAttribute("aria-hidden", "true");
  field.tabIndex = -1;
  // Out of sight and out of the layout, but selectable.
  field.style.cssText = "position:fixed;top:0;left:0;width:1px;height:1px;opacity:0;pointer-events:none";
  holder.appendChild(field);
  try {
    field.focus({ preventScroll: true });
    field.select();
    field.setSelectionRange(0, text.length);
    return document.execCommand("copy");
  } catch {
    return false;
  } finally {
    field.remove();
    before?.focus({ preventScroll: true });
  }
}

// Selects everything a text element holds, so one click is enough before Ctrl+C.
export function selectContents(element: Element): void {
  const range = document.createRange();
  range.selectNodeContents(element);
  const selection = window.getSelection();
  selection?.removeAllRanges();
  selection?.addRange(range);
}

// The nearest ``code`` or ``pre`` before ``start`` in the page's order, within its dialog or page.
function textBefore(start: Element | null): Element | null {
  for (let node = start; node !== null && !node.matches("[role=dialog], main"); node = node.parentElement) {
    for (let before = node.previousElementSibling; before !== null; before = before.previousElementSibling) {
      if (before.matches("code, pre")) {
        return before;
      }
    }
  }
  return null;
}

export function CopyButton({
  text,
  label,
  onCopied,
}: {
  text: string;
  label: string;
  onCopied?: (() => void) | undefined;
}): ReactNode {
  const [state, setState] = useState<"no" | "yes" | "failed" | "manual">("no");
  const button = useRef<HTMLButtonElement>(null);

  function select(): void {
    // The text this button copies stands before it: the nearest code or pre text back from it.
    const source = textBefore(button.current);
    if (source !== null) {
      selectContents(source);
    }
  }

  function done(copied: boolean): void {
    setState(copied ? "yes" : "failed");
    if (copied) {
      onCopied?.();
    } else {
      // A browser that refuses the write (a prompt turned down, a policy) still lets a person copy
      // what is selected by hand.
      select();
    }
  }

  function manual(): void {
    select();
    setState("manual");
  }

  function click(): void {
    if (typeof navigator.clipboard?.writeText === "function") {
      navigator.clipboard.writeText(text).then(
        () => done(true),
        () => done(false),
      );
      return;
    }
    if (copyBySelection(text)) {
      done(true);
    } else {
      manual();
    }
  }

  return (
    <>
      <button type="button" className="copy" aria-label={label} ref={button} onClick={click}>
        <Copy size={14} aria-hidden />
        {{ no: "Copy", yes: "Copied", failed: "Copy failed", manual: "Copy" }[state]}
      </button>
      {(state === "manual" || state === "failed") && (
        <span className="hint copy-note" role="status">
          This browser doesn't allow copying here. The text is selected: press Ctrl+C (Command+C
          on a Mac).
        </span>
      )}
    </>
  );
}

import { X } from "lucide-react";
import { type KeyboardEvent, type ReactNode, useEffect, useId, useRef, useState } from "react";

import { useLeaveGuard } from "../hooks";

interface ModalProps {
  title: string;
  onClose: () => void;
  children: ReactNode;
  // A function gets `leave`, which asks first where confirmClose says to.
  footer?: ReactNode | ((leave: () => void) => ReactNode);
  // Keep the footer at the foot of the window while the dialog scrolls: for a long form whose
  // footer says what a save would do or why it failed.
  pinFooter?: boolean;
  // Ask before Escape discards what was typed or changed in it: for an edit form.
  guardEdits?: boolean;
  // Something was changed by a means that fires no change event, such as a row removed by its
  // button: guarded as a typed change is.
  changed?: boolean;
  // Ask this before Escape or the close button leaves, while something would be lost: the parent
  // decides when (null: nothing to lose).
  confirmClose?: { question: string; leave: string; stay: string } | null;
}

// While an edit form holds typed changes, closing or reloading the tab asks first (#463), and so
// does Back. It is its own component so that a dialog with nothing typed leaves any guard of the
// page behind it alone.
function UnsavedGuard(): ReactNode {
  useLeaveGuard(true, () => false);
  return null;
}

const FOCUSABLE =
  'a[href], button:not(:disabled), input:not(:disabled), select:not(:disabled), textarea:not(:disabled), [tabindex]:not([tabindex="-1"])';

// Each open dialog's opener, so a dialog opened from another (the kind picker's choice opens the
// editor as the picker closes) gives focus back to what opened the first.
const OPENERS = new WeakMap<Element, HTMLElement>();

function openerOf(element: Element | null): HTMLElement | null {
  const dialog = element?.closest('[role="dialog"]');
  const inherited = dialog === null || dialog === undefined ? undefined : OPENERS.get(dialog);
  if (inherited !== undefined) {
    return inherited;
  }
  return element instanceof HTMLElement ? element : null;
}

function focusable(root: HTMLElement): HTMLElement[] {
  return [...root.querySelectorAll<HTMLElement>(FOCUSABLE)].filter(
    (element) => element.getClientRects().length > 0,
  );
}

// An edit form over the page, as the Servarr apps use: Escape or the close button dismisses it.
// Tab stays inside it, and focus goes back to what opened it (#27). With guardEdits, Escape asks
// before it discards anything typed or changed in it.
export function Modal({
  title,
  onClose,
  children,
  footer,
  pinFooter = false,
  guardEdits = false,
  changed = false,
  confirmClose = null,
}: ModalProps): ReactNode {
  const titleId = useId();
  const dialog = useRef<HTMLDivElement>(null);
  // What had focus when the dialog opened: read while rendering, before a field inside it takes
  // focus.
  const [opener] = useState(() => openerOf(document.activeElement));
  const edited = useRef(false);
  const [typed, setTyped] = useState(false);
  const [discarding, setDiscarding] = useState(false);
  const close = useRef(onClose);
  close.current = onClose;
  const mustAsk = useRef(false);
  mustAsk.current = confirmClose !== null;
  const ask = (): void => {
    if (edited.current || changed || mustAsk.current) {
      setDiscarding(true);
    } else {
      close.current();
    }
  };
  const asking = useRef(ask);
  asking.current = ask;

  useEffect(() => {
    const root = dialog.current;
    if (root !== null && opener !== null) {
      OPENERS.set(root, opener);
    }
    if (root !== null && !root.contains(document.activeElement)) {
      (focusable(root)[0] ?? root).focus();
    }
    return () => {
      if (opener !== null && opener.isConnected) {
        opener.focus();
      }
    };
  }, [opener]);

  useEffect(() => {
    const onKey = (event: globalThis.KeyboardEvent): void => {
      if (event.key !== "Escape") {
        return;
      }
      event.preventDefault();
      asking.current();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  function trap(event: KeyboardEvent<HTMLDivElement>): void {
    const root = dialog.current;
    if (event.key !== "Tab" || root === null) {
      return;
    }
    const inside = focusable(root);
    const first = inside[0];
    const last = inside[inside.length - 1];
    if (first === undefined || last === undefined) {
      event.preventDefault();
      return;
    }
    if (event.shiftKey && (document.activeElement === first || document.activeElement === root)) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  }

  return (
    <div className="modal-backdrop">
      {(typed || changed) && <UnsavedGuard />}
      <div
        ref={dialog}
        className={pinFooter ? "modal pinned-footer" : "modal"}
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        tabIndex={-1}
        onKeyDown={trap}
        onChange={(event) => {
          // What is not one of the form's values is not an edit: a search field filters what is
          // shown (#463). Another such control says so with data-not-a-value.
          if ((event.target as Element).closest('[type="search"], [data-not-a-value]') !== null) {
            return;
          }
          edited.current = guardEdits;
          setTyped(guardEdits);
        }}
      >
        <div className="modal-header">
          <h2 id={titleId}>{title}</h2>
          <button type="button" className="icon-button" aria-label="Close" onClick={ask}>
            <X size={18} aria-hidden />
          </button>
        </div>
        <div className="modal-body">{children}</div>
        {discarding ? (
          <div className="modal-footer" role="alert">
            <span>{confirmClose?.question ?? "Discard your changes?"}</span>
            <button type="button" className="danger" onClick={onClose}>
              {confirmClose?.leave ?? "Discard"}
            </button>
            <button type="button" autoFocus onClick={() => setDiscarding(false)}>
              {confirmClose?.stay ?? "Keep editing"}
            </button>
          </div>
        ) : (
          footer !== undefined && (
            <div className="modal-footer">{typeof footer === "function" ? footer(ask) : footer}</div>
          )
        )}
      </div>
    </div>
  );
}

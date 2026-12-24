import { Copy } from "lucide-react";
import { type ReactNode, useState } from "react";

// Copies text, and says whether the browser allowed it. Nothing is kept anywhere else.
export function CopyButton({
  text,
  label,
  onCopied,
}: {
  text: string;
  label: string;
  onCopied?: (() => void) | undefined;
}): ReactNode {
  const [state, setState] = useState<"no" | "yes" | "failed">("no");
  if (typeof navigator.clipboard?.writeText !== "function") {
    return null;
  }
  return (
    <button
      type="button"
      className="copy"
      aria-label={label}
      onClick={() =>
        void navigator.clipboard.writeText(text).then(
          () => {
            setState("yes");
            onCopied?.();
          },
          () => setState("failed"),
        )
      }
    >
      <Copy size={14} aria-hidden />
      {{ no: "Copy", yes: "Copied", failed: "Copy failed" }[state]}
    </button>
  );
}

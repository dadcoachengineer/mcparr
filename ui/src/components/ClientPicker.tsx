import { ExternalLink } from "lucide-react";
import { type ReactNode, useId, useState } from "react";

import { CLIENTS, TOKEN_PLACEHOLDER } from "../clients";
import { CopyButton } from "./CopyButton";

// "Which client do you use?": a choice, and under it what that client is given, with the address
// filled in and the token where it is known (a placeholder where it is not).
export function ClientPicker({
  address,
  token,
  initial = "claude-code",
}: {
  address: string;
  token: string | null;
  initial?: string;
}): ReactNode {
  const [id, setId] = useState(initial);
  const name = useId();
  const client = CLIENTS.find((c) => c.id === id) ?? CLIENTS[0];
  if (client === undefined) {
    return null;
  }
  const text = client.text(address, token ?? TOKEN_PLACEHOLDER);
  const second = client.second?.text(address, token ?? TOKEN_PLACEHOLDER) ?? null;
  const several = client.second !== undefined;
  return (
    <fieldset className="client-picker">
      <legend>Which client do you use?</legend>
      <div className="client-choices">
        {CLIENTS.map((c) => (
          <label key={c.id} className="client-choice inline">
            <input
              type="radio"
              name={name}
              value={c.id}
              checked={c.id === id}
              onChange={() => setId(c.id)}
            />
            <span>{c.label}</span>
          </label>
        ))}
      </div>
      {client.lead !== null && <p className="hint">{client.lead}</p>}
      {text !== null && (
        <>
          <pre tabIndex={0} aria-label={`Setup for ${client.label}${several ? ", environment" : ""}`}>
            {text}
          </pre>
          <CopyButton text={text} label={`Copy ${client.label} ${several ? "environment" : "setup"}`} />
        </>
      )}
      {client.second !== undefined && second !== null && (
        <>
          <p className="hint">{client.second.lead}</p>
          <pre tabIndex={0} aria-label={`Setup for ${client.label}, ${client.second.label}`}>
            {second}
          </pre>
          <CopyButton text={second} label={`Copy ${client.label} ${client.second.label}`} />
        </>
      )}
      {client.cannot !== undefined && <p role="note">{client.cannot}</p>}
      {client.note !== undefined && <p className="hint">{client.note}</p>}
      {client.id !== "stdio" && client.id !== "cloud" && token === null && (
        <p className="hint">
          The token is shown once, when it is made. Until then the text carries the placeholder{" "}
          <code>{TOKEN_PLACEHOLDER}</code>.
        </p>
      )}
      {client.docs !== null && (
        <p className="hint">
          <a href={client.docs.url} target="_blank" rel="noopener noreferrer">
            {client.docs.label}
            <ExternalLink size={12} aria-hidden />
          </a>
        </p>
      )}
    </fieldset>
  );
}

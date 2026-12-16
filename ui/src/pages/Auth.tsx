import { type FormEvent, type ReactNode, useState } from "react";

import { ApiError, login, type Session, setup } from "../api";
import { ErrorNote } from "../components/Layout";

function describe(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 429 && error.retryAfter !== null) {
      return `${error.message} (in ${Math.ceil(error.retryAfter / 60)} min)`;
    }
    return error.message;
  }
  return "MCParr cannot be reached";
}

interface AuthProps {
  onSession: (session: Session) => void;
}

export function LoginPage({ onSession }: AuthProps): ReactNode {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function submit(event: FormEvent): Promise<void> {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      onSession(await login(username, password));
    } catch (caught) {
      setError(describe(caught));
      setPassword("");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="auth">
      <form className="card auth-card" onSubmit={(event) => void submit(event)}>
        <h1>MCParr</h1>
        <label>
          Username
          <input
            name="username"
            autoComplete="username"
            value={username}
            onChange={(event) => setUsername(event.target.value)}
            required
          />
        </label>
        <label>
          Password
          <input
            name="password"
            type="password"
            autoComplete="current-password"
            value={password}
            onChange={(event) => setPassword(event.target.value)}
            required
          />
        </label>
        <ErrorNote message={error} />
        <button type="submit" className="primary" disabled={busy}>
          Log in
        </button>
      </form>
    </div>
  );
}

export function SetupPage({ onSession }: AuthProps): ReactNode {
  const [token, setToken] = useState("");
  const [username, setUsername] = useState("admin");
  const [password, setPassword] = useState("");
  const [repeat, setRepeat] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function submit(event: FormEvent): Promise<void> {
    event.preventDefault();
    if (password !== repeat) {
      setError("the passwords do not match");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      onSession(await setup(token.trim(), username, password));
    } catch (caught) {
      setError(describe(caught));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="auth">
      <form className="card auth-card" onSubmit={(event) => void submit(event)}>
        <h1>Set up MCParr</h1>
        <p className="hint">
          Create the administrator. The setup token is in the file <code>setup-token</code> in
          MCParr&apos;s data directory. You can also run <code>mcparr admin create</code> instead.
        </p>
        <label>
          Setup token
          <input
            name="token"
            autoComplete="off"
            value={token}
            onChange={(event) => setToken(event.target.value)}
            required
          />
        </label>
        <label>
          Username
          <input
            name="username"
            autoComplete="username"
            value={username}
            onChange={(event) => setUsername(event.target.value)}
            required
          />
        </label>
        <label>
          Password (12 characters or more)
          <input
            name="password"
            type="password"
            autoComplete="new-password"
            minLength={12}
            value={password}
            onChange={(event) => setPassword(event.target.value)}
            required
          />
        </label>
        <label>
          Repeat the password
          <input
            name="repeat"
            type="password"
            autoComplete="new-password"
            value={repeat}
            onChange={(event) => setRepeat(event.target.value)}
            required
          />
        </label>
        <ErrorNote message={error} />
        <button type="submit" className="primary" disabled={busy}>
          Create administrator
        </button>
      </form>
    </div>
  );
}

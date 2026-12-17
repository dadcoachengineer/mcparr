import { type FormEvent, type ReactNode, useState } from "react";

import { describeError as describe, login, type Session, setup } from "../api";
import { Brand } from "../components/Brand";
import { ErrorNote } from "../components/Layout";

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
      <div className="auth-panel">
        <h1 className="auth-panel-header">
          <Brand size={30} />
        </h1>
        <form className="auth-panel-body" onSubmit={(event) => void submit(event)}>
          <p className="auth-caption">Sign in to continue</p>
          <label>
            <span className="visually-hidden">Username</span>
            <input
              name="username"
              autoComplete="username"
              placeholder="Username"
              value={username}
              onChange={(event) => setUsername(event.target.value)}
              required
            />
          </label>
          <label>
            <span className="visually-hidden">Password</span>
            <input
              name="password"
              type="password"
              autoComplete="current-password"
              placeholder="Password"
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
      <div className="auth-panel">
        <div className="auth-panel-header">
          <Brand size={30} />
        </div>
        <form className="auth-panel-body" onSubmit={(event) => void submit(event)}>
          <h1 className="auth-caption">Set up MCParr</h1>
          <p className="hint">
            Create the administrator. The setup token is in the file <code>setup-token</code> in
            MCParr&apos;s data directory. You can also run <code>mcparr admin create</code> instead.
          </p>
          <label>
            <span className="visually-hidden">Setup token</span>
            <input
              name="token"
              autoComplete="off"
              placeholder="Setup token"
              value={token}
              onChange={(event) => setToken(event.target.value)}
              required
            />
          </label>
          <label>
            <span className="visually-hidden">Username</span>
            <input
              name="username"
              autoComplete="username"
              placeholder="Username"
              value={username}
              onChange={(event) => setUsername(event.target.value)}
              required
            />
          </label>
          <label>
            <span className="visually-hidden">Password (12 characters or more)</span>
            <input
              name="password"
              type="password"
              autoComplete="new-password"
              minLength={12}
              placeholder="Password (12 characters or more)"
              value={password}
              onChange={(event) => setPassword(event.target.value)}
              required
            />
          </label>
          <label>
            <span className="visually-hidden">Repeat the password</span>
            <input
              name="repeat"
              type="password"
              autoComplete="new-password"
              placeholder="Repeat the password"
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
    </div>
  );
}

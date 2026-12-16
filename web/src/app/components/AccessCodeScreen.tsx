import { ArrowRight, Eye, EyeOff, KeyRound } from "lucide-react";
import { useState, type FormEvent } from "react";
import { ApiError, api, tokens } from "@shared/api";
import { Logo } from "./Logo";
import { ThemeToggle } from "./ThemeToggle";

export function AccessCodeScreen({ appName, onSuccess }: { appName: string; onSuccess: () => void }) {
  const [code, setCode] = useState("");
  const [show, setShow] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (!code.trim() || busy) return;
    setBusy(true);
    setError(null);
    try {
      const result = await api.loginUser(code.trim());
      tokens.setUser(result.token);
      onSuccess();
    } catch (err) {
      if (err instanceof ApiError) {
        if (err.code === "invalid_access_code") setError("That access code isn’t right. Check it and try again.");
        else if (err.status === 429) setError("Too many attempts. Please wait a minute and try again.");
        else setError(err.message);
      } else {
        setError("Something went wrong. Please try again.");
      }
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="fullpage">
      <div className="fullpage-corner">
        <ThemeToggle />
      </div>
      <main className="fullpage-center">
        <form className="card fullpage-card access-card" onSubmit={submit} noValidate>
          <Logo size={48} />
          <h1 className="fullpage-title">Welcome to {appName}</h1>
          <p className="muted">This workspace is private. Enter the access code you were given to continue.</p>
          <div className="field access-field">
            <label className="label" htmlFor="access-code">
              Access code
            </label>
            <div className="input-affix">
              <KeyRound size={16} className="input-affix-icon" aria-hidden="true" />
              <input
                id="access-code"
                className="input"
                type={show ? "text" : "password"}
                autoComplete="current-password"
                autoFocus
                value={code}
                onChange={(e) => setCode(e.target.value)}
                aria-invalid={error ? true : undefined}
                aria-describedby={error ? "access-error" : undefined}
              />
              <button
                type="button"
                className="btn btn-ghost btn-icon btn-sm input-affix-btn"
                onClick={() => setShow((s) => !s)}
                aria-label={show ? "Hide code" : "Show code"}
              >
                {show ? <EyeOff size={15} aria-hidden="true" /> : <Eye size={15} aria-hidden="true" />}
              </button>
            </div>
            {error && (
              <p id="access-error" className="field-error" role="alert">
                {error}
              </p>
            )}
          </div>
          <button type="submit" className="btn btn-primary btn-lg access-submit" disabled={busy || !code.trim()}>
            {busy ? <span className="spinner" aria-hidden="true" /> : null}
            Continue
            {!busy && <ArrowRight size={16} aria-hidden="true" />}
          </button>
          <p className="faint access-foot">
            Are you the operator? <a href="/admin/">Open the Admin app</a>
          </p>
        </form>
      </main>
    </div>
  );
}

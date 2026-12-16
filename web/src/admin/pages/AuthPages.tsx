import { useEffect, useId, useRef, useState, type FormEvent, type ReactNode } from "react";
import { Navigate, useLocation, useSearchParams } from "react-router-dom";
import { ArrowRight, Info, KeyRound, LoaderCircle, Lock, Moon, ServerCrash, Sun, Terminal, TriangleAlert } from "lucide-react";
import { ApiError } from "@shared/api";
import { BrandMark } from "../components/Layout";
import { PasswordInput } from "../components/ui";
import { peekReturnTo, rememberReturnTo, takeReturnTo, useAuth } from "../lib/auth";
import { errorMessage } from "../lib/errors";
import { useDocumentTitle } from "../lib/hooks";
import { useTheme } from "../lib/theme";

export function AuthShell({ children, wide }: { children: ReactNode; wide?: boolean }) {
  const [theme, toggleTheme] = useTheme();
  return (
    <div className="auth-shell">
      <button
        className="btn btn-ghost btn-icon auth-theme"
        onClick={toggleTheme}
        aria-label={theme === "dark" ? "Switch to light theme" : "Switch to dark theme"}
      >
        {theme === "dark" ? <Sun size={17} /> : <Moon size={17} />}
      </button>
      <main className={wide ? "auth-main auth-main-wide" : "auth-main"}>
        <div className="auth-brand">
          <BrandMark size={34} />
          <div>
            <div className="auth-brand-name">Tooler</div>
            <div className="faint small">Admin console</div>
          </div>
        </div>
        {children}
        <p className="auth-foot faint small">
          Tooler reimplements OctoTools (Lu et al., 2025), a multi-agent framework with extensible tools.
        </p>
      </main>
    </div>
  );
}

/** Password strength: 0 (too short) … 4 (strong). */
export function passwordStrength(pw: string): { score: number; label: string } {
  if (pw.length < 8) return { score: 0, label: pw ? "Too short (min 8 characters)" : "At least 8 characters" };
  let score = 1;
  if (pw.length >= 12) score++;
  if (/[a-z]/.test(pw) && /[A-Z]/.test(pw)) score++;
  if (/\d/.test(pw) && /[^A-Za-z0-9]/.test(pw)) score++;
  else if (/\d/.test(pw) || /[^A-Za-z0-9]/.test(pw)) score += 0.5;
  if (/^(.)\1+$/.test(pw) || /^(password|12345678|qwertyui)/i.test(pw)) score = 1;
  const s = Math.min(4, Math.floor(score));
  return { score: s, label: ["Too short", "Weak", "Fair", "Good", "Strong"][s] };
}

export function StrengthMeter({ password }: { password: string }) {
  const { score, label } = passwordStrength(password);
  return (
    <div className="strength" aria-live="polite">
      <div className={`strength-bars strength-${score}`} aria-hidden>
        {[1, 2, 3, 4].map((i) => (
          <span key={i} className={i <= score ? "on" : undefined} />
        ))}
      </div>
      <span className="strength-label">{password ? label : "Use at least 8 characters; longer is better."}</span>
    </div>
  );
}

export function OfflineScreen({ onRetry }: { onRetry: () => void }) {
  useDocumentTitle("Server unreachable");
  return (
    <AuthShell>
      <div className="card auth-card">
        <div className="auth-card-icon auth-card-icon-danger">
          <ServerCrash size={22} />
        </div>
        <h1>Cannot reach the server</h1>
        <p className="muted">
          The admin console talks to the Tooler server at <code>/api</code>. Start it with <code>tooler serve</code> (or{" "}
          <code>python -m tooler serve</code>) and try again.
        </p>
        <button className="btn btn-primary btn-lg auth-submit" onClick={onRetry}>
          Try again
        </button>
      </div>
    </AuthShell>
  );
}

export function SetupPage() {
  useDocumentTitle("First-run setup");
  const { phase, setup } = useAuth();
  const [params] = useSearchParams();
  const [code, setCode] = useState(params.get("code") ?? "");
  const [password, setPassword] = useState("");
  const [confirmPw, setConfirmPw] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [touched, setTouched] = useState(false);
  const ids = { code: useId(), pw: useId(), confirm: useId(), strength: useId() };
  const justSetUp = useRef(false);

  // Navigation after a successful setup happens here, not in submit(): the auth
  // state update and a router navigation can commit in either order.
  if (phase === "authed") return <Navigate to={justSetUp.current ? "/onboarding" : "/"} replace />;
  if (phase === "anonymous") return <Navigate to="/login" replace />;

  const mismatch = confirmPw.length > 0 && confirmPw !== password;
  const valid = code.trim().length > 0 && password.length >= 8 && password === confirmPw;

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    setTouched(true);
    if (!valid) return;
    setBusy(true);
    setError(null);
    justSetUp.current = true;
    try {
      await setup(code.trim(), password);
    } catch (err) {
      justSetUp.current = false;
      if (err instanceof ApiError && err.status === 409) setError("Setup was already completed. Sign in with the admin password.");
      else setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <AuthShell>
      <form className="card auth-card" onSubmit={submit} noValidate>
        <div className="auth-card-icon">
          <KeyRound size={22} />
        </div>
        <h1>Welcome — let's secure your console</h1>
        <p className="muted">Create the admin password. You'll use it to manage API keys, settings and workflows.</p>

        <div className="alert alert-info auth-note">
          <Terminal size={16} className="shrink-0" aria-hidden />
          <div>
            The one-time <strong>setup code</strong> is printed in the server console when Tooler starts, and stored in{" "}
            <code>&lt;data dir&gt;/setup_code.txt</code> (default <code>./.tooler_data</code>).
          </div>
        </div>

        <div className="field">
          <label className="label" htmlFor={ids.code}>
            Setup code
          </label>
          <input
            id={ids.code}
            className={touched && !code.trim() ? "input input-invalid mono setup-code" : "input mono setup-code"}
            value={code}
            onChange={(e) => setCode(e.target.value.toUpperCase())}
            placeholder="XXXX-XXXX"
            autoComplete="one-time-code"
            spellCheck={false}
            autoFocus={!code}
          />
          {params.get("code") && <div className="hint">Filled in from the link printed by the server.</div>}
        </div>

        <div className="field">
          <label className="label" htmlFor={ids.pw}>
            New admin password
          </label>
          <PasswordInput
            id={ids.pw}
            value={password}
            onChange={setPassword}
            autoComplete="new-password"
            invalid={touched && password.length < 8}
            autoFocus={!!code}
            describedBy={ids.strength}
          />
          <div id={ids.strength}>
            <StrengthMeter password={password} />
          </div>
        </div>

        <div className="field">
          <label className="label" htmlFor={ids.confirm}>
            Confirm password
          </label>
          <PasswordInput id={ids.confirm} value={confirmPw} onChange={setConfirmPw} autoComplete="new-password" invalid={mismatch} />
          {mismatch && <div className="field-error">The passwords do not match.</div>}
        </div>

        {error && (
          <div className="alert alert-danger" role="alert">
            <TriangleAlert size={16} className="shrink-0" aria-hidden /> {error}
          </div>
        )}

        <button type="submit" className="btn btn-primary btn-lg auth-submit" disabled={busy || (touched && !valid)}>
          {busy ? <LoaderCircle size={16} className="spin" /> : null}
          Create admin password <ArrowRight size={16} />
        </button>
      </form>
    </AuthShell>
  );
}

/** Sends a freshly signed-in admin back to the page they were on. */
function ReturnRedirect() {
  const [target] = useState(() => peekReturnTo() ?? "/");
  useEffect(() => {
    takeReturnTo();
  }, []);
  return <Navigate to={target} replace />;
}

export function LoginPage() {
  useDocumentTitle("Sign in");
  const { phase, status, login, notice } = useAuth();
  const location = useLocation();
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<{ text: string; kind: "danger" | "warning" } | null>(null);
  const id = useId();
  const from = (location.state as { from?: string } | null)?.from;

  useEffect(() => {
    if (from) rememberReturnTo(from);
  }, [from]);

  if (phase === "setup") return <Navigate to={`/setup${location.search}`} replace />;
  if (phase === "authed") return <ReturnRedirect />;

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (!password) return;
    setBusy(true);
    setError(null);
    try {
      await login(password); // the re-render with phase "authed" redirects
    } catch (err) {
      if (err instanceof ApiError && err.status === 429) {
        setError({ kind: "warning", text: "Too many failed attempts. Wait a minute before trying again." });
      } else if (err instanceof ApiError && err.status === 401) {
        setError({ kind: "danger", text: "Incorrect password." });
      } else {
        setError({ kind: "danger", text: errorMessage(err) });
      }
      setPassword("");
    } finally {
      setBusy(false);
    }
  };

  return (
    <AuthShell>
      <form className="card auth-card" onSubmit={submit}>
        <div className="auth-card-icon">
          <Lock size={22} />
        </div>
        <h1>Sign in to the admin console</h1>
        <p className="muted">Enter the admin password to manage keys, settings and workflows.</p>

        {notice && !error && (
          <div className="alert alert-info">
            <Info size={16} className="shrink-0" aria-hidden /> {notice}
          </div>
        )}

        <div className="field">
          <label className="label" htmlFor={id}>
            Admin password
          </label>
          <PasswordInput id={id} value={password} onChange={setPassword} autoComplete="current-password" autoFocus invalid={!!error && error.kind === "danger"} />
          {status?.password_from_env && (
            <div className="hint">
              The password is set on the server with the <code>TOOLER_ADMIN_PASSWORD</code> environment variable.
            </div>
          )}
        </div>

        {error && (
          <div className={`alert alert-${error.kind}`} role="alert">
            <TriangleAlert size={16} className="shrink-0" aria-hidden /> {error.text}
          </div>
        )}

        <button type="submit" className="btn btn-primary btn-lg auth-submit" disabled={busy || !password}>
          {busy ? <LoaderCircle size={16} className="spin" /> : null}
          Sign in
        </button>
        {!status?.password_from_env && (
          <p className="faint small auth-help">
            Forgot it? Restart the server with <code>TOOLER_ADMIN_PASSWORD</code> set in its environment; that value then works
            as the admin password.
          </p>
        )}
      </form>
    </AuthShell>
  );
}

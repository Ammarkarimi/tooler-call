import { RefreshCw, WifiOff } from "lucide-react";
import { useState } from "react";
import type { ApiError } from "@shared/api";
import { isUnreachable } from "../lib/run";
import { Logo } from "./Logo";
import { ThemeToggle } from "./ThemeToggle";

export function FullPageLoading() {
  return (
    <div className="fullpage" aria-busy="true">
      <div className="fullpage-center">
        <Logo size={44} className="fullpage-logo pulse" />
        <span className="sr-only">Loading…</span>
      </div>
    </div>
  );
}

export function FullPageError({ error, onRetry }: { error: ApiError; onRetry: () => Promise<void> | void }) {
  const [retrying, setRetrying] = useState(false);
  const network = isUnreachable(error);
  const retry = async () => {
    setRetrying(true);
    try {
      await onRetry();
    } finally {
      setRetrying(false);
    }
  };
  return (
    <div className="fullpage">
      <div className="fullpage-corner">
        <ThemeToggle />
      </div>
      <div className="fullpage-center">
        <div className="card fullpage-card" role="alert">
          <div className="state-icon state-icon-warning">
            <WifiOff size={22} aria-hidden="true" />
          </div>
          <h1 className="fullpage-title">{network ? "Can’t reach the server" : "Something went wrong"}</h1>
          <p className="muted">
            {network
              ? "The Tooler server isn’t answering. It may be starting up or restarting — we’ll keep trying every few seconds."
              : error.message}
          </p>
          <button type="button" className="btn btn-primary" onClick={retry} disabled={retrying}>
            {retrying ? <span className="spinner" aria-hidden="true" /> : <RefreshCw size={16} aria-hidden="true" />}
            Try again
          </button>
        </div>
      </div>
    </div>
  );
}

import { useId, useState, type ReactNode } from "react";
import {
  Ban,
  Check,
  CircleCheck,
  CircleX,
  Clock,
  Copy,
  Eye,
  EyeOff,
  Inbox,
  LoaderCircle,
  RefreshCw,
  TriangleAlert,
} from "lucide-react";
import type { JobStatus, RunStatus } from "@shared/types";
import { errorMessage } from "../lib/errors";

// ------------------------------------------------------------------ page header
export function PageHeader({
  title,
  description,
  actions,
  icon,
}: {
  title: ReactNode;
  description?: ReactNode;
  actions?: ReactNode;
  icon?: ReactNode;
}) {
  return (
    <header className="page-header">
      <div className="page-header-text">
        <h1>
          {icon && <span className="page-header-icon" aria-hidden>{icon}</span>}
          {title}
        </h1>
        {description && <p className="page-description">{description}</p>}
      </div>
      {actions && <div className="page-header-actions">{actions}</div>}
    </header>
  );
}

// ------------------------------------------------------------------ status badges
const STATUS_META: Record<RunStatus | JobStatus, { label: string; cls: string; icon: ReactNode }> = {
  queued: { label: "Queued", cls: "badge", icon: <Clock size={12} /> },
  running: { label: "Running", cls: "badge badge-info", icon: <LoaderCircle size={12} className="spin" /> },
  completed: { label: "Completed", cls: "badge badge-success", icon: <CircleCheck size={12} /> },
  failed: { label: "Failed", cls: "badge badge-danger", icon: <CircleX size={12} /> },
  cancelled: { label: "Cancelled", cls: "badge badge-warning", icon: <Ban size={12} /> },
};

export function StatusBadge({ status }: { status: RunStatus | JobStatus }) {
  const meta = STATUS_META[status] ?? { label: status, cls: "badge", icon: null };
  return (
    <span className={meta.cls}>
      {meta.icon}
      {meta.label}
    </span>
  );
}

export function isActiveStatus(status: RunStatus | JobStatus): boolean {
  return status === "queued" || status === "running";
}

// ------------------------------------------------------------------ loading / empty / error
export function Skeleton({ width, height = 14, className = "" }: { width?: number | string; height?: number | string; className?: string }) {
  return <span className={`skeleton skeleton-block ${className}`} style={{ width, height }} aria-hidden />;
}

export function SkeletonRows({ rows = 5, cols = 4 }: { rows?: number; cols?: number }) {
  return (
    <div className="skeleton-rows" aria-busy="true" aria-label="Loading">
      {Array.from({ length: rows }, (_, r) => (
        <div className="skeleton-row" key={r}>
          {Array.from({ length: cols }, (_, c) => (
            <Skeleton key={c} width={c === 0 ? "38%" : `${12 + ((r + c) % 3) * 4}%`} />
          ))}
        </div>
      ))}
    </div>
  );
}

export function SkeletonCard({ height = 120 }: { height?: number }) {
  return (
    <div className="card card-body" aria-busy="true">
      <Skeleton width="40%" height={12} />
      <div style={{ height: 12 }} />
      <Skeleton width="100%" height={height - 50} />
    </div>
  );
}

export function EmptyState({
  icon,
  title,
  children,
  action,
  compact,
}: {
  icon?: ReactNode;
  title: string;
  children?: ReactNode;
  action?: ReactNode;
  compact?: boolean;
}) {
  return (
    <div className={compact ? "empty-state empty-state-compact" : "empty-state"}>
      <div className="empty-state-icon" aria-hidden>
        {icon ?? <Inbox size={22} />}
      </div>
      <div className="empty-state-title">{title}</div>
      {children && <div className="empty-state-text">{children}</div>}
      {action && <div className="empty-state-action">{action}</div>}
    </div>
  );
}

export function ErrorAlert({ error, onRetry, title }: { error: unknown; onRetry?: () => void; title?: string }) {
  if (!error) return null;
  return (
    <div className="alert alert-danger" role="alert">
      <TriangleAlert size={18} className="alert-icon-danger" aria-hidden />
      <div className="spacer">
        {title && <strong>{title}. </strong>}
        {errorMessage(error)}
      </div>
      {onRetry && (
        <button className="btn btn-sm" onClick={onRetry}>
          <RefreshCw size={13} /> Retry
        </button>
      )}
    </div>
  );
}

// ------------------------------------------------------------------ inputs
export function PasswordInput({
  value,
  onChange,
  id,
  placeholder,
  autoComplete = "off",
  invalid,
  autoFocus,
  describedBy,
  name,
}: {
  value: string;
  onChange: (value: string) => void;
  id?: string;
  placeholder?: string;
  autoComplete?: string;
  invalid?: boolean;
  autoFocus?: boolean;
  describedBy?: string;
  name?: string;
}) {
  const [shown, setShown] = useState(false);
  return (
    <div className="input-with-action">
      <input
        id={id}
        name={name}
        className={invalid ? "input input-invalid" : "input"}
        type={shown ? "text" : "password"}
        value={value}
        onChange={(e) => onChange(e.target.value)}
        placeholder={placeholder}
        autoComplete={autoComplete}
        spellCheck={false}
        autoFocus={autoFocus}
        aria-invalid={invalid || undefined}
        aria-describedby={describedBy}
      />
      <button
        type="button"
        className="input-action"
        onClick={() => setShown((s) => !s)}
        aria-label={shown ? "Hide value" : "Show value"}
        title={shown ? "Hide" : "Show"}
      >
        {shown ? <EyeOff size={15} /> : <Eye size={15} />}
      </button>
    </div>
  );
}

export function Toggle({
  checked,
  onChange,
  label,
  description,
  disabled,
  id,
}: {
  checked: boolean;
  onChange: (checked: boolean) => void;
  label?: ReactNode;
  description?: ReactNode;
  disabled?: boolean;
  id?: string;
}) {
  const autoId = useId();
  const inputId = id ?? autoId;
  return (
    <label className={disabled ? "toggle toggle-disabled" : "toggle"} htmlFor={inputId}>
      <input
        id={inputId}
        type="checkbox"
        role="switch"
        checked={checked}
        disabled={disabled}
        onChange={(e) => onChange(e.target.checked)}
      />
      <span className="toggle-track" aria-hidden>
        <span className="toggle-thumb" />
      </span>
      {(label || description) && (
        <span className="toggle-text">
          {label && <span className="toggle-label">{label}</span>}
          {description && <span className="toggle-description">{description}</span>}
        </span>
      )}
    </label>
  );
}

export function Segmented<T extends string | number>({
  options,
  value,
  onChange,
  label,
  size = "md",
}: {
  options: { value: T; label: ReactNode }[];
  value: T;
  onChange: (value: T) => void;
  label: string;
  size?: "sm" | "md";
}) {
  return (
    <div className={`segmented segmented-${size}`} role="radiogroup" aria-label={label}>
      {options.map((opt) => (
        <button
          key={String(opt.value)}
          type="button"
          role="radio"
          aria-checked={opt.value === value}
          className={opt.value === value ? "segmented-item active" : "segmented-item"}
          onClick={() => onChange(opt.value)}
        >
          {opt.label}
        </button>
      ))}
    </div>
  );
}

export function Field({
  label,
  hint,
  error,
  children,
  htmlFor,
  aside,
}: {
  label: ReactNode;
  hint?: ReactNode;
  error?: ReactNode;
  children: ReactNode;
  htmlFor?: string;
  aside?: ReactNode;
}) {
  return (
    <div className="field">
      <div className="field-label-row">
        <label className="label" htmlFor={htmlFor}>
          {label}
        </label>
        {aside}
      </div>
      {children}
      {error ? <div className="field-error">{error}</div> : hint ? <div className="hint">{hint}</div> : null}
    </div>
  );
}

// ------------------------------------------------------------------ misc
export function CopyButton({ text, label = "Copy" }: { text: string; label?: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <button
      type="button"
      className="btn btn-ghost btn-sm"
      onClick={async () => {
        try {
          await navigator.clipboard.writeText(text);
          setCopied(true);
          window.setTimeout(() => setCopied(false), 1500);
        } catch {
          /* clipboard unavailable */
        }
      }}
      aria-label={label}
    >
      {copied ? <Check size={13} /> : <Copy size={13} />}
      {copied ? "Copied" : label}
    </button>
  );
}

export function CodeBlock({ children, maxHeight, className = "" }: { children: string; maxHeight?: number; className?: string }) {
  return (
    <pre className={`code-block ${className}`} style={maxHeight ? { maxHeight } : undefined}>
      <code>{children}</code>
    </pre>
  );
}

export function KeyValue({ items }: { items: { label: ReactNode; value: ReactNode }[] }) {
  return (
    <dl className="kv">
      {items.map((item, i) => (
        <div className="kv-row" key={i}>
          <dt>{item.label}</dt>
          <dd>{item.value}</dd>
        </div>
      ))}
    </dl>
  );
}

export function ProgressBar({ done, total, status }: { done: number; total: number; status?: string }) {
  const pct = total > 0 ? Math.min(100, (done / total) * 100) : 0;
  return (
    <div
      className={`progress progress-${status ?? "running"}`}
      role="progressbar"
      aria-valuemin={0}
      aria-valuemax={total}
      aria-valuenow={done}
      aria-label={`${done} of ${total} done`}
    >
      <div className="progress-fill" style={{ width: `${pct}%` }} />
    </div>
  );
}

export function Spinner({ size = 16, label }: { size?: number; label?: string }) {
  return (
    <span className="row" role="status">
      <LoaderCircle size={size} className="spin" aria-hidden />
      {label ? <span>{label}</span> : <span className="sr-only">Loading</span>}
    </span>
  );
}

export function Pagination({
  total,
  limit,
  offset,
  onChange,
}: {
  total: number;
  limit: number;
  offset: number;
  onChange: (offset: number) => void;
}) {
  const page = Math.floor(offset / limit) + 1;
  const pages = Math.max(1, Math.ceil(total / limit));
  const from = total === 0 ? 0 : offset + 1;
  const to = Math.min(total, offset + limit);
  return (
    <nav className="pagination" aria-label="Pagination">
      <span className="muted tabular">
        {from}–{to} of {total.toLocaleString()}
      </span>
      <div className="row">
        <button className="btn btn-sm" disabled={page <= 1} onClick={() => onChange(Math.max(0, offset - limit))}>
          Previous
        </button>
        <span className="muted tabular pagination-page">
          Page {page} / {pages}
        </span>
        <button className="btn btn-sm" disabled={page >= pages} onClick={() => onChange(offset + limit)}>
          Next
        </button>
      </div>
    </nav>
  );
}

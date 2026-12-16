// Small presentational building blocks used across pages.

import {
  Ban,
  Check,
  CircleCheck,
  CircleX,
  Clock,
  Copy,
  LoaderCircle,
  RefreshCw,
  TriangleAlert,
  WifiOff,
  type LucideIcon,
} from "lucide-react";
import { useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { ROLES } from "@shared/roles";
import type { ApiError } from "@shared/api";
import type { RunStatus, Team } from "@shared/types";
import { useCopy } from "../hooks/useCopy";
import { roleIcon, teamClass } from "../lib/roles";
import { isUnreachable } from "../lib/run";
import { prettyToolName, ToolIcon } from "../lib/tools";

// ------------------------------------------------------------------ status
const STATUS: Record<RunStatus, { label: string; className: string; icon: LucideIcon }> = {
  queued: { label: "Queued", className: "badge-info", icon: Clock },
  running: { label: "Running", className: "badge-accent", icon: LoaderCircle },
  completed: { label: "Completed", className: "badge-success", icon: CircleCheck },
  failed: { label: "Failed", className: "badge-danger", icon: CircleX },
  cancelled: { label: "Cancelled", className: "badge-neutral", icon: Ban },
};

export function StatusBadge({ status, size = "md" }: { status: RunStatus; size?: "md" | "lg" }) {
  const info = STATUS[status] ?? STATUS.failed;
  const Icon = info.icon;
  return (
    <span className={`badge status-badge ${info.className} ${size === "lg" ? "badge-lg" : ""}`}>
      <Icon size={size === "lg" ? 14 : 12} aria-hidden="true" className={status === "running" ? "spin" : undefined} />
      {info.label}
    </span>
  );
}

export function statusLabel(status: RunStatus): string {
  return STATUS[status]?.label ?? status;
}

// ------------------------------------------------------------------ roles & teams
export function RoleAvatar({ role, size = 32, pulse = false }: { role: string; size?: number; pulse?: boolean }) {
  const team: Team = ROLES[role]?.team ?? "System";
  const Icon = roleIcon(role);
  return (
    <span
      className={`role-avatar ${teamClass(team)} ${pulse ? "role-avatar-pulse" : ""}`}
      style={{ width: size, height: size }}
      aria-hidden="true"
    >
      <Icon size={Math.round(size * 0.5)} strokeWidth={2} />
    </span>
  );
}

export function TeamBadge({ team }: { team: Team }) {
  return <span className={`badge team-badge badge-${team.toLowerCase()}`}>{team}</span>;
}

// ------------------------------------------------------------------ tools
export function ToolChip({ name, count, size = "md" }: { name: string; count?: number; size?: "sm" | "md" }) {
  return (
    <span className={`tool-chip tool-chip-${size}`} title={name}>
      <ToolIcon name={name} size={size === "sm" ? 12 : 13} />
      <span className="tool-chip-name">{prettyToolName(name)}</span>
      {count && count > 1 ? <span className="tool-chip-count">×{count}</span> : null}
    </span>
  );
}

// ------------------------------------------------------------------ copy
export function CopyButton({
  text,
  label = "Copy",
  className = "btn btn-sm",
  iconOnly = false,
}: {
  text: string;
  label?: string;
  className?: string;
  iconOnly?: boolean;
}) {
  const { copied, copy } = useCopy();
  return (
    <button
      type="button"
      className={`${className} ${iconOnly ? "btn-icon" : ""}`}
      onClick={() => void copy(text)}
      aria-label={iconOnly ? label : undefined}
      title={iconOnly ? label : undefined}
    >
      {copied ? <Check size={14} aria-hidden="true" /> : <Copy size={14} aria-hidden="true" />}
      {!iconOnly && <span>{copied ? "Copied" : label}</span>}
      <span className="sr-only" aria-live="polite">
        {copied ? "Copied to clipboard" : ""}
      </span>
    </button>
  );
}

// ------------------------------------------------------------------ clamp
/** Clamp tall content to `maxHeight` px with a "Show more" toggle when it overflows. */
export function Clamp({
  children,
  maxHeight = 280,
  moreLabel = "Show more",
  lessLabel = "Show less",
  watch,
}: {
  children: ReactNode;
  maxHeight?: number;
  moreLabel?: string;
  lessLabel?: string;
  watch?: unknown;
}) {
  const ref = useRef<HTMLDivElement>(null);
  const [overflows, setOverflows] = useState(false);
  const [open, setOpen] = useState(false);
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    const measure = () => setOverflows(el.scrollHeight > maxHeight + 24);
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    return () => observer.disconnect();
  }, [maxHeight, watch]);
  const clamped = overflows && !open;
  return (
    <div className={`clamp ${clamped ? "clamp-closed" : ""}`}>
      <div ref={ref} className="clamp-body" style={clamped ? { maxHeight } : undefined}>
        {children}
      </div>
      {overflows && (
        <button type="button" className="clamp-toggle" onClick={() => setOpen((o) => !o)} aria-expanded={open}>
          {open ? lessLabel : moreLabel}
        </button>
      )}
    </div>
  );
}

// ------------------------------------------------------------------ code
export function CodeBlock({
  code,
  language,
  maxHeight = 320,
  label,
}: {
  code: string;
  language?: string;
  maxHeight?: number;
  label?: string;
}) {
  return (
    <div className="codeblock">
      <div className="codeblock-head">
        <span className="codeblock-lang">{label ?? language ?? "text"}</span>
        <CopyButton text={code} className="btn btn-ghost btn-sm codeblock-copy" label="Copy code" iconOnly />
      </div>
      <Clamp maxHeight={maxHeight} watch={code}>
        <pre className="codeblock-pre">
          <code>{code}</code>
        </pre>
      </Clamp>
    </div>
  );
}

// ------------------------------------------------------------------ states
export function EmptyState({
  icon: Icon,
  title,
  children,
  action,
}: {
  icon: LucideIcon;
  title: string;
  children?: ReactNode;
  action?: ReactNode;
}) {
  return (
    <div className="empty-state">
      <div className="state-icon">
        <Icon size={22} aria-hidden="true" />
      </div>
      <h3>{title}</h3>
      {children && <p className="muted">{children}</p>}
      {action}
    </div>
  );
}

export function ErrorState({
  error,
  onRetry,
  title,
}: {
  error: ApiError | Error | null;
  onRetry?: () => void;
  title?: string;
}) {
  const network = isUnreachable(error as ApiError | null);
  return (
    <div className="empty-state" role="alert">
      <div className={`state-icon ${network ? "state-icon-warning" : "state-icon-danger"}`}>
        {network ? <WifiOff size={22} aria-hidden="true" /> : <TriangleAlert size={22} aria-hidden="true" />}
      </div>
      <h3>{title ?? (network ? "Can’t reach the server" : "Something went wrong")}</h3>
      <p className="muted">
        {network ? "Check that the Tooler server is running, then try again." : (error?.message ?? "Unknown error")}
      </p>
      {onRetry && (
        <button type="button" className="btn" onClick={onRetry}>
          <RefreshCw size={15} aria-hidden="true" />
          Try again
        </button>
      )}
    </div>
  );
}

export function Skeleton({ width, height = 14, className = "" }: { width?: number | string; height?: number | string; className?: string }) {
  return <span className={`skeleton skeleton-block ${className}`} style={{ width, height }} aria-hidden="true" />;
}

// ------------------------------------------------------------------ switch
export function Switch({
  checked,
  onChange,
  id,
  labelledBy,
  describedBy,
}: {
  checked: boolean;
  onChange: (value: boolean) => void;
  id?: string;
  labelledBy?: string;
  describedBy?: string;
}) {
  return (
    <button
      id={id}
      type="button"
      role="switch"
      aria-checked={checked}
      aria-labelledby={labelledBy}
      aria-describedby={describedBy}
      className={`switch ${checked ? "switch-on" : ""}`}
      onClick={() => onChange(!checked)}
    >
      <span className="switch-thumb" />
    </button>
  );
}

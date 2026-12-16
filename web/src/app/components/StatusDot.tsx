import type { RunStatus } from "@shared/types";
import { statusLabel } from "./ui";

export function StatusDot({ status }: { status: RunStatus }) {
  return (
    <span className={`status-dot status-dot-${status}`} role="img" aria-label={statusLabel(status)} title={statusLabel(status)} />
  );
}

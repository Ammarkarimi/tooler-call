import type { ComponentType } from "react";
import { MessageSquare, Route, ScanSearch, ShieldCheck, Sparkles, SquareTerminal, Target, TriangleAlert, User, Wrench } from "lucide-react";
import { roleInfo, teamColorVar } from "@shared/roles";

type IconType = ComponentType<{ size?: number; strokeWidth?: number; className?: string }>;

const ICONS: Record<string, IconType> = {
  User: User,
  "Query Analyzer": ScanSearch,
  "Tool Router": Route,
  "Action Predictor": Target,
  "Command Generator": SquareTerminal,
  "Command Executor": Wrench,
  "Context Verifier": ShieldCheck,
  "Solution Summarizer": Sparkles,
  System: TriangleAlert,
};

export function roleIcon(sender: string): IconType {
  return ICONS[sender] ?? MessageSquare;
}

/** A small coloured square with the role's icon, tinted by its team. */
export function RoleAvatar({ role, size = 26 }: { role: string; size?: number }) {
  const info = roleInfo(role);
  const Icon = roleIcon(role);
  const team = info.team.toLowerCase();
  return (
    <span
      className="role-avatar"
      style={{
        width: size,
        height: size,
        color: teamColorVar(info.team),
        background: `var(--team-${team}-soft)`,
      }}
      title={`${info.name}${info.short ? ` — ${info.short}` : ""}`}
      aria-hidden
    >
      <Icon size={Math.round(size * 0.56)} strokeWidth={2} />
    </span>
  );
}

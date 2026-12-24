// Lucide icons for the agent roles (roles.ts carries the console emoji; the UI uses icons).

import {
  Bot,
  Route,
  ScanSearch,
  ShieldCheck,
  Sparkles,
  SquareTerminal,
  Target,
  TriangleAlert,
  User,
  Wrench,
  type LucideIcon,
} from "lucide-react";
import type { Team } from "@shared/types";

const ROLE_ICONS: Record<string, LucideIcon> = {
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

export function roleIcon(role: string): LucideIcon {
  return ROLE_ICONS[role] ?? Bot;
}

export function teamClass(team: Team | string | null | undefined): string {
  return `team-${(team ?? "system").toString().toLowerCase()}`;
}

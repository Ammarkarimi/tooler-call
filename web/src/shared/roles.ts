// The agent team from the OctoTools paper (Figure 2). Both apps use this to label
// and colour messages consistently.

import type { Team } from "./types";

export interface RoleInfo {
  name: string;
  team: Team;
  icon: string; // emoji used by the framework's console transcript
  short: string; // one-line description of the role
}

export const ROLES: Record<string, RoleInfo> = {
  User: { name: "User", team: "User", icon: "🧑", short: "Asks the question" },
  "Query Analyzer": {
    name: "Query Analyzer",
    team: "Planner",
    icon: "🔍",
    short: "Reads the question and makes a high-level plan",
  },
  "Action Predictor": {
    name: "Action Predictor",
    team: "Planner",
    icon: "🎯",
    short: "Picks the next sub-goal and the tool to use",
  },
  "Command Generator": {
    name: "Command Generator",
    team: "Executor",
    icon: "📝",
    short: "Writes the tool call arguments",
  },
  "Command Executor": {
    name: "Command Executor",
    team: "Executor",
    icon: "🛠️",
    short: "Runs the tool and reports the result",
  },
  "Context Verifier": {
    name: "Context Verifier",
    team: "Planner",
    icon: "🤖",
    short: "Checks the evidence and decides to continue or stop",
  },
  "Solution Summarizer": {
    name: "Solution Summarizer",
    team: "Planner",
    icon: "🐙",
    short: "Writes the final answer",
  },
  System: { name: "System", team: "System", icon: "⚠️", short: "Server notices" },
};

/** Order of the roles in one pass of the loop, for pipeline diagrams. */
export const PIPELINE: string[] = [
  "Query Analyzer",
  "Action Predictor",
  "Command Generator",
  "Command Executor",
  "Context Verifier",
  "Solution Summarizer",
];

export function roleInfo(sender: string): RoleInfo {
  return ROLES[sender] ?? { name: sender, team: "System", icon: "💬", short: "" };
}

/** CSS custom property holding the team's colour, e.g. var(--team-planner). */
export function teamColorVar(team: Team): string {
  return `var(--team-${team.toLowerCase()})`;
}

export const KIND_LABELS: Record<string, string> = {
  query: "Question",
  analysis: "Plan",
  action: "Next step",
  command: "Tool call",
  result: "Tool result",
  verification: "Verification",
  final_output: "Detailed answer",
  direct_output: "Answer",
  cancelled: "Cancelled",
  error: "Error",
};

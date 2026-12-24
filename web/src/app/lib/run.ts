// Pure helpers for runs and their messages.

import { PIPELINE } from "@shared/roles";
import { TERMINAL_RUN_STATUSES, type RunDetail, type RunMessage, type RunStatus } from "@shared/types";

export const isTerminal = (status: RunStatus): boolean => TERMINAL_RUN_STATUSES.includes(status);
export const isActive = (status: RunStatus): boolean => status === "queued" || status === "running";

/** Read a string field from a message's free-form `data`. */
export function str(value: unknown): string {
  if (typeof value === "string") return value;
  if (value === null || value === undefined) return "";
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
}

/** Union of two message lists by index (entries in `b` win), sorted by index. */
export function mergeMessages(a: RunMessage[], b: RunMessage[]): RunMessage[] {
  const byIndex = new Map<number, RunMessage>();
  for (const m of a) byIndex.set(m.index, m);
  for (const m of b) byIndex.set(m.index, m);
  return [...byIndex.values()].sort((x, y) => x.index - y.index);
}

export function lastIndexOf(messages: RunMessage[]): number {
  return messages.reduce((max, m) => Math.max(max, m.index), -1);
}

export type GroupKind = "planning" | "step" | "answer";

export interface MessageGroup {
  id: string;
  key: string;
  kind: GroupKind;
  step: number;
  label: string;
  tool: string | null;
  messages: RunMessage[];
}

const ANSWER_KINDS = new Set(["final_output", "direct_output"]);

/** Group the conversation for step dividers: Planning, Step 1, Step 2, …, Answer. */
export function groupMessages(messages: RunMessage[]): MessageGroup[] {
  const groups: MessageGroup[] = [];
  for (const m of messages) {
    const kind: GroupKind = ANSWER_KINDS.has(m.kind) ? "answer" : m.step <= 0 ? "planning" : "step";
    const id = kind === "step" ? `step-${m.step}` : kind;
    let group = groups[groups.length - 1];
    if (!group || group.id !== id) {
      group = {
        id,
        key: `${id}-${groups.length}`,
        kind,
        step: m.step,
        label: kind === "planning" ? "Planning" : kind === "answer" ? "Answer" : `Step ${m.step}`,
        tool: null,
        messages: [],
      };
      groups.push(group);
    }
    if (m.kind === "action" && !group.tool) group.tool = str(m.data?.tool_name) || null;
    group.messages.push(m);
  }
  return groups;
}

/** The role expected to speak next, while the run is active. */
export function nextRole(status: RunStatus, messages: RunMessage[], maxSteps = Infinity): string | null {
  if (status !== "running") return null;
  const last = messages[messages.length - 1];
  if (!last) return "Query Analyzer";
  if (last.kind === "direct_output" || last.kind === "error" || last.kind === "cancelled") return null;
  if (last.kind === "final_output") return "Solution Summarizer";
  // With the step budget used up the summarizer answers, even after a CONTINUE.
  if (last.kind === "verification" && last.step >= maxSteps) return "Solution Summarizer";
  if (PIPELINE.includes(last.recipient)) return last.recipient;
  if (last.sender === "User") return "Query Analyzer";
  return null;
}

/** The Tool Router's shortlist from a "routing" message: tool names, counts, method and reason. */
export function routingInfo(message: RunMessage): { tools: string[]; from: number | null; to: number; method: string; reason: string } {
  const data = (message.data ?? {}) as Record<string, unknown>;
  let tools = Array.isArray(data.tools) ? data.tools.filter((t): t is string => typeof t === "string" && !!t) : [];
  const [head, ...rest] = message.content.split(/\n\s*\n/);
  if (tools.length === 0) {
    const listed = head.match(/:\s*([\s\S]+?)\.?\s*$/);
    if (listed) tools = listed[1].split(",").map((t) => t.trim()).filter(Boolean);
  }
  const counts = head.match(/(\d+)\s+of\s+(\d+)/);
  const num = (v: unknown) => (typeof v === "number" && Number.isFinite(v) ? v : null);
  const from = num(data.from) ?? (counts ? Number(counts[2]) : null);
  const to = num(data.to) ?? (counts ? Number(counts[1]) : tools.length);
  const reason = str(data.reason) || rest.join("\n\n").replace(/^\s*Why:\s*/i, "").trim();
  return { tools, from, to, method: str(data.method), reason };
}

/** The tool the current step is about (latest action/command/result). */
export function currentTool(messages: RunMessage[]): string | null {
  for (let i = messages.length - 1; i >= 0; i--) {
    const m = messages[i];
    if (m.kind === "verification") return null;
    const tool = str(m.data?.tool_name);
    if (tool) return tool;
  }
  return null;
}

/** Tools the agents actually called, with how often (from action messages). */
export function usedTools(messages: RunMessage[]): { name: string; count: number }[] {
  const counts = new Map<string, number>();
  for (const m of messages) {
    if (m.kind !== "action") continue;
    const name = str(m.data?.tool_name);
    if (name) counts.set(name, (counts.get(name) ?? 0) + 1);
  }
  return [...counts.entries()].map(([name, count]) => ({ name, count }));
}

/** Recover the image id from an image URL (`/api/uploads/{id}` or `/api/examples/{id}/image`). */
export function imageIdFromUrl(url: string | null | undefined): string | null {
  if (!url) return null;
  const path = url.split("?")[0];
  let match = path.match(/\/api\/uploads\/([^/]+)$/);
  if (match) return decodeURIComponent(match[1]);
  match = path.match(/\/api\/examples\/([^/]+)\/image$/);
  if (match) return decodeURIComponent(match[1]);
  return null;
}

export function tryParseJson(text: string): { ok: true; value: unknown } | { ok: false } {
  const trimmed = text.trim();
  if (!trimmed || !/^[[{"]/.test(trimmed)) return { ok: false };
  try {
    return { ok: true, value: JSON.parse(trimmed) };
  } catch {
    return { ok: false };
  }
}

/** Tools return one result per command; unwrap the common single-command list. */
export function unwrapSingle(value: unknown): unknown {
  return Array.isArray(value) && value.length === 1 ? value[0] : value;
}

/** The full tool result for a step from the run memory (message content may be truncated). */
export function memoryResult(run: RunDetail | null, step: number): unknown {
  const entry = run?.memory?.[`Action Step ${step}`];
  return entry && entry.result !== undefined && entry.result !== null ? entry.result : undefined;
}

/** The query message mentions the image path on its own line; hide it in the UI. */
export function stripImageLine(content: string): string {
  return content.replace(/\n*\(Image:[^\n]*\)\s*$/m, "").trim();
}

/** Bold the "Label:" prefixes the planner writes (Concise Summary:, Required Skills:, Conclusion:, …). */
export function emphasizeLabels(text: string): string {
  return text.replace(/^(?![\d*#>-])([A-Z][A-Za-z][A-Za-z /&()-]{1,40}):(?=\s|$)/gm, "**$1:**");
}

/** "+12s", "+1m 05s" from the first message's timestamp. */
export function formatOffset(seconds: number): string {
  const s = Math.max(0, seconds);
  if (s < 10) return `+${s.toFixed(1)}s`;
  if (s < 60) return `+${Math.round(s)}s`;
  const m = Math.floor(s / 60);
  return `+${m}m ${String(Math.round(s % 60)).padStart(2, "0")}s`;
}

export function elapsedSeconds(run: RunDetail, now: number): number | null {
  if (!run.started_at) return null;
  const start = Date.parse(run.started_at);
  if (Number.isNaN(start)) return null;
  if (run.finished_at) {
    if (run.execution_time !== null && run.execution_time !== undefined) return run.execution_time;
    const end = Date.parse(run.finished_at);
    return Number.isNaN(end) ? null : Math.max(0, (end - start) / 1000);
  }
  return isActive(run.status) ? Math.max(0, (now - start) / 1000) : null;
}

export function answerText(run: RunDetail | null): string | null {
  if (!run) return null;
  const fromMessages = (kind: string) => {
    for (let i = run.messages.length - 1; i >= 0; i--) if (run.messages[i].kind === kind) return run.messages[i].content;
    return null;
  };
  return run.direct_output ?? fromMessages("direct_output") ?? run.final_output ?? fromMessages("final_output");
}

export function detailedAnswer(run: RunDetail | null): string | null {
  if (!run) return null;
  if (run.final_output) return run.final_output;
  for (let i = run.messages.length - 1; i >= 0; i--) if (run.messages[i].kind === "final_output") return run.messages[i].content;
  return null;
}

export function queryAnalysis(run: RunDetail | null): string | null {
  if (!run) return null;
  if (run.query_analysis) return run.query_analysis;
  const m = run.messages.find((msg) => msg.kind === "analysis");
  return m ? str(m.data?.query_analysis) || m.content : null;
}

/** Errors that mean "the server can't be reached" (no response, or a proxy/gateway error). */
export function isUnreachable(error: { status?: number } | null | undefined): boolean {
  const status = error?.status;
  return status === 0 || status === 502 || status === 503 || status === 504;
}

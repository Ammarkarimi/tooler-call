import type { BenchmarkMethod, Job } from "@shared/types";

export const TASK_TITLES: Record<string, string> = {
  gameof24: "Game of 24",
  medqa: "MedQA",
  "mmlu-pro": "MMLU-Pro",
};

export const METHODS: { value: BenchmarkMethod; label: string; description: string; callsPerExample: number; tokensPerCall: number }[] = [
  {
    value: "zero_shot",
    label: "Zero-shot",
    description: "One model call answers directly. The cheapest baseline.",
    callsPerExample: 1,
    tokensPerCall: 800,
  },
  {
    value: "cot",
    label: "Chain-of-thought",
    description: "One call that reasons step by step before answering.",
    callsPerExample: 1,
    tokensPerCall: 1500,
  },
  {
    value: "octotools",
    label: "OctoTools",
    description: "The full agent loop: planner, executor, tools, verifier and summarizer.",
    callsPerExample: 15,
    tokensPerCall: 3000,
  },
  {
    value: "gpt_functions",
    label: "GPT-Functions",
    description: "The model calls the same tools itself via function calling (the paper's baseline).",
    callsPerExample: 5,
    tokensPerCall: 2500,
  },
];

export function methodLabel(method: unknown): string {
  return METHODS.find((m) => m.value === method)?.label ?? String(method ?? "");
}

export function taskTitle(task: unknown): string {
  return TASK_TITLES[String(task)] ?? String(task ?? "");
}

/** "Game of 24 · OctoTools · test × 20" */
export function jobTitle(job: Pick<Job, "kind" | "params">): string {
  const p = job.params as Record<string, unknown>;
  if (job.kind === "optimize") return `${taskTitle(p.task)} · toolset optimization`;
  return `${taskTitle(p.task)} · ${methodLabel(p.method)}`;
}

export function jobSubtitle(job: Pick<Job, "kind" | "params">): string {
  const p = job.params as Record<string, unknown>;
  const parts: string[] = [];
  if (job.kind === "benchmark") parts.push(`${p.split ?? "validation"} × ${p.n ?? "?"}`);
  else {
    const candidates = Array.isArray(p.candidates) ? p.candidates.length : 0;
    parts.push(`${candidates} candidate${candidates === 1 ? "" : "s"} × ${p.n ?? "?"} validation`);
  }
  if (p.model) parts.push(String(p.model));
  return parts.join(" · ");
}

/** Rough cost estimate: tokens split ~85% input / 15% output. */
export function estimateCost(
  calls: number,
  tokensPerCall: number,
  price: { input_per_million: number; output_per_million: number } | undefined,
): { calls: number; tokens: number; usd: number | null } {
  const tokens = calls * tokensPerCall;
  if (!price) return { calls, tokens, usd: null };
  const usd = (tokens * 0.85 * price.input_per_million + tokens * 0.15 * price.output_per_million) / 1_000_000;
  return { calls, tokens, usd };
}

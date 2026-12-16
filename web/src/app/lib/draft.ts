// The composer's draft: kept in sessionStorage so navigating away does not lose it,
// and passed through router state for "Ask again".

import type { PublicConfig, RunSummary } from "@shared/types";
import { imageIdFromUrl } from "./run";

export interface DraftImage {
  id: string;
  url: string; // API URL (without token)
  name?: string;
  width?: number;
  height?: number;
}

export interface ComposerValue {
  question: string;
  image: DraftImage | null;
  model: string;
  tools: string[];
  maxSteps: number;
  maxTime: number;
  shareFeedback: boolean;
}

export type ComposerDraft = Partial<ComposerValue>;

const KEY = "tooler.composerDraft";

export function loadDraft(): ComposerDraft | null {
  try {
    const raw = sessionStorage.getItem(KEY);
    return raw ? (JSON.parse(raw) as ComposerDraft) : null;
  } catch {
    return null;
  }
}

export function saveDraft(value: ComposerValue): void {
  try {
    sessionStorage.setItem(KEY, JSON.stringify(value));
  } catch {
    /* storage unavailable */
  }
}

export function draftFromRun(run: RunSummary): ComposerDraft {
  const id = run.image_id ?? imageIdFromUrl(run.image_url);
  return {
    question: run.question,
    image: id && run.image_url ? { id, url: run.image_url } : null,
    model: run.model,
    tools: run.tools,
    maxSteps: run.max_steps,
    maxTime: run.max_time,
  };
}

const clamp = (value: number, min: number, max: number) => Math.min(max, Math.max(min, Math.round(value)));

/** Fill a (partial) draft with defaults from the server config and keep it within the server's limits. */
export function normalizeDraft(draft: ComposerDraft | null | undefined, config: PublicConfig): ComposerValue {
  const available = new Set(config.tools.filter((t) => t.available).map((t) => t.name));
  const tools = (draft?.tools ?? config.default_tools).filter((name) => available.has(name));
  const { limits } = config;
  return {
    question: draft?.question ?? "",
    image: draft?.image ?? null,
    model: draft?.model && config.models.includes(draft.model) ? draft.model : config.default_model,
    tools,
    maxSteps: clamp(draft?.maxSteps ?? limits.max_steps_default, 1, limits.max_steps_cap),
    maxTime: clamp(draft?.maxTime ?? limits.max_time_default, 10, limits.max_time_cap),
    shareFeedback: draft?.shareFeedback ?? config.share_verifier_feedback,
  };
}

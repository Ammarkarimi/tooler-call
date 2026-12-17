// Models that work well with the framework, in the order we suggest them.
export const SUGGESTED_MODELS = [
  "gpt-4o",
  "gpt-4o-mini",
  "gpt-4.1",
  "gpt-4.1-mini",
  "gpt-4.1-nano",
  "o4-mini",
  "o3",
  "o3-mini",
  "gpt-5",
  "gpt-5-mini",
  "gpt-5-nano",
  "gpt-6-luna",
];

const NOTES: Record<string, string> = {
  "gpt-4o": "The paper's model: the reference for accuracy.",
  "gpt-4o-mini": "Cheap and fast; good for trying things out.",
  "gpt-4.1": "Strong instruction following and long context.",
  "gpt-4.1-mini": "A cheaper GPT-4.1 with good quality.",
  "gpt-4.1-nano": "The fastest, cheapest GPT-4.1 variant.",
  "o4-mini": "Reasoning model: slower, more careful.",
  o3: "Strong reasoning model; slower and pricier.",
  "o3-mini": "Smaller reasoning model.",
  "gpt-5": "GPT-5 generation flagship.",
  "gpt-5-mini": "GPT-5 generation, lower cost.",
  "gpt-5-nano": "GPT-5 generation, lowest cost.",
  "gpt-6-luna": "GPT-6 generation reasoning model at a very low price.",
};

export function modelNote(model: string): string {
  return NOTES[model] ?? "";
}

/** Models to offer: the suggested list (plus already-allowed ones) that the key can actually use. */
export function pickableModels(keyModels: string[] | null, allowed: string[]): string[] {
  const wanted = [...SUGGESTED_MODELS, ...allowed.filter((m) => !SUGGESTED_MODELS.includes(m))];
  if (!keyModels || keyModels.length === 0) return allowed;
  const available = new Set(keyModels);
  const list = wanted.filter((m) => available.has(m));
  return list.length > 0 ? list : allowed;
}

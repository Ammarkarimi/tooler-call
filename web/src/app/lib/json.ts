// Pretty JSON that keeps short arrays/objects on one line, e.g. "box": [87, 55, 130, 82].

const INLINE_LIMIT = 72;

function inline(value: unknown): string {
  return JSON.stringify(value, (_k, v) => (v === undefined ? null : v)) ?? "null";
}

function oneLine(value: unknown): string {
  if (value === null || typeof value !== "object") return inline(value);
  if (Array.isArray(value)) return `[${value.map(oneLine).join(", ")}]`;
  return `{${Object.entries(value as Record<string, unknown>)
    .map(([k, v]) => `${JSON.stringify(k)}: ${oneLine(v)}`)
    .join(", ")}}`;
}

function format(value: unknown, indent: string, width: number): string {
  if (value === null || typeof value !== "object") return inline(value);
  const single = oneLine(value);
  if (single.length + indent.length <= width) return single;
  const next = indent + "  ";
  if (Array.isArray(value)) {
    if (value.length === 0) return "[]";
    return `[\n${value.map((v) => next + format(v, next, width)).join(",\n")}\n${indent}]`;
  }
  const entries = Object.entries(value as Record<string, unknown>);
  if (entries.length === 0) return "{}";
  return `{\n${entries.map(([k, v]) => `${next}${JSON.stringify(k)}: ${format(v, next, width)}`).join(",\n")}\n${indent}}`;
}

/** Pretty-print a value (or a JSON string) compactly. Non-JSON strings are returned as-is. */
export function compactJson(value: unknown, width = INLINE_LIMIT): string {
  if (typeof value === "string") {
    const trimmed = value.trim();
    if (/^[[{]/.test(trimmed)) {
      try {
        return format(JSON.parse(trimmed), "", width);
      } catch {
        return value;
      }
    }
    return value;
  }
  try {
    return format(value, "", width);
  } catch {
    return String(value);
  }
}

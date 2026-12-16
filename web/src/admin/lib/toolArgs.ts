// Best-effort parsing of a tool card's demo command, e.g.
//   execution = tool.execute(image="path/to/image.png", labels=["baseball", "basket"], threshold=0.5)
// into a JSON object of arguments for the "Try it" panel.

import type { ToolCard } from "@shared/types";

/** Split `text` on top-level commas (outside quotes and brackets). */
function splitTopLevel(text: string): string[] {
  const parts: string[] = [];
  let depth = 0;
  let quote: string | null = null;
  let current = "";
  for (let i = 0; i < text.length; i++) {
    const ch = text[i];
    if (quote) {
      current += ch;
      if (ch === "\\" && i + 1 < text.length) {
        current += text[++i];
      } else if (ch === quote) {
        quote = null;
      }
      continue;
    }
    if (ch === '"' || ch === "'") {
      quote = ch;
      current += ch;
    } else if (ch === "(" || ch === "[" || ch === "{") {
      depth++;
      current += ch;
    } else if (ch === ")" || ch === "]" || ch === "}") {
      depth--;
      current += ch;
    } else if (ch === "," && depth === 0) {
      parts.push(current);
      current = "";
    } else {
      current += ch;
    }
  }
  if (current.trim()) parts.push(current);
  return parts.map((p) => p.trim()).filter(Boolean);
}

/** Convert a Python literal (str, number, bool, None, list, dict, tuple) to a JS value. */
export function parsePythonLiteral(source: string): unknown {
  let i = 0;
  const s = source.trim();

  const skip = () => {
    while (i < s.length && /\s/.test(s[i])) i++;
  };

  const value = (): unknown => {
    skip();
    const ch = s[i];
    if (ch === '"' || ch === "'") return str();
    if (ch === "[" || ch === "(") return list(ch === "[" ? "]" : ")");
    if (ch === "{") return dict();
    const match = /^(-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?|True|False|None)/.exec(s.slice(i));
    if (!match) throw new Error(`Unexpected token at ${i}`);
    i += match[0].length;
    if (match[0] === "True") return true;
    if (match[0] === "False") return false;
    if (match[0] === "None") return null;
    return Number(match[0]);
  };

  const str = (): string => {
    // allow adjacent string prefixes like r"..." are not supported; plain quotes only
    const quote = s[i];
    const triple = s.slice(i, i + 3) === quote.repeat(3);
    const end = triple ? quote.repeat(3) : quote;
    i += end.length;
    let out = "";
    while (i < s.length && s.slice(i, i + end.length) !== end) {
      if (s[i] === "\\" && i + 1 < s.length) {
        const next = s[i + 1];
        out += next === "n" ? "\n" : next === "t" ? "\t" : next;
        i += 2;
      } else {
        out += s[i++];
      }
    }
    if (i >= s.length) throw new Error("Unterminated string");
    i += end.length;
    return out;
  };

  const list = (close: string): unknown[] => {
    i++;
    const items: unknown[] = [];
    for (;;) {
      skip();
      if (s[i] === close) {
        i++;
        return items;
      }
      items.push(value());
      skip();
      if (s[i] === ",") i++;
      else if (s[i] !== close) throw new Error("Expected , or closing bracket");
    }
  };

  const dict = (): Record<string, unknown> => {
    i++;
    const out: Record<string, unknown> = {};
    for (;;) {
      skip();
      if (s[i] === "}") {
        i++;
        return out;
      }
      const key = value();
      skip();
      if (s[i] !== ":") throw new Error("Expected :");
      i++;
      out[String(key)] = value();
      skip();
      if (s[i] === ",") i++;
      else if (s[i] !== "}") throw new Error("Expected , or }");
    }
  };

  const result = value();
  skip();
  if (i !== s.length) throw new Error("Trailing characters");
  return result;
}

/** Parse `tool.execute(a=1, b="x")` → {a: 1, b: "x"}; null if it is not that shape. */
export function parseDemoCommand(command: string): Record<string, unknown> | null {
  const match = /\.execute\s*\(([\s\S]*)\)\s*;?\s*$/.exec(command.trim());
  if (!match) return null;
  const args: Record<string, unknown> = {};
  for (const part of splitTopLevel(match[1])) {
    const eq = part.indexOf("=");
    if (eq <= 0) return null; // positional argument: give up
    const key = part.slice(0, eq).trim();
    if (!/^[A-Za-z_]\w*$/.test(key)) return null;
    try {
      args[key] = parsePythonLiteral(part.slice(eq + 1));
    } catch {
      return null;
    }
  }
  return args;
}

/** Placeholder value for an input type description such as "list[str] - labels". */
function placeholderFor(typeText: string): unknown {
  const t = typeText.trim().toLowerCase();
  if (t.startsWith("list") || t.startsWith("tuple")) return [];
  if (t.startsWith("dict")) return {};
  if (t.startsWith("int") || t.startsWith("float") || t.startsWith("number")) return 0;
  if (t.startsWith("bool")) return false;
  return "";
}

/** Initial arguments for the "Try it" editor. The `image` argument is filled in from the chosen image. */
export function initialArguments(tool: ToolCard, demoIndex = 0): Record<string, unknown> {
  const demo = tool.demo_commands[demoIndex];
  let args: Record<string, unknown> | null = demo ? parseDemoCommand(demo.command) : null;
  if (!args) {
    // fall back to one entry per declared input
    args = {};
    for (const [name, type] of Object.entries(tool.input_types)) args[name] = placeholderFor(type);
  }
  if (tool.accepts_image) delete args.image;
  return args;
}

export function formatJson(value: unknown): string {
  return JSON.stringify(value, null, 2);
}

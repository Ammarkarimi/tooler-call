// Models often answer with LaTeX (\( 3 \times 17 \), \[ ... \], $$ ... $$). The shared
// Markdown renderer has no math support, so Markdown would eat the backslashes and show
// "( 3 \times 17 )". Turn the common cases into readable plain text instead.

const SYMBOLS: Record<string, string> = {
  times: "×", div: "÷", cdot: "·", pm: "±", mp: "∓", le: "≤", leq: "≤", ge: "≥", geq: "≥",
  neq: "≠", ne: "≠", approx: "≈", equiv: "≡", sim: "∼", infty: "∞", to: "→", rightarrow: "→",
  Rightarrow: "⇒", leftarrow: "←", implies: "⇒", iff: "⇔", degree: "°", circ: "°",
  ldots: "…", cdots: "⋯", dots: "…", sum: "∑", prod: "∏", int: "∫", partial: "∂",
  sqrt: "√", in: "∈", notin: "∉", subset: "⊂", cup: "∪", cap: "∩", forall: "∀", exists: "∃",
  alpha: "α", beta: "β", gamma: "γ", delta: "δ", Delta: "Δ", epsilon: "ε", theta: "θ",
  lambda: "λ", mu: "μ", pi: "π", sigma: "σ", Sigma: "Σ", phi: "φ", omega: "ω", Omega: "Ω",
  quad: " ", qquad: "  ", ",": " ", ";": " ", "!": "", "%": "%", "$": "$", "{": "{", "}": "}",
};

function texToText(tex: string): string {
  let s = tex;
  // Structural commands first (repeat so nested ones unwrap).
  for (let i = 0; i < 4; i++) {
    s = s
      .replace(/\\(?:d|t)?frac\s*\{([^{}]*)\}\s*\{([^{}]*)\}/g, (_m, a: string, b: string) =>
        `${/^\w+$/.test(a.trim()) ? a.trim() : `(${a.trim()})`}/${/^\w+$/.test(b.trim()) ? b.trim() : `(${b.trim()})`}`)
      .replace(/\\sqrt\s*\{([^{}]*)\}/g, "√($1)")
      .replace(/\\(?:text|textbf|mathrm|mathbf|mathit|operatorname|boxed)\s*\{([^{}]*)\}/g, "$1");
  }
  s = s
    .replace(/\\left|\\right|\\big|\\Big/g, "")
    .replace(/\\([A-Za-z]+|[,;!%${}])/g, (m, name: string) => SYMBOLS[name] ?? m)
    .replace(/\^\{([^{}]*)\}/g, "^$1")
    .replace(/_\{([^{}]*)\}/g, "_$1")
    .replace(/\^\\circ|\^°/g, "°")
    .replace(/\s{2,}/g, " ");
  return s.trim();
}

/** Replace LaTeX math in Markdown text with plain-text approximations (code is left alone). */
export function tidyMath(markdown: string | null | undefined): string {
  if (!markdown) return "";
  if (!/\\[([]|\$\$|\\(?:times|frac|cdot|div|sqrt|text)\b/.test(markdown)) return markdown;
  // Split on fenced code blocks and inline code so they stay untouched.
  return markdown
    .split(/(```[\s\S]*?```|`[^`\n]*`)/g)
    .map((part, i) => {
      if (i % 2 === 1) return part;
      return part
        .replace(/\\\[([\s\S]+?)\\\]/g, (_m, tex: string) => `\n\n**${texToText(tex)}**\n\n`)
        .replace(/\$\$([\s\S]+?)\$\$/g, (_m, tex: string) => `\n\n**${texToText(tex)}**\n\n`)
        .replace(/\\\(([\s\S]+?)\\\)/g, (_m, tex: string) => texToText(tex))
        .replace(/\\(times|cdot|div|approx|neq|leq|geq|pm)\b/g, (_m, n: string) => SYMBOLS[n]);
    })
    .join("");
}

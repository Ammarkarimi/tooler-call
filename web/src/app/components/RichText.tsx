import { Markdown } from "@shared/Markdown";
import { tidyMath } from "../lib/mathText";

/** Shared Markdown with LaTeX math turned into readable text first. */
export function RichText({ children, className }: { children: string | null | undefined; className?: string }) {
  return <Markdown className={className}>{tidyMath(children)}</Markdown>;
}
